"""Controls that must never let a doubtful invoice through by default (no network)."""

import json
from datetime import timedelta

import pytest

from invoice_agent import config
from invoice_agent.extractors import MockExtractor
from invoice_agent.pipeline import APPROVED, REVIEW, Pipeline, decide
from invoice_agent.schema import Invoice
from invoice_agent.storage import now_utc, transactions_t, vendors_t

BASE = json.loads((config.DATA_DIR / "expected" / "01_fournitures_laval.json").read_text(encoding="utf-8"))
ANY_FILE = config.DATA_DIR / "invoices" / "01_fournitures_laval.pdf"


@pytest.fixture
def pipeline(store):
    return Pipeline(MockExtractor(), store, write_results=False)


def invoice(**changes) -> Invoice:
    """Invoice 01 (clean, approved) with some fields changed."""
    return Invoice(**{**BASE, **changes})


def amounts(subtotal: float) -> dict:
    """Consistent Quebec amounts for a subtotal, without line items."""
    gst, qst = round(subtotal * 0.05, 2), round(subtotal * 0.09975, 2)
    return {"line_items": [], "subtotal": subtotal, "gst_amount": gst, "qst_amount": qst,
            "total": round(subtotal + gst + qst, 2)}


def check(pipeline, inv):
    issues, _ = pipeline.check(inv)
    return decide(issues), {i.code for i in issues}


def record(pipeline, inv, status=APPROVED):
    """Log an invoice as already processed."""
    _, vm = pipeline.check(inv)
    vendor_id = vm.vendor.vendor_id if vm.vendor else None
    return pipeline.store.save({**pipeline.new_tx(ANY_FILE), "status": status},
                               pipeline.invoice_row(inv, vendor_id, status, []))


# --- Invoice rules ---

def test_missing_subtotal_needs_review(pipeline):
    status, codes = check(pipeline, invoice(subtotal=None, total=11727.0))
    assert status == REVIEW and "MISSING_FIELD" in codes


@pytest.mark.parametrize("field", ["invoice_number", "vendor_name"])
@pytest.mark.parametrize("value", ["", " ", "---", "\u200b"])
def test_field_without_any_letter_or_digit_is_missing(pipeline, field, value):
    """An invoice number made of spaces would also escape the duplicate check."""
    status, codes = check(pipeline, invoice(**{field: value}))
    assert status == REVIEW and "MISSING_FIELD" in codes


@pytest.mark.parametrize("subtotal", [-100.0, 0.0])
def test_non_positive_amount_needs_review(pipeline, subtotal):
    status, codes = check(pipeline, invoice(**amounts(subtotal)))
    assert status == REVIEW and "NON_POSITIVE_AMOUNT" in codes


def test_quebec_vendor_billing_gst_without_qst_needs_review(pipeline):
    status, codes = check(pipeline, invoice(qst_amount=None, total=1070.96))
    assert status == REVIEW and codes == {"QST_MISSING"}


# --- Vendor identity ---

def test_known_name_with_another_gst_number_needs_review(pipeline):
    status, codes = check(pipeline, invoice(vendor_gst_number="999999999RT0001"))
    assert status == REVIEW and codes == {"GST_NUMBER_MISMATCH"}


def test_known_gst_number_with_unrelated_name_needs_review(pipeline):
    status, codes = check(pipeline, invoice(vendor_name="Arnaque Totale inc."))
    assert status == REVIEW and "VENDOR_NAME_CONFLICT" in codes


def test_known_gst_number_with_similar_name_is_only_a_warning(pipeline):
    status, codes = check(pipeline, invoice(vendor_name="Fournitures bureau Laval"))
    assert status == APPROVED and codes == {"VENDOR_NAME_MISMATCH"}


# --- Purchase orders ---

def test_po_total_counts_invoices_already_approved(pipeline):
    """PO-1001 authorizes $1,500 (+2 %): $1,000 then $530 fits exactly, one more cent does not."""
    record(pipeline, invoice(invoice_number="A-1", **amounts(1000.0)))
    assert check(pipeline, invoice(invoice_number="A-2", **amounts(530.0))) == (APPROVED, set())
    assert check(pipeline, invoice(invoice_number="A-2", **amounts(530.01))) == (REVIEW, {"PO_EXCEEDED"})


def test_po_total_ignores_case_and_spaces_in_po_number(pipeline):
    record(pipeline, invoice(invoice_number="A-1", po_number=" po-1001 ", **amounts(1000.0)))
    assert "PO_EXCEEDED" in check(pipeline, invoice(invoice_number="A-2", **amounts(600.0)))[1]


def test_po_total_ignores_invoices_not_approved(pipeline):
    record(pipeline, invoice(invoice_number="A-1", **amounts(1000.0)), status=REVIEW)
    assert check(pipeline, invoice(invoice_number="A-2", **amounts(1000.0)))[0] == APPROVED


