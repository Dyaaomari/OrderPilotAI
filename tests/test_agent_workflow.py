"""Stage 2A workflow tests (Member 1 orchestration + Member 2 real SQLite/execution).

All LLM, courier HTTP transport, and Member 3 logic doubles live strictly inside
this test module so `agent/` stays pure orchestration with zero duplicated logic.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, ToolMessage

from agent import OrderPilotAgent
from agent.nodes import _ExtractedItem, _IntakeExtraction, _current_cycle_planner_messages
from agent.courier_client import HttpCourierClient
from contracts.constants import Decision, Fulfillment, OrderStatus, PlanStatus, ReasonCode
from contracts.models import (
    Alternative,
    ApprovalDecision,
    CostBreakdown,
    OrderItem,
    OrderRequest,
    Quote,
    ResourceCheck,
    ValidationResult,
    money,
)
from db import orders as db_orders
from db import repository as repo
from db.audit import list_events
from execution import pdf as pdf_module
from tests.conftest import NOW

TOMORROW_6PM = datetime(2026, 12, 11, 18, 0)
TOMORROW_6PM_ISO = "2026-12-11T18:00"


@pytest.fixture(autouse=True)
def pdf_to_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_module, "OUTPUT_DIR", tmp_path / "outputs")


# ------------------------------------------------------------ test-only doubles

class ScriptedLLM:
    """Test-only LLM double supporting `with_structured_output` and `bind_tools`."""

    def __init__(self, intake_handler):
        self._intake_handler = intake_handler
        self.intake_prompts: list[str] = []
        self.planner_prompts: list[list[Any]] = []
        self.planner_calls: int = 0

    def with_structured_output(self, schema):
        parent = self

        class _Structured:
            def invoke(self, messages):
                parent.intake_prompts.append(messages[0].content)
                user_text = messages[-1].content
                return parent._intake_handler(user_text, messages[0].content)

        return _Structured()

    def bind_tools(self, tools):
        parent = self
        tool_names = {t.name for t in tools}

        class _Bound:
            def invoke(self, messages):
                parent.planner_calls += 1
                parent.planner_prompts.append(list(messages))
                # Parse state snapshot from the HumanMessage emitted by planner_node
                state_json = messages[1].content.split("Current workflow state:\n", 1)[1]
                snap = json.loads(state_json)
                req = snap.get("order_request") or {}
                fulfillment = req.get("fulfillment")
                if not snap.get("has_resource_check") and "check_resources" in tool_names:
                    return AIMessage(
                        content="Checking live stock and kitchen slots first.",
                        tool_calls=[
                            {
                                "id": f"tc-res-{parent.planner_calls}",
                                "name": "check_resources",
                                "args": {
                                    "items": req.get("items") or [],
                                    "ready_by": req.get("deadline"),
                                },
                            }
                        ],
                    )
                if (
                    fulfillment == "delivery"
                    and snap.get("resource_check_ok")
                    and snap.get("earliest_ready_at")
                    and snap.get("quote_count", 0) == 0
                    and str(ReasonCode.NO_COVERAGE) not in (snap.get("reason_codes") or [])
                    and str(ReasonCode.COURIER_UNAVAILABLE) not in (snap.get("reason_codes") or [])
                    and "fetch_courier_quotes" in tool_names
                ):
                    return AIMessage(
                        content="Fetching live courier quotes for delivery.",
                        tool_calls=[
                            {
                                "id": f"tc-q-{parent.planner_calls}",
                                "name": "fetch_courier_quotes",
                                "args": {
                                    "area": req.get("area"),
                                    "ready_at": snap["earliest_ready_at"],
                                },
                            }
                        ],
                    )
                return AIMessage(content="All required observations collected; ready to validate.")

        return _Bound()


def _stub_logic_evaluator(
    *,
    conn,
    order_request: OrderRequest,
    resource_check: ResourceCheck,
    quotes: list[Quote],
    excluded_couriers: list[str],
    now: datetime,
) -> dict[str, Any]:
    """Minimal test-only double standing in for Member 3's `logic/` during Stage 2A tests."""
    costs = repo.order_cost_inputs(conn, order_request.items)
    contrib = money(costs["revenue"] - costs["ingredients"] - costs["packaging"] - costs["labor"])
    margin = round(contrib / costs["revenue"], 4) if costs["revenue"] else 0.0
    cost_breakdown = CostBreakdown(
        revenue=costs["revenue"],
        ingredients=costs["ingredients"],
        packaging=costs["packaging"],
        labor=costs["labor"],
        delivery_merchant_paid=0.0,
        contribution=contrib,
        margin=margin,
    )
    fitting_slots = [s for s in resource_check.feasible_slots if s.free_min >= resource_check.prep_minutes]

    if not resource_check.ok or not fitting_slots:
        violations = list(resource_check.reason_codes)
        if not fitting_slots and ReasonCode.NO_SLOT not in violations:
            violations.append(ReasonCode.NO_SLOT)
        alts: list[Alternative] = []
        if ReasonCode.STOCK_SHORTAGE in violations and len(order_request.items) == 1:
            it = order_request.items[0]
            if it.qty > 1:
                reduced = [OrderItem(product_id=it.product_id, qty=it.qty - 1)]
                if repo.check_resources(conn, reduced, ready_by=order_request.deadline, now=now).ok:
                    alts.append(
                        Alternative(
                            kind="reduce_qty",
                            description_ar=f"تقليل الكمية إلى {it.qty - 1}",
                            changes={"items": [i.model_dump() for i in reduced]},
                            requires_customer_acceptance=True,
                        )
                    )
        return {
            "validation": ValidationResult(
                feasible=False,
                violations=violations,
                cost=cost_breakdown,
                alternatives=alts,
            )
        }

    if order_request.fulfillment == Fulfillment.PICKUP:
        return {
            "validation": ValidationResult(feasible=True, cost=cost_breakdown),
            "slot": fitting_slots[0],
            "quote": None,
            "price_jod": costs["revenue"],
            "delivery_paid_by": "customer",
        }

    # Delivery: filter quotes by excluded, availability, expiry, food_suitable, fee_cap, deadline
    violations = []
    candidates: list[tuple[Quote, Any]] = []
    if not quotes:
        violations.append(ReasonCode.NO_COVERAGE)

    for q in quotes:
        if q.courier in excluded_couriers or q.status != "available":
            violations.append(ReasonCode.COURIER_UNAVAILABLE)
            continue
        if q.expires_at <= now:
            violations.append(ReasonCode.QUOTE_EXPIRED)
            continue
        if not q.food_suitable:
            violations.append(ReasonCode.NOT_FOOD_SAFE)
            continue
        if order_request.fee_cap_jod is not None and q.fee_jod > order_request.fee_cap_jod + 1e-9:
            violations.append(ReasonCode.FEE_CAP_EXCEEDED)
            continue
        if order_request.deadline is not None and q.eta > order_request.deadline:
            violations.append(ReasonCode.LATE_ARRIVAL)
            continue
        candidates.append((q, fitting_slots[0]))

    if candidates:
        candidates.sort(key=lambda pair: (pair[0].fee_jod, pair[0].eta))
        best_q, best_slot = candidates[0]
        return {
            "validation": ValidationResult(feasible=True, cost=cost_breakdown),
            "slot": best_slot,
            "quote": best_q,
            "price_jod": money(costs["revenue"] + best_q.fee_jod),
            "delivery_paid_by": "customer",
            "delivery_window": (best_q.pickup_at, best_q.eta),
        }

    # No feasible courier -> offer pickup alternative (requires customer acceptance)
    pickup_alt = Alternative(
        kind="pickup",
        description_ar="الاستلام المباشر من المطبخ بدون رسوم توصيل",
        changes={"fulfillment": "pickup"},
        requires_customer_acceptance=True,
    )
    return {
        "validation": ValidationResult(
            feasible=False,
            violations=list(dict.fromkeys(violations)) or [ReasonCode.COURIER_UNAVAILABLE],
            cost=cost_breakdown,
            alternatives=[pickup_alt],
        )
    }


