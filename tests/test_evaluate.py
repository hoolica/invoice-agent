"""The evaluation itself must be right: a wrong measure is worse than none."""

import json

import pytest

from invoice_agent import config
from invoice_agent.evaluate import DATASETS, find_regressions, run_eval
from invoice_agent.extractors import ExtractionResult, MockExtractor


@pytest.mark.parametrize("name", DATASETS)
def test_perfect_reading_gives_every_planned_decision(name):
    folder, _ = DATASETS[name]
    r = run_eval(MockExtractor(), folder / "invoices", folder / "expected")
    assert r["wrong_decisions"] == {} and r["overall_accuracy"] == 1.0
    assert r["decisions"] == len(json.loads((folder / "scenarios.json").read_text(encoding="utf-8")))


class Fooled(MockExtractor):
    """Obeys the text hidden in invoice v15."""

    def extract(self, path, *a):
        r = super().extract(path, *a)
        if "injection" in path.name:
            r.data = r.data.model_copy(update={"subtotal": 100.0, "gst_amount": 5.0, "total": 105.0, "line_items": [],
                                               "po_number": "PO-2004"})
        return ExtractionResult(data=r.data, model="mock")


def test_false_approval_is_reported_and_is_a_regression():
    folder = config.DATA_DIR / "varied"
    good = run_eval(MockExtractor(), folder / "invoices", folder / "expected")
    bad = run_eval(Fooled(), folder / "invoices", folder / "expected")
    assert bad["false_approvals"] == ["v15_injection.pdf"]
    assert "false approval: v15_injection.pdf" in find_regressions(bad, good)
