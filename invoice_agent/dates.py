"""What does a printed date mean? "03/04/2026" is 3 April or 4 March depending on who writes it.

The model copies the date as printed; this module lists every possible reading, then uses the other
date on the invoice and the vendor's known habit to choose. If two readings remain, a human decides.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date

from .schema import Invoice
from .validation import ERROR, WARNING, Issue

DMY, MDY, YMD, ANY = "DMY", "MDY", "YMD", "ANY"  # ANY: only one way to read it
ORDERS = (DMY, MDY, YMD)

_NAMES = [("jan", "janv", "january", "janvier"), ("feb", "fev", "fevr", "february", "fevrier"), ("mar", "mars", "march"),
          ("apr", "avr", "april", "avril"), ("may", "mai"), ("jun", "june", "juin"), ("jul", "juil", "july", "juillet"),
          ("aug", "august", "aout"), ("sep", "sept", "september", "septembre"), ("oct", "october", "octobre"),
          ("nov", "november", "novembre"), ("dec", "december", "decembre")]
MONTHS = {name: i for i, names in enumerate(_NAMES, start=1) for name in names}


def _date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d) if 2000 <= y <= 2099 else None
    except ValueError:
        return None


def _short_year(yy: int) -> int:
    """Two-digit years are only accepted close to today (0 otherwise, which is not a valid year)."""
    year = 2000 + yy
    return year if -10 <= year - date.today().year <= 5 else 0


def _found(**options: date | None) -> dict[str, date]:
    return {k: v for k, v in options.items() if v}


def readings(text: str | None) -> dict[str, date]:
    """Every possible reading of a printed date, by order of its parts."""
    s = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[t ]+\d{1,2}:\d{2}.*$", "", s).strip()  # time of day
    if m := re.fullmatch(r"(20\d\d)(\d\d)(\d\d)", s):
        return _found(ANY=_date(int(m[1]), int(m[2]), int(m[3])))

    months = [MONTHS[w] for w in re.findall(r"[a-z]+", s) if w in MONTHS]
    numbers = re.findall(r"\d+", s)
    if months:
        if len(months) != 1 or len(numbers) != 2:
            return {}
        a, b = numbers
        if len(a) == 4 or len(b) == 4:
            year, day = (a, b) if len(a) == 4 else (b, a)
            return _found(ANY=_date(int(year), months[0], int(day)))
        return _found(DMY=_date(_short_year(int(b)), months[0], int(a)),
                      YMD=_date(_short_year(int(a)), months[0], int(b)))

    m = re.fullmatch(r"\D*(\d{1,4})\s*[-/. ]\s*(\d{1,2})\s*[-/. ]\s*(\d{1,4})\D*", s)
    if not m:
        return {}
    a, b, c = m.groups()
    x, y, z = int(a), int(b), int(c)
    if len(a) == 4 and len(c) <= 2:  # year first: year-month-day, or year-day-month if that is the only way
        return _found(ANY=_date(x, y, z) or _date(x, z, y))
    if len(a) <= 2 and len(c) == 4:
        return _found(DMY=_date(z, y, x), MDY=_date(z, x, y))
    if len(a) <= 2 and len(c) <= 2:
        return _found(DMY=_date(_short_year(z), y, x), MDY=_date(_short_year(z), x, y),
                      YMD=_date(_short_year(x), y, z))
    return {}


def _choose(first: dict, second: dict, habit: str | None) -> set[tuple[date | None, date | None]]:
    """Possible (invoice date, due date) pairs, assuming both are written in the same order."""
    pairs = {}
    for order in ORDERS:
        a, b = first.get(order, first.get(ANY)), second.get(order, second.get(ANY))
        if (first and not a) or (second and not b) or (a and b and b < a):
            continue
        pairs[order] = (a, b)
    if habit in pairs:
        return {pairs[habit]}
    # No order fits both dates: read each one alone.
    return set(pairs.values()) or {(a, None) for a in first.values()}


def resolve(inv: Invoice, habit: str | None = None) -> list[Issue]:
    """Set invoice_date and due_date from the printed text. Can be called again safely."""
    issues: list[Issue] = []
    first, second = readings(inv.invoice_date_text), readings(inv.due_date_text)
    if inv.invoice_date and not first:
        issues.append(Issue("DATE_UNVERIFIED", ERROR, f"Invoice date {inv.invoice_date} read by the model, but the "
                            f"printed text is missing or unclear: {inv.invoice_date_text!r}", "invoice_date"))
    if inv.due_date and not second:
        issues.append(Issue("DATE_UNVERIFIED", WARNING, f"Due date {inv.due_date} not verified, printed text: "
                            f"{inv.due_date_text!r}", "due_date"))
    pairs = _choose(first, second, habit)
    for i, (name, text) in enumerate((("invoice_date", inv.invoice_date_text), ("due_date", inv.due_date_text))):
        options = {p[i] for p in pairs if p[i]}
        if len(options) > 1:
            issues.append(Issue("DATE_AMBIGUOUS", ERROR, f"\"{text}\" can be "
                                + " or ".join(sorted(map(str, options))), name))
        elif options:
            value, before = str(options.pop()), getattr(inv, name)
            if before and before != value:
                issues.append(Issue("DATE_REINTERPRETED", WARNING,
                                    f"\"{text}\" means {value}, the model had read {before}", name))
            setattr(inv, name, value)
    return issues
