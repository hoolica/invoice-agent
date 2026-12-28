"""Review page: everything a person, a browser or a hostile file can send."""

import base64
import html
import io
import json
import re
import threading
import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from invoice_agent import config  # noqa: E402
from invoice_agent.extractors import BaseExtractor, ExtractionError, MockExtractor  # noqa: E402
from invoice_agent.pipeline import Pipeline  # noqa: E402
from invoice_agent.storage import Store  # noqa: E402
from invoice_agent.web import documents  # noqa: E402
from invoice_agent.web.app import create_app, serve  # noqa: E402
from test_controls import BASE  # noqa: E402

INVOICES = config.DATA_DIR / "invoices"
PDF = (INVOICES / "01_fournitures_laval.pdf").read_bytes()
XSS = "<script>alert(1)</script>\"'><img src=x onerror=alert(1)>"


class Script(BaseExtractor):
    """Answers in order: fields to change in invoice 01, or an exception."""
    name = model = "script"

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), 0

    def _is_transient(self, exc):
        return "retry in" in str(exc)

    def _call(self, pdf_bytes, prompt):
        self.calls += 1
        answer = self.answers.pop(0) if self.answers else {}
        if isinstance(answer, Exception):
            raise answer
        return json.dumps({**BASE, **answer}), 100, 10


def client(store, extractor, **kw):
    return TestClient(create_app(store, extractor, **kw), follow_redirects=True)


def pdf(n: int) -> bytes:
    """A different valid file each time."""
    return PDF + f"\n% {n}".encode()


def send(c, *files):
    return c.post("/documents", files=[("files", f) for f in files])


def wait(c, done, paused=False):
    for _ in range(300):
        s = c.get("/state").json()
        if (s["done"] >= done and not s["waiting"]) or (paused and s["paused"]):
            return s
        time.sleep(0.02)
    raise AssertionError(f"nothing happened: {s}")


def form(c, tx_id, **changes):
    """What the browser would send back, with some fields changed."""
    page = c.get(f"/invoices/{tx_id}").text
    body = page[page.index('id="fields"'):]
    values = {}
    for tag in re.findall(r"<input[^>]*>", body):
        a = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        if a.get("type") not in ("radio", "checkbox"):
            values[a["name"]] = html.unescape(a.get("value", ""))
    return {**values, **changes}


def status(store, tx_id):
    return store.query("SELECT status FROM transactions WHERE id = :i", i=tx_id)[0]["status"]


@pytest.fixture
def waiting(store):
    """Invoice 1 waits because its QST is wrong."""
    with client(store, Script({"qst_amount": 1.0})) as c:
        send(c, ("a.pdf", pdf(1)))
        wait(c, 1)
        yield c


# --- From the file to the decision ---

def test_samples_end_as_expected(empty_store):
    with client(empty_store, MockExtractor()) as c:
        assert "No invoice yet" in c.get("/").text
        c.post("/samples")
        wait(c, 8)
        expected = {s["file"]: s["expected_status"] for s in json.loads(
            (config.DATA_DIR / "scenarios.json").read_text(encoding="utf-8"))}
        got = {r["file_name"]: r["status"] for r in empty_store.query("SELECT file_name, status FROM transactions")}
        assert got == expected
        assert "Simulation" in c.get("/").text
        for i in range(1, 9):
            assert c.get(f"/invoices/{i}").status_code == 200
        c.post("/samples")  # again: nothing is read twice
        assert c.get("/state").json()["done"] == 8 and not empty_store.waiting_documents()


def test_correct_then_approved(waiting, store):
    r = waiting.post("/invoices/1", data=form(waiting, 1, qst_amount="101,74 $", action="correct"))
    assert r.status_code == 200 and "Approved" in r.text and status(store, 1) == "APPROVED"
    assert "Save corrections" not in r.text  # decided: nothing left to edit


@pytest.mark.parametrize("action, expected", [("approve", "APPROVED"), ("reject", "REJECTED"), ("recheck", "NEEDS_REVIEW")])
def test_decisions(waiting, store, action, expected):
    assert waiting.post("/invoices/1", data=form(waiting, 1, action=action)).status_code == 200
    assert status(store, 1) == expected


