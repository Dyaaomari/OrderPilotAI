"""Deterministic integrated logic evaluator for OrderPilot AI (Member 3).

Connects Member 3's deterministic business logic modules:
    - `logic.validator.validate_order` (which delegates pricing to `logic.pricing.calculate_cost`
      and courier quote ranking to `logic.ranking.rank_quotes`)
    - `logic.alternatives.generate_alternatives`

directly into Member 1's `AgentDeps.logic` dependency-injection interface without
duplicating business rules, modifying shared contracts, or mutating caller inputs.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal

from contracts.models import OrderRequest, Quote, ResourceCheck, ValidationResult
from logic.alternatives import generate_alternatives
from logic.validator import DEFAULT_MIN_MARGIN, validate_order


class OrderPilotEvaluator:
    """Deterministic Member 3 evaluator compatible with Member 1's `AgentDeps.logic`.

    Supports both direct invocation (`evaluator(...)`) and `.evaluate(...)` using the
    exact keyword arguments injected by `agent.nodes._invoke_injected_logic`:
        conn, order_request, resource_check, quotes, excluded_couriers, now
    """

    def __init__(
        self,
        *,
        min_margin: float = DEFAULT_MIN_MARGIN,
        delivery_paid_by: Literal["customer", "merchant"] = "customer",
        enable_alternatives: bool = True,
        include_escalate: bool = False,
        max_alternatives: int | None = None,
    ) -> None:
        if delivery_paid_by not in ("customer", "merchant"):
            raise ValueError("delivery_paid_by must be 'customer' or 'merchant'")
        if min_margin < 0:
            raise ValueError("min_margin must be non-negative")
        if max_alternatives is not None and max_alternatives < 0:
            raise ValueError("max_alternatives must be non-negative or None")

        self.min_margin = min_margin
        self.delivery_paid_by: Literal["customer", "merchant"] = delivery_paid_by
        self.enable_alternatives = enable_alternatives
        self.include_escalate = include_escalate
        self.max_alternatives = max_alternatives

    def evaluate(
        self,
        conn: sqlite3.Connection,
        order_request: OrderRequest,
        resource_check: ResourceCheck | None = None,
        quotes: Sequence[Quote] | None = None,
        excluded_couriers: Sequence[str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Run deterministic validation and, when infeasible, attach data-proven alternatives."""
        quote_list = list(quotes) if quotes is not None else None
        excluded_list = list(excluded_couriers) if excluded_couriers is not None else None

        result = validate_order(
            conn=conn,
            order_request=order_request,
            resource_check=resource_check,
            quotes=quote_list,
            excluded_couriers=excluded_list,
            now=now,
            delivery_paid_by=self.delivery_paid_by,
            min_margin=self.min_margin,
        )

        validation: ValidationResult = result["validation"]
        if not validation.feasible and self.enable_alternatives:
            alternatives = generate_alternatives(
                conn=conn,
                order_request=order_request,
                validation=validation,
                resource_check=resource_check,
                quotes=quote_list,
                excluded_couriers=excluded_list,
                now=now,
                delivery_paid_by=self.delivery_paid_by,
                min_margin=self.min_margin,
                include_escalate=self.include_escalate,
            )
            if self.max_alternatives is not None:
                alternatives = alternatives[: self.max_alternatives]
            validation = validation.model_copy(update={"alternatives": alternatives})

        return {
            "validation": validation,
            "slot": result["slot"],
            "quote": result["quote"],
            "delivery_paid_by": result["delivery_paid_by"],
            "price_jod": result["price_jod"],
            "delivery_window": result["delivery_window"],
        }

    __call__ = evaluate
