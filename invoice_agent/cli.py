"""Command-line interface: import, po, process, export, web, review, memory, eval, annotate, report."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import config, review
from .evaluate import DATASETS, DRAFT_KEY, DRAFT_TEXT, find_regressions, run_eval, save_report
from .extractors import PURCHASE_ORDER, RECEIPT, BaseExtractor, get_extractor
from .importing import import_path
from .export import as_json, invoices_csv, lines_csv, ready
from .pipeline import EXTRACT, VERIFY, Pipeline
from .prompts import PROMPT_VERSION
from .storage import Store

ICONS = {"APPROVED": "✅", "NEEDS_REVIEW": "🟡", "REJECTED": "⛔", "FAILED": "❌"}
# Extraction only: same decisions, other words (nothing is paid, the data is ready for the books or not)
EXTRACT_WORDS = {"APPROVED": "READY", "NEEDS_REVIEW": "CHECK", "REJECTED": "DISCARDED", "FAILED": "FAILED"}


def open_store(reset: bool = False) -> Store:
    """reset: start again from the demo vendors and purchase orders in data/ (local databases only)."""
    store = Store(create=not reset)
    if reset:
        store.reset()
        import_path(store, config.DATA_DIR)
    return store


def cmd_import(args) -> int:
    store = open_store()
    reader = None
    if any(config.is_document(p) for path in args.paths for p in config.list_files(Path(path))):
        reader = get_extractor(args.extractor)
    icons = {"created": "+", "updated": "~", "unchanged": "=", "conflict": "≠", "to_confirm": "?", "invalid": "✗"}
    report = [r for path in args.paths for r in import_path(
        store, Path(path), reader, args.update, RECEIPT if args.kind == "receipt" else PURCHASE_ORDER)]
    for r in report:
        print(f"{icons[r.outcome]} {r.outcome:<10} {r.kind:<15} {r.key}" + (f"  — {r.message}" if r.message else ""))
    if any(r.outcome == "conflict" for r in report):
        print("\nConflict: the record already exists with other values. Check it, then use --update to replace it.")
    return 1 if any(r.outcome in ("conflict", "invalid") for r in report) else 0


def cmd_po(args) -> int:
    store = open_store()
    if args.action == "confirm":
        store.confirm_purchase_order(args.po_number.strip().upper(), args.vendor)
        print(f"{args.po_number} is open.")
        return 0
    for r in store.query("SELECT * FROM purchase_orders ORDER BY po_number"):
        used = store.approved_on_po(r["po_number"])
        print(f"{r['po_number']:<12} {r['status']:<11} {r['vendor_id'] or '?':<6} "
              f"{used:>12.2f} / {r['amount_before_tax']:.2f} {r['currency']}  {r['source'] or ''}")
    return 0


def print_issues(issues) -> None:
    for i in issues:
        print(f"     ↳ [{i['severity']}] {i['code']} — {i['message']}")


def cmd_review(args) -> int:
    store = open_store()
    if args.action == "list":
        for r in review.pending(store):
            print(f"#{r['id']} {r['file_name']} · {r['vendor_name']} · {r['invoice_number']} · {r['total']} {r['currency']}")
            print_issues(json.loads(r["issues_json"]))
        return 0
    pipeline = Pipeline(BaseExtractor(), store)  # a review never calls a model
    if args.action == "correct":
        pairs = [c.partition("=") for c in args.changes]
        if any(not sep for _, sep, _ in pairs):
            raise ValueError("write corrections as field=value")
        r = review.correct(pipeline, args.id, {k.strip(): v for k, _, v in pairs}, args.note, not args.no_learn)
    elif args.action == "add-vendor":
        r = review.add_vendor(pipeline, args.id, args.vendor_id, args.province, args.country)
    else:
        r = {"approve": review.approve, "reject": review.reject, "recheck": review.recheck}[args.action](pipeline, args.id)
    print(f"{ICONS[r.status]} {r.status} #{args.id}")
    print_issues(r.issues)
    if args.action == "approve" and r.status == "NEEDS_REVIEW":
        print("\nNew problems since your last look. Approve again to accept them.")
    if r.learned:
        print(f"\nRemembered for this vendor: {', '.join(r.learned)}")
    return 0


def cmd_memory(args) -> int:
    store = open_store()
    if args.action == "forget":
        review.forget(store, args.id)
        print("Forgotten.")
        return 0
    for c in store.memory(args.vendor):
        print(f"#{c['id']} {c['vendor_id']} · {c['field']}: read {c['read_value']!r}, correct {c['correct_value']!r}"
              + (f", printed {c['printed_text']!r}" if c["printed_text"] else "")
              + (f" · {c['note']}" if c["note"] else "") + f" · by {c['author']}, {c['created_at']:%Y-%m-%d}")
    return 0


def cmd_process(args) -> int:
    files: list[Path] = []
    for p in map(Path, args.paths):
        files += config.list_documents(p)
    if not files:
        print("No document (PDF, PNG, JPG) found.")
        return 1

    store = open_store(args.reset)
    mode = EXTRACT if args.extract_only else VERIFY
    if mode == VERIFY and not store.vendors():
        print("Note: no vendor in the database, every invoice will need a review. See: invoice_agent import\n")
    pipeline = Pipeline(extractor=get_extractor(args.extractor), store=store)
    print(f"Extractor: {pipeline.extractor.name} ({pipeline.extractor.model})")
    print("Mode: extract only (the reading is checked; no order, receipt or payment decision)\n"
          if mode == EXTRACT else "Mode: verify against vendors, purchase orders and receipts\n")
    for f in files:
        r = pipeline.process(f, mode=mode)
        usage = r.get("usage", {})
        cost = usage.get("cost_usd")
        meta = f"{usage.get('latency_ms', 0)} ms, {usage.get('input_tokens', 0)}+{usage.get('output_tokens', 0)} tokens"
        meta += f", US${cost:.5f}" if cost is not None else ", cost n/a"
        word = EXTRACT_WORDS[r["status"]] if mode == EXTRACT else r["status"]
        print(f"{ICONS[r['status']]} {word:<12} {f.name}  ({meta})")
        if r.get("error"):
            print(f"     ↳ {r['error']}")
        print_issues(r["issues"])
        if r.get("fatal"):
            print("\n⛔ Batch stopped: the remaining invoices would fail for the same reason.")
            break
    print(f"\nJSON results: {pipeline.results_dir}\nDatabase: {store.label}")
    return 0


def cmd_eval(args) -> int:
    extractor = get_extractor(args.extractor)
    print(f"Evaluation: {extractor.name} ({extractor.model}), prompt {PROMPT_VERSION}\n")
    custom = bool(args.invoices or args.expected)
    if custom and args.save_baseline:
        print("--save-baseline only works on the reference sets.")
        return 2
    folder, baseline = DATASETS[args.dataset]
    report = run_eval(extractor, Path(args.invoices) if args.invoices else folder / "invoices",
                      Path(args.expected) if args.expected else folder / "expected")
    if report.get("drafts_skipped"):
        print(f"  (skipped, unverified drafts: {', '.join(report['drafts_skipped'])})\n")
    for f, acc in report["field_accuracy"].items():
        bar = "█" * int(acc * 20)
        print(f"  {f:<20} {acc:>6.0%}  {bar}")
    print(f"\n  Overall accuracy: {report['overall_accuracy']:.1%} on {report['documents']} documents")
    if "decisions" in report:
        print(f"  Decisions: {report['decisions_correct']}/{report['decisions']} correct, "
              f"{len(report['false_approvals'])} false approval(s), {len(report['needless_reviews'])} needless review(s)")
        for f, w in report["wrong_decisions"].items():
            print(f"  ✗ {f}: expected {w['expected']}, got {w['got']} {w['issues']}")
    print(f"  Cost: US${report['cost_usd']:.5f} — {report['input_tokens']}+{report['output_tokens']} tokens — "
          f"{report['duration_s']} s")
    for d in report["documents_detail"]:
        if d.get("error"):
            print(f"  ❌ {d['file']}: {d['error']}")
        for field, mm in d.get("mismatches", {}).items():
            print(f"  ≠ {d['file']} · {field}: expected {mm['expected']!r}, got {mm['got']!r}")

    path = save_report(report, baseline if args.save_baseline else None)
    print(f"\nReport: {path}")
    if args.save_baseline:
        print("Saved as the new baseline.")
        return 0
    if baseline.exists() and not custom:
        regs = find_regressions(report, json.loads(baseline.read_text(encoding="utf-8")))
        if regs:
            print("\n⚠️  REGRESSIONS against the baseline:")
            for r in regs:
                print(f"   - {r}")
            return 1
        print("No regression against the baseline.")
    return 0


def cmd_annotate(args) -> int:
    """Pre-fill ground truth from the model's output, saved as a draft that a human must verify."""
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    files: list[Path] = []
    for p in map(Path, args.paths):
        files += config.list_documents(p)
    extractor = get_extractor(args.extractor)
    for f in files:
        target = out_dir / f"{f.stem}.json"
        if target.exists() and not args.force:
            print(f"= {f.name}: already annotated ({target.name}), skipped (--force to overwrite)")
            continue
        try:
            res = extractor.extract(f)
        except Exception as exc:  # noqa: BLE001
            print(f"✗ {f.name}: {exc}")
            if getattr(exc, "fatal", False):
                break
            continue
        data = {DRAFT_KEY: DRAFT_TEXT, **res.invoice.model_dump()}
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"✎ {f.name} → {target}")
    print("\nOpen each JSON next to its PDF, fix wrong fields, then delete the \"_status\" line.")
    return 0