def test_unsaved_changes_are_not_lost_silently(waiting, store):
    r = waiting.post("/invoices/1", data=form(waiting, 1, po_number="PO-1002", action="approve"))
    assert r.status_code == 400 and "Save the corrections first" in r.text and 'value="PO-1002"' in r.text
    assert status(store, 1) == "NEEDS_REVIEW"


@pytest.mark.parametrize("changes, message", [
    ({}, "No field was changed"), ({"total": "abc"}, "abc"), ({"total": "1e400"}, ""), ({"invoice_date": "31/12/2026"}, "YYYY-MM-DD"),
    ({"vendor_name": " "}, "cannot be empty"), ({"total": "9" * 30}, ""),
])
def test_bad_corrections_change_nothing(waiting, store, changes, message):
    before = store.invoice(1)["data_json"]
    r = waiting.post("/invoices/1", data=form(waiting, 1, **changes, action="correct"))
    assert r.status_code == 400 and message in html.unescape(r.text)
    assert store.invoice(1)["data_json"] == before


@pytest.mark.parametrize("data", [{}, {"action": "approve"}, {"action": "approve", "version": "x"}])
def test_nobody_decides_without_seeing_the_invoice(waiting, store, data):
    assert waiting.post("/invoices/1", data=data).status_code in (409, 411)
    assert status(store, 1) == "NEEDS_REVIEW"


def test_invoice_changed_by_someone_else_meanwhile(waiting, store):
    mine = form(waiting, 1, action="approve")
    waiting.post("/invoices/1", data=form(waiting, 1, total="5000", action="correct"))
    r = waiting.post("/invoices/1", data=mine)
    assert r.status_code == 409 and "changed since you opened it" in r.text and status(store, 1) == "NEEDS_REVIEW"


def test_unknown_action_and_unknown_field(waiting, store):
    assert waiting.post("/invoices/1", data=form(waiting, 1, action="pay")).status_code == 400
    r = waiting.post("/invoices/1", data=form(waiting, 1, status="APPROVED", net_amount="1", action="correct"))
    assert r.status_code == 400 and status(store, 1) == "NEEDS_REVIEW"