def _make_quote_dict(
    quote_id: str,
    courier: str,
    fee: float,
    *,
    area: str = "zarqa",
    food_suitable: bool = True,
    status: str = "available",
    expires_at: str = "2026-12-11T18:00:00",
    eta: str = "2026-12-11T17:15:00",
) -> dict:
    return {
        "quote_id": quote_id,
        "courier": courier,
        "area": area,
        "fee_jod": fee,
        "pickup_at": "2026-12-11T16:30:00",
        "eta": eta,
        "food_suitable": food_suitable,
        "expires_at": expires_at,
        "version": 1,
        "status": status,
    }


# ------------------------------------------------------------ Workflow Tests

def test_normal_delivery_workflow_commits_with_pdf_and_courier_task(conn):
    http_calls: list[tuple[str, str]] = []

    def transport(request: httpx.Request) -> httpx.Response:
        http_calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json=[
                _make_quote_dict("Q-A", "Courier A", 1.8),
                _make_quote_dict("Q-C", "Courier C", 2.0),
            ])
        if request.method == "GET" and request.url.path == "/quotes/Q-A":
            return httpx.Response(200, json=_make_quote_dict("Q-A", "Courier A", 1.8))
        if request.method == "POST" and request.url.path == "/tasks":
            key = request.headers.get("Idempotency-Key")
            return httpx.Response(201, json={"task_id": f"TASK-{key}"})
        return httpx.Response(404)

    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=2)],
            area="zarqa",
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="delivery",
            fee_cap_jod=2.0,
        )
    )
    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=llm)

    try:
        r1 = agent.start_order(
            "بدي صينيتين كنافة بكرا الساعة ستة توصيل للزرقا بس ما يزيد عن دينارين",
            thread_id="t-delivery-1",
            now=NOW,
        )
        assert r1["interrupted"] is True
        assert r1["interrupt"]["gate"] == "owner_approval"
        assert r1["plan_version"] == 1
        assert r1["proposed_plan"]["quote"]["courier"] == "Courier A"
        assert db_orders.get_order(conn, r1["order_id"])["status"] == OrderStatus.AWAITING_APPROVAL
        # Nothing reserved yet before approval
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0

        r2 = agent.resume_owner_decision(
            "t-delivery-1",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=1,
                plan_hash=r1["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r2["interrupted"] is False
        assert r2["outcome"] == "committed"
        assert Path(r2["commit_result"]["pdf_path"]).read_bytes()[:4] == b"%PDF"
        assert r2["commit_result"]["courier_task_id"] == f"TASK-{r1['order_id']}-v1-courier_task"
        assert db_orders.get_order(conn, r1["order_id"])["status"] == OrderStatus.COMMITTED
        assert ("GET", "/quotes") in http_calls
        assert ("GET", "/quotes/Q-A") in http_calls
        assert ("POST", "/tasks") in http_calls
    finally:
        courier.close()


def test_normal_pickup_workflow_skips_courier_lookup_and_commits(conn):
    http_calls: list[str] = []

    def transport(request: httpx.Request) -> httpx.Response:
        http_calls.append(request.url.path)
        return httpx.Response(500)

    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=2)],
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="pickup",
        )
    )
    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=llm)

    try:
        r1 = agent.start_order("بدي صينيتين كنافة بكرا الساعة ستة استلام", thread_id="t-pickup-1", now=NOW)
        assert r1["interrupted"] is True
        assert r1["interrupt"]["gate"] == "owner_approval"
        assert r1["proposed_plan"]["fulfillment"] == "pickup"
        assert r1["proposed_plan"]["quote"] is None
        assert http_calls == []  # pickup never calls courier API

        r2 = agent.resume_owner_decision(
            "t-pickup-1",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=1,
                plan_hash=r1["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r2["outcome"] == "committed"
        assert r2["commit_result"]["courier_task_id"] is None
        assert Path(r2["commit_result"]["pdf_path"]).exists()
        assert http_calls == []
    finally:
        courier.close()


def test_ambiguous_input_stops_for_clarification_then_resumes(conn):
    def intake_fn(text, _sys):
        if "للزرقا" in text:
            return _IntakeExtraction(intent="clarify_answer", area="zarqa")
        return _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=1)],
            area=None,
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="delivery",
            missing_fields=["area"],
        )

    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/quotes":
            return httpx.Response(200, json=[_make_quote_dict("Q-A", "Courier A", 1.5)])
        if request.url.path == "/quotes/Q-A":
            return httpx.Response(200, json=_make_quote_dict("Q-A", "Courier A", 1.5))
        if request.url.path == "/tasks":
            return httpx.Response(201, json={"task_id": "T-1"})
        return httpx.Response(404)

    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(
        conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=ScriptedLLM(intake_fn)
    )
    try:
        r1 = agent.start_order("بدي صينية كنافة بكرا الساعة ستة، بدي توصيل", thread_id="t-clarify", now=NOW)
        assert r1["interrupted"] is True
        assert r1["interrupt"]["gate"] == "customer"
        assert r1["interrupt"]["kind"] == "clarify"
        assert "area" in r1["interrupt"]["missing_fields"]
        assert str(ReasonCode.NEEDS_CLARIFICATION) in r1["reason_codes"]
        assert db_orders.get_order(conn, r1["order_id"])["status"] == OrderStatus.NEEDS_CLARIFICATION

        r2 = agent.resume_customer_reply("t-clarify", "توصيل للزرقا", now=NOW)
        assert r2["interrupted"] is True
        assert r2["interrupt"]["gate"] == "owner_approval"
        assert r2["proposed_plan"]["area"] == "zarqa"
    finally:
        courier.close()


