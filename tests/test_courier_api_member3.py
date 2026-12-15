
from fastapi.testclient import TestClient

from courier_api.main import app

client = TestClient(app)


def setup_function():
    client.post("/admin/events", json={"step": "reset"})


def test_health_endpoint():
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_quotes_endpoint_returns_quotes_for_covered_area():
    response = client.get(
        "/quotes",
        params={
            "area": "zarqa",
            "ready_at": "2026-12-11T12:00",
            "now": "2026-12-10T08:00"
        }
    )

    assert response.status_code == 200
    assert isinstance(response.json(), list)
    assert len(response.json()) > 0


def test_unknown_area_is_rejected():
    response = client.get(
        "/quotes",
        params={
            "area": "unknown_area",
            "ready_at": "2026-12-11T12:00"
        }
    )

    assert response.status_code == 400  # sandbox reports bad client input as 400


def test_scripted_quotes_can_be_loaded():
    response = client.post(
        "/admin/events",
        json={
            "step": "courier_quotes",
            "area": "zarqa",
            "quotes": [
                {
                    "courier": "Test Courier",
                    "fee_jod": 1.25,
                    "travel_min": 20,
                    "food_suitable": True,
                    "available": True,
                    "expires_in_min": 60
                }
            ]
        }
    )

    assert response.status_code == 200
    assert response.json()["quotes_loaded"] == 1

    quotes = client.get(
        "/quotes",
        params={
            "area": "zarqa",
            "ready_at": "2026-12-11T12:00",
            "now": "2026-12-10T08:00"
        }
    ).json()

    assert len(quotes) == 1
    assert quotes[0]["courier"] == "Test Courier"
    assert quotes[0]["fee_jod"] == 1.25


def test_task_creation_is_idempotent():
    payload = {
        "idempotency_key": "ORDER-1-V1",
        "order_id": "ORDER-1",
        "version": 1,
        "area": "zarqa",
        "ready_at": "2026-12-11T12:00",
        "items": [{"product_id": "P01", "qty": 1}],
        "quote": {
            "quote_id": "Q1",
            "courier": "Courier A",
            "area": "zarqa",
            "fee_jod": 1.0,
            "pickup_at": "2026-12-11T12:00",
            "eta": "2026-12-11T12:30",
            "food_suitable": True,
            "expires_at": "2026-12-10T10:00"
        },
        "fulfillment": "delivery",
        "customer_ref": "C-0001"
    }

    first = client.post(
        "/tasks",
        json=payload,
        headers={"Idempotency-Key": "ORDER-1-V1"}
    )

    second = client.post(
        "/tasks",
        json=payload,
        headers={"Idempotency-Key": "ORDER-1-V1"}
    )

    assert first.status_code == 201   # created
    assert second.status_code == 200  # replay: nothing new created
    assert first.json()["task_id"] == second.json()["task_id"]


def test_idempotency_header_must_match_payload():
    payload = {
        "idempotency_key": "KEY-A",
        "order_id": "ORDER-1",
        "version": 1,
        "area": "zarqa",
        "ready_at": "2026-12-11T12:00",
        "items": [],
        "quote": {},
        "fulfillment": "delivery",
        "customer_ref": "C-0001"
    }

    response = client.post(
        "/tasks",
        json=payload,
        headers={"Idempotency-Key": "KEY-B"}
    )

    assert response.status_code == 400


def test_expired_and_unavailable_events():
    client.post(
        "/admin/events",
        json={
            "step": "courier_quotes",
            "area": "zarqa",
            "quotes": [
                {
                    "courier": "Courier A",
                    "fee_jod": 1.0,
                    "travel_min": 30,
                    "food_suitable": True,
                    "available": True,
                    "expires_in_min": 60
                }
            ]
        }
    )

    quotes = client.get(
        "/quotes",
        params={
            "area": "zarqa",
            "ready_at": "2026-12-11T12:00",
            "now": "2026-12-10T08:00"
        }
    ).json()

    quote_id = quotes[0]["quote_id"]

    client.post(
        "/admin/events",
        json={
            "step": "quote_expires",
            "courier": "Courier A"
        }
    )

    client.post(
        "/admin/events",
        json={
            "step": "courier_unavailable",
            "courier": "Courier A"
        }
    )

    refreshed = client.get(
        f"/quotes/{quote_id}",
        params={"now": "2026-12-10T08:01"}
    )

    assert refreshed.status_code == 200
    assert refreshed.json()["status"] == "unavailable"
