"""Deterministic feasibility validator for OrderPilot AI (Member 3).

Evaluates all hard business constraints using Member 2's repository functions,
`logic.pricing.calculate_cost`, and shared contracts in `contracts/models.py` /
`contracts/constants.py` — without duplicating database queries or modifying
shared contracts.

Compatible directly with Member 1's `AgentDeps.logic` dependency-injection hook
via either `validate_order(...)` or `OrderValidator(min_margin=...)`.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any, Literal

from contracts.constants import AREAS, FoodType, Fulfillment, ReasonCode
from contracts.models import (
    CostBreakdown,
    OrderItem,
    OrderRequest,
    Quote,
    ResourceCheck,
    SlotOption,
    ValidationResult,
    money,
)
from db import repository as repo
from logic.pricing import calculate_cost
from logic.ranking import rank_quotes

# Temporary configurable minimum kitchen profit margin (20%).
DEFAULT_MIN_MARGIN: float = 0.20
_EPS: float = 1e-9


# ------------------------------------------------------------ helpers

def _naive(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def _resolve_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now().replace(tzinfo=None)
    return now.replace(tzinfo=None) if now.tzinfo is not None else now


def _dedupe_reasons(reasons: list[ReasonCode]) -> list[ReasonCode]:
    seen: list[ReasonCode] = []
    for reason in reasons:
        if reason not in seen:
            seen.append(reason)
    return seen


def _requires_food_safe_courier(products: list[dict[str, Any]]) -> bool:
    """Hot dishes require an insulated bag and chilled items require a cooler; ambient does not."""
    return any(
        p.get("food_type") in (FoodType.HOT, FoodType.CHILLED)
        for p in products
    )


# ------------------------------------------------------------ individual rule checks

def validate_products(
    conn: sqlite3.Connection,
    items: list[OrderItem],
) -> tuple[list[dict[str, Any]], list[ReasonCode]]:
    """Validate that items are non-empty and every product exists and is active."""
    if not items:
        return [], [ReasonCode.UNKNOWN_PRODUCT]

    products: list[dict[str, Any]] = []
    violations: list[ReasonCode] = []
    for item in items:
        product = repo.get_product(conn, item.product_id)
        if product is None or not product.get("active", 1):
            violations.append(ReasonCode.UNKNOWN_PRODUCT)
        else:
            products.append(product)
    return products, _dedupe_reasons(violations)


def validate_area(order_request: OrderRequest) -> list[ReasonCode]:
    """Validate delivery area against `contracts.constants.AREAS` (ignored for pickup)."""
    if order_request.fulfillment != Fulfillment.DELIVERY:
        return []
    if not order_request.area or order_request.area not in AREAS:
        return [ReasonCode.UNKNOWN_AREA]
    return []


def validate_resources(
    resource_check: ResourceCheck,
    order_request: OrderRequest,
    now: datetime,
) -> tuple[list[SlotOption], list[ReasonCode]]:
    """Check stock shortages and kitchen slot availability (including slot capacity)."""
    violations: list[ReasonCode] = []

    if resource_check.shortages or ReasonCode.STOCK_SHORTAGE in resource_check.reason_codes:
        violations.append(ReasonCode.STOCK_SHORTAGE)
    if ReasonCode.UNKNOWN_PRODUCT in resource_check.reason_codes:
        violations.append(ReasonCode.UNKNOWN_PRODUCT)
    if ReasonCode.NO_SLOT in resource_check.reason_codes:
        violations.append(ReasonCode.NO_SLOT)

    deadline = _naive(order_request.deadline)
    fitting_slots: list[SlotOption] = []
    if ReasonCode.NO_SLOT not in violations:
        for slot in resource_check.feasible_slots:
            ready_at = _naive(slot.ready_at)
            slot_end = _naive(slot.end)
            if slot.free_min < resource_check.prep_minutes:
                continue
            if ready_at is None or slot_end is None:
                continue
            if ready_at > slot_end or ready_at < now:
                continue
            if deadline is not None and ready_at > deadline:
                continue
            fitting_slots.append(slot)
        # closest to the deadline first; earliest first when there is no deadline
        fitting_slots.sort(key=lambda s: (_naive(s.ready_at), s.slot_id), reverse=deadline is not None)

    if not fitting_slots:
        violations.append(ReasonCode.NO_SLOT)
    elif not resource_check.ok and not violations:
        # Inconsistent ResourceCheck (ok=False with no reason_codes/shortages): never pass silently.
        fitting_slots = []
        violations.append(ReasonCode.NO_SLOT)

    return fitting_slots, _dedupe_reasons(violations)


def validate_margin(
    cost: CostBreakdown,
    *,
    min_margin: float = DEFAULT_MIN_MARGIN,
) -> list[ReasonCode]:
    """Enforce kitchen profit margin >= `min_margin` (boundary value passes)."""
    if cost.margin + _EPS < min_margin:
        return [ReasonCode.LOW_MARGIN]
    return []


def validate_quote(
    quote: Quote,
    order_request: OrderRequest,
    products: list[dict[str, Any]],
    fitting_slots: list[SlotOption],
    excluded_couriers: set[str],
    now: datetime,
) -> tuple[SlotOption | None, list[ReasonCode]]:
    """Validate one courier quote against expiry, availability, food safety, fee cap, and ETA."""
    violations: list[ReasonCode] = []

    expires_at = _naive(quote.expires_at)
    pickup_at = _naive(quote.pickup_at)
    eta = _naive(quote.eta)
    deadline = _naive(order_request.deadline)

    # 1. Expired quote
    if quote.status == "expired" or (expires_at is not None and expires_at <= now):
        violations.append(ReasonCode.QUOTE_EXPIRED)

    # 2. Unavailable or excluded courier
    if quote.status == "unavailable" or quote.courier in excluded_couriers:
        violations.append(ReasonCode.COURIER_UNAVAILABLE)

    # 3. Food suitability based on product food_type
    if _requires_food_safe_courier(products) and not quote.food_suitable:
        violations.append(ReasonCode.NOT_FOOD_SAFE)

    # 4. Delivery fee cap
    if order_request.fee_cap_jod is not None and quote.fee_jod > order_request.fee_cap_jod + _EPS:
        violations.append(ReasonCode.FEE_CAP_EXCEEDED)

    # 5. Late arrival vs customer deadline & kitchen readiness before courier pickup
    selected_slot: SlotOption | None = None
    if pickup_at is not None and eta is not None and eta < pickup_at:
        violations.append(ReasonCode.COURIER_UNAVAILABLE)

    if deadline is not None and eta is not None and eta > deadline:
        violations.append(ReasonCode.LATE_ARRIVAL)
    elif fitting_slots:
        for slot in fitting_slots:
            ready_at = _naive(slot.ready_at)
            if ready_at is None:
                continue
            if pickup_at is None or ready_at <= pickup_at:
                selected_slot = slot
                break
        if selected_slot is None:
            violations.append(ReasonCode.LATE_ARRIVAL)

    return selected_slot, _dedupe_reasons(violations)


def validate_budget(order_request: OrderRequest, customer_total: float) -> list[ReasonCode]:
    """The customer's total (food plus any delivery fee they pay) must fit their budget."""
    if order_request.budget_jod is not None and customer_total > order_request.budget_jod + _EPS:
        return [ReasonCode.BUDGET_EXCEEDED]
    return []


