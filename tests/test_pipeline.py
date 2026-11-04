"""End-to-end tests (no network) and tests of the reliability logic."""

import json
from types import SimpleNamespace

import pytest

from invoice_agent import config
from invoice_agent.extractors import BaseExtractor, ExtractionError, GeminiExtractor, MockExtractor
from invoice_agent.pipeline import Pipeline
from invoice_agent.storage import Store

INVOICES = config.DATA_DIR / "invoices"
VALID_JSON = (config.DATA_DIR / "expected" / "01_fournitures_laval.json").read_text(encoding="utf-8")


@pytest.fixture
def pipeline_factory(tmp_path):
    def make(extractor):
        return Pipeline(extractor=extractor, store=Store(tmp_path / "t.db"), results_dir=tmp_path / "results")
    return make


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("invoice_agent.extractors.time.sleep", lambda s: None)


def test_end_to_end_statuses_match_scenarios(pipeline_factory):
    """Each demo invoice gets the status planned by its scenario."""
    scenarios = json.loads((config.DATA_DIR / "scenarios.json").read_text(encoding="utf-8"))
    p = pipeline_factory(MockExtractor())
    for sc in scenarios:  # order matters: 06 is the duplicate of 01
        assert p.process(INVOICES / sc["file"])["status"] == sc["expected_status"], sc["file"]


class Transient(Exception):
    pass


class ScriptedExtractor(BaseExtractor):
    """Replays scripted responses or exceptions."""
    name = model = "scripted"

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def _call(self, pdf_bytes, prompt):
        self.calls.append(prompt)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item, 100, 50

    def _is_transient(self, exc):
        return isinstance(exc, Transient)


def test_retries_transient_errors_then_succeeds():
    ex = ScriptedExtractor([Transient("429"), Transient("503"), VALID_JSON])
    res = ex.extract(INVOICES / "01_fournitures_laval.pdf")
    assert res.api_attempts == 3 and res.invoice.invoice_number == "FBL-2026-0412"


def test_non_transient_error_fails_fast():
    ex = ScriptedExtractor([ValueError("401 invalid key"), VALID_JSON])
    with pytest.raises(ExtractionError):
        ex.extract(INVOICES / "01_fournitures_laval.pdf")
    assert len(ex.calls) == 1


def test_schema_repair_sends_errors_back_to_model():
    ex = ScriptedExtractor(['{"vendor_name": 12, "line_items": "pas une liste"}', VALID_JSON])
    res = ex.extract(INVOICES / "01_fournitures_laval.pdf")
    assert res.schema_repairs == 1
    assert "did not match the expected JSON schema" in ex.calls[1]
    assert res.input_tokens == 200  # tokens from both calls are counted


def test_extraction_failure_is_logged_as_failed(pipeline_factory):
    p = pipeline_factory(ScriptedExtractor(["pas du JSON", "toujours pas"]))
    r = p.process(INVOICES / "01_fournitures_laval.pdf")
    assert r["status"] == "FAILED"
    row = p.store.query("SELECT status, error FROM transactions")[0]
    assert row["status"] == "FAILED" and row["error"]


def test_gemini_response_parsing_and_cost():
    """Gemini call with a fake client."""
    captured = {}

    def generate_content(model, contents, config):
        captured.update(model=model, config=config, n_parts=len(contents))
        usage = SimpleNamespace(prompt_token_count=1000, candidates_token_count=300, thoughts_token_count=200)
        return SimpleNamespace(text=VALID_JSON, usage_metadata=usage)

    ex = GeminiExtractor.__new__(GeminiExtractor)
    ex.model = "gemini-2.5-flash"
    ex.schema = {}
    ex.client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    res = ex.extract(INVOICES / "01_fournitures_laval.pdf")

    assert captured["config"].response_mime_type == "application/json"
    assert captured["config"].temperature == 0
    assert res.input_tokens == 1000 and res.output_tokens == 500  # thinking counted as output
    assert res.cost_usd == pytest.approx(1000 / 1e6 * 0.30 + 500 / 1e6 * 2.50)


def test_claude_tool_use_parsing():
    """Claude call (forced tool) with a fake client."""
    from invoice_agent.extractors import ClaudeExtractor

    captured = {}

    def create(**kwargs):
        captured.update(kwargs)
        block = SimpleNamespace(type="tool_use", input=json.loads(VALID_JSON))
        return SimpleNamespace(content=[block], usage=SimpleNamespace(input_tokens=1500, output_tokens=400))

    ex = ClaudeExtractor.__new__(ClaudeExtractor)
    ex.model = "claude-test"
    ex.tool = {"name": "record_invoice", "input_schema": {}}
    ex.client = SimpleNamespace(messages=SimpleNamespace(create=create))
    res = ex.extract(INVOICES / "01_fournitures_laval.pdf")

    assert captured["tool_choice"] == {"type": "tool", "name": "record_invoice"}
    assert captured["messages"][0]["content"][0]["type"] == "document"
    assert res.invoice.total == 1172.70 and res.cost_usd is None  # unknown price → no made-up cost


def test_retry_delay_hint_reads_server_suggestion():
    from invoice_agent.extractors import retry_delay_hint

    assert retry_delay_hint(Exception("429 RESOURCE_EXHAUSTED ... Please retry in 52.14s.")) == pytest.approx(53.14)
    assert retry_delay_hint(Exception("{'retryDelay': '45s'}")) == 46
    assert retry_delay_hint(Exception("Please retry in 5h29m14s.")) == 5 * 3600 + 29 * 60 + 14 + 1
    assert retry_delay_hint(Exception("503 UNAVAILABLE")) is None


def test_daily_quota_stops_immediately():
    quota = Transient("429 RESOURCE_EXHAUSTED ... {'retryDelay': '19754s'}")
    ex = ScriptedExtractor([quota, VALID_JSON])
    with pytest.raises(ExtractionError) as info:
        ex.extract(INVOICES / "01_fournitures_laval.pdf")
    assert info.value.fatal and len(ex.calls) == 1


def test_images_are_accepted(tmp_path):
    from invoice_agent.config import list_documents
    from invoice_agent.extractors import ClaudeExtractor

    for name in ("a.pdf", "b.PNG", "c.jpg", "notes.txt"):
        (tmp_path / name).write_bytes(b"x")
    assert [p.name for p in list_documents(tmp_path)] == ["a.pdf", "b.PNG", "c.jpg"]
    ex = ClaudeExtractor.__new__(ClaudeExtractor)
    ex._mime = "image/png"
    assert ex._content_block(b"x")["type"] == "image"
