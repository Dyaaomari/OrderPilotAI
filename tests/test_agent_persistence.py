"""Paused approvals survive a restart, and a late approval cannot use an expired quote."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest

from agent import OrderPilotAgent, sqlite_checkpointer
from agent.courier_client import HttpCourierClient
from contracts.constants import Decision
from contracts.models import ApprovalDecision
from execution import pdf as pdf_module
from tests.conftest import NOW
from tests.test_agent_approval_gate import _knafeh_delivery_llm
from tests.test_agent_workflow import _make_quote_dict, _stub_logic_evaluator


@pytest.fixture(autouse=True)
def pdf_to_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_module, "OUTPUT_DIR", tmp_path / "outputs")


def _courier(expires_at: str = "2026-12-11T18:00:00") -> HttpCourierClient:
    quote = _make_quote_dict("Q-A", "Courier A", 1.8, expires_at=expires_at)

    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/quotes":
            return httpx.Response(200, json=[quote])
        if request.url.path.startswith("/quotes/"):
            return httpx.Response(200, json=quote)
        return httpx.Response(201, json={"task_id": "T-1"})

    return HttpCourierClient(base_url="http://courier.test", transport=httpx.MockTransport(transport))


def _agent(conn, path, courier: HttpCourierClient | None = None) -> OrderPilotAgent:
    return OrderPilotAgent(
        conn=conn,
        courier_client=courier or _courier(),
        logic=_stub_logic_evaluator,
        llm=_knafeh_delivery_llm(),
        checkpointer=sqlite_checkpointer(path),
    )


def _approve(turn) -> ApprovalDecision:
    gate = turn["interrupt"]
    return ApprovalDecision(
        order_id=gate["order_id"],
        plan_version=gate["plan_version"],
        plan_hash=gate["plan_hash"],
        decision=Decision.APPROVE,
    )


def test_pending_approval_survives_restart_and_commits(conn, tmp_path):
    path = tmp_path / "checkpoints.db"
    first = _agent(conn, path).start_order("كنافة للزرقا", thread_id="t1", now=NOW)

    restarted = _agent(conn, path)
    restored = restarted.load_turn("t1")

    assert restored["interrupt"] == first["interrupt"]
    done = restarted.resume_owner_decision("t1", _approve(restored), now=NOW)
    assert done["commit_result"]["status"] == "committed"


def test_late_approval_with_expired_quote_does_not_commit(conn, tmp_path):
    courier = _courier(expires_at="2026-12-10T09:00:00")
    agent = _agent(conn, tmp_path / "checkpoints.db", courier)
    turn = agent.start_order("كنافة للزرقا", thread_id="t2", now=NOW)

    agent.resume_owner_decision("t2", _approve(turn), now=NOW + timedelta(hours=2))

    assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0


def test_load_turn_unknown_thread_returns_none(conn, tmp_path):
    assert _agent(conn, tmp_path / "checkpoints.db").load_turn("nope") is None
