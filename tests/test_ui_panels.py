"""The owner's "waiting for approval" list, against the real SQLite checkpointer."""

from __future__ import annotations

from agent import OrderPilotAgent, sqlite_checkpointer
from agent.nodes import _ExtractedItem, _IntakeExtraction
from tests.conftest import NOW
from tests.test_agent_workflow import (
    TOMORROW_6PM_ISO,
    ScriptedLLM,
    _stub_logic_evaluator,
)
from ui.panels import pending_approvals


def test_lists_every_paused_order_newest_first(conn, tmp_path):
    llm = ScriptedLLM(lambda _text, _sys: _IntakeExtraction(
        items=[_ExtractedItem(product_id="P01", qty=1)],
        deadline_iso=TOMORROW_6PM_ISO,
        fulfillment="pickup",
    ))
    agent = OrderPilotAgent(conn=conn, logic=_stub_logic_evaluator, llm=llm,
                            checkpointer=sqlite_checkpointer(tmp_path / "cp.db"))
    first = agent.start_order("كنافة بكرا ستة استلام", thread_id="t-1", now=NOW)
    second = agent.start_order("كنافة كمان وحدة بكرا ستة استلام", thread_id="t-2", now=NOW)

    pending = pending_approvals(agent, conn)

    assert [p["thread_id"] for p in pending] == ["t-2", "t-1"]
    assert [p["order_id"] for p in pending] == [second["order_id"], first["order_id"]]
