"""LangGraph workflow nodes and conditional routers for OrderPilot AI (Member 1).

Orchestration responsibilities only:
- Intake parsing (Jordanian Arabic / Arabizi / English) + deterministic DB grounding.
- Dynamic read-only planner + tool execution loop (skips courier for pickup).
- Deterministic validation delegated via Dependency Injection (`AgentDeps.logic`) —
  zero pricing/validation/ranking/alternatives business logic is duplicated here.
- Hard human-in-the-loop `interrupt()` gates for customer clarification/acceptance
  and owner approval bound to exact `(order_id, plan_version, plan_hash)`.
- Post-approval live revalidation (`GET /quotes/{id}` + live DB resource check)
  followed by Member 2's atomic `execute_approved_plan` commit pipeline.
- Bounded recovery loop forcing a new plan version and fresh owner approval on drift.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt
from pydantic import BaseModel, Field, ValidationError

from agent.courier_client import CourierAPIError, make_courier_handler
from agent.llm import LLMError, invoke_with_retry
from agent.prompts import (
    build_clarification_message,
    build_intake_system_prompt,
    build_planner_system_prompt,
    dump_state_summary_for_planner,
    format_plan_summary_ar,
)
from agent.state import AgentDeps, AgentState, AgentStep, get_deps, make_step
from agent.tools import READ_ONLY_PLANNER_TOOLS
from contracts.constants import AREAS, Decision, Fulfillment, OrderStatus, ReasonCode
from contracts.models import (
    Alternative,
    ApprovalDecision,
    OrderItem,
    OrderRequest,
    Plan,
    Quote,
    ResourceCheck,
    SlotOption,
    ValidationResult,
    money,
)
from db import orders as db_orders
from db import repository as repo
from db.audit import log_event
from execution.commit import execute_approved_plan

MAX_PLANNER_STEPS = 4
MAX_RECOVERY_ATTEMPTS = 3

_TOOL_MAP = {t.name: t for t in READ_ONLY_PLANNER_TOOLS}


# ------------------------------------------------------------ internal intake schema

class _ExtractedItem(BaseModel):
    product_id: str | None = None
    raw_name: str | None = None
    qty: int | None = None


class _IntakeExtraction(BaseModel):
    """Internal LLM output schema for intake (allows qty=None without modifying contracts/models.py)."""

    intent: Literal["new_order", "clarify_answer", "accept_alternative", "amend", "decline"] = "new_order"
    items: list[_ExtractedItem] = Field(default_factory=list)
    area: str | None = None
    raw_area: str | None = None
    deadline_iso: str | None = None
    fulfillment: Literal["delivery", "pickup"] | None = None
    fee_cap_jod: float | None = None
    budget_jod: float | None = None
    unknown_product: bool = False
    unknown_area: bool = False
    missing_fields: list[str] = Field(default_factory=list)
    notes: str = ""


# ------------------------------------------------------------ small helpers

def _append_step(state: AgentState, step: AgentStep) -> list[AgentStep]:
    return [*(state.get("agent_steps") or []), step]


def _merge_unique(existing: list[str] | None, additions: list[str]) -> list[str]:
    result = list(existing or [])
    for item in additions:
        s = str(item)
        if s and s not in result:
            result.append(s)
    return result


def _parse_naive_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def _planner_steps_in_current_cycle(steps: list[AgentStep] | None) -> int:
    count = 0
    for step in reversed(steps or []):
        node = step.get("node")
        if node in ("intake", "recover", "approval", "customer_negotiation"):
            break
        if node == "planner":
            count += 1
    return count


def _quotes_attempted_in_current_cycle(steps: list[AgentStep] | None) -> bool:
    for step in reversed(steps or []):
        node = step.get("node")
        if node in ("intake", "recover", "approval", "customer_negotiation"):
            break
        if node == "tools" and step.get("action") == "fetch_courier_quotes":
            return True
    return False


def _current_cycle_planner_messages(
    messages: list[AnyMessage] | None,
    cycle_steps: int,
    *,
    max_messages: int = 8,
) -> list[AnyMessage]:
    """Return only current-cycle planner/tool messages, never starting with an orphaned ToolMessage."""
    if cycle_steps <= 0 or not messages:
        return []
    relevant = [m for m in messages if isinstance(m, (AIMessage, ToolMessage))]
    if not relevant:
        return []

    # Locate the start of the last `cycle_steps` AIMessage turns in this cycle.
    ai_seen = 0
    start_idx = len(relevant)
    for idx in range(len(relevant) - 1, -1, -1):
        if isinstance(relevant[idx], AIMessage):
            ai_seen += 1
            start_idx = idx
            if ai_seen >= cycle_steps:
                break

    window = relevant[start_idx:]
    if len(window) > max_messages:
        window = window[-max_messages:]
    # Gemini rejects function responses that are not preceded by an AIMessage tool call.
    while window and isinstance(window[0], ToolMessage):
        window = window[1:]
    return window


def _invoke_injected_logic(
    deps: AgentDeps,
    *,
    order_request: OrderRequest,
    resource_check: ResourceCheck,
    quotes: list[Quote],
    excluded_couriers: list[str],
    now: datetime,
) -> dict[str, Any]:
    """Call Member 3's injected logic layer without duplicating any business rules."""
    logic = deps.logic
    if logic is None:
        raise RuntimeError(
            "Business logic evaluator is not configured on AgentDeps.logic (Member 3 dependency)."
        )
    kwargs = {
        "conn": deps.conn,
        "order_request": order_request,
        "resource_check": resource_check,
        "quotes": quotes,
        "excluded_couriers": excluded_couriers,
        "now": now,
    }
    if callable(logic):
        raw = logic(**kwargs)
    elif hasattr(logic, "evaluate") and callable(logic.evaluate):
        raw = logic.evaluate(**kwargs)
    else:
        raise RuntimeError(
            "AgentDeps.logic must be a callable or expose an `.evaluate(...)` method."
        )
    if not isinstance(raw, dict):
        raise RuntimeError("Injected logic evaluator must return a dict containing 'validation'.")
    return raw


def _build_alternatives_prompt_ar(alternatives: list[Alternative]) -> str:
    if not alternatives:
        return "نعتذر، لا يمكن تنفيذ الطلب بالشروط الحالية ولا توجد بدائل متاحة."
    lines = ["لا يمكن تنفيذ الطلب بالشروط الحالية. البدائل المتاحة (تتطلب موافقتك):"]
    for idx, alt in enumerate(alternatives, 1):
        lines.append(f"{idx}. {alt.description_ar}")
    lines.append("هل يناسبك أحد هذه البدائل أم نلغي الطلب؟")
    return "\n".join(lines)


