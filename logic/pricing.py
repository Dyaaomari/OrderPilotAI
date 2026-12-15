"""Deterministic pricing calculations for OrderPilot AI."""

import sqlite3

from contracts.models import CostBreakdown, OrderItem, Quote, money
from db.repository import order_cost_inputs


def calculate_cost(
    conn: sqlite3.Connection,
    items: list[OrderItem],
    quote: Quote | None = None,
    delivery_paid_by: str = "customer",
    *,
    delivery_fee_jod: float | None = None,
) -> CostBreakdown:
    """Calculate the kitchen contribution and margin for an order.

    The delivery fee comes from `quote`, or from `delivery_fee_jod` when no
    quote object is at hand. It reduces contribution only when the merchant
    pays it. `margin` is a fraction (0..1), as defined in contracts.models.
    """

    if delivery_paid_by not in ("customer", "merchant"):
        raise ValueError("delivery_paid_by must be 'customer' or 'merchant'")
    if quote is not None and delivery_fee_jod is not None and money(delivery_fee_jod) != money(quote.fee_jod):
        raise ValueError("delivery_fee_jod does not match quote.fee_jod")

    inputs = order_cost_inputs(conn, items)

    revenue = money(inputs["revenue"])
    ingredients = money(inputs["ingredients"])
    packaging = money(inputs["packaging"])
    labor = money(inputs["labor"])

    fee = quote.fee_jod if quote is not None else (delivery_fee_jod or 0.0)
    delivery_merchant_paid = money(fee) if delivery_paid_by == "merchant" else 0.0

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
