"""Focused unit and Agent integration tests for `logic/evaluator.py` (Member 3)."""

from __future__ import annotations

import copy
from datetime import datetime

import httpx
import pytest

from agent import OrderPilotAgent
from agent.courier_client import HttpCourierClient
from agent.nodes import _ExtractedItem, _IntakeExtraction, _invoke_injected_logic
from agent.state import AgentDeps
from contracts.constants import Decision, Fulfillment, ReasonCode
from contracts.models import (
    ApprovalDecision,
    OrderItem,
    OrderRequest,
    Quote,
    ResourceCheck,
    money,
)
from db import repository as repo
from execution import pdf as pdf_module
from logic import evaluator as evaluator_module
from logic import validator as validator_module
from logic.evaluator import OrderPilotEvaluator
from logic.ranking import rank_quotes
from logic.validator import DEFAULT_MIN_MARGIN
from tests.conftest import NOW
from tests.test_agent_workflow import ScriptedLLM

TOMORROW_6PM = datetime(2026, 12, 11, 18, 0)
TOMORROW_6PM_ISO = "2026-12-11T18:00"
EXPECTED_KEYS = {
    "validation",
    "slot",
    "quote",
    "delivery_paid_by",
    "price_jod",
    "delivery_window",
}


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
    product_id: str = "P02",
    qty: int = 1,
    area: str | None = "zarqa",
    deadline: datetime | None = TOMORROW_6PM,
    fee_cap_jod: float | None = 2.0,
) -> OrderRequest:
    # P02 (Fine knafeh) has 23.3% margin (>= 20%) and food_type='hot'.
    return OrderRequest(
        raw_text="بدي صينية كنافة ناعمة بكرا الساعة ستة توصيل للزرقا",
        items=[OrderItem(product_id=product_id, qty=qty)],
        area=area,
        deadline=deadline,
        fulfillment=Fulfillment.DELIVERY,
        fee_cap_jod=fee_cap_jod,
    )


def _pickup_req(
    *,
    product_id: str = "P02",
    qty: int = 1,
    deadline: datetime | None = TOMORROW_6PM,
) -> OrderRequest:
    return OrderRequest(
        raw_text="بدي صينية كنافة ناعمة بكرا الساعة ستة استلام من المطبخ",
        items=[OrderItem(product_id=product_id, qty=qty)],
        area=None,
        deadline=deadline,
        fulfillment=Fulfillment.PICKUP,
        fee_cap_jod=None,
    )


# ------------------------------------------------------------ constructor validation

def test_constructor_validates_options():
    with pytest.raises(ValueError, match="delivery_paid_by"):
        OrderPilotEvaluator(delivery_paid_by="courier")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="min_margin"):
        OrderPilotEvaluator(min_margin=-0.01)
    with pytest.raises(ValueError, match="max_alternatives"):
        OrderPilotEvaluator(max_alternatives=-1)


# ------------------------------------------------------------ feasible orders

def test_feasible_delivery_order_does_not_generate_alternatives(conn, monkeypatch):
    alt_calls = 0

    def _spy_generate_alternatives(*args, **kwargs):
        nonlocal alt_calls
        alt_calls += 1
        return []

    monkeypatch.setattr(evaluator_module, "generate_alternatives", _spy_generate_alternatives)

    req = _delivery_req(fee_cap_jod=2.5)
    rc = repo.check_resources(conn, req.items, ready_by=req.deadline, now=NOW)
    quotes = [
        _make_quote("Q-B", "Courier B", fee_jod=2.0, eta=datetime(2026, 12, 11, 17, 0)),
        _make_quote("Q-A", "Courier A", fee_jod=1.5, eta=datetime(2026, 12, 11, 17, 15)),
    ]

    evaluator = OrderPilotEvaluator()
    out = evaluator.evaluate(
        conn=conn,
        order_request=req,
        resource_check=rc,
        quotes=quotes,
        excluded_couriers=[],
        now=NOW,
    )

    assert set(out.keys()) == EXPECTED_KEYS
    assert alt_calls == 0
    assert out["validation"].feasible is True
    assert out["validation"].violations == []
    assert out["validation"].alternatives == []
    assert out["validation"].cost is not None
    assert out["validation"].cost.margin >= DEFAULT_MIN_MARGIN
    assert out["slot"] is not None
    assert out["quote"] is not None and out["quote"].quote_id == "Q-A"
    assert out["delivery_paid_by"] == "customer"
    assert out["price_jod"] == money(out["validation"].cost.revenue + 1.5)
    assert out["delivery_window"] == (quotes[1].pickup_at, quotes[1].eta)


