"""Random and hostile invoices: the pipeline never crashes, and never approves something it should not."""

import json
from datetime import date, timedelta
from decimal import Decimal

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from invoice_agent import config, review
from invoice_agent.dates import readings, resolve
from invoice_agent.extractors import BaseExtractor
from invoice_agent.importing import import_path, parse_amount
from invoice_agent.pipeline import Pipeline
from invoice_agent.schema import Invoice
from invoice_agent.storage import Store, receipts_t

DOC = config.DATA_DIR / "invoices" / "01_fournitures_laval.pdf"
BASE = json.loads((config.DATA_DIR / "expected" / "01_fournitures_laval.json").read_text(encoding="utf-8"))
SLOW_OK = settings(max_examples=300, deadline=None, suppress_health_check=list(HealthCheck))

text = st.one_of(st.none(), st.text(max_size=30), st.sampled_from(
    ["", " ", "\x00", "PO-1001", "po-1002 ", "PO-1005", "N/A", "'; DROP TABLE invoices;--", "2026-02-30", "2026-10-05",
     "812345678RT0001", "Fournitures de bureau Laval inc.", "USD", "cad", "03/04/2026", "5 oct. 2026", "\u202e001", "9" * 400]))
number = st.one_of(st.none(), st.floats(allow_nan=True, allow_infinity=True), st.integers(-10**14, 10**14),
                   st.sampled_from([0, -0.0, 0.004, 1019.96, 51.0, 101.74, 1172.7, 499.99, 500.01, 1e300]))
line = st.fixed_dictionaries({"description": st.text(max_size=5), "quantity": number, "unit_price": number,
                              "amount": number})
TEXT_FIELDS = ["vendor_name", "vendor_gst_number", "vendor_qst_number", "invoice_number", "invoice_date", "due_date",
               "po_number", "currency", "bill_to_name", "invoice_date_text", "due_date_text"]
TAX_FIELDS = ["gst_amount", "qst_amount", "hst_amount", "pst_amount", "sales_tax_amount"]
NUMBER_FIELDS = ["subtotal", "discount_amount", "shipping_amount", "total", *TAX_FIELDS]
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
    d = {k: Decimal(str(v or 0)) for k, v in d.items()}
    taxes = sum(d[k] for k in TAX_FIELDS)
    lines = sum(Decimal(str(x["amount"])) for x in r["data"]["line_items"])
    net = d["total"] - taxes  # what is really paid before tax, whatever the subtotal says
    assert net > 0 and d["discount_amount"] >= 0 and d["shipping_amount"] >= 0
    if lines:
        assert abs(lines - d["discount_amount"] + d["shipping_amount"] - net) <= Decimal("0.06")
    assert r["vendor"]["id"] and (r["data"]["invoice_number"] or "").strip()
    assert r["data"]["currency"].strip().upper() == "CAD"
    assert net <= Decimal("0.05") + (1530 if (r["data"]["po_number"] or "").strip() else 500)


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


# --- Dates ---

STYLES = {"DMY": "%d/%m/%Y", "MDY": "%m/%d/%Y", "ISO": "%Y-%m-%d", "SLASH": "%Y/%m/%d", "WORDS": "%d %B %Y",
          "US_WORDS": "%B %d, %Y", "SHORT": "%d-%b-%y"}


@SLOW_OK
@given(st.dates(date(2020, 1, 1), date(2029, 12, 31)), st.integers(0, 90), st.sampled_from(sorted(STYLES)),
       st.sampled_from([None, "DMY", "MDY", "YMD"]))
def test_a_date_is_never_silently_wrong(day, delay, style, habit):
    """Whatever the style: either the right date, or an explicit doubt. A habit may only be wrong
    when it contradicts how this very invoice was written."""
    due = day + timedelta(days=delay)
    inv = Invoice(vendor_name="V", invoice_date_text=day.strftime(STYLES[style]), due_date_text=due.strftime(STYLES[style]))
    issues = {i.code for i in resolve(inv, habit)}
    if (habit and style in ("DMY", "MDY") and habit != style) or (style == "SHORT" and habit == "YMD"):
        return
    if "DATE_AMBIGUOUS" not in issues:
        assert inv.invoice_date == str(day), (inv.invoice_date_text, inv.due_date_text)


@SLOW_OK
@given(st.text(max_size=25))
def test_any_text_can_be_offered_as_a_date(s):
    assert all(isinstance(d, date) for d in readings(s).values())


# --- Three-way match ---

