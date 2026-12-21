"""Settings from environment variables and business constants."""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # python-dotenv is optional
    pass

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", ROOT / "output"))
DB_PATH = Path(os.getenv("DB_PATH", OUTPUT_DIR / "invoices.db"))
DATABASE_URL = os.getenv("DATABASE_URL")  # postgresql://user:password@host/db; empty = SQLite file above

# Models
DEFAULT_EXTRACTOR = os.getenv("EXTRACTOR", "gemini")  # gemini | claude | mock
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-haiku-5-5")

# USD per million tokens (input, output). Unknown model → cost "n/a".
PRICING_USD_PER_MTOK: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash": (0.30, 2.50),
    # ai.google.dev/gemini-api/docs/pricing, paid tier, checked 2026-10-27
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "mock": (0.0, 0.0),
}

# API calls
MAX_API_RETRIES = int(os.getenv("MAX_API_RETRIES", "5"))
API_TIMEOUT_S = float(os.getenv("API_TIMEOUT_S", "60"))   # silence from the server before we try again
MAX_BACKOFF_S = float(os.getenv("MAX_BACKOFF_S", "90"))   # max wait between retries
# Client-side rate limit, 0 = none (Gemini free tier: 5)
REQUESTS_PER_MINUTE = float(os.getenv("REQUESTS_PER_MINUTE", "0"))
MAX_SCHEMA_REPAIRS = int(os.getenv("MAX_SCHEMA_REPAIRS", "1"))

# Business rules
AMOUNT_TOLERANCE = Decimal("0.02")   # rounding, in $
PO_OVERRUN_TOLERANCE = Decimal("0.02")  # allowed PO overrun
# Without a PO: approved up to this total before tax, per vendor over a rolling window
NO_PO_LIMIT = Decimal(os.getenv("NO_PO_LIMIT", "500"))
NO_PO_WINDOW_DAYS = 30

PRICE_TOLERANCE = Decimal("0.02")  # unit price above the purchase order
LINE_MATCH_MIN = 85  # similarity of an invoice line and an order line (0-100)

# Fuzzy vendor name score (0-100)
VENDOR_MATCH_AUTO = 90
VENDOR_MATCH_REVIEW = 75   # between REVIEW and AUTO: needs confirmation

DOC_TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
             ".jpeg": "image/jpeg", ".webp": "image/webp"}


def list_documents(path: Path) -> list[Path]:
    """A file, or all supported files in a folder (sorted)."""
    path = Path(path)
    return [p for p in list_files(path) if is_document(p)] if path.is_dir() else [path]


def list_files(path: Path) -> list[Path]:
    return sorted(p for p in path.iterdir() if p.is_file()) if path.is_dir() else [path]


def is_document(path: Path) -> bool:
    return path.suffix.lower() in DOC_TYPES
