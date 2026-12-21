"""Canadian provinces, United States, discounts and shipping."""

from datetime import date

import pytest

from invoice_agent.schema import Invoice
from invoice_agent.validation import normalize_invoice, validate_invoice

TODAY = date(2026, 12, 20)


def make(when="2026-10-05", subtotal=1000.0, total=None, **kw) -> Invoice:
    taxes = sum(kw.get(k) or 0 for k in ("gst_amount", "qst_amount", "hst_amount", "pst_amount", "sales_tax_amount"))
    extra = (kw.get("shipping_amount") or 0) - (kw.get("discount_amount") or 0)
    return Invoice(**{"vendor_name": "V", "invoice_number": "1", "invoice_date": when, "subtotal": subtotal,
                      "vendor_gst_number": "812345678RT0001", "vendor_qst_number": "1212345678TQ0001",
                      "total": round(subtotal + extra + taxes, 2) if total is None else total, **kw})


def codes(i):
    return {x.code for x in validate_invoice(i, TODAY)}


@pytest.mark.parametrize("taxes", [
    {"gst_amount": 50.0},                         # Alberta, territories
    {"gst_amount": 50.0, "pst_amount": 70.0},     # British Columbia, Manitoba
    {"gst_amount": 50.0, "pst_amount": 60.0},     # Saskatchewan
    {"gst_amount": 50.0, "qst_amount": 99.75},    # Quebec
    {"hst_amount": 130.0}, {"hst_amount": 140.0}, {"hst_amount": 150.0},
])
def test_every_canadian_regime_is_accepted(taxes):
    assert codes(make(**taxes)) == set()


@pytest.mark.parametrize("taxes, code", [
    ({"gst_amount": 50.0, "pst_amount": 80.0}, "PST_MISMATCH"),
    ({"pst_amount": 70.0}, "TAX_REGIME"), ({"qst_amount": 99.75}, "TAX_REGIME"),
    ({"hst_amount": 130.0, "gst_amount": 50.0}, "TAX_REGIME"), ({"hst_amount": 130.0, "pst_amount": 70.0}, "TAX_REGIME"),
    ({"gst_amount": 50.0, "pst_amount": 70.0, "qst_amount": 99.75}, "TAX_REGIME"),
    ({"gst_amount": 50.0, "sales_tax_amount": 80.0}, "TAX_REGIME"),
    ({"hst_amount": 100.0}, "HST_MISMATCH"), ({"sales_tax_amount": 88.75}, "US_SALES_TAX"),
    ({"gst_amount": -50.0}, "GST_MISMATCH"), ({"gst_amount": 50.0, "pst_amount": -70.0}, "PST_MISMATCH"),
])
def test_wrong_taxes_need_review(taxes, code):
    assert code in codes(make(**taxes))


def test_zero_taxes_printed_on_the_invoice_are_the_same_as_none():
    assert codes(make(hst_amount=130.0, gst_amount=0.0, pst_amount=0.0, qst_amount=0.0)) == set()


def test_nova_scotia_rate_depends_on_the_date():
    assert "HST_MISMATCH" in codes(make(when="2025-03-31", hst_amount=140.0))
    assert codes(make(when="2025-04-01", hst_amount=140.0)) == set()


def test_discount_and_shipping_are_part_of_the_taxed_amount():
    # 1000 - 100 + 50 = 950
    assert codes(make(discount_amount=100.0, shipping_amount=50.0, gst_amount=47.5, qst_amount=94.76)) == set()
    assert "GST_MISMATCH" in codes(make(discount_amount=100.0, shipping_amount=50.0, gst_amount=50.0, qst_amount=94.76))


def test_subtotal_printed_after_the_discount():
    lines = [{"description": "a", "quantity": 1, "unit_price": 1000.0, "amount": 1000.0}]
    i = make(subtotal=900.0, discount_amount=100.0, line_items=lines, gst_amount=45.0, total=945.0)
    assert codes(i) == set() and i.net_amount == 900.0


@pytest.mark.parametrize("field", ["discount_amount", "shipping_amount"])
def test_negative_discount_or_shipping_needs_review(field):
    assert "NEGATIVE_AMOUNT" in codes(make(**{field: -10.0}))


def test_discount_larger_than_the_goods_needs_review():
    assert "NON_POSITIVE_AMOUNT" in codes(make(discount_amount=2000.0, total=-1000.0))


@pytest.mark.parametrize("raw, clean", [
    ("81234 5678 rt 0001", "812345678RT0001"), ("812345678-RT-0001", "812345678RT0001"), (" ", None)])
def test_tax_numbers_are_cleaned(raw, clean):
    i = make(vendor_gst_number=raw)
    normalize_invoice(i)
    assert i.vendor_gst_number == clean


@pytest.mark.parametrize("raw, clean", [("cad", "CAD"), ("$ CAD", "CAD"), ("US$", "USD"), ("USD$", "USD"), ("C$", "CAD")])
def test_currency_is_cleaned(raw, clean):
    i = make(currency=raw)
    normalize_invoice(i)
    assert i.currency == clean


@pytest.mark.parametrize("raw", ["$", "", "dollars"])
def test_unclear_currency_needs_review(raw):
    i = make(currency=raw)
    normalize_invoice(i)
    assert "CURRENCY_UNCLEAR" in codes(i)
