"""Stage 2A approval safety gate & deterministic `now` enforcement tests (Member 1)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import httpx
import pytest

from agent import OrderPilotAgent
from agent.courier_client import HttpCourierClient
from agent.nodes import _ExtractedItem, _IntakeExtraction, commit_node
from agent.state import AgentDeps, format_now
from contracts.constants import Decision, OrderStatus, PlanStatus, ReasonCode
from contracts.models import ApprovalDecision
from db import orders as db_orders
from db.audit import list_events
from execution import pdf as pdf_module
from tests.conftest import NOW
from tests.test_agent_workflow import (
    TOMORROW_6PM_ISO,
    ScriptedLLM,
    _make_quote_dict,
    _stub_logic_evaluator,
)


@pytest.fixture(autouse=True)
def pdf_to_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_module, "OUTPUT_DIR", tmp_path / "outputs")


def _knafeh_delivery_llm():
    return ScriptedLLM(
        lambda text, _sys: _IntakeExtraction(
            items=[_ExtractedItem(product_id="P01", qty=2)],
            area="zarqa",
            deadline_iso=TOMORROW_6PM_ISO,
            fulfillment="delivery",
            fee_cap_jod=2.0,
        )
    )


def test_workflow_halts_at_approval_and_never_executes_without_owner_decision(conn, tmp_path):
    task_posts: list[str] = []

    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json=[_make_quote_dict("Q-A", "Courier A", 1.8)])
        if request.method == "POST" and request.url.path == "/tasks":
            task_posts.append(request.url.path)
            return httpx.Response(201, json={"task_id": "SHOULD-NOT-RUN"})
        return httpx.Response(404)

    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(
        conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=_knafeh_delivery_llm()
    )
    try:
        res = agent.start_order("بدي صينيتين كنافة للزرقا بكرا", thread_id="gate-halt", now=NOW)
        assert res["interrupted"] is True
        assert res["interrupt"]["gate"] == "owner_approval"
        assert db_orders.get_order(conn, res["order_id"])["status"] == OrderStatus.AWAITING_APPROVAL
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0
        assert task_posts == []
        assert not (tmp_path / "outputs").exists()
    finally:
        courier.close()


def test_owner_reject_closes_order_with_zero_reservations_pdf_or_courier_task(conn, tmp_path):
    task_posts: list[str] = []

    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json=[_make_quote_dict("Q-A", "Courier A", 1.8)])
        if request.method == "POST":
            task_posts.append(request.url.path)
        return httpx.Response(404)

    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(
        conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=_knafeh_delivery_llm()
    )
    try:
        r1 = agent.start_order("بدي صينيتين كنافة للزرقا بكرا", thread_id="gate-reject", now=NOW)
        r2 = agent.resume_owner_decision(
            "gate-reject",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=1,
                plan_hash=r1["plan_hash"],
                decision=Decision.REJECT,
                note="kitchen busy",
            ),
            now=NOW,
        )
        assert r2["interrupted"] is False
        assert r2["outcome"] == OrderStatus.REJECTED
        assert db_orders.get_order(conn, r1["order_id"])["status"] == OrderStatus.REJECTED
        assert db_orders.get_plan(conn, r1["order_id"], version=1)[1] == PlanStatus.REJECTED
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0
        assert task_posts == []
        assert not (tmp_path / "outputs").exists()
    finally:
        courier.close()


def test_tampered_plan_hash_at_approval_is_refused_and_audited(conn):
    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json=[_make_quote_dict("Q-A", "Courier A", 1.8)])
        return httpx.Response(404)

    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(
        conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=_knafeh_delivery_llm()
    )
    try:
        r1 = agent.start_order("بدي صينيتين كنافة للزرقا بكرا", thread_id="gate-tamper", now=NOW)

        # Tampered hash must be refused and audited, with zero commit
        r2 = agent.resume_owner_decision(
            "gate-tamper",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=1,
                plan_hash="0" * 64,
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r2["interrupted"] is False
        assert r2["outcome"] == "approval_refused"
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0
        actions = [e["action"] for e in list_events(conn, r1["order_id"])]
        assert "decision_refused_hash_mismatch" in actions
    finally:
        courier.close()


def test_owner_edit_supersedes_v1_and_requires_fresh_approval_on_v2_hash(conn):
    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json=[_make_quote_dict("Q-A", "Courier A", 1.8)])
        return httpx.Response(404)

    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(
        conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=_knafeh_delivery_llm()
    )
    try:
        r1 = agent.start_order("بدي صينيتين كنافة للزرقا بكرا", thread_id="gate-edit", now=NOW)
        v1_hash = r1["plan_hash"]

        # Owner requests edit -> switch to pickup -> supersedes v1 and pauses at approval for v2
        r2 = agent.resume_owner_decision(
            "gate-edit",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=1,
                plan_hash=v1_hash,
                decision=Decision.EDIT,
                note="switch to pickup",
            ),
            overrides={"fulfillment": "pickup"},
            now=NOW,
        )
        assert r2["interrupted"] is True
        assert r2["interrupt"]["gate"] == "owner_approval"
        assert r2["plan_version"] == 2
        assert r2["plan_hash"] != v1_hash
        assert db_orders.get_plan(conn, r1["order_id"], version=1)[1] == PlanStatus.SUPERSEDED
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0

        # Approve v2 with v2's hash -> commits cleanly
        r3 = agent.resume_owner_decision(
            "gate-edit",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=2,
                plan_hash=r2["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r3["outcome"] == "committed"
        assert Path(r3["commit_result"]["pdf_path"]).exists()
    finally:
        courier.close()


def test_stock_drift_after_approval_blocks_commit_and_marks_plan_stale(conn):
    agent = OrderPilotAgent(
        conn=conn,
        logic=_stub_logic_evaluator,
        llm=ScriptedLLM(
            lambda text, _sys: _IntakeExtraction(
                items=[_ExtractedItem(product_id="P01", qty=2)],
                deadline_iso=TOMORROW_6PM_ISO,
                fulfillment="pickup",
            )
        ),
    )
    r1 = agent.start_order("بدي صينيتين كنافة بكرا استلام", thread_id="gate-stock-drift", now=NOW)
    assert r1["plan_version"] == 1

    # Another order consumes all available Nabulsi cheese before owner clicks Approve
    conn.execute("UPDATE stock SET reserved = on_hand WHERE ingredient_id = 'I05'")

    r2 = agent.resume_owner_decision(
        "gate-stock-drift",
        ApprovalDecision(
            order_id=r1["order_id"],
            plan_version=1,
            plan_hash=r1["plan_hash"],
            decision=Decision.APPROVE,
        ),
        now=NOW,
    )
    assert db_orders.get_plan(conn, r1["order_id"], version=1)[1] == PlanStatus.STALE
    assert str(ReasonCode.STOCK_SHORTAGE) in r2["reason_codes"]
    assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0
    assert r2["outcome"] != "committed"


def test_deterministic_now_flows_to_intake_tools_and_post_approval_expiry(conn):
    seen_now_params: list[tuple[str, str | None]] = []

    def transport(request: httpx.Request) -> httpx.Response:
        seen_now_params.append((request.url.path, request.url.params.get("now")))
        # Quote expires at 08:30 on day 0
        q_expiring = _make_quote_dict(
            "Q-EXP", "Courier A", 1.8, expires_at="2026-12-10T08:30:00"
        )
        if request.url.path == "/quotes":
            return httpx.Response(200, json=[q_expiring])
        if request.url.path == "/quotes/Q-EXP":
            return httpx.Response(200, json=q_expiring)
        return httpx.Response(404)

    llm = _knafeh_delivery_llm()
    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=llm)
    try:
        # Start at frozen 08:00 -> quote expiring 08:30 is valid
        r1 = agent.start_order("بدي صينيتين كنافة للزرقا بكرا", thread_id="gate-now", now=NOW)
        assert r1["interrupted"] is True
        assert "2026-12-10T08:00" in llm.intake_prompts[0]
        assert ("/quotes", "2026-12-10T08:00") in seen_now_params

        # Advance frozen clock to 09:00 on approval -> revalidate detects expires_at <= now -> STALE!
        later = datetime(2026, 12, 10, 9, 0)
        r2 = agent.resume_owner_decision(
            "gate-now",
            ApprovalDecision(
                order_id=r1["order_id"],
                plan_version=1,
                plan_hash=r1["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=later,
        )
        assert ("/quotes/Q-EXP", "2026-12-10T09:00") in seen_now_params
        assert db_orders.get_plan(conn, r1["order_id"], version=1)[1] == PlanStatus.STALE
        assert str(ReasonCode.QUOTE_EXPIRED) in r2["reason_codes"]
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0
    finally:
        courier.close()


def test_commit_node_refuses_direct_call_without_approval_and_revalidation(conn):
    cfg = {"configurable": {"thread_id": "direct", "deps": AgentDeps(conn=conn, now=NOW)}}
    out = commit_node(
        {
            "order_id": "ORD-000001",
            "plan_version": 1,
            "plan_hash": "a" * 64,
            "now_iso": format_now(NOW),
            "revalidation_ok": False,
            "approval_decision": None,
            "agent_steps": [],
        },
        config=cfg,
    )
    assert out["outcome"] == "approval_refused"
    assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0


def test_malformed_decision_schema_returns_approval_refused_without_raising(conn):
    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json=[_make_quote_dict("Q-A", "Courier A", 1.8)])
        return httpx.Response(404)

    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(
        conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=_knafeh_delivery_llm()
    )
    try:
        r1 = agent.start_order("بدي صينيتين كنافة للزرقا بكرا", thread_id="gate-bad-schema", now=NOW)
        r2 = agent.resume_owner_decision(
            "gate-bad-schema",
            {
                "order_id": r1["order_id"],
                "plan_version": 1,
                "plan_hash": r1["plan_hash"],
                "decision": "auto_commit",
            },
            now=NOW,
        )
        assert r2["interrupted"] is False
        assert r2["outcome"] == "approval_refused"
        assert "Invalid approval decision" in (r2["error_message"] or "")
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0
    finally:
        courier.close()


@pytest.mark.parametrize(
    ("bad_order_id", "bad_version"),
    [
        ("ORD-999999", 1),
        (None, 99),
    ],
)
def test_mismatched_order_id_or_plan_version_is_refused(conn, bad_order_id, bad_version):
    def transport(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json=[_make_quote_dict("Q-A", "Courier A", 1.8)])
        return httpx.Response(404)

    courier = HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))
    agent = OrderPilotAgent(
        conn=conn, courier_client=courier, logic=_stub_logic_evaluator, llm=_knafeh_delivery_llm()
    )
    try:
        tid = f"gate-mismatch-{bad_order_id}-{bad_version}"
        r1 = agent.start_order("بدي صينيتين كنافة للزرقا بكرا", thread_id=tid, now=NOW)
        r2 = agent.resume_owner_decision(
            tid,
            ApprovalDecision(
                order_id=bad_order_id or r1["order_id"],
                plan_version=bad_version,
                plan_hash=r1["plan_hash"],
                decision=Decision.APPROVE,
            ),
            now=NOW,
        )
        assert r2["interrupted"] is False
        assert r2["outcome"] == "approval_refused"
        assert "does not match awaiting plan" in (r2["error_message"] or "")
        assert db_orders.get_plan(conn, r1["order_id"], version=1)[1] == PlanStatus.PROPOSED
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0
    finally:
        courier.close()
