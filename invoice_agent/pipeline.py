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
from .prompts import PROMPT_VERSION
from .schema import Invoice
from .storage import Store
from .three_way import check_lines, link_lines
from .validation import CRITICAL, ERROR, Issue, normalize_invoice, validate_invoice

APPROVED, REVIEW, REJECTED, FAILED = "APPROVED", "NEEDS_REVIEW", "REJECTED", "FAILED"


def decide(issues: list[Issue]) -> str:
    """CRITICAL → rejected, ERROR → review, otherwise approved."""
    severities = {i.severity for i in issues}
    if CRITICAL in severities:
        return REJECTED
    if ERROR in severities:
        return REVIEW
    return APPROVED


@dataclass
class Pipeline:
    extractor: BaseExtractor
    store: Store
    results_dir: Path = config.OUTPUT_DIR / "results"
    write_results: bool = True

    def process(self, pdf_path: Path) -> dict:
        pdf_path = Path(pdf_path)
        tx = self.new_tx(pdf_path)

        # 1. Extraction
        try:
            ext = self.extractor.extract(pdf_path)
        except ExtractionError as exc:
            tx["error"] = str(exc)
            self.store.save(tx, None)
            result = {"file": pdf_path.name, "status": FAILED, "error": str(exc), "issues": [],
                      "fatal": getattr(exc, "fatal", False)}
            self._write(pdf_path, result)
            return result

        tx.update(input_tokens=ext.input_tokens, output_tokens=ext.output_tokens, cost_usd=ext.cost_usd,
                  latency_ms=ext.latency_ms, api_attempts=ext.api_attempts, schema_repairs=ext.schema_repairs)
        inv = ext.invoice

        # 2. Validation, matching, duplicates, decision and logging
        status, issues, vm = self.decide_and_save(tx, inv)

        result = {
            "file": pdf_path.name,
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

    def decide_and_save(self, tx: dict, inv: Invoice) -> tuple[str, list[Issue], VendorMatch]:
        """One exclusive transaction: another process cannot approve a copy, or use up the purchase
        order, between our check and our save."""
        with self.store.transaction():
            issues, vm = self.check(inv)
            tx["status"] = decide(issues)
            self.store.save(tx, self.invoice_row(inv, vm.vendor.vendor_id if vm.vendor else None, tx["status"],
                                                 [i.to_dict() for i in issues]))
        return tx["status"], issues, vm

    def new_tx(self, pdf_path: Path) -> dict:
        """Log row for one document, before its outcome is known."""
        return {
            "file_name": pdf_path.name,
            "file_sha256": hashlib.sha256(pdf_path.read_bytes()).hexdigest(),
            "extractor": self.extractor.name,
            "model": self.extractor.model,
            "prompt_version": PROMPT_VERSION,
            "input_tokens": 0, "output_tokens": 0, "cost_usd": None, "latency_ms": None,
            "api_attempts": 0, "schema_repairs": 0, "status": FAILED, "error": None,
        }

    def check(self, inv: Invoice) -> tuple[list[Issue], VendorMatch]:
        """Deterministic checks: dates, business rules, vendor and PO matching, duplicates.

        Also puts the invoice in standard form (dates, currency, tax numbers)."""
        normalize_invoice(inv)
        vm = match_vendor(inv, self.store.vendors())
        habit = MDY if vm.vendor and vm.vendor.country == "US" else None
        issues = resolve_dates(inv, habit) + validate_invoice(inv)
        issues += check_vendor(inv, vm)
        po = self.store.purchase_order(normalize_po(inv.po_number) or "")
        issues += check_purchase_order(inv, vm.vendor, po, self._already_billed(inv, vm.vendor))

        if po and po.currency == inv.currency:
            issues += check_lines(inv, po.po_number, po.receipt_required == "yes", self.store.order_lines(po.po_number))

        # Duplicates (same vendor + invoice number)
        vendor_id = vm.vendor.vendor_id if vm.vendor else None
        dup = self.store.find_duplicate(vendor_id, inv.vendor_name, inv.vendor_gst_number, inv.invoice_number)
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

    def invoice_row(self, inv: Invoice, vendor_id: str | None, status: str, issues: list[dict]) -> dict:
        order_lines = self.store.order_lines(normalize_po(inv.po_number) or "")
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
