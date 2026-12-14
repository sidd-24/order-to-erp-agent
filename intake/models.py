"""Data passed between the pipeline steps. The Extracted* models are what the LLM must return."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


# ─── LLM output (strict JSON schema: every field required, nullable instead of optional) ──

class ExtractedLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_no: int = Field(description="Position in the document, starting at 1")
    customer_sku: str | None = Field(description="The customer's own article number, if given")
    manufacturer_part: str | None = Field(description="Manufacturer part number or our article number, if given")
    description: str = Field(description="Item description exactly as written, without the quantity")
    quantity: float = Field(description="Ordered quantity as written")
    unit: str | None = Field(description="Unit as written, e.g. pcs, Stk, m, box, roll, pair")
    requested_unit_price: float | None = Field(description="Unit price the customer states, if any")


class ExtractedOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_type: Literal["order", "quote_request", "other"]
    customer_name: str | None
    customer_reference: str | None = Field(description="Customer's PO / order / RFQ number")
    requested_delivery_text: str | None = Field(description="Delivery date or week exactly as written, e.g. 'KW 48', '20.11.2026'")
    requested_delivery_date: str | None = Field(description="ISO date YYYY-MM-DD, or null")
    delivery_address: str | None
    notes: str | None
    lines: list[ExtractedLine]


# ─── Pipeline state ────────────────────────────────────────────────────────────

class IncomingDocument(BaseModel):
    sender: str | None = None
    subject: str | None = None
    text: str
    source_name: str = "inline"


MatchMethod = Literal["customer_xref", "part_number", "catalog_search", "agent", "reviewer", "unmatched"]


class Candidate(BaseModel):
    sku: str
    name: str
    score: float


class MatchedLine(BaseModel):
    line_no: int
    description: str
    ordered_quantity: float
    ordered_unit: str | None = None
    sku: str | None = None
    product_name: str | None = None
    quantity: int | None = None            # in the product's base unit (pc, m, pair)
    unit_price: float | None = None
    line_total: float | None = None
    method: MatchMethod = "unmatched"
    confidence: float = 0.0
    candidates: list[Candidate] = []
    agent_reason: str | None = None
    requested_unit_price: float | None = None
    references: list[str] = []             # article/part numbers the LLM read for this line


class Issue(BaseModel):
    code: str
    severity: Literal["review", "block"]
    message: str
    line_no: int | None = None


class Proposal(BaseModel):
    doc_type: Literal["order", "quote"]
    customer_id: str | None
    customer_name: str | None
    customer_reference: str | None
    requested_delivery_date: str | None
    lines: list[MatchedLine]
    total: float
    issues: list[Issue]
    decision: Literal["auto_approve", "human_review", "reject"]
