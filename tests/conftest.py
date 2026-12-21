"""Shared fixtures. Every test using a store runs on SQLite, and on PostgreSQL if TEST_DATABASE_URL is set."""

import os
import uuid

import pytest

from invoice_agent import config
from invoice_agent.importing import import_path
from invoice_agent.storage import Store

PG_URL = os.getenv("TEST_DATABASE_URL")


@pytest.fixture(params=["sqlite", "postgres"] if PG_URL else ["sqlite"])
def store_url(request, tmp_path):
    """Address of an empty throwaway database."""
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 't.db'}"
        return
    import psycopg

    schema = f"test_{uuid.uuid4().hex[:12]}"  # one schema per test: isolated, and safe to run in parallel
    raw = PG_URL.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(raw, autocommit=True) as c:
        c.execute(f"CREATE SCHEMA {schema}")
    yield f"{PG_URL}{'&' if '?' in PG_URL else '?'}options=-csearch_path%3D{schema}"
    with psycopg.connect(raw, autocommit=True) as c:
        c.execute(f"DROP SCHEMA {schema} CASCADE")


@pytest.fixture
def empty_store(store_url):
    s = Store(store_url)
    yield s
    s.close()


@pytest.fixture
def store(empty_store):
    """Store loaded with the demo vendors and purchase orders."""
    import_path(empty_store, config.DATA_DIR)
    return empty_store


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("invoice_agent.extractors.time.sleep", lambda s: None)