def test_double_click(waiting, store):
    data, codes = form(waiting, 1, action="approve"), []
    threads = [threading.Thread(target=lambda: codes.append(waiting.post("/invoices/1", data=data).status_code)) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(codes) == [200] + [409] * 5 and status(store, 1) == "APPROVED"


def test_ambiguous_date_is_asked_and_remembered(store):
    dates = {"invoice_date": "2026-04-03", "due_date": None, "due_date_text": None}
    with client(store, Script({**dates, "invoice_date_text": "03/04/2026", "invoice_number": "A"},
                              {**dates, "invoice_date_text": "05/06/2026", "invoice_number": "B", "po_number": None,
                               "line_items": [], "subtotal": 10.0, "gst_amount": 0.5, "qst_amount": 1.0, "total": 11.5})) as c:
        send(c, ("a.pdf", pdf(1)))
        wait(c, 1)
        page = c.get("/invoices/1").text
        assert 'value="2026-04-03"' in page and 'value="2026-03-04"' in page and " checked" not in page
        r = c.post("/invoices/1", data=form(c, 1, action="correct"))
        assert r.status_code == 400  # saving without an answer does not confirm the date by accident
        r = c.post("/invoices/1", data=form(c, 1, invoice_date_choice="other", action="correct"))
        assert r.status_code == 400 and "write the other date" in r.text
        r = c.post("/invoices/1", data=form(c, 1, invoice_date_choice="2026-04-03", note="Day first", action="correct"))
        assert status(store, 1) == "APPROVED" and "Remembered" in r.text
        send(c, ("b.pdf", pdf(2)))
        wait(c, 2)
        assert status(store, 2) == "APPROVED" and store.invoice(2)["invoice_date"] == "2026-06-05"
        assert "Day first" in c.get("/memory").text
        c.post("/memory/1/forget")
        assert "Nothing yet" in c.get("/memory").text
        assert c.post("/memory/1/forget").status_code == c.post(f"/memory/{10**30}/forget").status_code == 200


def test_new_vendor(store):
    with client(store, Script({"vendor_name": "Zed inc.", "vendor_gst_number": "111111118RT0001", "vendor_qst_number": None,
                               "vendor_address": "1 rue A,\nMontréal (Québec) H2X 1Y4", "po_number": None, "line_items": [],
                               "subtotal": 100.0, "gst_amount": 5.0, "qst_amount": 9.98, "total": 114.98})) as c:
        send(c, ("a.pdf", pdf(1)))
        wait(c, 1)
        data = form(c, 1, action="add_vendor")  # the two-line address must not look like a change
        assert data["province"] == "QC" and data["country"] == "CA"
        assert c.post("/invoices/1", data={**data, "vendor_id": " "}).status_code == 400
        assert c.post("/invoices/1", data={**data, "vendor_id": "V001"}).status_code == 400  # taken
        assert c.post("/invoices/1", data=data).status_code == 200
        assert store.invoice(1)["vendor_id"] == data["vendor_id"] not in ("V001", None)


# --- Files ---

def protected_pdf() -> bytes:
    from reportlab.pdfgen import canvas

    out = io.BytesIO()
    c = canvas.Canvas(out, encrypt="secret")
    c.drawString(10, 10, "x")
    c.save()
    return out.getvalue()


def long_pdf() -> bytes:
    from reportlab.pdfgen import canvas

    out = io.BytesIO()
    c = canvas.Canvas(out)
    for _ in range(documents.MAX_PAGES + 1):
        c.drawString(10, 10, "x")
        c.showPage()
    c.save()
    return out.getvalue()


@pytest.mark.parametrize("content", [
    b"", b"hello", b"<html><script>alert(1)</script>", b"%PDF-1.4 broken", b"\x89PNG\r\n\x1a\n broken", b"\xff\xd8\xff",
    b"MZ" + b"\0" * 100, protected_pdf, long_pdf, lambda: PDF + b"\0" * documents.MAX_FILE_MB * 1024 * 1024,
], ids=["empty", "text", "html", "pdf", "png", "jpeg", "exe", "password", "long", "big"])
def test_refused_files_cost_nothing(store, content):
    extractor = Script()
    with client(store, extractor) as c:
        r = send(c, ("facture.pdf", content() if callable(content) else content))
        assert r.status_code == 400 and "was not added" in r.text
        assert not store.waiting_documents() and extractor.calls == 0


def test_a_bad_file_does_not_block_the_good_ones(store):
    with client(store, Script()) as c:
        assert "bad.pdf was not added" in send(c, ("bad.pdf", b"x"), ("good.pdf", pdf(1))).text
        wait(c, 1)


def test_same_file_is_read_once(store):
    extractor = Script()
    with client(store, extractor) as c:
        send(c, ("a.pdf", PDF))
        wait(c, 1)
        assert "already read" in send(c, ("other name.pdf", PDF)).text
        assert extractor.calls == 1


@pytest.mark.parametrize("name, expected", [
    ("../../etc/passwd", "passwd.pdf"), ("C:\\x\\facture.PDF", "facture.pdf"), ("a\0b\n.pdf", "ab.pdf"), ("", "document.pdf"),
    (None, "document.pdf"), ("page.html", "page.html.pdf"), ("x" * 400 + ".pdf", "x" * 100 + ".pdf"), ("..", "document.pdf"),
    ("scan.png", "scan.pdf"), ("été 2026.pdf", "été 2026.pdf"), (".pdf", "pdf.pdf"),
])
def test_file_names(name, expected):
    assert documents.clean_name(name, "application/pdf") == expected


def test_photo(store):
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (300, 400), "white").save(out, "JPEG")
    with client(store, Script()) as c:
        send(c, ("photo.jpg", out.getvalue()))
        wait(c, 1)
        assert "/invoices/1/file" in c.get("/invoices/1").text
        assert c.get("/invoices/1/file").headers["content-type"] == "image/jpeg"


def test_page_images(waiting):
    r = waiting.get("/invoices/1/page/1.png")
    assert r.content.startswith(b"\x89PNG") and r.headers["content-type"] == "image/png"
    for path in ("1/page/0.png", "1/page/2.png", "1/page/-1.png", "99/page/1.png", "99", "0", str(10**30), "99/file"):
        assert waiting.get(f"/invoices/{path}").status_code == 404
    assert waiting.get("/invoices/abc").status_code == 422


