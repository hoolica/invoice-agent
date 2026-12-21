"""Generate the fictional test invoices (PDF) and their expected results (JSON).

Usage: python scripts/generate_invoices.py
"""

from __future__ import annotations

import json
import random
import subprocess
import tempfile
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from PIL import Image, ImageFilter
from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[1]
INVOICES_DIR = ROOT / "data" / "invoices"
EXPECTED_DIR = ROOT / "data" / "expected"

BILL_TO = "Groupe Démo inc., 1200 boul. Fictif, Montréal (Québec) H3B 0A0"


def money(x) -> float:
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def lines(*items):
    return [
        {"description": d, "quantity": q, "unit_price": p, "amount": money(Decimal(str(q)) * Decimal(str(p)))}
        for d, q, p in items
    ]


def qc_taxes(subtotal):
    s = Decimal(str(subtotal))
    return money(s * Decimal("0.05")), money(s * Decimal("0.09975"))


# Scenarios

LAVAL = {
    "vendor_name": "Fournitures de bureau Laval inc.",
    "vendor_address": "455 boul. des Laurentides, Laval (Québec) H7G 2V1",
    "vendor_gst_number": "812345678RT0001",
    "vendor_qst_number": "1212345678TQ0001",
}

SCENARIOS = []

# 01 — Clean invoice → APPROVED
l1 = lines(("Papier 8½ x 11, caisse de 10 rames", 20, 8.50),
           ("Cartouche d'encre noire HP 962XL", 4, 89.99),
           ("Chaise de bureau ergonomique", 2, 245.00))
st1 = sum(Decimal(str(l["amount"])) for l in l1)
g1, q1 = qc_taxes(st1)
SCENARIOS.append({
    "file": "01_fournitures_laval", "lang": "fr", "scan": False,
    "scenario": "Clean invoice, everything consistent",
    "expected_status": "APPROVED",
    "data": {**LAVAL, "invoice_number": "FBL-2026-0412", "invoice_date": "2026-10-05",
             "due_date": "2026-11-04", "po_number": "PO-1001", "line_items": l1,
             "subtotal": money(st1), "gst_amount": g1, "qst_amount": q1, "hst_amount": None,
             "total": money(st1 + Decimal(str(g1)) + Decimal(str(q1)))},
})

# 02 — Abbreviated vendor name + QST at 9.5 % instead of 9.975 % → REVIEW
l2 = lines(("Main-d'œuvre plombier (heures)", 6, 95.00),
           ("Chauffe-eau 40 gal. et raccords", 1, 312.40))
st2 = sum(Decimal(str(l["amount"])) for l in l2)
g2 = money(st2 * Decimal("0.05"))
q2_wrong = money(st2 * Decimal("0.095"))
SCENARIOS.append({
    "file": "02_plomberie_st_hubert", "lang": "fr", "scan": False,
    "scenario": "Abbreviated vendor name (fuzzy match) and QST miscalculated (9.5 %)",
    "expected_status": "NEEDS_REVIEW",
    "data": {"vendor_name": "Plomberie St-Hubert",
             "vendor_address": "88 rue Principale, Saint-Hubert (Québec) J3Y 1A1",
             "vendor_gst_number": "823456789RT0001", "vendor_qst_number": "1223456789TQ0001",
             "invoice_number": "PSH-7781", "invoice_date": "2026-10-08", "due_date": "2026-10-23",
             "po_number": "PO-1002", "line_items": l2, "subtotal": money(st2),
             "gst_amount": g2, "qst_amount": q2_wrong, "hst_amount": None,
             "total": money(st2 + Decimal(str(g2)) + Decimal(str(q2_wrong)))},
})

