"""Member 3 deterministic business-logic evaluator."""
from __future__ import annotations

from datetime import datetime

from contracts.constants import Fulfillment
from contracts.models import (
    Alternative,
    OrderRequest,
    Quote,
    ResourceCheck,
    SlotOption,
    ValidationResult,
)

from logic.alternatives import build_alternatives
from logic.pricing import calculate_cost
from logic.ranking import rank_quotes
from logic.validator import validate_order


def evaluate(
    *,
    conn,
    order_request: OrderRequest,
    resource_check: ResourceCheck,
    quotes: list[Quote],
    excluded_couriers: list[str] | None = None,
    now: datetime | None = None,
) -> dict:

    excluded = set(excluded_couriers or [])

    available_quotes = [
        quote for quote in quotes
        if quote.courier not in excluded
    ]

    ranked_quotes = rank_quotes(available_quotes)

    validation = validate_order(
        order_request,
        resource_check,
        ranked_quotes,
        now=now,
    )

    selected_quote = None
    selected_slot = None

    if validation.feasible:
        if order_request.fulfillment == Fulfillment.DELIVERY:
            valid_quotes = [
                q for q in ranked_quotes
                if q.status == "available"
                and q.food_suitable
                and (now is None or q.expires_at > now)
                and (
                    order_request.fee_cap_jod is None
                    or q.fee_jod <= order_request.fee_cap_jod
                )
                and q.eta <= order_request.deadline
            ]

            if valid_quotes:
                selected_quote = valid_quotes[0]

        if resource_check.feasible_slots:
            selected_slot = resource_check.feasible_slots[0]

    cost = None

    if selected_quote is not None or order_request.fulfillment != Fulfillment.DELIVERY:
        delivery_fee = (
            selected_quote.fee_jod
            if selected_quote is not None
            else 0
        )

        delivery_paid_by = (
            "merchant"
            if order_request.fulfillment == Fulfillment.DELIVERY
            else "customer"
        )

        cost = calculate_cost(
            conn,
            order_request.items,
            delivery_fee_jod=delivery_fee,
            delivery_paid_by=delivery_paid_by,
        )

        validation = validation.model_copy(
            update={"cost": cost}
        )

    alternatives = build_alternatives(
        order_request,
        resource_check,
        ranked_quotes,
        validation,
    )

    validation = validation.model_copy(
        update={"alternatives": alternatives}
    )

    return {
        "validation": validation,
        "quote": selected_quote,
        "slot": selected_slot,
        "ranked_quotes": ranked_quotes,
        "alternatives": alternatives,
    }