@SLOW_OK
@given(st.lists(st.one_of(
    st.tuples(st.just("receive"), st.integers(1, 2), st.integers(1, 40)),
    st.tuples(st.just("bill"), st.lists(st.tuples(st.integers(1, 2), st.integers(1, 40), st.sampled_from([0.9, 1, 1.02, 1.05])),
                                        min_size=1, max_size=3))), max_size=12))
def test_never_pays_for_more_than_ordered_and_received(events):
    """Any sequence of deliveries and invoices, in any order."""
    ordered = {1: ("Nitrile safety gloves, box of 100", 60, 12.40), 2: ('Steel shelving unit 72"', 3, 649.00)}
    store = memory_store()
    with store.transaction() as c:
        c.execute(receipts_t.delete())
    received = {1: 0, 2: 0}
    for n, (what, *args) in enumerate(events):
        if what == "receive":
            line_no, qty = args
            received[line_no] += qty
            store.upsert(receipts_t, {"receipt_number": f"R{n}", "po_number": "PO-1004", "line_no": line_no, "quantity": qty})
            continue
        lines = [{"description": ordered[k][0], "quantity": q, "unit_price": round(ordered[k][2] * f, 2),
                  "amount": round(q * round(ordered[k][2] * f, 2), 2)} for k, q, f in args[0]]
        subtotal = round(sum(x["amount"] for x in lines), 2)
        hst = float(round(Decimal(str(subtotal)) * Decimal("0.13"), 2))
        inv = {"vendor_name": "Northbridge Industrial Supply Ltd.", "vendor_gst_number": "845678901RT0001",
               "invoice_number": f"N{n}", "invoice_date": "2026-10-12", "invoice_date_text": "2026-10-12",
               "po_number": "PO-1004", "line_items": lines, "subtotal": subtotal, "hst_amount": hst,
               "total": round(subtotal + hst, 2)}
        Pipeline(Answers(json.dumps(inv)), store, write_results=False).process(DOC)
        for line in store.order_lines("PO-1004"):
            assert line.billed <= min(ordered[line.line_no][1], received[line.line_no])
    assert store.approved_on_po("PO-1004") <= Decimal("5100")


# --- Human review and memory ---

ACTIONS = st.lists(st.one_of(
    st.tuples(st.just("process"), st.sampled_from(["A-1", "a1", "0044871", "F-2041", None]),
              st.sampled_from(["PO-1001", "PO-9999", None]), st.sampled_from(["03/04/2026", "05/06/2026", "2026-10-05"])),
    st.tuples(st.sampled_from(["approve", "reject", "recheck"]), st.integers(1, 8)),
    st.tuples(st.just("correct"), st.integers(1, 8), st.sampled_from(["invoice_number", "po_number", "invoice_date", "total",
                                                                      "vendor_name", "currency", "subtotal"]),
              st.sampled_from(["A-1", "F-2041", "PO-1001", "2026-04-03", "2026-03-04", "1172.70", "", "USD", "-5", "x"])),
), max_size=14)


@SLOW_OK
@given(ACTIONS)
def test_any_sequence_of_reviews_keeps_the_books_right(actions):
    """People may do anything in any order: no crash, no double payment, statuses always in step."""
    store = memory_store()
    for what, *args in actions:
        if what == "process":
            number, po, printed = args
            answer = {**BASE, "invoice_number": number, "po_number": po, "invoice_date_text": printed, "due_date_text": None,
                      "due_date": None, "invoice_date": None}
            Pipeline(Answers(json.dumps(answer)), store, write_results=False).process(DOC)
            continue
        p = Pipeline(BaseExtractor(), store)
        try:
            if what == "correct":
                review.correct(p, args[0], {args[1]: args[2]})
            else:
                getattr(review, what)(p, args[0])
        except ValueError:
            pass  # refused with an explanation
    rows = store.query("SELECT i.*, t.status AS tx_status FROM invoices i JOIN transactions t ON t.id = i.transaction_id")
    assert all(r["status"] == r["tx_status"] for r in rows)
    live = [(r["vendor_key"], r["invoice_key"]) for r in rows if r["status"] != "REJECTED" and r["invoice_key"]]
    assert len(live) == len(set(live))
    for r in rows:
        by_human = '"HUMAN_DECISION"' in r["issues_json"]
        if r["status"] == "APPROVED" and not by_human:
            assert not any(i["severity"] in ("ERROR", "CRITICAL") for i in json.loads(r["issues_json"]))
