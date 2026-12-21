"""LLM extractors: send a document, get back a validated Invoice.

BaseExtractor handles retries, schema self-repair and token/cost tracking;
each provider only implements the raw API call.
"""

from __future__ import annotations

import base64
import copy
import importlib
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from . import config
from .prompts import (
    PO_SYSTEM_PROMPT,
    PO_USER_PROMPT,
    RECEIPT_SYSTEM_PROMPT,
    RECEIPT_USER_PROMPT,
    REPAIR_PROMPT,
    SYSTEM_PROMPT,
    USER_PROMPT,
)
from .schema import Invoice, PurchaseOrderDoc, ReceiptDoc


@dataclass(frozen=True)
class DocKind:
    """What to read: the schema of the answer and the instructions for this type of document."""
    model: type
    system_prompt: str
    user_prompt: str
    tool_name: str
    expected_dir: Path  # reference answers, used by the mock extractor


INVOICE = DocKind(Invoice, SYSTEM_PROMPT, USER_PROMPT, "record_invoice", config.DATA_DIR / "expected")
PURCHASE_ORDER = DocKind(PurchaseOrderDoc, PO_SYSTEM_PROMPT, PO_USER_PROMPT, "record_purchase_order",
                         config.DATA_DIR / "purchase_orders" / "expected")
RECEIPT = DocKind(ReceiptDoc, RECEIPT_SYSTEM_PROMPT, RECEIPT_USER_PROMPT, "record_receipt",
                  config.DATA_DIR / "receipts" / "expected")


class ExtractionError(Exception):
    """Extraction failed. fatal=True means stop the batch (e.g. daily quota exhausted)."""

    def __init__(self, message: str, fatal: bool = False):
        super().__init__(message)
        self.fatal = fatal


@dataclass
class ExtractionResult:
    data: Invoice | PurchaseOrderDoc | ReceiptDoc
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    api_attempts: int = 0
    schema_repairs: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def invoice(self) -> Invoice:
        return self.data

    @property
    def cost_usd(self) -> float | None:
        return estimate_cost(self.model, self.input_tokens, self.output_tokens)


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float | None:
    """USD cost from the price table; None if the model's price is unknown (no made-up cost)."""
    price = config.PRICING_USD_PER_MTOK.get(model)
    if price is None:
        return None
    return round(input_tokens / 1e6 * price[0] + output_tokens / 1e6 * price[1], 6)


