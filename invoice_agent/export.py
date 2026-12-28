"""Export of the invoices ready for the books: CSV for a spreadsheet or an accounting import, JSON for an integration.

No accounting software has one import format in common: these files are generic. One row per invoice,
or one row per line; the id column is stable, so an import can tell what it already has.
"""

from __future__ import annotations

import csv
import io
import json
from decimal import Decimal

from .storage import MODES, Store

INVOICE_COLUMNS = (
    "id", "vendor_id", "vendor_name", "vendor_address", "vendor_gst_number", "vendor_qst_number",
    "invoice_number", "invoice_date", "due_date", "po_number", "currency",
    "subtotal", "discount_amount", "shipping_amount", "gst_amount", "qst_amount", "hst_amount", "pst_amount",
    "sales_tax_amount", "total", "file_name", "processed_at",
)
LINE_COLUMNS = ("invoice_id", "vendor_name", "invoice_number", "invoice_date", "currency",
                "line_no", "description", "quantity", "unit_price", "amount")
AMOUNTS = {"subtotal", "discount_amount", "shipping_amount", "gst_amount", "qst_amount", "hst_amount", "pst_amount",
           "sales_tax_amount", "total", "amount"}
UNITS = {"quantity", "unit_price"}
FORMULA = ("=", "+", "-", "@", "\t", "\r")  # how a spreadsheet recognizes a formula


def ready(store: Store, mode: str) -> list[dict]:
    """Invoices ready to go to the books in one mode: marked Ready (extraction) or Approved (verification)."""
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r} (choices: {', '.join(MODES)})")
    rows = store.query("""SELECT t.id, t.file_name, t.processed_at, i.vendor_id, i.data_json
                          FROM invoices i JOIN transactions t ON t.id = i.transaction_id
                          WHERE i.status = 'APPROVED' AND t.mode = :m ORDER BY t.id""", m=mode)
    return [{"id": r["id"], "file_name": r["file_name"], "processed_at": str(r["processed_at"])[:19],
             "vendor_id": r["vendor_id"], **json.loads(r["data_json"])} for r in rows]


def cell(column: str, value) -> str:
    """Text as the spreadsheet must show it. What comes from a document never becomes a formula."""
    if value is None:
        return ""
    if column in AMOUNTS:
        return f"{Decimal(repr(float(value))).quantize(Decimal('0.01')):f}"
    if column in UNITS:
        return f"{Decimal(repr(float(value))).quantize(Decimal('0.0001')).normalize():f}"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    return "'" + text if text.startswith(FORMULA) else text


def _csv(columns: tuple, rows) -> str:
    out = io.StringIO()
    out.write("\ufeff")  # UTF-8 mark: Excel reads the accents right
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(columns)
    for r in rows:
        w.writerow([cell(c, r.get(c)) for c in columns])
    return out.getvalue()


def invoices_csv(rows: list[dict]) -> str:
    return _csv(INVOICE_COLUMNS, rows)


def lines_csv(rows: list[dict]) -> str:
    return _csv(LINE_COLUMNS, ({"invoice_id": r["id"], **{k: r.get(k) for k in LINE_COLUMNS[1:5]},
                                "line_no": n, **line}
                               for r in rows for n, line in enumerate(r.get("line_items") or [], 1)))


def as_json(rows: list[dict]) -> str:
    return json.dumps(rows, ensure_ascii=False, indent=2)
