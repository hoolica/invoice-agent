"""Database rules: duplicates, concurrency, idempotence, reset protection."""

import threading
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from invoice_agent import config
from invoice_agent.extractors import MockExtractor
from invoice_agent.pipeline import Pipeline
from invoice_agent.storage import Store, normalize_url

DOC = config.DATA_DIR / "invoices" / "01_fournitures_laval.pdf"


def row(**kw):
    return {"vendor_id": "V001", "vendor_name": "Laval", "vendor_gst_number": None, "invoice_number": "A-1",
            "invoice_date": None, "po_number": None, "currency": "CAD", "net_amount": 10.0, "total": 10.0,
            "status": "APPROVED", "issues": [], "data": {}, **kw}


def tx(store, **kw):
    return {**Pipeline(MockExtractor(), store).new_tx(DOC), "status": "APPROVED", **kw}


@pytest.mark.parametrize("other", ["A-1", " a-1 ", "A 1", "A1", "a/1"])
def test_same_invoice_number_written_differently_is_a_duplicate(store, other):
    store.save(tx(store), row())
    assert store.find_duplicate("V001", "Laval", None, other)


def test_different_invoice_numbers_are_not_duplicates(store):
    store.save(tx(store), row())
    assert store.find_duplicate("V001", "Laval", None, "A-11") is None
    assert store.find_duplicate("V002", "Laval", None, "A-1") is None


def test_unknown_vendors_are_compared_by_tax_number_then_name(store):
    store.save(tx(store), row(vendor_id=None, vendor_name="Zénith inc.", vendor_gst_number="111111111RT0001"))
    assert store.find_duplicate(None, "Autre nom", "111111111RT0001", "A-1")
    store.save(tx(store), row(vendor_id=None, vendor_name="Sans Numéro inc."))
    assert store.find_duplicate(None, "sans numero", None, "A-1")


def test_rejected_invoice_can_be_sent_again(store):
    store.save(tx(store, status="REJECTED"), row(status="REJECTED"))
    assert store.find_duplicate("V001", "Laval", None, "A-1") is None


def test_database_itself_refuses_two_live_copies(store):
    """Last line of defence, even if the code forgets to check."""
    store.save(tx(store), row())
    with pytest.raises(IntegrityError):
        store.save(tx(store), row(invoice_number="a 1"))
    assert store.query("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 1  # nothing half-written


def test_same_run_saved_twice_is_logged_once(store):
    first = store.save(tx(store, run_id="r1"), row())
    assert store.save(tx(store, run_id="r1"), row()) == first
    assert store.query("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == 1


def test_amounts_add_up_to_the_cent(store):
    for i in range(30):
        store.save(tx(store), row(invoice_number=f"N{i}", net_amount=0.1, po_number="PO-1001"))
    assert store.approved_on_po("PO-1001") == Decimal("3.00")


def test_concurrent_copies_only_one_goes_through(store_url, store):
    """Eight workers process the same invoice at the same instant."""
    barrier, statuses = threading.Barrier(8), []

    def work():
        s = Store(store_url)
        p = Pipeline(MockExtractor(), s, write_results=False)
        barrier.wait()
        statuses.append(p.process(DOC)["status"])
        s.close()

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(statuses) == ["APPROVED"] + ["REJECTED"] * 7


@pytest.mark.parametrize("url, expected", [
    ("postgres://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ("postgresql://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ("sqlite:///x.db", "sqlite:///x.db"),
])
def test_database_url_forms(url, expected):
    assert normalize_url(url) == expected


def test_reset_is_refused_on_a_remote_database():
    with pytest.raises(ValueError, match="local"):
        Store("postgresql://u:p@db.example.com/prod", create=False).reset()


def test_password_never_appears_in_the_display_name():
    assert "secret" not in Store("postgresql://u:secret@db.example.com/prod", create=False).label
