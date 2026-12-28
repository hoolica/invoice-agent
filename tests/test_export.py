"""Export for any accounting tool: CSV a spreadsheet opens as is, JSON for an integration."""

import csv
import io
import json

import pytest

from invoice_agent import config
from invoice_agent.export import INVOICE_COLUMNS, LINE_COLUMNS, as_json, invoices_csv, lines_csv, ready
from invoice_agent.extractors import MockExtractor
from invoice_agent.pipeline import EXTRACT, VERIFY, Pipeline

FILES = sorted((config.DATA_DIR / "invoices").glob("*.pdf"))


def table(text: str) -> list[dict]:
    assert text.startswith("\ufeff")  # Excel then reads the accents right
    return list(csv.DictReader(io.StringIO(text[1:])))


@pytest.fixture
def extracted(store):
    p = Pipeline(MockExtractor(), store, write_results=False)
    for f in FILES:
        p.process(f, mode=EXTRACT)
    return store


def test_only_ready_invoices_of_the_mode(extracted):
    assert [r["file_name"][:2] for r in ready(extracted, EXTRACT)] == ["01", "03", "04", "07", "08"]
    assert ready(extracted, VERIFY) == []


def test_one_row_per_invoice(extracted):
    rows = table(invoices_csv(ready(extracted, EXTRACT)))
    assert tuple(rows[0]) == INVOICE_COLUMNS
    first = rows[0]
    assert first["vendor_name"] == "Fournitures de bureau Laval inc."
    assert first["vendor_address"] == "455 boul. des Laurentides, Laval (Québec) H7G 2V1"
    assert (first["invoice_number"], first["invoice_date"], first["due_date"]) == ("FBL-2026-0412", "2026-10-05", "2026-11-04")
    assert (first["subtotal"], first["gst_amount"], first["qst_amount"], first["hst_amount"], first["total"]) == (
        "1019.96", "51.00", "101.74", "", "1172.70")
    assert first["id"].isdigit() and first["vendor_id"] == "V001"


def test_one_row_per_line(extracted):
    rows = table(lines_csv(ready(extracted, EXTRACT)))
    assert tuple(rows[0]) == LINE_COLUMNS
    first = rows[0]
    assert (first["line_no"], first["description"], first["quantity"], first["unit_price"], first["amount"]) == (
        "1", "Papier 8½ x 11, caisse de 10 rames", "20", "8.5", "170.00")
    by_invoice = {}
    for r in rows:
        by_invoice.setdefault(r["invoice_id"], []).append(r)
    for inv in ready(extracted, EXTRACT):  # every line, of every ready invoice
        assert len(by_invoice.get(str(inv["id"]), [])) == len(inv["line_items"])


def test_json_has_everything(extracted):
    data = json.loads(as_json(ready(extracted, EXTRACT)))
    assert data[0]["total"] == 1172.7 and data[0]["line_items"][0]["amount"] == 170.0
    assert data[0]["id"] == ready(extracted, EXTRACT)[0]["id"]


HOSTILE = ['=HYPERLINK("http://x","clic")', "+1+1", "-2+3", "@SUM(A1)", "\t=1", "\r=1"]


@pytest.mark.parametrize("text", HOSTILE)
def test_text_from_an_invoice_never_becomes_a_formula(text):
    row = {"id": 1, "file_name": text, "processed_at": "2026-12-28 10:00:00", "vendor_id": None,
           "vendor_name": text, "invoice_number": text, "currency": "CAD", "subtotal": -5.0, "total": -5.0,
           "line_items": [{"description": text, "quantity": -1.0, "unit_price": 5.0, "amount": -5.0}]}
    for text_out in (invoices_csv([row]), lines_csv([row])):
        for r in table(text_out):
            for column, value in r.items():
                if column in ("vendor_name", "invoice_number", "file_name", "description"):
                    assert value == "'" + text
    first = table(invoices_csv([row]))[0]
    assert (first["subtotal"], first["total"]) == ("-5.00", "-5.00")  # a credit stays a number
    assert table(lines_csv([row]))[0]["quantity"] == "-1"


def test_nothing_to_export():
    assert table(invoices_csv([])) == [] and table(lines_csv([])) == [] and json.loads(as_json([])) == []


def test_quantities_keep_four_decimals_without_noise():
    row = {"id": 1, "vendor_name": "A", "currency": "CAD",
           "line_items": [{"description": "x", "quantity": 2.5, "unit_price": 0.6234, "amount": 1.56},
                          {"description": "y", "quantity": 100.0, "unit_price": None, "amount": 10.0}]}
    rows = table(lines_csv([row]))
    assert [(r["quantity"], r["unit_price"]) for r in rows] == [("2.5", "0.6234"), ("100", "")]