def test_feasible_pickup_order_skips_courier_and_alternatives(conn, monkeypatch):
    alt_calls = 0

    def _spy_generate_alternatives(*args, **kwargs):
        nonlocal alt_calls
        alt_calls += 1
        return []

    monkeypatch.setattr(evaluator_module, "generate_alternatives", _spy_generate_alternatives)

    req = _pickup_req()
    rc = repo.check_resources(conn, req.items, ready_by=req.deadline, now=NOW)
    evaluator = OrderPilotEvaluator()
    out = evaluator(
        conn=conn,
        order_request=req,
        resource_check=rc,
        quotes=[],
        excluded_couriers=[],
        now=NOW,
    )

    assert set(out.keys()) == EXPECTED_KEYS
    assert alt_calls == 0
    assert out["validation"].feasible is True
    assert out["validation"].violations == []
    assert out["validation"].alternatives == []
    assert out["slot"] is not None
    assert out["quote"] is None
    assert out["delivery_paid_by"] == "customer"
    assert out["price_jod"] == money(out["validation"].cost.revenue)
    assert out["delivery_window"] is None


# ------------------------------------------------------------ infeasible + alternatives

def test_infeasible_order_attaches_valid_customer_alternatives(conn):
    req = _delivery_req(fee_cap_jod=1.5)
    rc = repo.check_resources(conn, req.items, ready_by=req.deadline, now=NOW)
    quotes = [
        _make_quote("Q-C", "Courier C", fee_jod=2.0, eta=datetime(2026, 12, 11, 17, 15)),
    ]

    evaluator = OrderPilotEvaluator()
    out = evaluator.evaluate(
        conn=conn,
        order_request=req,
        resource_check=rc,
        quotes=quotes,
        excluded_couriers=[],
        now=NOW,
    )

    assert set(out.keys()) == EXPECTED_KEYS
    val = out["validation"]
    assert val.feasible is False
    assert val.violations == [ReasonCode.FEE_CAP_EXCEEDED]
    assert val.cost is not None
    assert out["slot"] is None
    assert out["quote"] is None
    assert out["price_jod"] is None
    assert out["delivery_window"] is None

    kinds = [alt.kind for alt in val.alternatives]
    assert "revised_fee" in kinds
    assert "pickup" in kinds
    assert all(alt.requires_customer_acceptance is True for alt in val.alternatives)


def test_infeasible_order_with_no_safe_alternatives_returns_empty_list(conn):
    # Deplete an ingredient required by P02 so qty=1 cannot be reduced further.
    recipe = conn.execute(
        "SELECT ingredient_id FROM recipes WHERE product_id = 'P02' LIMIT 1"
    ).fetchone()
    conn.execute("UPDATE stock SET on_hand = 0, reserved = 0 WHERE ingredient_id = ?", (recipe["ingredient_id"],))
    conn.commit()

    req = _delivery_req(qty=1, fee_cap_jod=2.5)
    rc = repo.check_resources(conn, req.items, ready_by=req.deadline, now=NOW)
    quotes = [_make_quote("Q-A", "Courier A", fee_jod=1.8)]

    evaluator = OrderPilotEvaluator()
    out = evaluator.evaluate(
        conn=conn,
        order_request=req,
        resource_check=rc,
        quotes=quotes,
        excluded_couriers=[],
        now=NOW,
    )

    assert set(out.keys()) == EXPECTED_KEYS
    assert out["validation"].feasible is False
    assert ReasonCode.STOCK_SHORTAGE in out["validation"].violations
    assert out["validation"].alternatives == []

    # When include_escalate=True, escalate option is attached instead of empty list
    esc_eval = OrderPilotEvaluator(include_escalate=True)
    esc_out = esc_eval.evaluate(
        conn=conn,
        order_request=req,
        resource_check=rc,
        quotes=quotes,
        excluded_couriers=[],
        now=NOW,
    )
    assert [a.kind for a in esc_out["validation"].alternatives] == ["escalate"]


