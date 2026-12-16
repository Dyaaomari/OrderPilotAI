"""Deterministic unit and integration tests for `logic/validator.py` (Member 3)."""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx
import pytest

from agent import OrderPilotAgent
from agent.courier_client import HttpCourierClient
from agent.nodes import _ExtractedItem, _IntakeExtraction
from contracts.constants import Decision, Fulfillment, ReasonCode
from contracts.models import (
    ApprovalDecision,
    OrderItem,
    OrderRequest,
    Quote,
    ResourceCheck,
    Shortage,
    SlotOption,
    money,
)
from db import repository as repo
from execution import pdf as pdf_module
from logic.pricing import calculate_cost
from logic.validator import DEFAULT_MIN_MARGIN, OrderValidator, validate_order
from tests.conftest import NOW
from tests.test_agent_workflow import ScriptedLLM

TOMORROW_6PM = datetime(2026, 12, 11, 18, 0)
TOMORROW_6PM_ISO = "2026-12-11T18:00"


@pytest.fixture(autouse=True)
def pdf_to_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_module, "OUTPUT_DIR", tmp_path / "outputs")


def _make_quote(
    quote_id: str = "Q-1",
    courier: str = "Courier A",
    *,
    area: str = "zarqa",
    fee_jod: float = 1.8,
    pickup_at: datetime = datetime(2026, 12, 11, 16, 30),
    eta: datetime = datetime(2026, 12, 11, 17, 15),
    food_suitable: bool = True,
    expires_at: datetime = datetime(2026, 12, 11, 18, 0),
    status: str = "available",
) -> Quote:
    return Quote(
        quote_id=quote_id,
        courier=courier,
        area=area,
        fee_jod=fee_jod,
        pickup_at=pickup_at,
        eta=eta,
        food_suitable=food_suitable,
        expires_at=expires_at,
        status=status,
    )


def _delivery_req(
    *,
    items: list[OrderItem] | None = None,
    area: str | None = "zarqa",
    deadline: datetime | None = TOMORROW_6PM,
    fee_cap_jod: float | None = 2.0,
) -> OrderRequest:
    # Default P02 (Fine knafeh) has 23.3% margin (>= 20%) and food_type='hot'.
    return OrderRequest(
        raw_text="بدي صينية كنافة ناعمة بكرا الساعة ستة توصيل للزرقا",
        items=items if items is not None else [OrderItem(product_id="P02", qty=1)],
        area=area,
        deadline=deadline,
        fulfillment=Fulfillment.DELIVERY,
        fee_cap_jod=fee_cap_jod,
    )


def _pickup_req(
    *,
    items: list[OrderItem] | None = None,
    deadline: datetime | None = TOMORROW_6PM,
) -> OrderRequest:
    return OrderRequest(
        raw_text="بدي صينية كنافة ناعمة بكرا الساعة ستة استلام",
        items=items if items is not None else [OrderItem(product_id="P02", qty=1)],
        area=None,
        deadline=deadline,
        fulfillment=Fulfillment.PICKUP,
        fee_cap_jod=None,
    )


# ------------------------------------------------------------ happy paths

def test_successful_delivery_selects_cheapest_then_earliest_quote(conn):
    req = _delivery_req(fee_cap_jod=2.5)
    quotes = [
        _make_quote("Q-C", "Courier C", fee_jod=2.0, eta=datetime(2026, 12, 11, 17, 0)),
        _make_quote("Q-B", "Courier B", fee_jod=1.8, eta=datetime(2026, 12, 11, 17, 30)),
        _make_quote("Q-A", "Courier A", fee_jod=1.8, eta=datetime(2026, 12, 11, 17, 10)),
    ]

    out = validate_order(conn, req, quotes=quotes, now=NOW)
    assert out["validation"].feasible is True
    assert out["validation"].violations == []
    assert out["validation"].cost is not None
    assert out["validation"].cost.margin >= DEFAULT_MIN_MARGIN
    assert out["quote"] is not None and out["quote"].quote_id == "Q-A"
    assert out["slot"] is not None
    assert out["delivery_paid_by"] == "customer"
    assert out["price_jod"] == pytest.approx(out["validation"].cost.revenue + 1.8)
    assert out["delivery_window"] == (quotes[2].pickup_at, quotes[2].eta)


