"""Real HTTP clients against a local server that misbehaves: hangs, cuts the line, refuses."""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from invoice_agent import config
from invoice_agent.extractors import ClaudeExtractor, ExtractionError, GeminiExtractor

DOC = config.DATA_DIR / "invoices" / "01_fournitures_laval.pdf"
VALID = (config.DATA_DIR / "expected" / "01_fournitures_laval.json").read_text(encoding="utf-8")
ANSWERS = {
    "gemini": {"candidates": [{"content": {"parts": [{"text": VALID}], "role": "model"}}],
               "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5}},
    "claude": {"id": "m", "type": "message", "role": "assistant", "model": "x", "stop_reason": "tool_use",
               "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5},
               "content": [{"type": "tool_use", "id": "t", "name": "record_invoice", "input": json.loads(VALID)}]},
}


@pytest.fixture
def server():
    """Plays the script: "hang", "cut" or an HTTP status."""
    state = {"script": [], "calls": 0, "answer": None}
    released = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            step = state["script"][min(state["calls"], len(state["script"]) - 1)]
            state["calls"] += 1
            if step == "hang":
                released.wait(20)
            if step in ("hang", "cut"):
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            body = json.dumps(state["answer"] if step == 200 else {"error": {"code": step, "message": "no"}}).encode()
            self.send_response(step)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    s = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{s.server_port}"
    yield state
    released.set()
    s.shutdown()


@pytest.fixture(params=["gemini", "claude"])
def extractor(request, server, monkeypatch):
    monkeypatch.setattr(config, "API_TIMEOUT_S", 0.4, raising=False)
    monkeypatch.setattr(config, "REQUESTS_PER_MINUTE", 0)
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", server["url"])
    monkeypatch.setenv("ANTHROPIC_BASE_URL", server["url"])
    server["answer"] = ANSWERS[request.param]
    return GeminiExtractor() if request.param == "gemini" else ClaudeExtractor()


@pytest.mark.timeout(15)
@pytest.mark.parametrize("failure", ["hang", "cut", 503, 429])
def test_temporary_failure_is_retried(server, extractor, failure):
    server["script"] = [failure, 200]
    r = extractor.extract(DOC)
    assert r.invoice.invoice_number == "FBL-2026-0412" and r.api_attempts == 2 and server["calls"] == 2


@pytest.mark.timeout(15)
def test_server_that_never_answers_ends_in_an_error(server, extractor):
    server["script"] = ["hang"]
    with pytest.raises(ExtractionError):
        extractor.extract(DOC)
    assert server["calls"] == config.MAX_API_RETRIES


@pytest.mark.timeout(15)
def test_invalid_key_is_not_retried(server, extractor):
    server["script"] = [401]
    with pytest.raises(ExtractionError):
        extractor.extract(DOC)
    assert server["calls"] == 1
