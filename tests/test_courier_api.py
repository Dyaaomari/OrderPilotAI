"""Tests for Member 3's Courier Sandbox FastAPI service (`courier_api/main.py`).

Uses isolated temporary SQLite databases (`tmp_path`) so neither the real kitchen
database nor `data/courier_sandbox.db` is created or modified.
"""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from agent.courier_client import CourierAPIError, HttpCourierClient, make_courier_handler
from contracts.constants import Decision, Fulfillment, OrderStatus
from contracts.models import (
    ApprovalDecision,
    CostBreakdown,
    OrderItem,
    OrderRequest,
    Plan,
    Quote,
)
from courier_api.main import create_app
from db import orders as db_orders
from db import repository as repo
from execution import pdf as pdf_module
from execution.commit import execute_approved_plan
from logic.validator import validate_order
from tests.conftest import NOW

TOMORROW_6PM = datetime(2026, 12, 11, 18, 0)
READY_ISO = "2026-12-11T16:30"
FROZEN_NOW_ISO = "2026-12-10T08:00"


@pytest.fixture(autouse=True)
def pdf_to_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_module, "OUTPUT_DIR", tmp_path / "outputs")


@pytest.fixture
def sandbox_db(tmp_path) -> Path:
    return tmp_path / "courier_sandbox_test.db"


@pytest.fixture
def client(sandbox_db: Path) -> TestClient:
    app = create_app(db_path=sandbox_db)
    with TestClient(app) as tc:
        yield tc


def _asgi_bridge_transport(test_client: TestClient) -> httpx.MockTransport:
    """Bridge synchronous `HttpCourierClient` calls directly to FastAPI's `TestClient`."""
    def _handle(request: httpx.Request) -> httpx.Response:
        resp = test_client.request(
            method=request.method,
            url=str(request.url.raw_path.decode("ascii")),
            headers=dict(request.headers),
            content=request.content,
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=dict(resp.headers),
            content=resp.content,
        )

    return httpx.MockTransport(_handle)


def _sample_task_payload(
    *,
    idempotency_key: str = "ORD-000001-v1-courier_task",
    order_id: str = "ORD-000001",
    version: int = 1,
    area: str = "zarqa",
    ready_at: str = READY_ISO,
    quote: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "idempotency_key": idempotency_key,
        "order_id": order_id,
        "version": version,
        "plan_hash": "a" * 64,
        "customer_ref": "C-0001",
        "deadline": "2026-12-11T18:00",
        "fulfillment": "delivery",
        "area": area,
        "area_name_en": "Zarqa",
        "items": [
            {
                "product_id": "P02",
                "name_en": "Fine knafeh",
                "name_ar": "كنافة ناعمة",
                "qty": 1,
                "unit_price": 12.0,
                "food_type": "hot",
            }
        ],
        "ready_at": ready_at,
        "price_jod": 13.8,
        "delivery_paid_by": "customer",
        "quote": quote
        or {
            "quote_id": "Q-TEST0001",
            "courier": "Courier A",
            "area": area,
            "fee_jod": 1.8,
            "pickup_at": "2026-12-11T16:30:00",
            "eta": "2026-12-11T17:15:00",
            "food_suitable": True,
            "expires_at": "2026-12-10T09:00:00",
            "version": 1,
            "status": "available",
        },
        "committed_at": "2026-12-10T08:05:00",
    }


# ------------------------------------------------------------ GET /quotes

