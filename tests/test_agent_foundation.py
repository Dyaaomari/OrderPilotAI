"""Stage 1 tests: agent state/clock, LLM config, prompts, HTTP courier client, and read-only tools."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from agent.courier_client import CourierAPIError, HttpCourierClient, make_courier_handler
from agent.llm import LLMConfigError, LLMInvocationError, invoke_with_retry, load_gemini_config
from agent.prompts import (
    build_clarification_message,
    build_intake_system_prompt,
    build_planner_system_prompt,
    format_plan_summary_ar,
)
from agent.state import AgentDeps, format_now, get_deps, parse_now, resolve_now
from agent.tools import (
    READ_ONLY_PLANNER_TOOLS,
    check_resources_tool,
    fetch_courier_quotes_tool,
    get_order_context_tool,
    lookup_catalog_tool,
)
from contracts.constants import Decision, Fulfillment, OrderStatus, ReasonCode
from contracts.models import (
    ApprovalDecision,
    CostBreakdown,
    OrderItem,
    OrderRequest,
    Plan,
    Quote,
)
from db import orders as db_orders
from db import repository as repo
from db.outbox import process_outbox
from execution import pdf as pdf_module
from execution.commit import execute_approved_plan
from tests.conftest import NOW

TOMORROW_6PM = datetime(2026, 12, 11, 18, 0)


@pytest.fixture(autouse=True)
def pdf_to_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_module, "OUTPUT_DIR", tmp_path / "outputs")


def _sample_quote(
    quote_id: str = "Q-001",
    courier: str = "Courier A",
    area: str = "zarqa",
    status: str = "available",
) -> dict:
    return {
        "quote_id": quote_id,
        "courier": courier,
        "area": area,
        "fee_jod": 1.8,
        "pickup_at": "2026-12-11T16:30:00",
        "eta": "2026-12-11T17:15:00",
        "food_suitable": True,
        "expires_at": "2026-12-11T18:00:00",
        "version": 1,
        "status": status,
    }


def _runnable_config(conn, courier_client=None, now=NOW) -> dict:
    return {
        "configurable": {
            "thread_id": "test-thread-1",
            "deps": AgentDeps(conn=conn, courier_client=courier_client, now=now),
        }
    }


# ------------------------------------------------------------ deterministic now & state

def test_deterministic_now_helpers_strip_tz_and_round_trip():
    aware = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    resolved = resolve_now(aware)
    assert resolved == NOW and resolved.tzinfo is None
    iso = format_now(resolved)
    assert iso == "2026-12-10T08:00"
    assert parse_now(iso) == NOW


def test_agent_deps_clock_precedence(conn):
    deps = AgentDeps(conn=conn, now=NOW)
    assert deps.current_now() == NOW
    later = "2026-12-10T09:30"
    assert deps.current_now(later) == datetime(2026, 12, 10, 9, 30)


def test_get_deps_requires_configurable_deps():
    with pytest.raises(RuntimeError, match="AgentDeps missing"):
        get_deps({})


# ------------------------------------------------------------ LLM config & retries

def test_load_gemini_config_requires_api_key(monkeypatch):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(LLMConfigError, match="GOOGLE_API_KEY"):
        load_gemini_config(load_env=False)


def test_load_gemini_config_reads_env_defaults_temp_zero(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-real")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-2.5-flash")
    cfg = load_gemini_config(load_env=False)
    assert cfg.api_key == "test-key-not-real"
    assert cfg.model == "gemini-2.5-flash"
    assert cfg.temperature == 0.0


def test_invoke_with_retry_succeeds_after_transient_error():
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 2:
            raise TimeoutError("transient timeout")
        return "ok"

    assert invoke_with_retry(flaky, max_retries=2, backoff_sec=0.0) == "ok"
    assert calls["n"] == 2


def test_invoke_with_retry_raises_llm_invocation_error():
    def always_fails():
        raise ConnectionError("network down")

    with pytest.raises(LLMInvocationError, match="ConnectionError"):
        invoke_with_retry(always_fails, max_retries=1, backoff_sec=0.0)


# ------------------------------------------------------------ prompts

def test_intake_prompt_injects_frozen_now_catalog_and_areas(conn):
    prompt = build_intake_system_prompt(conn, NOW)
    assert "2026-12-10T08:00" in prompt
    assert "P01" in prompt and "كنافة" in prompt
    assert "zarqa" in prompt and "amman_jubeiha" in prompt


def test_planner_prompt_mentions_frozen_now_and_pickup_skip():
    prompt = build_planner_system_prompt(NOW)
    assert "2026-12-10T08:00" in prompt
    assert "pickup" in prompt and "fetch_courier_quotes" in prompt


def test_clarification_and_plan_summary_helpers():
    msg_unknown = build_clarification_message(["product"], unknown_product=True)
    assert "غير متوفر" in msg_unknown
    msg_missing = build_clarification_message(["area", "deadline"])
    assert "منطقة التوصيل" in msg_missing and "اليوم والساعة" in msg_missing

    summary = format_plan_summary_ar({
        "order_id": "ORD-000001",
        "version": 1,
        "fulfillment": "pickup",
        "slot": {"ready_at": "2026-12-11T16:30"},
        "quote": None,
        "price_jod": 24.0,
        "cost": {"contribution": 4.4, "margin": 0.183},
    })
    assert "ORD-000001" in summary and ("استلام" in summary or "الاستلام" in summary)


# ------------------------------------------------------------ courier HTTP client & outbox handler

def test_http_courier_client_quotes_refresh_and_task():
    captured: list[tuple[str, str, dict, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((
            request.method,
            request.url.path,
            dict(request.url.params),
            request.headers.get("Idempotency-Key"),
        ))
        if request.method == "GET" and request.url.path == "/quotes":
            return httpx.Response(200, json={"quotes": [_sample_quote()]})
        if request.method == "GET" and request.url.path == "/quotes/Q-001":
            return httpx.Response(200, json=_sample_quote(status="expired"))
        if request.method == "POST" and request.url.path == "/tasks":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(201, json={"task_id": f"TASK-{body['idempotency_key']}"})
        return httpx.Response(404, json={"detail": "not found"})

    client = HttpCourierClient(
        base_url="http://courier.test",
        transport=httpx.MockTransport(handler),
    )
    try:
        quotes = client.get_quotes(
            "zarqa",
            datetime(2026, 12, 11, 16, 30),
            food=True,
            food_type="hot",
            now=NOW,
        )
        assert len(quotes) == 1 and isinstance(quotes[0], Quote)
        assert quotes[0].courier == "Courier A"

        refreshed = client.refresh_quote("Q-001", now=NOW)
        assert refreshed.status == "expired"

        task = client.create_task({"idempotency_key": "ORD-000001-v1-courier_task", "area": "zarqa"})
        assert task["task_id"] == "TASK-ORD-000001-v1-courier_task"
    finally:
        client.close()

    assert captured[0][0:2] == ("GET", "/quotes")
    assert captured[0][2]["area"] == "zarqa"
    assert captured[0][2]["now"] == "2026-12-10T08:00"
    assert captured[1][0:2] == ("GET", "/quotes/Q-001")
    assert captured[1][2]["now"] == "2026-12-10T08:00"
    assert captured[2][0:2] == ("POST", "/tasks")
    assert captured[2][3] == "ORD-000001-v1-courier_task"


def test_courier_api_error_preserves_http_status_code():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/quotes/Q-GONE":
            return httpx.Response(410, json={"detail": "quote expired"})
        if request.url.path == "/quotes/Q-MISSING":
            return httpx.Response(404, json={"detail": "not found"})
        if request.url.path == "/quotes":
            return httpx.Response(503, json={"detail": "down"})
        if request.url.path == "/tasks":
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(500)

    client = HttpCourierClient(
        base_url="http://courier.test",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(CourierAPIError) as exc_gone:
            client.refresh_quote("Q-GONE", now=NOW)
        assert exc_gone.value.status_code == 410

        with pytest.raises(CourierAPIError) as exc_missing:
            client.refresh_quote("Q-MISSING", now=NOW)
        assert exc_missing.value.status_code == 404

        with pytest.raises(CourierAPIError) as exc_quotes:
            client.get_quotes("zarqa", TOMORROW_6PM, now=NOW)
        assert exc_quotes.value.status_code == 503

        with pytest.raises(CourierAPIError) as exc_net:
            client.create_task({"idempotency_key": "ORD-000001-v1-courier_task"})
        assert exc_net.value.status_code is None
    finally:
        client.close()


def test_courier_handler_integrates_with_execute_approved_plan_and_outbox_retry(conn):
    state = {"fail_tasks": True, "seen_keys": []}

    def transport_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/tasks":
            key = request.headers.get("Idempotency-Key")
            state["seen_keys"].append(key)
            if state["fail_tasks"]:
                return httpx.Response(503, json={"detail": "temporary courier outage"})
            return httpx.Response(201, json={"task_id": f"T-{key}"})
        return httpx.Response(404)

    client = HttpCourierClient(
        base_url="http://courier.test",
        transport=httpx.MockTransport(transport_handler),
    )
    courier_handler = make_courier_handler(client)

    req = OrderRequest(
        raw_text="بدي صينيتين كنافة بكرا الساعة ستة توصيل للزرقا",
        items=[OrderItem(product_id="P01", qty=2)],
        area="zarqa",
        deadline=TOMORROW_6PM,
        fulfillment=Fulfillment.DELIVERY,
        fee_cap_jod=2.0,
    )
    oid, _ = db_orders.create_order(conn, req)
    check = repo.check_resources(conn, req.items, ready_by=TOMORROW_6PM, now=NOW)
    slot = check.feasible_slots[0]
    costs = repo.order_cost_inputs(conn, req.items)
    quote = Quote(
        quote_id="Q-1",
        courier="Courier A",
        area="zarqa",
        fee_jod=1.8,
        pickup_at=slot.ready_at,
        eta=slot.ready_at + timedelta(minutes=35),
        food_suitable=True,
        expires_at=TOMORROW_6PM,
    )
    contrib = costs["revenue"] - costs["ingredients"] - costs["packaging"] - costs["labor"]
    plan = Plan(
        order_id=oid,
        version=1,
        items=req.items,
        fulfillment=Fulfillment.DELIVERY,
        area="zarqa",
        slot=slot,
        quote=quote,
        price_jod=costs["revenue"] + quote.fee_jod,
        cost=CostBreakdown(
            revenue=costs["revenue"],
            ingredients=costs["ingredients"],
            packaging=costs["packaging"],
            labor=costs["labor"],
            contribution=contrib,
            margin=contrib / costs["revenue"],
        ),
    )
    _, saved = db_orders.save_plan(conn, plan)
    db_orders.record_decision(
        conn,
        ApprovalDecision(
            order_id=oid,
            plan_version=1,
            plan_hash=saved.plan_hash,
            decision=Decision.APPROVE,
        ),
    )

    try:
        # First attempt fails courier HTTP -> order stays pending, never committed
        first = execute_approved_plan(
            conn,
            oid,
            1,
            saved.plan_hash,
            idempotency_key=f"{oid}-v1",
            handlers={"courier_task": courier_handler},
            now=NOW,
        )
        assert first.status == "pending"
        assert first.pdf_path is not None
        assert db_orders.get_order(conn, oid)["status"] == OrderStatus.PENDING_EXECUTION

        # Courier recovers -> outbox retry completes using exact same idempotency key
        state["fail_tasks"] = False
        process_outbox(conn, {"courier_task": courier_handler}, order_id=oid)
        assert db_orders.get_order(conn, oid)["status"] == OrderStatus.COMMITTED
        assert state["seen_keys"] == [f"{oid}-v1-courier_task", f"{oid}-v1-courier_task"]
    finally:
        client.close()


# ------------------------------------------------------------ read-only planner tools

def test_only_read_only_tools_are_exposed_to_planner():
    names = {t.name for t in READ_ONLY_PLANNER_TOOLS}
    assert names == {
        "lookup_catalog",
        "check_resources",
        "get_order_context",
        "fetch_courier_quotes",
    }


def test_lookup_catalog_tool_matches_dialect_and_flags_unknown(conn):
    cfg = _runnable_config(conn)
    found = lookup_catalog_tool.invoke({"query": "كنافة"}, config=cfg)
    assert found["ok"] is True and found["product_id"] == "P01"

    missing = lookup_catalog_tool.invoke({"query": "بيتزا كبيرة"}, config=cfg)
    assert missing["ok"] is False and missing["reason_code"] == ReasonCode.UNKNOWN_PRODUCT


def test_check_resources_tool_respects_frozen_now_and_detects_shortage_and_no_slot(conn):
    cfg = _runnable_config(conn, now=NOW)

    # 2x Mansaf (P07) needs 1000g jameed (I16), seeded at 600g -> STOCK_SHORTAGE
    shortage = check_resources_tool.invoke(
        {"items": [{"product_id": "P07", "qty": 2}], "ready_by": "2026-12-11T18:00"},
        config=cfg,
    )
    assert shortage["ok"] is False
    assert str(ReasonCode.STOCK_SHORTAGE) in shortage["reason_codes"]

    # Deadline 08:30 today when frozen now is 08:00 and prep is 45m -> NO_SLOT
    no_slot = check_resources_tool.invoke(
        {"items": [{"product_id": "P01", "qty": 1}], "ready_by": "2026-12-10T08:30"},
        config=cfg,
    )
    assert no_slot["ok"] is False
    assert str(ReasonCode.NO_SLOT) in no_slot["reason_codes"]


def test_get_order_context_tool_reads_existing_and_handles_missing(conn):
    cfg = _runnable_config(conn)
    oid, _ = db_orders.create_order(
        conn,
        OrderRequest(
            raw_text="بدي صينية كنافة بكرا استلام",
            items=[OrderItem(product_id="P01", qty=1)],
            deadline=TOMORROW_6PM,
            fulfillment=Fulfillment.PICKUP,
        ),
    )
    res = get_order_context_tool.invoke({"order_id": oid}, config=cfg)
    assert res["ok"] is True and res["context"]["order_id"] == oid

    missing = get_order_context_tool.invoke({"order_id": "ORD-999999"}, config=cfg)
    assert missing["ok"] is False


def test_fetch_courier_quotes_tool_handles_coverage_unknown_area_and_outage(conn):
    def transport_handler(request: httpx.Request) -> httpx.Response:
        area = request.url.params.get("area")
        if area == "irbid":
            return httpx.Response(200, json=[])
        if area == "madaba":
            return httpx.Response(500, json={"detail": "boom"})
        return httpx.Response(200, json=[_sample_quote(area=area)])

    client = HttpCourierClient(
        base_url="http://courier.test",
        transport=httpx.MockTransport(transport_handler),
    )
    cfg = _runnable_config(conn, courier_client=client, now=NOW)
    try:
        ok = fetch_courier_quotes_tool.invoke(
            {"area": "zarqa", "ready_at": "2026-12-11T16:30", "food_type": "hot"},
            config=cfg,
        )
        assert ok["ok"] is True and len(ok["quotes"]) == 1 and ok["reason_codes"] == []

        no_cov = fetch_courier_quotes_tool.invoke(
            {"area": "irbid", "ready_at": "2026-12-11T16:30"},
            config=cfg,
        )
        assert no_cov["ok"] is True and no_cov["quotes"] == []
        assert str(ReasonCode.NO_COVERAGE) in no_cov["reason_codes"]

        outage = fetch_courier_quotes_tool.invoke(
            {"area": "madaba", "ready_at": "2026-12-11T16:30"},
            config=cfg,
        )
        assert outage["ok"] is False and outage["reason_code"] == str(ReasonCode.COURIER_UNAVAILABLE)

        bad_area = fetch_courier_quotes_tool.invoke(
            {"area": "aqaba_unknown", "ready_at": "2026-12-11T16:30"},
            config=cfg,
        )
        assert bad_area["ok"] is False and bad_area["reason_code"] == str(ReasonCode.UNKNOWN_AREA)
    finally:
        client.close()