def test_low_margin_triggers_escalation_alternative_and_preserves_cost(conn):
    conn.execute("UPDATE products SET price_jod = 8.0 WHERE product_id = 'P01'")  # margin 17.7%, below 20%
    req = _delivery_req(product_id="P01", qty=1, fee_cap_jod=2.5)
    rc = repo.check_resources(conn, req.items, ready_by=req.deadline, now=NOW)
    quotes = [_make_quote("Q-A", "Courier A", fee_jod=1.8)]

    evaluator = OrderPilotEvaluator()
    out = evaluator.evaluate(
        conn=conn,
        order_request=req,
        resource_check=rc,
        quotes=quotes,
        excluded_couriers=[],
        now=NOW,
    )

    val = out["validation"]
    assert val.feasible is False
    assert ReasonCode.LOW_MARGIN in val.violations
    assert val.cost is not None
    assert val.cost.margin < DEFAULT_MIN_MARGIN
    assert len(val.alternatives) == 1
    assert val.alternatives[0].kind == "escalate"
    assert val.alternatives[0].requires_customer_acceptance is False
    assert str(ReasonCode.LOW_MARGIN) in val.alternatives[0].changes["reason_codes"]


def test_preserves_all_validation_violations_and_cost(conn):
    req = _delivery_req(area="amman_sweifieh", fee_cap_jod=1.5)
    rc = repo.check_resources(conn, req.items, ready_by=req.deadline, now=NOW)
    quotes = [
        _make_quote("Q-EXP", "Courier A", area="amman_sweifieh", fee_jod=1.3, expires_at=NOW),
        _make_quote("Q-UNSAFE", "Courier B", area="amman_sweifieh", fee_jod=1.0, food_suitable=False),
        _make_quote("Q-CAP", "Courier C", area="amman_sweifieh", fee_jod=2.0, food_suitable=True),
    ]

    direct = validator_module.validate_order(
        conn=conn,
        order_request=req,
        resource_check=rc,
        quotes=quotes,
        excluded_couriers=[],
        now=NOW,
    )
    evaluator = OrderPilotEvaluator()
    integrated = evaluator.evaluate(
        conn=conn,
        order_request=req,
        resource_check=rc,
        quotes=quotes,
        excluded_couriers=[],
        now=NOW,
    )

    assert integrated["validation"].feasible is False
    assert integrated["validation"].violations == direct["validation"].violations
    assert set(integrated["validation"].violations) == {
        ReasonCode.QUOTE_EXPIRED,
        ReasonCode.NOT_FOOD_SAFE,
        ReasonCode.FEE_CAP_EXCEEDED,
    }
    assert integrated["validation"].cost == direct["validation"].cost
    assert any(a.kind == "revised_fee" and a.changes["quote_id"] == "Q-CAP" for a in integrated["validation"].alternatives)


def test_max_alternatives_and_disable_alternatives_options(conn):
    req = _delivery_req(fee_cap_jod=1.5)
    rc = repo.check_resources(conn, req.items, ready_by=req.deadline, now=NOW)
    quotes = [_make_quote("Q-C", "Courier C", fee_jod=2.0)]

    capped = OrderPilotEvaluator(max_alternatives=1).evaluate(
        conn=conn, order_request=req, resource_check=rc, quotes=quotes, excluded_couriers=[], now=NOW
    )
    assert len(capped["validation"].alternatives) == 1

    disabled = OrderPilotEvaluator(enable_alternatives=False).evaluate(
        conn=conn, order_request=req, resource_check=rc, quotes=quotes, excluded_couriers=[], now=NOW
    )
    assert disabled["validation"].alternatives == []


# ------------------------------------------------------------ AgentDeps.logic & ranking & immutability

def test_agent_deps_logic_compatibility_via_invoke_helper(conn):
    req = _delivery_req(fee_cap_jod=2.5)
    rc = repo.check_resources(conn, req.items, ready_by=req.deadline, now=NOW)
    quotes = [_make_quote("Q-A", "Courier A", fee_jod=1.8)]

    evaluator = OrderPilotEvaluator()
    assert callable(evaluator)
    assert hasattr(evaluator, "evaluate") and callable(evaluator.evaluate)

    deps = AgentDeps(conn=conn, logic=evaluator, now=NOW)
    out = _invoke_injected_logic(
        deps,
        order_request=req,
        resource_check=rc,
        quotes=quotes,
        excluded_couriers=[],
        now=NOW,
    )
    assert set(out.keys()) == EXPECTED_KEYS
    assert out["validation"].feasible is True
    assert out["quote"].quote_id == "Q-A"