def test_unknown_product_flags_unknown_and_does_not_guess(conn):
    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id=None, raw_name="بيتزا كبيرة", qty=1)],
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="pickup",
            unknown_product=True,
            missing_fields=["product"],
        )
    )
    agent = OrderPilotAgent(conn=conn, logic=_stub_logic_evaluator, llm=llm)
    r1 = agent.start_order("بدي بيتزا كبيرة بكرا استلام", thread_id="t-unknown", now=NOW)
    assert r1["interrupted"] is True
    assert r1["interrupt"]["gate"] == "customer"
    assert str(ReasonCode.UNKNOWN_PRODUCT) in r1["reason_codes"]
    assert db_orders.get_plan(conn, r1["order_id"]) is None


def test_duplicate_message_idempotency_returns_existing_order(conn):
    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=1)],
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="pickup",
        )
    )
    agent = OrderPilotAgent(conn=conn, logic=_stub_logic_evaluator, llm=llm)
    first = agent.start_order("بدي صينية كنافة بكرا استلام", thread_id="t-dup-1", idempotency_key="M1", now=NOW)
    second = agent.start_order("بدي صينية كنافة بكرا استلام", thread_id="t-dup-2", idempotency_key="M1", now=NOW)

    assert second["interrupted"] is False
    assert second["outcome"] == "duplicate"
    assert second["order_id"] == first["order_id"]
    assert str(ReasonCode.DUPLICATE) in second["reason_codes"]
    assert len(db_orders.list_orders(conn)) == 1


