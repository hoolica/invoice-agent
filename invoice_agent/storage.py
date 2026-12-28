"""Database: reference data (vendors, purchase orders) and the log of every processed document.

Same code on SQLite (default, nothing to install) and PostgreSQL (DATABASE_URL). The decision about
an invoice depends on the others (duplicates, amount left on a purchase order), so checks and saving
run inside one exclusive transaction: see Store.transaction().
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import sqlalchemy as sa

from . import config
from .matching import PurchaseOrder, Vendor, normalize_name
from .three_way import OrderLine

MONEY = sa.Numeric(14, 2).with_variant(sa.Float(), "sqlite")
QUANTITY = sa.Numeric(16, 4).with_variant(sa.Float(), "sqlite")
COST = sa.Numeric(14, 6).with_variant(sa.Float(), "sqlite")
LOCAL_HOSTS = {None, "", "localhost", "127.0.0.1", "::1"}
LOCK_ID = 7_251_001  # arbitrary, identifies this application's PostgreSQL advisory lock
PO_STATUSES = ("OPEN", "CLOSED", "TO_CONFIRM")
MODES = ("verify", "extract")  # check against orders and receipts, or only capture the data

meta = sa.MetaData()

vendors_t = sa.Table(
    "vendors", meta,
    sa.Column("vendor_id", sa.Text, primary_key=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("gst_number", sa.Text),
    sa.Column("qst_number", sa.Text),
    sa.Column("province", sa.Text),
    sa.Column("country", sa.Text, nullable=False, server_default="CA"),
    sa.Column("po_required", sa.Text, nullable=False, server_default="no"),
)
purchase_orders_t = sa.Table(
    "purchase_orders", meta,
    sa.Column("po_number", sa.Text, primary_key=True),  # trimmed, upper case
    sa.Column("vendor_id", sa.Text, sa.ForeignKey("vendors.vendor_id")),  # empty only while TO_CONFIRM
    sa.Column("amount_before_tax", MONEY, nullable=False),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("currency", sa.Text, nullable=False),
    sa.Column("receipt_required", sa.Text, nullable=False, server_default="yes"),
    sa.Column("source", sa.Text),  # file it came from
    sa.CheckConstraint("amount_before_tax > 0"),
    sa.CheckConstraint("status = 'TO_CONFIRM' OR vendor_id IS NOT NULL"),
)
po_lines_t = sa.Table(
    "po_lines", meta,
    sa.Column("po_number", sa.Text, sa.ForeignKey("purchase_orders.po_number"), primary_key=True),
    sa.Column("line_no", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("description", sa.Text, nullable=False),
    sa.Column("quantity", QUANTITY, nullable=False),
    sa.Column("unit_price", QUANTITY, nullable=False),
)
receipts_t = sa.Table(
    "receipts", meta,
    sa.Column("receipt_number", sa.Text, primary_key=True),
    sa.Column("po_number", sa.Text, primary_key=True),
    sa.Column("line_no", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("quantity", QUANTITY, nullable=False),
    sa.Column("received_on", sa.Text),
    sa.Column("source", sa.Text),
    sa.ForeignKeyConstraint(["po_number", "line_no"], ["po_lines.po_number", "po_lines.line_no"]),
    sa.CheckConstraint("quantity > 0"),
)
transactions_t = sa.Table(
    "transactions", meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("run_id", sa.Text, unique=True),  # makes a resumed run safe to save twice
    sa.Column("processed_at", sa.DateTime, nullable=False),  # UTC
    sa.Column("file_name", sa.Text, nullable=False),
    sa.Column("file_sha256", sa.Text, nullable=False),
    sa.Column("extractor", sa.Text, nullable=False),
    sa.Column("model", sa.Text, nullable=False),
    sa.Column("prompt_version", sa.Text, nullable=False),
    sa.Column("input_tokens", sa.Integer), sa.Column("output_tokens", sa.Integer),
    sa.Column("cost_usd", COST), sa.Column("latency_ms", sa.Integer),
    sa.Column("api_attempts", sa.Integer), sa.Column("schema_repairs", sa.Integer),
    sa.Column("status", sa.Text, nullable=False),  # APPROVED | NEEDS_REVIEW | REJECTED | FAILED
    sa.Column("error", sa.Text),
    sa.Column("mode", sa.Text, nullable=False, server_default="verify"),  # see MODES
)
invoices_t = sa.Table(
    "invoices", meta,
    sa.Column("transaction_id", sa.Integer, sa.ForeignKey("transactions.id"), primary_key=True),
    sa.Column("vendor_id", sa.Text),
    sa.Column("vendor_key", sa.Text),   # vendor_id, or tax number / name of an unknown vendor
    sa.Column("invoice_key", sa.Text),  # invoice number without case, spaces or punctuation
    sa.Column("vendor_name", sa.Text), sa.Column("invoice_number", sa.Text), sa.Column("invoice_date", sa.Text),
    sa.Column("po_number", sa.Text),    # trimmed, upper case
    sa.Column("currency", sa.Text),
    sa.Column("net_amount", MONEY), sa.Column("total", MONEY),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("issues_json", sa.Text, nullable=False),
    sa.Column("data_json", sa.Text, nullable=False),
)
invoice_lines_t = sa.Table(  # which order line each approved unit was billed on
    "invoice_lines", meta,
    sa.Column("transaction_id", sa.Integer, sa.ForeignKey("invoices.transaction_id"), primary_key=True),
    sa.Column("position", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column("po_number", sa.Text, nullable=False), sa.Column("line_no", sa.Integer, nullable=False),
    sa.Column("quantity", QUANTITY, nullable=False),
)
corrections_t = sa.Table(  # made by people; the ones with learn = 1 are the memory of the vendor
    "corrections", meta,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("transaction_id", sa.Integer, sa.ForeignKey("transactions.id"), nullable=False),
    sa.Column("vendor_id", sa.Text, index=True),
    sa.Column("field", sa.Text, nullable=False),
    sa.Column("read_value", sa.Text), sa.Column("correct_value", sa.Text), sa.Column("printed_text", sa.Text),
    sa.Column("note", sa.Text),
    sa.Column("learn", sa.Integer, nullable=False),
    sa.Column("author", sa.Text, nullable=False),
    sa.Column("created_at", sa.DateTime, nullable=False),
)
documents_t = sa.Table(  # the files themselves, to show them to the person who reviews
    "documents", meta,
    sa.Column("sha256", sa.Text, primary_key=True),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("content", sa.LargeBinary, nullable=False),
    sa.Column("run_id", sa.Text, unique=True),  # set by the web page: waiting until a transaction has this run_id
    sa.Column("added_at", sa.DateTime, nullable=False),
    sa.Column("mode", sa.Text, nullable=False, server_default="verify"),  # how to read it once its turn comes
)
_live = sa.text("status <> 'REJECTED'")
sa.Index("uq_live_invoice", invoices_t.c.vendor_key, invoices_t.c.invoice_key, unique=True,
         sqlite_where=_live, postgresql_where=_live)
sa.Index("ix_invoices_po", invoices_t.c.po_number)

VIEWS = {
    "v_cost_by_model": """
        SELECT model, prompt_version, COUNT(*) AS documents, SUM(input_tokens) AS input_tokens,
               SUM(output_tokens) AS output_tokens, ROUND(SUM(cost_usd), 6) AS cost_usd,
               ROUND(AVG(cost_usd), 6) AS cost_per_doc_usd, CAST(AVG(latency_ms) AS INTEGER) AS avg_latency_ms
        FROM transactions GROUP BY model, prompt_version""",
    "v_status_summary": """
        SELECT status, COUNT(*) AS documents,
               ROUND(100.0 * COUNT(*) / (SELECT COUNT(*) FROM transactions), 1) AS pct
        FROM transactions GROUP BY status""",
}


def normalize_url(url: str) -> str:
    """Cloud providers give postgres:// or postgresql:// addresses; SQLAlchemy needs the driver name."""
    return re.sub(r"^postgres(ql)?://", "postgresql+psycopg://", url)


