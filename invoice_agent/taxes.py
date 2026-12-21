"""Canadian sales tax rates. They are laws, so they live in a table, never in what the agent learns.

Checked 2026-12-20: canada.ca (GST/HST calculator and rates), taxtips.ca (2026 rates).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

GST = Decimal("0.05")
QST = Decimal("0.09975")
PST = {"BC": Decimal("0.07"), "MB": Decimal("0.07"), "SK": Decimal("0.06")}
# (first day the rate applies, rate), oldest first
HST = {
    "ON": [(date(2010, 7, 1), Decimal("0.13"))],
    "NB": [(date(2016, 7, 1), Decimal("0.15"))],
    "NL": [(date(2016, 7, 1), Decimal("0.15"))],
    "PE": [(date(2016, 10, 1), Decimal("0.15"))],
    "NS": [(date(2010, 7, 1), Decimal("0.15")), (date(2025, 4, 1), Decimal("0.14"))],
}


def hst_rate(province: str | None, on: date) -> Decimal | None:
    rates = [rate for start, rate in HST.get(province or "", []) if start <= on]
    return rates[-1] if rates else None


def hst_rates(on: date) -> list[Decimal]:
    """Every HST rate in force that day. The vendor's province is not enough to pick one: the rate
    depends on where the goods are delivered."""
    return sorted({r for p in HST if (r := hst_rate(p, on))})
