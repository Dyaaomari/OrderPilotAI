"""Deterministic recovery alternative generator for OrderPilot AI (Member 3).

Generates strictly data-proven `contracts.models.Alternative` options when an
order fails deterministic validation:
    - `other_courier`: another valid, ranked courier quote within original terms
    - `other_slot`: another valid kitchen slot (not in the past, fits capacity, within deadline)
    - `revised_fee`: an actual valid quote above `fee_cap_jod` (requires customer consent)
    - `pickup`: switching delivery to kitchen pickup when pickup is proven feasible
    - `reduce_qty`: reducing quantity only when live inventory and capacity prove feasibility
    - `escalate`: human/owner review when policy prevents automatic recovery (e.g. `LOW_MARGIN`)

Never invents quotes, slots, inventory, prices, discounts, or delivery times,
never silently relaxes customer constraints, and never mutates caller inputs.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

from contracts.constants import AREAS, Fulfillment, ReasonCode
from contracts.models import (
    Alternative,
    OrderItem,
    OrderRequest,
    Quote,
    ResourceCheck,
    SlotOption,
    ValidationResult,
    money,
)
from contracts.timefmt import clock_ar
from db import repository as repo
from logic.pricing import calculate_cost
from logic.ranking import rank_quotes
from logic.validator import (
    DEFAULT_MIN_MARGIN,
    validate_margin,
    validate_pickup,
    validate_products,
    validate_quote,
    validate_resources,
)

_EPS: float = 1e-9

_COURIER_VIOLATIONS = {
    ReasonCode.QUOTE_EXPIRED,
    ReasonCode.COURIER_UNAVAILABLE,
    ReasonCode.NOT_FOOD_SAFE,
    ReasonCode.FEE_CAP_EXCEEDED,
    ReasonCode.LATE_ARRIVAL,
}

_PICKUP_TRIGGER_VIOLATIONS = _COURIER_VIOLATIONS | {
    ReasonCode.NO_COVERAGE,
    ReasonCode.UNKNOWN_AREA,
    ReasonCode.LOW_MARGIN,
    ReasonCode.BUDGET_EXCEEDED,
}


# ------------------------------------------------------------ helpers

def _naive(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def _resolve_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now().replace(tzinfo=None)
    return now.replace(tzinfo=None) if now.tzinfo is not None else now


def _dedupe_alternatives(alternatives: list[Alternative]) -> list[Alternative]:
    seen: set[tuple[str, str]] = set()
    unique: list[Alternative] = []
    for alt in alternatives:
        key = (
            alt.kind,
            json.dumps(alt.changes, sort_keys=True, ensure_ascii=False, default=str),
        )
        if key not in seen:
            seen.add(key)
            unique.append(alt)
    return unique


def _has_valid_delivery_quote(
    conn: sqlite3.Connection,
    req: OrderRequest,
    products: list[dict[str, Any]],
    fitting_slots: list[SlotOption],
    quotes: Sequence[Quote],
    excluded_set: set[str],
    now: datetime,
    *,
    delivery_paid_by: Literal["customer", "merchant"],
    min_margin: float,
) -> bool:
    area_quotes = rank_quotes([q for q in quotes if q.area == req.area])
    for quote in area_quotes:
        slot, q_reasons = validate_quote(
            quote, req, products, fitting_slots, excluded_set, now
        )
        if q_reasons or slot is None:
            continue
        cost = calculate_cost(conn, req.items, quote=quote, delivery_paid_by=delivery_paid_by)
        if not validate_margin(cost, min_margin=min_margin):
            return True
    return False


# ------------------------------------------------------------ per-kind generators

def _suggest_other_couriers(
    conn: sqlite3.Connection,
    order_request: OrderRequest,
    products: list[dict[str, Any]],
    fitting_slots: list[SlotOption],
    quotes: Sequence[Quote],
    excluded_set: set[str],
    now: datetime,
    *,
    delivery_paid_by: Literal["customer", "merchant"],
    min_margin: float,
) -> list[Alternative]:
    if (
        order_request.fulfillment != Fulfillment.DELIVERY
        or not order_request.area
        or order_request.area not in AREAS
        or not fitting_slots
        or not quotes
    ):
        return []

    ranked = rank_quotes([q for q in quotes if q.area == order_request.area])
    results: list[Alternative] = []
    seen_couriers: set[str] = set()
    for quote in ranked:
        if quote.courier in seen_couriers:
            continue
        slot, q_reasons = validate_quote(
            quote, order_request, products, fitting_slots, excluded_set, now
        )
        if q_reasons or slot is None:
            continue
        cost = calculate_cost(
            conn, order_request.items, quote=quote, delivery_paid_by=delivery_paid_by
        )
        if validate_margin(cost, min_margin=min_margin):
            continue
        seen_couriers.add(quote.courier)
        eta_naive = _naive(quote.eta)
        eta_str = clock_ar(eta_naive) if eta_naive else "-"
        results.append(
            Alternative(
                kind="other_courier",
                description_ar=(
                    f"تحويل التوصيل إلى {quote.courier} برسوم {money(quote.fee_jod):.3f} دينار "
                    f"ووصول متوقع الساعة {eta_str}"
                ),
                changes={
                    "quote_id": quote.quote_id,
                    "courier": quote.courier,
                    "fee_jod": money(quote.fee_jod),
                    "eta": eta_naive.isoformat(timespec="minutes") if eta_naive else None,
                },
                requires_customer_acceptance=False,
            )
        )
    return results


def _suggest_other_slots(
    conn: sqlite3.Connection,
    order_request: OrderRequest,
    products: list[dict[str, Any]],
    candidate_slots: Sequence[SlotOption],
    prep_minutes: int,
    quotes: Sequence[Quote],
    excluded_set: set[str],
    now: datetime,
    *,
    delivery_paid_by: Literal["customer", "merchant"],
    min_margin: float,
) -> list[Alternative]:
    if not candidate_slots:
        return []
    if order_request.fulfillment == Fulfillment.DELIVERY and (
        not order_request.area or order_request.area not in AREAS or not quotes
    ):
        return []

    deadline = _naive(order_request.deadline)
    valid_slots: list[SlotOption] = []
    seen_ids: set[int] = set()
    for slot in candidate_slots:
        if slot.slot_id in seen_ids:
            continue
        ready_at = _naive(slot.ready_at)
        slot_end = _naive(slot.end)
        if ready_at is None or slot_end is None:
            continue
        # Never suggest slots in the past, without sufficient capacity, or outside deadline
        if ready_at < now:
            continue
        if slot.free_min < prep_minutes or ready_at > slot_end:
            continue
        if deadline is not None and ready_at > deadline:
            continue
        seen_ids.add(slot.slot_id)
        valid_slots.append(slot)

    valid_slots.sort(key=lambda s: (_naive(s.ready_at), s.slot_id), reverse=deadline is not None)
    if not valid_slots:
        return []

    base_cost = calculate_cost(conn, order_request.items, quote=None, delivery_paid_by="customer")
    if validate_margin(base_cost, min_margin=min_margin):
        return []

    results: list[Alternative] = []
    for slot in valid_slots:
        if order_request.fulfillment == Fulfillment.DELIVERY:
            if not _has_valid_delivery_quote(
                conn,
                order_request,
                products,
                [slot],
                quotes,
                excluded_set,
                now,
                delivery_paid_by=delivery_paid_by,
                min_margin=min_margin,
            ):
                continue
        ready_at = _naive(slot.ready_at)
        results.append(
            Alternative(
                kind="other_slot",
                description_ar=(
                    f"تجهيز الطلب في فترة مطبخ بديلة (جاهز الساعة {clock_ar(ready_at)} "
                    f"بتاريخ {ready_at.strftime('%Y-%m-%d')})"
                ),
                changes={
                    "slot_id": slot.slot_id,
                    "ready_at": ready_at.isoformat(timespec="minutes"),
                },
                requires_customer_acceptance=True,
            )
        )
    return results


def _suggest_revised_fee(
    conn: sqlite3.Connection,
    order_request: OrderRequest,
    products: list[dict[str, Any]],
    fitting_slots: list[SlotOption],
    quotes: Sequence[Quote],
    excluded_set: set[str],
    now: datetime,
    *,
    delivery_paid_by: Literal["customer", "merchant"],
    min_margin: float,
) -> list[Alternative]:
    if (
        order_request.fulfillment != Fulfillment.DELIVERY
        or order_request.fee_cap_jod is None
        or not order_request.area
        or order_request.area not in AREAS
        or not fitting_slots
        or not quotes
    ):
        return []

    # Evaluate quotes without modifying caller's order_request
    uncapped_req = order_request.model_copy(update={"fee_cap_jod": None})
    ranked = rank_quotes([q for q in quotes if q.area == order_request.area])

    results: list[Alternative] = []
    seen_couriers: set[str] = set()
    for quote in ranked:
        if quote.fee_jod <= order_request.fee_cap_jod + _EPS:
            continue
        if quote.courier in seen_couriers:
            continue
        slot, q_reasons = validate_quote(
            quote, uncapped_req, products, fitting_slots, excluded_set, now
        )
        if q_reasons or slot is None:
            continue
        cost = calculate_cost(
            conn, order_request.items, quote=quote, delivery_paid_by=delivery_paid_by
        )
        if validate_margin(cost, min_margin=min_margin):
            continue
        seen_couriers.add(quote.courier)
        results.append(
            Alternative(
                kind="revised_fee",
                description_ar=(
                    f"الموافقة على رسوم توصيل {money(quote.fee_jod):.3f} دينار مع {quote.courier} "
                    f"(بدلاً من سقف {money(order_request.fee_cap_jod):.3f} دينار)"
                ),
                changes={
                    "fee_cap_jod": money(quote.fee_jod),
                    "quote_id": quote.quote_id,
                    "courier": quote.courier,
                },
                requires_customer_acceptance=True,
            )
        )
    return results


def _suggest_pickup(
    conn: sqlite3.Connection,
    order_request: OrderRequest,
    resource_check: ResourceCheck | None,
    now: datetime,
    *,
    min_margin: float,
) -> list[Alternative]:
    if order_request.fulfillment != Fulfillment.DELIVERY:
        return []

    pickup_req = order_request.model_copy(
        update={"fulfillment": Fulfillment.PICKUP, "area": None, "fee_cap_jod": None}
    )
    pickup_out = validate_pickup(
        conn,
        pickup_req,
        resource_check=resource_check,
        now=now,
        min_margin=min_margin,
    )
    if not pickup_out["validation"].feasible or pickup_out["slot"] is None:
        return []

    slot: SlotOption = pickup_out["slot"]
    ready_at = _naive(slot.ready_at)
    return [
        Alternative(
            kind="pickup",
            description_ar=(
                f"الاستلام المباشر من المطبخ بدون رسوم توصيل "
                f"(جاهز الساعة {clock_ar(ready_at)})"
            ),
            changes={
                "fulfillment": "pickup",
                "area": None,
                "fee_cap_jod": None,
                "slot_id": slot.slot_id,
                "ready_at": ready_at.isoformat(timespec="minutes"),
            },
            requires_customer_acceptance=True,
        )
    ]


def _suggest_reduce_qty(
    conn: sqlite3.Connection,
    order_request: OrderRequest,
    products_by_id: dict[str, dict[str, Any]],
    resource_check: ResourceCheck | None,
    quotes: Sequence[Quote],
    excluded_set: set[str],
    now: datetime,
    *,
    delivery_paid_by: Literal["customer", "merchant"],
    min_margin: float,
) -> list[Alternative]:
    if not order_request.items:
        return []
    if order_request.fulfillment == Fulfillment.DELIVERY and (
        not order_request.area or order_request.area not in AREAS or not quotes
    ):
        return []

    # Respect any explicit shortage ceilings provided in resource_check
    reported_available: dict[str, float] = {}
    if resource_check is not None:
        for shortage in resource_check.shortages:
            reported_available[shortage.ingredient_id] = shortage.available

    # Deterministic iteration order by product_id
    indexed_items = sorted(
        enumerate(order_request.items),
        key=lambda pair: (pair[1].product_id, pair[0]),
    )
    results: list[Alternative] = []
    for idx, item in indexed_items:
        if item.qty <= 1:
            continue
        product = products_by_id.get(item.product_id)
        if product is None:
            continue

        for new_qty in range(item.qty - 1, 0, -1):
            reduced_items = [
                OrderItem(product_id=it.product_id, qty=new_qty if i == idx else it.qty)
                for i, it in enumerate(order_request.items)
            ]

            # Verify against any caller-supplied shortage caps
            if reported_available:
                needed_map = repo.ingredient_requirements(conn, reduced_items)
                if any(
                    needed_map.get(ing_id, 0.0) > avail + _EPS
                    for ing_id, avail in reported_available.items()
                ):
                    continue

            reduced_req = order_request.model_copy(update={"items": reduced_items})
            reduced_rc = repo.check_resources(
                conn,
                reduced_items,
                ready_by=_naive(order_request.deadline),
                now=now,
                area=order_request.area if order_request.fulfillment == Fulfillment.DELIVERY else None,
            )
            fitting_slots, res_violations = validate_resources(reduced_rc, reduced_req, now)
            if res_violations or not fitting_slots:
                continue

            base_cost = calculate_cost(conn, reduced_items, quote=None, delivery_paid_by="customer")
            if validate_margin(base_cost, min_margin=min_margin):
                continue

            if order_request.fulfillment == Fulfillment.DELIVERY:
                if not order_request.area or order_request.area not in AREAS or not quotes:
                    continue
                if not _has_valid_delivery_quote(
                    conn,
                    reduced_req,
                    list(products_by_id.values()),
                    fitting_slots,
                    quotes,
                    excluded_set,
                    now,
                    delivery_paid_by=delivery_paid_by,
                    min_margin=min_margin,
                ):
                    continue

            results.append(
                Alternative(
                    kind="reduce_qty",
                    description_ar=(
                        f"تقليل كمية {product['name_ar']} إلى {new_qty} {product['unit_ar']} "
                        f"حسب المخزون المتوفر حالياً"
                    ),
                    changes={"items": [it.model_dump() for it in reduced_items]},
                    requires_customer_acceptance=True,
                )
            )
            break  # keep the largest proven feasible quantity for this item
    return results


def _build_escalate(violations: list[ReasonCode]) -> Alternative:
    return Alternative(
        kind="escalate",
        description_ar=(
            "الطلب غير قابل للتنفيذ تلقائياً بالشروط الحالية ويحتاج إلى مراجعة صاحب المطبخ."
        ),
        changes={"reason_codes": [str(r) for r in violations]},
        requires_customer_acceptance=False,
    )


# ------------------------------------------------------------ public entrypoint

def generate_alternatives(
    conn: sqlite3.Connection,
    order_request: OrderRequest,
    validation: ValidationResult,
    *,
    resource_check: ResourceCheck | None = None,
    quotes: Sequence[Quote] | None = None,
    excluded_couriers: Sequence[str] | None = None,
    alternative_slots: Sequence[SlotOption] | None = None,
    now: datetime | None = None,
    delivery_paid_by: Literal["customer", "merchant"] = "customer",
    min_margin: float = DEFAULT_MIN_MARGIN,
    include_escalate: bool = False,
) -> list[Alternative]:
    """Deterministically generate data-proven recovery alternatives for an infeasible order.

    Returns an empty list if the order is already feasible or if no safe
    alternative can be proven from the supplied data.
    """
    if validation.feasible or not validation.violations:
        return []

    effective_now = _resolve_now(now)
    violations = list(dict.fromkeys(validation.violations))
    violation_set = set(violations)
    quote_list = list(quotes or [])
    excluded_set = set(excluded_couriers or [])

    # Never invent substitute products for unknown or inactive items
    products, prod_violations = validate_products(conn, order_request.items)
    if prod_violations or ReasonCode.UNKNOWN_PRODUCT in violation_set:
        return []
    products_by_id = {p["product_id"]: p for p in products}

    rc = (
        resource_check
        if resource_check is not None
        else repo.check_resources(
            conn,
            order_request.items,
            ready_by=_naive(order_request.deadline),
            now=effective_now,
            area=order_request.area if order_request.fulfillment == Fulfillment.DELIVERY else None,
        )
    )
    fitting_slots, resource_violations = validate_resources(rc, order_request, effective_now)
    prep_min = rc.prep_minutes if rc.prep_minutes > 0 else repo.prep_minutes(conn, order_request.items)
    has_stock_shortage = (
        ReasonCode.STOCK_SHORTAGE in violation_set
        or ReasonCode.STOCK_SHORTAGE in resource_violations
    )

    alternatives: list[Alternative] = []

    # 1. other_courier — only when kitchen resources are valid and another quote fits all rules
    if not has_stock_shortage and (violation_set & _COURIER_VIOLATIONS):
        alternatives.extend(
            _suggest_other_couriers(
                conn,
                order_request,
                products,
                fitting_slots,
                quote_list,
                excluded_set,
                effective_now,
                delivery_paid_by=delivery_paid_by,
                min_margin=min_margin,
            )
        )

    # 2. other_slot — only when a supplied slot is not past, fits capacity, and is within deadline
    if (
        not has_stock_shortage
        and ReasonCode.NO_COVERAGE not in violation_set
        and ({ReasonCode.NO_SLOT, ReasonCode.LATE_ARRIVAL} & violation_set)
    ):
        slot_pool = list(alternative_slots or [])
        if ReasonCode.NO_SLOT not in rc.reason_codes:
            slot_pool.extend(fitting_slots)
        alternatives.extend(
            _suggest_other_slots(
                conn,
                order_request,
                products,
                slot_pool,
                prep_min,
                quote_list,
                excluded_set,
                effective_now,
                delivery_paid_by=delivery_paid_by,
                min_margin=min_margin,
            )
        )

    # 3. revised_fee — only when an actual valid quote exceeds fee_cap_jod
    if not has_stock_shortage and ReasonCode.FEE_CAP_EXCEEDED in violation_set:
        alternatives.extend(
            _suggest_revised_fee(
                conn,
                order_request,
                products,
                fitting_slots,
                quote_list,
                excluded_set,
                effective_now,
                delivery_paid_by=delivery_paid_by,
                min_margin=min_margin,
            )
        )

    # 4. pickup — only for delivery orders when pickup is proven feasible by kitchen data
    if (
        order_request.fulfillment == Fulfillment.DELIVERY
        and not has_stock_shortage
        and (violation_set & _PICKUP_TRIGGER_VIOLATIONS)
    ):
        alternatives.extend(
            _suggest_pickup(
                conn,
                order_request,
                resource_check,
                effective_now,
                min_margin=min_margin,
            )
        )

    # 5. reduce_qty — only when available inventory and kitchen capacity prove reduced qty is feasible
    if has_stock_shortage or {ReasonCode.NO_SLOT, ReasonCode.BUDGET_EXCEEDED} & violation_set:
        alternatives.extend(
            _suggest_reduce_qty(
                conn,
                order_request,
                products_by_id,
                resource_check,
                quote_list,
                excluded_set,
                effective_now,
                delivery_paid_by=delivery_paid_by,
                min_margin=min_margin,
            )
        )

    alternatives = _dedupe_alternatives(alternatives)

    # 6. escalate — human/owner review when policy exception (LOW_MARGIN) or requested with no safe option
    if not alternatives and (
        {ReasonCode.LOW_MARGIN, ReasonCode.BUDGET_EXCEEDED} & violation_set or include_escalate
    ):
        alternatives.append(_build_escalate(violations))

    return alternatives
