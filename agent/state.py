"""LangGraph state schema, deterministic clock helpers, and runtime dependencies.

Important design boundary:
- `AgentState` contains ONLY JSON/checkpoint-serializable values so LangGraph can
  checkpoint cleanly across `interrupt()` gates (customer clarification/acceptance
  and owner approval).
- Non-serializable runtime objects (`sqlite3.Connection`, HTTP courier client,
  logic adapter, LLM instance) live in `AgentDeps` and are passed via
  `RunnableConfig["configurable"]["deps"]`.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Protocol, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages

from contracts.models import Quote


# ------------------------------------------------------------ deterministic now

def resolve_now(now: datetime | None = None) -> datetime:
    """Return a naive local Jordan datetime.

    In evaluation, callers MUST pass the frozen clock explicitly (e.g. day 0 at 08:00).
    In interactive mode, wall-clock local time is captured once per turn and stripped
    of tzinfo to match `contracts/models.py` conventions.
    """
    dt = now if now is not None else datetime.now()
    if dt.tzinfo is not None:
        dt = dt.replace(tzinfo=None)
    return dt.replace(second=0, microsecond=0) if now is None else dt


def format_now(now: datetime) -> str:
    """Format a naive datetime into canonical ISO string for state/config transport."""
    dt = now.replace(tzinfo=None) if now.tzinfo is not None else now
    return dt.isoformat(timespec="minutes")


def parse_now(now_iso: str | None) -> datetime:
    """Parse `now_iso` from state back into a naive datetime."""
    if not now_iso:
        return resolve_now(None)
    dt = datetime.fromisoformat(now_iso)
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


# ------------------------------------------------------------ trace helpers

class AgentStep(TypedDict, total=False):
    """One visible step recorded for the UI's 'Agent Plan / Trace' panel."""
    node: str
    action: str
    rationale: str
    inputs: dict[str, Any]
    summary: str
    ok: bool


def make_step(
    node: str,
    action: str,
    rationale: str = "",
    *,
    inputs: dict[str, Any] | None = None,
    summary: str = "",
    ok: bool = True,
) -> AgentStep:
    return AgentStep(
        node=node,
        action=action,
        rationale=rationale,
        inputs=inputs or {},
        summary=summary,
        ok=ok,
    )


# ------------------------------------------------------------ runtime deps

class CourierClientProtocol(Protocol):
    """Minimal courier sandbox interface used by the agent (see docs/AGENT_LOGISTICS_CONTRACT.md)."""

    def get_quotes(
        self,
        area: str,
        ready_at: datetime,
        *,
        food: bool = True,
        food_type: str | None = None,
        now: datetime | None = None,
    ) -> list[Quote]:
        ...

    def refresh_quote(
        self,
        quote_id: str,
        *,
        now: datetime | None = None,
    ) -> Quote:
        ...

    def create_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        ...


@dataclass
class AgentDeps:
    """Non-serializable dependencies injected via `config['configurable']['deps']`."""

    conn: sqlite3.Connection
    courier_client: CourierClientProtocol | None = None
    logic: Any = None
    llm: Any = None
    now: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def current_now(self, state_now_iso: str | None = None) -> datetime:
        """Resolve the active deterministic clock: state `now_iso` > deps `now` > local now."""
        if state_now_iso:
            return parse_now(state_now_iso)
        return resolve_now(self.now)


def get_deps(config: dict[str, Any] | None) -> AgentDeps:
    """Extract `AgentDeps` from a LangGraph `RunnableConfig`."""
    configurable = (config or {}).get("configurable", {})
    deps = configurable.get("deps")
    if not isinstance(deps, AgentDeps):
        raise RuntimeError(
            "AgentDeps missing from RunnableConfig['configurable']['deps']. "
            "Pass config={'configurable': {'thread_id': ..., 'deps': AgentDeps(conn=...)}}."
        )
    return deps


# ------------------------------------------------------------ LangGraph state

class AgentState(TypedDict, total=False):
    """Checkpoint-serializable state for the OrderPilot AI LangGraph workflow."""

    # Turn input & deterministic clock
    raw_text: str
    customer_ref: str
    idempotency_key: str | None
    now_iso: str

    # Conversation & UI trace
    messages: Annotated[list[AnyMessage], add_messages]
    agent_steps: list[AgentStep]

    # Order intake & persistence
    order_id: str | None
    is_duplicate: bool
    order_request: dict[str, Any] | None        # contracts.models.OrderRequest dump

    # Tool observations & deterministic validation
    resource_check: dict[str, Any] | None       # contracts.models.ResourceCheck dump
    quotes: list[dict[str, Any]]                # list of contracts.models.Quote dumps
    excluded_couriers: list[str]
    validation_result: dict[str, Any] | None    # contracts.models.ValidationResult dump
    reason_codes: list[str]                     # contracts.constants.ReasonCode values

    # Proposed plan & approval gate
    plan_id: int | None
    plan_version: int | None
    plan_hash: str | None
    proposed_plan: dict[str, Any] | None        # contracts.models.Plan dump
    approval_decision: dict[str, Any] | None    # contracts.models.ApprovalDecision dump

    # Clarification / customer acceptance / recovery
    pending_prompt_ar: str
    pending_alternatives: list[dict[str, Any]]  # list of contracts.models.Alternative dumps
    recovery_attempts: int
    revalidation_ok: bool
    revalidation_reasons: list[str]

    # Execution result & terminal status
    commit_result: dict[str, Any] | None        # contracts.models.CommitResult dump
    outcome: str
    error_message: str | None