def test_deterministic_quote_ranking_uses_rank_quotes(conn, monkeypatch):
    rank_calls = 0

    def _spy_rank_quotes(qs):
        nonlocal rank_calls
        rank_calls += 1
        return rank_quotes(qs)

    monkeypatch.setattr(validator_module, "rank_quotes", _spy_rank_quotes)

    req = _delivery_req(fee_cap_jod=3.0)
    rc = repo.check_resources(conn, req.items, ready_by=req.deadline, now=NOW)
    q_high_fee = _make_quote("Q-1", "Courier A", fee_jod=2.2, eta=datetime(2026, 12, 11, 16, 50))
    q_later_eta = _make_quote("Q-2", "Courier B", fee_jod=1.5, eta=datetime(2026, 12, 11, 17, 20))
    q_tie_b = _make_quote("Q-B", "Courier C", fee_jod=1.5, eta=datetime(2026, 12, 11, 17, 5))
    q_tie_a = _make_quote("Q-A", "Courier D", fee_jod=1.5, eta=datetime(2026, 12, 11, 17, 5))

    evaluator = OrderPilotEvaluator()
    orderings = [
        [q_high_fee, q_later_eta, q_tie_b, q_tie_a],
        [q_tie_b, q_high_fee, q_tie_a, q_later_eta],
        [q_tie_a, q_tie_b, q_later_eta, q_high_fee],
    ]
    for ordering in orderings:
        out = evaluator.evaluate(
            conn=conn,
            order_request=req,
            resource_check=rc,
            quotes=ordering,
            excluded_couriers=[],
            now=NOW,
        )
        assert out["validation"].feasible is True
        assert out["quote"].quote_id == "Q-A"

    assert rank_calls == len(orderings)


def test_inputs_are_never_mutated(conn):
    req = _delivery_req(fee_cap_jod=1.5)
    rc = repo.check_resources(conn, req.items, ready_by=req.deadline, now=NOW)
    quotes = [
        _make_quote("Q-C", "Courier C", fee_jod=2.4, eta=datetime(2026, 12, 11, 17, 20)),
        _make_quote("Q-A", "Courier A", fee_jod=1.9, eta=datetime(2026, 12, 11, 17, 5)),
    ]
    excluded = ["Courier X"]

    req_before = copy.deepcopy(req.model_dump(mode="json"))
    rc_before = copy.deepcopy(rc.model_dump(mode="json"))
    quotes_before = [copy.deepcopy(q.model_dump(mode="json")) for q in quotes]
    excluded_before = list(excluded)

    evaluator = OrderPilotEvaluator()
    out = evaluator.evaluate(
        conn=conn,
        order_request=req,
        resource_check=rc,
        quotes=quotes,
        excluded_couriers=excluded,
        now=NOW,
    )
    assert out["validation"].feasible is False
    assert out["validation"].alternatives  # revised_fee + pickup

    assert req.model_dump(mode="json") == req_before
    assert rc.model_dump(mode="json") == rc_before
    assert [q.model_dump(mode="json") for q in quotes] == quotes_before
    assert excluded == excluded_before


# ------------------------------------------------------------ OrderPilotAgent integration tests

def _quote_dict(
    quote_id: str,
    courier: str,
    fee: float,
    *,
    area: str = "zarqa",
    eta: str = "2026-12-11T17:15:00",
    food_suitable: bool = True,
) -> dict:
    return {
        "quote_id": quote_id,
        "courier": courier,
        "area": area,
        "fee_jod": fee,
        "pickup_at": "2026-12-11T16:30:00",
        "eta": eta,
        "food_suitable": food_suitable,
        "expires_at": "2026-12-11T18:00:00",
        "version": 1,
        "status": "available",
    }


