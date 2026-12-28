"""Extract only: the data of any invoice, checked for reading mistakes, without orders, receipts or payment."""

import json

import pytest

from invoice_agent import config
from invoice_agent.extractors import MockExtractor
from invoice_agent.pipeline import APPROVED, EXTRACT, REJECTED, REVIEW, VERIFY, Pipeline
from invoice_agent.review import add_vendor, approve, correct, reject, to_verification

INVOICES = config.DATA_DIR / "invoices"
FILES = sorted(INVOICES.glob("*.pdf"))
# Same invoices as data/scenarios.json; only the reading counts now
EXTRACTED = {"01": APPROVED, "02": REVIEW, "03": APPROVED, "04": APPROVED, "05": REVIEW, "06": REJECTED,
             "07": APPROVED, "08": APPROVED}
# Codes that only mean something against a vendor list, an order or a receipt
VERIFY_ONLY = {"UNKNOWN_VENDOR", "VENDOR_TO_CONFIRM", "VENDOR_NAME_CONFLICT", "VENDOR_NAME_MISMATCH",
               "GST_NUMBER_MISMATCH", "QST_MISSING", "QST_NUMBER_MISMATCH", "HST_OLD_RATE", "PO_UNKNOWN", "PO_CLOSED",
               "PO_OTHER_VENDOR", "PO_CURRENCY_MISMATCH", "PO_EXCEEDED", "PO_MISSING", "NO_PO_ACCEPTED"}


@pytest.fixture
def pipeline(store):
    return Pipeline(MockExtractor(), store, write_results=False)


def ids(store) -> dict[str, int]:
    return {r["file_name"][:2]: r["id"] for r in store.query("SELECT id, file_name FROM transactions ORDER BY id")}


def test_only_the_reading_is_checked(pipeline, store):
    results = {f.name[:2]: pipeline.process(f, mode=EXTRACT) for f in FILES}
    assert {k: r["status"] for k, r in results.items()} == EXTRACTED
    assert all(r["mode"] == EXTRACT for r in results.values())
    codes = {i["code"] for r in results.values() for i in r["issues"]}
    assert not codes & VERIFY_ONLY
    assert codes & {"QST_MISMATCH", "LINES_SUBTOTAL_MISMATCH"}  # misread or wrong figures still stop it
    assert store.query("SELECT COUNT(*) AS n FROM invoice_lines")[0]["n"] == 0
    assert {r["mode"] for r in store.query("SELECT mode FROM transactions")} == {EXTRACT}


def test_default_is_still_the_verification(pipeline):
    assert pipeline.process(FILES[2])["status"] == REVIEW  # 03: above its purchase order
    assert pipeline.process(FILES[0])["mode"] == VERIFY


def test_unknown_mode_is_refused(pipeline):
    with pytest.raises(ValueError):
        pipeline.process(FILES[0], mode="both")


@pytest.mark.parametrize("first,second", [(EXTRACT, VERIFY), (VERIFY, EXTRACT)])
def test_one_invoice_exists_once_whatever_the_mode(pipeline, first, second):
    """06 is 01 again, in another file."""
    assert pipeline.process(FILES[0], mode=first)["status"] == APPROVED
    result = pipeline.process(FILES[5], mode=second)
    assert result["status"] == REJECTED
    assert [i["code"] for i in result["issues"] if i["severity"] == "CRITICAL"] == ["DUPLICATE"]


def test_send_to_verification_gives_the_same_decision_as_a_verification(store, pipeline):
    """No second reading: same data, every check."""
    for f in FILES:
        pipeline.process(f, mode=EXTRACT)
    calls_before = store.query("SELECT COUNT(*) AS n FROM transactions")[0]["n"]
    scenarios = {s["file"][:2]: s["expected_status"] for s in
                 json.loads((config.DATA_DIR / "scenarios.json").read_text(encoding="utf-8"))}
    for key, tx_id in ids(store).items():
        if EXTRACTED[key] == REJECTED:
            continue
        assert to_verification(pipeline, tx_id).status == scenarios[key], key
        assert store.invoice(tx_id)["mode"] == VERIFY
    assert store.query("SELECT COUNT(*) AS n FROM transactions")[0]["n"] == calls_before
    history = json.loads(store.invoice(ids(store)["01"])["issues_json"])
    assert "SENT_TO_VERIFICATION" in {i["code"] for i in history}


def test_sent_once_only(pipeline, store):
    pipeline.process(FILES[0], mode=EXTRACT)
    tx_id = ids(store)["01"]
    to_verification(pipeline, tx_id)
    with pytest.raises(ValueError):
        to_verification(pipeline, tx_id)