def test_successful_pickup_ignores_area_and_quotes(conn):
    req = _pickup_req()
    out = validate_order(conn, req, quotes=[], now=NOW)

    assert out["validation"].feasible is True
    assert out["validation"].violations == []
    assert out["slot"] is not None
    assert out["quote"] is None
    assert out["delivery_window"] is None
    assert out["delivery_paid_by"] == "customer"
    assert out["price_jod"] == out["validation"].cost.revenue


# ------------------------------------------------------------ product & area checks

def test_unknown_and_inactive_products_fail_with_unknown_product(conn):
    # Nonexistent product ID
    req_missing = _pickup_req(items=[OrderItem(product_id="P99", qty=1)])
    out_missing = validate_order(conn, req_missing, now=NOW)
    assert out_missing["validation"].feasible is False
    assert ReasonCode.UNKNOWN_PRODUCT in out_missing["validation"].violations
    assert out_missing["slot"] is None

    # Inactive product (exists in DB, active = 0)
    conn.execute("UPDATE products SET active = 0 WHERE product_id = 'P02'")
    req_inactive = _pickup_req(items=[OrderItem(product_id="P02", qty=1)])
    out_inactive = validate_order(conn, req_inactive, now=NOW)
    assert out_inactive["validation"].feasible is False
    assert ReasonCode.UNKNOWN_PRODUCT in out_inactive["validation"].violations


def test_unknown_delivery_area_fails_with_unknown_area(conn):
    req_bad = _delivery_req(area="aqaba_not_covered")
    out_bad = validate_order(conn, req_bad, quotes=[_make_quote()], now=NOW)
    assert out_bad["validation"].feasible is False
    assert ReasonCode.UNKNOWN_AREA in out_bad["validation"].violations
    assert ReasonCode.NO_COVERAGE not in out_bad["validation"].violations

    req_none = _delivery_req(area=None)
    out_none = validate_order(conn, req_none, quotes=[], now=NOW)
    assert out_none["validation"].feasible is False
    assert ReasonCode.UNKNOWN_AREA in out_none["validation"].violations


# ------------------------------------------------------------ resources: stock & slots

def test_stock_shortage_fails_with_stock_shortage(conn):
    # 2x Mansaf (P07) requires 1000g jameed (I16), seeded at 600g
    req = _pickup_req(items=[OrderItem(product_id="P07", qty=2)])
    out = validate_order(conn, req, now=NOW)

    assert out["validation"].feasible is False
    assert ReasonCode.STOCK_SHORTAGE in out["validation"].violations
    assert out["slot"] is None


def test_no_available_slot_fails_with_no_slot(conn):
    # Deadline 08:30 today at frozen NOW=08:00, while P02 needs 45m prep
    req = _pickup_req(deadline=datetime(2026, 12, 10, 8, 30))
    out = validate_order(conn, req, now=NOW)

    assert out["validation"].feasible is False
    assert ReasonCode.NO_SLOT in out["validation"].violations
    assert out["slot"] is None


def test_slot_without_enough_free_capacity_is_rejected(conn):
    # Explicitly verify capacity guard (free_min < prep_minutes)
    req = _pickup_req(items=[OrderItem(product_id="P02", qty=2)])  # 90m prep
    insufficient_rc = ResourceCheck(
        ok=True,
        prep_minutes=90,
        shortages=[],
        feasible_slots=[
            SlotOption(
                slot_id=1,
                start=datetime(2026, 12, 11, 9, 0),
                end=datetime(2026, 12, 11, 12, 0),
                free_min=60,
                ready_at=datetime(2026, 12, 11, 10, 30),
            )
        ],
    )
    out = validate_order(conn, req, resource_check=insufficient_rc, now=NOW)
    assert out["validation"].feasible is False
    assert ReasonCode.NO_SLOT in out["validation"].violations


# ------------------------------------------------------------ courier quote checks

def test_expired_quote_fails_with_quote_expired(conn):
    req = _delivery_req()
    # Expired by timestamp (expires_at == NOW)
    q_time_expired = _make_quote(expires_at=NOW)
    out1 = validate_order(conn, req, quotes=[q_time_expired], now=NOW)
    assert out1["validation"].feasible is False
    assert ReasonCode.QUOTE_EXPIRED in out1["validation"].violations

    # Expired by status
    q_status_expired = _make_quote(status="expired", expires_at=TOMORROW_6PM)
    out2 = validate_order(conn, req, quotes=[q_status_expired], now=NOW)
    assert out2["validation"].feasible is False
    assert ReasonCode.QUOTE_EXPIRED in out2["validation"].violations


