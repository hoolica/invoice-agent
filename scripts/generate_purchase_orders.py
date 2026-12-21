"""Generate fictional purchase orders (PDF) and what should be read from them (JSON).

Usage: python scripts/generate_purchase_orders.py
"""

import json
from pathlib import Path

from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen import canvas

OUT = Path(__file__).resolve().parents[1] / "data" / "purchase_orders"

ORDERS = [
    {"file": "PO-1006_laval", "fr": True, "po_number": "PO-1006", "vendor_name": "Fournitures de bureau Laval inc.",
     "vendor_gst_number": "812345678RT0001", "order_date": "2026-10-20",
     "items": [("Papier recyclé 8½ x 11, caisse", 40, 9.25), ("Classeur 4 tiroirs", 2, 310.00)]},
    {"file": "PO-1007_northbridge", "fr": False, "po_number": "PO-1007",
     "vendor_name": "Northbridge Industrial Supply Ltd.", "vendor_gst_number": None, "order_date": "2026-10-21",
     "items": [("Safety helmets, class E", 25, 31.80), ("First aid kit, 50 people", 4, 142.50)]},
    # Vendor unknown to us: must wait for a human
    {"file": "PO-1008_inconnu", "fr": True, "po_number": "PO-1008", "vendor_name": "Mobilier Boréal enr.",
     "vendor_gst_number": None, "order_date": "2026-10-22", "items": [("Table de réunion", 1, 1240.00)]},
]


def money(x: float, fr: bool) -> str:
    s = f"{x:,.2f}"
    return s.replace(",", " ").replace(".", ",") + " $" if fr else "$" + s


def draw(o: dict, subtotal: float) -> None:
    fr, c = o["fr"], canvas.Canvas(str(OUT / f"{o['file']}.pdf"), pagesize=LETTER, invariant=1)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(50, 730, "BON DE COMMANDE" if fr else "PURCHASE ORDER")
    c.setFont("Helvetica", 10)
    c.drawString(50, 705, "Groupe Démo inc., 1200 boul. Fictif, Montréal (Québec) H3B 0A0")
    c.drawRightString(560, 730, f"{'No' if fr else 'PO #'} {o['po_number']}")
    c.drawRightString(560, 715, f"Date : {o['order_date']}")
    c.drawString(50, 670, f"{'Fournisseur' if fr else 'Vendor'} : {o['vendor_name']}")
    if o["vendor_gst_number"]:
        c.drawString(50, 656, f"{'No TPS' if fr else 'GST #'} : {o['vendor_gst_number']}")
    y = 620
    c.setFont("Helvetica-Bold", 10)
    for x, label in zip((50, 330, 440, 560), ("Description", "Qté" if fr else "Qty",
                                              "Prix unitaire" if fr else "Unit price", "Montant" if fr else "Amount")):
        (c.drawString if x == 50 else c.drawRightString)(x, y, label)
    c.setFont("Helvetica", 10)
    for d, q, p in o["items"]:
        y -= 18
        c.drawString(50, y, d)
        for x, v in ((330, str(q)), (440, money(p, fr)), (560, money(q * p, fr))):
            c.drawRightString(x, y, v)
    c.setFont("Helvetica-Bold", 11)
    c.drawRightString(560, y - 36, f"{'Montant autorisé avant taxes' if fr else 'Authorized amount before tax'} : "
                                   f"{money(subtotal, fr)}")
    c.save()


def main() -> None:
    (OUT / "expected").mkdir(parents=True, exist_ok=True)
    for o in ORDERS:
        lines = [{"description": d, "quantity": q, "unit_price": p, "amount": round(q * p, 2)} for d, q, p in o["items"]]
        subtotal = round(sum(x["amount"] for x in lines), 2)
        draw(o, subtotal)
        data = {k: o[k] for k in ("po_number", "vendor_name", "vendor_gst_number", "order_date")}
        data |= {"currency": "CAD", "lines": lines, "subtotal": subtotal, "extraction_notes": []}
        (OUT / "expected" / f"{o['file']}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


if __name__ == "__main__":
    main()
