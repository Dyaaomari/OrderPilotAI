"""Courier Sandbox FastAPI service for OrderPilot AI (Member 3).

Runs as a separate local HTTP service (default port 8001, `COURIER_API_URL`):
    uvicorn courier_api.main:app --host 127.0.0.1 --port 8001

Features:
- Deterministic quote computation from synthetic courier profiles or scripted
  evaluation quotes loaded via `POST /admin/events`.
- Dedicated SQLite persistence (`$COURIER_SANDBOX_DB`, default
  `data/courier_sandbox.db` — strictly separate from the kitchen DB).
- Concurrency-safe, idempotent `POST /tasks` using `UNIQUE (idempotency_key)`
  and `BEGIN IMMEDIATE` transactions.
- Zero global mutable state across app instances (`create_app(db_path=...)`).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Literal

from fastapi import FastAPI, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from contracts.constants import AREAS, FoodType
from contracts.models import Quote, money

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SANDBOX_DB_PATH = PROJECT_ROOT / "data" / "courier_sandbox.db"

_VALID_FOOD_TYPES = {ft.value for ft in FoodType}

# Synthetic default courier fleet (used when no scripted quotes are injected for an area).
# No real companies; fees and travel times are computed deterministically from area distance_km.
_DEFAULT_COURIERS: tuple[dict[str, Any], ...] = (
    {
        "courier": "Courier A",
        "areas": {
            "amman_jubeiha", "amman_khalda", "amman_sweifieh", "amman_downtown",
            "amman_marka", "russeifa", "salt", "zarqa", "madaba",
        },
        "base_fee": 0.80,
        "per_km_fee": 0.04,
        "base_min": 15,
        "min_per_km": 2.0,
        "food_suitable": True,
        "expires_in_min": 60,
    },
    {
        "courier": "Courier B",
        "areas": {
            "amman_jubeiha", "amman_khalda", "amman_sweifieh", "amman_downtown",
            "amman_marka", "russeifa", "salt", "zarqa",
        },
        "base_fee": 0.60,
        "per_km_fee": 0.035,
        "base_min": 15,
        "min_per_km": 2.1,
        "food_suitable": False,  # ambient only (no insulated bag / cooler)
        "expires_in_min": 45,
    },
    {
        "courier": "Courier C",
        "areas": {
            "amman_jubeiha", "amman_khalda", "amman_sweifieh", "amman_downtown",
            "amman_marka", "russeifa", "salt", "zarqa", "madaba",
        },
        "base_fee": 1.10,
        "per_km_fee": 0.055,
        "base_min": 12,
        "min_per_km": 1.8,
        "food_suitable": True,
        "expires_in_min": 90,
    },
    {
        "courier": "Courier D",
        "areas": {
            "amman_jubeiha", "amman_khalda", "amman_sweifieh", "amman_downtown",
            "amman_marka", "russeifa", "salt", "zarqa", "madaba",
        },
        "base_fee": 0.95,
        "per_km_fee": 0.045,
        "base_min": 15,
        "min_per_km": 1.9,
        "food_suitable": True,
        "expires_in_min": 60,
    },
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sandbox_config (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS scripted_areas (
    area        TEXT PRIMARY KEY,
    quotes_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS courier_events (
    courier     TEXT PRIMARY KEY,
    expired     INTEGER NOT NULL DEFAULT 0,
    unavailable INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS issued_quotes (
    quote_id      TEXT PRIMARY KEY,
    courier       TEXT NOT NULL,
    area          TEXT NOT NULL,
    fee_jod       REAL NOT NULL,
    pickup_at     TEXT NOT NULL,
    eta           TEXT NOT NULL,
    food_suitable INTEGER NOT NULL,
    expires_at    TEXT NOT NULL,
    version       INTEGER NOT NULL,
    status        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS courier_tasks (
    task_seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         TEXT NOT NULL UNIQUE,
    idempotency_key TEXT NOT NULL UNIQUE,
    order_id        TEXT NOT NULL,
    version         INTEGER NOT NULL,
    area            TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    created_at      TEXT NOT NULL
);
"""