def test_unavailable_courier_fails_with_courier_unavailable(conn):
    req = _delivery_req()
    q_down = _make_quote(status="unavailable")
    out = validate_order(conn, req, quotes=[q_down], now=NOW)

    assert out["validation"].feasible is False
    assert ReasonCode.COURIER_UNAVAILABLE in out["validation"].violations


def test_excluded_courier_fails_or_falls_back_to_next_feasible(conn):
    req = _delivery_req()
    q_a = _make_quote("Q-A", "Courier A", fee_jod=1.5)
    q_b = _make_quote("Q-B", "Courier B", fee_jod=1.9)

    # Excluding the only courier fails
    out_fail = validate_order(conn, req, quotes=[q_a], excluded_couriers=["Courier A"], now=NOW)
    assert out_fail["validation"].feasible is False
    assert ReasonCode.COURIER_UNAVAILABLE in out_fail["validation"].violations

    # Excluding Courier A selects Courier B instead
    out_ok = validate_order(conn, req, quotes=[q_a, q_b], excluded_couriers=["Courier A"], now=NOW)
    assert out_ok["validation"].feasible is True
    assert out_ok["quote"].courier == "Courier B"


def test_no_coverage_when_quotes_empty(conn):
    req = _delivery_req(area="irbid")
    out = validate_order(conn, req, quotes=[], now=NOW)
    assert out["validation"].feasible is False
    assert ReasonCode.NO_COVERAGE in out["validation"].violations


def test_food_safety_depends_on_product_food_type(conn):
    # Hot product (P02) + food_suitable=False -> NOT_FOOD_SAFE
    out_hot = validate_order(
        conn,
        _delivery_req(items=[OrderItem(product_id="P02", qty=1)]),
        quotes=[_make_quote(food_suitable=False)],
        now=NOW,
    )
    assert out_hot["validation"].feasible is False
    assert ReasonCode.NOT_FOOD_SAFE in out_hot["validation"].violations

    # Chilled product (P06) + food_suitable=False -> NOT_FOOD_SAFE
    out_chilled = validate_order(
        conn,
        _delivery_req(items=[OrderItem(product_id="P06", qty=1)]),
        quotes=[_make_quote(food_suitable=False)],
        now=NOW,
    )
    assert out_chilled["validation"].feasible is False
    assert ReasonCode.NOT_FOOD_SAFE in out_chilled["validation"].violations

    # Ambient-only product (P03 Date maamoul, margin 44.5%) + food_suitable=False -> allowed
    out_ambient = validate_order(
        conn,
        _delivery_req(items=[OrderItem(product_id="P03", qty=1)]),
        quotes=[_make_quote(food_suitable=False)],
        now=NOW,
    )
    assert out_ambient["validation"].feasible is True
    assert out_ambient["quote"].courier == "Courier A"


def test_fee_cap_exceeded_and_exact_boundary(conn):
    req = _delivery_req(fee_cap_jod=2.0)

    out_over = validate_order(conn, req, quotes=[_make_quote(fee_jod=2.05)], now=NOW)
    assert out_over["validation"].feasible is False
    assert ReasonCode.FEE_CAP_EXCEEDED in out_over["validation"].violations

    out_exact = validate_order(conn, req, quotes=[_make_quote(fee_jod=2.0)], now=NOW)
    assert out_exact["validation"].feasible is True