def test_currency_other_than_the_po_needs_review(pipeline):
    status, codes = check(pipeline, invoice(currency="USD", **amounts(9000.0)))
    assert status == REVIEW and "PO_CURRENCY_MISMATCH" in codes
    assert "PO_EXCEEDED" not in codes  # amounts in different currencies are not compared


# --- Invoices without a purchase order ---

def test_no_po_within_limit_is_approved(pipeline):
    assert check(pipeline, invoice(po_number=None, **amounts(500.0))) == (APPROVED, {"NO_PO_ACCEPTED"})


def test_blank_po_number_counts_as_no_po(pipeline):
    assert check(pipeline, invoice(po_number="  ", **amounts(100.0))) == (APPROVED, {"NO_PO_ACCEPTED"})


def test_no_po_above_limit_needs_review(pipeline):
    assert check(pipeline, invoice(po_number=None, **amounts(500.01))) == (REVIEW, {"PO_MISSING"})


def test_no_po_limit_applies_to_the_vendor_total(pipeline):
    """Splitting a purchase into small invoices does not get around the limit."""
    record(pipeline, invoice(invoice_number="A-1", po_number=None, **amounts(300.0)))
    assert check(pipeline, invoice(invoice_number="A-2", po_number=None, **amounts(200.0)))[0] == APPROVED
    assert check(pipeline, invoice(invoice_number="A-2", po_number=None, **amounts(200.01)))[0] == REVIEW


@pytest.mark.parametrize("days_ago, expected", [(29, REVIEW), (31, APPROVED)])
def test_no_po_total_covers_the_last_30_days(pipeline, days_ago, expected):
    tx = record(pipeline, invoice(invoice_number="A-1", po_number=None, **amounts(400.0)))
    with pipeline.store.transaction() as c:
        c.execute(transactions_t.update().where(transactions_t.c.id == tx)
                  .values(processed_at=now_utc() - timedelta(days=days_ago)))
    assert check(pipeline, invoice(invoice_number="A-2", po_number=None, **amounts(400.0)))[0] == expected


def test_no_po_total_ignores_other_vendors_and_invoices_with_po(pipeline):
    record(pipeline, invoice(invoice_number="A-1", **amounts(400.0)))
    record(pipeline, invoice(vendor_name="Imprimerie Rive-Nord ltée", vendor_gst_number="834567890RT0001",
                             vendor_qst_number="1234567890TQ0001", po_number=None, **amounts(400.0)))
    assert check(pipeline, invoice(invoice_number="A-2", po_number=None, **amounts(400.0)))[0] == APPROVED


def test_no_po_for_a_vendor_that_requires_one_needs_review(pipeline):
    with pipeline.store.transaction() as c:
        c.execute(vendors_t.update().where(vendors_t.c.vendor_id == "V001").values(po_required="yes"))
    assert check(pipeline, invoice(po_number=None, **amounts(100.0))) == (REVIEW, {"PO_MISSING"})


def test_no_po_in_foreign_currency_needs_review(pipeline):
    status, codes = check(pipeline, invoice(po_number=None, currency="USD", **amounts(100.0)))
    assert status == REVIEW and "PO_MISSING" in codes


def test_no_po_from_unknown_vendor_needs_review(pipeline):
    status, codes = check(pipeline, invoice(po_number=None, vendor_name="Inconnu", vendor_gst_number=None,
                                            **amounts(100.0)))
    assert status == REVIEW and "UNKNOWN_VENDOR" in codes


# --- Dates and provinces, with the vendor record ---

def test_ambiguous_date_needs_review(pipeline):
    status, codes = check(pipeline, invoice(invoice_date_text="03/04/2026", due_date_text=None, due_date=None))
    assert status == REVIEW and "DATE_AMBIGUOUS" in codes


def test_us_vendor_writes_the_month_first(pipeline):
    with pipeline.store.transaction() as c:
        c.execute(vendors_t.update().where(vendors_t.c.vendor_id == "V001").values(country="US"))
    inv = invoice(invoice_date_text="03/04/2026", due_date_text=None, due_date=None)
    assert "DATE_AMBIGUOUS" not in check(pipeline, inv)[1] and inv.invoice_date == "2026-03-04"


def test_nova_scotia_vendor_still_billing_the_old_rate_needs_review(pipeline):
    with pipeline.store.transaction() as c:
        c.execute(vendors_t.update().where(vendors_t.c.vendor_id == "V001").values(province="NS"))
    old = invoice(**{**amounts(1000.0), "gst_amount": None, "qst_amount": None, "hst_amount": 150.0, "total": 1150.0})
    assert "HST_OLD_RATE" in check(pipeline, old)[1]


def test_po_amount_includes_shipping_and_discount(pipeline):
    """PO-1001: $1,500 (+2 %). Goods at $1,500 plus $100 of shipping do not fit."""
    base = {"line_items": [], "subtotal": 1500.0, "shipping_amount": 100.0, "gst_amount": 80.0, "qst_amount": 159.6,
            "total": 1839.6}
    assert "PO_EXCEEDED" in check(pipeline, invoice(**base))[1]