# ------------------------------------------------------------ Node 1: intake

def intake_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Parse Jordanian Arabic / Arabizi / English message into a DB-grounded OrderRequest."""
    deps = get_deps(config)
    now = deps.current_now(state.get("now_iso"))
    raw_text = (state.get("raw_text") or "").strip()
    customer_ref = state.get("customer_ref") or "C-0001"
    existing_order_id = state.get("order_id")
    prior_req_dict = state.get("order_request")

    if not raw_text:
        return {
            "outcome": "clarify",
            "pending_prompt_ar": build_clarification_message(["items", "deadline", "area"]),
            "reason_codes": _merge_unique(state.get("reason_codes"), [str(ReasonCode.NEEDS_CLARIFICATION)]),
            "agent_steps": _append_step(
                state,
                make_step("intake", "empty_input", "Customer message was empty.", ok=False),
            ),
        }

    if deps.llm is None:
        return {
            "outcome": "error",
            "error_message": "LLM is not configured on AgentDeps.llm.",
            "agent_steps": _append_step(
                state,
                make_step("intake", "missing_llm", "No LLM configured for intake.", ok=False),
            ),
        }

    system_prompt = build_intake_system_prompt(deps.conn, now)
    context_note = ""
    if prior_req_dict:
        context_note = (
            "\n\nExisting order context (customer is replying to clarify, accept an alternative, "
            "amend, or decline):\n"
            + json.dumps(prior_req_dict, ensure_ascii=False)
        )
    pending_alts = state.get("pending_alternatives") or []
    if pending_alts:
        context_note += "\n\nPending alternatives offered to customer:\n" + json.dumps(
            pending_alts, ensure_ascii=False
        )

    messages = [
        SystemMessage(content=system_prompt + context_note),
        HumanMessage(content=raw_text),
    ]

    try:
        structured = deps.llm.with_structured_output(_IntakeExtraction)
        extracted = invoke_with_retry(lambda: structured.invoke(messages))
        if not isinstance(extracted, _IntakeExtraction):
            extracted = _IntakeExtraction.model_validate(extracted)
    except (LLMError, Exception) as exc:
        return {
            "outcome": "error",
            "error_message": f"Intake extraction failed: {exc}",
            "agent_steps": _append_step(
                state,
                make_step("intake", "extract_failed", summary=str(exc), ok=False),
            ),
        }

    # Customer explicitly declined during negotiation / clarification
    if extracted.intent == "decline":
        return {
            "outcome": "no_commit",
            "pending_prompt_ar": "تم إلغاء الطلب بناءً على رغبتك. أهلاً بك في أي وقت.",
            "agent_steps": _append_step(
                state,
                make_step("intake", "customer_declined", "Customer declined to proceed.", ok=True),
            ),
        }

    prior_req = OrderRequest.model_validate(prior_req_dict) if prior_req_dict else None
    new_reasons: list[str] = []
    missing: list[str] = list(extracted.missing_fields)

    # 1. Fulfillment
    if extracted.fulfillment is not None:
        fulfillment = Fulfillment(extracted.fulfillment)
    elif prior_req is not None:
        fulfillment = prior_req.fulfillment
    else:
        fulfillment = Fulfillment.DELIVERY

    # 2. Items — deterministically verified against SQLite catalog
    valid_items: list[OrderItem] = []
    unknown_product = extracted.unknown_product

    if extracted.items:
        for item in extracted.items:
            pid = item.product_id
            if pid and repo.get_product(deps.conn, pid) is None:
                pid = None
            if pid is None and item.raw_name:
                pid = repo.find_product(deps.conn, item.raw_name)
            if pid is None:
                unknown_product = True
                if "product" not in missing:
                    missing.append("product")
                continue
            if item.qty is None or item.qty <= 0:
                if "qty" not in missing:
                    missing.append("qty")
                continue
            valid_items.append(OrderItem(product_id=pid, qty=item.qty))
    elif prior_req is not None and not unknown_product:
        valid_items = list(prior_req.items)

    if unknown_product:
        new_reasons.append(str(ReasonCode.UNKNOWN_PRODUCT))
        if "product" not in missing:
            missing.append("product")
    elif not valid_items and "qty" not in missing:
        if "items" not in missing:
            missing.append("items")

    # 3. Area — verified against contracts.constants.AREAS
    area: str | None = None
    if fulfillment == Fulfillment.PICKUP:
        area = None
        missing = [f for f in missing if f != "area"]
    else:
        candidate_area = extracted.area if extracted.area is not None else (prior_req.area if prior_req else None)
        if extracted.unknown_area or (candidate_area is not None and candidate_area not in AREAS):
            area = None
            new_reasons.append(str(ReasonCode.UNKNOWN_AREA))
            if "area" not in missing:
                missing.append("area")
        elif candidate_area is None:
            area = None
            if "area" not in missing:
                missing.append("area")
        else:
            area = candidate_area
            missing = [f for f in missing if f != "area"]

    # 4. Deadline — naive local Jordan datetime
    parsed_deadline = _parse_naive_iso(extracted.deadline_iso)
    deadline = parsed_deadline if parsed_deadline is not None else (prior_req.deadline if prior_req else None)
    if deadline is None:
        if "deadline" not in missing:
            missing.append("deadline")
    else:
        missing = [f for f in missing if f != "deadline"]

    # Remove resolved missing fields
    if valid_items:
        missing = [f for f in missing if f not in ("items", "product")]
        if all(i.qty > 0 for i in valid_items) and not any(
            (it.qty is None or it.qty <= 0) for it in extracted.items
        ):
            missing = [f for f in missing if f != "qty"]

    missing = list(dict.fromkeys(missing))
    if missing and str(ReasonCode.UNKNOWN_PRODUCT) not in new_reasons:
        new_reasons.append(str(ReasonCode.NEEDS_CLARIFICATION))

    # 5. Fee cap & budget
    fee_cap_jod = (
        extracted.fee_cap_jod
        if extracted.fee_cap_jod is not None
        else (prior_req.fee_cap_jod if prior_req else None)
    )
    if fulfillment == Fulfillment.PICKUP:
        fee_cap_jod = None
    budget_jod = (
        extracted.budget_jod
        if extracted.budget_jod is not None
        else (prior_req.budget_jod if prior_req else None)
    )

    req = OrderRequest(
        raw_text=raw_text if prior_req is None else f"{prior_req.raw_text}\n{raw_text}",
        items=valid_items,
        area=area,
        deadline=deadline,
        fulfillment=fulfillment,
        fee_cap_jod=fee_cap_jod,
        budget_jod=budget_jod,
        customer_ref=customer_ref,
        order_id=existing_order_id,
        missing_fields=missing,
    )

    # 6. Persist order in SQLite (with idempotency check for new orders)
    if existing_order_id is None:
        order_id, created = db_orders.create_order(
            deps.conn,
            req,
            idempotency_key=state.get("idempotency_key"),
            actor="agent",
        )
        req = req.model_copy(update={"order_id": order_id})
        if not created:
            ctx = db_orders.get_order_context(deps.conn, order_id)
            latest = ctx.get("latest_plan") or {}
            return {
                "order_id": order_id,
                "is_duplicate": True,
                "order_request": req.model_dump(mode="json"),
                "proposed_plan": latest.get("plan"),
                "plan_id": latest.get("plan_id"),
                "plan_version": (latest.get("plan") or {}).get("version"),
                "plan_hash": (latest.get("plan") or {}).get("plan_hash"),
                "reason_codes": _merge_unique(state.get("reason_codes"), [str(ReasonCode.DUPLICATE)]),
                "outcome": "duplicate",
                "agent_steps": _append_step(
                    state,
                    make_step(
                        "intake",
                        "duplicate_ignored",
                        "Repeated message matched existing idempotency_key.",
                        inputs={"idempotency_key": state.get("idempotency_key")},
                        summary=f"Existing order {order_id} returned without duplication.",
                        ok=True,
                    ),
                ),
            }
    else:
        order_id = existing_order_id
        db_orders.amend_order(deps.conn, order_id, req, actor="agent")

    merged_reasons = _merge_unique(state.get("reason_codes"), new_reasons)

    if req.missing_fields:
        prompt_ar = build_clarification_message(req.missing_fields, unknown_product=unknown_product)
        return {
            "order_id": order_id,
            "is_duplicate": False,
            "order_request": req.model_dump(mode="json"),
            "reason_codes": merged_reasons,
            "pending_prompt_ar": prompt_ar,
            "pending_alternatives": [],
            "outcome": "clarify",
            "agent_steps": _append_step(
                state,
                make_step(
                    "intake",
                    "needs_clarification",
                    "Missing or unrecognized order details; pausing for customer reply.",
                    inputs={"missing_fields": req.missing_fields},
                    summary=prompt_ar,
                    ok=True,
                ),
            ),
        }

    # Complete request -> reset stale observations and enter planner
    return {
        "order_id": order_id,
        "is_duplicate": False,
        "order_request": req.model_dump(mode="json"),
        "resource_check": None,
        "quotes": [],
        "validation_result": None,
        "proposed_plan": None,
        "plan_id": None,
        "plan_version": None,
        "plan_hash": None,
        "approval_decision": None,
        "revalidation_ok": False,
        "revalidation_reasons": [],
        "pending_prompt_ar": "",
        "pending_alternatives": [],
        "reason_codes": merged_reasons,
        "outcome": "planning",
        "agent_steps": _append_step(
            state,
            make_step(
                "intake",
                "order_parsed",
                "Parsed and grounded order request against catalog and areas.",
                inputs={
                    "order_id": order_id,
                    "fulfillment": str(req.fulfillment),
                    "area": req.area,
                    "item_count": len(req.items),
                },
                summary=f"Order {order_id} ready for feasibility planning.",
                ok=True,
            ),
        ),
    }


def route_after_intake(state: AgentState) -> str:
    outcome = state.get("outcome")
    if outcome in ("duplicate", "error"):
        return "end"
    if outcome == "no_commit":
        return "close_or_escalate"
    if outcome == "clarify":
        return "customer_negotiation"
    return "planner"


# ------------------------------------------------------------ Node 2 & 3: planner + tools

def planner_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Dynamic LLM planner choosing which read-only verification tools to call next."""
    deps = get_deps(config)
    now = deps.current_now(state.get("now_iso"))
    cycle_steps = _planner_steps_in_current_cycle(state.get("agent_steps"))

    if cycle_steps >= MAX_PLANNER_STEPS:
        return {
            "agent_steps": _append_step(
                state,
                make_step(
                    "planner",
                    "step_cap_reached",
                    "Maximum planner iterations reached; proceeding to deterministic validation.",
                    ok=True,
                ),
            )
        }

    if deps.llm is None:
        return {
            "outcome": "error",
            "error_message": "LLM is not configured on AgentDeps.llm.",
            "agent_steps": _append_step(
                state,
                make_step("planner", "missing_llm", "No LLM configured for planner.", ok=False),
            ),
        }

    system_msg = SystemMessage(content=build_planner_system_prompt(now))
    state_msg = HumanMessage(
        content="Current workflow state:\n" + dump_state_summary_for_planner(state)
    )
    cycle_history = _current_cycle_planner_messages(state.get("messages"), cycle_steps)
    prompt_messages = [system_msg, state_msg, *cycle_history]

    try:
        bound_llm = deps.llm.bind_tools(READ_ONLY_PLANNER_TOOLS)
        ai_msg = invoke_with_retry(lambda: bound_llm.invoke(prompt_messages))
    except (LLMError, Exception) as exc:
        return {
            "outcome": "error",
            "error_message": f"Planner invocation failed: {exc}",
            "agent_steps": _append_step(
                state,
                make_step("planner", "planner_failed", summary=str(exc), ok=False),
            ),
        }

    tool_calls = getattr(ai_msg, "tool_calls", None) or []
    rationale = ai_msg.content if isinstance(ai_msg.content, str) else ""
    step = make_step(
        "planner",
        "select_tools" if tool_calls else "ready_to_validate",
        rationale or ("Calling tools: " + ", ".join(tc["name"] for tc in tool_calls) if tool_calls else "All required observations gathered."),
        inputs={"tool_calls": [tc["name"] for tc in tool_calls]},
        ok=True,
    )
    return {
        "messages": [ai_msg],
        "agent_steps": _append_step(state, step),
    }


