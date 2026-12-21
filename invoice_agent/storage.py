"""SQLite log: one row per processed document (model, prompt version, tokens, cost, latency) plus results.

Stands in for BigQuery in a GCP deployment.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS transactions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    processed_at    TEXT NOT NULL DEFAULT (datetime('now')),
    file_name       TEXT NOT NULL,
    file_sha256     TEXT NOT NULL,
    extractor       TEXT NOT NULL,
    model           TEXT NOT NULL,
    prompt_version  TEXT NOT NULL,
    input_tokens    INTEGER DEFAULT 0,
    output_tokens   INTEGER DEFAULT 0,
    cost_usd        REAL,
    latency_ms      INTEGER,
    api_attempts    INTEGER,
    schema_repairs  INTEGER,
    status          TEXT NOT NULL,   -- APPROVED | NEEDS_REVIEW | REJECTED | FAILED
    error           TEXT
);

CREATE TABLE IF NOT EXISTS invoices (
    transaction_id  INTEGER PRIMARY KEY REFERENCES transactions(id),
    vendor_id       TEXT,
    vendor_name     TEXT,
    invoice_number  TEXT,
    invoice_date    TEXT,
    po_number       TEXT,
    subtotal        REAL,
    total           REAL,
    status          TEXT NOT NULL,
    issues_json     TEXT NOT NULL,
    data_json       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_invoices_dup ON invoices(vendor_id, invoice_number);

CREATE VIEW IF NOT EXISTS v_cost_by_model AS
SELECT model, prompt_version,
       COUNT(*)                         AS documents,
       SUM(input_tokens)                AS input_tokens,
       SUM(output_tokens)               AS output_tokens,
       ROUND(SUM(cost_usd), 6)          AS cost_usd,
       ROUND(AVG(cost_usd), 6)          AS cost_per_doc_usd,
       CAST(AVG(latency_ms) AS INTEGER) AS avg_latency_ms
FROM transactions GROUP BY model, prompt_version;

CREATE VIEW IF NOT EXISTS v_status_summary AS
SELECT status, COUNT(*) AS documents,
       ROUND(100.0 * COUNT(*) / (SELECT COUNT(*) FROM transactions), 1) AS pct
FROM transactions GROUP BY status;
"""


class Store:
    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path or config.DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def find_duplicate(self, vendor_id: str | None, invoice_number: str | None) -> sqlite3.Row | None:
        if not vendor_id or not invoice_number:
            return None
        return self.conn.execute(
            """SELECT t.id, t.file_name, t.processed_at FROM invoices i JOIN transactions t ON t.id = i.transaction_id
               WHERE i.vendor_id = ? AND UPPER(i.invoice_number) = UPPER(?) AND i.status != 'REJECTED'
               ORDER BY t.id LIMIT 1""",
            (vendor_id, invoice_number.strip()),
        ).fetchone()

    def approved_on_po(self, po_number: str) -> Decimal:
        """Subtotals already approved on a purchase order (po_number trimmed, upper case)."""
        return self._sum("""SELECT SUM(subtotal) FROM invoices
                            WHERE status = 'APPROVED' AND UPPER(TRIM(po_number)) = ?""", (po_number,))

    def approved_without_po(self, vendor_id: str, days: int) -> Decimal:
        """Subtotals approved without a purchase order for a vendor over the last days."""
        return self._sum("""SELECT SUM(i.subtotal) FROM invoices i JOIN transactions t ON t.id = i.transaction_id
                            WHERE i.status = 'APPROVED' AND i.vendor_id = ? AND TRIM(COALESCE(i.po_number, '')) = ''
                              AND t.processed_at >= datetime('now', ?)""", (vendor_id, f"-{days} days"))

    def _sum(self, sql: str, params: tuple) -> Decimal:
        value = self.conn.execute(sql, params).fetchone()[0]
        return Decimal(str(value or 0)).quantize(Decimal("0.01"))

    def save(self, tx: dict, invoice_row: dict | None) -> int:
        cur = self.conn.execute(
            """INSERT INTO transactions (file_name, file_sha256, extractor, model, prompt_version, input_tokens,
               output_tokens, cost_usd, latency_ms, api_attempts, schema_repairs, status, error)
               VALUES (:file_name, :file_sha256, :extractor, :model, :prompt_version, :input_tokens, :output_tokens,
               :cost_usd, :latency_ms, :api_attempts, :schema_repairs, :status, :error)""",
            tx,
        )
        tx_id = cur.lastrowid
        if invoice_row:
            self.conn.execute(
                """INSERT INTO invoices (transaction_id, vendor_id, vendor_name, invoice_number, invoice_date, po_number,
                   subtotal, total, status, issues_json, data_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (tx_id, invoice_row["vendor_id"], invoice_row["vendor_name"], invoice_row["invoice_number"],
                 invoice_row["invoice_date"], invoice_row["po_number"], invoice_row["subtotal"], invoice_row["total"],
                 invoice_row["status"], json.dumps(invoice_row["issues"], ensure_ascii=False),
                 json.dumps(invoice_row["data"], ensure_ascii=False)),
            )
        self.conn.commit()
        return tx_id

    def query(self, sql: str) -> list[sqlite3.Row]:
        return self.conn.execute(sql).fetchall()
