
"""Order cost and contribution calculations."""
from __future__ import annotations

from contracts.models import CostBreakdown, OrderItem, money
from db.repository import order_cost_inputs


def calculate_cost(
    conn,
    items: list[OrderItem],
    *,
    delivery_fee_jod: float = 0,
    delivery_paid_by: str = "customer",
) -> CostBreakdown:

    inputs = order_cost_inputs(conn, items)

    revenue = money(inputs["revenue"])
    ingredients = money(inputs["ingredients"])
    packaging = money(inputs["packaging"])
    labor = money(inputs["labor"])

    delivery_fee = money(delivery_fee_jod)

    merchant_delivery = (
        delivery_fee
        if delivery_paid_by == "merchant"
        else 0
    )

    contribution = money(
        revenue
        - ingredients
        - packaging
        - labor
        - merchant_delivery
    )

    margin = (
        money(contribution / revenue * 100)
        if revenue > 0
        else 0
    )

    return CostBreakdown(
        revenue=revenue,
        ingredients=ingredients,
        packaging=packaging,
        labor=labor,
        delivery_merchant_paid=merchant_delivery,
        contribution=contribution,
        margin=margin,
    )