def route_after_planner(state: AgentState) -> str:
    if state.get("outcome") == "error":
        return "end"
    cycle_steps = _planner_steps_in_current_cycle(state.get("agent_steps"))
    if cycle_steps > MAX_PLANNER_STEPS:
        return "validate_and_propose"
    messages = state.get("messages") or []
    if messages and isinstance(messages[-1], AIMessage) and getattr(messages[-1], "tool_calls", None):
        return "tools"
    return "validate_and_propose"


def tools_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Execute read-only tools requested by the planner with injected AgentDeps and frozen now."""
    messages = state.get("messages") or []
    last = messages[-1] if messages else None
    tool_calls = getattr(last, "tool_calls", None) or []

    req_dict = state.get("order_request") or {}
    is_pickup = req_dict.get("fulfillment") == Fulfillment.PICKUP

    new_messages: list[ToolMessage] = []
    steps = list(state.get("agent_steps") or [])
    resource_check = state.get("resource_check")
    quotes = list(state.get("quotes") or [])
    reason_codes = list(state.get("reason_codes") or [])

    for call in tool_calls:
        name = call.get("name", "")
        args = call.get("args") or {}
        call_id = call.get("id") or f"call-{len(steps)}"

        if name not in _TOOL_MAP:
            result: dict[str, Any] = {
                "ok": False,
                "error": f"Tool '{name}' is not in READ_ONLY_PLANNER_TOOLS and was blocked.",
            }
        elif name == "fetch_courier_quotes" and is_pickup:
            result = {
                "ok": True,
                "skipped": True,
                "quotes": [],
                "reason": "Pickup order does not require courier quotes.",
            }
        else:
            tool_obj = _TOOL_MAP[name]
            try:
                result = tool_obj.invoke(args, config=config)
            except Exception as exc:
                result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        # Project structured observations back into AgentState
        if name == "check_resources" and isinstance(result, dict) and "prep_minutes" in result:
            resource_check = result
            reason_codes = _merge_unique(reason_codes, result.get("reason_codes") or [])
        elif name == "fetch_courier_quotes" and isinstance(result, dict):
            if not result.get("skipped"):
                quotes = list(result.get("quotes") or [])
            if result.get("reason_code"):
                reason_codes = _merge_unique(reason_codes, [result["reason_code"]])
            reason_codes = _merge_unique(reason_codes, result.get("reason_codes") or [])
        elif isinstance(result, dict) and result.get("reason_code"):
            reason_codes = _merge_unique(reason_codes, [result["reason_code"]])

        steps.append(
            make_step(
                "tools",
                name,
                inputs=dict(args),
                summary=_summarize_tool_result(name, result),
                ok=bool(result.get("ok", True)) if isinstance(result, dict) else True,
            )
        )
        new_messages.append(
            ToolMessage(
                content=json.dumps(result, ensure_ascii=False, default=str),
                tool_call_id=call_id,
                name=name,
            )
        )

    return {
        "messages": new_messages,
        "resource_check": resource_check,
        "quotes": quotes,
        "reason_codes": reason_codes,
        "agent_steps": steps,
    }


def _summarize_tool_result(name: str, result: Any) -> str:
    if not isinstance(result, dict):
        return str(result)
    if result.get("error"):
        return f"error: {result['error']}"
    if name == "check_resources":
        return (
            f"ok={result.get('ok')}, slots={len(result.get('feasible_slots') or [])}, "
            f"shortages={len(result.get('shortages') or [])}"
        )
    if name == "fetch_courier_quotes":
        if result.get("skipped"):
            return "skipped for pickup"
        return f"quotes={len(result.get('quotes') or [])}, reasons={result.get('reason_codes') or []}"
    return f"ok={result.get('ok')}"


# ------------------------------------------------------------ Node 4: validate_and_propose

def validate_and_propose_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Run deterministic validation via injected Member 3 logic and persist proposed Plan."""
    deps = get_deps(config)
    now = deps.current_now(state.get("now_iso"))
    order_id = state.get("order_id")
    req_dict = state.get("order_request")

    if not order_id or not req_dict:
        return {
            "outcome": "error",
            "error_message": "Cannot validate without order_id and order_request.",
            "agent_steps": _append_step(
                state,
                make_step("validate_and_propose", "missing_order", ok=False),
            ),
        }

    req = OrderRequest.model_validate(req_dict)

    # Kitchen timing is decided here, not by the planner's tool arguments.
    area = req.area if req.fulfillment == Fulfillment.DELIVERY else None
    rc = repo.check_resources(deps.conn, req.items, ready_by=req.deadline, now=now, area=area)
    rc_dict = rc.model_dump(mode="json")

    # Fetch quotes if the planner did not, or asked for a different pickup time
    quotes_raw = list(state.get("quotes") or [])
    if (
        req.fulfillment == Fulfillment.DELIVERY
        and req.area
        and rc.feasible_slots
        and deps.courier_client is not None
        and (
            any(
                Quote.model_validate(q).pickup_at != rc.feasible_slots[0].ready_at
                for q in quotes_raw
            )
            if quotes_raw
            else not _quotes_attempted_in_current_cycle(state.get("agent_steps"))
        )
    ):
        try:
            fetched = deps.courier_client.get_quotes(
                req.area,
                rc.feasible_slots[0].ready_at,
                food=True,
                now=now,
            )
            quotes_raw = [q.model_dump(mode="json") for q in fetched]
        except CourierAPIError as exc:
            return {
                "resource_check": rc_dict,
                "reason_codes": _merge_unique(state.get("reason_codes"), [str(ReasonCode.COURIER_UNAVAILABLE)]),
                "outcome": "escalated",
                "error_message": str(exc),
                "agent_steps": _append_step(
                    state,
                    make_step("validate_and_propose", "courier_fetch_failed", summary=str(exc), ok=False),
                ),
            }

    quotes = [Quote.model_validate(q) for q in quotes_raw]
    excluded = list(state.get("excluded_couriers") or [])

    try:
        logic_out = _invoke_injected_logic(
            deps,
            order_request=req,
            resource_check=rc,
            quotes=quotes,
            excluded_couriers=excluded,
            now=now,
        )
    except Exception as exc:
        return {
            "resource_check": rc_dict,
            "quotes": quotes_raw,
            "outcome": "error",
            "error_message": str(exc),
            "agent_steps": _append_step(
                state,
                make_step("validate_and_propose", "logic_error", summary=str(exc), ok=False),
            ),
        }

    validation = logic_out["validation"]
    if not isinstance(validation, ValidationResult):
        validation = ValidationResult.model_validate(validation)

    merged_reasons = _merge_unique(
        state.get("reason_codes"),
        [str(r) for r in validation.violations],
    )

    if validation.feasible:
        slot = logic_out.get("slot")
        if slot is None:
            return {
                "outcome": "error",
                "error_message": "Logic evaluator returned feasible=True without a selected SlotOption.",
                "agent_steps": _append_step(
                    state,
                    make_step("validate_and_propose", "missing_slot", ok=False),
                ),
            }
        slot_obj = slot if isinstance(slot, SlotOption) else SlotOption.model_validate(slot)
        quote_raw = logic_out.get("quote")
        quote_obj = (
            quote_raw
            if isinstance(quote_raw, Quote)
            else (Quote.model_validate(quote_raw) if quote_raw is not None else None)
        )
        if validation.cost is None:
            return {
                "outcome": "error",
                "error_message": "Logic evaluator returned feasible=True without CostBreakdown.",
                "agent_steps": _append_step(
                    state,
                    make_step("validate_and_propose", "missing_cost", ok=False),
                ),
            }

        delivery_paid_by = logic_out.get("delivery_paid_by", "customer")
        if logic_out.get("price_jod") is not None:
            price_jod = money(float(logic_out["price_jod"]))
        else:
            fee = quote_obj.fee_jod if (quote_obj and delivery_paid_by == "customer") else 0.0
            price_jod = money(validation.cost.revenue + fee)

        delivery_window = logic_out.get("delivery_window")
        version = db_orders.next_plan_version(deps.conn, order_id)
        plan = Plan(
            order_id=order_id,
            version=version,
            items=req.items,
            fulfillment=req.fulfillment,
            area=req.area,
            slot=slot_obj,
            quote=quote_obj,
            delivery_paid_by=delivery_paid_by,
            price_jod=price_jod,
            cost=validation.cost,
            delivery_window=delivery_window,
            alternatives=validation.alternatives,
            reason_codes=[ReasonCode(r) for r in merged_reasons],
        )
        summary_ar = format_plan_summary_ar(plan.model_dump(mode="json"))
        plan = plan.model_copy(update={"explanation_ar": summary_ar})

        plan_id, saved_plan = db_orders.save_plan(deps.conn, plan, actor="agent")
        saved_dump = saved_plan.model_dump(mode="json")
        return {
            "resource_check": rc_dict,
            "quotes": quotes_raw,
            "validation_result": validation.model_dump(mode="json"),
            "reason_codes": merged_reasons,
            "plan_id": plan_id,
            "plan_version": saved_plan.version,
            "plan_hash": saved_plan.plan_hash,
            "proposed_plan": saved_dump,
            "pending_alternatives": [a.model_dump(mode="json") for a in validation.alternatives],
            "outcome": "awaiting_approval",
            "agent_steps": _append_step(
                state,
                make_step(
                    "validate_and_propose",
                    "plan_saved",
                    "Deterministic validation passed; plan saved for owner approval.",
                    inputs={"version": saved_plan.version, "plan_hash": saved_plan.plan_hash[:12]},
                    summary=summary_ar,
                    ok=True,
                ),
            ),
        }

    # Infeasible: check whether customer-acceptable alternatives exist
    customer_alts = [
        alt for alt in validation.alternatives
        if alt.requires_customer_acceptance and alt.kind != "escalate"
    ]
    if customer_alts:
        prompt_ar = _build_alternatives_prompt_ar(customer_alts)
        return {
            "resource_check": rc_dict,
            "quotes": quotes_raw,
            "validation_result": validation.model_dump(mode="json"),
            "reason_codes": merged_reasons,
            "pending_alternatives": [a.model_dump(mode="json") for a in customer_alts],
            "pending_prompt_ar": prompt_ar,
            "outcome": "awaiting_customer",
            "agent_steps": _append_step(
                state,
                make_step(
                    "validate_and_propose",
                    "alternatives_proposed",
                    "Order infeasible under original constraints; asking customer before changing terms.",
                    inputs={"violations": [str(v) for v in validation.violations]},
                    summary=f"{len(customer_alts)} alternative(s) offered to customer.",
                    ok=True,
                ),
            ),
        }

    return {
        "resource_check": rc_dict,
        "quotes": quotes_raw,
        "validation_result": validation.model_dump(mode="json"),
        "reason_codes": merged_reasons,
        "pending_alternatives": [a.model_dump(mode="json") for a in validation.alternatives],
        "outcome": "escalated",
        "agent_steps": _append_step(
            state,
            make_step(
                "validate_and_propose",
                "infeasible_no_alternatives",
                "No feasible plan or safe alternative exists.",
                inputs={"violations": [str(v) for v in validation.violations]},
                ok=False,
            ),
        ),
    }


