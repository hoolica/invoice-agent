"""The pages. Every decision goes through review.py: this file only shows and asks."""

from __future__ import annotations

import base64
import binascii
import getpass
import hashlib
import json
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import config, export, review
from ..dates import readings
from ..extractors import BaseExtractor
from ..importing import import_path
from ..pipeline import APPROVED, EXTRACT, FAILED, REJECTED, REVIEW, VERIFY, Pipeline
from ..schema import Invoice
from ..storage import Store
from . import documents
from .reader import Reader

HERE = Path(__file__).parent
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
MAX_REQUEST_MB = 60
PAGE_ROWS = 200
STATUS = {REVIEW: "Needs review", APPROVED: "Approved", REJECTED: "Rejected", FAILED: "Not read"}
# Extraction only: same decisions, other words (nothing is paid, the data is ready for the books or not)
WORDS = {VERIFY: STATUS, EXTRACT: {REVIEW: "Check", APPROVED: "Ready", REJECTED: "Discarded", FAILED: "Not read"}}
MODES = {VERIFY: "Verify", EXTRACT: "Extract"}
EXPORTS = {"invoices.csv": (export.invoices_csv, "text/csv"), "lines.csv": (export.lines_csv, "text/csv"),
           "invoices.json": (export.as_json, "application/json")}
GROUPS = {
    "Vendor": ("vendor_name", "vendor_address", "vendor_gst_number", "vendor_qst_number"),
    "Invoice": ("invoice_number", "invoice_date", "due_date", "po_number", "currency"),
    "Amounts": review.AMOUNTS,
}
LABELS = {
    "vendor_name": "Name", "vendor_address": "Address", "vendor_gst_number": "GST/HST number",
    "vendor_qst_number": "QST number", "invoice_number": "Invoice number", "invoice_date": "Invoice date",
    "due_date": "Due date", "po_number": "Purchase order", "currency": "Currency", "subtotal": "Subtotal",
    "discount_amount": "Discount", "shipping_amount": "Shipping", "gst_amount": "GST", "qst_amount": "QST",
    "hst_amount": "HST", "pst_amount": "PST", "sales_tax_amount": "US sales tax", "total": "Total",
}
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; "
                               "form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "X-Frame-Options": "DENY",
}


def one_line(value) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def shown(field: str, value) -> str:
    """Text of a field in the form."""
    return f"{value:.2f}" if field in review.AMOUNTS and value is not None else one_line(value)


def version(row) -> str:
    """Changes as soon as the invoice does: nobody approves something else than what they saw."""
    return hashlib.sha256(f"{row['status']}{row['data_json']}{row['issues_json']}".encode()).hexdigest()[:16]


def capitals(form: dict[str, str], key: str) -> str | None:
    """A vendor id, province or country typed in the form, in capitals; None if left empty."""
    return form.get(key, "").strip().upper() or None


def changed_fields(inv: Invoice, form: dict[str, str]) -> dict[str, str]:
    """What the person really changed. An ambiguous date counts as soon as a reading is chosen."""
    changes = {}
    for field in LABELS:
        if (choice := form.get(f"{field}_choice")) is not None:
            changes[field] = form.get(f"{field}_other", "") if choice == "other" else choice
            if not changes[field].strip():
                raise ValueError(f"{LABELS[field]}: write the other date")
        elif field in form and one_line(form[field]) != shown(field, getattr(inv, field)):
            if field in review.AMOUNTS and getattr(inv, field) is not None and form[field].strip():
                if review.parse_field(field, form[field]) == round(getattr(inv, field), 2):
                    continue  # "1 172,70 $" is the same amount
            changes[field] = form[field]
    return changes