def cmd_export(args) -> int:
    """Invoices ready for the books, to a file or to the screen."""
    rows = ready(open_store(), args.mode)
    text = {"invoices": invoices_csv, "lines": lines_csv, "json": as_json}[args.format](rows)
    if args.out:
        target = Path(args.out)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="")
        print(f"{len(rows)} invoice(s) → {target}", file=sys.stderr)
    else:
        sys.stdout.write(text.lstrip("\ufeff"))
        print(f"\n{len(rows)} invoice(s) ready ({args.mode})" if args.format != "json" else "", file=sys.stderr)
    return 0


def cmd_web(args) -> int:
    from .web.app import serve  # lazy import: only this command needs the web libraries

    return serve(open_store(args.reset), args.extractor, args.host, args.port)


def cmd_report(args) -> int:
    store = open_store()
    print("Costs by model and prompt version:")
    for r in store.query("SELECT * FROM v_cost_by_model"):
        print("  " + ", ".join(f"{k}={r[k]}" for k in r.keys()))
    rows = store.query("SELECT mode, status, COUNT(*) AS n FROM transactions GROUP BY mode, status ORDER BY mode DESC, status")
    for mode in dict.fromkeys(r["mode"] for r in rows):
        mine = [r for r in rows if r["mode"] == mode]
        total = sum(r["n"] for r in mine)
        print("\nStatuses, " + ("extract only:" if mode == EXTRACT else "verified:"))
        for r in mine:
            word = EXTRACT_WORDS.get(r["status"], r["status"]) if mode == EXTRACT else r["status"]
            print(f"  {ICONS.get(r['status'], '')} {word:<12} {r['n']} ({100 * r['n'] / total:.1f} %)")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="invoice_agent", description="Vendor invoice processing agent")
    sub = p.add_subparsers(dest="cmd", required=True)
    si = sub.add_parser("import", help="Import vendors, purchase orders and receipts (CSV, PDF, images)")
    si.add_argument("paths", nargs="+")
    si.add_argument("--extractor", choices=["gemini", "claude", "mock"], help="Used to read PDFs and images")
    si.add_argument("--kind", choices=["order", "receipt"], default="order", help="What the PDFs and images are")
    si.add_argument("--update", action="store_true", help="Replace records that have changed")
    si.set_defaults(func=cmd_import)
    so = sub.add_parser("po", help="List purchase orders, or confirm one read from a document")
    so_sub = so.add_subparsers(dest="action", required=True)
    so_sub.add_parser("list")
    sc = so_sub.add_parser("confirm")
    sc.add_argument("po_number")
    sc.add_argument("--vendor", help="vendor_id, if it was not recognized")
    so.set_defaults(func=cmd_po)
    sv = sub.add_parser("review", help="Correct, approve or reject the invoices that wait")
    sv_sub = sv.add_subparsers(dest="action", required=True)
    sv_sub.add_parser("list")
    for name in ("approve", "reject", "recheck", "correct", "add-vendor"):
        a = sv_sub.add_parser(name)
        a.add_argument("id", type=int)
        if name == "correct":
            a.add_argument("changes", nargs="+", metavar="field=value")
            a.add_argument("--note", help="Where to find the right value, for the next readings")
            a.add_argument("--no-learn", action="store_true", help="The document itself is wrong, not its reading")
        if name == "add-vendor":
            a.add_argument("vendor_id")
            a.add_argument("--province")
            a.add_argument("--country")
    sv.set_defaults(func=cmd_review)
    sm = sub.add_parser("memory", help="What was learned about each vendor")
    sm_sub = sm.add_subparsers(dest="action", required=True)
    sm_sub.add_parser("list").add_argument("vendor", nargs="?")
    sm_sub.add_parser("forget").add_argument("id", type=int)
    sm.set_defaults(func=cmd_memory)
    sw = sub.add_parser("web", help="Review page in the browser")
    sw.add_argument("--extractor", choices=["gemini", "claude", "mock"])
    sw.add_argument("--host", default="127.0.0.1", help="Other than this computer: WEB_PASSWORD is required")
    sw.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")))
    sw.add_argument("--reset", action="store_true", help="Erase the local database and start from the demo data")
    sw.set_defaults(func=cmd_web)
    sp = sub.add_parser("process", help="Process invoice PDFs")
    sp.add_argument("paths", nargs="+")
    sp.add_argument("--extractor", choices=["gemini", "claude", "mock"])
    sp.add_argument("--reset", action="store_true", help="Erase the local database and start from the demo data")
    sp.add_argument("--extract-only", action="store_true",
                    help="Only capture the data (for the books): no vendor, purchase order or receipt check")
    sp.set_defaults(func=cmd_process)
    sx = sub.add_parser("export", help="Invoices ready for the books, as CSV or JSON")
    sx.add_argument("--mode", choices=[EXTRACT, VERIFY], default=EXTRACT,
                    help="extract: invoices marked ready; verify: approved invoices")
    sx.add_argument("--format", choices=["invoices", "lines", "json"], default="invoices",
                    help="invoices: one row per invoice; lines: one row per line; json: everything")
    sx.add_argument("--out", help="File to write (default: the screen)")
    sx.set_defaults(func=cmd_export)
    se = sub.add_parser("eval", help="Evaluate extraction against the reference set")
    se.add_argument("--extractor", choices=["gemini", "claude", "mock"])
    se.add_argument("--dataset", choices=list(DATASETS), default="clean", help="clean: 8 invoices; varied: 20 harder")
    se.add_argument("--save-baseline", action="store_true")
    se.add_argument("--invoices", help="Folder of PDFs to evaluate (default: data/invoices)")
    se.add_argument("--expected", help="Folder of verified JSON files (default: data/expected)")
    sa = sub.add_parser("annotate", help="Pre-fill ground truth (drafts to verify) for external PDFs")
    sa.add_argument("paths", nargs="+")
    sa.add_argument("--out", default="data/samples_expected")
    sa.add_argument("--extractor", choices=["gemini", "claude", "mock"])
    sa.add_argument("--force", action="store_true")
    sa.set_defaults(func=cmd_annotate)
    se.set_defaults(func=cmd_eval)
    sr = sub.add_parser("report", help="Summary of costs and statuses")
    sr.set_defaults(func=cmd_report)
    args = p.parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