def route_after_validate(state: AgentState) -> str:
    outcome = state.get("outcome")
    if outcome == "error":
        return "end"
    if outcome == "awaiting_approval":
        return "approval"
    if outcome == "awaiting_customer":
        return "customer_negotiation"
    return "close_or_escalate"


# ------------------------------------------------------------ Node 5: customer_negotiation (interrupt)

def customer_negotiation_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Pause workflow via LangGraph interrupt() for clarification or changed-terms consent."""
    deps = get_deps(config)
    kind = "clarify" if state.get("outcome") == "clarify" else "customer_acceptance"
    resume_payload = interrupt(
        {
            "gate": "customer",
            "kind": kind,
            "order_id": state.get("order_id"),
            "prompt_ar": state.get("pending_prompt_ar", ""),
            "missing_fields": (state.get("order_request") or {}).get("missing_fields", []),
            "reason_codes": state.get("reason_codes") or [],
            "alternatives": state.get("pending_alternatives") or [],
        }
    )

    if isinstance(resume_payload, str):
        resume_payload = {"action": "reply", "text": resume_payload}
    if not isinstance(resume_payload, dict):
        return {
            "outcome": "no_commit",
            "agent_steps": _append_step(
                state,
                make_step("customer_negotiation", "invalid_resume", ok=False),
            ),
        }

    action = resume_payload.get("action", "reply")
    now_update = {"now_iso": resume_payload["now_iso"]} if resume_payload.get("now_iso") else {}
    if action == "decline":
        return {
            **now_update,
            "outcome": "no_commit",
            "agent_steps": _append_step(
                state,
                make_step(
                    "customer_negotiation",
                    "customer_declined",
                    "Customer declined the proposed alternative.",
                    ok=True,
                ),
            ),
        }

    if action == "accept_alternative" and resume_payload.get("alternative"):
        alt = Alternative.model_validate(resume_payload["alternative"])
        req = OrderRequest.model_validate(state["order_request"])
        changes = dict(alt.changes or {})
        updated_fields: dict[str, Any] = {}

        if alt.kind == "pickup" or changes.get("fulfillment") == "pickup":
            updated_fields["fulfillment"] = Fulfillment.PICKUP
            updated_fields["area"] = None
            updated_fields["fee_cap_jod"] = None
        if "items" in changes:
            updated_fields["items"] = [OrderItem.model_validate(i) for i in changes["items"]]
        if "deadline" in changes:
            dl = changes["deadline"]
            updated_fields["deadline"] = dl if isinstance(dl, datetime) else _parse_naive_iso(str(dl))
        if "fee_cap_jod" in changes:
            updated_fields["fee_cap_jod"] = changes["fee_cap_jod"]

        updated_req = req.model_copy(update=updated_fields)
        if state.get("order_id"):
            db_orders.amend_order(deps.conn, state["order_id"], updated_req, actor="customer")

        return {
            **now_update,
            "order_request": updated_req.model_dump(mode="json"),
            "resource_check": None,
            "quotes": [],
            "validation_result": None,
            "pending_alternatives": [],
            "pending_prompt_ar": "",
            "outcome": "planning",
            "agent_steps": _append_step(
                state,
                make_step(
                    "customer_negotiation",
                    "alternative_accepted",
                    f"Customer accepted alternative: {alt.kind}.",
                    inputs=changes,
                    ok=True,
                ),
            ),
        }

    # Free-text customer reply -> send back through intake to parse & validate deterministically
    reply_text = (resume_payload.get("text") or "").strip()
    return {
        **now_update,
        "raw_text": reply_text,
        "outcome": "intake_reply",
        "agent_steps": _append_step(
            state,
            make_step(
                "customer_negotiation",
                "customer_replied",
                "Routing customer reply to intake for grounded extraction.",
                ok=True,
            ),
        ),
    }


def route_after_customer_negotiation(state: AgentState) -> str:
    outcome = state.get("outcome")
    if outcome == "no_commit":
        return "close_or_escalate"
    if outcome == "planning":
        return "planner"
    return "intake"


# ------------------------------------------------------------ Node 6: approval (interrupt)

def approval_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """HARD OWNER APPROVAL GATE: pauses via interrupt() on exact (order_id, version, plan_hash)."""
    deps = get_deps(config)
    order_id = state["order_id"]
    plan_version = state["plan_version"]
    plan_hash = state["plan_hash"]
    proposed_plan = state["proposed_plan"]

    resume_payload = interrupt(
        {
            "gate": "owner_approval",
            "order_id": order_id,
            "plan_version": plan_version,
            "plan_hash": plan_hash,
            "plan": proposed_plan,
            "explanation_ar": (proposed_plan or {}).get("explanation_ar", ""),
            "agent_steps": state.get("agent_steps") or [],
        }
    )

    now_update = (
        {"now_iso": resume_payload["now_iso"]}
        if isinstance(resume_payload, dict) and resume_payload.get("now_iso")
        else {}
    )

    # Pre-approval customer amendment (e.g. changed_constraints after plan shown)
    if isinstance(resume_payload, dict) and resume_payload.get("action") == "customer_amend":
        amend_text = (resume_payload.get("text") or "").strip()
        return {
            **now_update,
            "raw_text": amend_text,
            "approval_decision": None,
            "proposed_plan": None,
            "plan_id": None,
            "plan_version": None,
            "plan_hash": None,
            "outcome": "customer_amend",
            "agent_steps": _append_step(
                state,
                make_step(
                    "approval",
                    "customer_amend_before_approval",
                    "Customer amended order before owner decision; replanning new version.",
                    ok=True,
                ),
            ),
        }

    # Build strict ApprovalDecision — never auto-fill a missing plan_hash!
    if isinstance(resume_payload, ApprovalDecision):
        decision = resume_payload
        overrides = None
    elif isinstance(resume_payload, dict):
        overrides = resume_payload.get("overrides")
        decision_data = dict(resume_payload.get("decision_model") or resume_payload)
        decision_data.setdefault("order_id", order_id)
        decision_data.setdefault("plan_version", plan_version)
        decision_data.setdefault("plan_hash", "")  # empty hash -> refused by db_orders.record_decision
        try:
            decision = ApprovalDecision.model_validate(
                {k: v for k, v in decision_data.items() if k in ApprovalDecision.model_fields}
            )
        except ValidationError as exc:
            return {
                **now_update,
                "outcome": "approval_refused",
                "error_message": f"Invalid approval decision fields: {exc}",
                "agent_steps": _append_step(
                    state,
                    make_step(
                        "approval",
                        "invalid_decision_schema",
                        "ApprovalDecision validation failed.",
                        summary=str(exc),
                        ok=False,
                    ),
                ),
            }
    else:
        return {
            **now_update,
            "outcome": "approval_refused",
            "error_message": "Invalid owner approval payload.",
            "agent_steps": _append_step(
                state,
                make_step("approval", "invalid_payload", ok=False),
            ),
        }

    if decision.order_id != order_id or decision.plan_version != plan_version:
        return {
            **now_update,
            "approval_decision": decision.model_dump(mode="json"),
            "outcome": "approval_refused",
            "error_message": (
                f"Decision target ({decision.order_id} v{decision.plan_version}) "
                f"does not match awaiting plan ({order_id} v{plan_version})."
            ),
            "agent_steps": _append_step(
                state,
                make_step(
                    "approval",
                    "decision_target_mismatch",
                    "Owner decision targeted a different order_id or plan_version.",
                    ok=False,
                ),
            ),
        }

    try:
        approval_id = db_orders.record_decision(deps.conn, decision)
    except (db_orders.ApprovalMismatch, db_orders.InvalidState, db_orders.NotFound) as exc:
        return {
            **now_update,
            "approval_decision": decision.model_dump(mode="json"),
            "outcome": "approval_refused",
            "error_message": str(exc),
            "agent_steps": _append_step(
                state,
                make_step(
                    "approval",
                    "decision_refused",
                    "Owner decision did not match stored plan version/hash.",
                    summary=str(exc),
                    ok=False,
                ),
            ),
        }

    if decision.decision == Decision.REJECT:
        order_status = db_orders.get_order(deps.conn, order_id)["status"]
        return {
            **now_update,
            "approval_decision": decision.model_dump(mode="json"),
            "outcome": order_status,
            "agent_steps": _append_step(
                state,
                make_step(
                    "approval",
                    "owner_rejected",
                    f"Owner rejected plan v{plan_version}; no commit performed.",
                    inputs={"approval_id": approval_id, "note": decision.note},
                    ok=True,
                ),
            ),
        }

    if decision.decision == Decision.EDIT:
        req = OrderRequest.model_validate(state["order_request"])
        if isinstance(overrides, dict) and overrides:
            patch: dict[str, Any] = {}
            if "fulfillment" in overrides:
                patch["fulfillment"] = Fulfillment(overrides["fulfillment"])
                if patch["fulfillment"] == Fulfillment.PICKUP:
                    patch["area"] = None
                    patch["fee_cap_jod"] = None
            if "area" in overrides:
                patch["area"] = overrides["area"]
            if "fee_cap_jod" in overrides:
                patch["fee_cap_jod"] = overrides["fee_cap_jod"]
            if "deadline" in overrides:
                dl = overrides["deadline"]
                patch["deadline"] = dl if isinstance(dl, datetime) else _parse_naive_iso(str(dl))
            if "items" in overrides:
                patch["items"] = [OrderItem.model_validate(i) for i in overrides["items"]]
            req = req.model_copy(update=patch)
            db_orders.amend_order(deps.conn, order_id, req, actor=decision.actor)

        return {
            **now_update,
            "order_request": req.model_dump(mode="json"),
            "approval_decision": decision.model_dump(mode="json"),
            "proposed_plan": None,
            "plan_id": None,
            "plan_version": None,
            "plan_hash": None,
            "resource_check": None,
            "quotes": [],
            "validation_result": None,
            "outcome": "edit_replan",
            "agent_steps": _append_step(
                state,
                make_step(
                    "approval",
                    "owner_requested_edit",
                    f"Plan v{plan_version} superseded; returning to planner for a new version.",
                    inputs={"approval_id": approval_id, "note": decision.note},
                    ok=True,
                ),
            ),
        }

    # Decision.APPROVE
    return {
        **now_update,
        "approval_decision": decision.model_dump(mode="json"),
        "outcome": "approved",
        "agent_steps": _append_step(
            state,
            make_step(
                "approval",
                "owner_approved",
                f"Owner approved plan v{plan_version} ({plan_hash[:12]}). Proceeding to revalidation.",
                inputs={"approval_id": approval_id},
                ok=True,
            ),
        ),
    }


def route_after_approval(state: AgentState) -> str:
    outcome = state.get("outcome")
    if outcome == "approved":
        return "revalidate"
    if outcome == "edit_replan":
        return "planner"
    if outcome == "customer_amend":
        return "intake"
    return "end"


# ------------------------------------------------------------ Node 7: revalidate

def revalidate_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Post-approval freshness check (live courier quote refresh + live DB resource check)."""
    deps = get_deps(config)
    now = deps.current_now(state.get("now_iso"))
    plan = Plan.model_validate(state["proposed_plan"])
    req = OrderRequest.model_validate(state["order_request"])
    reasons: list[str] = []

    # 1. Live courier quote refresh for delivery plans
    if plan.fulfillment == Fulfillment.DELIVERY and plan.quote is not None:
        if deps.courier_client is None:
            reasons.append(str(ReasonCode.COURIER_UNAVAILABLE))
        else:
            try:
                refreshed = deps.courier_client.refresh_quote(plan.quote.quote_id, now=now)
                if refreshed.status == "expired" or refreshed.expires_at <= now:
                    reasons.append(str(ReasonCode.QUOTE_EXPIRED))
                if refreshed.status == "unavailable":
                    reasons.append(str(ReasonCode.COURIER_UNAVAILABLE))
                if not refreshed.food_suitable:
                    reasons.append(str(ReasonCode.NOT_FOOD_SAFE))
                if refreshed.fee_jod > plan.quote.fee_jod + 1e-9:
                    if req.fee_cap_jod is not None and refreshed.fee_jod > req.fee_cap_jod + 1e-9:
                        reasons.append(str(ReasonCode.FEE_CAP_EXCEEDED))
                    else:
                        reasons.append(str(ReasonCode.QUOTE_EXPIRED))
                if req.deadline is not None and refreshed.eta > req.deadline:
                    reasons.append(str(ReasonCode.LATE_ARRIVAL))
            except CourierAPIError as exc:
                if exc.status_code == 410:
                    reasons.extend([str(ReasonCode.QUOTE_EXPIRED), str(ReasonCode.COURIER_UNAVAILABLE)])
                else:
                    reasons.append(str(ReasonCode.COURIER_UNAVAILABLE))

    # 2. Live DB resource check (skipped when amending an order that holds active reservations,
    #    because db/reservations.py releases & rechecks atomically inside BEGIN IMMEDIATE)
    ctx = db_orders.get_order_context(deps.conn, plan.order_id)
    if not ctx.get("active_reservations"):
        live_rc = repo.check_resources(deps.conn, plan.items, ready_by=plan.slot.ready_at, now=now)
        if live_rc.shortages:
            reasons.append(str(ReasonCode.STOCK_SHORTAGE))
        if not live_rc.feasible_slots:
            reasons.append(str(ReasonCode.NO_SLOT))

    reasons = list(dict.fromkeys(reasons))
    if reasons:
        db_orders.mark_plan_stale(deps.conn, plan.order_id, plan.version, reasons, actor="agent")
        return {
            "revalidation_ok": False,
            "revalidation_reasons": reasons,
            "reason_codes": _merge_unique(state.get("reason_codes"), reasons),
            "outcome": "stale",
            "agent_steps": _append_step(
                state,
                make_step(
                    "revalidate",
                    "plan_stale",
                    "Approved plan failed post-approval revalidation; commit blocked.",
                    inputs={"reasons": reasons},
                    ok=False,
                ),
            ),
        }

    return {
        "revalidation_ok": True,
        "revalidation_reasons": [],
        "outcome": "revalidated",
        "agent_steps": _append_step(
            state,
            make_step(
                "revalidate",
                "revalidated_ok",
                "Quote and kitchen resources confirmed fresh after owner approval.",
                ok=True,
            ),
        ),
    }