def test_stock_shortage_offers_reduce_qty_and_commits_on_accept(conn):
    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P07", qty=2)],
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="pickup",
        )
    )
    agent = OrderPilotAgent(conn=conn, logic=_stub_logic_evaluator, llm=llm)

    # 2x Mansaf exceeds 600g jameed -> STOCK_SHORTAGE -> offer reduce_qty (1)
    r1 = agent.start_order("بدي سدرين منسف بكرا الساعة ستة استلام", thread_id="t-short-accept", now=NOW)
    assert r1["interrupted"] is True
    assert r1["interrupt"]["gate"] == "customer"
    assert r1["interrupt"]["kind"] == "customer_acceptance"
    assert str(ReasonCode.STOCK_SHORTAGE) in r1["reason_codes"]
    reduce_alt = r1["interrupt"]["alternatives"][0]
    assert reduce_alt["kind"] == "reduce_qty"

    # Customer accepts reduced qty -> pauses for owner approval -> commits 1x Mansaf
    r2 = agent.resume_customer_reply(
        "t-short-accept", action="accept_alternative", alternative=reduce_alt, now=NOW
    )
    assert r2["interrupted"] is True
    assert r2["interrupt"]["gate"] == "owner_approval"
    assert r2["proposed_plan"]["items"] == [{"product_id": "P07", "qty": 1}]

    r3 = agent.resume_owner_decision(
        "t-short-accept",
        ApprovalDecision(
            order_id=r2["order_id"],
            plan_version=r2["plan_version"],
            plan_hash=r2["plan_hash"],
            decision=Decision.APPROVE,
        ),
        now=NOW,
    )
    assert r3["outcome"] == "committed"