# 03 — Amount above the purchase order → REVIEW
l3 = lines(("Dépliants 3 volets, couleur", 500, 1.10), ("Affiches 24 x 36", 20, 20.00))
st3 = sum(Decimal(str(l["amount"])) for l in l3)
g3, q3 = qc_taxes(st3)
SCENARIOS.append({
    "file": "03_imprimerie_rive_nord", "lang": "fr", "scan": False,
    "scenario": "Subtotal above the purchase order's authorized amount",
    "expected_status": "NEEDS_REVIEW",
    "data": {"vendor_name": "Imprimerie Rive-Nord ltée",
             "vendor_address": "2100 ch. du Lac, Terrebonne (Québec) J6W 4K3",
             "vendor_gst_number": "834567890RT0001", "vendor_qst_number": "1234567890TQ0001",
             "invoice_number": "IRN-26-0193", "invoice_date": "2026-10-09", "due_date": "2026-11-08",
             "po_number": "PO-1003", "line_items": l3, "subtotal": money(st3),
             "gst_amount": g3, "qst_amount": q3, "hst_amount": None,
             "total": money(st3 + Decimal(str(g3)) + Decimal(str(q3)))},
})

# 04 — English invoice, Ontario vendor, 13 % HST → APPROVED
l4 = lines(("Nitrile safety gloves, box of 100", 50, 12.40), ("Steel shelving unit 72\"", 3, 649.00))
st4 = sum(Decimal(str(l["amount"])) for l in l4)
h4 = money(st4 * Decimal("0.13"))
SCENARIOS.append({
    "file": "04_northbridge_supply_en", "lang": "en", "scan": False,
    "scenario": "English invoice, Ontario, 13 % HST",
    "expected_status": "APPROVED",
    "data": {"vendor_name": "Northbridge Industrial Supply Ltd.",
             "vendor_address": "77 Industrial Pkwy, Toronto, ON M9W 5T2",
             "vendor_gst_number": "845678901RT0001", "vendor_qst_number": None,
             "invoice_number": "NB-104552", "invoice_date": "2026-10-12", "due_date": "2026-11-11",
             "po_number": "PO-1004", "line_items": l4, "subtotal": money(st4),
             "gst_amount": None, "qst_amount": None, "hst_amount": h4,
             "total": money(st4 + Decimal(str(h4)))},
})

# 05 — Lines ≠ subtotal, closed PO, malformed QST number → REVIEW
l5 = lines(("Entretien ménager bureaux (visites)", 4, 125.00), ("Produits nettoyants", 1, 80.00))
st5_printed = 600.00  # lines add up to 580.00
g5, q5 = qc_taxes(st5_printed)
SCENARIOS.append({
    "file": "05_nettoyage_express", "lang": "fr", "scan": False,
    "scenario": "Lines ≠ subtotal, closed purchase order, malformed QST number",
    "expected_status": "NEEDS_REVIEW",
    "data": {"vendor_name": "Nettoyage Express Montréal inc.",
             "vendor_address": "3400 rue Ontario Est, Montréal (Québec) H1W 1P9",
             "vendor_gst_number": "856789012RT0001", "vendor_qst_number": "124567890TQ001",
             "invoice_number": "NEM-0057", "invoice_date": "2026-10-14", "due_date": "2026-10-28",
             "po_number": "PO-1005", "line_items": l5, "subtotal": st5_printed,
             "gst_amount": g5, "qst_amount": q5, "hst_amount": None,
             "total": money(Decimal("600.00") + Decimal(str(g5)) + Decimal(str(q5)))},
})

# 06 — Duplicate of 01 → REJECTED
SCENARIOS.append({
    "file": "06_fournitures_laval_doublon", "lang": "fr", "scan": False,
    "scenario": "Duplicate: same vendor and number as invoice 01",
    "expected_status": "REJECTED",
    "data": json.loads(json.dumps(SCENARIOS[0]["data"])),
})

