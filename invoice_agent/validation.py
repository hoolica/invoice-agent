"""Deterministic business rules. The LLM reads, the code checks."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal

from . import config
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


def validate_invoice(inv: Invoice, today: date | None = None) -> list[Issue]:
    today = today or date.today()
    issues: list[Issue] = []

    # 1. Required fields
    # subtotal is required too: without it, taxes, total and PO amount cannot be checked
    for f in ("vendor_name", "invoice_number", "invoice_date", "subtotal", "total"):
        if getattr(inv, f) in (None, ""):
            issues.append(Issue("MISSING_FIELD", ERROR, f"Missing required field: {f}", f))

    for f in ("subtotal", "total"):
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

    subtotal = D(inv.subtotal)
    if inv.line_items and subtotal is not None:
        lines_sum = sum((D(li.amount) for li in inv.line_items), Decimal("0"))
        if not close(lines_sum, subtotal):
            issues.append(Issue("LINES_SUBTOTAL_MISMATCH", ERROR,
                                f"Sum of lines ({fmt(lines_sum)}) does not match the "
                                f"subtotal ({fmt(subtotal)})", "subtotal"))

    # 4. Taxes
    gst, qst, hst = D(inv.gst_amount), D(inv.qst_amount), D(inv.hst_amount)
    if subtotal is not None:
        if gst is not None:
            exp = (subtotal * config.GST_RATE).quantize(Decimal("0.01"))
            if not close(exp, gst):
                issues.append(Issue("GST_MISMATCH", ERROR,
                                    f"GST billed {fmt(gst)}, expected {fmt(exp)} (5 % of {fmt(subtotal)})", "gst_amount"))
        if qst is not None:
            exp = (subtotal * config.QST_RATE).quantize(Decimal("0.01"))
            if not close(exp, qst):
                rate = (qst / subtotal * 100).quantize(Decimal("0.001")) if subtotal else Decimal("0")
                issues.append(Issue("QST_MISMATCH", ERROR,
                                    f"QST billed {fmt(qst)} (≈ {rate} %), expected {fmt(exp)} (9.975 %)", "qst_amount"))
        if hst is not None:
            ok = any(close((subtotal * r).quantize(Decimal("0.01")), hst) for r in (Decimal("0.13"), Decimal("0.15")))
            if not ok:
                issues.append(Issue("HST_MISMATCH", ERROR,
                                    f"HST billed {fmt(hst)} matches neither 13 % nor 15 %", "hst_amount"))
        if gst is None and hst is None and subtotal > 0:
            issues.append(Issue("NO_TAX", WARNING,
                                "No GST/HST billed: exempt or small supplier?", "gst_amount"))
        if hst is not None and qst is not None:
            issues.append(Issue("HST_AND_QST", ERROR, "HST and QST billed together: inconsistent tax regime", "hst_amount"))

    # 5. Total
    total = D(inv.total)
    if subtotal is not None and total is not None:
        expected_total = subtotal + sum((t for t in (gst, qst, hst) if t is not None), Decimal("0"))
        if not close(expected_total, total):
            issues.append(Issue("TOTAL_MISMATCH", ERROR,
                                f"Total billed {fmt(total)}, subtotal + taxes = {fmt(expected_total)}", "total"))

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
    if inv.currency and inv.currency.upper() != "CAD":
        issues.append(Issue("FOREIGN_CURRENCY", WARNING, f"Invoice in {inv.currency}", "currency"))
    for note in inv.extraction_notes:
        issues.append(Issue("EXTRACTION_NOTE", WARNING, f"Flagged by the model: {note}"))

    return issues