def invoice_key(invoice_number: str | None) -> str | None:
    """'INV-001', 'inv 001' and 'INV001' are the same invoice."""
    return re.sub(r"[\W_]", "", invoice_number or "").upper() or None


def vendor_key(vendor_id: str | None, name: str | None, gst_number: str | None) -> str | None:
    return vendor_id or (f"gst:{gst_number}" if gst_number else None) or (
        f"name:{normalize_name(name)}" if name and normalize_name(name) else None)


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Store:
    def __init__(self, url: str | Path | None = None, create: bool = True):
        url = url or config.DATABASE_URL or config.DB_PATH
        self.url = sa.make_url(normalize_url(url) if isinstance(url, str) else f"sqlite:///{url}")
        self.is_sqlite = self.url.get_backend_name() == "sqlite"
        self._local = threading.local()  # connection of the transaction in progress, per thread
        if self.is_sqlite:
            in_memory = self.url.database in (None, "", ":memory:")
            if not in_memory:
                Path(self.url.database).parent.mkdir(parents=True, exist_ok=True)
            self.engine = sa.create_engine(self.url, connect_args={"timeout": 60, "check_same_thread": False},
                                           poolclass=sa.pool.StaticPool if in_memory else None)
            sa.event.listen(self.engine, "connect", self._sqlite_connect)
            # IMMEDIATE takes the write lock right away: two processes cannot check at the same time.
            sa.event.listen(self.engine, "begin", lambda c: c.exec_driver_sql("BEGIN IMMEDIATE"))
        else:
            self.engine = sa.create_engine(self.url, pool_pre_ping=True)
        if create:
            self._create()

    @staticmethod
    def _sqlite_connect(dbapi_conn, _record):
        dbapi_conn.isolation_level = None  # we send BEGIN ourselves
        dbapi_conn.execute("PRAGMA foreign_keys = ON")

    @property
    def label(self) -> str:
        """Address to display, password hidden."""
        return self.url.render_as_string(hide_password=True)

    def _create(self) -> None:
        with self.transaction() as c:
            existing = sa.inspect(c)
            for t in meta.sorted_tables:
                if existing.has_table(t.name):
                    have = {col["name"] for col in existing.get_columns(t.name)}
                    for col in (col for col in t.columns if col.name not in have):
                        if col.server_default is None:
                            raise RuntimeError(f"Database {self.label} was created by an older version "
                                               f"(no {t.name}.{col.name}). For demo data, use --reset.")
                        # a column with a default value: older rows get it, nothing to erase
                        c.exec_driver_sql(f"ALTER TABLE {t.name} ADD COLUMN "
                                          f"{sa.schema.CreateColumn(col).compile(dialect=c.dialect)}")
            meta.create_all(c)
            for name, sql in VIEWS.items():
                c.exec_driver_sql(f"CREATE VIEW IF NOT EXISTS {name} AS {sql}" if self.is_sqlite
                                  else f"CREATE OR REPLACE VIEW {name} AS {sql}")

    def reset(self) -> None:
        """Erase everything. Refused on a remote database: only meant for local demos."""
        if not self.is_sqlite and self.url.host not in LOCAL_HOSTS:
            raise ValueError(f"--reset only works on a local database, not on {self.url.host}")
        if self.is_sqlite and self.url.database not in (None, "", ":memory:"):
            self.engine.dispose()
            Path(self.url.database).unlink(missing_ok=True)
        else:
            with self.engine.begin() as c:
                for name in VIEWS:
                    c.exec_driver_sql(f"DROP VIEW IF EXISTS {name}")
                meta.drop_all(c)
        self._create()

    def close(self) -> None:
        self.engine.dispose()

    @contextmanager
    def transaction(self):
        """Exclusive transaction: everything inside sees, and changes, a stable state. Can be nested."""
        current = getattr(self._local, "conn", None)
        if current is not None:
            yield current
            return
        with self.engine.begin() as c:
            if not self.is_sqlite:
                c.execute(sa.select(sa.func.pg_advisory_xact_lock(LOCK_ID)))
            self._local.conn = c
            try:
                yield c
            finally:
                self._local.conn = None

    def _rows(self, stmt, params: dict | None = None):
        current = getattr(self._local, "conn", None)
        if current is not None:
            return current.execute(stmt, params or {}).mappings().all()
        with self.engine.connect() as c:
            return c.execute(stmt, params or {}).mappings().all()

    def query(self, sql: str, **params):
        return self._rows(sa.text(sql), params)

    # --- Reference data ---

    def vendors(self) -> list[Vendor]:
        return [Vendor(**r) for r in self._rows(sa.select(vendors_t).order_by(vendors_t.c.vendor_id))]

    def purchase_order(self, po_number: str) -> PurchaseOrder | None:
        rows = self._rows(sa.select(purchase_orders_t).where(purchase_orders_t.c.po_number == po_number))
        if not rows:
            return None
        r = {k: v for k, v in rows[0].items() if k != "source"}
        return PurchaseOrder(**{**r, "amount_before_tax": cents(r["amount_before_tax"])})

    def order_lines(self, po_number: str) -> list[OrderLine]:
        """Lines of a purchase order with the quantities received and already billed."""
        rows = self.query("""
            SELECT l.line_no, l.description, l.quantity, l.unit_price,
                   (SELECT SUM(r.quantity) FROM receipts r
                    WHERE r.po_number = l.po_number AND r.line_no = l.line_no) AS received,
                   (SELECT SUM(b.quantity) FROM invoice_lines b JOIN invoices i ON i.transaction_id = b.transaction_id
                    JOIN transactions t ON t.id = i.transaction_id
                    WHERE b.po_number = l.po_number AND b.line_no = l.line_no AND i.status = 'APPROVED'
                      AND t.mode = 'verify') AS billed
            FROM po_lines l WHERE l.po_number = :po ORDER BY l.line_no""", po=po_number)
        return [OrderLine(r["line_no"], r["description"], *(units(r[k]) for k in (
            "quantity", "unit_price", "received", "billed"))) for r in rows]

    def save_order(self, header: dict, lines: list[dict], update: bool = False) -> str:
        """Insert or compare a purchase order and its lines as one record."""
        with self.transaction() as c:
            old = [(x.line_no, x.description, x.quantity, x.unit_price) for x in self.order_lines(header["po_number"])]
            new = [(x["line_no"], x["description"], units(x["quantity"]), units(x["unit_price"])) for x in lines]
            outcome = self.upsert(purchase_orders_t, header, update)
            if outcome == "conflict" or (outcome == "unchanged" and old == new):
                return outcome
            if outcome == "unchanged" and not update:
                return "conflict"
            if old != new:
                if old and self.query("SELECT 1 AS x FROM receipts WHERE po_number = :po", po=header["po_number"]):
                    raise ValueError("goods already received on this order: its lines cannot be replaced")
                c.execute(po_lines_t.delete().where(po_lines_t.c.po_number == header["po_number"]))
                if lines:
                    c.execute(po_lines_t.insert(), [{"po_number": header["po_number"], **x} for x in lines])
            return "created" if outcome == "created" else "updated"

    def upsert(self, table: sa.Table, values: dict, update: bool = False) -> str:
        """Insert a row: created | unchanged | conflict (same key, other content) | updated."""
        key = [c for c in table.primary_key.columns]
        where = sa.and_(*(c == values[c.name] for c in key))
        with self.transaction() as c:
            old = self._rows(sa.select(table).where(where))
            if not old:
                c.execute(table.insert().values(**values))
                return "created"
            same = all(_same(old[0][k], v) for k, v in values.items() if k != "source")
            if same:
                return "unchanged"
            if not update:
                return "conflict"
            c.execute(table.update().where(where).values(**values))
            return "updated"

    def confirm_purchase_order(self, po_number: str, vendor_id: str | None = None) -> None:
        """A human checked a purchase order read from a document."""
        with self.transaction() as c:
            po = self.purchase_order(po_number)
            if po is None or po.status != "TO_CONFIRM":
                raise ValueError(f"{po_number}: no such purchase order waiting for confirmation")
            vendor_id = vendor_id or po.vendor_id
            if vendor_id not in {v.vendor_id for v in self.vendors()}:
                raise ValueError(f"{po_number}: a known vendor is required (vendor_id)")
            c.execute(purchase_orders_t.update().where(purchase_orders_t.c.po_number == po_number)
                      .values(status="OPEN", vendor_id=vendor_id))

    # --- Processed invoices ---

    def find_duplicate(self, vendor_id: str | None, vendor_name: str | None, gst_number: str | None,
                       invoice_number: str | None, exclude: int | None = None):
        v, i = vendor_key(vendor_id, vendor_name, gst_number), invoice_key(invoice_number)
        if not v or not i:
            return None
        rows = self.query("""SELECT t.id, t.file_name FROM invoices i JOIN transactions t ON t.id = i.transaction_id
                             WHERE i.vendor_key = :v AND i.invoice_key = :i AND i.status <> 'REJECTED'
                               AND t.id <> :x""", v=v, i=i, x=exclude or 0)
        return rows[0] if rows else None

    def approved_on_po(self, po_number: str) -> Decimal:
        """Amounts before tax already approved on a purchase order. Data only extracted is not a payment."""
        return cents(self.query("""SELECT SUM(i.net_amount) AS s FROM invoices i JOIN transactions t ON t.id = i.transaction_id
                                   WHERE i.status = 'APPROVED' AND i.po_number = :po AND t.mode = 'verify'""",
                                po=po_number)[0]["s"])

    def approved_without_po(self, vendor_id: str, days: int) -> Decimal:
        """Amounts before tax approved without a purchase order for a vendor over the last days."""
        i, t = invoices_t.c, transactions_t.c
        stmt = (sa.select(sa.func.sum(i.net_amount).label("s")).join_from(invoices_t, transactions_t)
                .where(i.status == "APPROVED", i.vendor_id == vendor_id, i.po_number.is_(None), t.mode == "verify",
                       t.processed_at >= now_utc() - timedelta(days=days)))
        return cents(self._rows(stmt)[0]["s"])

    def saved_status(self, run_id: str) -> str | None:
        rows = self.query("SELECT status FROM transactions WHERE run_id = :r", r=run_id)
        return rows[0]["status"] if rows else None

    def save(self, tx: dict, invoice_row: dict | None) -> int:
        """Log one document. Saving the same run_id again returns the first id and changes nothing."""
        with self.transaction() as c:
            if tx.get("run_id"):
                done = self.query("SELECT id FROM transactions WHERE run_id = :r", r=tx["run_id"])
                if done:
                    return done[0]["id"]
            tx_id = c.execute(transactions_t.insert().values(
                processed_at=now_utc(), **{k: _clean(v) for k, v in tx.items()})).inserted_primary_key[0]
            if invoice_row:
                values, lines = self._invoice_values(tx_id, invoice_row)
                c.execute(invoices_t.insert().values(transaction_id=tx_id, **values))
                if lines:
                    c.execute(invoice_lines_t.insert(), lines)
            return tx_id

    @staticmethod
    def _invoice_values(tx_id: int, invoice_row: dict) -> tuple[dict, list[dict]]:
        r = {k: _clean(v) for k, v in invoice_row.items()}
        issues, data, gst = r.pop("issues"), r.pop("data"), r.pop("vendor_gst_number", None)
        lines = r.pop("lines", [])
        r["po_number"] = (r["po_number"] or "").strip().upper() or None
        r |= {"invoice_key": invoice_key(r["invoice_number"]), "vendor_key": vendor_key(r["vendor_id"], r["vendor_name"], gst),
              "issues_json": _json(issues), "data_json": _json(data)}
        return r, [{"transaction_id": tx_id, "position": n, "po_number": r["po_number"], "line_no": line_no, "quantity": q}
                   for n, (line_no, q) in enumerate(lines)]

    # --- Documents ---

    def save_document(self, name: str, content: bytes, queue: bool = False, mode: str = "verify") -> str:
        """Keep the file. queue: also put it in the reading queue, unless it was already read or is waiting.

        Returns queued | waiting | known (already read) | stored."""
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r} (choices: {', '.join(MODES)})")
        sha = hashlib.sha256(content).hexdigest()
        with self.transaction() as c:
            where = documents_t.c.sha256 == sha
            if not self._rows(sa.select(documents_t.c.sha256).where(where)):
                c.execute(documents_t.insert().values(sha256=sha, name=_clean(name), content=content, added_at=now_utc()))
            if not queue:
                return "stored"
            if sha in {d["sha256"] for d in self.waiting_documents()}:
                return "waiting"
            last = self.query("SELECT status FROM transactions WHERE file_sha256 = :s ORDER BY id DESC LIMIT 1", s=sha)
            if last and last[0]["status"] != "FAILED":
                return "known"
            c.execute(documents_t.update().where(where).values(run_id=uuid.uuid4().hex, added_at=now_utc(), mode=mode))
            return "queued"

    def waiting_documents(self) -> list:
        """Queued files without a result yet. A crash loses nothing: they are still waiting after a restart."""
        return self.query("""SELECT d.sha256, d.name, d.run_id, d.mode FROM documents d
                             LEFT JOIN transactions t ON t.run_id = d.run_id
                             WHERE d.run_id IS NOT NULL AND t.id IS NULL ORDER BY d.added_at, d.sha256""")

    def document(self, sha256: str):
        rows = self._rows(sa.select(documents_t).where(documents_t.c.sha256 == sha256))
        return rows[0] if rows else None

    # --- Human review and memory ---

    def invoice(self, tx_id: int):
        """The invoice, with the mode of its transaction."""
        rows = self._rows(sa.select(invoices_t, transactions_t.c.mode).join_from(invoices_t, transactions_t)
                          .where(invoices_t.c.transaction_id == tx_id))
        return rows[0] if rows else None

    def update_invoice(self, tx_id: int, invoice_row: dict, mode: str | None = None) -> None:
        """New content and status after a human review. mode: when it moves from extraction to verification."""
        if mode is not None and mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}")
        with self.transaction() as c:
            values, lines = self._invoice_values(tx_id, invoice_row)
            c.execute(invoice_lines_t.delete().where(invoice_lines_t.c.transaction_id == tx_id))
            c.execute(invoices_t.update().where(invoices_t.c.transaction_id == tx_id).values(**values))
            c.execute(transactions_t.update().where(transactions_t.c.id == tx_id)
                      .values(status=values["status"], **({"mode": mode} if mode else {})))
            if lines:
                c.execute(invoice_lines_t.insert(), lines)

    def add_correction(self, tx_id: int, vendor_id: str | None, correction: dict, note: str | None, learn: bool,
                       author: str) -> None:
        with self.transaction() as c:
            c.execute(corrections_t.insert().values(
                transaction_id=tx_id, vendor_id=vendor_id, note=_clean(note), learn=int(learn), author=author,
                created_at=now_utc(), **{k: _clean(v) for k, v in correction.items()}))

    def memory(self, vendor_id: str | None = None) -> list:
        """What people taught us, for one vendor or for all."""
        t = corrections_t.c
        stmt = sa.select(corrections_t).where(t.learn == 1).order_by(t.id)
        return self._rows(stmt.where(t.vendor_id == vendor_id) if vendor_id else stmt)

    def forget(self, correction_id: int) -> bool:
        """Stop using a correction. The row stays: it is part of the invoice's history."""
        with self.transaction() as c:
            t = corrections_t.c
            return c.execute(corrections_t.update().where(t.id == correction_id, t.learn == 1).values(learn=0)).rowcount == 1


def cents(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def units(value) -> Decimal:
    """Quantities and unit prices keep 4 decimals (0.62 $ per flyer, 2.5 hours...)."""
    return Decimal(str(value or 0)).quantize(Decimal("0.0001"))


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _clean(value):
    """PostgreSQL text cannot contain NUL characters."""
    return value.replace("\x00", "") if isinstance(value, str) else value


def _same(old, new) -> bool:
    if isinstance(new, Decimal):
        return old is not None and units(old) == units(new)
    return (old or None) == (new or None)
