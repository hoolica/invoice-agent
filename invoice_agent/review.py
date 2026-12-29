"""Human review: correct, approve or reject an invoice that waits, and learn from the corrections.

A corrected invoice goes through every check again. Corrections are kept with the value read by the
model, the right value, and who made them.
"""

from __future__ import annotations

import getpass
import json
from dataclasses import dataclass
from datetime import date

from .importing import parse_amount
from .memory import can_learn, province_from_address
from .pipeline import APPROVED, EXTRACT, REJECTED, REVIEW, VERIFY, Pipeline, blocking, decide
from .schema import Invoice
from .storage import Store, vendors_t

AMOUNTS = ("subtotal", "discount_amount", "shipping_amount", "gst_amount", "qst_amount", "hst_amount", "pst_amount",
           "sales_tax_amount", "total")
DATES = ("invoice_date", "due_date")
TEXTS = ("vendor_name", "vendor_address", "vendor_gst_number", "vendor_qst_number", "invoice_number", "po_number",
         "currency")


@dataclass
class Reviewed:
    status: str
    issues: list[dict]
    learned: list[str]


def pending(store: Store) -> list:
    return store.query("""SELECT t.id, t.file_name, i.vendor_name, i.invoice_number, i.total, i.currency, i.issues_json
                          FROM transactions t JOIN invoices i ON i.transaction_id = t.id
                          WHERE i.status = 'NEEDS_REVIEW' ORDER BY t.id""")


def _waiting(store: Store, tx_id: int):
    row = store.invoice(tx_id)
    if row is None or row["status"] != REVIEW:
        raise ValueError(f"no invoice waiting for a review with number {tx_id}")
    return row, Invoice(**json.loads(row["data_json"])), json.loads(row["issues_json"])


def _info(code: str, message: str, field: str | None = None) -> dict:
    return {"code": code, "severity": "INFO", "message": message, "field": field}


def _history(issues: list[dict]) -> list[dict]:
    """What happened to the invoice so far (corrections, decisions): kept through every new check."""
    return [i for i in issues if i["severity"] == "INFO"]


def _by(author: str | None) -> str:
    return author or getpass.getuser()


def _save(pipeline: Pipeline, tx_id: int, inv: Invoice, status: str, issues: list, vm, trail: list[dict],
          mode: str, new_mode: str | None = None) -> list[dict]:
    issues = [i.to_dict() for i in issues] + trail
    pipeline.store.update_invoice(tx_id, pipeline.invoice_row(inv, vm.vendor_id, status, issues, new_mode or mode),
                                  new_mode)
    return issues


def parse_field(field: str, text: str):
    text = text.strip()
    if field not in AMOUNTS + DATES + TEXTS:
        raise ValueError(f"{field} cannot be corrected (choices: {', '.join(TEXTS + DATES + AMOUNTS)})")
    if not text:
        if field in ("vendor_name", "currency"):
            raise ValueError(f"{field} cannot be empty")
        return None
    if field in AMOUNTS:
        return float(parse_amount(text))
    if field in DATES:
        try:
            return str(date.fromisoformat(text))
        except ValueError:
            raise ValueError(f"{field} must be written YYYY-MM-DD: {text!r}") from None
    return text


def correct(pipeline: Pipeline, tx_id: int, changes: dict[str, str], note: str | None = None, learn: bool = True,
            author: str | None = None) -> Reviewed:
    """The model misread something: replace the values, check everything again, remember.

    learn=False when the document itself is wrong: there is nothing to learn about reading it.
    """
    if not changes:
        raise ValueError("nothing to correct")
    values = {f: parse_field(f, v) for f, v in changes.items()}
    store = pipeline.store
    with store.transaction():
        row, inv, old_issues = _waiting(store, tx_id)
        trail = _history(old_issues)
        corrections = []
        for field, value in values.items():
            before, printed = getattr(inv, field), getattr(inv, f"{field}_text", None)
            setattr(inv, field, value)
            if field in DATES:  # the person has spoken: the printed text is kept in the correction
                setattr(inv, f"{field}_text", value)
            trail.append(_info("HUMAN_CORRECTION", f"{field}: {before} → {value}", field))
            corrections.append({"field": field, "read_value": None if before is None else str(before),
                                "correct_value": None if value is None else str(value), "printed_text": printed})
        issues, vm = pipeline.check(inv, exclude=tx_id, mode=row["mode"])
        status = decide(issues)
        learned = []
        for c in corrections:
            # confirming an ambiguous date teaches its order, even if the model had guessed right
            news = c["field"] in DATES or c["read_value"] != c["correct_value"]
            useful = bool(learn and vm.vendor and news
                          and can_learn(c["field"], c["correct_value"], c["printed_text"]))
            store.add_correction(tx_id, vm.vendor_id, c, note, useful, _by(author))
            learned += [c["field"]] if useful else []
        return Reviewed(status, _save(pipeline, tx_id, inv, status, issues, vm, trail, row["mode"]), learned)


