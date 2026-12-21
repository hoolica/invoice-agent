"""Does the vendor memory help? Real model, same invoices, with and without one human correction.

The fictional vendor prints a large file number at the top and its real invoice number in small print, and
writes its dates day first (5 November = 05/11/2026). Invoice 1 is corrected by a person; 2 to 6 are measured.

Usage: python scripts/measure_memory.py [--extractor gemini]
"""

import argparse
import json
import sys
import tempfile
from pathlib import Path

from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from invoice_agent.extractors import get_extractor  # noqa: E402
from invoice_agent.importing import import_path  # noqa: E402
from invoice_agent.pipeline import REVIEW, Pipeline  # noqa: E402
from invoice_agent.prompts import PROMPT_VERSION  # noqa: E402
from invoice_agent.review import correct  # noqa: E402
from invoice_agent.storage import Store  # noqa: E402

VENDOR = ("R01", "Atelier Rive-Rouge inc.", "719283746RT0001", "1219283746TQ0001")
INVOICES = [  # file number printed large, invoice number printed small, printed date, ISO date, amount
    ("0045518", "RR-5520", "05/11/2026", "2026-11-05", 310.0),
    ("0045533", "RR-5527", "06/11/2026", "2026-11-06", 185.5),
    ("0045561", "RR-5541", "09/11/2026", "2026-11-09", 420.0),
    ("0045570", "RR-5548", "10/11/2026", "2026-11-10", 95.25),
    ("0045602", "RR-5563", "11/12/2026", "2026-12-11", 640.0),
    ("0045619", "RR-5570", "12/11/2026", "2026-11-12", 275.8),
]


def money(x: float) -> str:
    return f"{x:,.2f} $".replace(",", " ").replace(".", ",")


def draw(path: Path, file_no: str, number: str, printed: str, amount: float) -> None:
    gst, qst = round(amount * 0.05 + 1e-9, 2), round(amount * 0.09975 + 1e-9, 2)
    pdf = canvas.Canvas(str(path), pagesize=LETTER, invariant=1)
    pdf.setFont("Helvetica-Bold", 20)
    pdf.drawString(40, 735, VENDOR[1])
    pdf.drawRightString(570, 735, f"FACTURE  {file_no}")
    pdf.setFont("Helvetica", 10)
    y = 715
    for text in ("88 rue du Quai, Sorel-Tracy (Québec) J3P 1A1", f"TPS {VENDOR[2]}   TVQ {VENDOR[3]}", f"Date : {printed}",
                 "Votre BC : PO-3001", "Facturé à : Groupe Démo inc."):
        pdf.drawString(40, y, text)
        y -= 15
    pdf.drawString(40, 600, "Entretien mécanique")
    pdf.drawRightString(570, 600, f"1 x {money(amount)}      {money(amount)}")
    y = 550
    for label, x in (("Sous-total", amount), ("TPS 5 %", gst), ("TVQ 9,975 %", qst), ("TOTAL", amount + gst + qst)):
        pdf.drawRightString(480, y, label)
        pdf.drawRightString(570, y, money(x))
        y -= 16
    pdf.setFont("Helvetica", 7)
    pdf.drawString(40, 40, f"Folio {number} · Payable en 30 jours")
    pdf.save()


def run(extractor, folder: Path, remember: bool) -> dict:
    store = Store(f"sqlite:///{folder / f'memory_{remember}.db'}")
    import_path(store, folder / "master")
    pipeline = Pipeline(extractor, store, write_results=False)
    rows = []
    for i, (_, number, _, iso, _) in enumerate(INVOICES):
        r = pipeline.process(folder / f"r{i + 1}.pdf")
        if r["status"] == "FAILED":
            raise SystemExit(r["error"])
        data = r["data"]
        rows.append({"file": r["file"], "status": r["status"], "issues": [x["code"] for x in r["issues"]],
                     "number_read": data["invoice_number"], "number_right": data["invoice_number"] == number,
                     "date_right": data["invoice_date"] == iso, "cost_usd": r["usage"]["cost_usd"],
                     "readings": 2 if "READ_AGAIN" in [x["code"] for x in r["issues"]] else 1})
        print(("with   " if remember else "without"), rows[-1], flush=True)
        if i == 0 and remember:
            if r["status"] != REVIEW:
                raise SystemExit("invoice 1 did not need a person: nothing to learn")
            tx_id = store.query("SELECT MAX(id) AS id FROM transactions")[0]["id"]
            fixes = {"invoice_date": iso} | ({} if rows[0]["number_right"] else {"invoice_number": number})
            print("  corrected:", correct(pipeline, tx_id, fixes, note="The invoice number is after the word Folio").learned)
    store.close()
    after = rows[1:]
    return {"invoices": len(after), "numbers_right": sum(r["number_right"] for r in after),
            "dates_right": sum(r["date_right"] for r in after),
            "wrong_but_approved": sum(r["status"] == "APPROVED" and not (r["number_right"] and r["date_right"]) for r in after),
            "sent_to_a_person": sum(r["status"] == REVIEW for r in after), "readings": sum(r["readings"] for r in after),
            "cost_usd": round(sum(r["cost_usd"] or 0 for r in after), 6), "details": rows}


def main() -> None:
    args = argparse.ArgumentParser()
    args.add_argument("--extractor", default="gemini", choices=["gemini", "claude"])
    extractor = get_extractor(args.parse_args().extractor)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "master").mkdir()
        (folder / "master" / "vendors.csv").write_text(
            f"vendor_id,name,gst_number,qst_number,province,po_required\n{','.join(VENDOR)},QC,no\n", encoding="utf-8")
        (folder / "master" / "purchase_orders.csv").write_text(
            "po_number,vendor_id,amount_before_tax,status,currency,receipt_required\nPO-3001,R01,5000.00,OPEN,CAD,no\n")
        for i, (file_no, number, printed, _, amount) in enumerate(INVOICES):
            draw(folder / f"r{i + 1}.pdf", file_no, number, printed, amount)
        report = {"model": extractor.model, "prompt_version": PROMPT_VERSION,
                  "without": run(extractor, folder, False), "with": run(extractor, folder, True)}
    out = ROOT / "eval_results" / "memory.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for mode in ("without", "with"):
        print(mode, {k: v for k, v in report[mode].items() if k != "details"})


if __name__ == "__main__":
    main()
