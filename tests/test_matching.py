from invoice_agent.matching import (
    check_purchase_order,
    load_purchase_orders,
    load_vendors,
    match_vendor,
    normalize_name,
)
from invoice_agent.schema import Invoice

VENDORS = load_vendors()
POS = load_purchase_orders()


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
    v1 = VENDORS[0]
    assert check_purchase_order(inv(po_number="PO-1001", subtotal=1000.0), v1, POS) == []
    assert check_purchase_order(inv(po_number="PO-1001", subtotal=1520.0), v1, POS) == []  # 2 % tolerance
    codes = lambda **kw: {i.code for i in check_purchase_order(inv(**kw), v1, POS)}  # noqa: E731
    assert codes(po_number="PO-1001", subtotal=1600.0) == {"PO_EXCEEDED"}
    assert codes(po_number="PO-9999") == {"PO_UNKNOWN"}
    assert codes(po_number=None) == {"PO_MISSING"}
    assert "PO_OTHER_VENDOR" in codes(po_number="PO-1002", subtotal=10.0)
    assert "PO_CLOSED" in codes(po_number="PO-1005", subtotal=10.0)
