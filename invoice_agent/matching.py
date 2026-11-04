"""Matching against reference data: vendors and purchase orders.

- Vendor: first by GST number (reliable identifier), otherwise by fuzzy
  matching of the name after normalization (accents, legal suffixes,
  "St" → "Saint"...).
- Purchase order: exists, status, consistent vendor, amount not exceeded.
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
from .validation import ERROR, WARNING, Issue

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


def load_vendors(path: Path | None = None) -> list[Vendor]:
    path = path or config.DATA_DIR / "vendors.csv"
    with open(path, encoding="utf-8") as f:
        return [Vendor(**row) for row in csv.DictReader(f)]


def load_purchase_orders(path: Path | None = None) -> dict[str, PurchaseOrder]:
    path = path or config.DATA_DIR / "purchase_orders.csv"
    with open(path, encoding="utf-8") as f:
        return {
            r["po_number"]: PurchaseOrder(r["po_number"], r["vendor_id"], Decimal(r["amount_before_tax"]), r["status"])
            for r in csv.DictReader(f)
        }


def match_vendor(inv: Invoice, vendors: list[Vendor]) -> VendorMatch:
    if inv.vendor_gst_number:
        for v in vendors:
            if v.gst_number and v.gst_number == inv.vendor_gst_number:
                return VendorMatch(v, 100.0, "gst_number")
    target = normalize_name(inv.vendor_name or "")
    best, best_score = None, 0.0
    for v in vendors:
        score = fuzz.token_sort_ratio(target, normalize_name(v.name))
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
    if normalize_name(inv.vendor_name or "") != normalize_name(m.vendor.name):
        issues.append(Issue("VENDOR_NAME_MISMATCH", WARNING,
                            f"Name on invoice \"{inv.vendor_name}\" ≠ vendor record \"{m.vendor.name}\" ({m.method})",
                            "vendor_name"))
    if inv.vendor_qst_number and m.vendor.qst_number and inv.vendor_qst_number != m.vendor.qst_number:
        issues.append(Issue("QST_NUMBER_MISMATCH", ERROR,
                            f"Invoice QST number {inv.vendor_qst_number} ≠ vendor record {m.vendor.qst_number}",
                            "vendor_qst_number"))
    return issues


def check_purchase_order(inv: Invoice, vendor: Vendor | None, pos: dict[str, PurchaseOrder]) -> list[Issue]:
    if not inv.po_number:
        return [Issue("PO_MISSING", ERROR, "No purchase order number on the invoice", "po_number")]
    po = pos.get(inv.po_number.strip().upper())
    if po is None:
        return [Issue("PO_UNKNOWN", ERROR, f"Purchase order {inv.po_number} not found", "po_number")]
    issues: list[Issue] = []
    if po.status != "OPEN":
        issues.append(Issue("PO_CLOSED", ERROR, f"Purchase order {po.po_number} has status {po.status}", "po_number"))
    if vendor and po.vendor_id != vendor.vendor_id:
        issues.append(Issue("PO_OTHER_VENDOR", ERROR,
                            f"{po.po_number} belongs to vendor {po.vendor_id}, not {vendor.vendor_id}",
                            "po_number"))
    if inv.subtotal is not None:
        limit = po.amount_before_tax * (1 + config.PO_OVERRUN_TOLERANCE)
        if Decimal(str(inv.subtotal)) > limit:
            issues.append(Issue("PO_EXCEEDED", ERROR,
                                f"Subtotal ${inv.subtotal:.2f} > authorized amount ${po.amount_before_tax:.2f} "
                                f"on {po.po_number}", "subtotal"))
    return issues
