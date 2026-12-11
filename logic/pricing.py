"""Deterministic pricing calculations for OrderPilot AI."""

import sqlite3

from contracts.models import CostBreakdown, OrderItem, Quote, money
from db.repository import order_cost_inputs


def calculate_cost(
    conn: sqlite3.Connection,
    items: list[OrderItem],
    quote: Quote | None = None,
    delivery_paid_by: str = "customer",
) -> CostBreakdown:
    """Calculate the kitchen contribution and margin for an order."""

    if delivery_paid_by not in ("customer", "merchant"):
        raise ValueError("delivery_paid_by must be 'customer' or 'merchant'")

    inputs = order_cost_inputs(conn, items)

    revenue = money(inputs["revenue"])
    ingredients = money(inputs["ingredients"])
    packaging = money(inputs["packaging"])
    labor = money(inputs["labor"])

    delivery_merchant_paid = 0.0
    if quote is not None and delivery_paid_by == "merchant":
        delivery_merchant_paid = money(quote.fee_jod)

    contribution = money(
        revenue
        - ingredients
        - packaging
        - labor
        - delivery_merchant_paid
    )

    margin = money(contribution / revenue) if revenue > 0 else 0.0

    return CostBreakdown(
        revenue=revenue,
        ingredients=ingredients,
        packaging=packaging,
        labor=labor,
        delivery_merchant_paid=delivery_merchant_paid,
        contribution=contribution,
        margin=margin,
    )