def test_get_quotes_with_valid_area_and_scripted_quotes(client: TestClient):
    ev = client.post(
        "/admin/events",
        json={
            "event": "freeze_clock",
            "now": FROZEN_NOW_ISO,
        },
    )
    assert ev.status_code == 200

    load = client.post(
        "/admin/events",
        json={
            "step": "courier_quotes",
            "area": "zarqa",
            "quotes": [
                {
                    "courier": "Courier C",
                    "fee_jod": 2.5,
                    "travel_min": 50,
                    "food_suitable": True,
                    "available": True,
                    "expires_in_min": 90,
                },
                {
                    "courier": "Courier A",
                    "fee_jod": 1.8,
                    "travel_min": 45,
                    "food_suitable": True,
                    "available": True,
                    "expires_in_min": 60,
                },
            ],
        },
    )
    assert load.status_code == 200 and load.json()["count"] == 2

    resp = client.get("/quotes", params={"area": "zarqa", "ready_at": READY_ISO, "food": "true"})
    assert resp.status_code == 200
    quotes = [Quote.model_validate(item) for item in resp.json()]
    assert [q.courier for q in quotes] == ["Courier A", "Courier C"]
    assert quotes[0].fee_jod == 1.8
    assert quotes[0].pickup_at == datetime(2026, 12, 11, 16, 30)
    assert quotes[0].eta == datetime(2026, 12, 11, 17, 15)
    # expires_in_min=60 calculated from frozen 08:00 -> 09:00
    assert quotes[0].expires_at == datetime(2026, 12, 10, 9, 0)
    assert quotes[1].expires_at == datetime(2026, 12, 10, 9, 30)


def test_get_quotes_no_coverage_and_unknown_area(client: TestClient):
    # Scripted empty list -> no coverage
    client.post("/admin/events", json={"step": "courier_quotes", "area": "madaba", "quotes": []})
    resp_empty = client.get("/quotes", params={"area": "madaba", "ready_at": READY_ISO, "now": FROZEN_NOW_ISO})
    assert resp_empty.status_code == 200 and resp_empty.json() == []

    # Default fleet has no coverage in irbid
    resp_irbid = client.get("/quotes", params={"area": "irbid", "ready_at": READY_ISO, "now": FROZEN_NOW_ISO})
    assert resp_irbid.status_code == 200 and resp_irbid.json() == []

    # Unknown area -> 400
    resp_bad = client.get("/quotes", params={"area": "aqaba", "ready_at": READY_ISO, "now": FROZEN_NOW_ISO})
    assert resp_bad.status_code == 400


def test_get_quotes_preserves_food_suitability_and_filters_availability(client: TestClient):
    client.post(
        "/admin/events",
        json={
            "event": "courier_quotes",
            "area": "amman_khalda",
            "now": FROZEN_NOW_ISO,
            "quotes": [
                {"courier": "Courier A", "fee_jod": 1.5, "travel_min": 25, "food_suitable": True, "available": True, "expires_in_min": 60},
                {"courier": "Courier B", "fee_jod": 1.0, "travel_min": 25, "food_suitable": False, "available": True, "expires_in_min": 60},
                {"courier": "Courier D", "fee_jod": 1.2, "travel_min": 25, "food_suitable": True, "available": False, "expires_in_min": 60},
            ],
        },
    )

    # Available quotes with food_suitable=False remain visible so deterministic validator can record NOT_FOOD_SAFE;
    # unavailable couriers (Courier D) are still excluded.
    hot_resp = client.get(
        "/quotes", params={"area": "amman_khalda", "ready_at": READY_ISO, "food": "true", "food_type": "hot"}
    )
    assert hot_resp.status_code == 200
    hot_quotes = [Quote.model_validate(q) for q in hot_resp.json()]
    assert [(q.courier, q.food_suitable) for q in hot_quotes] == [
        ("Courier B", False),
        ("Courier A", True),
    ]

    # food_type=ambient returns the same available quotes and still excludes available=False
    amb_resp = client.get(
        "/quotes", params={"area": "amman_khalda", "ready_at": READY_ISO, "food": "true", "food_type": "ambient"}
    )
    assert amb_resp.status_code == 200
    assert [q["courier"] for q in amb_resp.json()] == ["Courier B", "Courier A"]

    # Invalid food_type -> 400
    bad_ft = client.get(
        "/quotes", params={"area": "amman_khalda", "ready_at": READY_ISO, "food_type": "frozen"}
    )
    assert bad_ft.status_code == 400


