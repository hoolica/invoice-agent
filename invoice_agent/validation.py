"""Deterministic business rules. The LLM reads, the code checks."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal

from . import config, taxes
from .schema import Invoice

CRITICAL = "CRITICAL"   # rejected
ERROR = "ERROR"        # human review
WARNING = "WARNING"  # still approved

GST_NUMBER_RE = re.compile(r"^\d{9}RT\d{4}$")
QST_NUMBER_RE = re.compile(r"^\d{10}TQ\d{4}$")


@dataclass
class Issue:
    code: str
    severity: str
    message: str
    field: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def D(x) -> Decimal | None:
    return None if x is None else Decimal(str(x))


def close(a: Decimal, b: Decimal, tol: Decimal = config.AMOUNT_TOLERANCE) -> bool:
    return abs(a - b) <= tol


def fmt(x: Decimal) -> str:
    return f"${x:.2f}"


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


CURRENCIES = {"CA": "CAD", "C": "CAD", "US": "USD", "CAD": "CAD", "USD": "USD"}


def normalize_invoice(inv: Invoice) -> None:
    """Clean presentation details the model may have left. Never touches an amount."""
    for f in ("vendor_gst_number", "vendor_qst_number"):
        setattr(inv, f, re.sub(r"[\W_]", "", getattr(inv, f) or "").upper() or None)
    letters = re.sub(r"[^A-Z]", "", inv.currency.upper())
    inv.currency = CURRENCIES.get(letters, letters)


def matches(amount: Decimal, base: Decimal, rates) -> bool:
    return any(close((base * r).quantize(Decimal("0.01")), amount) for r in rates)


def percent(rates) -> str:
    return " or ".join(f"{(r * 100).normalize():f} %" for r in rates)


def validate_invoice(inv: Invoice, today: date | None = None) -> list[Issue]:
    today = today or date.today()
    issues: list[Issue] = []

    # 1. Required fields
    # subtotal is required too: without it, taxes, total and PO amount cannot be checked
    for f in ("vendor_name", "invoice_number", "invoice_date", "subtotal", "total"):
        value = getattr(inv, f)
        if value is None or (isinstance(value, str) and not re.search(r"[^\W_]", value)):
            issues.append(Issue("MISSING_FIELD", ERROR, f"Missing required field: {f}", f))

    for f in ("subtotal", "net_amount", "total"):
        value = getattr(inv, f)
        if value is not None and value <= 0:
            issues.append(Issue("NON_POSITIVE_AMOUNT", ERROR,
                                f"{f} is {fmt(D(value))}: credit note or reading error?", f))

    # 2. Dates
    inv_date, due = parse_date(inv.invoice_date), parse_date(inv.due_date)
    if inv.invoice_date and not inv_date:
        issues.append(Issue("INVALID_DATE", ERROR, f"Unreadable invoice date: {inv.invoice_date}", "invoice_date"))
    if inv.due_date and not due:
        issues.append(Issue("INVALID_DATE", ERROR, f"Unreadable due date: {inv.due_date}", "due_date"))
    if inv_date and inv_date > today + timedelta(days=1):
        issues.append(Issue("FUTURE_DATE", ERROR, f"Invoice date in the future: {inv_date}", "invoice_date"))
    if inv_date and due and due < inv_date:
        issues.append(Issue("DUE_BEFORE_INVOICE_DATE", ERROR, "Due date is before the invoice date", "due_date"))

    # 3. Line items
    for i, li in enumerate(inv.line_items, start=1):
        if li.quantity is not None and li.unit_price is not None:
            expected = (D(li.quantity) * D(li.unit_price)).quantize(Decimal("0.01"))
            if not close(expected, D(li.amount)):
                issues.append(Issue("LINE_MATH_ERROR", ERROR,
                                    f"Line {i}: {li.quantity} × {li.unit_price} = {fmt(expected)}, "
                                    f"billed {fmt(D(li.amount))}", "line_items"))

    subtotal, net = D(inv.subtotal), D(inv.net_amount)
    for f in ("discount_amount", "shipping_amount"):
        if (getattr(inv, f) or 0) < 0:
            issues.append(Issue("NEGATIVE_AMOUNT", ERROR, f"{f} is negative: {getattr(inv, f)}", f))
    if inv.line_items and subtotal is not None:
        lines_sum = sum((D(li.amount) for li in inv.line_items), Decimal("0"))
        discount, shipping = D(inv.discount_amount or 0), D(inv.shipping_amount or 0)
        if not any(close(lines_sum - d + s, subtotal) for d in (0, discount) for s in (0, shipping)):
            issues.append(Issue("LINES_SUBTOTAL_MISMATCH", ERROR,
                                f"Sum of lines ({fmt(lines_sum)}) does not match the "
                                f"subtotal ({fmt(subtotal)})", "subtotal"))

    # 4. Taxes, on the amount after discount and shipping. A zero printed on the invoice means no such tax.
    gst, qst, hst, pst, us_tax = (D(x) if x else None for x in (
        inv.gst_amount, inv.qst_amount, inv.hst_amount, inv.pst_amount, inv.sales_tax_amount))
    if net is not None:
        on = inv_date or today
        for code, name, amount, rates, field in (
                ("GST_MISMATCH", "GST", gst, [taxes.GST], "gst_amount"),
                ("QST_MISMATCH", "QST", qst, [taxes.QST], "qst_amount"),
                ("HST_MISMATCH", "HST", hst, taxes.hst_rates(on), "hst_amount"),
                ("PST_MISMATCH", "PST", pst, sorted(set(taxes.PST.values())), "pst_amount")):
            if amount is not None and not matches(amount, net, rates):
                billed = f" (≈ {(amount / net * 100).quantize(Decimal('0.001'))} %)" if net else ""
                issues.append(Issue(code, ERROR, f"{name} billed {fmt(amount)}{billed} on {fmt(net)}, "
                                    f"expected {percent(rates)}", field))
        if not any((gst, hst, us_tax)) and net > 0 and not (qst or pst):
            issues.append(Issue("NO_TAX", WARNING, "No GST/HST billed: exempt or small supplier?", "gst_amount"))
    if (hst and (gst or qst or pst)) or (qst and pst) or ((qst or pst) and not (gst or hst)) or (
            us_tax and (gst or qst or hst or pst)):
        billed = [n for n, v in (("GST", gst), ("QST", qst), ("HST", hst), ("PST", pst), ("US sales tax", us_tax)) if v]
        issues.append(Issue("TAX_REGIME", ERROR, f"No province bills this combination: {' + '.join(billed)}"))
    if us_tax:
        issues.append(Issue("US_SALES_TAX", ERROR, f"US sales tax billed {fmt(us_tax)}: usually not due on goods "
                            "delivered in Canada", "sales_tax_amount"))

    # 5. Total
    total = D(inv.total)
    if net is not None and total is not None:
        expected_total = net + sum((t for t in (gst, qst, hst, pst, us_tax) if t is not None), Decimal("0"))
        if not close(expected_total, total):
            issues.append(Issue("TOTAL_MISMATCH", ERROR,
                                f"Total billed {fmt(total)}, amount before tax + taxes = {fmt(expected_total)}", "total"))

    # 6. Tax numbers (needed to claim ITCs/ITRs)
    if inv.vendor_gst_number and not GST_NUMBER_RE.match(inv.vendor_gst_number):
        issues.append(Issue("GST_NUMBER_INVALID", ERROR,
                            f"Malformed GST/HST number: {inv.vendor_gst_number}", "vendor_gst_number"))
    if inv.vendor_qst_number and not QST_NUMBER_RE.match(inv.vendor_qst_number):
        issues.append(Issue("QST_NUMBER_INVALID", ERROR,
                            f"Malformed QST number: {inv.vendor_qst_number}", "vendor_qst_number"))
    if (gst or hst) and not inv.vendor_gst_number:
        issues.append(Issue("GST_NUMBER_MISSING", ERROR, "GST/HST billed without a registration number", "vendor_gst_number"))
    if qst and not inv.vendor_qst_number:
        issues.append(Issue("QST_NUMBER_MISSING", ERROR, "QST billed without a registration number", "vendor_qst_number"))

    # 7. Other
    if not re.fullmatch(r"[A-Z]{3}", inv.currency):
        issues.append(Issue("CURRENCY_UNCLEAR", ERROR, f"Currency not recognized: {inv.currency!r}", "currency"))
    elif inv.currency != "CAD":
        issues.append(Issue("FOREIGN_CURRENCY", WARNING, f"Invoice in {inv.currency}", "currency"))
    for note in inv.extraction_notes:
        issues.append(Issue("EXTRACTION_NOTE", WARNING, f"Flagged by the model: {note}"))

    return issues
