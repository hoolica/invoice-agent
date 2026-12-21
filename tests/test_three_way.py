"""Three-way match: what was ordered, what was received, what is billed."""

import json

import pytest

from invoice_agent.extractors import RECEIPT, BaseExtractor, MockExtractor
from invoice_agent.importing import import_path
from invoice_agent.pipeline import APPROVED, REVIEW, Pipeline
from invoice_agent.schema import Invoice
from invoice_agent.three_way import find_line
from test_controls import ANY_FILE, check, record

FILES = {
    "vendors.csv": "vendor_id,name,gst_number,province\nV1,Alpha inc.,111111111RT0001,AB\n",
    "po.csv": "po_number,vendor_id,amount_before_tax,receipt_required\nPO-1,V1,1000,yes\nPO-2,V1,1000,no\nPO-3,V1,1000,yes\n",
    "lines.csv": "po_number,line_no,description,quantity,unit_price\n"
                 "PO-1,1,\"Gants de nitrile, boîte de 100\",20,10.00\nPO-1,2,Étagère en acier 72 po,2,300.00\n"
                 "PO-2,1,Entretien (heures),10,80.00\n",
    "receipts.csv": "receipt_number,po_number,line_no,quantity,received_on\nR-1,PO-1,1,15,2026-10-01\n",
}


@pytest.fixture
def folder(tmp_path):
    d = tmp_path / "in"
    d.mkdir()
    for name, text in FILES.items():
        (d / name).write_text(text, encoding="utf-8")
    return d


@pytest.fixture
def pipeline(empty_store, folder):
    assert {r.outcome for r in import_path(empty_store, folder)} == {"created"}
    return Pipeline(MockExtractor(), empty_store, write_results=False)


GLOVES = "Gants de nitrile, boîte de 100"


def invoice(*items, po="PO-1", number="F-1"):
    lines = [{"description": d, "quantity": q, "unit_price": p, "amount": round((q or 1) * p, 2)} for d, q, p in items]
    subtotal = round(sum(x["amount"] for x in lines), 2)
    gst = round(subtotal * 0.05, 2)
    return Invoice(vendor_name="Alpha inc.", vendor_gst_number="111111111RT0001", invoice_number=number,
                   invoice_date="2026-10-05", invoice_date_text="2026-10-05", po_number=po, line_items=lines,
                   subtotal=subtotal, gst_amount=gst, total=round(subtotal + gst, 2))


def test_billed_within_received_is_approved(pipeline):
    assert check(pipeline, invoice((GLOVES, 15, 10.0))) == (APPROVED, set())


def test_billed_more_than_received_needs_review(pipeline):
    """Ordered 20, received 15, billed 20."""
    assert check(pipeline, invoice((GLOVES, 20, 10.0))) == (REVIEW, {"NOT_RECEIVED"})


def test_nothing_received_yet_needs_review(pipeline):
    assert check(pipeline, invoice(("Étagère en acier 72 po", 1, 300.0))) == (REVIEW, {"NOT_RECEIVED"})


def test_partial_invoices_add_up(pipeline):
    record(pipeline, invoice((GLOVES, 10, 10.0)))
    assert check(pipeline, invoice((GLOVES, 5, 10.0), number="F-2"))[0] == APPROVED
    assert check(pipeline, invoice((GLOVES, 6, 10.0), number="F-2")) == (REVIEW, {"NOT_RECEIVED"})


def test_same_item_on_two_lines_of_one_invoice_adds_up(pipeline):
    assert check(pipeline, invoice((GLOVES, 10, 10.0), (GLOVES, 10, 10.0))) == (REVIEW, {"NOT_RECEIVED"})


def test_rejected_and_waiting_invoices_do_not_use_up_the_quantity(pipeline):
    record(pipeline, invoice((GLOVES, 15, 10.0)), status=REVIEW)
    assert check(pipeline, invoice((GLOVES, 15, 10.0), number="F-2"))[0] == APPROVED


def test_receiving_more_than_ordered_does_not_allow_billing_more(pipeline, folder):
    (folder / "receipts.csv").write_text("receipt_number,po_number,line_no,quantity,received_on\nR-2,PO-1,1,50,2026-10-02\n")
    import_path(pipeline.store, folder / "receipts.csv")
    assert check(pipeline, invoice((GLOVES, 20, 10.0)))[0] == APPROVED
    assert "QUANTITY_ABOVE_ORDER" in check(pipeline, invoice((GLOVES, 21, 10.0)))[1]


@pytest.mark.parametrize("price, expected", [(9.0, set()), (10.2, set()), (10.21, {"PRICE_ABOVE_PO"})])
def test_unit_price_against_the_order(pipeline, price, expected):
    assert check(pipeline, invoice((GLOVES, 10, price)))[1] == expected


def test_item_never_ordered_needs_review(pipeline):
    assert check(pipeline, invoice((GLOVES, 1, 10.0), ("Machine à café", 1, 90.0))) == (REVIEW, {"ITEM_NOT_ORDERED"})


def test_line_without_quantity_needs_review(pipeline):
    assert "LINE_QUANTITY_MISSING" in check(pipeline, invoice((GLOVES, None, 100.0)))[1]


@pytest.mark.parametrize("quantity", [0, -5])
def test_zero_or_negative_quantity_cannot_hide_behind_another_line(pipeline, quantity):
    status, codes = check(pipeline, invoice((GLOVES, 20, 10.0), (GLOVES, quantity, 10.0)))
    assert status == REVIEW and "LINE_QUANTITY_MISSING" in codes


