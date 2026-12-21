"""Import of vendors and purchase orders from CSV files and documents."""

import json
from decimal import Decimal

import pytest

from invoice_agent.extractors import BaseExtractor
from invoice_agent.importing import import_path, parse_amount

VENDORS = "vendor_id,name,gst_number,qst_number,province,po_required\nV1,Alpha inc.,111111111RT0001,,QC,no\n"
POS = "po_number,vendor_id,amount_before_tax,status,currency\n"


@pytest.fixture
def folder(tmp_path):
    d = tmp_path / "in"
    d.mkdir()
    (d / "vendors.csv").write_text(VENDORS, encoding="utf-8")
    return d


def statuses(report):
    return [(r.key, r.outcome) for r in report]


def test_csv_import_then_same_import_changes_nothing(empty_store, folder):
    (folder / "po.csv").write_text(POS + "po-1 ,V1,1500.00,OPEN,CAD\n")
    assert statuses(import_path(empty_store, folder)) == [("V1", "created"), ("PO-1", "created")]
    assert statuses(import_path(empty_store, folder)) == [("V1", "unchanged"), ("PO-1", "unchanged")]
    assert empty_store.purchase_order("PO-1").amount_before_tax == Decimal("1500.00")


def test_changed_purchase_order_is_reported_not_overwritten(empty_store, folder):
    f = folder / "po.csv"
    f.write_text(POS + "PO-1,V1,1500,OPEN,CAD\n")
    import_path(empty_store, folder)
    f.write_text(POS + "PO-1,V1,99999,OPEN,CAD\n")
    assert statuses(import_path(empty_store, f)) == [("PO-1", "conflict")]
    assert empty_store.purchase_order("PO-1").amount_before_tax == 1500
    assert statuses(import_path(empty_store, f, update=True)) == [("PO-1", "updated")]
    assert empty_store.purchase_order("PO-1").amount_before_tax == 99999


def test_french_excel_csv(empty_store, folder):
    """Semicolons, Windows encoding, byte order mark and French numbers."""
    (folder / "vendors.csv").write_bytes(
        "vendor_id;name;province\nV2;Électricité Côté ltée;QC\n".encode("cp1252"))
    (folder / "z.csv").write_bytes(
        "\ufeffpo_number;vendor_id;amount_before_tax\nPO-2;V2;1 010,35 $\n\n".encode("utf-8"))
    import_path(empty_store, folder)
    assert empty_store.vendors()[0].name == "Électricité Côté ltée"
    assert empty_store.purchase_order("PO-2").amount_before_tax == Decimal("1010.35")


@pytest.mark.parametrize("line, reason", [
    ("PO-1,V9,100,OPEN,CAD", "V9"), ("PO-1,V1,-5,OPEN,CAD", "amount"), ("PO-1,V1,0,OPEN,CAD", "amount"),
    ("PO-1,V1,NaN,OPEN,CAD", "amount"), ("PO-1,V1,Infinity,OPEN,CAD", "amount"), ("PO-1,V1,abc,OPEN,CAD", "amount"),
    (",V1,100,OPEN,CAD", "po_number"), ("PO-1,V1,100,PEUT-ETRE,CAD", "status"), ("PO-1,V1,100,OPEN,dollars", "currency"),
    ("PO-1,V1,1e15,OPEN,CAD", "amount"),
])
def test_bad_line_is_refused_without_blocking_the_others(empty_store, folder, line, reason):
    (folder / "po.csv").write_text(POS + line + "\nPO-OK,V1,100,OPEN,CAD\n")
    report = import_path(empty_store, folder)
    assert [r.outcome for r in report] == ["created", "invalid", "created"] and reason in report[1].message
    assert empty_store.purchase_order("PO-1") is None and empty_store.purchase_order("PO-OK")


