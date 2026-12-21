"""Random and hostile invoices: the pipeline never crashes, and never approves something it should not."""

import json
from decimal import Decimal

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from invoice_agent import config
from invoice_agent.extractors import BaseExtractor
from invoice_agent.importing import import_path, parse_amount
from invoice_agent.pipeline import Pipeline
from invoice_agent.storage import Store

DOC = config.DATA_DIR / "invoices" / "01_fournitures_laval.pdf"
BASE = json.loads((config.DATA_DIR / "expected" / "01_fournitures_laval.json").read_text(encoding="utf-8"))
SLOW_OK = settings(max_examples=300, deadline=None, suppress_health_check=list(HealthCheck))

text = st.one_of(st.none(), st.text(max_size=30), st.sampled_from(
    ["", " ", "\x00", "PO-1001", "po-1002 ", "PO-1005", "N/A", "'; DROP TABLE invoices;--", "2026-02-30", "2026-10-05",
     "812345678RT0001", "Fournitures de bureau Laval inc.", "USD", "cad", "\u202e001", "9" * 400]))
number = st.one_of(st.none(), st.floats(allow_nan=True, allow_infinity=True), st.integers(-10**14, 10**14),
                   st.sampled_from([0, -0.0, 0.004, 1019.96, 51.0, 101.74, 1172.7, 499.99, 500.01, 1e300]))
line = st.fixed_dictionaries({"description": st.text(max_size=5), "quantity": number, "unit_price": number,
                              "amount": number})
TEXT_FIELDS = ["vendor_name", "vendor_gst_number", "vendor_qst_number", "invoice_number", "invoice_date", "due_date",
               "po_number", "currency", "bill_to_name"]
NUMBER_FIELDS = ["subtotal", "gst_amount", "qst_amount", "hst_amount", "total"]
changes = st.fixed_dictionaries({}, optional={**{f: text for f in TEXT_FIELDS}, **{f: number for f in NUMBER_FIELDS},
                                              "line_items": st.lists(line, max_size=3),
                                              "extraction_notes": st.lists(st.text(max_size=9), max_size=2)})


class Answers(BaseExtractor):
    """Model that answers whatever it is told to."""
    name = model = "hostile"

    def __init__(self, answer):
        self.answer = answer

    def _call(self, pdf_bytes, prompt):
        return self.answer, 1, 1


def memory_store() -> Store:
    s = Store("sqlite://")
    import_path(s, config.DATA_DIR)
    return s


@SLOW_OK
@given(changes)
def test_random_invoice_never_crashes_and_approval_means_checked(change):
    p = Pipeline(Answers(json.dumps({**BASE, **change})), memory_store(), write_results=False)
    r = p.process(DOC)
    assert r["status"] in ("APPROVED", "NEEDS_REVIEW", "REJECTED", "FAILED")
    if r["status"] != "APPROVED":
        return
    d = {k: r["data"][k] for k in NUMBER_FIELDS}
    taxes = sum(Decimal(str(d[k] or 0)) for k in ("gst_amount", "qst_amount", "hst_amount"))
    assert d["subtotal"] > 0 and abs(Decimal(str(d["subtotal"])) + taxes - Decimal(str(d["total"]))) <= Decimal("0.02")
    assert r["vendor"]["id"] and (r["data"]["invoice_number"] or "").strip()
    assert r["data"]["currency"].strip().upper() == "CAD"
    assert d["subtotal"] <= (1530 if (r["data"]["po_number"] or "").strip() else 500)


@SLOW_OK
@given(st.one_of(st.text(max_size=80), st.recursive(st.one_of(st.none(), st.booleans(), number, text),
                 lambda c: st.one_of(st.lists(c, max_size=3), st.dictionaries(st.text(max_size=5), c, max_size=3)))
                 .map(json.dumps)))
def test_any_model_answer_is_logged_not_raised(answer):
    store = memory_store()
    assert Pipeline(Answers(answer), store, write_results=False).process(DOC)["status"] == "FAILED"
    assert store.query("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 1


@SLOW_OK
@given(st.lists(st.tuples(st.integers(1, 90000), st.booleans()), max_size=12))
def test_limits_hold_whatever_the_split(amounts):
    """However purchases are cut into invoices, approved totals stay under the PO and the no-PO limit."""
    store = memory_store()
    for n, (cents, with_po) in enumerate(amounts):
        s = Decimal(cents) / 100
        gst, qst = round(s * Decimal("0.05"), 2), round(s * Decimal("0.09975"), 2)
        inv = {**BASE, "invoice_number": f"S-{n}", "po_number": "PO-1001" if with_po else None, "line_items": [],
               "subtotal": float(s), "gst_amount": float(gst), "qst_amount": float(qst), "total": float(s + gst + qst)}
        Pipeline(Answers(json.dumps(inv)), store, write_results=False).process(DOC)
    assert store.approved_on_po("PO-1001") <= Decimal("1530")
    assert store.approved_without_po("V001", 30) <= Decimal("500")


@SLOW_OK
@given(st.text(max_size=20))
def test_parse_amount_returns_a_finite_number_or_value_error(s):
    try:
        assert parse_amount(s).is_finite()
    except ValueError:
        pass
