
"""FastAPI courier sandbox. Run with: python -m uvicorn courier_api.main:app --port 8001"""
from __future__ import annotations
from datetime import datetime
from threading import RLock
from typing import Any
from uuid import uuid4
from fastapi import FastAPI, Header, HTTPException
from contracts.constants import AREAS
from contracts.models import Quote
from courier_api.quotes import build_quotes, refresh_quote_status

app = FastAPI(title="OrderPilot Courier Sandbox", version="1.0.0")
_lock = RLock()
_scripted_quotes: dict[str, list[dict]] = {}
_events: list[dict] = []
_frozen_now: datetime | None = None
_quotes_by_id: dict[str, Quote] = {}
_tasks_by_key: dict[str, dict] = {}


def _parse_now(value: str | None) -> datetime:
    if value:
        try:
            dt = datetime.fromisoformat(value)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid naive local datetime: {value}"
            ) from exc
        return dt.replace(tzinfo=None) if dt.tzinfo else dt
    return _frozen_now or datetime.now()


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "service": "courier-sandbox"}


@app.get("/quotes")
def get_quotes(
    area: str,
    ready_at: str,
    food: bool = True,
    food_type: str | None = None,
    now: str | None = None
) -> list[dict]:
    if area not in AREAS:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown area: {area}"
        )

    try:
        ready = datetime.fromisoformat(ready_at)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="ready_at must be YYYY-MM-DDTHH:MM"
        ) from exc

    ready = ready.replace(tzinfo=None) if ready.tzinfo else ready
    clock = _parse_now(now)

    with _lock:
        scripted = _scripted_quotes.get(area)

        quotes = build_quotes(
            area,
            ready,
            now=clock,
            food=food,
            food_type=food_type,
            scripted=scripted
        )

        result = []

        for quote in quotes:
            quote = refresh_quote_status(
                quote,
                now=clock,
                events=_events
            )

            _quotes_by_id[quote.quote_id] = quote
            result.append(quote.model_dump(mode="json"))

        return result


@app.get("/quotes/{quote_id}")
def refresh_quote(
    quote_id: str,
    now: str | None = None
) -> dict:
    clock = _parse_now(now)

    with _lock:
        quote = _quotes_by_id.get(quote_id)

        if quote is None:
            raise HTTPException(
                status_code=404,
                detail="Quote not found"
            )

        live = refresh_quote_status(
            quote,
            now=clock,
            events=_events
        )

        _quotes_by_id[quote_id] = live

        if live.status == "expired":
            raise HTTPException(
                status_code=410,
                detail="Quote expired"
            )

        if live.status == "unavailable":
            raise HTTPException(
                status_code=404,
                detail="Courier unavailable"
            )

        return live.model_dump(mode="json")


@app.post("/tasks", status_code=201)
def create_task(
    payload: dict[str, Any],
    idempotency_key: str | None = Header(
        default=None,
        alias="Idempotency-Key"
    )
) -> dict:
    key = idempotency_key or payload.get("idempotency_key")

    if not key or key != payload.get("idempotency_key"):
        raise HTTPException(
            status_code=400,
            detail="Idempotency-Key header must match payload.idempotency_key"
        )

    required = (
        "order_id",
        "version",
        "area",
        "ready_at",
        "items",
        "quote",
        "fulfillment",
        "customer_ref"
    )

    missing = [
        field for field in required
        if field not in payload
    ]

    if missing:
        raise HTTPException(
            status_code=422,
            detail={"missing_fields": missing}
        )

    with _lock:
        if key in _tasks_by_key:
            return _tasks_by_key[key]

        task = {
            "task_id": f"TASK-{uuid4().hex[:12].upper()}",
            "status": "accepted",
            "idempotency_key": key
        }

        _tasks_by_key[key] = task
        return task


@app.post("/admin/events")
def inject_event(body: dict[str, Any]) -> dict:
    """Load scripted offers, inject courier disruptions, or freeze the clock."""
    global _frozen_now

    step = (
        body.get("step")
        or body.get("event")
        or body.get("type")
    )

    with _lock:
        if step == "courier_quotes":
            area = body.get("area")

            if area not in AREAS:
                raise HTTPException(
                    status_code=422,
                    detail=f"Unknown area: {area}"
                )

            quotes = body.get("quotes", [])

            if not isinstance(quotes, list):
                raise HTTPException(
                    status_code=422,
                    detail="quotes must be a list"
                )

            _scripted_quotes[area] = quotes

            return {
                "ok": True,
                "area": area,
                "quotes_loaded": len(quotes)
            }

        if step in ("quote_expires", "courier_unavailable"):
            if not body.get("courier"):
                raise HTTPException(
                    status_code=422,
                    detail="courier is required"
                )

            _events.append(dict(body))

            return {
                "ok": True,
                "event": step,
                "courier": body["courier"]
            }

        if step in ("clock_freeze", "freeze_clock") or "now" in body:
            try:
                _frozen_now = datetime.fromisoformat(
                    str(body.get("now"))
                )

                _frozen_now = (
                    _frozen_now.replace(tzinfo=None)
                    if _frozen_now.tzinfo
                    else _frozen_now
                )

            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=422,
                    detail="now must be a naive local ISO datetime"
                ) from exc

            return {
                "ok": True,
                "now": _frozen_now.isoformat(timespec="minutes")
            }

        if step == "reset":
            _scripted_quotes.clear()
            _events.clear()
            _quotes_by_id.clear()
            _tasks_by_key.clear()
            _frozen_now = None

            return {
                "ok": True,
                "reset": True
            }

        raise HTTPException(
            status_code=422,
            detail=(
                "Unsupported event. Use courier_quotes, "
                "quote_expires, courier_unavailable, "
                "clock_freeze, or reset."
            )
        )