def test_late_arrival_and_exact_deadline_boundary(conn):
    req = _delivery_req(deadline=TOMORROW_6PM)

    # Arrives 5 minutes after deadline -> LATE_ARRIVAL
    out_late = validate_order(
        conn,
        req,
        quotes=[_make_quote(pickup_at=datetime(2026, 12, 11, 17, 15), eta=datetime(2026, 12, 11, 18, 5))],
        now=NOW,
    )
    assert out_late["validation"].feasible is False
    assert ReasonCode.LATE_ARRIVAL in out_late["validation"].violations

    # Arrives exactly at deadline -> allowed
    out_on_time = validate_order(
        conn,
        req,
        quotes=[_make_quote(pickup_at=datetime(2026, 12, 11, 17, 15), eta=TOMORROW_6PM)],
        now=NOW,
    )
    assert out_on_time["validation"].feasible is True

    # Kitchen slot finishes too late for travel_time to make deadline -> LATE_ARRIVAL
    tight_rc = ResourceCheck(
        ok=True,
        prep_minutes=45,
        shortages=[],
        feasible_slots=[
            SlotOption(
                slot_id=5,
                start=datetime(2026, 12, 11, 15, 0),
                end=datetime(2026, 12, 11, 18, 0),
                free_min=120,
                ready_at=datetime(2026, 12, 11, 17, 45),
            )
        ],
    )
    q_45m_trip = _make_quote(
        pickup_at=datetime(2026, 12, 11, 17, 0),
        eta=datetime(2026, 12, 11, 17, 45),
    )
    out_trip_late = validate_order(
        conn, req, resource_check=tight_rc, quotes=[q_45m_trip], now=NOW
    )
    assert out_trip_late["validation"].feasible is False
    assert ReasonCode.LATE_ARRIVAL in out_trip_late["validation"].violations


# ------------------------------------------------------------ profit margin checks (20% & boundary)

def test_margin_below_20_percent_fails_with_low_margin(conn):
    conn.execute("UPDATE products SET price_jod = 8.0 WHERE product_id = 'P01'")  # margin 17.7%, below 20%
    req_p01 = _pickup_req(items=[OrderItem(product_id="P01", qty=1)])
    cost_p01 = calculate_cost(conn, req_p01.items)
    assert cost_p01.margin == pytest.approx(0.177, abs=0.001)

    out = validate_order(conn, req_p01, now=NOW)
    assert out["validation"].feasible is False
    assert ReasonCode.LOW_MARGIN in out["validation"].violations
    assert out["validation"].cost == cost_p01

    # Configurable min_margin allows lowering threshold without changing shared contracts
    relaxed = OrderValidator(min_margin=0.15)
    out_relaxed = relaxed.evaluate(conn=conn, order_request=req_p01, now=NOW)
    assert out_relaxed["validation"].feasible is True

    # Merchant-paid delivery pushing P02 (27.2%) below 20% also triggers LOW_MARGIN
    merchant_validator = OrderValidator(min_margin=0.20, delivery_paid_by="merchant")
    out_merchant = merchant_validator.evaluate(
        conn=conn,
        order_request=_delivery_req(items=[OrderItem(product_id="P02", qty=1)]),
        quotes=[_make_quote(fee_jod=1.5)],
        now=NOW,
    )
    assert out_merchant["validation"].feasible is False
    assert ReasonCode.LOW_MARGIN in out_merchant["validation"].violations


def test_margin_boundary_at_exactly_20_percent_passes(conn):
    # Adjust P02 (price 8.5) packaging+labor so that contribution = 1.70 -> margin 0.200
    base_ing = repo.order_cost_inputs(conn, [OrderItem(product_id="P02", qty=1)])["ingredients"]
    # Target contribution = 20% of 8.5 = 1.70
    target_non_ing = round(8.5 - base_ing - 1.70, 3)
    conn.execute(
        "UPDATE products SET packaging_cost_jod = ?, labor_cost_jod = 0.0 WHERE product_id = 'P02'",
        (target_non_ing,),
    )

    req = _pickup_req(items=[OrderItem(product_id="P02", qty=1)])
    cost = calculate_cost(conn, req.items)
    assert cost.margin == 0.2

    out_exact = validate_order(conn, req, now=NOW)
    assert out_exact["validation"].feasible is True
    assert out_exact["validation"].violations == []
    assert out_exact["validation"].cost.margin == 0.2

    # Just below 20% (increase cost by 0.02 JOD -> margin 0.198 < 0.20) must fail
    conn.execute(
        "UPDATE products SET packaging_cost_jod = ? WHERE product_id = 'P02'",
        (round(target_non_ing + 0.02, 3),),
    )
    out_below = validate_order(conn, req, now=NOW)
    assert out_below["validation"].feasible is False
    assert ReasonCode.LOW_MARGIN in out_below["validation"].violations


# ------------------------------------------------------------ Member 1 agent integration