def test_same_po_twice_with_different_amounts_in_one_file(empty_store, folder):
    (folder / "po.csv").write_text(POS + "PO-1,V1,100,OPEN,CAD\nPO-1,V1,900,OPEN,CAD\n")
    assert [r.outcome for r in import_path(empty_store, folder)] == ["created", "created", "conflict"]


def test_unrecognized_csv_is_reported(empty_store, folder):
    (folder / "budget.csv").write_text("a,b\n1,2\n")
    assert ("budget.csv", "invalid") in statuses(import_path(empty_store, folder))


def test_missing_folder_is_an_error(empty_store, tmp_path):
    with pytest.raises(FileNotFoundError):
        import_path(empty_store, tmp_path / "absent")


@pytest.mark.parametrize("text, value", [
    ("1 010,35 $", "1010.35"), ("1,010.35", "1010.35"), ("$1,010", "1010"), ("1.010,35", "1010.35"),
    ("1\u202f010,35", "1010.35"), ("1010,3", "1010.3"), ("12,5", "12.5"), ("1500", "1500"),
])
def test_parse_amount(text, value):
    assert parse_amount(text) == Decimal(value)


# --- Purchase orders read from a document by the LLM ---

PO_DOC = {"po_number": "PO-7", "vendor_name": "Alpha inc.", "vendor_gst_number": None, "order_date": "2026-10-01",
          "currency": "CAD", "lines": [{"description": "Papier", "quantity": 10, "unit_price": 5.0, "amount": 50.0}],
          "subtotal": 50.0, "extraction_notes": []}


class FakeReader(BaseExtractor):
    name = model = "fake"

    def __init__(self, **changes):
        self.answer = json.dumps({**PO_DOC, **changes})

    def _call(self, pdf_bytes, prompt):
        return self.answer, 1, 1


def read(store, folder, **changes):
    (folder / "po.pdf").write_bytes(b"%PDF-")
    return import_path(store, folder, reader=FakeReader(**changes))[-1]


def test_consistent_po_document_is_open(empty_store, folder):
    assert read(empty_store, folder).outcome == "created"
    po = empty_store.purchase_order("PO-7")
    assert (po.status, po.vendor_id, po.amount_before_tax) == ("OPEN", "V1", Decimal("50.00"))


@pytest.mark.parametrize("changes", [
    {"vendor_name": "Beta ltée"}, {"subtotal": 5000.0}, {"extraction_notes": ["montant flou"]},
    {"lines": [{"description": "Papier", "quantity": 10, "unit_price": 5.0, "amount": 500.0}], "subtotal": 500.0},
    {"vendor_gst_number": "999999999RT0001"},
])
def test_doubtful_po_document_waits_for_confirmation(empty_store, folder, changes):
    r = read(empty_store, folder, **changes)
    assert r.outcome == "to_confirm" and r.message
    assert empty_store.purchase_order("PO-7").status == "TO_CONFIRM"


@pytest.mark.parametrize("changes", [{"po_number": None}, {"subtotal": None}, {"subtotal": -1.0}, {"subtotal": 1e300}])
def test_unusable_po_document_is_not_stored(empty_store, folder, changes):
    assert read(empty_store, folder, **changes).outcome == "invalid"
    assert empty_store.query("SELECT COUNT(*) AS n FROM purchase_orders")[0]["n"] == 0


def test_documents_need_a_reader(empty_store, folder):
    (folder / "po.pdf").write_bytes(b"%PDF-")
    assert import_path(empty_store, folder)[-1].outcome == "invalid"


def test_confirming_a_po_opens_it(empty_store, folder):
    read(empty_store, folder, vendor_name="Beta ltée")
    with pytest.raises(ValueError, match="vendor"):
        empty_store.confirm_purchase_order("PO-7")
    empty_store.confirm_purchase_order("PO-7", vendor_id="V1")
    assert empty_store.purchase_order("PO-7").status == "OPEN"
    with pytest.raises(ValueError):
        empty_store.confirm_purchase_order("PO-ABSENT")