def test_dev019_food_safety_visibility_records_not_food_safe(conn, client: TestClient):
    """Reproduce DEV-019: P02 (hot) to amman_sweifieh, fee_cap=1.5.

    Courier A (1.3, suitable) expires & becomes unavailable; Courier B (1.0, food_suitable=False)
    must remain visible in GET /quotes so logic/validator.py records NOT_FOOD_SAFE alongside
    FEE_CAP_EXCEEDED for Courier C (2.0, suitable).
    """
    client.post("/admin/events", json={"event": "freeze_clock", "now": FROZEN_NOW_ISO})
    client.post(
        "/admin/events",
        json={
            "step": "courier_quotes",
            "area": "amman_sweifieh",
            "quotes": [
                {"courier": "Courier A", "fee_jod": 1.3, "travel_min": 64, "food_suitable": True, "available": True, "expires_in_min": 60},
                {"courier": "Courier B", "fee_jod": 1.0, "travel_min": 64, "food_suitable": False, "available": True, "expires_in_min": 60},
                {"courier": "Courier C", "fee_jod": 2.0, "travel_min": 64, "food_suitable": True, "available": True, "expires_in_min": 60},
            ],
        },
    )

    p02 = repo.get_product(conn, "P02")
    assert p02["food_type"] == "hot"

    req = OrderRequest(
        raw_text="بدي صينية كنافه ناعمه بكرا الساعة تمانية بالليل، توصيل للصويفية، بس التوصيل ما يزيد عن دينار ونص",
        items=[OrderItem(product_id="P02", qty=1)],
        area="amman_sweifieh",
        deadline=datetime(2026, 12, 11, 20, 0),
        fulfillment=Fulfillment.DELIVERY,
        fee_cap_jod=1.5,
    )

    http_client = HttpCourierClient(
        base_url="http://courier.test",
        transport=_asgi_bridge_transport(client),
    )
    try:
        # Initial quote fetch with food=True, food_type="hot" returns all 3 available quotes including Courier B
        initial_quotes = http_client.get_quotes(
            "amman_sweifieh", datetime(2026, 12, 11, 16, 30), food=True, food_type="hot", now=NOW
        )
        assert [(q.courier, q.food_suitable) for q in initial_quotes] == [
            ("Courier B", False),
            ("Courier A", True),
            ("Courier C", True),
        ]

        # Initial validation selects Courier A (1.3, food-safe, within cap)
        first_eval = validate_order(conn, req, quotes=initial_quotes, now=NOW)
        assert first_eval["validation"].feasible is True
        assert first_eval["quote"].courier == "Courier A"

        # DEV-019 events: Courier A expires and becomes unavailable on refresh
        client.post("/admin/events", json={"step": "quote_expires", "courier": "Courier A"})
        client.post("/admin/events", json={"step": "courier_unavailable", "courier": "Courier A"})

        refreshed_a = http_client.refresh_quote(first_eval["quote"].quote_id, now=NOW)
        assert refreshed_a.status == "unavailable"
        assert refreshed_a.expires_at <= NOW

        # Re-fetching quotes after Courier A fails still returns Courier B (food_suitable=False) and Courier C (2.0)
        recovery_quotes = http_client.get_quotes(
            "amman_sweifieh", datetime(2026, 12, 11, 16, 30), food=True, food_type="hot", now=NOW
        )
        assert [(q.courier, q.food_suitable) for q in recovery_quotes] == [
            ("Courier B", False),
            ("Courier C", True),
        ]

        # Validator evaluates recovery_quotes and records both NOT_FOOD_SAFE and FEE_CAP_EXCEEDED
        recovery_eval = validate_order(
            conn, req, quotes=recovery_quotes, excluded_couriers=["Courier A"], now=NOW
        )
        assert recovery_eval["validation"].feasible is False
        assert "NOT_FOOD_SAFE" in [str(v) for v in recovery_eval["validation"].violations]
        assert "FEE_CAP_EXCEEDED" in [str(v) for v in recovery_eval["validation"].violations]
    finally:
        http_client.close()


