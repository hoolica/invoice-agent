"""Three-way match, line by line: ordered ↔ received ↔ billed.

An invoice line is payable if the item was ordered, at that price, and enough units have been received
and not already paid. Orders for services (receipt_required = no) are compared with the order only.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal

from rapidfuzz import fuzz

from . import config
from .schema import Invoice
from .validation import ERROR, D, Issue, fmt

SMALL_WORDS = {"de", "du", "des", "d", "l", "la", "le", "les", "en", "a", "of", "the", "for", "pour", "and", "et", "x"}


@dataclass
class OrderLine:
    line_no: int
    description: str
    quantity: Decimal
    unit_price: Decimal
    received: Decimal = Decimal("0")
    billed: Decimal = Decimal("0")  # on invoices already approved


def words(text: str) -> list[str]:
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return [w for w in re.findall(r"[a-z0-9]+", s) if w not in SMALL_WORDS]


def find_line(description: str, unit_price, lines: list) -> object | None:
    """Order line for a description, or None when it is not clear which one.

    Words may differ a little, but numbers must be the same: an M8 bolt is not an M10 bolt.
    """
    billed = words(description)
    if not billed:
        return None

    def numbers(ws):
        return sorted(w for w in ws if any(c.isdigit() for c in w))

    scored = []
    for line in lines:
        ordered = words(line.description)
        if numbers(ordered) == numbers(billed):
            score = fuzz.token_sort_ratio(" ".join(billed), " ".join(ordered))
            if score >= config.LINE_MATCH_MIN:
                scored.append((score, line))
    if not scored:
        return None
    best = max(s for s, _ in scored)
    close_ones = [line for s, line in scored if s >= best - 3]
    if len(close_ones) > 1 and unit_price is not None:  # same wording: the price tells them apart
        close_ones = [x for x in close_ones if D(x.unit_price) == D(unit_price)] or close_ones
    return close_ones[0] if len(close_ones) == 1 else None


def link_lines(inv: Invoice, order_lines: list[OrderLine]) -> list[tuple[object, OrderLine | None]]:
    """Each invoice line with its order line (None if not found)."""
    return [(li, find_line(li.description, li.unit_price, order_lines)) for li in inv.line_items]


def check_lines(inv: Invoice, po_number: str, receipt_required: bool, order_lines: list[OrderLine]) -> list[Issue]:
    if not order_lines:
        return [Issue("PO_WITHOUT_LINES", ERROR, f"{po_number} requires a receipt but has no lines to compare with",
                      "po_number")] if receipt_required else []
    if not inv.line_items:
        return [Issue("INVOICE_WITHOUT_LINES", ERROR, f"No line to compare with {po_number}", "line_items")]
    issues: list[Issue] = []
    here: dict[int, Decimal] = {}
    for n, (li, line) in enumerate(link_lines(inv, order_lines), start=1):
        if line is None:
            issues.append(Issue("ITEM_NOT_ORDERED", ERROR, f"Line {n}: \"{li.description}\" not found on {po_number}",
                                "line_items"))
            continue
        if li.quantity is None or li.quantity <= 0:
            issues.append(Issue("LINE_QUANTITY_MISSING", ERROR, f"Line {n}: no usable quantity for "
                                f"\"{li.description}\"", "line_items"))
            continue
        price = D(li.amount) / D(li.quantity)
        if price > D(line.unit_price) * (1 + config.PRICE_TOLERANCE):
            issues.append(Issue("PRICE_ABOVE_PO", ERROR, f"Line {n}: {fmt(price)} per unit, ordered at "
                                f"{fmt(D(line.unit_price))}", "line_items"))
        here[line.line_no] = here.get(line.line_no, Decimal("0")) + D(li.quantity)
    for line in order_lines:
        if line.line_no not in here:
            continue
        total = D(line.billed) + here[line.line_no]
        counts = (f"\"{line.description}\": ordered {line.quantity:g}, received {line.received:g}, already billed "
                  f"{line.billed:g}, this invoice {here[line.line_no]:g}")
        if total > D(line.quantity):
            issues.append(Issue("QUANTITY_ABOVE_ORDER", ERROR, counts, "line_items"))
        elif receipt_required and total > D(line.received):
            issues.append(Issue("NOT_RECEIVED", ERROR, counts, "line_items"))
    return issues
