"""Matching against reference data: vendors and purchase orders.

- Vendor: first by GST number (reliable identifier), otherwise by fuzzy
  matching of the name after normalization (accents, legal suffixes,
  "St" → "Saint"...).
- Purchase order: exists, status, consistent vendor and currency, amount not
  exceeded by all its invoices together.
- No purchase order: accepted for small amounts from known vendors.
"""

from __future__ import annotations

import csv
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from rapidfuzz import fuzz

from . import config
from .schema import Invoice
from .validation import ERROR, WARNING, D, Issue, fmt

LEGAL_SUFFIXES = r"\b(inc|incorporee|ltee|ltd|limitee|limited|llc|corp|corporation|enr|senc|cie|co)\b\.?"
ABBREVIATIONS = {r"\bst\b": "saint", r"\bste\b": "sainte", r"\bmtl\b": "montreal", r"\b&\b": "et"}


def normalize_name(name: str) -> str:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[-'’.,]", " ", s)
    for pat, rep in ABBREVIATIONS.items():
        s = re.sub(pat, rep, s)
    s = re.sub(LEGAL_SUFFIXES, " ", s)
    return re.sub(r"\s+", " ", s).strip()


@dataclass
class Vendor:
    vendor_id: str
    name: str
    gst_number: str
    qst_number: str
    province: str
    po_required: str = "no"  # "yes": never accept an invoice without a PO


@dataclass
class VendorMatch:
    vendor: Vendor | None
    score: float
    method: str  # "gst_number" | "fuzzy_name" | "none"


@dataclass
class PurchaseOrder:
    po_number: str
    vendor_id: str
    amount_before_tax: Decimal
    status: str
    currency: str = "CAD"


def load_vendors(path: Path | None = None) -> list[Vendor]:
    path = path or config.DATA_DIR / "vendors.csv"
    with open(path, encoding="utf-8") as f:
        return [Vendor(**row) for row in csv.DictReader(f)]


def load_purchase_orders(path: Path | None = None) -> dict[str, PurchaseOrder]:
    path = path or config.DATA_DIR / "purchase_orders.csv"
    with open(path, encoding="utf-8") as f:
        return {
            r["po_number"]: PurchaseOrder(r["po_number"], r["vendor_id"], Decimal(r["amount_before_tax"]), r["status"],
                                          r["currency"])
            for r in csv.DictReader(f)
        }


def name_score(a: str | None, b: str | None) -> float:
    """Similarity of two vendor names after normalization (0-100)."""
    return fuzz.token_sort_ratio(normalize_name(a or ""), normalize_name(b or ""))


def match_vendor(inv: Invoice, vendors: list[Vendor]) -> VendorMatch:
    if inv.vendor_gst_number:
        for v in vendors:
            if v.gst_number and v.gst_number == inv.vendor_gst_number:
                return VendorMatch(v, 100.0, "gst_number")
    best, best_score = None, 0.0
    for v in vendors:
        score = name_score(inv.vendor_name, v.name)
        if score > best_score:
            best, best_score = v, score
    if best and best_score >= config.VENDOR_MATCH_REVIEW:
        return VendorMatch(best, best_score, "fuzzy_name")
    return VendorMatch(None, best_score, "none")


def check_vendor(inv: Invoice, m: VendorMatch) -> list[Issue]:
    issues: list[Issue] = []
    if m.vendor is None:
        issues.append(Issue("UNKNOWN_VENDOR", ERROR,
                            f"\"{inv.vendor_name}\" not in the vendor file (best score {m.score:.0f}/100)",
                            "vendor_name"))
        return issues
    if m.method == "fuzzy_name" and m.score < config.VENDOR_MATCH_AUTO:
        issues.append(Issue("VENDOR_TO_CONFIRM", ERROR,
                            f"\"{inv.vendor_name}\" matched to \"{m.vendor.name}\" with a score of {m.score:.0f}/100",
                            "vendor_name"))
    if m.method == "gst_number" and name_score(inv.vendor_name, m.vendor.name) < config.VENDOR_MATCH_REVIEW:
        issues.append(Issue("VENDOR_NAME_CONFLICT", ERROR,
                            f"GST number belongs to \"{m.vendor.name}\" but the invoice says \"{inv.vendor_name}\"",
                            "vendor_name"))
    elif normalize_name(inv.vendor_name or "") != normalize_name(m.vendor.name):
        issues.append(Issue("VENDOR_NAME_MISMATCH", WARNING,
                            f"Name on invoice \"{inv.vendor_name}\" ≠ vendor record \"{m.vendor.name}\" ({m.method})",
                            "vendor_name"))
    if inv.vendor_gst_number and m.vendor.gst_number and inv.vendor_gst_number != m.vendor.gst_number:
        issues.append(Issue("GST_NUMBER_MISMATCH", ERROR,
                            f"Invoice GST number {inv.vendor_gst_number} ≠ vendor record {m.vendor.gst_number}",
                            "vendor_gst_number"))
    if m.vendor.province == "QC" and inv.gst_amount and inv.qst_amount is None:
        issues.append(Issue("QST_MISSING", ERROR, "Quebec vendor billed GST but no QST", "qst_amount"))
    if inv.vendor_qst_number and m.vendor.qst_number and inv.vendor_qst_number != m.vendor.qst_number:
        issues.append(Issue("QST_NUMBER_MISMATCH", ERROR,
                            f"Invoice QST number {inv.vendor_qst_number} ≠ vendor record {m.vendor.qst_number}",
                            "vendor_qst_number"))
    return issues


def normalize_po(po_number: str | None) -> str | None:
    return (po_number or "").strip().upper() or None


def check_purchase_order(inv: Invoice, vendor: Vendor | None, pos: dict[str, PurchaseOrder],
                         already_billed: Decimal = Decimal("0")) -> list[Issue]:
    """already_billed: subtotals already approved, on this PO or, without a PO, for this vendor recently."""
    po_number = normalize_po(inv.po_number)
    if po_number is None:
        return check_without_po(inv, vendor, already_billed)
    po = pos.get(po_number)
    if po is None:
        return [Issue("PO_UNKNOWN", ERROR, f"Purchase order {inv.po_number} not found", "po_number")]
    issues: list[Issue] = []
    if po.status != "OPEN":
        issues.append(Issue("PO_CLOSED", ERROR, f"Purchase order {po.po_number} has status {po.status}", "po_number"))
    if vendor and po.vendor_id != vendor.vendor_id:
        issues.append(Issue("PO_OTHER_VENDOR", ERROR,
                            f"{po.po_number} belongs to vendor {po.vendor_id}, not {vendor.vendor_id}",
                            "po_number"))
    if inv.currency.upper() != po.currency:
        issues.append(Issue("PO_CURRENCY_MISMATCH", ERROR,
                            f"Invoice in {inv.currency}, {po.po_number} in {po.currency}", "currency"))
    elif inv.subtotal is not None:
        limit = po.amount_before_tax * (1 + config.PO_OVERRUN_TOLERANCE)
        if already_billed + D(inv.subtotal) > limit:
            issues.append(Issue("PO_EXCEEDED", ERROR,
                                f"Subtotal {fmt(D(inv.subtotal))} + already approved {fmt(already_billed)} > "
                                f"authorized amount {fmt(po.amount_before_tax)} on {po.po_number}", "subtotal"))
    return issues


def check_without_po(inv: Invoice, vendor: Vendor | None, already_billed: Decimal) -> list[Issue]:
    """Small purchases from known vendors do not need a PO; everything else does."""
    limit = config.NO_PO_LIMIT
    if vendor is None:
        reason = "unknown vendor"
    elif vendor.po_required == "yes":
        reason = f"{vendor.name} requires one"
    elif inv.currency.upper() != "CAD":
        reason = f"the no-PO limit is in CAD, invoice in {inv.currency}"
    elif inv.subtotal is None:
        reason = "amount before tax unknown"
    elif already_billed + D(inv.subtotal) > limit:
        reason = (f"subtotal {fmt(D(inv.subtotal))} + {fmt(already_billed)} approved without a PO in the last "
                  f"{config.NO_PO_WINDOW_DAYS} days > {fmt(limit)}")
    else:
        return [Issue("NO_PO_ACCEPTED", WARNING, f"No purchase order, within the {fmt(limit)} limit", "po_number")]
    return [Issue("PO_MISSING", ERROR, f"No purchase order number on the invoice: {reason}", "po_number")]