def route_after_revalidate(state: AgentState) -> str:
    return "commit" if state.get("revalidation_ok") else "recover"


# ------------------------------------------------------------ Node 8: commit

def commit_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Execute an owner-approved, revalidated plan via Member 2's execute_approved_plan."""
    deps = get_deps(config)
    now = deps.current_now(state.get("now_iso"))

    decision = state.get("approval_decision") or {}
    if not state.get("revalidation_ok") or decision.get("decision") != Decision.APPROVE:
        return {
            "outcome": "approval_refused",
            "error_message": "Commit refused: missing verified owner approval or revalidation.",
            "agent_steps": _append_step(
                state,
                make_step("commit", "commit_guard_blocked", ok=False),
            ),
        }

    order_id = state["order_id"]
    plan_version = state["plan_version"]
    plan_hash = state["plan_hash"]
    handlers = (
        {"courier_task": make_courier_handler(deps.courier_client)}
        if deps.courier_client is not None
        else None
    )

    result = execute_approved_plan(
        deps.conn,
        order_id,
        plan_version,
        plan_hash,
        idempotency_key=f"{order_id}-v{plan_version}",
        handlers=handlers,
        now=now,
        actor="agent",
    )

    result_dump = result.model_dump(mode="json")
    if result.status == "failed":
        if result.message.startswith("refused:"):
            return {
                "commit_result": result_dump,
                "outcome": "approval_refused",
                "error_message": result.message,
                "agent_steps": _append_step(
                    state,
                    make_step("commit", "commit_refused", summary=result.message, ok=False),
                ),
            }
        # Stale state detected atomically inside BEGIN IMMEDIATE -> recover
        stale_reasons = [
            str(rc) for rc in ReasonCode if str(rc) in result.message
        ] or [str(ReasonCode.NO_SLOT)]
        return {
            "commit_result": result_dump,
            "revalidation_ok": False,
            "revalidation_reasons": stale_reasons,
            "reason_codes": _merge_unique(state.get("reason_codes"), stale_reasons),
            "outcome": "stale",
            "agent_steps": _append_step(
                state,
                make_step("commit", "atomic_recheck_stale", summary=result.message, ok=False),
            ),
        }

    return {
        "commit_result": result_dump,
        "outcome": result.status,  # "committed" | "pending" | "duplicate"
        "agent_steps": _append_step(
            state,
            make_step(
                "commit",
                f"commit_{result.status}",
                summary=result.message,
                inputs={
                    "order_id": order_id,
                    "plan_version": plan_version,
                    "pdf_path": result.pdf_path,
                    "courier_task_id": result.courier_task_id,
                },
                ok=result.status in ("committed", "duplicate"),
            ),
        ),
    }


