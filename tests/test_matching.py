from decimal import Decimal

from invoice_agent.matching import (
    PurchaseOrder,
    Vendor,
    check_purchase_order,
    match_vendor,
    normalize_name,
)
from invoice_agent.schema import Invoice

VENDORS = [
    Vendor("V001", "Fournitures de bureau Laval inc.", "812345678RT0001", "1212345678TQ0001", "QC"),
    Vendor("V002", "Plomberie Saint-Hubert inc.", "823456789RT0001", "1223456789TQ0001", "QC"),
    Vendor("V003", "Imprimerie Rive-Nord ltée", "834567890RT0001", "1234567890TQ0001", "QC"),
]
PO = PurchaseOrder("PO-1001", "V001", Decimal("1500"), "OPEN")


def inv(**kw) -> Invoice:
    return Invoice(**{"vendor_name": "X", **kw})


def test_normalize_name():
    assert normalize_name("Plomberie St-Hubert Inc.") == "plomberie saint hubert"
    assert normalize_name("Imprimerie Rive-Nord ltée") == "imprimerie rive nord"


def test_match_by_tax_number_wins():
    m = match_vendor(inv(vendor_name="Completely different name", vendor_gst_number="823456789RT0001"), VENDORS)
    assert m.vendor.vendor_id == "V002" and m.method == "gst_number"


def test_fuzzy_match_on_abbreviated_name():
    m = match_vendor(inv(vendor_name="Plomberie St-Hubert"), VENDORS)
    assert m.vendor.vendor_id == "V002" and m.method == "fuzzy_name" and m.score >= 90


def test_fuzzy_match_with_typo():
    m = match_vendor(inv(vendor_name="Imprimrie Rive Nord"), VENDORS)
    assert m.vendor.vendor_id == "V003"


def test_unknown_vendor():
    m = match_vendor(inv(vendor_name="Services Informatiques Zénith"), VENDORS)
    assert m.vendor is None and m.method == "none"


def test_po_checks():
    def codes(po=PO, **kw):
        return {i.code for i in check_purchase_order(inv(**kw), VENDORS[0], po)}
    assert codes(po_number="PO-1001", subtotal=1000.0) == set()
    assert codes(po_number="PO-1001", subtotal=1520.0) == set()  # 2 % tolerance
    assert codes(po_number="PO-1001", subtotal=1600.0) == {"PO_EXCEEDED"}
    assert codes(None, po_number="PO-9999") == {"PO_UNKNOWN"}
    assert codes(None, po_number=None) == {"PO_MISSING"}
    assert codes(PurchaseOrder("P", "V002", Decimal(100), "OPEN"), po_number="P", subtotal=10.0) == {"PO_OTHER_VENDOR"}
    assert codes(PurchaseOrder("P", "V001", Decimal(100), "CLOSED"), po_number="P", subtotal=10.0) == {"PO_CLOSED"}
    assert codes(PurchaseOrder("P", None, Decimal(100), "TO_CONFIRM"), po_number="P", subtotal=9.0) == {"PO_CLOSED"}