# ------------------------------------------------------------ pickup & delivery paths

def _safe_cost(
    conn: sqlite3.Connection,
    items: list[OrderItem],
    *,
    quote: Quote | None = None,
    delivery_paid_by: Literal["customer", "merchant"] = "customer",
) -> CostBreakdown | None:
    if not items:
        return None
    if any(repo.get_product(conn, i.product_id) is None for i in items):
        return None
    return calculate_cost(conn, items, quote=quote, delivery_paid_by=delivery_paid_by)


def validate_pickup(
    conn: sqlite3.Connection,
    order_request: OrderRequest,
    resource_check: ResourceCheck | None = None,
    *,
    now: datetime | None = None,
    min_margin: float = DEFAULT_MIN_MARGIN,
) -> dict[str, Any]:
    """Validate a pickup order (no courier quotes or delivery area required)."""
    effective_now = _resolve_now(now)
    products, violations = validate_products(conn, order_request.items)

    cost = _safe_cost(conn, order_request.items, quote=None, delivery_paid_by="customer")
    if cost is not None:
        violations.extend(validate_margin(cost, min_margin=min_margin))
        violations.extend(validate_budget(order_request, cost.revenue))

    fitting_slots: list[SlotOption] = []
    if ReasonCode.UNKNOWN_PRODUCT not in violations:
        rc = (
            resource_check
            if resource_check is not None
            else repo.check_resources(
                conn,
                order_request.items,
                ready_by=_naive(order_request.deadline),
                now=effective_now,
            )
        )
        fitting_slots, resource_violations = validate_resources(rc, order_request, effective_now)
        violations.extend(resource_violations)

    violations = _dedupe_reasons(violations)
    if violations or not fitting_slots or cost is None:
        return {
            "validation": ValidationResult(
                feasible=False,
                violations=violations,
                cost=cost,
                alternatives=[],
            ),
            "slot": None,
            "quote": None,
            "delivery_paid_by": "customer",
            "price_jod": None,
            "delivery_window": None,
        }

    selected_slot = fitting_slots[0]
    return {
        "validation": ValidationResult(
            feasible=True,
            violations=[],
            cost=cost,
            alternatives=[],
        ),
        "slot": selected_slot,
        "quote": None,
        "delivery_paid_by": "customer",
        "price_jod": money(cost.revenue),
        "delivery_window": None,
    }