def test_text_from_an_invoice_is_never_executed(store):
    line = {"description": XSS, "quantity": 1, "unit_price": 1, "amount": 1}
    with client(store, Script({"vendor_name": XSS, "vendor_address": XSS, "invoice_number": XSS, "po_number": XSS,
                               "invoice_date_text": XSS, "line_items": [line]})) as c:
        send(c, (f"{XSS}.pdf".replace("/", ""), pdf(1)))
        wait(c, 1)
        c.post("/invoices/1", data=form(c, 1, invoice_number=XSS + "2", note=XSS, action="correct"))
        for path in ("/", "/invoices/1", "/memory"):
            r = c.get(path)
            assert "<script>alert" not in r.text and "<img src=x" not in r.text
            assert "script-src" not in r.headers["content-security-policy"] and "unsafe" not in r.headers["content-security-policy"]


# --- Failures while reading ---

def test_restart_continues_the_queue(store_url, store):
    for n in range(3):
        store.save_document(f"{n}.pdf", pdf(n), queue=True)  # received, then the server stopped
    with client(Store(store_url), Script(*({"invoice_number": f"N{n}"} for n in range(3)))) as c:
        assert wait(c, 3)["done"] == 3


def test_crash_after_saving_does_not_read_or_reject_twice(store):
    store.save_document("a.pdf", PDF, queue=True)
    doc = store.waiting_documents()[0]
    path = INVOICES / "01_fournitures_laval.pdf"
    assert Pipeline(MockExtractor(), store, write_results=False).process(path, run_id=doc["run_id"])["status"] == "APPROVED"
    extractor = Script()
    with client(store, extractor) as c:
        wait(c, 1)
        assert extractor.calls == 0 and status(store, 1) == "APPROVED"


def test_unexpected_error_does_not_block_the_queue(store):
    with client(store, Script(KeyError("bug"), {})) as c:
        send(c, ("a.pdf", pdf(1)), ("b.pdf", pdf(2)))
        wait(c, 2)
        assert sorted(r["status"] for r in store.query("SELECT status FROM transactions")) == ["APPROVED", "FAILED"]


def test_failed_reading_can_be_tried_again(store):
    with client(store, Script(ExtractionError("no answer"), {})) as c:
        send(c, ("a.pdf", PDF))
        wait(c, 1)
        assert "no answer" in c.get("/invoices/1").text and "Try again" in c.get("/invoices/1").text
        c.post("/invoices/1/retry")
        wait(c, 2)
        assert status(store, 2) == "APPROVED"
        c.post("/invoices/1/retry")  # already read since: ignored
        assert not store.waiting_documents()


def test_quota_exhausted_pauses_the_rest(store):
    extractor = Script(RuntimeError("429 daily limit, retry in 5h29m14s"), {"invoice_number": "B"})
    with client(store, extractor) as c:
        send(c, ("a.pdf", pdf(1)), ("b.pdf", pdf(2)))
        wait(c, 2, paused=True)
        assert "Quota exhausted" in c.get("/").text and len(store.waiting_documents()) == 1 and extractor.calls == 1
        c.post("/resume")
        wait(c, 2)


def test_missing_api_key_is_explained(store, monkeypatch):
    def no_key(name):
        raise ValueError("Missing key inputs argument!")

    monkeypatch.setattr("invoice_agent.web.reader.get_extractor", no_key)
    with client(store, "gemini") as c:
        send(c, ("a.pdf", PDF))
        wait(c, 1, paused=True)
        assert "Missing key" in c.get("/").text and len(store.waiting_documents()) == 1


# --- Who may talk to us ---