def test_stock_shortage_customer_decline_closes_without_commit(conn):
    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P07", qty=2)],
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="pickup",
        )
    )
    agent = OrderPilotAgent(conn=conn, logic=_stub_logic_evaluator, llm=llm)
    r1 = agent.start_order("بدي سدرين منسف بكرا الساعة ستة استلام", thread_id="t-short-decline", now=NOW)
    assert r1["interrupted"] is True
    assert r1["interrupt"]["gate"] == "customer"

    r2 = agent.resume_customer_reply("t-short-decline", action="decline", now=NOW)
    assert r2["interrupted"] is False
    assert r2["outcome"] == "no_commit"
    assert db_orders.get_order(conn, r1["order_id"])["status"] == OrderStatus.CANCELLED
    assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0


def test_proposal_knafeh_stale_quote_recovers_to_pickup_after_customer_acceptance(conn):
    """Proposal scenario: A(1.80) expires on refresh, B(1.50) not food-safe, C(2.50) over cap -> pickup."""
    def intake_fn(text, _sys):
        if "استلام" in text:
            return _IntakeExtraction(intent="accept_alternative", fulfillment="pickup")
        return _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=2)],
            area="zarqa",
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="delivery",
            fee_cap_jod=2.0,
        )

    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json=[
                _make_quote_dict("Q-A", "Courier A", 1.8, food_suitable=True),
                _make_quote_dict("Q-B", "Courier B", 1.5, food_suitable=False),
                _make_quote_dict("Q-C", "Courier C", 2.5, food_suitable=True),
            ])
        if request.method == "GET" and request.url.path == "/quotes/Q-A":
            # Quote A expired and Courier A is now unavailable on refresh
            return httpx.Response(410, json={"detail": "quote expired"})
        return httpx.Response(404)

    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(
        conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=ScriptedLLM(intake_fn)
    )
    try:
        # 1. Initial plan v1 proposes Courier A (1.80)
        r1 = agent.start_order(
            "بدي صينيتين كنافة بكرا الساعة ستة توصيل للزرقا بس ما يزيد عن دينارين",
            thread_id="t-knafeh-proposal",
            now=NOW,
        )
        assert r1["interrupt"]["gate"] == "owner_approval"
        assert r1["plan_version"] == 1
        assert r1["proposed_plan"]["quote"]["courier"] == "Courier A"

        # 2. Owner approves v1 -> revalidate detects 410 expired -> marks v1 STALE ->
        #    recover excludes Courier A -> B not food-safe, C over cap -> pauses for customer pickup consent
        r2 = agent.resume_owner_decision(
            "t-knafeh-proposal",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=1,
                plan_hash=r1["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r2["interrupted"] is True
        assert r2["interrupt"]["gate"] == "customer"
        assert r2["interrupt"]["kind"] == "customer_acceptance"
        assert db_orders.get_plan(conn, r1["order_id"], version=1)[1] == PlanStatus.STALE
        assert str(ReasonCode.QUOTE_EXPIRED) in r2["reason_codes"]
        assert str(ReasonCode.NOT_FOOD_SAFE) in r2["reason_codes"]
        assert str(ReasonCode.FEE_CAP_EXCEEDED) in r2["reason_codes"]
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0

        # 3. Customer accepts pickup -> v2 proposed -> fresh owner approval required!
        r3 = agent.resume_customer_reply("t-knafeh-proposal", "خلص خليها استلام", now=NOW)
        assert r3["interrupted"] is True
        assert r3["interrupt"]["gate"] == "owner_approval"
        assert r3["plan_version"] == 2
        assert r3["plan_hash"] != r1["plan_hash"]
        assert r3["proposed_plan"]["fulfillment"] == "pickup"

        # 4. Owner approves v2 -> commits pickup with PDF and audit trail
        r4 = agent.resume_owner_decision(
            "t-knafeh-proposal",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=2,
                plan_hash=r3["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r4["outcome"] == "committed"
        assert r4["commit_result"]["courier_task_id"] is None
        assert Path(r4["commit_result"]["pdf_path"]).exists()
        actions = {e["action"] for e in list_events(conn, r1["order_id"])}
        assert {"plan_proposed", "plan_stale", "committed", "execution_completed"} <= actions
    finally:
        courier.close()


def test_stale_quote_recovers_to_next_feasible_courier_and_requires_new_approval(conn):
    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json=[
                _make_quote_dict("Q-A", "Courier A", 1.8),
                _make_quote_dict("Q-C", "Courier C", 1.95),
            ])
        if request.method == "GET" and request.url.path == "/quotes/Q-A":
            return httpx.Response(200, json=_make_quote_dict("Q-A", "Courier A", 1.8, status="expired"))
        if request.method == "GET" and request.url.path == "/quotes/Q-C":
            return httpx.Response(200, json=_make_quote_dict("Q-C", "Courier C", 1.95, status="available"))
        if request.method == "POST" and request.url.path == "/tasks":
            return httpx.Response(201, json={"task_id": "TASK-COURIER-C"})
        return httpx.Response(404)

    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=1)],
            area="zarqa",
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="delivery",
            fee_cap_jod=2.0,
        )
    )
    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=llm)
    try:
        r1 = agent.start_order("بدي صينية كنافة للزرقا بكرا", thread_id="t-next-courier", now=NOW)
        assert r1["plan_version"] == 1 and r1["proposed_plan"]["quote"]["courier"] == "Courier A"

        # Approving v1 detects expired Q-A -> auto-replans v2 with Courier C -> pauses for NEW approval
        r2 = agent.resume_owner_decision(
            "t-next-courier",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=1,
                plan_hash=r1["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r2["interrupted"] is True
        assert r2["interrupt"]["gate"] == "owner_approval"
        assert r2["plan_version"] == 2
        assert r2["proposed_plan"]["quote"]["courier"] == "Courier C"
        assert r2["plan_hash"] != r1["plan_hash"]

        # Approving v2 commits cleanly with Courier C
        r3 = agent.resume_owner_decision(
            "t-next-courier",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=2,
                plan_hash=r2["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r3["outcome"] == "committed"
        assert r3["commit_result"]["courier_task_id"] == "TASK-COURIER-C"
    finally:
        courier.close()


def test_pre_approval_customer_amendment_supersedes_v1_and_commits_v2(conn):
    def intake_fn(text, _sys):
        if "ثلاث" in text or "3" in text:
            return _IntakeExtraction(intent="amend", items=[_ExtractedItem(product_id="P01", qty=3)])
        return _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=1)],
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="pickup",
        )

    agent = OrderPilotAgent(conn=conn, logic=_stub_logic_evaluator, llm=ScriptedLLM(intake_fn))
    r1 = agent.start_order("بدي صينية كنافة بكرا استلام", thread_id="t-amend", now=NOW)
    assert r1["plan_version"] == 1

    r2 = agent.amend_before_approval("t-amend", "معلش خليهم 3 صواني كنافة", now=NOW)
    assert r2["interrupted"] is True
    assert r2["interrupt"]["gate"] == "owner_approval"
    assert r2["plan_version"] == 2
    assert r2["proposed_plan"]["items"] == [{"product_id": "P01", "qty": 3}]
    assert db_orders.get_plan(conn, r1["order_id"], version=1)[1] == PlanStatus.SUPERSEDED

    r3 = agent.resume_owner_decision(
        "t-amend",
        ApprovalDecision(
            order_id=r1["order_id"],
            plan_version=2,
            plan_hash=r2["plan_hash"],
            decision=Decision.APPROVE,
        ),
        now=NOW,
    )
    assert r3["outcome"] == "committed"
    assert r3["commit_result"]["plan_version"] == 2


def test_courier_task_503_stays_pending_until_outbox_retry(conn):
    state = {"fail_post": True}

    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json=[_make_quote_dict("Q-A", "Courier A", 1.8)])
        if request.method == "GET" and request.url.path == "/quotes/Q-A":
            return httpx.Response(200, json=_make_quote_dict("Q-A", "Courier A", 1.8))
        if request.method == "POST" and request.url.path == "/tasks":
            if state["fail_post"]:
                return httpx.Response(503, json={"detail": "courier api temporarily down"})
            return httpx.Response(201, json={"task_id": "TASK-RECOVERED"})
        return httpx.Response(404)

    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=1)],
            area="zarqa",
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="delivery",
            fee_cap_jod=2.0,
        )
    )
    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=llm)
    try:
        r1 = agent.start_order("بدي صينية كنافة للزرقا بكرا", thread_id="t-outbox", now=NOW)
        r2 = agent.resume_owner_decision(
            "t-outbox",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=1,
                plan_hash=r1["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r2["outcome"] == "pending"  # NEVER shown as committed on partial failure
        assert db_orders.get_order(conn, r1["order_id"])["status"] == OrderStatus.PENDING_EXECUTION

        state["fail_post"] = False
        agent.retry_pending_outbox(r1["order_id"])
        assert db_orders.get_order(conn, r1["order_id"])["status"] == OrderStatus.COMMITTED
    finally:
        courier.close()


def test_missing_injected_logic_fails_gracefully_without_crashing(conn):
    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=1)],
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="pickup",
        )
    )
    agent = OrderPilotAgent(conn=conn, logic=None, llm=llm)
    r1 = agent.start_order("بدي صينية كنافة بكرا استلام", thread_id="t-no-logic", now=NOW)
    assert r1["interrupted"] is False
    assert r1["outcome"] == "error"
    assert "AgentDeps.logic" in (r1["error_message"] or "")