def inline_schema(model_cls) -> dict:
    """Pydantic JSON schema with $refs inlined (better API support)."""
    schema = model_cls.model_json_schema()
    defs = schema.pop("$defs", {})

    def resolve(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return resolve(copy.deepcopy(defs[node["$ref"].split("/")[-1]]))
            return {k: resolve(v) for k, v in node.items()}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    return resolve(schema)


def retry_delay_hint(exc: Exception) -> float | None:
    """Retry delay from the error message, e.g. 'retryDelay': '19s' or "retry in 5h29m14s"."""
    text = str(exc)
    m = re.search(r"retryDelay'?:\s*'([\d.]+)s", text)
    if m:
        return float(m.group(1)) + 1
    m = re.search(r"retry in (?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:([\d.]+)s)?", text, re.I)
    if m and any(m.groups()):
        h, mi, se = (float(g) if g else 0.0 for g in m.groups())
        return h * 3600 + mi * 60 + se + 1
    return None


def short_error(exc: Exception) -> str:
    return str(exc).split("{")[0].strip()[:80] or type(exc).__name__


def transport_errors() -> tuple:
    """Cut connection or timeout: the Gemini SDK uses httpx up to 2.x and httpx2 since, with unrelated classes."""
    found = []
    for name in ("httpx", "httpx2"):
        try:
            found.append(importlib.import_module(name).TransportError)
        except ImportError:
            pass
    return tuple(found)


class BaseExtractor:
    name = "base"
    model = "base"
    _kind = INVOICE
    _hints = ""

    def extract(self, pdf_path: Path, kind: DocKind = INVOICE, hints: str = "") -> ExtractionResult:
        """hints: what people taught us about this vendor's documents (see memory.py)."""
        self._kind, self._hints = kind, hints
        pdf_bytes = Path(pdf_path).read_bytes()
        self._mime = config.DOC_TYPES.get(Path(pdf_path).suffix.lower(), "application/pdf")
        total_in = total_out = api_attempts = repairs = 0
        repair_errors: str | None = None
        self._api_seconds = 0.0

        while True:
            raw, tok_in, tok_out, attempts = self._call_with_retry(pdf_bytes, repair_errors)
            total_in += tok_in
            total_out += tok_out
            api_attempts += attempts
            try:
                data = kind.model.model_validate(json.loads(raw) if isinstance(raw, str) else raw)
                break
            except (json.JSONDecodeError, ValidationError) as exc:
                if repairs >= config.MAX_SCHEMA_REPAIRS:
                    raise ExtractionError(f"Response does not match the schema after {repairs} repair(s): {exc}") from exc
                repairs += 1
                repair_errors = str(exc)[:2000]

        return ExtractionResult(
            data=data,
            model=self.model,
            input_tokens=total_in,
            output_tokens=total_out,
            latency_ms=int(self._api_seconds * 1000),
            api_attempts=api_attempts,
            schema_repairs=repairs,
        )

    def call_raw(self, doc_path: Path, repair_errors: str | None = None, hints: str = ""):
        """One LLM call (with retries/backoff) and NO schema parsing: the caller validates.

        Used by the LangGraph version, where validation and repair are separate graph nodes.
        Returns (raw_response, input_tokens, output_tokens, api_attempts, latency_ms).
        """
        self._kind, self._hints = INVOICE, hints
        self._mime = config.DOC_TYPES.get(Path(doc_path).suffix.lower(), "application/pdf")
        self._api_seconds = 0.0
        raw, tok_in, tok_out, attempts = self._call_with_retry(Path(doc_path).read_bytes(), repair_errors)
        return raw, tok_in, tok_out, attempts, int(self._api_seconds * 1000)

    def _call_with_retry(self, pdf_bytes: bytes, repair_errors: str | None):
        prompt = self._kind.user_prompt if repair_errors is None else REPAIR_PROMPT.format(errors=repair_errors)
        prompt += self._hints
        for attempt in range(1, config.MAX_API_RETRIES + 1):
            self._throttle()
            t0 = time.perf_counter()
            try:
                raw, tok_in, tok_out = self._call(pdf_bytes, prompt)
                self._api_seconds += time.perf_counter() - t0
                return raw, tok_in, tok_out, attempt
            except Exception as exc:  # noqa: BLE001 — sorted out below
                self._api_seconds += time.perf_counter() - t0
                if not self._is_transient(exc) or attempt == config.MAX_API_RETRIES:
                    raise ExtractionError(f"{self.name} call failed (attempt {attempt}): {exc}") from exc
                # A very long suggested wait means a daily quota: give up on the batch.
                hint = retry_delay_hint(exc)
                if hint is not None and hint > config.MAX_BACKOFF_S:
                    raise ExtractionError(
                        f"Quota exhausted: the API asks to wait {hint / 3600:.1f} h. Batch stopped. "
                        f"({short_error(exc)})", fatal=True) from exc
                delay = min(hint or 2 ** attempt, config.MAX_BACKOFF_S)
                print(f"     … {short_error(exc)} — retrying in {delay:.0f} s "
                      f"({attempt}/{config.MAX_API_RETRIES})", file=sys.stderr, flush=True)
                time.sleep(delay)
        raise ExtractionError("unreachable")

    def _throttle(self) -> None:
        """Wait to respect REQUESTS_PER_MINUTE."""
        if config.REQUESTS_PER_MINUTE <= 0:
            return
        min_interval = 60.0 / config.REQUESTS_PER_MINUTE
        last = getattr(self, "_last_call", None)
        if last is not None:
            wait = min_interval - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        self._last_call = time.monotonic()

    # Implemented by each provider
    def _call(self, pdf_bytes: bytes, prompt: str):  # -> (raw_json, input_tokens, output_tokens)
        raise NotImplementedError

    def _is_transient(self, exc: Exception) -> bool:
        return False


class GeminiExtractor(BaseExtractor):
    name = "gemini"

    def __init__(self, model: str | None = None):
        from google import genai  # lazy import
        from google.genai import types

        self.model = model or config.GEMINI_MODEL
        # reads GEMINI_API_KEY; without a timeout, one silent server freezes the whole batch
        self.client = genai.Client(http_options=types.HttpOptions(timeout=int(config.API_TIMEOUT_S * 1000)))

    def _call(self, pdf_bytes, prompt):
        from google.genai import types

        resp = self.client.models.generate_content(
            model=self.model,
            contents=[types.Part.from_bytes(data=pdf_bytes, mime_type=getattr(self, "_mime", "application/pdf")), prompt],
            config=types.GenerateContentConfig(
                system_instruction=self._kind.system_prompt,
                temperature=0,
                response_mime_type="application/json",
                response_json_schema=inline_schema(self._kind.model),
            ),
        )
        u = resp.usage_metadata
        tok_in = (u.prompt_token_count or 0) if u else 0
        # "Thinking" tokens are billed as output tokens.
        tok_out = ((u.candidates_token_count or 0) + (u.thoughts_token_count or 0)) if u else 0
        return resp.text, tok_in, tok_out

    def _is_transient(self, exc):
        from google.genai import errors

        if isinstance(exc, errors.APIError):
            return exc.code in (408, 429, 500, 502, 503, 504)
        return isinstance(exc, (ConnectionError, TimeoutError, *transport_errors()))


class ClaudeExtractor(BaseExtractor):
    name = "claude"

    def __init__(self, model: str | None = None):
        import anthropic

        self.model = model or config.CLAUDE_MODEL
        # reads ANTHROPIC_API_KEY; retries are ours, so that attempts are counted and logged
        self.client = anthropic.Anthropic(timeout=config.API_TIMEOUT_S, max_retries=0)

    def _call(self, pdf_bytes, prompt):
        tool = {"name": self._kind.tool_name, "description": "Record the data read from the document.",
                "input_schema": inline_schema(self._kind.model)}
        msg = self.client.messages.create(
            model=self.model,
            max_tokens=4096,
            system=self._kind.system_prompt,
            tools=[tool],
            tool_choice={"type": "tool", "name": self._kind.tool_name},  # forces structured output
            messages=[{
                "role": "user",
                "content": [
                    self._content_block(pdf_bytes),
                    {"type": "text", "text": prompt},
                ],
            }],
        )
        block = next(b for b in msg.content if b.type == "tool_use")
        return block.input, msg.usage.input_tokens, msg.usage.output_tokens

    def _content_block(self, data: bytes) -> dict:
        mime = getattr(self, "_mime", "application/pdf")
        source = {"type": "base64", "media_type": mime, "data": base64.standard_b64encode(data).decode()}
        return {"type": "document" if mime == "application/pdf" else "image", "source": source}

    def _is_transient(self, exc):
        import anthropic

        if isinstance(exc, anthropic.APIStatusError):
            return exc.status_code in (408, 429, 500, 502, 503, 504, 529)
        return isinstance(exc, (anthropic.APIConnectionError, anthropic.APITimeoutError))


class MockExtractor(BaseExtractor):
    """Returns data/expected/<name>.json. For tests and offline demos only, not a real extraction."""

    name = "mock"
    model = "mock"

    def __init__(self, expected_dir: Path | None = None):
        self.expected_dir = expected_dir
        self._current: Path | None = None

    def extract(self, pdf_path, kind=INVOICE, hints=""):
        self._current = Path(pdf_path)
        return super().extract(pdf_path, kind, hints)

    def call_raw(self, doc_path, repair_errors=None, hints=""):
        self._current = Path(doc_path)
        return super().call_raw(doc_path, repair_errors, hints)

    def _throttle(self) -> None:
        return

    def _call(self, pdf_bytes, prompt):
        here = self._current.parent.parent / "expected" / f"{self._current.stem}.json"  # data/<set>/invoices/x.pdf
        expected = (self.expected_dir or self._kind.expected_dir) / f"{self._current.stem}.json"
        if self.expected_dir is None and here.exists():
            expected = here
        if not expected.exists():
            raise ExtractionError(f"No expected result for {self._current.name}")
        return expected.read_text(encoding="utf-8"), 0, 0


def get_extractor(name: str | None = None) -> BaseExtractor:
    name = (name or config.DEFAULT_EXTRACTOR).lower()
    if name == "gemini":
        return GeminiExtractor()
    if name == "claude":
        return ClaudeExtractor()
    if name == "mock":
        return MockExtractor()
    raise ValueError(f"Unknown extractor: {name} (choices: gemini, claude, mock)")
