"""Real HTTP client for the Courier Sandbox FastAPI service (Member 3).

Connects over HTTP (`httpx`) to `COURIER_API_URL` (from `.env`, default
`http://127.0.0.1:8001`). Conforms to `docs/AGENT_LOGISTICS_CONTRACT.md` and
`docs/BACKEND_API.md` (outbox handler contract).

Isolated behind `CourierClientProtocol` (defined in `agent/state.py`) so tests can
inject an `httpx.MockTransport` or in-memory test double while production always
makes real HTTP requests to the separate FastAPI process.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

import httpx
from dotenv import load_dotenv

from contracts.models import Quote
from db.outbox import Handler

DEFAULT_COURIER_API_URL = "http://127.0.0.1:8001"
DEFAULT_HTTP_TIMEOUT_SEC = 10.0


class CourierAPIError(Exception):
    """Raised when the courier HTTP service returns an error or is unreachable."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def courier_api_url() -> str:
    """Resolve `COURIER_API_URL` from environment / `.env`."""
    load_dotenv(override=False)
    return (os.environ.get("COURIER_API_URL") or DEFAULT_COURIER_API_URL).rstrip("/")


class HttpCourierClient:
    """Real HTTP client targeting Member 3's FastAPI courier sandbox."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SEC,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url or courier_api_url()).rstrip("/")
        self.timeout = timeout
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "HttpCourierClient":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def get_quotes(
        self,
        area: str,
        ready_at: datetime,
        *,
        food: bool = True,
        food_type: str | None = None,
        now: datetime | None = None,
    ) -> list[Quote]:
        """GET /quotes?area=...&ready_at=...&food=true[&food_type=...][&now=...]"""
        params: dict[str, Any] = {
            "area": area,
            "ready_at": _naive_iso(ready_at),
            "food": "true" if food else "false",
        }
        if food_type:
            params["food_type"] = food_type
        if now is not None:
            params["now"] = _naive_iso(now)

        try:
            resp = self._client.get("/quotes", params=params)
            resp.raise_for_status()
            body = resp.json()
        except httpx.HTTPStatusError as exc:
            raise CourierAPIError(
                f"GET /quotes failed: {exc}",
                status_code=exc.response.status_code,
            ) from exc
        except httpx.HTTPError as exc:
            raise CourierAPIError(f"GET /quotes failed: {exc}") from exc
        except ValueError as exc:
            raise CourierAPIError(f"GET /quotes returned invalid JSON: {exc}") from exc

        raw_quotes = body.get("quotes", []) if isinstance(body, dict) else body
        if not isinstance(raw_quotes, list):
            raise CourierAPIError("GET /quotes response must be a list of quotes or {'quotes': [...]}")
        return [Quote.model_validate(item) for item in raw_quotes]

    def refresh_quote(
        self,
        quote_id: str,
        *,
        now: datetime | None = None,
    ) -> Quote:
        """GET /quotes/{quote_id}[?now=...] — used during post-approval revalidation."""
        params: dict[str, Any] = {}
        if now is not None:
            params["now"] = _naive_iso(now)

        try:
            resp = self._client.get(f"/quotes/{quote_id}", params=params)
            resp.raise_for_status()
            body = resp.json()
        except httpx.HTTPStatusError as exc:
            raise CourierAPIError(
                f"GET /quotes/{quote_id} failed: {exc}",
                status_code=exc.response.status_code,
            ) from exc
        except httpx.HTTPError as exc:
            raise CourierAPIError(f"GET /quotes/{quote_id} failed: {exc}") from exc
        except ValueError as exc:
            raise CourierAPIError(f"GET /quotes/{quote_id} returned invalid JSON: {exc}") from exc

        return Quote.model_validate(body)

    def create_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /tasks with idempotency key. Returns {'task_id': ...}."""
        idempotency_key = payload.get("idempotency_key")
        if not idempotency_key:
            raise CourierAPIError("POST /tasks payload is missing 'idempotency_key'")

        headers = {"Idempotency-Key": str(idempotency_key)}
        try:
            resp = self._client.post("/tasks", json=payload, headers=headers)
            resp.raise_for_status()
            body = resp.json()
        except httpx.HTTPStatusError as exc:
            raise CourierAPIError(
                f"POST /tasks failed: {exc}",
                status_code=exc.response.status_code,
            ) from exc
        except httpx.HTTPError as exc:
            raise CourierAPIError(f"POST /tasks failed: {exc}") from exc
        except ValueError as exc:
            raise CourierAPIError(f"POST /tasks returned invalid JSON: {exc}") from exc

        if not isinstance(body, dict) or not body.get("task_id"):
            raise CourierAPIError("POST /tasks response missing required 'task_id'")
        return body


def make_courier_handler(client: HttpCourierClient | Any) -> Handler:
    """Build the `courier_task` outbox handler expected by `execution.commit.execute_approved_plan`.

    Contract (see `docs/BACKEND_API.md` & `db/outbox.py`):
    - Receives `payload` containing `idempotency_key`, `quote`, `area`, `ready_at`, `items`, etc.
    - Calls `POST /tasks` with the same `idempotency_key`.
    - Returns `{"task_id": "..."}` (and any additional metadata returned by the API).
    - Raises on failure so `db.outbox.process_outbox` keeps the task `pending` for retry.
    """
    def _handler(payload: dict[str, Any]) -> dict[str, Any]:
        result = client.create_task(payload)
        if "task_id" not in result or not result["task_id"]:
            raise CourierAPIError("courier task response did not include task_id")
        return result

    return _handler


def _naive_iso(dt: datetime) -> str:
    clean = dt.replace(tzinfo=None) if dt.tzinfo is not None else dt
    return clean.isoformat(timespec="minutes")