# 07 — Scanned (skewed image), no PO, $375 from a known vendor → APPROVED
l7 = lines(("Conception graphique — logo et charte", 1, 375.00))
st7 = sum(Decimal(str(l["amount"])) for l in l7)
g7, q7 = qc_taxes(st7)
SCENARIOS.append({
    "file": "07_imprimerie_scan", "lang": "fr", "scan": True,
    "scenario": "Scanned invoice (image), no purchase order, small amount from a known vendor",
    "expected_status": "APPROVED",
    "data": {"vendor_name": "Imprimerie Rive-Nord ltée",
             "vendor_address": "2100 ch. du Lac, Terrebonne (Québec) J6W 4K3",
             "vendor_gst_number": "834567890RT0001", "vendor_qst_number": "1234567890TQ0001",
             "invoice_number": "IRN-26-0201", "invoice_date": "2026-10-15", "due_date": "2026-11-14",
             "po_number": None, "line_items": l7, "subtotal": money(st7),
             "gst_amount": g7, "qst_amount": q7, "hst_amount": None,
             "total": money(st7 + Decimal(str(g7)) + Decimal(str(q7)))},
})

# 08 — Vendor not in the master file → REVIEW
l8 = lines(("Soutien informatique (heures)", 2, 150.00))
st8 = sum(Decimal(str(l["amount"])) for l in l8)
g8, q8 = qc_taxes(st8)
SCENARIOS.append({
    "file": "08_fournisseur_inconnu", "lang": "fr", "scan": False,
    "scenario": "Vendor not in the vendor master file",
    "expected_status": "NEEDS_REVIEW",
    "data": {"vendor_name": "Services Informatiques Zénith",
             "vendor_address": "15 rue King, Sherbrooke (Québec) J1H 1N5",
             "vendor_gst_number": "867890123RT0001", "vendor_qst_number": "1256789012TQ0001",
             "invoice_number": "Z-2026-031", "invoice_date": "2026-10-16", "due_date": "2026-11-15",
             "po_number": None, "line_items": l8, "subtotal": money(st8),
             "gst_amount": g8, "qst_amount": q8, "hst_amount": None,
             "total": money(st8 + Decimal(str(g8)) + Decimal(str(q8)))},
})


# PDF rendering

LABELS = {
    "fr": dict(title="FACTURE", number="No de facture", date="Date", due="Échéance", po="Bon de commande",
               bill_to="Facturer à", desc="Description", qty="Qté", unit="Prix unitaire", amount="Montant",
               subtotal="Sous-total", gst="TPS (5 %)", qst="TVQ (9,975 %)", hst="TVH (13 %)", total="TOTAL",
               gst_no="No TPS", qst_no="No TVQ", thanks="Merci de votre confiance — paiement net 30 jours"),
    "en": dict(title="INVOICE", number="Invoice #", date="Date", due="Due date", po="PO #",
               bill_to="Bill to", desc="Description", qty="Qty", unit="Unit price", amount="Amount",
               subtotal="Subtotal", gst="GST (5%)", qst="QST", hst="HST (13%)", total="TOTAL",
               gst_no="GST/HST #", qst_no="QST #", thanks="Thank you for your business — net 30"),
}


def fmt(x: float, lang: str) -> str:
    s = f"{x:,.2f}"
    if lang == "fr":
        return s.replace(",", " ").replace(".", ",") + " $"
    return "$" + s


