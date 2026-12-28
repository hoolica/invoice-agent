"""Orchestration: extraction → validation → matching → decision → logging."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from . import config
from .dates import MDY
from .dates import resolve as resolve_dates
from .extractors import BaseExtractor, ExtractionError
from .matching import (
    Vendor,
    VendorMatch,
    check_purchase_order,
    check_vendor,
    match_vendor,
    normalize_po,
)
from .memory import VendorMemory
from .prompts import PROMPT_VERSION
from .schema import Invoice
from .storage import MODES, Store
from .three_way import check_lines, link_lines
from .validation import CRITICAL, ERROR, WARNING, Issue, normalize_invoice, validate_invoice

APPROVED, REVIEW, REJECTED, FAILED = "APPROVED", "NEEDS_REVIEW", "REJECTED", "FAILED"
VERIFY, EXTRACT = MODES  # check against orders and receipts before paying, or only capture the data


def decide(issues: list[Issue]) -> str:
    """CRITICAL → rejected, ERROR → review, otherwise approved."""
    severities = {i.severity for i in issues}
    if CRITICAL in severities:
        return REJECTED
    if ERROR in severities:
        return REVIEW
    return APPROVED


def blocking(issues: list[dict], seen: list[dict] = ()) -> list[dict]:
    """Problems that stop an invoice, without those a person has already seen."""
    known = {(i["code"], i["message"]) for i in seen}
    return [i for i in issues if i["severity"] in (CRITICAL, ERROR) and (i["code"], i["message"]) not in known]


READ_AGAIN = Issue("READ_AGAIN", WARNING, "Read a second time with what we know about this vendor")


@dataclass
class Pipeline:
    extractor: BaseExtractor
    store: Store
    results_dir: Path = config.OUTPUT_DIR / "results"
    write_results: bool = True

    def process(self, pdf_path: Path, run_id: str | None = None, mode: str = VERIFY) -> dict:
        """run_id: makes it safe to start the same document again after a crash (see Store.save).
        mode: EXTRACT only checks the reading, for data meant for the books; VERIFY also checks the
        vendor, the purchase order and the receipt before a payment."""
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r} (choices: {', '.join(MODES)})")
        pdf_path = Path(pdf_path)
        tx = self.new_tx(pdf_path, mode) | ({"run_id": run_id} if run_id else {})

        # 1. Extraction
        try:
            ext, notes = self.extractor.extract(pdf_path), []
        except ExtractionError as exc:
            tx["error"] = str(exc)
            self.store.save(tx, None)
            result = {"file": pdf_path.name, "mode": mode, "status": FAILED, "error": str(exc), "issues": [],
                      "fatal": getattr(exc, "fatal", False)}
            self._write(pdf_path, result)
            return result

        # A mistake people already corrected for this vendor? One more reading, with their hints.
        if hints := self.hints_for(ext.invoice):
            try:
                second = self.extractor.extract(pdf_path, hints=hints)
                for f in ("input_tokens", "output_tokens", "latency_ms", "api_attempts", "schema_repairs"):
                    setattr(second, f, getattr(second, f) + getattr(ext, f))
                ext, notes = second, [READ_AGAIN]
            except ExtractionError:
                pass  # keep the first reading: the checks will send it to a person

        tx.update(input_tokens=ext.input_tokens, output_tokens=ext.output_tokens, cost_usd=ext.cost_usd,
                  latency_ms=ext.latency_ms, api_attempts=ext.api_attempts, schema_repairs=ext.schema_repairs)
        inv = ext.invoice

        # 2. Validation, matching, duplicates, decision and logging
        status, issues, vm = self.decide_and_save(tx, inv, notes, mode)

        result = {
            "file": pdf_path.name,
            "mode": mode,
            "status": status,
            "vendor": {"id": vm.vendor.vendor_id if vm.vendor else None, "match_method": vm.method, "match_score": round(vm.score, 1)},
            "issues": [i.to_dict() for i in issues],
            "usage": {"model": ext.model, "prompt_version": PROMPT_VERSION, "input_tokens": ext.input_tokens,
                      "output_tokens": ext.output_tokens, "cost_usd": ext.cost_usd, "latency_ms": ext.latency_ms,
                      "api_attempts": ext.api_attempts, "schema_repairs": ext.schema_repairs},
            "data": inv.model_dump(),
        }
        self._write(pdf_path, result)
        return result

    def hints_for(self, inv: Invoice) -> str:
        """Reading hints of the vendor, only if something looks misread."""
        inv = inv.model_copy()
        normalize_invoice(inv)
        vm = match_vendor(inv, self.store.vendors())
        if vm.vendor is None:
            return ""
        memory = VendorMemory(self.store.memory(vm.vendor.vendor_id))
        return memory.hints() if memory.looks_wrong(inv) else ""

    def decide_and_save(self, tx: dict, inv: Invoice, notes: list[Issue] = (),
                        mode: str = VERIFY) -> tuple[str, list[Issue], VendorMatch]:
        """One exclusive transaction: another process cannot approve a copy, or use up the purchase
        order, between our check and our save."""
        with self.store.transaction():
            issues, vm = self.check(inv, mode=mode)
            issues = [*issues, *notes]
            tx["status"] = decide(issues)
            self.store.save(tx, self.invoice_row(inv, vm.vendor.vendor_id if vm.vendor else None, tx["status"],
                                                 [i.to_dict() for i in issues], mode))
        return tx["status"], issues, vm

    def new_tx(self, pdf_path: Path, mode: str = VERIFY) -> dict:
        """Log row for one document, before its outcome is known. Also keeps a copy of the file for the review."""
        content = pdf_path.read_bytes()
        self.store.save_document(pdf_path.name, content)
        return {
            "file_name": pdf_path.name,
            "file_sha256": hashlib.sha256(content).hexdigest(),
            "extractor": self.extractor.name,
            "model": self.extractor.model,
            "prompt_version": PROMPT_VERSION,
            "input_tokens": 0, "output_tokens": 0, "cost_usd": None, "latency_ms": None,
            "api_attempts": 0, "schema_repairs": 0, "status": FAILED, "error": None, "mode": mode,
        }

    def check(self, inv: Invoice, exclude: int | None = None, mode: str = VERIFY) -> tuple[list[Issue], VendorMatch]:
        """Deterministic checks: dates, business rules, vendor and PO matching, duplicates.

        EXTRACT: only what says whether the figures were read right (dates, totals, taxes, tax numbers,
        the vendor's reading habits) and duplicates. The vendor is looked up for its memory, not checked.
        Also puts the invoice in standard form (dates, currency, tax numbers).
        exclude: this invoice's own number in the log, when it is checked again."""
        normalize_invoice(inv)
        vm = match_vendor(inv, self.store.vendors())
        memory = VendorMemory(self.store.memory(vm.vendor.vendor_id) if vm.vendor else [])
        habit = memory.date_order or (MDY if vm.vendor and vm.vendor.country == "US" else None)
        issues = resolve_dates(inv, habit) + validate_invoice(inv) + memory.check(inv)
        if mode == VERIFY:
            issues += check_vendor(inv, vm)
            po = self.store.purchase_order(normalize_po(inv.po_number) or "")
            issues += check_purchase_order(inv, vm.vendor, po, self._already_billed(inv, vm.vendor))
            if po and po.currency == inv.currency:
                issues += check_lines(inv, po.po_number, po.receipt_required == "yes",
                                      self.store.order_lines(po.po_number))

        # Duplicates (same vendor + invoice number)
        vendor_id = vm.vendor.vendor_id if vm.vendor else None
        dup = self.store.find_duplicate(vendor_id, inv.vendor_name, inv.vendor_gst_number, inv.invoice_number, exclude)
        if dup:
            issues.append(Issue("DUPLICATE", CRITICAL,
                                f"Invoice {inv.invoice_number} already received ({dup['file_name']}, transaction {dup['id']})",
                                "invoice_number"))
        return issues, vm

    def _already_billed(self, inv: Invoice, vendor: Vendor | None) -> Decimal:
        """Amount that counts toward the PO, or toward the no-PO limit of the vendor."""
        po_number = normalize_po(inv.po_number)
        if po_number:
            return self.store.approved_on_po(po_number)
        if vendor:
            return self.store.approved_without_po(vendor.vendor_id, config.NO_PO_WINDOW_DAYS)
        return Decimal("0")

    def invoice_row(self, inv: Invoice, vendor_id: str | None, status: str, issues: list[dict],
                    mode: str = VERIFY) -> dict:
        """Extracted data bills no order line: only a verified invoice uses up what was received."""
        order_lines = self.store.order_lines(normalize_po(inv.po_number) or "") if mode == VERIFY else []
        return {
            "lines": [(line.line_no, li.quantity) for li, line in link_lines(inv, order_lines)
                      if line and (li.quantity or 0) > 0],
            "vendor_id": vendor_id, "vendor_name": inv.vendor_name, "vendor_gst_number": inv.vendor_gst_number,
            "currency": inv.currency, "invoice_number": inv.invoice_number,
            "invoice_date": inv.invoice_date, "po_number": inv.po_number, "net_amount": inv.net_amount,
            "total": inv.total, "status": status, "issues": issues, "data": inv.model_dump(),
        }

    def _write(self, pdf_path: Path, result: dict) -> None:
        if not self.write_results:
            return
        self.results_dir.mkdir(parents=True, exist_ok=True)
        (self.results_dir / f"{pdf_path.stem}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