def validate_delivery(
    conn: sqlite3.Connection,
    order_request: OrderRequest,
    resource_check: ResourceCheck | None = None,
    quotes: list[Quote] | None = None,
    excluded_couriers: list[str] | None = None,
    *,
    now: datetime | None = None,
    delivery_paid_by: Literal["customer", "merchant"] = "customer",
    min_margin: float = DEFAULT_MIN_MARGIN,
) -> dict[str, Any]:
    """Validate a delivery order across kitchen resources, margin, and candidate courier quotes."""
    effective_now = _resolve_now(now)
    excluded_set = set(excluded_couriers or [])

    products, base_violations = validate_products(conn, order_request.items)
    base_violations.extend(validate_area(order_request))

    fitting_slots: list[SlotOption] = []
    if ReasonCode.UNKNOWN_PRODUCT not in base_violations:
        rc = (
            resource_check
            if resource_check is not None
            else repo.check_resources(
                conn,
                order_request.items,
                ready_by=_naive(order_request.deadline),
                now=effective_now,
                area=order_request.area,
            )
        )
        fitting_slots, resource_violations = validate_resources(rc, order_request, effective_now)
        base_violations.extend(resource_violations)

    base_cost = _safe_cost(conn, order_request.items, quote=None, delivery_paid_by="customer")
    if base_cost is not None:
        base_violations.extend(validate_margin(base_cost, min_margin=min_margin))

    # Filter quotes to the requested area (when area is known)
    area_unknown = ReasonCode.UNKNOWN_AREA in base_violations
    candidate_quotes = [
        q for q in (quotes or [])
        if area_unknown or q.area == order_request.area
    ]

    quote_violations: list[ReasonCode] = []
    feasible_candidates: list[tuple[Quote, SlotOption, CostBreakdown]] = []
    last_cost: CostBreakdown | None = base_cost

    if not area_unknown:
        if not candidate_quotes:
            quote_violations.append(ReasonCode.NO_COVERAGE)
        else:
            for quote in candidate_quotes:
                selected_slot, q_reasons = validate_quote(
                    quote,
                    order_request,
                    products,
                    fitting_slots,
                    excluded_set,
                    effective_now,
                )
                q_cost = _safe_cost(
                    conn,
                    order_request.items,
                    quote=quote,
                    delivery_paid_by=delivery_paid_by,
                )
                if q_cost is not None:
                    last_cost = q_cost
                    q_reasons = _dedupe_reasons(
                        q_reasons
                        + validate_margin(q_cost, min_margin=min_margin)
                        + validate_budget(
                            order_request,
                            q_cost.revenue + (quote.fee_jod if delivery_paid_by == "customer" else 0.0),
                        )
                    )

                if not q_reasons and not base_violations and selected_slot is not None and q_cost is not None:
                    feasible_candidates.append((quote, selected_slot, q_cost))
                else:
                    quote_violations.extend(q_reasons)

    if feasible_candidates and not base_violations:
        # Phase One ranking policy via logic.ranking.rank_quotes:
        # lowest delivery fee, earliest ETA, then quote_id tie-breaker.
        ranked_quotes = rank_quotes([item[0] for item in feasible_candidates])
        best_quote = ranked_quotes[0]
        by_quote_obj = {id(q): (q, slot, cost) for q, slot, cost in feasible_candidates}
        best_quote, best_slot, best_cost = by_quote_obj[id(best_quote)]
        customer_fee = best_quote.fee_jod if delivery_paid_by == "customer" else 0.0
        return {
            "validation": ValidationResult(
                feasible=True,
                violations=[],
                cost=best_cost,
                alternatives=[],
            ),
            "slot": best_slot,
            "quote": best_quote,
            "delivery_paid_by": delivery_paid_by,
            "price_jod": money(best_cost.revenue + customer_fee),
            "delivery_window": (best_quote.pickup_at, best_quote.eta),
        }

    all_violations = _dedupe_reasons(base_violations + quote_violations)
    return {
        "validation": ValidationResult(
            feasible=False,
            violations=all_violations,
            cost=last_cost,
            alternatives=[],
        ),
        "slot": None,
        "quote": None,
        "delivery_paid_by": delivery_paid_by,
        "price_jod": None,
        "delivery_window": None,
    }