def create_app(store: Store, extractor: str | BaseExtractor | None = None, password: str | None = None) -> FastAPI:
    reader = Reader(store, extractor)
    checker = Pipeline(BaseExtractor(), store, write_results=False)  # a review never calls a model

    @asynccontextmanager
    async def lifespan(_app):
        reader.start()
        yield
        reader.stop()

    app = FastAPI(title="Invoice agent", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.reader = reader
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals.update(STATUS=STATUS, LABELS=LABELS)
    templates.env.filters["amount"] = lambda x: "" if x is None else f"{x:,.2f}"

    # --- Who may talk to us ---

    @app.middleware("http")
    async def guard(request: Request, call_next):
        response = refuse(request) or await call_next(request)
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        return response

    def refuse(request: Request) -> Response | None:
        if request.url.path == "/healthz":
            return None
        request.state.author = getpass.getuser() if password is None else None
        if password is None:
            # Without a password, only this computer: also stops a web site whose name points to 127.0.0.1.
            if urlsplit(f"//{request.headers.get('host', '')}").hostname not in (*LOCAL_HOSTS, "testserver"):
                return PlainTextResponse("This page only answers on this computer.", 403)
        else:
            request.state.author = _signed_in(request.headers.get("authorization"), password)
            if request.state.author is None:
                return PlainTextResponse("Sign in with your name and the shared password.", 401,
                                         {"WWW-Authenticate": 'Basic realm="Invoice agent", charset="UTF-8"'})
        if request.method not in ("GET", "HEAD"):
            origin = request.headers.get("origin")
            if origin is not None and urlsplit(origin).netloc != request.headers.get("host"):
                return PlainTextResponse("Request coming from another site.", 403)
            length = request.headers.get("content-length", "")
            if not length.isdigit():
                return PlainTextResponse("Content-Length is required.", 411)
            if int(length) > MAX_REQUEST_MB * 1024 * 1024:
                return PlainTextResponse(f"Too many files at once: the limit is {MAX_REQUEST_MB} MB.", 413)
        return None

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    # --- List and upload ---

    def snapshot() -> dict:
        """Small state the page compares every few seconds to know when to reload."""
        last = store.query("SELECT COUNT(*) AS n, MAX(id) AS id FROM transactions")[0]
        return {"waiting": len(store.waiting_documents()), "done": last["n"], "last": last["id"], "paused": bool(reader.problem)}

    def home(request: Request, status: str | None = None, notices: list | None = None, code: int = 200,
             mode: str = VERIFY):
        counts: dict[str, dict[str, int]] = {m: {} for m in MODES}
        for r in store.query("SELECT mode, status, COUNT(*) AS n FROM transactions GROUP BY mode, status"):
            counts.setdefault(r["mode"], {})[r["status"]] = r["n"]
        where = "AND t.status = :s" if status in STATUS else ""
        rows = store.query(f"""SELECT t.id, t.file_name, t.status, t.error, i.vendor_name, i.invoice_number,
                                      i.invoice_date, i.total, i.currency, i.issues_json
                               FROM transactions t LEFT JOIN invoices i ON i.transaction_id = t.id
                               WHERE t.mode = :m {where}
                               ORDER BY CASE t.status WHEN 'NEEDS_REVIEW' THEN 0 ELSE 1 END, t.id DESC
                               LIMIT {PAGE_ROWS}""", m=mode, **({"s": status} if where else {}))
        rows = [{**r, "reasons": reasons(r)} for r in rows]
        return templates.TemplateResponse(request, "home.html", {
            "rows": rows, "counts": counts[mode], "total": sum(counts[mode].values()),
            "status": status if where else None, "mode": mode, "here": list_url(mode), "STATUS": WORDS[mode],
            "to_do": {m: counts[m].get(REVIEW, 0) for m in MODES},
            "waiting": [d for d in store.waiting_documents() if d["mode"] == mode], "current": reader.current,
            "waiting_elsewhere": sum(d["mode"] != mode for d in store.waiting_documents()),
            "problem": reader.problem, "notices": notices or [], "snapshot": snapshot(), "extractor": extractor_name(),
            "has_vendors": bool(store.vendors()), "limit": PAGE_ROWS}, status_code=code)

    def mode_of(value: str | None) -> str:
        return value if value in MODES else VERIFY

    def list_url(mode: str) -> str:
        return "/" if mode == VERIFY else f"/?mode={mode}"

    def extractor_name() -> str:
        return extractor.name if isinstance(extractor, BaseExtractor) else (extractor or config.DEFAULT_EXTRACTOR)

    def reasons(row) -> list[str]:
        if row["error"]:
            return [row["error"]]
        issues = [i for i in json.loads(row["issues_json"] or "[]") if i["severity"] in ("CRITICAL", "ERROR")]
        return [i["message"] for i in sorted(issues, key=lambda i: i["severity"] != "CRITICAL")]

    @app.get("/")
    def index(request: Request, status: str | None = None, mode: str | None = None):
        return home(request, status, mode=mode_of(mode))

    @app.get("/state")
    def state():
        return JSONResponse(snapshot(), headers={"Cache-Control": "no-store"})

    @app.post("/documents")
    def upload(request: Request, files: list[UploadFile] = File(...), mode: str = Form(VERIFY)):
        mode, notices = mode_of(mode), []
        for f in files:
            content = f.file.read(documents.MAX_FILE_MB * 1024 * 1024 + 1)
            label = one_line(f.filename)[:100] or "file"
            try:
                name = documents.clean_name(f.filename, documents.check(content))
            except documents.BadDocument as exc:
                notices.append(f"{label} was not added: {exc}.")
                continue
            outcome = store.save_document(name, content, queue=True, mode=mode)
            if outcome != "queued":
                notices.append(f"{label} was not added: {not_added(outcome, content, mode)}.")
        reader.wake()
        return home(request, notices=notices, code=400, mode=mode) if notices else RedirectResponse(list_url(mode), 303)

    def read_in(content: bytes) -> str | None:
        """Tab where a file already read is: one invoice exists once, in one mode."""
        last = store.query("SELECT mode FROM transactions WHERE file_sha256 = :s ORDER BY id DESC LIMIT 1",
                           s=hashlib.sha256(content).hexdigest())
        return last[0]["mode"] if last else None

    def not_added(outcome: str, content: bytes, mode: str) -> str:
        if outcome == "waiting":
            return "already waiting"
        where = read_in(content)
        return f"already read in the {MODES[where]} tab" if where and where != mode else "already read"

    @app.post("/samples")
    def samples(request: Request, mode: str = Form(VERIFY)):
        """Fictional vendors, orders and invoices, to try the page."""
        mode = mode_of(mode)
        import_path(store, config.DATA_DIR)
        elsewhere = 0
        for path in config.list_documents(config.DATA_DIR / "invoices"):
            content = path.read_bytes()
            if store.save_document(path.name, content, queue=True, mode=mode) == "known":
                elsewhere += read_in(content) not in (None, mode)
        reader.wake()
        if elsewhere:
            other = MODES[EXTRACT if mode == VERIFY else VERIFY]
            return home(request, mode=mode, code=400, notices=[
                f"{elsewhere} sample invoice{'s were' if elsewhere > 1 else ' was'} already read in the {other} tab. "
                f"Each invoice exists once: {'send them to verification from there' if mode == VERIFY else 'see them there'}."])
        return RedirectResponse(list_url(mode), 303)

    @app.get("/export/{name}")
    def download(name: str, mode: str | None = None):
        """Invoices ready for the books: Ready ones (extraction) or Approved ones (verification)."""
        if name not in EXPORTS:
            raise HTTPException(404, "No such export.")
        mode, (write, mime) = mode_of(mode), EXPORTS[name]
        stem, ext = name.rsplit(".", 1)
        today = date.today().isoformat()
        return Response(write(export.ready(store, mode)), media_type=f"{mime}; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="{stem}-{mode}-{today}.{ext}"', "Cache-Control": "no-store"})

    @app.post("/resume")
    def resume():
        reader.resume()
        return RedirectResponse("/", 303)

    # --- One invoice ---

    def transaction(tx_id: int):
        rows = store.query("SELECT * FROM transactions WHERE id = :i", i=tx_id) if 0 < tx_id < 2**31 else []
        if not rows:
            raise HTTPException(404, "No such invoice.")
        return rows[0]

    def file_of(tx_id: int):
        doc = store.document(transaction(tx_id)["file_sha256"])
        if doc is None:
            raise HTTPException(404, "The file was not kept.")
        return doc

    def invoice_page(request: Request, tx_id: int, error: str | None = None, typed: dict | None = None, code: int = 200):
        tx, row = transaction(tx_id), store.invoice(tx_id)
        doc = store.document(tx["file_sha256"])
        pages = 0
        if doc and documents.file_type(doc["content"]) == "application/pdf":
            try:
                pages = min(documents.page_count(doc["content"]), documents.MAX_PAGES)
            except documents.BadDocument:
                doc = None
        inv = Invoice(**json.loads(row["data_json"])) if row else None
        issues = json.loads(row["issues_json"]) if row else []
        problems = [i for i in issues if i["severity"] in ("CRITICAL", "ERROR")]
        others = store.query("""SELECT id FROM transactions WHERE status = 'NEEDS_REVIEW' AND id <> :i AND mode = :m
                                ORDER BY CASE WHEN id < :i THEN 0 ELSE 1 END, id DESC LIMIT 1""", i=tx_id, m=tx["mode"])
        return templates.TemplateResponse(request, "invoice.html", {
            "mode": tx["mode"], "STATUS": WORDS[tx["mode"]], "list_url": list_url(tx["mode"]),
            "can_verify": tx["mode"] == EXTRACT and tx["status"] in (APPROVED, REVIEW) and row is not None,
            "tx": tx, "inv": inv, "doc": doc, "pages": pages, "error": error,
            "problems": problems, "remarks": [i for i in issues if i["severity"] == "WARNING"],
            "history": [i for i in issues if i["severity"] == "INFO"],
            "groups": fields(inv, problems, typed or {}) if inv else {}, "open": tx["status"] == REVIEW,
            "version": version(row) if row else "", "typed": typed or {}, "next_id": others[0]["id"] if others else None,
            "learned": store.query("SELECT * FROM corrections WHERE transaction_id = :i AND learn = 1", i=tx_id),
            "new_vendor": tx["mode"] == VERIFY and any(i["code"] == "UNKNOWN_VENDOR" for i in problems)
                          and suggest_vendor(inv),
        }, status_code=code)

    def fields(inv: Invoice, problems: list, typed: dict) -> dict[str, list[dict]]:
        out = {}
        for group, names in GROUPS.items():
            out[group] = []
            for name in names:
                own = [i for i in problems if i["field"] == name]
                text = getattr(inv, f"{name}_text", None)
                choices = sorted(map(str, set(readings(text).values()))) if any(
                    i["code"] == "DATE_AMBIGUOUS" for i in own) else []
                value = shown(name, getattr(inv, name))
                out[group].append({"name": name, "label": LABELS[name], "value": typed.get(name, value), "read": value,
                                   "printed": text, "choices": choices, "problems": own,
                                   "empty": not value and not own and not typed.get(name)})
        return out

    def suggest_vendor(inv: Invoice) -> dict:
        numbers = [int(m[1]) for v in store.vendors() if (m := re.fullmatch(r"V(\d{1,6})", v.vendor_id))]
        province, country = review.province_from_address(inv.vendor_address)
        return {"id": f"V{max(numbers, default=0) + 1:03d}", "province": province or "", "country": country or "CA"}

    @app.get("/invoices/{tx_id}")
    def show(request: Request, tx_id: int):
        return invoice_page(request, tx_id)

    @app.post("/invoices/{tx_id}")
    async def decide(request: Request, tx_id: int):
        form = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        from starlette.concurrency import run_in_threadpool  # the database must not block the other pages

        return await run_in_threadpool(_decide, request, tx_id, form)

    def _decide(request: Request, tx_id: int, form: dict):
        transaction(tx_id)
        author, action = request.state.author, form.get("action")
        try:
            with store.transaction():
                row = store.invoice(tx_id)
                if row is None or version(row) != form.get("version"):
                    return invoice_page(request, tx_id, "This invoice changed since you opened it. Look at it again "
                                        "before you decide.", code=409)
                changes = changed_fields(Invoice(**json.loads(row["data_json"])), form)
                if action == "correct":
                    if not changes:
                        raise ValueError("No field was changed.")
                    review.correct(checker, tx_id, changes, form.get("note", "").strip()[:200] or None,
                                   "no_learn" not in form, author)
                elif action in ("approve", "recheck", "add_vendor", "verify") and changes:
                    names = ", ".join(LABELS[f] for f in changes)
                    raise ValueError(f"You changed {names}. Save the corrections first, or reload the page to drop them.")
                elif action == "approve":
                    if review.approve(checker, tx_id, author).status == REVIEW:
                        return invoice_page(request, tx_id, "New problems appeared since the last check. "
                                            "Read them, then approve again if you accept them.", code=409)
                elif action == "reject":
                    review.reject(checker, tx_id, author)
                elif action == "verify":
                    review.to_verification(checker, tx_id, author)
                elif action == "recheck":
                    review.recheck(checker, tx_id)
                elif action == "add_vendor":
                    if not (vendor_id := capitals(form, "vendor_id")):
                        raise ValueError("Give the new vendor an identifier.")
                    review.add_vendor(checker, tx_id, vendor_id, capitals(form, "province"), capitals(form, "country"))
                else:
                    raise ValueError("Unknown action.")
        except ValueError as exc:
            return invoice_page(request, tx_id, str(exc), form, 400)
        return RedirectResponse(f"/invoices/{tx_id}", 303)

    @app.post("/invoices/{tx_id}/retry")
    def retry(tx_id: int):
        doc, mode = file_of(tx_id), transaction(tx_id)["mode"]
        store.save_document(doc["name"], doc["content"], queue=True, mode=mode)
        reader.resume()
        return RedirectResponse(list_url(mode), 303)

    @app.get("/invoices/{tx_id}/page/{number}.png")
    def page(tx_id: int, number: int):
        try:
            png = documents.page_image(file_of(tx_id)["content"], number)
        except documents.BadDocument as exc:
            raise HTTPException(404, str(exc)) from None
        return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/invoices/{tx_id}/file")
    def original(tx_id: int):
        doc = file_of(tx_id)
        mime = documents.file_type(doc["content"]) or "application/octet-stream"
        return Response(doc["content"], media_type=mime, headers={
            "Content-Disposition": "inline" if mime != "application/octet-stream" else "attachment",
            "Cache-Control": "private, max-age=3600"})

    # --- Memory ---

    @app.get("/memory")
    def memory(request: Request):
        names = {v.vendor_id: v.name for v in store.vendors()}
        vendors: dict[str, list] = {}
        for c in store.memory():
            vendors.setdefault(names.get(c["vendor_id"], c["vendor_id"]), []).append(c)
        return templates.TemplateResponse(request, "memory.html", {"vendors": vendors})

    @app.post("/memory/{correction_id}/forget")
    def forget(correction_id: int):
        if 0 < correction_id < 2**31:
            store.forget(correction_id)  # already forgotten by someone else: same result
        return RedirectResponse("/memory", 303)

    @app.exception_handler(HTTPException)
    def not_found(request: Request, exc: HTTPException):
        return templates.TemplateResponse(request, "error.html", {"message": exc.detail}, status_code=exc.status_code)

    return app


def _signed_in(header: str | None, password: str) -> str | None:
    """Name of the person, if the shared password is right."""
    scheme, _, value = (header or "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        name, _, given = base64.b64decode(value, validate=True).decode("utf-8").partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return None
    right = secrets.compare_digest(given.encode(), password.encode())
    return one_line(name)[:60] if right and one_line(name) else None


def serve(store: Store, extractor: str | None, host: str, port: int) -> int:
    import uvicorn

    password = os.getenv("WEB_PASSWORD") or None
    if host not in LOCAL_HOSTS and len(password or "") < 12:
        raise ValueError("other computers could reach this page: set WEB_PASSWORD (12 characters or more) first")
    print(f"Review page: http://{'localhost' if host in LOCAL_HOSTS else host}:{port}\nDatabase: {store.label}\nStop: Ctrl+C")
    uvicorn.run(create_app(store, extractor, password), host=host, port=port, log_level="warning")
    return 0