def test_planner_history_scoped_to_current_cycle_and_never_orphans_tool_messages(conn):
    # Direct unit check: oversized history trims cleanly without leading ToolMessage
    many_msgs = [
        AIMessage(content="call 1", tool_calls=[{"id": "c1", "name": "check_resources", "args": {}}]),
        ToolMessage(content="r1", tool_call_id="c1", name="check_resources"),
        ToolMessage(content="r2", tool_call_id="c1b", name="check_resources"),
        AIMessage(content="call 2", tool_calls=[{"id": "c2", "name": "fetch_courier_quotes", "args": {}}]),
        ToolMessage(content="r3", tool_call_id="c2", name="fetch_courier_quotes"),
    ]
    assert _current_cycle_planner_messages(many_msgs, cycle_steps=0) == []
    trimmed = _current_cycle_planner_messages(many_msgs, cycle_steps=2, max_messages=3)
    assert trimmed and isinstance(trimmed[0], AIMessage)
    assert not isinstance(trimmed[0], ToolMessage)

    # End-to-end check across a recovery cycle: no stale cycle-1 messages leak into cycle-2 planner start
    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/quotes":
            return httpx.Response(200, json=[
                _make_quote_dict("Q-A", "Courier A", 1.8),
                _make_quote_dict("Q-C", "Courier C", 1.95),
            ])
        if request.url.path == "/quotes/Q-A":
            return httpx.Response(200, json=_make_quote_dict("Q-A", "Courier A", 1.8, status="expired"))
        return httpx.Response(404)

    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=1)],
            area="zarqa",
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="delivery",
            fee_cap_jod=2.0,
        )
    )
    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=llm)
    try:
        r1 = agent.start_order("بدي صينية كنافة للزرقا بكرا", thread_id="t-cycle-hist", now=NOW)
        calls_after_v1 = len(llm.planner_prompts)
        r2 = agent.resume_owner_decision(
            "t-cycle-hist",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=1,
                plan_hash=r1["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r2["plan_version"] == 2
        # First planner call of cycle 2 must contain only [SystemMessage, HumanMessage] (no stale history)
        cycle2_first_prompt = llm.planner_prompts[calls_after_v1]
        assert len(cycle2_first_prompt) == 2
        # Every planner call across both cycles must never have a ToolMessage right after state_msg
        for prompt in llm.planner_prompts:
            if len(prompt) > 2:
                assert isinstance(prompt[2], AIMessage)
    finally:
        courier.close()


@pytest.mark.parametrize(
    ("drift_kind", "refreshed_override", "expected_reason"),
    [
        ("fee_cap", {"fee": 2.5}, ReasonCode.FEE_CAP_EXCEEDED),
        ("late_eta", {"eta": "2026-12-11T19:00:00"}, ReasonCode.LATE_ARRIVAL),
    ],
)
def test_recover_excludes_courier_on_fee_cap_exceeded_and_late_arrival(
    conn, drift_kind, refreshed_override, expected_reason
):
    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/quotes":
            return httpx.Response(200, json=[
                _make_quote_dict("Q-A", "Courier A", 1.8),
                _make_quote_dict("Q-C", "Courier C", 1.95),
            ])
        if request.url.path == "/quotes/Q-A":
            kwargs = {"fee": 1.8, "eta": "2026-12-11T17:15:00", **refreshed_override}
            return httpx.Response(200, json=_make_quote_dict("Q-A", "Courier A", **kwargs))
        if request.url.path == "/quotes/Q-C":
            return httpx.Response(200, json=_make_quote_dict("Q-C", "Courier C", 1.95))
        if request.url.path == "/tasks":
            return httpx.Response(201, json={"task_id": f"TASK-{drift_kind}"})
        return httpx.Response(404)

    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=1)],
            area="zarqa",
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="delivery",
            fee_cap_jod=2.0,
        )
    )
    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=llm)
    try:
        tid = f"t-recover-{drift_kind}"
        r1 = agent.start_order("بدي صينية كنافة للزرقا بكرا", thread_id=tid, now=NOW)
        assert r1["proposed_plan"]["quote"]["courier"] == "Courier A"

        r2 = agent.resume_owner_decision(
            tid,
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=1,
                plan_hash=r1["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r2["interrupted"] is True
        assert r2["interrupt"]["gate"] == "owner_approval"
        assert r2["plan_version"] == 2
        assert r2["proposed_plan"]["quote"]["courier"] == "Courier C"
        assert str(expected_reason) in r2["reason_codes"]
    finally:
        courier.close()


def test_courier_unavailable_does_not_trigger_redundant_quote_http_request(conn):
    quote_gets = {"count": 0}

    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            quote_gets["count"] += 1
            return httpx.Response(503, json={"detail": "courier sandbox down"})
        return httpx.Response(404)

    llm = ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=1)],
            area="zarqa",
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="delivery",
            fee_cap_jod=2.0,
        )
    )
    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=llm)
    try:
        r1 = agent.start_order("بدي صينية كنافة للزرقا بكرا", thread_id="t-no-redundant-http", now=NOW)
        assert quote_gets["count"] == 1
        assert str(ReasonCode.COURIER_UNAVAILABLE) in r1["reason_codes"]
    finally:
        courier.close()
