"""Compiled LangGraph workflow and high-level OrderPilotAgent runner (Member 1).

Connects all workflow nodes with explicit human-in-the-loop `interrupt()` gates,
checkpointing via `MemorySaver` (or injected checkpointer), and deterministic `now`
propagation across every start/resume turn.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from agent.courier_client import make_courier_handler
from agent.nodes import (
    approval_node,
    close_or_escalate_node,
    commit_node,
    customer_negotiation_node,
    intake_node,
    planner_node,
    recover_node,
    revalidate_node,
    route_after_approval,
    route_after_commit,
    route_after_customer_negotiation,
    route_after_intake,
    route_after_planner,
    route_after_recover,
    route_after_revalidate,
    route_after_validate,
    tools_node,
    validate_and_propose_node,
)
from agent.state import (
    AgentDeps,
    AgentState,
    CourierClientProtocol,
    format_now,
    parse_now,
    resolve_now,
)
from contracts.models import ApprovalDecision
from db.outbox import process_outbox
from execution.commit import DEFAULT_HANDLERS


def sqlite_checkpointer(path: str | Path) -> SqliteSaver:
    """Durable checkpointer: paused approvals survive an app restart."""
    return SqliteSaver(sqlite3.connect(path, check_same_thread=False))


def build_graph(checkpointer: Any | None = None):
    """Build and compile the OrderPilot AI LangGraph StateGraph.

    Topology guarantees that no path can reach `revalidate` or `commit` without
    first halting at the `approval` node's LangGraph `interrupt()`.
    """
    builder = StateGraph(AgentState)

    builder.add_node("intake", intake_node)
    builder.add_node("planner", planner_node)
    builder.add_node("tools", tools_node)
    builder.add_node("validate_and_propose", validate_and_propose_node)
    builder.add_node("customer_negotiation", customer_negotiation_node)
    builder.add_node("approval", approval_node)
    builder.add_node("revalidate", revalidate_node)
    builder.add_node("commit", commit_node)
    builder.add_node("recover", recover_node)
    builder.add_node("close_or_escalate", close_or_escalate_node)

    builder.add_edge(START, "intake")
    builder.add_conditional_edges(
        "intake",
        route_after_intake,
        {
            "planner": "planner",
            "customer_negotiation": "customer_negotiation",
            "close_or_escalate": "close_or_escalate",
            "end": END,
        },
    )
    builder.add_conditional_edges(
        "planner",
        route_after_planner,
        {
            "tools": "tools",
            "validate_and_propose": "validate_and_propose",
            "end": END,
        },
    )
    builder.add_edge("tools", "planner")
    builder.add_conditional_edges(
        "validate_and_propose",
        route_after_validate,
        {
            "approval": "approval",
            "customer_negotiation": "customer_negotiation",
            "close_or_escalate": "close_or_escalate",
            "end": END,
        },
    )
    builder.add_conditional_edges(
        "customer_negotiation",
        route_after_customer_negotiation,
        {
            "intake": "intake",
            "planner": "planner",
            "close_or_escalate": "close_or_escalate",
        },
    )
    builder.add_conditional_edges(
        "approval",
        route_after_approval,
        {
            "revalidate": "revalidate",
            "planner": "planner",
            "intake": "intake",
            "end": END,
        },
    )
    builder.add_conditional_edges(
        "revalidate",
        route_after_revalidate,
        {
            "commit": "commit",
            "recover": "recover",
        },
    )
    builder.add_conditional_edges(
        "commit",
        route_after_commit,
        {
            "recover": "recover",
            "end": END,
        },
    )
    builder.add_conditional_edges(
        "recover",
        route_after_recover,
        {
            "planner": "planner",
            "close_or_escalate": "close_or_escalate",
        },
    )
    builder.add_edge("close_or_escalate", END)

    return builder.compile(checkpointer=checkpointer or MemorySaver())


class OrderPilotAgent:
    """High-level orchestration runner for Streamlit UI (Member 4) and eval harness.

    Dependencies (`conn`, `courier_client`, `logic`, `llm`) are injected cleanly via
    `AgentDeps` inside `RunnableConfig['configurable']['deps']` and never stored in
    checkpointed state.
    """

    def __init__(
        self,
        *,
        conn: sqlite3.Connection,
        courier_client: CourierClientProtocol | None = None,
        logic: Any = None,
        llm: Any = None,
        checkpointer: Any | None = None,
    ) -> None:
        self.conn = conn
        self.courier_client = courier_client
        self.logic = logic
        self.llm = llm
        self.checkpointer = checkpointer or MemorySaver()
        self.graph = build_graph(checkpointer=self.checkpointer)

    def _config(self, thread_id: str, now: datetime) -> dict[str, Any]:
        deps = AgentDeps(
            conn=self.conn,
            courier_client=self.courier_client,
            logic=self.logic,
            llm=self.llm,
            now=now,
        )
        return {"configurable": {"thread_id": thread_id, "deps": deps}}

    def _resolve_resume_now(self, thread_id: str, now: datetime | None) -> datetime:
        if now is not None:
            return resolve_now(now)
        saved = self.get_state(thread_id)
        if saved.get("now_iso"):
            return parse_now(saved["now_iso"])
        return resolve_now(None)

    def start_order(
        self,
        raw_text: str,
        *,
        thread_id: str,
        now: datetime | None = None,
        idempotency_key: str | None = None,
        customer_ref: str = "C-0001",
    ) -> dict[str, Any]:
        """Start a new order conversation thread with an explicit or local `now` clock."""
        effective_now = resolve_now(now)
        initial_state: AgentState = {
            "raw_text": raw_text,
            "customer_ref": customer_ref,
            "idempotency_key": idempotency_key,
            "now_iso": format_now(effective_now),
            "messages": [],
            "agent_steps": [],
            "quotes": [],
            "excluded_couriers": [],
            "reason_codes": [],
            "pending_alternatives": [],
            "recovery_attempts": 0,
            "is_duplicate": False,
            "revalidation_ok": False,
            "revalidation_reasons": [],
        }
        raw = self.graph.invoke(initial_state, config=self._config(thread_id, effective_now))
        return _format_turn_result(thread_id, raw)

    def resume_customer_reply(
        self,
        thread_id: str,
        text: str = "",
        *,
        action: str = "reply",
        alternative: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Resume a thread paused at `customer_negotiation` (`clarify` or `customer_acceptance`)."""
        effective_now = self._resolve_resume_now(thread_id, now)
        payload: dict[str, Any] = {
            "action": action,
            "text": text,
            "now_iso": format_now(effective_now),
        }
        if alternative is not None:
            payload["alternative"] = alternative
        raw = self.graph.invoke(Command(resume=payload), config=self._config(thread_id, effective_now))
        return _format_turn_result(thread_id, raw)

    def resume_owner_decision(
        self,
        thread_id: str,
        decision: ApprovalDecision | dict[str, Any],
        *,
        overrides: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Resume a thread paused at `approval` with an explicit owner decision."""
        effective_now = self._resolve_resume_now(thread_id, now)
        decision_dict = (
            decision.model_dump(mode="json")
            if isinstance(decision, ApprovalDecision)
            else dict(decision)
        )
        payload: dict[str, Any] = {
            "decision_model": decision_dict,
            "overrides": overrides,
            "now_iso": format_now(effective_now),
        }
        raw = self.graph.invoke(Command(resume=payload), config=self._config(thread_id, effective_now))
        return _format_turn_result(thread_id, raw)

    def amend_before_approval(
        self,
        thread_id: str,
        text: str,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Submit a pre-approval customer amendment while a plan is awaiting owner approval."""
        effective_now = self._resolve_resume_now(thread_id, now)
        payload = {
            "action": "customer_amend",
            "text": text,
            "now_iso": format_now(effective_now),
        }
        raw = self.graph.invoke(Command(resume=payload), config=self._config(thread_id, effective_now))
        return _format_turn_result(thread_id, raw)

    def retry_pending_outbox(self, order_id: str | None = None) -> list[dict[str, Any]]:
        """Retry pending durable outbox tasks (PDF / courier task) without duplicates."""
        handlers = dict(DEFAULT_HANDLERS)
        if self.courier_client is not None:
            handlers["courier_task"] = make_courier_handler(self.courier_client)
        return process_outbox(self.conn, handlers, order_id=order_id)

    def load_turn(self, thread_id: str) -> dict[str, Any] | None:
        """Rebuild the latest turn result of a checkpointed thread (None if unknown)."""
        snapshot = self.graph.get_state({"configurable": {"thread_id": thread_id}})
        if not snapshot.values:
            return None
        interrupts = [i for task in snapshot.tasks for i in task.interrupts]
        return _format_turn_result(thread_id, {**snapshot.values, "__interrupt__": interrupts})

    def get_state(self, thread_id: str) -> dict[str, Any]:
        """Inspect the latest checkpointed state values for a thread."""
        snapshot = self.graph.get_state({"configurable": {"thread_id": thread_id}})
        return dict(snapshot.values) if snapshot and snapshot.values else {}


def _format_turn_result(thread_id: str, raw: dict[str, Any]) -> dict[str, Any]:
    interrupts = raw.get("__interrupt__") or []
    first_interrupt = interrupts[0].value if interrupts else None
    return {
        "thread_id": thread_id,
        "interrupted": bool(interrupts),
        "interrupt": first_interrupt,
        "outcome": raw.get("outcome"),
        "order_id": raw.get("order_id"),
        "plan_version": raw.get("plan_version"),
        "plan_hash": raw.get("plan_hash"),
        "proposed_plan": raw.get("proposed_plan"),
        "commit_result": raw.get("commit_result"),
        "reason_codes": list(raw.get("reason_codes") or []),
        "agent_steps": list(raw.get("agent_steps") or []),
        "error_message": raw.get("error_message"),
        "state": raw,
    }
