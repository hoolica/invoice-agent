"""Extraction schema: sent to the LLM as the output format, then used to validate its answer.

Amounts are floats here (structured-output APIs have no Decimal); validation.py converts them.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_AMOUNT = 1e11  # beyond this it is a reading error (and the database column would overflow)


class Extracted(BaseModel):
    """Common sanity rules for anything written by a model."""
    model_config = ConfigDict(allow_inf_nan=False)

    @model_validator(mode="after")
    def _reasonable_numbers(self):
        for name, value in self:
            if isinstance(value, float) and abs(value) > MAX_AMOUNT:
                raise ValueError(f"{name}: {value} is not a plausible number")
        return self


class LineItem(Extracted):
    description: str = Field(description="Line description as written on the invoice")
    quantity: Optional[float] = Field(None, description="Quantity; null if missing")
    unit_price: Optional[float] = Field(None, description="Unit price before tax; null if missing")
    amount: float = Field(description="Line amount before tax")


class Invoice(Extracted):
    vendor_name: str = Field(description="Vendor name (invoice issuer), as written")
    vendor_address: Optional[str] = Field(None, description="Vendor address on one line")
    vendor_gst_number: Optional[str] = Field(
        None, description="Vendor GST/HST number (e.g. 123456789RT0001), no spaces"
    )
    vendor_qst_number: Optional[str] = Field(
        None, description="Vendor QST number (e.g. 1234567890TQ0001), no spaces"
    )
    invoice_number: Optional[str] = Field(None, description="Invoice number")
    invoice_date: Optional[str] = Field(None, description="Invoice date, YYYY-MM-DD")
    due_date: Optional[str] = Field(None, description="Due date, YYYY-MM-DD; null if missing")
    po_number: Optional[str] = Field(None, description="Purchase order (PO) number; null if missing")
    currency: str = Field("CAD", description="ISO 4217 currency code")
    bill_to_name: Optional[str] = Field(None, description="Name of the customer being billed")
    line_items: list[LineItem] = Field(default_factory=list, description="Invoice line items")
    subtotal: Optional[float] = Field(None, description="Subtotal before tax")
    gst_amount: Optional[float] = Field(None, description="GST (TPS) amount; null if missing")
    qst_amount: Optional[float] = Field(None, description="QST (TVQ) amount; null if missing")
    hst_amount: Optional[float] = Field(None, description="HST (TVH) amount; null if missing")
    total: Optional[float] = Field(None, description="Total due, taxes included")
    extraction_notes: list[str] = Field(
        default_factory=list,
        description="Reading problems (unreadable text, ambiguous field). Empty if none.",
    )


class PurchaseOrderDoc(Extracted):
    """Purchase order read from a PDF or an image."""
    po_number: Optional[str] = Field(None, description="Purchase order number")
    vendor_name: Optional[str] = Field(None, description="Vendor receiving the order, as written")
    vendor_gst_number: Optional[str] = Field(None, description="Vendor GST/HST number, no spaces; null if missing")
    order_date: Optional[str] = Field(None, description="Order date, YYYY-MM-DD")
    currency: str = Field("CAD", description="ISO 4217 currency code")
    lines: list[LineItem] = Field(default_factory=list, description="Ordered items")
    subtotal: Optional[float] = Field(None, description="Authorized amount before tax")
    extraction_notes: list[str] = Field(default_factory=list, description="Reading problems. Empty if none.")
