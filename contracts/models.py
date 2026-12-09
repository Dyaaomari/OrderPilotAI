"""Shared data contracts between agent, database, logistics and UI.

DRAFT v0.1 (9 Dec 2026) - to be agreed by all four members, then frozen.
Change a field only with the team's agreement: every module depends on these.

Conventions:
- Times: naive local Jordan time (datetime without tzinfo).
- Money: JOD floats rounded to 3 decimals (use `money()`).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from contracts.constants import (
    MONEY_DECIMALS,
    Decision,
    Fulfillment,
    ReasonCode,
)


def money(value: float) -> float:
    """Round a JOD amount to fils (3 decimals)."""
    return round(value + 0.0, MONEY_DECIMALS)


# ---------------------------------------------------------------- order intake

class OrderItem(BaseModel):
    product_id: str                  # e.g. "P01"
    qty: int = Field(gt=0)


class OrderRequest(BaseModel):
    """What the agent extracted from the customer's message (member 1 fills it)."""
    raw_text: str
    items: list[OrderItem] = []
    area: str | None = None          # key of contracts.constants.AREAS
    deadline: datetime | None = None  # when the customer wants it (arrival / pickup)
    fulfillment: Fulfillment = Fulfillment.DELIVERY
    fee_cap_jod: float | None = None  # max delivery fee the customer accepts
    budget_jod: float | None = None   # optional total budget
    customer_ref: str = "C-0001"      # pseudonymous; never a real name or phone
    order_id: str | None = None       # set when amending an existing order
    missing_fields: list[str] = []    # what the agent still has to clarify


# ------------------------------------------------------ resources (member 2)

class Shortage(BaseModel):
    ingredient_id: str
    name_ar: str
    unit: str
    needed: float
    available: float


class SlotOption(BaseModel):
    slot_id: int
    start: datetime
    end: datetime
    free_min: int
    ready_at: datetime               # when the order would be ready in this slot


class ResourceCheck(BaseModel):
    ok: bool
    prep_minutes: int
    shortages: list[Shortage] = []
    feasible_slots: list[SlotOption] = []   # earliest first
    reason_codes: list[ReasonCode] = []


class CostBreakdown(BaseModel):
    """Contribution = revenue - (ingredients + packaging + labor + merchant-paid delivery)."""
    revenue: float
    ingredients: float
    packaging: float
    labor: float
    delivery_merchant_paid: float = 0.0
    contribution: float
    margin: float                    # contribution / revenue (0..1)


# ------------------------------------------------------ logistics (member 3)

class Quote(BaseModel):
    quote_id: str
    courier: str
    area: str
    fee_jod: float
    pickup_at: datetime
    eta: datetime                    # estimated arrival at customer
    food_suitable: bool
    expires_at: datetime
    version: int = 1
    status: Literal["available", "expired", "unavailable"] = "available"


class Alternative(BaseModel):
    kind: Literal["other_courier", "other_slot", "pickup", "reduce_qty", "revised_fee", "escalate"]
    description_ar: str
    changes: dict = {}
    requires_customer_acceptance: bool = True


class ValidationResult(BaseModel):
    feasible: bool
    violations: list[ReasonCode] = []
    cost: CostBreakdown | None = None
    alternatives: list[Alternative] = []


# ------------------------------------------------- plan & approval (member 1)

class Plan(BaseModel):
    """One exact plan version shown to the owner. Approval binds to plan_hash."""
    order_id: str
    version: int
    items: list[OrderItem]
    fulfillment: Fulfillment
    area: str | None
    slot: SlotOption
    quote: Quote | None = None       # None for pickup
    delivery_paid_by: Literal["customer", "merchant"] = "customer"
    # Total charged to the customer (agreed 10 Dec): items + delivery fee when the
    # customer pays delivery. Revenue for contribution is in cost.revenue.
    price_jod: float
    cost: CostBreakdown
    delivery_window: tuple[datetime, datetime] | None = None
    explanation_ar: str = ""
    alternatives: list[Alternative] = []
    reason_codes: list[ReasonCode] = []
    plan_hash: str = ""

    def compute_hash(self) -> str:
        """sha256 over every field except plan_hash and explanation text."""
        data = self.model_dump(mode="json", exclude={"plan_hash", "explanation_ar"})
        canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def with_hash(self) -> "Plan":
        return self.model_copy(update={"plan_hash": self.compute_hash()})


class ApprovalDecision(BaseModel):
    order_id: str
    plan_version: int
    plan_hash: str
    decision: Decision
    note: str = ""
    actor: str = "owner"


# --------------------------------------------------- execution (member 2 + 1)

class CommitResult(BaseModel):
    status: Literal["committed", "pending", "failed", "duplicate"]
    order_id: str
    plan_version: int | None = None
    reservation_ids: list[int] = []
    pdf_path: str | None = None
    courier_task_id: str | None = None
    audit_id: int | None = None
    message: str = ""