def test_agent_integration_feasible_delivery_reaches_approval_and_commits(conn):
    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(
                200,
                json=[
                    _quote_dict("Q-C", "Courier C", 2.0, eta="2026-12-11T17:00:00"),
                    _quote_dict("Q-A", "Courier A", 1.5, eta="2026-12-11T17:15:00"),
                ],
            )
        if request.method == "GET" and request.url.path == "/quotes/Q-A":
            return httpx.Response(200, json=_quote_dict("Q-A", "Courier A", 1.5))
        if request.method == "POST" and request.url.path == "/tasks":
            return httpx.Response(201, json={"task_id": "CTSK-EVAL-1"})
        return httpx.Response(404)

    llm = ScriptedLLM(
        lambda _text, _sys: _IntakeExtraction(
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
        logic=OrderPilotEvaluator(),
        llm=llm,
    )

    try:
        r1 = agent.start_order(
            "بدي صينية كنافة ناعمة بكرا الساعة ستة توصيل للزرقا بس التوصيل ما يزيد عن دينارين",
            thread_id="t-eval-delivery",
            now=NOW,
        )
        assert r1["interrupted"] is True
        assert r1["interrupt"]["gate"] == "owner_approval"
        assert r1["outcome"] == "awaiting_approval"
        assert r1["proposed_plan"]["quote"]["quote_id"] == "Q-A"
        assert r1["proposed_plan"]["quote"]["fee_jod"] == 1.5

        decision = ApprovalDecision(
            order_id=r1["order_id"],
            plan_version=r1["plan_version"],
            plan_hash=r1["plan_hash"],
            decision=Decision.APPROVE,
            note="Approved in evaluator integration test",
        )
        r2 = agent.resume_owner_decision("t-eval-delivery", decision, now=NOW)
        assert r2["interrupted"] is False
        assert r2["outcome"] == "committed"
        assert r2["commit_result"]["status"] == "committed"
        assert r2["commit_result"]["courier_task_id"] == "CTSK-EVAL-1"
    finally:
        courier.close()


def test_agent_integration_infeasible_offers_alternatives_then_approves_pickup(conn):
    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(
                200,
                json=[_quote_dict("Q-C", "Courier C", 2.0)],
            )
        return httpx.Response(404)

    llm = ScriptedLLM(
        lambda _text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P02", qty=1)],
            area="zarqa",
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="delivery",
            fee_cap_jod=1.5,
        )
    )
    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(
        conn=conn,
        courier_client=courier,
        logic=OrderPilotEvaluator(),
        llm=llm,
    )

    try:
        r1 = agent.start_order(
            "بدي صينية كنافة ناعمة بكرا الساعة ستة توصيل للزرقا بس التوصيل ما يزيد عن دينار ونص",
            thread_id="t-eval-alt",
            now=NOW,
        )
        assert r1["interrupted"] is True
        assert r1["interrupt"]["gate"] == "customer"
        assert r1["interrupt"]["kind"] == "customer_acceptance"
        assert str(ReasonCode.FEE_CAP_EXCEEDED) in r1["reason_codes"]

        alts = r1["interrupt"]["alternatives"]
        pickup_alt = next(a for a in alts if a["kind"] == "pickup")
        r2 = agent.resume_customer_reply(
            "t-eval-alt",
            action="accept_alternative",
            alternative=pickup_alt,
            now=NOW,
        )
        assert r2["interrupted"] is True
        assert r2["interrupt"]["gate"] == "owner_approval"
        assert r2["proposed_plan"]["fulfillment"] == "pickup"
        assert r2["proposed_plan"]["quote"] is None

        decision = ApprovalDecision(
            order_id=r2["order_id"],
            plan_version=r2["plan_version"],
            plan_hash=r2["plan_hash"],
            decision=Decision.APPROVE,
        )
        r3 = agent.resume_owner_decision("t-eval-alt", decision, now=NOW)
        assert r3["interrupted"] is False
        assert r3["outcome"] == "committed"
        assert r3["commit_result"]["courier_task_id"] is None
    finally:
        courier.close()


def test_agent_integration_low_margin_escalates_without_approval_or_commit(conn):
    conn.execute("UPDATE products SET price_jod = 8.0 WHERE product_id = 'P01'")  # margin 17.7%, below 20%
    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json=[_quote_dict("Q-A", "Courier A", 1.5)])
        return httpx.Response(404)

    llm = ScriptedLLM(
        lambda _text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=1)],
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
        logic=OrderPilotEvaluator(),
        llm=llm,
    )

    try:
        res = agent.start_order(
            "بدي صينية كنافة خشنة بكرا الساعة ستة توصيل للزرقا",
            thread_id="t-eval-low-margin",
            now=NOW,
        )
        assert res["interrupted"] is False
        assert res["outcome"] == "escalated"
        assert res["proposed_plan"] is None
        assert res["commit_result"] is None
        assert str(ReasonCode.LOW_MARGIN) in res["reason_codes"]
    finally:
        courier.close()