def test_discarded_or_verified_invoices_cannot_be_sent(pipeline, store):
    pipeline.process(FILES[0], mode=EXTRACT)
    pipeline.process(FILES[5], mode=EXTRACT)  # duplicate: discarded
    pipeline.process(FILES[1])               # verified already
    for key in ("06", "02"):
        with pytest.raises(ValueError):
            to_verification(pipeline, ids(store)[key])


def test_a_verified_order_is_not_used_up_by_extracted_data(pipeline, store):
    """03 is above its order. Extracted and marked ready, it must not spend the order of the real payment."""
    assert pipeline.process(FILES[2], mode=EXTRACT)["status"] == APPROVED
    assert pipeline.process(FILES[6], mode=EXTRACT)["status"] == APPROVED  # 07: no order, small amount
    po, vendor = store.invoice(ids(store)["03"])["po_number"], store.invoice(ids(store)["07"])["vendor_id"]
    assert po and vendor
    assert store.approved_on_po(po) == 0
    assert store.approved_without_po(vendor, 30) == 0


def test_correct_then_ready_stays_extracted(pipeline, store):
    """02: QST miscalculated on the invoice itself. The person accepts it as printed."""
    pipeline.process(FILES[1], mode=EXTRACT)
    tx_id = ids(store)["02"]
    inv = json.loads(store.invoice(tx_id)["data_json"])
    assert correct(pipeline, tx_id, {"invoice_number": inv["invoice_number"] + "-B"}, learn=False).status == REVIEW
    assert approve(pipeline, tx_id, "ana").status == APPROVED
    row = store.invoice(tx_id)
    assert row["mode"] == EXTRACT
    assert any(i["code"] == "HUMAN_DECISION" and "ana" in i["message"] for i in json.loads(row["issues_json"]))


def test_discard(pipeline, store):
    pipeline.process(FILES[1], mode=EXTRACT)
    assert reject(pipeline, ids(store)["02"], "ana").status == REJECTED
    assert store.invoice(ids(store)["02"])["mode"] == EXTRACT


def test_no_vendor_file_in_extract_mode(pipeline, store):
    pipeline.process(FILES[1], mode=EXTRACT)
    with pytest.raises(ValueError):
        add_vendor(pipeline, ids(store)["02"], "V900")


def test_commands(store, store_url, monkeypatch, capsys, tmp_path):
    from invoice_agent import cli
    from invoice_agent.storage import Store

    monkeypatch.setattr(cli, "open_store", lambda *a, **k: Store(store_url))
    monkeypatch.setattr(cli, "get_extractor", lambda *a, **k: MockExtractor())
    monkeypatch.setattr(Pipeline, "_write", lambda *a, **k: None)

    def run(*args):
        code = cli.main(list(args))
        out = capsys.readouterr()
        return code, out.out + out.err

    code, out = run("process", str(INVOICES / "03_imprimerie_rive_nord.pdf"), "--extract-only")
    assert code == 0 and "READY" in out and "PO_EXCEEDED" not in out
    code, out = run("export", "--format", "json")
    assert code == 0 and json.loads(out)[0]["invoice_number"]
    target = tmp_path / "out" / "invoices.csv"
    assert run("export", "--format", "invoices", "--out", str(target))[0] == 0
    assert target.read_text(encoding="utf-8-sig").startswith("id,vendor_id")
    code, out = run("export", "--mode", "verify")
    assert code == 0 and "0 invoice" in out
    with pytest.raises(SystemExit):
        run("export", "--mode", "both")
    code, out = run("report")
    assert code == 0 and "extract only:" in out and "READY" in out and "verified:" not in out


def test_two_people_send_the_same_invoice_at_once(pipeline, store, store_url):
    import threading

    from invoice_agent.extractors import BaseExtractor
    from invoice_agent.storage import Store

    pipeline.process(FILES[0], mode=EXTRACT)
    tx_id, barrier, outcomes = ids(store)["01"], threading.Barrier(2), []

    def work():
        s = Store(store_url)
        barrier.wait()
        try:
            outcomes.append(to_verification(Pipeline(BaseExtractor(), s), tx_id).status)
        except ValueError:
            outcomes.append("refused")
        s.close()

    threads = [threading.Thread(target=work) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(outcomes) == [APPROVED, "refused"]
    trail = [i["code"] for i in json.loads(store.invoice(tx_id)["issues_json"])]
    assert trail.count("SENT_TO_VERIFICATION") == 1