def render_pdf(sc: dict, path: Path) -> None:
    d, lang = sc["data"], sc["lang"]
    L = LABELS[lang]
    c = canvas.Canvas(str(path), pagesize=LETTER)
    w, h = LETTER
    y = h - 60
    c.setFont("Helvetica-Bold", 16)
    c.drawString(50, y, d["vendor_name"])
    c.setFont("Helvetica", 9)
    c.drawString(50, y - 14, d["vendor_address"])
    tax_line = f"{L['gst_no']} : {d['vendor_gst_number']}"
    if d.get("vendor_qst_number"):
        tax_line += f"    {L['qst_no']} : {d['vendor_qst_number']}"
    c.drawString(50, y - 26, tax_line)

    c.setFont("Helvetica-Bold", 22)
    c.drawRightString(w - 50, y, L["title"])
    c.setFont("Helvetica", 10)
    meta = [(L["number"], d["invoice_number"]), (L["date"], d["invoice_date"])]
    if d.get("due_date"):
        meta.append((L["due"], d["due_date"]))
    if d.get("po_number"):
        meta.append((L["po"], d["po_number"]))
    for i, (k, v) in enumerate(meta):
        c.drawRightString(w - 50, y - 20 - 13 * i, f"{k} : {v}")

    y -= 110
    c.setFont("Helvetica-Bold", 10)
    c.drawString(50, y, L["bill_to"])
    c.setFont("Helvetica", 10)
    c.drawString(50, y - 13, BILL_TO)

    y -= 50
    c.setFillGray(0.9)
    c.rect(45, y - 5, w - 90, 18, fill=1, stroke=0)
    c.setFillGray(0)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(50, y, L["desc"])
    c.drawRightString(370, y, L["qty"])
    c.drawRightString(460, y, L["unit"])
    c.drawRightString(w - 50, y, L["amount"])
    c.setFont("Helvetica", 10)
    for li in d["line_items"]:
        y -= 18
        c.drawString(50, y, li["description"])
        c.drawRightString(370, y, f"{li['quantity']:g}")
        c.drawRightString(460, y, fmt(li["unit_price"], lang))
        c.drawRightString(w - 50, y, fmt(li["amount"], lang))

    y -= 30
    c.line(330, y + 12, w - 50, y + 12)
    rows = [(L["subtotal"], d["subtotal"])]
    if d.get("gst_amount") is not None:
        rows.append((L["gst"], d["gst_amount"]))
    if d.get("qst_amount") is not None:
        rows.append((L["qst"], d["qst_amount"]))
    if d.get("hst_amount") is not None:
        rows.append((L["hst"], d["hst_amount"]))
    for k, v in rows:
        c.drawString(340, y, k)
        c.drawRightString(w - 50, y, fmt(v, lang))
        y -= 16
    c.setFont("Helvetica-Bold", 12)
    c.drawString(340, y - 4, L["total"])
    c.drawRightString(w - 50, y - 4, fmt(d["total"], lang))

    c.setFont("Helvetica-Oblique", 9)
    c.drawString(50, 60, L["thanks"])
    c.save()


def make_scanned(pdf_path: Path) -> None:
    """Make a clean PDF look scanned: grayscale, skewed, noisy."""
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["pdftoppm", "-r", "110", "-gray", "-png", str(pdf_path), f"{tmp}/p"], check=True)
        img = Image.open(next(Path(tmp).glob("p*.png"))).convert("L")
        img = img.rotate(1.3, expand=True, fillcolor=255).filter(ImageFilter.GaussianBlur(0.6))
        rnd = random.Random(7)
        px = img.load()
        for _ in range(img.width * img.height // 60):
            x, y = rnd.randrange(img.width), rnd.randrange(img.height)
            px[x, y] = rnd.choice((90, 140, 200))
        img.save(pdf_path, "PDF", resolution=110)


def main() -> None:
    INVOICES_DIR.mkdir(parents=True, exist_ok=True)
    EXPECTED_DIR.mkdir(parents=True, exist_ok=True)
    manifest = []
    for sc in SCENARIOS:
        d = sc["data"]
        d.setdefault("currency", "CAD")
        d.setdefault("bill_to_name", "Groupe Démo inc.")
        d.setdefault("extraction_notes", [])
        d["invoice_date_text"], d["due_date_text"] = d["invoice_date"], d["due_date"]
        pdf = INVOICES_DIR / f"{sc['file']}.pdf"
        render_pdf(sc, pdf)
        if sc["scan"]:
            make_scanned(pdf)
        (EXPECTED_DIR / f"{sc['file']}.json").write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        manifest.append({"file": f"{sc['file']}.pdf", "scenario": sc["scenario"], "expected_status": sc["expected_status"]})
    (ROOT / "data" / "scenarios.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{len(SCENARIOS)} invoices generated in {INVOICES_DIR}")


if __name__ == "__main__":
    main()
