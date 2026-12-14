
"""Hard-constraint validation for order fulfillment."""
from __future__ import annotations

from datetime import datetime

from contracts.constants import Fulfillment, ReasonCode
from contracts.models import (
    OrderRequest,
    Quote,
    ResourceCheck,
    ValidationResult,
)


def validate_order(
    request: OrderRequest,
    resources: ResourceCheck,
    quotes: list[Quote],
    *,
    now: datetime | None = None,
) -> ValidationResult:

    violations: list[ReasonCode] = []

    if not resources.ok:
        if resources.shortages:
            violations.append(ReasonCode.STOCK_SHORTAGE)

        if not resources.feasible_slots:
            violations.append(ReasonCode.NO_SLOT)

    if request.fulfillment == Fulfillment.DELIVERY:
        if not quotes:
            violations.append(ReasonCode.NO_COVERAGE)

        live_quotes = [
            quote for quote in quotes
            if quote.status == "available"
        ]

        if quotes and not live_quotes:
            if any(q.status == "expired" for q in quotes):
                violations.append(ReasonCode.QUOTE_EXPIRED)

            if any(q.status == "unavailable" for q in quotes):
                violations.append(ReasonCode.COURIER_UNAVAILABLE)

        suitable_quotes = [
            quote for quote in live_quotes
            if quote.food_suitable
        ]

        # Report food-safety violations if any live quote is unsuitable.
        if live_quotes and any(
            not quote.food_suitable for quote in live_quotes
        ):
            violations.append(ReasonCode.NOT_FOOD_SAFE)

        if request.fee_cap_jod is not None:
            within_cap = [
                quote for quote in suitable_quotes
                if quote.fee_jod <= request.fee_cap_jod
            ]

            if suitable_quotes and not within_cap:
                violations.append(ReasonCode.FEE_CAP_EXCEEDED)

        if now is not None:
            unexpired = [
                quote for quote in suitable_quotes
                if quote.expires_at > now
            ]

            if suitable_quotes and not unexpired:
                violations.append(ReasonCode.QUOTE_EXPIRED)

        if suitable_quotes:
            on_time = [
                quote for quote in suitable_quotes
                if quote.eta <= request.deadline
            ]

            if not on_time:
                violations.append(ReasonCode.LATE_ARRIVAL)

    unique_violations = list(dict.fromkeys(violations))

    return ValidationResult(
        feasible=len(unique_violations) == 0,
        violations=unique_violations,
        cost=None,
        alternatives=[],
    )