def basic(name, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{name}:{password}".encode()).decode()}


def test_password_protects_every_page(store):
    app = create_app(store, Script(), password="correct horse battery")
    with TestClient(app, follow_redirects=False) as c:
        paths = [(m, r.path) for r in app.routes for m in (getattr(r, "methods", None) or {"GET"}) if r.path != "/healthz"]
        assert len(paths) > 12
        for method, path in paths:
            path = re.sub(r"\{\w+(:\w+)?\}", "1", path)
            for headers in ({}, basic("eve", "wrong"), basic("", "correct horse battery"), {"Authorization": "Basic %%%"},
                            {"Authorization": "Bearer correct horse battery"}):
                assert c.request(method, path, headers=headers).status_code == 401, (method, path)
        assert c.get("/healthz").status_code == 200
        assert c.get("/", headers=basic("Zoé", "correct horse battery")).status_code == 200


def test_the_name_of_the_person_is_kept(store):
    with client(store, Script({"qst_amount": 1.0}), password="correct horse battery") as c:
        c.headers.update(basic("Zoé", "correct horse battery"))
        send(c, ("a.pdf", pdf(1)))
        wait(c, 1)
        assert "approved by Zoé" in c.post("/invoices/1", data=form(c, 1, action="approve")).text


def test_other_sites_cannot_act_for_the_person(waiting, store):
    data = form(waiting, 1, action="approve")
    for origin in ("https://evil.example", "null", "http://testserver.evil.example", "http://testserver:81"):
        assert waiting.post("/invoices/1", data=data, headers={"Origin": origin}).status_code == 403
    assert waiting.get("/", headers={"Host": "evil.example"}).status_code == 403  # name pointing to 127.0.0.1
    assert status(store, 1) == "NEEDS_REVIEW"
    assert waiting.post("/invoices/1", data=data, headers={"Origin": "http://testserver"}).status_code == 200


def test_request_size_is_checked_first(waiting):
    assert waiting.post("/documents", headers={"Content-Length": str(10**9)}).status_code == 413
    assert waiting.post("/documents", content=iter([b"x"])).status_code == 411


@pytest.mark.parametrize("password", [None, "", "short"])
def test_never_open_to_others_without_a_password(empty_store, monkeypatch, password):
    monkeypatch.setenv("WEB_PASSWORD", password) if password is not None else monkeypatch.delenv("WEB_PASSWORD", raising=False)
    with pytest.raises(ValueError, match="WEB_PASSWORD"):
        serve(empty_store, "mock", "0.0.0.0", 0)


# --- Two uses: extract the data, or verify before paying ---

def extract(c, *files):
    return c.post("/documents", data={"mode": "extract"}, files=[("files", f) for f in files])


def test_extract_tab_reads_in_extract_mode(store):
    with client(store, Script({}, {"qst_amount": 1.0, "invoice_number": "B"})) as c:
        r = extract(c, ("a.pdf", pdf(1)), ("b.pdf", pdf(2)))
        assert r.status_code == 200 and str(r.url).endswith("/?mode=extract")
        wait(c, 2)
        assert {r["mode"] for r in store.query("SELECT mode FROM transactions")} == {"extract"}
        page = c.get("/?mode=extract").text
        assert '"status APPROVED">Ready<' in page and '"status NEEDS_REVIEW">Check<' in page
        assert "Needs review" not in page
        assert "No invoice yet" in c.get("/").text  # the verification tab has none
        assert ">Extract the data<" in page and 'name="mode" value="extract"' in page


def test_unknown_mode_falls_back_to_verification(store):
    with client(store, Script({})) as c:
        assert 'name="mode" value="verify"' in c.get("/?mode=<b>").text
        c.post("/documents", data={"mode": "pay-everything"}, files=[("files", ("a.pdf", pdf(1)))])
        wait(c, 1)
        assert store.query("SELECT mode FROM transactions")[0]["mode"] == "verify"


def test_extracted_invoice_page(store):
    """No vendor list, no order: the person checks the figures, then marks the data ready."""
    with client(store, Script({"qst_amount": 1.0})) as c:
        extract(c, ("a.pdf", pdf(1)))
        wait(c, 1)
        page = c.get("/invoices/1").text
        assert "Mark as ready" in page or "Ready anyway" in page
        assert "Discard" in page and "Send to verification" in page
        assert "Check again" not in page and "to the vendors" not in page
        r = c.post("/invoices/1", data=form(c, 1, action="approve"))
        assert r.status_code == 200 and status(store, 1) == "APPROVED" and "Ready" in r.text
        assert "Send to verification" in r.text  # still possible once ready


def test_send_to_verification_once(store):
    with client(store, Script({})) as c:
        extract(c, ("a.pdf", pdf(1)))
        wait(c, 1)
        page = c.get("/invoices/1").text
        version = re.search(r'name="version" value="(\w+)"', page)[1]
        r = c.post("/invoices/1", data={"version": version, "action": "verify"})
        assert r.status_code == 200 and store.invoice(1)["mode"] == "verify"
        assert "Send to verification" not in r.text and "Approved" in r.text  # 01 is a clean invoice
        again = c.post("/invoices/1", data={"version": version, "action": "verify"})  # double click
        assert again.status_code == 409 and store.invoice(1)["mode"] == "verify"
        assert c.get("/state").json()["done"] == 1  # the document was not read again


def test_export_downloads(store):
    with client(store, Script({}, {"qst_amount": 1.0, "invoice_number": "B"}, {"invoice_number": "=cmd|' /C calc'!A0"})) as c:
        extract(c, ("a.pdf", pdf(1)), ("b.pdf", pdf(2)), ("c.pdf", pdf(3)))
        wait(c, 3)
        page = c.get("/?mode=extract").text
        assert "/export/invoices.csv?mode=extract" in page
        r = c.get("/export/invoices.csv?mode=extract")
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
        assert "attachment" in r.headers["content-disposition"] and "invoices-extract-" in r.headers["content-disposition"]
        text = r.content.decode("utf-8-sig")
        assert len(text.strip().splitlines()) == 3  # header + the 2 ready invoices; the one to check waits
        assert c.get("/export/lines.csv?mode=extract").status_code == 200
        assert json.loads(c.get("/export/invoices.json?mode=extract").text)[0]["total"]
        assert c.get("/export/invoices.csv?mode=verify").content.decode("utf-8-sig").count("\n") == 1
        assert c.get("/export/secrets.txt").status_code == 404
        hostile = [line for line in text.splitlines() if "calc" in line]
        assert hostile and all(",'=cmd|" in line for line in hostile)  # shown as text, never run as a formula


def test_failed_extraction_is_tried_again_as_an_extraction(store):
    with client(store, Script(ExtractionError("no answer"), {})) as c:
        extract(c, ("a.pdf", PDF))
        wait(c, 1)
        r = c.post("/invoices/1/retry")
        assert str(r.url).endswith("/?mode=extract")
        wait(c, 2)
        assert store.query("SELECT mode FROM transactions WHERE id = 2")[0]["mode"] == "extract"


def test_both_queues_are_read_in_order_with_their_mode(store):
    with client(store, Script({}, {"invoice_number": "B"}, {"invoice_number": "C"})) as c:
        extract(c, ("a.pdf", pdf(1)))
        send(c, ("b.pdf", pdf(2)))
        extract(c, ("c.pdf", pdf(3)))
        wait(c, 3)
        got = [(r["file_name"], r["mode"]) for r in store.query("SELECT file_name, mode FROM transactions ORDER BY id")]
        assert got == [("a.pdf", "extract"), ("b.pdf", "verify"), ("c.pdf", "extract")]


def test_a_file_read_in_the_other_tab_says_where_it_is(store):
    with client(store, MockExtractor()) as c:
        c.post("/samples", data={"mode": "extract"})
        wait(c, 8)
        r = c.post("/samples", data={"mode": "verify"})
        assert r.status_code == 400 and "Extract tab" in r.text
        r = send(c, ("01_fournitures_laval.pdf", (INVOICES / "01_fournitures_laval.pdf").read_bytes()))
        assert r.status_code == 400 and "already read in the Extract tab" in r.text
        assert c.get("/state").json()["done"] == 8


def test_status_tabs_stay_in_their_mode(store):
    with client(store, Script({}, {"qst_amount": 1.0, "invoice_number": "B"})) as c:
        extract(c, ("a.pdf", pdf(1)), ("b.pdf", pdf(2)))
        wait(c, 2)
        page = c.get("/?mode=extract&status=NEEDS_REVIEW").text
        assert 'href="/?mode=extract&amp;status=APPROVED"' in page and 'href="/?mode=extract"' in page
        assert page.count('class="status NEEDS_REVIEW"') == 1 and 'class="status APPROVED"' not in page
