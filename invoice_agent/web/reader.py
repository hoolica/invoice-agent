"""Reads the queued documents one by one, in the background: the page answers at once."""

from __future__ import annotations

import sys
import tempfile
import threading
from pathlib import Path

from ..extractors import BaseExtractor, get_extractor
from ..pipeline import FAILED, Pipeline
from ..storage import Store


class Reader:
    """The queue is in the database, so a restart continues where the last run stopped."""

    def __init__(self, store: Store, extractor: str | BaseExtractor | None = None):
        self.store, self._extractor = store, extractor
        self.problem: str | None = None  # why reading is paused, shown on the page
        self.current: str | None = None
        self._wake, self._stop = threading.Event(), False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True, name="reader")
        self._thread.start()
        self.wake()

    def stop(self) -> None:
        self._stop = True
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)

    def wake(self) -> None:
        self._wake.set()

    def resume(self) -> None:
        self.problem = None
        self.wake()

    def _loop(self) -> None:
        while not self._stop:
            self._wake.wait()
            self._wake.clear()
            try:
                self.run()
            except Exception as exc:  # noqa: BLE001: a dead thread would leave the queue stuck without a word
                self._pause(exc)

    def run(self) -> None:
        """Read everything that waits, or stop at the first problem that would also hit the next ones."""
        while not self._stop and self.problem is None and (waiting := self.store.waiting_documents()):
            try:
                pipeline = Pipeline(self._get_extractor(), self.store, write_results=False)
            except Exception as exc:  # noqa: BLE001: API key missing...
                self._pause(exc)
                return
            self._read(pipeline, waiting[0])

    def _read(self, pipeline: Pipeline, doc) -> None:
        self.current = doc["sha256"]
        try:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / doc["name"]
                path.write_bytes(self.store.document(doc["sha256"])["content"])
                try:
                    result = pipeline.process(path, run_id=doc["run_id"], mode=doc["mode"])
                    if result.get("fatal"):
                        self.problem = result["error"]
                except Exception as exc:  # noqa: BLE001: one bad document must not block the others
                    print(f"{doc['name']}: {type(exc).__name__}: {exc}", file=sys.stderr)
                    self.store.save(pipeline.new_tx(path, doc["mode"]) | {
                        "run_id": doc["run_id"], "status": FAILED, "error": f"Unexpected error ({type(exc).__name__})"}, None)
        finally:
            self.current = None

    def _get_extractor(self) -> BaseExtractor:
        if not isinstance(self._extractor, BaseExtractor):
            self._extractor = get_extractor(self._extractor)
        return self._extractor

    def _pause(self, exc: Exception) -> None:
        print(f"Reading paused: {type(exc).__name__}: {exc}", file=sys.stderr)
        self.problem = f"{type(exc).__name__}: {str(exc)[:200]}"
