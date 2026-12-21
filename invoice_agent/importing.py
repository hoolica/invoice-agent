"""Import vendors and purchase orders from a folder: CSV files, or documents read by the LLM.

An existing record is never overwritten silently: different content is a "conflict" unless update=True.
A purchase order read from a document is only OPEN if its content is consistent, otherwise it waits
for a human (TO_CONFIRM) and no invoice can be approved on it.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import config
from .extractors import PURCHASE_ORDER, BaseExtractor, ExtractionError
from .matching import check_vendor, match_vendor, normalize_po
from .schema import Invoice, PurchaseOrderDoc
from .storage import PO_STATUSES, Store, purchase_orders_t, vendors_t
from .validation import ERROR, D, close

MAX_AMOUNT = Decimal("1e11")


@dataclass
class Imported:
    kind: str      # vendor | purchase_order | file
    key: str
    outcome: str   # created | unchanged | updated | conflict | to_confirm | invalid
    message: str = ""


def parse_amount(text: str) -> Decimal:
    """'1 010,35 $', '1,010.35' and '1.010,35' all mean 1010.35. Raises ValueError if unclear."""
    s = re.sub(r"[\s$\u00a0\u202f']|CAD|USD", "", text or "")
    last = max(s.rfind(","), s.rfind("."))
    if "," in s and "." in s:  # the last separator is the decimal one
        s = re.sub(r"[.,]", "", s[:last]) + "." + s[last + 1:]
    elif s.count(",") > 1 or re.fullmatch(r"-?\d{1,3},\d{3}", s):  # 1,010 or 1,010,000
        s = s.replace(",", "")
    else:
        s = s.replace(",", ".")
    try:
        value = Decimal(s)
    except InvalidOperation:
        raise ValueError(f"unreadable amount: {text!r}") from None
    if not value.is_finite() or abs(value) > MAX_AMOUNT:
        raise ValueError(f"impossible amount: {text!r}")
    return value


def positive_amount(text: str) -> Decimal:
    value = parse_amount(text)
    if value <= 0:
        raise ValueError(f"amount must be positive: {text!r}")
    return value.quantize(Decimal("0.01"))


def currency_code(text: str | None) -> str:
    code = (text or "CAD").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", code):
        raise ValueError(f"currency is not a 3-letter code: {text!r}")
    return code


def required(row: dict, name: str) -> str:
    if not row.get(name):
        raise ValueError(f"{name} is missing")
    return row[name]


def read_csv(path: Path) -> tuple[set[str], list[dict]]:
    """Rows as dicts. Accepts commas or semicolons, UTF-8 or Windows encoding (French Excel)."""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    header = text.split("\n", 1)[0]
    reader = csv.DictReader(io.StringIO(text), delimiter=";" if header.count(";") > header.count(",") else ",")
    rows = [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items() if isinstance(v, (str, type(None)))}
            for r in reader]
    return {(f or "").strip().lower() for f in reader.fieldnames or []}, [r for r in rows if any(r.values())]


def import_vendor(store: Store, row: dict, source: str, update: bool) -> Imported:
    key = required(row, "vendor_id")
    po_required = (row.get("po_required") or "no").lower()
    if po_required not in ("yes", "no"):
        raise ValueError(f"po_required must be yes or no: {po_required!r}")
    values = {"vendor_id": key, "name": required(row, "name"), "po_required": po_required,
              "gst_number": re.sub(r"\s", "", row.get("gst_number", "")).upper() or None,
              "qst_number": re.sub(r"\s", "", row.get("qst_number", "")).upper() or None,
              "country": (row.get("country") or "CA").upper(),
              "province": row.get("province", "").upper() or None}
    return Imported("vendor", key, store.upsert(vendors_t, values, update))


def import_po_row(store: Store, row: dict, source: str, update: bool) -> Imported:
    key = normalize_po(required(row, "po_number"))
    status = (row.get("status") or "OPEN").upper()
    if status not in PO_STATUSES:
        raise ValueError(f"unknown status: {status!r}")
    vendor_id = required(row, "vendor_id")
    if vendor_id not in {v.vendor_id for v in store.vendors()}:
        raise ValueError(f"unknown vendor: {vendor_id}")
    values = {"po_number": key, "vendor_id": vendor_id, "status": status, "source": source,
              "amount_before_tax": positive_amount(row.get("amount_before_tax", "")),
              "currency": currency_code(row.get("currency"))}
    return Imported("purchase_order", key, store.upsert(purchase_orders_t, values, update))


# Recognized by their columns, not by their name. Order matters: orders refer to vendors.
CSV_KINDS = [
    ("vendor", {"vendor_id", "name"}, "vendor_id", import_vendor),
    ("purchase_order", {"po_number", "vendor_id", "amount_before_tax"}, "po_number", import_po_row),
]


def review_po_document(doc: PurchaseOrderDoc, store: Store) -> tuple[str | None, list[str]]:
    """(vendor_id, reasons why a human must look at it)."""
    as_invoice = Invoice(vendor_name=doc.vendor_name or "", vendor_gst_number=doc.vendor_gst_number)
    vm = match_vendor(as_invoice, store.vendors())
    reasons = [i.message for i in check_vendor(as_invoice, vm) if i.severity == ERROR]
    for n, line in enumerate(doc.lines, start=1):
        if line.quantity is not None and line.unit_price is not None and not close(
                D(line.quantity) * D(line.unit_price), D(line.amount)):
            reasons.append(f"line {n}: {line.quantity} × {line.unit_price} ≠ {line.amount}")
    if not close(sum((D(x.amount) for x in doc.lines), Decimal("0")), D(doc.subtotal)):
        reasons.append("the lines do not add up to the total")
    reasons += [f"flagged by the model: {n}" for n in doc.extraction_notes]
    return (vm.vendor.vendor_id if vm.vendor else None), reasons


def import_po_document(store: Store, path: Path, reader: BaseExtractor | None, update: bool) -> Imported:
    if reader is None:
        raise ValueError("an extractor is needed to read this document")
    doc = reader.extract(path, PURCHASE_ORDER).data
    key = normalize_po(doc.po_number)
    if key is None:
        raise ValueError("no purchase order number found")
    amount = positive_amount(str(doc.subtotal if doc.subtotal is not None else ""))
    currency = currency_code(doc.currency)
    vendor_id, reasons = review_po_document(doc, store)
    outcome = store.upsert(purchase_orders_t, {
        "po_number": key, "vendor_id": vendor_id, "amount_before_tax": amount, "currency": currency,
        "status": "TO_CONFIRM" if reasons else "OPEN", "source": path.name}, update)
    if reasons and outcome in ("created", "updated"):
        outcome = "to_confirm"
    return Imported("purchase_order", key, outcome, "; ".join(reasons))


def import_path(store: Store, path: Path, reader: BaseExtractor | None = None, update: bool = False) -> list[Imported]:
    """Import one file, or every CSV and document directly inside a folder."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    files = config.list_files(path)
    report: list[Imported] = []

    tables = [(p, *read_csv(p)) for p in files if p.suffix.lower() == ".csv"]
    known = set()
    for kind, columns, key, importer in CSV_KINDS:
        for p, header, rows in tables:
            if p in known or not columns <= header:
                continue
            known.add(p)
            for row in rows:
                try:
                    report.append(importer(store, row, p.name, update))
                except ValueError as exc:
                    report.append(Imported(kind, row.get(key) or "?", "invalid", f"{p.name}: {exc}"))
    report += [Imported("file", p.name, "invalid", f"unrecognized columns: {', '.join(sorted(h))}")
               for p, h, _ in tables if p not in known]

    for p in files:
        if config.is_document(p):
            try:
                report.append(import_po_document(store, p, reader, update))
            except (ValueError, ExtractionError) as exc:
                report.append(Imported("file", p.name, "invalid", str(exc)))
                if getattr(exc, "fatal", False):
                    break
    return report
