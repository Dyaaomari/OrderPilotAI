"""Member 3 deterministic business logic.

`evaluate(...)` is the module-level entry point for the agent's
`AgentDeps.logic` hook (it accepts the exact keyword arguments the agent
injects). It delegates to `logic.evaluator.OrderPilotEvaluator`, so all
business rules live in one place: validator, pricing, ranking, alternatives.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from contracts.models import OrderRequest, Quote, ResourceCheck
from logic.evaluator import OrderPilotEvaluator
from logic.ranking import rank_quotes

_DEFAULT_EVALUATOR = OrderPilotEvaluator()


def evaluate(
    *,
    conn: sqlite3.Connection,
    order_request: OrderRequest,
    resource_check: ResourceCheck | None = None,
    quotes: Sequence[Quote] | None = None,
    excluded_couriers: Sequence[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate an order with the default policy.

    Returns the evaluator's result (validation, slot, quote, delivery_paid_by,
    price_jod, delivery_window) plus `ranked_quotes` (non-excluded quotes,
    best first) and `alternatives` (same list as validation.alternatives).
    """
    out = _DEFAULT_EVALUATOR.evaluate(
        conn=conn,
        order_request=order_request,
        resource_check=resource_check,
        quotes=quotes,
        excluded_couriers=excluded_couriers,
        now=now,
    )
    excluded = set(excluded_couriers or [])
    out["ranked_quotes"] = rank_quotes([q for q in (quotes or []) if q.courier not in excluded])
    out["alternatives"] = out["validation"].alternatives
    return out


__all__ = ["OrderPilotEvaluator", "evaluate"]