def test_services_are_compared_with_the_order_only(pipeline):
    assert check(pipeline, invoice(("Entretien (heures)", 10, 80.0), po="PO-2")) == (APPROVED, set())
    assert "QUANTITY_ABOVE_ORDER" in check(pipeline, invoice(("Entretien (heures)", 11, 80.0), po="PO-2"))[1]


def test_receipt_required_but_order_has_no_lines(pipeline):
    assert check(pipeline, invoice((GLOVES, 1, 10.0), po="PO-3")) == (REVIEW, {"PO_WITHOUT_LINES"})


def test_invoice_without_lines_cannot_be_matched(pipeline):
    assert "INVOICE_WITHOUT_LINES" in check(pipeline, invoice(po="PO-1").model_copy(
        update={"subtotal": 100.0, "gst_amount": 5.0, "total": 105.0}))[1]


# --- Finding the right order line ---

class Line:
    def __init__(self, line_no, description, unit_price=1.0):
        self.line_no, self.description, self.unit_price = line_no, description, unit_price


@pytest.mark.parametrize("billed, expected", [
    ("GANTS DE NITRILE BOITE DE 100", 1), ("Gants nitrile, boîte 100", 1), ("Boulon M8 x 20", 2), ("Boulon M10 x 20", 3),
    ("Boulon M12 x 20", None), ("Gants de nitrile, boîte de 200", None), ("Café", None), ("", None),
])
def test_find_line(billed, expected):
    lines = [Line(1, GLOVES), Line(2, "Boulon M8 x 20"), Line(3, "Boulon M10 x 20")]
    found = find_line(billed, 1.0, lines)
    assert (found.line_no if found else None) == expected


def test_identical_descriptions_are_told_apart_by_price():
    lines = [Line(1, "Papier", 5.0), Line(2, "Papier", 9.0)]
    assert find_line("Papier", 9.0, lines).line_no == 2


# --- Receipts ---

def test_receipt_import_is_idempotent(pipeline, folder):
    assert {r.outcome for r in import_path(pipeline.store, folder)} == {"unchanged"}


@pytest.mark.parametrize("line", ["R-9,PO-404,1,5,2026-10-01", "R-9,PO-1,9,5,2026-10-01", "R-9,PO-1,1,-5,2026-10-01",
                                  "R-9,PO-1,1,5,03/04/2026", "R-9,PO-1,x,5,2026-10-01", ",PO-1,1,5,2026-10-01"])
def test_bad_receipt_is_refused(pipeline, folder, line):
    (folder / "r.csv").write_text("receipt_number,po_number,line_no,quantity,received_on\n" + line + "\n")
    assert [r.outcome for r in import_path(pipeline.store, folder / "r.csv")] == ["invalid"]


class SlipReader(BaseExtractor):
    name = model = "fake"

    def __init__(self, **changes):
        self.answer = json.dumps({"receipt_number": "BL-7", "po_number": "po-1", "received_date_text": "2026-10-03",
                                  "lines": [{"description": "Gants nitrile boîte 100", "quantity": 5}],
                                  "extraction_notes": [], **changes})

    def _call(self, pdf_bytes, prompt):
        return self.answer, 1, 1


def read_slip(pipeline, folder, **changes):
    (folder / "bl.pdf").write_bytes(b"%PDF-")
    return import_path(pipeline.store, folder / "bl.pdf", SlipReader(**changes), kind=RECEIPT)


def test_receipt_document_adds_to_what_was_received(pipeline, folder):
    assert [r.outcome for r in read_slip(pipeline, folder)] == ["created"]
    assert check(pipeline, invoice((GLOVES, 20, 10.0)))[0] == APPROVED  # 15 + 5
    assert [r.outcome for r in read_slip(pipeline, folder)] == ["unchanged"]


@pytest.mark.parametrize("changes", [
    {"po_number": "PO-404"}, {"receipt_number": None}, {"lines": []}, {"received_date_text": "03/04/2026"},
    {"lines": [{"description": "Gants nitrile boîte 100", "quantity": 5}, {"description": "Inconnu", "quantity": 1}]},
    {"lines": [{"description": "Gants nitrile boîte 100", "quantity": -5}]}, {"extraction_notes": ["quantité floue"]},
])
def test_doubtful_receipt_document_stores_nothing(pipeline, folder, changes):
    assert [r.outcome for r in read_slip(pipeline, folder, **changes)] == ["invalid"]
    assert check(pipeline, invoice((GLOVES, 16, 10.0)))[0] == REVIEW


def test_order_document_keeps_its_lines(pipeline, folder):
    class PoReader(SlipReader):
        def __init__(self):
            self.answer = json.dumps({"po_number": "PO-9", "vendor_name": "Alpha inc.", "lines": [
                {"description": "Vis", "quantity": 4, "unit_price": 2.0, "amount": 8.0}], "subtotal": 8.0})
    (folder / "po9.pdf").write_bytes(b"%PDF-")
    import_path(pipeline.store, folder / "po9.pdf", PoReader())
    assert check(pipeline, invoice(("Vis", 4, 2.0), po="PO-9")) == (REVIEW, {"NOT_RECEIVED"})
    assert ANY_FILE.exists()
