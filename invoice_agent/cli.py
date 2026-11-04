"""Command-line interface: process, eval, annotate, report."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import config
from .evaluate import BASELINE, DRAFT_KEY, DRAFT_TEXT, find_regressions, run_eval, save_report
from .extractors import get_extractor
from .pipeline import Pipeline
from .prompts import PROMPT_VERSION
from .storage import Store

ICONS = {"APPROVED": "✅", "NEEDS_REVIEW": "🟡", "REJECTED": "⛔", "FAILED": "❌"}


def cmd_process(args) -> int:
    if args.reset and config.DB_PATH.exists():
        config.DB_PATH.unlink()
    files: list[Path] = []
    for p in map(Path, args.paths):
        files += config.list_documents(p)
    if not files:
        print("No document (PDF, PNG, JPG) found.")
        return 1

    pipeline = Pipeline(extractor=get_extractor(args.extractor), store=Store())
    print(f"Extractor: {pipeline.extractor.name} ({pipeline.extractor.model})\n")
    for f in files:
        r = pipeline.process(f)
        usage = r.get("usage", {})
        cost = usage.get("cost_usd")
        meta = f"{usage.get('latency_ms', 0)} ms, {usage.get('input_tokens', 0)}+{usage.get('output_tokens', 0)} tokens"
        meta += f", US${cost:.5f}" if cost is not None else ", cost n/a"
        print(f"{ICONS[r['status']]} {r['status']:<12} {f.name}  ({meta})")
        if r.get("error"):
            print(f"     ↳ {r['error']}")
        for i in r["issues"]:
            print(f"     ↳ [{i['severity']}] {i['code']} — {i['message']}")
        if r.get("fatal"):
            print("\n⛔ Batch stopped: the remaining invoices would fail for the same reason.")
            break
    print(f"\nJSON results: {pipeline.results_dir}\nSQLite log: {config.DB_PATH}")
    return 0


def cmd_eval(args) -> int:
    extractor = get_extractor(args.extractor)
    print(f"Evaluation: {extractor.name} ({extractor.model}), prompt {PROMPT_VERSION}\n")
    custom = bool(args.invoices or args.expected)
    if custom and args.save_baseline:
        print("--save-baseline only works on the default reference set.")
        return 2
    report = run_eval(extractor, Path(args.invoices) if args.invoices else None,
                      Path(args.expected) if args.expected else None)
    if report.get("drafts_skipped"):
        print(f"  (skipped, unverified drafts: {', '.join(report['drafts_skipped'])})\n")
    for f, acc in report["field_accuracy"].items():
        bar = "█" * int(acc * 20)
        print(f"  {f:<20} {acc:>6.0%}  {bar}")
    print(f"\n  Overall accuracy: {report['overall_accuracy']:.1%} on {report['documents']} documents")
    print(f"  Cost: US${report['cost_usd']:.5f} — {report['input_tokens']}+{report['output_tokens']} tokens — "
          f"{report['duration_s']} s")
    for d in report["documents_detail"]:
        if d.get("error"):
            print(f"  ❌ {d['file']}: {d['error']}")
        for field, mm in d.get("mismatches", {}).items():
            print(f"  ≠ {d['file']} · {field}: expected {mm['expected']!r}, got {mm['got']!r}")

    path = save_report(report, as_baseline=args.save_baseline)
    print(f"\nReport: {path}")
    if args.save_baseline:
        print("Saved as the new baseline.")
        return 0
    if BASELINE.exists() and not custom:
        regs = find_regressions(report, json.loads(BASELINE.read_text(encoding="utf-8")))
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


def cmd_report(args) -> int:
    store = Store()
    print("Costs by model and prompt version:")
    for r in store.query("SELECT * FROM v_cost_by_model"):
        print("  " + ", ".join(f"{k}={r[k]}" for k in r.keys()))
    print("\nStatuses:")
    for r in store.query("SELECT * FROM v_status_summary"):
        print(f"  {ICONS.get(r['status'], '')} {r['status']:<12} {r['documents']} ({r['pct']} %)")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="invoice_agent", description="Vendor invoice processing agent")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("process", help="Process invoice PDFs")
    sp.add_argument("paths", nargs="+")
    sp.add_argument("--extractor", choices=["gemini", "claude", "mock"])
    sp.add_argument("--reset", action="store_true", help="Start from an empty log")
    sp.set_defaults(func=cmd_process)
    se = sub.add_parser("eval", help="Evaluate extraction against the reference set")
    se.add_argument("--extractor", choices=["gemini", "claude", "mock"])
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
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
