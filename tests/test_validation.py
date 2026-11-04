from datetime import date

from invoice_agent.schema import Invoice, LineItem
from invoice_agent.validation import validate_invoice

TODAY = date(2026, 10, 26)


def make(**overrides) -> Invoice:
    base = dict(
        vendor_name="Fournitures de bureau Laval inc.",
        vendor_gst_number="812345678RT0001",
        vendor_qst_number="1212345678TQ0001",
        invoice_number="FBL-1",
        invoice_date="2026-10-05",
        due_date="2026-11-04",
        po_number="PO-1001",
        line_items=[LineItem(description="Papier", quantity=10, unit_price=10.0, amount=100.0)],
        subtotal=100.0,
        gst_amount=5.0,
        qst_amount=9.98,
        total=114.98,
    )
    base.update(overrides)
    return Invoice(**base)


def codes(inv):
    return {i.code for i in validate_invoice(inv, today=TODAY)}


def test_clean_invoice_has_no_issue():
    assert codes(make()) == set()


def test_wrong_qst_rate_is_detected():
    # old 9.5 % rate instead of 9.975 %
    assert "QST_MISMATCH" in codes(make(qst_amount=9.50, total=114.50))


def test_rounding_within_tolerance_is_accepted():
    assert "QST_MISMATCH" not in codes(make(qst_amount=9.97, total=114.97))


def test_lines_not_matching_subtotal():
    assert "LINES_SUBTOTAL_MISMATCH" in codes(make(subtotal=120.0, gst_amount=6.0, qst_amount=11.97, total=137.97))


def test_line_math_error():
    bad = [LineItem(description="X", quantity=3, unit_price=10.0, amount=100.0)]
    assert "LINE_MATH_ERROR" in codes(make(line_items=bad))


def test_total_mismatch():
    assert "TOTAL_MISMATCH" in codes(make(total=150.0))


def test_hst_13_percent_ontario_is_valid():
    inv = make(gst_amount=None, qst_amount=None, hst_amount=13.0, total=113.0, vendor_qst_number=None)
    assert codes(inv) == set()


def test_hst_and_qst_together_is_incoherent():
    inv = make(gst_amount=None, hst_amount=13.0, total=122.98)
    assert "HST_AND_QST" in codes(inv)


def test_malformed_tax_numbers():
    c = codes(make(vendor_gst_number="81234RT1", vendor_qst_number="124567890TQ001"))
    assert {"GST_NUMBER_INVALID", "QST_NUMBER_INVALID"} <= c


def test_tax_charged_without_registration_number():
    assert "QST_NUMBER_MISSING" in codes(make(vendor_qst_number=None))


def test_dates():
    assert "DUE_BEFORE_INVOICE_DATE" in codes(make(due_date="2026-09-01"))
    assert "FUTURE_DATE" in codes(make(invoice_date="2027-01-01", due_date="2027-02-01"))
    assert "INVALID_DATE" in codes(make(invoice_date="05/10/2026"))


def test_missing_required_fields():
    assert "MISSING_FIELD" in codes(make(invoice_number=None))


def test_model_notes_become_warnings():
    issues = validate_invoice(make(extraction_notes=["Total partiellement illisible"]), today=TODAY)
    assert [i.severity for i in issues] == ["WARNING"]
