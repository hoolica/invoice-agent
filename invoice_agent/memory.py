"""What the agent remembers about a vendor.

Not a trained model: a list of corrections made by people. It helps to READ (order of the date, look of
an invoice number) and never changes a check, a tax rate or a limit. Amounts and tax numbers are not
learned. Each memory can be listed and forgotten.
"""

from __future__ import annotations

import re

from .dates import ANY, readings
from .schema import Invoice
from .validation import ERROR, Issue

LEARNED_DATES = ("invoice_date", "due_date")
LEARNED_NUMBERS = ("invoice_number", "po_number")
NOTE_MAX = 200


def shape(value: str | None) -> str | None:
    """'HRR-5520' → 'HRR-9999': the look of a number without its content."""
    return re.sub(r"\d", "9", (value or "").strip().upper()) or None


def can_learn(field: str, correct_value, printed_text: str | None) -> bool:
    if field in LEARNED_DATES:
        return _order(correct_value, printed_text) is not None
    return field in LEARNED_NUMBERS and bool(shape(correct_value))


def _order(correct_value: str | None, printed_text: str | None) -> str | None:
    """The one order of day, month and year that turns the printed text into the right date."""
    options = readings(printed_text)
    orders = [o for o, d in options.items() if str(d) == correct_value and o != ANY]
    return orders[0] if len(orders) == 1 and len(set(options.values())) > 1 else None


class VendorMemory:
    def __init__(self, corrections: list):
        self.corrections = corrections

    @property
    def date_order(self) -> str | None:
        """None if people gave contradictory answers: the date stays ambiguous."""
        orders = {_order(c["correct_value"], c["printed_text"]) for c in self.corrections if c["field"] in LEARNED_DATES}
        orders.discard(None)
        return orders.pop() if len(orders) == 1 else None

    def _numbers(self, field: str) -> tuple[set, set, set]:
        """(looks of the right values, looks of the wrong ones, wrong values themselves)."""
        rows = [c for c in self.corrections if c["field"] == field]
        return ({shape(c["correct_value"]) for c in rows}, {shape(c["read_value"]) for c in rows},
                {(c["read_value"] or "").strip().upper() for c in rows} - {""})

    def looks_wrong(self, inv: Invoice) -> list[str]:
        """Fields worth a second, better informed reading."""
        out = []
        for field in LEARNED_NUMBERS:
            right, wrong, values = self._numbers(field)
            value = getattr(inv, field)
            if right and (shape(value) not in right or shape(value) in wrong or (value or "").strip().upper() in values):
                out.append(field)
        return out

    def check(self, inv: Invoice) -> list[Issue]:
        """A mistake already corrected by a person must not go through again."""
        issues = []
        for field in LEARNED_NUMBERS:
            right, wrong, values = self._numbers(field)
            value = getattr(inv, field)
            if value and (value.strip().upper() in values or (shape(value) in wrong and shape(value) not in right)):
                issues.append(Issue("LOOKS_MISREAD", ERROR, f"{field} \"{value}\" looks like a reading mistake already "
                                    f"corrected for this vendor (expected: {', '.join(sorted(right))})", field))
        return issues

    def hints(self) -> str:
        """Added to the prompt. Looks only, no past value: the model could copy it instead of reading."""
        lines = []
        for field in LEARNED_NUMBERS:
            right, wrong, _ = self._numbers(field)
            if not right:
                continue
            text = f"- {field}: looks like {' or '.join(sorted(right))} (9 = any digit)."
            if wrong - right - {None}:
                text += f" Not the number that looks like {' or '.join(sorted(wrong - right - {None}))}."
            notes = {" ".join(c["note"].split())[:NOTE_MAX] for c in self.corrections if c["field"] == field and c["note"]}
            lines.append(" ".join([text, *sorted(notes)[:3]]))
        if not lines:
            return ""
        return ("\n\nKnown reading difficulties with this vendor, confirmed by a person:\n" + "\n".join(lines)
                + "\nRead the values on the document: never copy one from these lines.")


POSTAL = {"A": "NL", "B": "NS", "C": "PE", "E": "NB", "G": "QC", "H": "QC", "J": "QC", "K": "ON", "L": "ON", "M": "ON",
          "N": "ON", "P": "ON", "R": "MB", "S": "SK", "T": "AB", "V": "BC", "Y": "YT"}


def province_from_address(address: str | None) -> tuple[str | None, str | None]:
    """(province or state, country) from the postal code."""
    text = (address or "").upper()
    if m := re.search(r"\b([A-Z])\d[A-Z][ -]?\d[A-Z]\d\b", text):
        nunavut = re.search(r"\bX0[ABC]", text)
        province = ("NU" if nunavut else "NT") if m[1] == "X" else POSTAL.get(m[1])
        return (province, "CA") if province else (None, None)
    if m := re.search(r"\b([A-Z]{2})[ ,]+\d{5}(-\d{4})?\b", text):
        return m[1], "US"
    return None, None