# ------------------------------------------------------------ AgentDeps.logic integration entrypoint

def validate_order(
    conn: sqlite3.Connection,
    order_request: OrderRequest,
    resource_check: ResourceCheck | None = None,
    quotes: list[Quote] | None = None,
    excluded_couriers: list[str] | None = None,
    now: datetime | None = None,
    *,
    delivery_paid_by: Literal["customer", "merchant"] = "customer",
    min_margin: float = DEFAULT_MIN_MARGIN,
) -> dict[str, Any]:
    """Validate pickup or delivery orders; directly injectable into `AgentDeps(logic=validate_order)`."""
    if order_request.fulfillment == Fulfillment.PICKUP:
        return validate_pickup(
            conn,
            order_request,
            resource_check=resource_check,
            now=now,
            min_margin=min_margin,
        )
    return validate_delivery(
        conn,
        order_request,
        resource_check=resource_check,
        quotes=quotes,
        excluded_couriers=excluded_couriers,
        now=now,
        delivery_paid_by=delivery_paid_by,
        min_margin=min_margin,
    )


class OrderValidator:
    """Configurable deterministic evaluator compatible with `AgentDeps.logic` (callable & `.evaluate`)."""

    def __init__(
        self,
        *,
        min_margin: float = DEFAULT_MIN_MARGIN,
        delivery_paid_by: Literal["customer", "merchant"] = "customer",
    ) -> None:
        if delivery_paid_by not in ("customer", "merchant"):
            raise ValueError("delivery_paid_by must be 'customer' or 'merchant'")
        if min_margin < 0:
            raise ValueError("min_margin must be non-negative")
        self.min_margin = min_margin
        self.delivery_paid_by: Literal["customer", "merchant"] = delivery_paid_by

    def evaluate(
        self,
        *,
        conn: sqlite3.Connection,
        order_request: OrderRequest,
        resource_check: ResourceCheck | None = None,
        quotes: list[Quote] | None = None,
        excluded_couriers: list[str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        return validate_order(
            conn=conn,
            order_request=order_request,
            resource_check=resource_check,
            quotes=quotes,
            excluded_couriers=excluded_couriers,
            now=now,
            delivery_paid_by=self.delivery_paid_by,
            min_margin=self.min_margin,
        )

    __call__ = evaluate