def recheck(pipeline: Pipeline, tx_id: int) -> Reviewed:
    """Same invoice, checks run again: a vendor, an order or a receipt was added since."""
    with pipeline.store.transaction():
        row, inv, old = _waiting(pipeline.store, tx_id)
        issues, vm = pipeline.check(inv, exclude=tx_id, mode=row["mode"])
        status = decide(issues)
        trail = _history(old)
        return Reviewed(status, _save(pipeline, tx_id, inv, status, issues, vm, trail, row["mode"]), [])


def approve(pipeline: Pipeline, tx_id: int, author: str | None = None) -> Reviewed:
    """Accept the problems shown. If others appeared since, show them first instead of approving."""
    with pipeline.store.transaction():
        row, inv, old = _waiting(pipeline.store, tx_id)
        issues, vm = pipeline.check(inv, exclude=tx_id, mode=row["mode"])
        trail = _history(old)
        status = decide(issues)
        if status != REJECTED:
            unseen = blocking([i.to_dict() for i in issues], seen=old)
            status = REVIEW if unseen else APPROVED
        if status != REVIEW:
            done = "marked ready" if row["mode"] == EXTRACT else "approved"
            trail.append(_info("HUMAN_DECISION", f"{done} by {_by(author)}"))
        return Reviewed(status, _save(pipeline, tx_id, inv, status, issues, vm, trail, row["mode"]), [])


def reject(pipeline: Pipeline, tx_id: int, author: str | None = None) -> Reviewed:
    with pipeline.store.transaction():
        row, inv, _ = _waiting(pipeline.store, tx_id)
        issues, vm = pipeline.check(inv, exclude=tx_id, mode=row["mode"])
        done = "discarded" if row["mode"] == EXTRACT else "rejected"
        trail = [_info("HUMAN_DECISION", f"{done} by {_by(author)}")]
        return Reviewed(REJECTED, _save(pipeline, tx_id, inv, REJECTED, issues, vm, trail, row["mode"]), [])


def to_verification(pipeline: Pipeline, tx_id: int, author: str | None = None) -> Reviewed:
    """Data extracted for the books now has to be paid: every check, on the same data. No new reading."""
    store = pipeline.store
    with store.transaction():
        row = store.invoice(tx_id)
        if row is None or row["mode"] != EXTRACT or row["status"] not in (APPROVED, REVIEW):
            raise ValueError(f"no extracted invoice ready or waiting with number {tx_id}")
        inv, old = Invoice(**json.loads(row["data_json"])), json.loads(row["issues_json"])
        issues, vm = pipeline.check(inv, exclude=tx_id, mode=VERIFY)
        status = decide(issues)
        trail = _history(old)
        trail.append(_info("SENT_TO_VERIFICATION", f"sent to verification by {_by(author)}"))
        return Reviewed(status, _save(pipeline, tx_id, inv, status, issues, vm, trail, EXTRACT, VERIFY), [])


def add_vendor(pipeline: Pipeline, tx_id: int, vendor_id: str, province: str | None = None,
               country: str | None = None) -> Reviewed:
    """Create the vendor from an invoice a person has looked at, then check the invoice again."""
    store = pipeline.store
    with store.transaction():
        row, inv, _ = _waiting(store, tx_id)
        if row["mode"] == EXTRACT:
            raise ValueError("extracted data is not matched to the vendors: send it to verification first")
        if row["vendor_id"]:
            raise ValueError(f"this invoice already belongs to vendor {row['vendor_id']}")
        guess = province_from_address(inv.vendor_address)
        outcome = store.upsert(vendors_t, {
            "vendor_id": vendor_id, "name": inv.vendor_name, "gst_number": inv.vendor_gst_number,
            "qst_number": inv.vendor_qst_number, "province": province or guess[0],
            "country": country or guess[1] or "CA", "po_required": "no"})
        if outcome == "conflict":
            raise ValueError(f"vendor {vendor_id} already exists with other details")
        return recheck(pipeline, tx_id)


def forget(store: Store, correction_id: int) -> None:
    if not store.forget(correction_id):
        raise ValueError(f"no memory with number {correction_id}")

