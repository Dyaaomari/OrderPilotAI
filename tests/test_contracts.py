from datetime import datetime

from contracts.constants import Fulfillment
from contracts.models import CostBreakdown, OrderItem, Plan, SlotOption


def make_plan(**overrides) -> Plan:
    data = dict(
        order_id="ORD-000001", version=1,
        items=[OrderItem(product_id="P01", qty=2)],
        fulfillment=Fulfillment.PICKUP, area="zarqa",
        slot=SlotOption(slot_id=7, start=datetime(2026, 12, 11, 15), end=datetime(2026, 12, 11, 18),
                        free_min=120, ready_at=datetime(2026, 12, 11, 17, 15)),
        price_jod=24.0,
        cost=CostBreakdown(revenue=24.0, ingredients=16.6, packaging=1.0, labor=2.0,
                           contribution=4.4, margin=0.183),
        explanation_ar="استلام من المطبخ",
    )
    data.update(overrides)
    return Plan(**data)


def test_plan_hash_is_stable_and_ignores_explanation():
    a = make_plan().with_hash()
    b = make_plan(explanation_ar="نص آخر").with_hash()
    assert a.plan_hash == b.plan_hash and len(a.plan_hash) == 64


def test_plan_hash_changes_when_terms_change():
    a = make_plan().with_hash()
    b = make_plan(price_jod=25.0).with_hash()
    c = make_plan(items=[OrderItem(product_id="P01", qty=3)]).with_hash()
    assert len({a.plan_hash, b.plan_hash, c.plan_hash}) == 3


def test_plan_round_trips_through_json():
    plan = make_plan().with_hash()
    again = Plan.model_validate_json(plan.model_dump_json())
    assert again.compute_hash() == plan.plan_hash