# ------------------------------------------------------------ GET /quotes/{quote_id} & admin events

def test_quote_refresh_expiry_unavailable_and_unknown_id(client: TestClient):
    client.post("/admin/events", json={"event": "freeze_clock", "now": FROZEN_NOW_ISO})
    client.post(
        "/admin/events",
        json={
            "event": "courier_quotes",
            "area": "zarqa",
            "quotes": [
                {"courier": "Courier A", "fee_jod": 1.8, "travel_min": 40, "food_suitable": True, "available": True, "expires_in_min": 30},
                {"courier": "Courier C", "fee_jod": 2.0, "travel_min": 45, "food_suitable": True, "available": True, "expires_in_min": 90},
            ],
        },
    )

    quotes = client.get("/quotes", params={"area": "zarqa", "ready_at": READY_ISO}).json()
    q_a_id = quotes[0]["quote_id"]
    q_c_id = quotes[1]["quote_id"]

    # Fresh at 08:15
    fresh = Quote.model_validate(client.get(f"/quotes/{q_a_id}", params={"now": "2026-12-10T08:15"}).json())
    assert fresh.status == "available"

    # Expired by clock advance at 08:30
    time_exp = Quote.model_validate(client.get(f"/quotes/{q_a_id}", params={"now": "2026-12-10T08:30"}).json())
    assert time_exp.status == "expired"

    # Expired via admin quote_expires event
    client.post("/admin/events", json={"step": "quote_expires", "courier": "Courier C"})
    ev_exp = Quote.model_validate(client.get(f"/quotes/{q_c_id}").json())
    assert ev_exp.status == "expired"
    assert ev_exp.expires_at <= datetime(2026, 12, 10, 8, 0)

    # Marked unavailable via admin courier_unavailable event
    client.post("/admin/events", json={"step": "courier_unavailable", "courier": "Courier A"})
    ev_down = Quote.model_validate(client.get(f"/quotes/{q_a_id}").json())
    assert ev_down.status == "unavailable"

    # GET /quotes no longer returns expired or unavailable couriers
    after_events = client.get("/quotes", params={"area": "zarqa", "ready_at": READY_ISO}).json()
    assert after_events == []

    # Unknown quote ID -> 404
    assert client.get("/quotes/Q-DOESNOTEXIST").status_code == 404


def test_admin_reset_clears_scripted_quotes_events_and_clock(client: TestClient):
    client.post("/admin/events", json={"event": "freeze_clock", "now": FROZEN_NOW_ISO})
    client.post("/admin/events", json={"event": "courier_quotes", "area": "zarqa", "quotes": []})
    client.post("/admin/events", json={"event": "courier_unavailable", "courier": "Courier A"})

    assert client.get("/quotes", params={"area": "zarqa", "ready_at": READY_ISO}).json() == []

    reset_resp = client.post("/admin/events", json={"event": "reset"})
    assert reset_resp.status_code == 200 and reset_resp.json()["ok"] is True

    # After reset, default couriers for zarqa return again and Courier A is available
    quotes = client.get("/quotes", params={"area": "zarqa", "ready_at": READY_ISO, "now": FROZEN_NOW_ISO}).json()
    assert any(q["courier"] == "Courier A" for q in quotes)


def test_invalid_inputs_and_malformed_datetimes(client: TestClient):
    assert client.get("/quotes", params={"area": "zarqa", "ready_at": "not-a-date"}).status_code == 400
    assert client.get("/quotes", params={"area": "zarqa", "ready_at": "2026-12-11T16:30+03:00"}).status_code == 400
    assert client.get("/quotes", params={"area": "zarqa", "ready_at": READY_ISO, "now": "bad"}).status_code == 400
    assert client.post("/admin/events", json={"event": "unknown_op"}).status_code == 400
    assert client.post("/admin/events", json={"event": "freeze_clock", "now": "bad-clock"}).status_code == 400
    assert client.post("/admin/events", json={"event": "courier_quotes", "area": "invalid", "quotes": []}).status_code == 400