# ------------------------------------------------------------ datetime & ID helpers

def resolve_sandbox_db_path(db_path: str | Path | None = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    env_path = (os.environ.get("COURIER_SANDBOX_DB") or "").strip()
    return Path(env_path) if env_path else DEFAULT_SANDBOX_DB_PATH


def _parse_naive_iso(value: str, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}: must be an ISO datetime string")
    raw = value.strip()
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Malformed {field_name} datetime '{value}'") from exc
    if dt.tzinfo is not None:
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} must be a naive local Jordan ISO datetime without timezone",
        )
    return dt


def _fmt_dt(dt: datetime) -> str:
    clean = dt.replace(tzinfo=None) if dt.tzinfo is not None else dt
    return clean.isoformat(timespec="minutes")


def _deterministic_quote_id(
    area: str,
    courier: str,
    pickup_at: datetime,
    eta: datetime,
    fee_jod: float,
    expires_at: datetime,
) -> str:
    canonical = (
        f"{area}|{courier}|{_fmt_dt(pickup_at)}|{_fmt_dt(eta)}|"
        f"{money(fee_jod):.3f}|{_fmt_dt(expires_at)}"
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12].upper()
    return f"Q-{digest}"


# ------------------------------------------------------------ request models

class ScriptedQuoteSpec(BaseModel):
    courier: str = Field(min_length=1)
    fee_jod: float = Field(ge=0.0)
    travel_min: int = Field(ge=0)
    food_suitable: bool = True
    available: bool = True
    expires_in_min: int = 60


class TaskPayload(BaseModel):
    """Validates Outbox payload fields while preserving all extra outbox keys."""

    model_config = ConfigDict(extra="allow")

    idempotency_key: str = Field(min_length=1)
    order_id: str = Field(min_length=1)
    version: int = Field(ge=1)
    area: str = Field(min_length=1)
    ready_at: str = Field(min_length=1)
    items: list[dict[str, Any]] = Field(min_length=1)
    quote: Quote
    fulfillment: Literal["delivery"] = "delivery"


class AdminEventRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    event: str | None = None
    step: str | None = None
    area: str | None = None
    quotes: list[ScriptedQuoteSpec] | None = None
    courier: str | None = None
    quote_id: str | None = None
    now: str | None = None
    clear_tasks: bool = True


# ------------------------------------------------------------ dedicated SQLite store

