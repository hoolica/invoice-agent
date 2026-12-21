"""Dates: the code decides what a printed date means, and admits when it cannot know."""

from datetime import date

import pytest

from invoice_agent.dates import DMY, MDY, readings, resolve
from invoice_agent.schema import Invoice


@pytest.mark.parametrize("text, expected", [
    ("2026-04-03", {date(2026, 4, 3)}), ("2026/04/03", {date(2026, 4, 3)}), ("20260403", {date(2026, 4, 3)}),
    ("2026-25-12", {date(2026, 12, 25)}),                                   # year-day-month, only possible reading
    ("03/04/2026", {date(2026, 4, 3), date(2026, 3, 4)}), ("3-4-2026", {date(2026, 4, 3), date(2026, 3, 4)}),
    ("25/04/2026", {date(2026, 4, 25)}), ("04/25/2026", {date(2026, 4, 25)}), ("04.04.2026", {date(2026, 4, 4)}),
    ("5 octobre 2026", {date(2026, 10, 5)}), ("1er août 2026", {date(2026, 8, 1)}), ("Oct 5, 2026", {date(2026, 10, 5)}),
    ("5 déc. 2026", {date(2026, 12, 5)}), ("Monday, October 5th, 2026", {date(2026, 10, 5)}),
    ("05-OCT-26", {date(2026, 10, 5)}), ("2026 oct 05", {date(2026, 10, 5)}), ("LE 5 FÉVRIER 2026", {date(2026, 2, 5)}),
    ("25/12/26", {date(2026, 12, 25), date(2025, 12, 26)}),
    ("31/02/2026", set()), ("bientôt", set()), ("", set()), (None, set()), ("99/99/9999", set()), ("0/0/0", set()),
    ("5 juin", set()), ("2026", set()), ("5 mars 2026 ou 6 avril 2026", set()),
])
def test_possible_readings(text, expected):
    assert set(readings(text).values()) == expected


def inv(date_text, due_text=None, iso=None):
    return Invoice(vendor_name="X", invoice_date_text=date_text, invoice_date=iso, due_date_text=due_text)


def codes(i, order=None):
    return {x.code for x in resolve(i, order)}


def test_ambiguous_date_is_flagged_not_guessed():
    i = inv("03/04/2026", iso="2026-04-03")
    assert codes(i) == {"DATE_AMBIGUOUS"}


def test_other_date_on_the_invoice_settles_the_order():
    i = inv("03/04/2026", "25/04/2026", iso="2026-03-04")
    assert codes(i) == {"DATE_REINTERPRETED"} and i.invoice_date == "2026-04-03" and i.due_date == "2026-04-25"


def test_due_date_cannot_be_before_the_invoice_date():
    i = inv("03/04/2026", "02/05/2026")      # month first: due on 5 Feb, before 4 March
    assert codes(i) == set() and (i.invoice_date, i.due_date) == ("2026-04-03", "2026-05-02")


@pytest.mark.parametrize("order, expected", [(DMY, "2026-04-03"), (MDY, "2026-03-04")])
def test_known_vendor_habit_settles_the_order(order, expected):
    i = inv("03/04/2026")
    assert codes(i, order) == set() and i.invoice_date == expected


def test_vendor_habit_contradicted_by_the_invoice_is_not_applied():
    i = inv("25/04/2026", iso="2026-04-25")
    assert codes(i, MDY) == set() and i.invoice_date == "2026-04-25"


@pytest.mark.parametrize("text", [None, "bientôt"])
def test_date_that_code_cannot_verify_needs_review(text):
    assert codes(inv(text, iso="2026-04-03")) == {"DATE_UNVERIFIED"}


def test_resolving_twice_gives_the_same_result():
    i = inv("03/04/2026", "25/04/2026", iso="2026-03-04")
    resolve(i, None)
    assert codes(i) == set() and i.invoice_date == "2026-04-03"


def test_same_day_and_month_is_not_ambiguous():
    i = inv("04/04/2026")
    assert codes(i) == set() and i.invoice_date == "2026-04-04"
