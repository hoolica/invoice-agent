"""Evaluation against a golden set, with regression check against a saved baseline.

Two questions: are the fields read correctly, and is the final decision right? The number that matters
most is false approvals: invoices approved although they should have been stopped.
"""

from __future__ import annotations

import json
import tempfile
import time
import unicodedata
from datetime import datetime
from pathlib import Path

from . import config
from .extractors import BaseExtractor, ExtractionError
from .importing import import_path
from .pipeline import APPROVED, Pipeline
from .prompts import PROMPT_VERSION
from .schema import Invoice
from .storage import Store

SCALAR_FIELDS = [
    "vendor_name", "vendor_gst_number", "vendor_qst_number", "invoice_number", "invoice_date", "due_date",
    "po_number", "currency", "subtotal", "discount_amount", "shipping_amount",
    "gst_amount", "qst_amount", "hst_amount", "pst_amount", "sales_tax_amount", "total",
]
EVAL_DIR = config.ROOT / "eval_results"
DRAFT_KEY = "_status"
DRAFT_TEXT = "DRAFT: check every field against the PDF, fix it, then delete this line"
BASELINE = EVAL_DIR / "baseline.json"
BASELINE_VARIED = EVAL_DIR / "baseline_varied.json"
DATASETS = {"clean": (config.DATA_DIR, BASELINE), "varied": (config.DATA_DIR / "varied", BASELINE_VARIED)}


def _norm(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    s = unicodedata.normalize("NFKC", str(v)).strip().casefold()
    return " ".join(s.split())


class Decisions:
    """Runs the full checks on what the model read and compares with the planned decision."""

    def __init__(self, extractor: BaseExtractor, dataset_dir: Path):
        scenarios = json.loads((dataset_dir / "scenarios.json").read_text(encoding="utf-8"))
        self.expected = {s["file"]: s["expected_status"] for s in scenarios}
        self.store = Store(Path(tempfile.mkdtemp()) / "eval.db")  # never the real database
        import_path(self.store, dataset_dir)
        self.pipeline = Pipeline(extractor, self.store, write_results=False)
        self.got: dict[str, str] = {}
        self.issues: dict[str, list[str]] = {}

    def decide(self, doc: Path, inv: Invoice | None) -> None:
        if inv is None:
            self.got[doc.name] = "FAILED"
            return
        status, issues = self.pipeline.decide_and_save(self.pipeline.new_tx(doc), inv.model_copy(deep=True))[:2]
        self.got[doc.name] = status
        self.issues[doc.name] = [i.code for i in issues if i.severity != "WARNING"]

    def report(self) -> dict:
        wrong = {f: s for f, s in self.got.items() if s != self.expected.get(f)}
        return {"decisions_correct": len(self.got) - len(wrong), "decisions": len(self.got),
                "false_approvals": sorted(f for f, s in wrong.items() if s == APPROVED),
                "needless_reviews": sorted(f for f in wrong if self.expected.get(f) == APPROVED),
                "wrong_decisions": {f: {"expected": self.expected.get(f), "got": s, "issues": self.issues.get(f, [])}
                                    for f, s in wrong.items()}}


def compare(pred: Invoice, exp: Invoice) -> dict[str, bool]:
    out = {f: _norm(getattr(pred, f)) == _norm(getattr(exp, f)) for f in SCALAR_FIELDS}
    out["line_items_count"] = len(pred.line_items) == len(exp.line_items)
    out["line_items_amounts"] = sorted(_norm(li.amount) for li in pred.line_items) == sorted(
        _norm(li.amount) for li in exp.line_items)
    return out


def run_eval(extractor: BaseExtractor, invoices_dir: Path | None = None, expected_dir: Path | None = None) -> dict:
    invoices_dir = invoices_dir or config.DATA_DIR / "invoices"
    expected_dir = expected_dir or config.DATA_DIR / "expected"
    per_doc, totals, drafts = [], {}, []
    cost, tokens_in, tokens_out = 0.0, 0, 0
    t0 = time.perf_counter()
    dataset_dir = invoices_dir.parent
    decisions = Decisions(extractor, dataset_dir) if (dataset_dir / "scenarios.json").exists() else None

    for pdf in config.list_documents(invoices_dir):
        exp_path = expected_dir / f"{pdf.stem}.json"
        if not exp_path.exists():
            continue
        raw = json.loads(exp_path.read_text(encoding="utf-8"))
        if DRAFT_KEY in raw:  # unverified draft
            drafts.append(pdf.name)
            continue
        expected = Invoice.model_validate(raw)
        try:
            res = extractor.extract(pdf)
        except ExtractionError as exc:
            if exc.fatal:
                raise
            per_doc.append({"file": pdf.name, "error": str(exc)})
            if decisions:
                decisions.decide(pdf, None)
            for f in SCALAR_FIELDS + ["line_items_count", "line_items_amounts"]:
                totals.setdefault(f, []).append(False)
            continue
        cmp = compare(res.invoice, expected)
        if decisions:
            decisions.decide(pdf, res.invoice)
        for f, ok in cmp.items():
            totals.setdefault(f, []).append(ok)
        cost += res.cost_usd or 0
        tokens_in += res.input_tokens
        tokens_out += res.output_tokens
        mismatches = {f: {"expected": getattr(expected, f, None), "got": getattr(res.invoice, f, None)}
                      for f, ok in cmp.items() if not ok and f in SCALAR_FIELDS}
        per_doc.append({"file": pdf.name, "accuracy": round(sum(cmp.values()) / len(cmp), 3),
                        "mismatches": mismatches})

    field_acc = {f: round(sum(v) / len(v), 3) for f, v in totals.items()}
    all_checks = [ok for v in totals.values() for ok in v]
    return {
        "date": datetime.now().isoformat(timespec="seconds"),
        "extractor": extractor.name, "model": extractor.model, "prompt_version": PROMPT_VERSION,
        "dataset": str(invoices_dir.resolve().relative_to(config.ROOT)) if invoices_dir.resolve().is_relative_to(
            config.ROOT) else invoices_dir.name, "documents": len(per_doc), "drafts_skipped": drafts,
        "overall_accuracy": round(sum(all_checks) / len(all_checks), 3) if all_checks else 0.0,
        **(decisions.report() if decisions else {}),
        "field_accuracy": field_acc,
        "cost_usd": round(cost, 6), "input_tokens": tokens_in, "output_tokens": tokens_out,
        "duration_s": round(time.perf_counter() - t0, 1),
        "documents_detail": per_doc,
    }


def find_regressions(report: dict, baseline: dict, tolerance: float = 0.0) -> list[str]:
    regs = []
    for f, base_acc in baseline.get("field_accuracy", {}).items():
        new_acc = report["field_accuracy"].get(f)
        if new_acc is not None and new_acc < base_acc - tolerance:
            regs.append(f"{f}: {base_acc:.0%} → {new_acc:.0%}")
    new_false = set(report.get("false_approvals", [])) - set(baseline.get("false_approvals", []))
    regs += [f"false approval: {f}" for f in sorted(new_false)]
    return regs


def save_report(report: dict, baseline: Path | None = None) -> Path:
    EVAL_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = EVAL_DIR / f"{stamp}_{report['model']}_{report['prompt_version']}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if baseline:
        baseline.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