class CourierSandboxStore:
    """Isolated, thread-safe SQLite store for one Courier Sandbox app instance."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = resolve_sandbox_db_path(db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 10000")
        return conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA_SQL)
        finally:
            conn.close()

    # ---------------- clock ----------------

    def get_frozen_now(self) -> datetime | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT value FROM sandbox_config WHERE key = 'frozen_now'"
            ).fetchone()
            if not row or not row["value"]:
                return None
            return datetime.fromisoformat(row["value"])
        finally:
            conn.close()

    def set_frozen_now(self, now: datetime | None) -> None:
        with self._transaction() as conn:
            if now is None:
                conn.execute("DELETE FROM sandbox_config WHERE key = 'frozen_now'")
            else:
                conn.execute(
                    "INSERT INTO sandbox_config (key, value) VALUES ('frozen_now', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (_fmt_dt(now),),
                )

    def current_clock(self, explicit_now: datetime | None = None) -> datetime:
        if explicit_now is not None:
            return explicit_now
        frozen = self.get_frozen_now()
        if frozen is not None:
            return frozen
        return datetime.now().replace(tzinfo=None, second=0, microsecond=0)

    # ---------------- admin state ----------------

    def set_scripted_quotes(self, area: str, quotes: list[dict[str, Any]]) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO scripted_areas (area, quotes_json) VALUES (?, ?) "
                "ON CONFLICT(area) DO UPDATE SET quotes_json = excluded.quotes_json",
                (area, json.dumps(quotes, ensure_ascii=False)),
            )

    def get_scripted_quotes(self, area: str) -> list[dict[str, Any]] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT quotes_json FROM scripted_areas WHERE area = ?", (area,)
            ).fetchone()
            if row is None:
                return None
            return json.loads(row["quotes_json"])
        finally:
            conn.close()

    def mark_quote_expired(
        self,
        *,
        courier: str | None = None,
        quote_id: str | None = None,
        now: datetime | None = None,
    ) -> None:
        effective_now = self.current_clock(now)
        with self._transaction() as conn:
            if courier:
                conn.execute(
                    "INSERT INTO courier_events (courier, expired, unavailable) VALUES (?, 1, 0) "
                    "ON CONFLICT(courier) DO UPDATE SET expired = 1",
                    (courier,),
                )
                conn.execute(
                    "UPDATE issued_quotes "
                    "SET expires_at = CASE WHEN expires_at > ? THEN ? ELSE expires_at END, "
                    "    status = CASE WHEN status = 'unavailable' THEN 'unavailable' ELSE 'expired' END "
                    "WHERE courier = ?",
                    (_fmt_dt(effective_now), _fmt_dt(effective_now), courier),
                )
            if quote_id:
                conn.execute(
                    "UPDATE issued_quotes "
                    "SET expires_at = CASE WHEN expires_at > ? THEN ? ELSE expires_at END, "
                    "    status = CASE WHEN status = 'unavailable' THEN 'unavailable' ELSE 'expired' END "
                    "WHERE quote_id = ?",
                    (_fmt_dt(effective_now), _fmt_dt(effective_now), quote_id),
                )

    def mark_courier_unavailable(self, courier: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO courier_events (courier, expired, unavailable) VALUES (?, 0, 1) "
                "ON CONFLICT(courier) DO UPDATE SET unavailable = 1",
                (courier,),
            )
            conn.execute(
                "UPDATE issued_quotes SET status = 'unavailable' WHERE courier = ?",
                (courier,),
            )

    def get_courier_flags(self, courier: str) -> tuple[bool, bool]:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT expired, unavailable FROM courier_events WHERE courier = ?",
                (courier,),
            ).fetchone()
            if row is None:
                return False, False
            return bool(row["expired"]), bool(row["unavailable"])
        finally:
            conn.close()

    def reset(self, *, clear_tasks: bool = True) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM sandbox_config")
            conn.execute("DELETE FROM scripted_areas")
            conn.execute("DELETE FROM courier_events")
            conn.execute("DELETE FROM issued_quotes")
            if clear_tasks:
                conn.execute("DELETE FROM courier_tasks")

    # ---------------- quotes ----------------

    def issue_quotes(
        self,
        *,
        area: str,
        ready_at: datetime,
        food: bool,
        food_type: str | None,
        now: datetime,
    ) -> list[Quote]:
        scripted = self.get_scripted_quotes(area)
        raw_specs: list[dict[str, Any]]
        if scripted is not None:
            raw_specs = scripted
        else:
            km = AREAS[area]["distance_km"]
            raw_specs = []
            for cfg in _DEFAULT_COURIERS:
                if area not in cfg["areas"]:
                    continue
                fee = money(cfg["base_fee"] + cfg["per_km_fee"] * km)
                travel_min = min(90, int(round(cfg["base_min"] + cfg["min_per_km"] * km)))
                raw_specs.append(
                    {
                        "courier": cfg["courier"],
                        "fee_jod": fee,
                        "travel_min": travel_min,
                        "food_suitable": cfg["food_suitable"],
                        "available": True,
                        "expires_in_min": cfg["expires_in_min"],
                    }
                )

        if not raw_specs:
            return []

        # Preserve raw `food_suitable` visibility on all available quotes so
        # Member 3's deterministic validator can enforce food safety and record
        # `ReasonCode.NOT_FOOD_SAFE`.
        _ = (food, food_type)

        # Build Quote objects and persist all issued quotes for deterministic GET /quotes/{id}
        issued: list[Quote] = []
        filtered: list[Quote] = []
        with self._transaction() as conn:
            for spec in raw_specs:
                courier = spec["courier"]
                ev_row = conn.execute(
                    "SELECT expired, unavailable FROM courier_events WHERE courier = ?",
                    (courier,),
                ).fetchone()
                ev_expired = bool(ev_row["expired"]) if ev_row else False
                ev_unavailable = bool(ev_row["unavailable"]) if ev_row else False

                fee_jod = money(float(spec["fee_jod"]))
                travel_min = int(spec["travel_min"])
                food_suitable = bool(spec["food_suitable"])
                available = bool(spec.get("available", True))
                expires_in_min = int(spec.get("expires_in_min", 60))

                pickup_at = ready_at
                eta = ready_at + timedelta(minutes=travel_min)
                expires_at = now + timedelta(minutes=expires_in_min)
                if ev_expired and expires_at > now:
                    expires_at = now

                if ev_unavailable or not available:
                    status: Literal["available", "expired", "unavailable"] = "unavailable"
                elif ev_expired or expires_at <= now:
                    status = "expired"
                else:
                    status = "available"

                quote_id = _deterministic_quote_id(
                    area, courier, pickup_at, eta, fee_jod, expires_at
                )
                quote = Quote(
                    quote_id=quote_id,
                    courier=courier,
                    area=area,
                    fee_jod=fee_jod,
                    pickup_at=pickup_at,
                    eta=eta,
                    food_suitable=food_suitable,
                    expires_at=expires_at,
                    version=1,
                    status=status,
                )
                issued.append(quote)
                conn.execute(
                    """INSERT INTO issued_quotes (
                           quote_id, courier, area, fee_jod, pickup_at, eta,
                           food_suitable, expires_at, version, status
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(quote_id) DO UPDATE SET
                           expires_at = excluded.expires_at,
                           status = excluded.status""",
                    (
                        quote.quote_id,
                        quote.courier,
                        quote.area,
                        quote.fee_jod,
                        _fmt_dt(quote.pickup_at),
                        _fmt_dt(quote.eta),
                        int(quote.food_suitable),
                        _fmt_dt(quote.expires_at),
                        quote.version,
                        quote.status,
                    ),
                )

                if status != "available":
                    continue
                filtered.append(quote)

        filtered.sort(key=lambda q: (money(q.fee_jod), q.eta, q.quote_id))
        return filtered

    def refresh_quote(self, quote_id: str, *, now: datetime) -> Quote | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM issued_quotes WHERE quote_id = ?", (quote_id,)
            ).fetchone()
            if row is None:
                return None

            ev_row = conn.execute(
                "SELECT expired, unavailable FROM courier_events WHERE courier = ?",
                (row["courier"],),
            ).fetchone()
            ev_expired = bool(ev_row["expired"]) if ev_row else False
            ev_unavailable = bool(ev_row["unavailable"]) if ev_row else False

            expires_at = datetime.fromisoformat(row["expires_at"])
            if ev_expired and expires_at > now:
                expires_at = now

            stored_status = row["status"]
            if ev_unavailable or stored_status == "unavailable":
                status: Literal["available", "expired", "unavailable"] = "unavailable"
            elif ev_expired or stored_status == "expired" or expires_at <= now:
                status = "expired"
            else:
                status = "available"

            return Quote(
                quote_id=row["quote_id"],
                courier=row["courier"],
                area=row["area"],
                fee_jod=money(float(row["fee_jod"])),
                pickup_at=datetime.fromisoformat(row["pickup_at"]),
                eta=datetime.fromisoformat(row["eta"]),
                food_suitable=bool(row["food_suitable"]),
                expires_at=expires_at,
                version=int(row["version"]),
                status=status,
            )
        finally:
            conn.close()

    # ---------------- tasks (durable & concurrency-safe idempotency) ----------------

    def create_or_get_task(
        self,
        *,
        idempotency_key: str,
        order_id: str,
        version: int,
        area: str,
        payload: dict[str, Any],
        now: datetime,
    ) -> tuple[str, bool]:
        """Persist task idempotently under BEGIN IMMEDIATE. Returns (task_id, created)."""
        with self._transaction() as conn:
            existing = conn.execute(
                "SELECT task_id FROM courier_tasks WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                return existing["task_id"], False

            max_seq = conn.execute(
                "SELECT COALESCE(MAX(task_seq), 0) FROM courier_tasks"
            ).fetchone()[0]
            task_id = f"CTSK-{int(max_seq) + 1:06d}"

            try:
                conn.execute(
                    """INSERT INTO courier_tasks (
                           task_id, idempotency_key, order_id, version, area, payload_json, created_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        task_id,
                        idempotency_key,
                        order_id,
                        version,
                        area,
                        json.dumps(payload, ensure_ascii=False, default=str),
                        _fmt_dt(now),
                    ),
                )
                return task_id, True
            except sqlite3.IntegrityError:
                winner = conn.execute(
                    "SELECT task_id FROM courier_tasks WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if winner is not None:
                    return winner["task_id"], False
                raise


# ------------------------------------------------------------ FastAPI application factory

def create_app(db_path: str | Path | None = None) -> FastAPI:
    """Create an isolated FastAPI Courier Sandbox application backed by its own SQLite DB."""
    application = FastAPI(
        title="OrderPilot AI - Courier Sandbox",
        version="0.1.0",
    )
    application.state.db_path = db_path
    application.state.store = None
    init_lock = threading.Lock()

    def _get_store() -> CourierSandboxStore:
        if application.state.store is None:
            with init_lock:
                if application.state.store is None:
                    application.state.store = CourierSandboxStore(db_path=application.state.db_path)
        return application.state.store

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "courier-sandbox"}

    @application.get("/quotes", response_model=list[Quote])
    def get_quotes(
        area: str = Query(..., description="Delivery area key from contracts.constants.AREAS"),
        ready_at: str = Query(..., description="Naive local ISO datetime when food is ready"),
        food: bool = Query(True, description="Whether order requires food-safe courier handling"),
        food_type: str | None = Query(None, description="Optional food_type: hot | chilled | ambient"),
        now: str | None = Query(None, description="Optional naive local ISO reference clock"),
    ) -> list[Quote]:
        if area not in AREAS:
            raise HTTPException(status_code=400, detail=f"Unknown delivery area '{area}'")
        if food_type is not None and food_type not in _VALID_FOOD_TYPES:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid food_type '{food_type}'. Expected one of {sorted(_VALID_FOOD_TYPES)}",
            )

        ready_at_dt = _parse_naive_iso(ready_at, "ready_at")
        explicit_now = _parse_naive_iso(now, "now") if now is not None else None
        store = _get_store()
        effective_now = store.current_clock(explicit_now)

        return store.issue_quotes(
            area=area,
            ready_at=ready_at_dt,
            food=food,
            food_type=food_type,
            now=effective_now,
        )

    @application.get("/quotes/{quote_id}", response_model=Quote)
    def get_quote(
        quote_id: str,
        now: str | None = Query(None, description="Optional naive local ISO reference clock"),
    ) -> Quote:
        explicit_now = _parse_naive_iso(now, "now") if now is not None else None
        store = _get_store()
        effective_now = store.current_clock(explicit_now)

        quote = store.refresh_quote(quote_id, now=effective_now)
        if quote is None:
            raise HTTPException(status_code=404, detail=f"Quote '{quote_id}' not found")
        return quote

    @application.post("/tasks")
    def create_task(
        body: dict[str, Any],
        response: Response,
        idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, str]:
        if not idempotency_key_header or not idempotency_key_header.strip():
            raise HTTPException(status_code=400, detail="Missing required 'Idempotency-Key' header")

        raw_body_key = body.get("idempotency_key") if isinstance(body, dict) else None
        if not isinstance(raw_body_key, str) or not raw_body_key.strip():
            raise HTTPException(status_code=400, detail="Missing required 'idempotency_key' in request body")

        header_key = idempotency_key_header.strip()
        body_key = raw_body_key.strip()
        if header_key != body_key:
            raise HTTPException(
                status_code=400,
                detail="Idempotency-Key header does not match body idempotency_key",
            )

        try:
            validated = TaskPayload.model_validate(body)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.errors()) from exc

        if validated.area not in AREAS:
            raise HTTPException(status_code=400, detail=f"Unknown delivery area '{validated.area}'")
        _parse_naive_iso(validated.ready_at, "ready_at")

        store = _get_store()
        try:
            task_id, created = store.create_or_get_task(
                idempotency_key=body_key,
                order_id=validated.order_id,
                version=validated.version,
                area=validated.area,
                payload=body,
                now=store.current_clock(),
            )
        except sqlite3.Error as exc:
            raise HTTPException(
                status_code=500, detail=f"Task persistence failed: {exc}"
            ) from exc

        response.status_code = 201 if created else 200
        return {"task_id": task_id}

    @application.post("/admin/events")
    def admin_events(req: AdminEventRequest) -> dict[str, Any]:
        store = _get_store()
        event_name = (req.event or req.step or "").strip().lower()
        if not event_name:
            raise HTTPException(status_code=400, detail="Missing 'event' (or 'step') field")

        if event_name == "reset":
            store.reset(clear_tasks=req.clear_tasks)
            if req.now is not None:
                store.set_frozen_now(_parse_naive_iso(req.now, "now"))
            return {"ok": True, "event": "reset", "clear_tasks": req.clear_tasks}

        if event_name in ("freeze_clock", "clock_freeze", "set_clock"):
            frozen_dt = _parse_naive_iso(req.now, "now") if req.now is not None else None
            store.set_frozen_now(frozen_dt)
            return {
                "ok": True,
                "event": "freeze_clock",
                "now": _fmt_dt(frozen_dt) if frozen_dt else None,
            }

        if event_name == "courier_quotes":
            if not req.area or req.area not in AREAS:
                raise HTTPException(status_code=400, detail=f"Unknown delivery area '{req.area}'")
            if req.quotes is None:
                raise HTTPException(status_code=400, detail="'quotes' list is required for courier_quotes")
            if req.now is not None:
                store.set_frozen_now(_parse_naive_iso(req.now, "now"))
            serialized = [q.model_dump(mode="json") for q in req.quotes]
            store.set_scripted_quotes(req.area, serialized)
            return {
                "ok": True,
                "event": "courier_quotes",
                "area": req.area,
                "count": len(serialized),
                "quotes_loaded": len(serialized),
            }

        if event_name == "quote_expires":
            if not req.courier and not req.quote_id:
                raise HTTPException(
                    status_code=400, detail="'courier' or 'quote_id' is required for quote_expires"
                )
            explicit_now = _parse_naive_iso(req.now, "now") if req.now is not None else None
            store.mark_quote_expired(courier=req.courier, quote_id=req.quote_id, now=explicit_now)
            return {
                "ok": True,
                "event": "quote_expires",
                "courier": req.courier,
                "quote_id": req.quote_id,
            }

        if event_name == "courier_unavailable":
            if not req.courier:
                raise HTTPException(status_code=400, detail="'courier' is required for courier_unavailable")
            store.mark_courier_unavailable(req.courier)
            return {"ok": True, "event": "courier_unavailable", "courier": req.courier}

        raise HTTPException(status_code=400, detail=f"Unsupported admin event '{event_name}'")

    return application


app = create_app()
