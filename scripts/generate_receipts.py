"""Generate fictional receiving reports (PDF) and what should be read from them (JSON).

Usage: python scripts/generate_receipts.py
"""

import json
from pathlib import Path

from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen import canvas

OUT = Path(__file__).resolve().parents[1] / "data" / "receipts"

# (description, ordered, shipped, received)
RECEIPTS = [
    {"file": "REC-502", "receipt_number": "REC-502", "po_number": "PO-1004", "date": "2026-10-28", "notes": [],
     "items": [("Nitrile safety gloves, box 100", 60, 10, 8)]},  # 10 shipped, only 8 received
    {"file": "REC-503_damaged", "receipt_number": "REC-503", "po_number": "PO-1004", "date": "2026-10-29",
     "notes": ["2 boxes crushed, refused by the warehouse"], "items": [("Nitrile safety gloves, box 100", 60, 2, 2)]},
]


def main() -> None:
    (OUT / "expected").mkdir(parents=True, exist_ok=True)
    for r in RECEIPTS:
        c = canvas.Canvas(str(OUT / f"{r['file']}.pdf"), pagesize=LETTER, invariant=1)
        c.setFont("Helvetica-Bold", 18)
        c.drawString(50, 730, "RECEIVING REPORT")
        c.setFont("Helvetica", 10)
        c.drawString(50, 712, "Groupe Démo inc. - Warehouse")
        header = (("Report no.", r["receipt_number"]), ("Our PO", r["po_number"]), ("Received on", r["date"]))
        for i, (k, v) in enumerate(header):
            c.drawString(50, 680 - 14 * i, f"{k}: {v}")
        y = 610
        for x, k in ((50, "Item"), (340, "Ordered"), (430, "Shipped"), (520, "Received")):
            c.drawString(x, y, k)
        for d, ordered, shipped, received in r["items"]:
            y -= 18
            for x, v in ((50, d), (340, ordered), (430, shipped), (520, received)):
                c.drawString(x, y, str(v))
        for note in r["notes"]:
            y -= 40
            c.setFont("Helvetica-Oblique", 11)
            c.drawString(50, y, f"Note: {note}")
        c.save()
        data = {"receipt_number": r["receipt_number"], "po_number": r["po_number"], "received_date_text": r["date"],
                "lines": [{"description": d, "quantity": n} for d, _, _, n in r["items"]], "extraction_notes": r["notes"]}
        (OUT / "expected" / f"{r['file']}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


if __name__ == "__main__":
    main()