# ------------------------------------------------------------ POST /tasks & durability

def test_post_tasks_creation_idempotency_and_distinct_keys(client: TestClient):
    p1 = _sample_task_payload(idempotency_key="ORD-000001-v1-courier_task")
    r1 = client.post("/tasks", json=p1, headers={"Idempotency-Key": p1["idempotency_key"]})
    assert r1.status_code == 201
    task_id_1 = r1.json()["task_id"]
    assert task_id_1 == "CTSK-000001"

    # Repeat with same idempotency key -> exact same task_id
    r1_dup = client.post("/tasks", json=p1, headers={"Idempotency-Key": p1["idempotency_key"]})
    assert r1_dup.status_code == 200
    assert r1_dup.json()["task_id"] == task_id_1

    # Different idempotency key -> distinct task_id
    p2 = _sample_task_payload(idempotency_key="ORD-000002-v1-courier_task", order_id="ORD-000002")
    r2 = client.post("/tasks", json=p2, headers={"Idempotency-Key": p2["idempotency_key"]})
    assert r2.status_code == 201
    task_id_2 = r2.json()["task_id"]
    assert task_id_2 == "CTSK-000002"
    assert task_id_2 != task_id_1


def test_post_tasks_missing_or_mismatched_keys_and_invalid_payloads(client: TestClient):
    p = _sample_task_payload()

    # Missing header
    assert client.post("/tasks", json=p).status_code == 400

    # Header/body mismatch
    assert client.post("/tasks", json=p, headers={"Idempotency-Key": "DIFFERENT-KEY"}).status_code == 400

    # Missing body idempotency_key
    no_key = {k: v for k, v in p.items() if k != "idempotency_key"}
    assert client.post("/tasks", json=no_key, headers={"Idempotency-Key": "K1"}).status_code == 400

    # Unknown area in task payload
    bad_area = _sample_task_payload(idempotency_key="K-AREA", area="aqaba")
    assert client.post("/tasks", json=bad_area, headers={"Idempotency-Key": "K-AREA"}).status_code == 400

    # Malformed ready_at
    bad_dt = _sample_task_payload(idempotency_key="K-DT", ready_at="not-a-date")
    assert client.post("/tasks", json=bad_dt, headers={"Idempotency-Key": "K-DT"}).status_code == 400

    # Missing required outbox field (items) -> 422
    no_items = {k: v for k, v in p.items() if k != "items"}
    assert client.post("/tasks", json=no_items, headers={"Idempotency-Key": p["idempotency_key"]}).status_code == 422


def test_persistence_across_service_restart(sandbox_db: Path):
    # First app instance issues quote and creates task
    app1 = create_app(db_path=sandbox_db)
    with TestClient(app1) as c1:
        c1.post("/admin/events", json={"event": "freeze_clock", "now": FROZEN_NOW_ISO})
        quotes = c1.get("/quotes", params={"area": "zarqa", "ready_at": READY_ISO}).json()
        quote_id = quotes[0]["quote_id"]

        payload = _sample_task_payload(idempotency_key="ORD-RESTART-v1-courier_task", quote=quotes[0])
        r1 = c1.post("/tasks", json=payload, headers={"Idempotency-Key": payload["idempotency_key"]})
        assert r1.status_code == 201
        first_task_id = r1.json()["task_id"]

    # Simulated restart: brand-new FastAPI app pointing at the same SQLite DB
    app2 = create_app(db_path=sandbox_db)
    with TestClient(app2) as c2:
        # Issued quote still refreshes cleanly after restart
        refreshed = Quote.model_validate(c2.get(f"/quotes/{quote_id}").json())
        assert refreshed.quote_id == quote_id

        # Replaying POST /tasks returns exact same task_id and creates no duplicate
        r2 = c2.post("/tasks", json=payload, headers={"Idempotency-Key": payload["idempotency_key"]})
        assert r2.status_code == 200
        assert r2.json()["task_id"] == first_task_id

    conn = sqlite3.connect(sandbox_db)
    try:
        count = conn.execute("SELECT COUNT(*) FROM courier_tasks").fetchone()[0]
        assert count == 1
    finally:
        conn.close()