def test_order_validator_integrates_directly_with_member_1_agent(conn):
    q_json = _make_quote("Q-A", "Courier A", fee_jod=1.8).model_dump(mode="json")

    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json=[q_json])
        if request.method == "GET" and request.url.path == "/quotes/Q-A":
            return httpx.Response(200, json=q_json)
        if request.method == "POST" and request.url.path == "/tasks":
            return httpx.Response(201, json={"task_id": "TASK-VALIDATOR-INT"})
        return httpx.Response(404)

    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P02", qty=1)],
            area="zarqa",
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="delivery",
            fee_cap_jod=2.0,
        )
    )
    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(
        conn=conn,
        courier_client=courier,
        logic=OrderValidator(min_margin=0.20),
        llm=llm,
    )
    try:
        r1 = agent.start_order("بدي صينية كنافة ناعمة للزرقا بكرا", thread_id="t-val-int", now=NOW)
        assert r1["interrupted"] is True
        assert r1["interrupt"]["gate"] == "owner_approval"
        assert r1["proposed_plan"]["quote"]["courier"] == "Courier A"
        assert r1["proposed_plan"]["price_jod"] == pytest.approx(10.3)

        r2 = agent.resume_owner_decision(
            "t-val-int",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=1,
                plan_hash=r1["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r2["outcome"] == "committed"
        assert r2["commit_result"]["courier_task_id"] == "TASK-VALIDATOR-INT"
    finally:
        courier.close()


# ------------------------------------------------------------ edge-case regression tests

def test_customer_and_merchant_paid_delivery_margin_and_price(conn):
    # Customer-paid: courier fee is NOT deducted from kitchen contribution and IS added to customer price
    req_p02 = _delivery_req(items=[OrderItem(product_id="P02", qty=1)], fee_cap_jod=3.0)
    base_p02 = calculate_cost(conn, req_p02.items, quote=None, delivery_paid_by="customer")
    q_2jod = _make_quote("Q-2", "Courier A", fee_jod=2.0)

    out_customer = validate_order(
        conn, req_p02, quotes=[q_2jod], delivery_paid_by="customer", min_margin=0.20, now=NOW
    )
    assert out_customer["validation"].feasible is True
    assert out_customer["validation"].cost.delivery_merchant_paid == 0.0
    assert out_customer["validation"].cost.contribution == base_p02.contribution
    assert out_customer["validation"].cost.margin == base_p02.margin
    assert out_customer["price_jod"] == money(base_p02.revenue + 2.0)

    # Merchant-paid: courier fee is deducted EXACTLY ONCE from kitchen contribution and NOT added to price
    req_p03 = _delivery_req(items=[OrderItem(product_id="P03", qty=1)], fee_cap_jod=3.0)
    base_p03 = calculate_cost(conn, req_p03.items, quote=None, delivery_paid_by="customer")
    q_1_5 = _make_quote("Q-15", "Courier A", fee_jod=1.5)

    out_merchant = validate_order(
        conn, req_p03, quotes=[q_1_5], delivery_paid_by="merchant", min_margin=0.20, now=NOW
    )
    assert out_merchant["validation"].feasible is True
    assert out_merchant["validation"].cost.delivery_merchant_paid == 1.5
    assert out_merchant["validation"].cost.contribution == money(base_p03.contribution - 1.5)
    assert out_merchant["validation"].cost.margin == money((base_p03.contribution - 1.5) / base_p03.revenue)
    assert out_merchant["price_jod"] == base_p03.revenue

    # Merchant-paid on low-margin P01 with NO_COVERAGE still reports LOW_MARGIN alongside NO_COVERAGE
    conn.execute("UPDATE products SET price_jod = 8.0 WHERE product_id = 'P01'")  # margin 17.7%, below 20%
    req_p01 = _delivery_req(items=[OrderItem(product_id="P01", qty=1)])
    out_p01_nocov = validate_order(
        conn, req_p01, quotes=[], delivery_paid_by="merchant", min_margin=0.20, now=NOW
    )
    assert out_p01_nocov["validation"].feasible is False
    assert ReasonCode.LOW_MARGIN in out_p01_nocov["validation"].violations
    assert ReasonCode.NO_COVERAGE in out_p01_nocov["validation"].violations


def test_resource_check_not_ok_with_feasible_slots_consistency(conn):
    req = _pickup_req(items=[OrderItem(product_id="P02", qty=1)], deadline=TOMORROW_6PM)
    valid_slot = SlotOption(
        slot_id=10,
        start=datetime(2026, 12, 11, 9, 0),
        end=datetime(2026, 12, 11, 12, 0),
        free_min=120,
        ready_at=datetime(2026, 12, 11, 10, 0),
    )

    # Case A: Real repository semantics — STOCK_SHORTAGE while valid slots exist
    rc_shortage = ResourceCheck(
        ok=False,
        prep_minutes=45,
        shortages=[Shortage(ingredient_id="I05", name_ar="جبنة نابلسية", unit="g", needed=600, available=100)],
        feasible_slots=[valid_slot],
        reason_codes=[ReasonCode.STOCK_SHORTAGE],
    )
    out_short = validate_order(conn, req, resource_check=rc_shortage, now=NOW)
    assert out_short["validation"].feasible is False
    assert out_short["validation"].violations == [ReasonCode.STOCK_SHORTAGE]
    assert ReasonCode.NO_SLOT not in out_short["validation"].violations

    # Case B: ok=False with explicit NO_SLOT despite non-empty feasible_slots -> must fail with NO_SLOT
    rc_no_slot = ResourceCheck(
        ok=False,
        prep_minutes=45,
        shortages=[],
        feasible_slots=[valid_slot],
        reason_codes=[ReasonCode.NO_SLOT],
    )
    out_no_slot = validate_order(conn, req, resource_check=rc_no_slot, now=NOW)
    assert out_no_slot["validation"].feasible is False
    assert ReasonCode.NO_SLOT in out_no_slot["validation"].violations

    # Case C: ok=False with empty reason_codes/shortages and non-empty feasible_slots -> never passes silently
    rc_bare_fail = ResourceCheck(
        ok=False,
        prep_minutes=45,
        shortages=[],
        feasible_slots=[valid_slot],
        reason_codes=[],
    )
    out_bare = validate_order(conn, req, resource_check=rc_bare_fail, now=NOW)
    assert out_bare["validation"].feasible is False
    assert ReasonCode.NO_SLOT in out_bare["validation"].violations

    # Case D: ok=False with UNKNOWN_PRODUCT -> preserves UNKNOWN_PRODUCT
    rc_unknown = ResourceCheck(
        ok=False,
        prep_minutes=45,
        shortages=[],
        feasible_slots=[valid_slot],
        reason_codes=[ReasonCode.UNKNOWN_PRODUCT],
    )
    out_unknown = validate_order(conn, req, resource_check=rc_unknown, now=NOW)
    assert out_unknown["validation"].feasible is False
    assert ReasonCode.UNKNOWN_PRODUCT in out_unknown["validation"].violations


def test_quote_selection_filters_all_invalid_quotes_and_breaks_ties_deterministically(conn):
    req = _delivery_req(items=[OrderItem(product_id="P02", qty=1)], area="zarqa", fee_cap_jod=2.0)
    quotes = [
        _make_quote("Q-EXP", "Courier Exp", fee_jod=0.5, expires_at=NOW),
        _make_quote("Q-DOWN", "Courier Down", fee_jod=0.5, status="unavailable"),
        _make_quote("Q-EXCL", "Courier Excl", fee_jod=0.5),
        _make_quote("Q-UNSAFE", "Courier Unsafe", fee_jod=0.5, food_suitable=False),
        _make_quote("Q-CAP", "Courier Cap", fee_jod=2.5),
        _make_quote("Q-LATE", "Courier Late", fee_jod=0.5, eta=datetime(2026, 12, 11, 18, 5)),
        _make_quote("Q-AREA", "Courier Area", area="madaba", fee_jod=0.5),
        # Two valid tied quotes in reverse quote_id order
        _make_quote("Q-2", "Courier Two", fee_jod=1.8, eta=datetime(2026, 12, 11, 17, 15)),
        _make_quote("Q-1", "Courier One", fee_jod=1.8, eta=datetime(2026, 12, 11, 17, 15)),
    ]

    out = validate_order(conn, req, quotes=quotes, excluded_couriers=["Courier Excl"], now=NOW)
    assert out["validation"].feasible is True
    assert out["quote"].quote_id == "Q-1"

    # Reversing input order produces the exact same winner
    out_rev = validate_order(conn, req, quotes=list(reversed(quotes)), excluded_couriers=["Courier Excl"], now=NOW)
    assert out_rev["validation"].feasible is True
    assert out_rev["quote"].quote_id == "Q-1"


def test_deadline_and_pickup_at_boundaries_reject_cook_after_pickup_and_allow_exact_equality(conn):
    req = _delivery_req(items=[OrderItem(product_id="P02", qty=1)], deadline=TOMORROW_6PM)

    # Cook-after-pickup bug check: slot ready at 17:45, quote pickup at 17:00, eta 17:10 (<= 18:00)
    late_slot_rc = ResourceCheck(
        ok=True,
        prep_minutes=45,
        shortages=[],
        feasible_slots=[
            SlotOption(
                slot_id=20,
                start=datetime(2026, 12, 11, 15, 0),
                end=datetime(2026, 12, 11, 18, 0),
                free_min=120,
                ready_at=datetime(2026, 12, 11, 17, 45),
            )
        ],
    )
    q_before_ready = _make_quote(
        pickup_at=datetime(2026, 12, 11, 17, 0),
        eta=datetime(2026, 12, 11, 17, 10),
    )
    out_impossible = validate_order(conn, req, resource_check=late_slot_rc, quotes=[q_before_ready], now=NOW)
    assert out_impossible["validation"].feasible is False
    assert ReasonCode.LATE_ARRIVAL in out_impossible["validation"].violations

    # Exact equality boundary: ready_at == pickup_at == 17:15 and eta == deadline == 18:00 -> PASSES
    exact_slot_rc = ResourceCheck(
        ok=True,
        prep_minutes=45,
        shortages=[],
        feasible_slots=[
            SlotOption(
                slot_id=21,
                start=datetime(2026, 12, 11, 15, 0),
                end=datetime(2026, 12, 11, 18, 0),
                free_min=120,
                ready_at=datetime(2026, 12, 11, 17, 15),
            )
        ],
    )
    q_exact = _make_quote(
        pickup_at=datetime(2026, 12, 11, 17, 15),
        eta=TOMORROW_6PM,
    )
    out_exact = validate_order(conn, req, resource_check=exact_slot_rc, quotes=[q_exact], now=NOW)
    assert out_exact["validation"].feasible is True
    assert out_exact["slot"].ready_at == datetime(2026, 12, 11, 17, 15)
    assert out_exact["delivery_window"] == (datetime(2026, 12, 11, 17, 15), TOMORROW_6PM)

    # 1 minute after pickup_at -> FAILS with LATE_ARRIVAL
    one_min_late_rc = ResourceCheck(
        ok=True,
        prep_minutes=45,
        shortages=[],
        feasible_slots=[
            SlotOption(
                slot_id=22,
                start=datetime(2026, 12, 11, 15, 0),
                end=datetime(2026, 12, 11, 18, 0),
                free_min=120,
                ready_at=datetime(2026, 12, 11, 17, 16),
            )
        ],
    )
    out_one_min = validate_order(conn, req, resource_check=one_min_late_rc, quotes=[q_exact], now=NOW)
    assert out_one_min["validation"].feasible is False
    assert ReasonCode.LATE_ARRIVAL in out_one_min["validation"].violations

    # Inverted quote timing (eta < pickup_at) -> rejected as COURIER_UNAVAILABLE
    q_inverted = _make_quote(
        pickup_at=datetime(2026, 12, 11, 17, 30),
        eta=datetime(2026, 12, 11, 17, 15),
    )
    out_inv = validate_order(conn, req, resource_check=exact_slot_rc, quotes=[q_inverted], now=NOW)
    assert out_inv["validation"].feasible is False
    assert ReasonCode.COURIER_UNAVAILABLE in out_inv["validation"].violations

    # Pickup exact deadline equality (ready_at == deadline == 18:00) -> PASSES
    pickup_exact_rc = ResourceCheck(
        ok=True,
        prep_minutes=45,
        shortages=[],
        feasible_slots=[
            SlotOption(
                slot_id=23,
                start=datetime(2026, 12, 11, 15, 0),
                end=datetime(2026, 12, 11, 18, 0),
                free_min=120,
                ready_at=TOMORROW_6PM,
            )
        ],
    )
    out_pickup_exact = validate_order(
        conn, _pickup_req(deadline=TOMORROW_6PM), resource_check=pickup_exact_rc, now=NOW
    )
    assert out_pickup_exact["validation"].feasible is True
    assert out_pickup_exact["slot"].ready_at == TOMORROW_6PM