def route_after_commit(state: AgentState) -> str:
    if state.get("outcome") == "stale":
        return "recover"
    return "end"


# ------------------------------------------------------------ Node 9 & 10: recover + close_or_escalate

def recover_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Diagnose post-approval staleness, isolate affected resources, and loop for fresh approval."""
    attempts = (state.get("recovery_attempts") or 0) + 1
    reasons = list(state.get("revalidation_reasons") or [])

    if attempts > MAX_RECOVERY_ATTEMPTS:
        return {
            "recovery_attempts": attempts,
            "outcome": "escalated",
            "agent_steps": _append_step(
                state,
                make_step(
                    "recover",
                    "recovery_budget_exhausted",
                    f"Exceeded {MAX_RECOVERY_ATTEMPTS} recovery attempts; escalating.",
                    ok=False,
                ),
            ),
        }

    excluded = list(state.get("excluded_couriers") or [])
    proposed = state.get("proposed_plan") or {}
    quote = proposed.get("quote") or {}

    courier_failed = any(
        r in (
            str(ReasonCode.QUOTE_EXPIRED),
            str(ReasonCode.COURIER_UNAVAILABLE),
            str(ReasonCode.NOT_FOOD_SAFE),
            str(ReasonCode.FEE_CAP_EXCEEDED),
            str(ReasonCode.LATE_ARRIVAL),
        )
        for r in reasons
    )
    resource_failed = any(
        r in (str(ReasonCode.STOCK_SHORTAGE), str(ReasonCode.NO_SLOT))
        for r in reasons
    )

    if courier_failed and quote.get("courier"):
        excluded = _merge_unique(excluded, [quote["courier"]])

    update: dict[str, Any] = {
        "recovery_attempts": attempts,
        "excluded_couriers": excluded,
        "proposed_plan": None,
        "plan_id": None,
        "plan_version": None,
        "plan_hash": None,
        "approval_decision": None,
        "revalidation_ok": False,
        "revalidation_reasons": [],
        "validation_result": None,
        "outcome": "recovering",
        "agent_steps": _append_step(
            state,
            make_step(
                "recover",
                "replan_after_stale",
                "Clearing affected observations and replanning for a new owner approval.",
                inputs={"attempt": attempts, "reasons": reasons, "excluded_couriers": excluded},
                ok=True,
            ),
        ),
    }
    if courier_failed:
        update["quotes"] = []
    if resource_failed:
        update["resource_check"] = None
    return update


def route_after_recover(state: AgentState) -> str:
    if state.get("outcome") == "escalated":
        return "close_or_escalate"
    return "planner"


def close_or_escalate_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """Close without committing or escalate safely while preserving any existing reservations."""
    deps = get_deps(config)
    order_id = state.get("order_id")
    desired = state.get("outcome")

    final_outcome = "escalated" if desired == "escalated" else "no_commit"
    if order_id:
        ctx = db_orders.get_order_context(deps.conn, order_id)
        has_active = bool(ctx.get("active_reservations"))
        if final_outcome == "escalated" or has_active:
            target_status = OrderStatus.ESCALATED
            final_outcome = "escalated"
        else:
            target_status = OrderStatus.CANCELLED
        db_orders.set_order_status(
            deps.conn,
            order_id,
            target_status,
            actor="agent",
            note=f"closed with outcome={final_outcome}; reasons={state.get('reason_codes') or []}",
        )
        log_event(
            deps.conn,
            "agent",
            f"workflow_{final_outcome}",
            order_id=order_id,
            details={"reason_codes": state.get("reason_codes") or []},
        )

    return {
        "outcome": final_outcome,
        "agent_steps": _append_step(
            state,
            make_step(
                "close_or_escalate",
                final_outcome,
                "Workflow terminated without committing new reservations.",
                ok=True,
            ),
        ),
    }