def test_concurrent_duplicate_task_requests_return_single_task(sandbox_db: Path):
    app = create_app(db_path=sandbox_db)
    payload = _sample_task_payload(idempotency_key="ORD-CONC-v1-courier_task")

    def _send_one(_idx: int) -> tuple[int, str]:
        with TestClient(app) as tc:
            resp = tc.post("/tasks", json=payload, headers={"Idempotency-Key": payload["idempotency_key"]})
            return resp.status_code, resp.json()["task_id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_send_one, range(8)))

    task_ids = {tid for _code, tid in results}
    statuses = [code for code, _tid in results]
    assert len(task_ids) == 1
    assert statuses.count(201) == 1
    assert statuses.count(200) == 7

    conn = sqlite3.connect(sandbox_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM courier_tasks").fetchone()[0] == 1
    finally:
        conn.close()


# ------------------------------------------------------------ Integration with HttpCourierClient & Outbox

def test_integration_with_http_courier_client_and_outbox_commit(conn, client: TestClient):
    # Configure deterministic clock & scripted quote in sandbox
    client.post("/admin/events", json={"event": "freeze_clock", "now": FROZEN_NOW_ISO})
    client.post(
        "/admin/events",
        json={
            "event": "courier_quotes",
            "area": "zarqa",
            "quotes": [
                {"courier": "Courier A", "fee_jod": 1.8, "travel_min": 35, "food_suitable": True, "available": True, "expires_in_min": 60}
            ],
        },
    )

    http_client = HttpCourierClient(
        base_url="http://courier.test",
        transport=_asgi_bridge_transport(client),
    )
    try:
        # 1. GET /quotes via real HttpCourierClient
        quotes = http_client.get_quotes("zarqa", datetime(2026, 12, 11, 16, 30), food=True, food_type="hot", now=NOW)
        assert len(quotes) == 1 and isinstance(quotes[0], Quote)
        quote = quotes[0]

        # 2. GET /quotes/{quote_id} via real HttpCourierClient
        refreshed = http_client.refresh_quote(quote.quote_id, now=NOW)
        assert refreshed.status == "available" and refreshed.quote_id == quote.quote_id

        # 3. Full Member 2 execute_approved_plan + make_courier_handler -> real POST /tasks
        req = OrderRequest(
            raw_text="بدي صينية كنافة ناعمة بكرا الساعة ستة توصيل للزرقا",
            items=[OrderItem(product_id="P02", qty=1)],
            area="zarqa",
            deadline=TOMORROW_6PM,
            fulfillment=Fulfillment.DELIVERY,
            fee_cap_jod=2.0,
        )
        oid, _ = db_orders.create_order(conn, req)
        rc = repo.check_resources(conn, req.items, ready_by=TOMORROW_6PM, now=NOW)
        slot = rc.feasible_slots[0]
        costs = repo.order_cost_inputs(conn, req.items)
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

        result = execute_approved_plan(
            conn,
            oid,
            1,
            saved.plan_hash,
            idempotency_key=f"{oid}-v1",
            handlers={"courier_task": make_courier_handler(http_client)},
            now=NOW,
        )
        assert result.status == "committed", result.message
        assert result.courier_task_id == "CTSK-000001"
        assert db_orders.get_order(conn, oid)["status"] == OrderStatus.COMMITTED

        # 4. Failed HTTP request raises CourierAPIError so Outbox can retry
        with pytest.raises(CourierAPIError) as exc_info:
            http_client.refresh_quote("Q-MISSING", now=NOW)
        assert exc_info.value.status_code == 404
    finally:
        http_client.close()
