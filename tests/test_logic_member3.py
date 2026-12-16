
from datetime import datetime, timedelta

import pytest

from contracts.constants import Fulfillment, ReasonCode
from contracts.models import (
    OrderItem,
    OrderRequest,
    Quote,
    ResourceCheck,
)

from logic import evaluate
from logic.pricing import calculate_cost
from logic.ranking import rank_quotes
from logic.validator import validate_order

from contracts.models import SlotOption
from tests.conftest import NOW

READY = datetime(2026, 12, 11, 12)


def slot_rc(prep_minutes=45):
    """ResourceCheck with one free slot ready at 12:00 (validate_order needs a real slot)."""
    slot = SlotOption(slot_id=1, start=READY, end=READY + timedelta(hours=3), free_min=120, ready_at=READY)
    return ResourceCheck(ok=True, prep_minutes=prep_minutes, feasible_slots=[slot])


def quote(
    name="Courier A",
    fee=1.0,
    eta=None,
    *,
    suitable=True,
    status="available",
    pickup=None
):
    ready = datetime(2026, 12, 11, 12)

    return Quote(
        quote_id=f"Q-{name}",
        courier=name,
        area="zarqa",
        fee_jod=fee,
        pickup_at=pickup or ready,
        eta=eta or ready + timedelta(minutes=30),
        food_suitable=suitable,
        expires_at=NOW + timedelta(hours=2),
        status=status
    )


def test_pricing_customer_paid_delivery_does_not_reduce_contribution(conn):
    items = [
        OrderItem(product_id="P01", qty=2)
    ]

    customer = calculate_cost(
        conn,
        items,
        delivery_fee_jod=2.0,
        delivery_paid_by="customer"
    )

    merchant = calculate_cost(
        conn,
        items,
        delivery_fee_jod=2.0,
        delivery_paid_by="merchant"
    )

    assert customer.revenue == 17.0
    assert customer.delivery_merchant_paid == 0
    assert merchant.delivery_merchant_paid == 2.0

    assert merchant.contribution == pytest.approx(
        customer.contribution - 2.0
    )


def test_ranking_is_fee_then_eta():
    late = quote(
        "Courier A",
        1.0,
        datetime(2026, 12, 11, 13)
    )

    early = quote(
        "Courier B",
        1.0,
        datetime(2026, 12, 11, 12, 45)
    )

    cheap = quote(
        "Courier C",
        0.8,
        datetime(2026, 12, 11, 14)
    )

    assert [
        q.courier for q in rank_quotes([late, early, cheap])
    ] == [
        "Courier C",
        "Courier B",
        "Courier A"
    ]


def test_validator_accepts_any_live_valid_quote(conn):
    req = OrderRequest(
        raw_text="test",
        items=[
            OrderItem(product_id="P02", qty=1)
        ],
        area="zarqa",
        deadline=datetime(2026, 12, 11, 18),
        fulfillment=Fulfillment.DELIVERY
    )

    result = validate_order(
        conn,
        req,
        slot_rc(),
        [
            quote("expired", status="expired"),
            quote("live")
        ],
        now=NOW
    )

    assert result["validation"].feasible
    assert result["quote"].courier == "live"


def test_validator_reports_food_safety_and_fee_cap(conn):
    req = OrderRequest(
        raw_text="test",
        items=[
            OrderItem(product_id="P02", qty=1)
        ],
        area="zarqa",
        deadline=datetime(2026, 12, 11, 18),
        fulfillment=Fulfillment.DELIVERY,
        fee_cap_jod=1
    )

    result = validate_order(
        conn,
        req,
        slot_rc(),
        [
            quote("unsafe", 0.5, suitable=False),
            quote("expensive", 2)
        ],
        now=NOW
    )

    validation = result["validation"]
    assert not validation.feasible
    assert ReasonCode.NOT_FOOD_SAFE in validation.violations
    assert ReasonCode.FEE_CAP_EXCEEDED in validation.violations


def test_evaluator_returns_complete_agent_contract(conn):
    ready = datetime(2026, 12, 11, 12)

    req = OrderRequest(
        raw_text="test",
        items=[
            OrderItem(product_id="P02", qty=1)
        ],
        area="zarqa",
        deadline=datetime(2026, 12, 11, 18),
        fulfillment=Fulfillment.DELIVERY
    )

    from contracts.models import SlotOption

    slot = SlotOption(
        slot_id=1,
        start=ready,
        end=ready + timedelta(hours=3),
        free_min=120,
        ready_at=ready
    )

    rc = ResourceCheck(
        ok=True,
        prep_minutes=45,
        feasible_slots=[slot]
    )

    q = quote(
        "Courier A",
        pickup=ready,
        eta=ready + timedelta(minutes=30)
    )

    out = evaluate(
        conn=conn,
        order_request=req,
        resource_check=rc,
        quotes=[q],
        excluded_couriers=[],
        now=NOW
    )

    assert out["validation"].feasible
    assert out["slot"].slot_id == 1
    assert out["quote"].quote_id == q.quote_id
    assert out["validation"].cost is not None


def test_budget_counts_food_plus_the_delivery_fee_the_customer_pays():
    from contracts.models import OrderRequest
    from logic.validator import validate_budget

    request = OrderRequest(raw_text="x", budget_jod=18.0)
    assert validate_budget(request, 18.0) == []
    assert validate_budget(request, 18.8) == [ReasonCode.BUDGET_EXCEEDED]
    assert validate_budget(OrderRequest(raw_text="x"), 500.0) == []


def test_order_over_budget_is_never_feasible(tmp_path):
    from contracts.models import OrderItem, OrderRequest
    from db.connection import connect
    from db.init import init_db

    path = tmp_path / "budget.db"
    init_db(path)
    conn = connect(path)
    request = OrderRequest(raw_text="x", items=[OrderItem(product_id="P02", qty=2)],
                           fulfillment=Fulfillment.PICKUP, deadline=datetime.now() + timedelta(days=2))
    assert evaluate(conn=conn, order_request=request)["validation"].feasible
    result = evaluate(conn=conn, order_request=request.model_copy(update={"budget_jod": 0.5}))
    assert not result["validation"].feasible
    assert ReasonCode.BUDGET_EXCEEDED in result["validation"].violations
    assert result["alternatives"]
    conn.close()
