"""Durable outbox for side effects after a commit (confirmation PDF, courier task).

The commit transaction only *enqueues* work. process_outbox() then runs each
task through a handler and records the result. A failed task stays pending
and is retried later with the same idempotency key, so retries never create
duplicates. The order stays `pending_execution` until every task of its
committed version is done: a partial failure is never shown as success.

Handler contract: handler(payload: dict) -> dict. payload always contains
"idempotency_key". The courier handler (members 1/3) must pass that key to
the courier API's POST /tasks and return {"task_id": ...}.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Callable

from contracts.constants import OrderStatus, PlanStatus
from db.audit import log_event
from db.connection import now_iso

Handler = Callable[[dict], dict]
MAX_ATTEMPTS = 5


def task_key(order_id: str, version: int, kind: str) -> str:
    return f"{order_id}-v{version}-{kind}"


def enqueue(conn: sqlite3.Connection, kind: str, order_id: str, version: int, payload: dict) -> str:
    """Add a task (ignored if the same key is already queued). Returns its idempotency key."""
    key = task_key(order_id, version, kind)
    ts = now_iso()
    conn.execute(
        """INSERT OR IGNORE INTO outbox (kind, order_id, payload_json, idempotency_key, status,
                                         attempts, created_at, updated_at)
           VALUES (?, ?, ?, ?, 'pending', 0, ?, ?)""",
        (kind, order_id, json.dumps(payload, ensure_ascii=False, default=str), key, ts, ts),
    )
    return key


def supersede_pending(conn: sqlite3.Connection, order_id: str, new_version: int) -> None:
    """Stop retrying tasks of older versions once an amendment is committed."""
    conn.execute(
        """UPDATE outbox SET status = 'failed', last_error = ?, updated_at = ?
           WHERE order_id = ? AND status = 'pending' AND idempotency_key NOT LIKE ?""",
        (f"superseded by v{new_version}", now_iso(), order_id, f"{order_id}-v{new_version}-%"),
    )


def list_outbox(conn: sqlite3.Connection, order_id: str | None = None) -> list[dict]:
    sql, params = "SELECT * FROM outbox", []
    if order_id:
        sql += " WHERE order_id = ?"
        params.append(order_id)
    rows = conn.execute(sql + " ORDER BY outbox_id", params)
    return [{**dict(r), "payload": json.loads(r["payload_json"]),
             "result": json.loads(r["result_json"]) if r["result_json"] else None} for r in rows]


def process_outbox(conn: sqlite3.Connection, handlers: dict[str, Handler],
                   order_id: str | None = None, max_attempts: int = MAX_ATTEMPTS) -> list[dict]:
    """Run pending tasks once. Returns one summary dict per task attempted."""
    sql = "SELECT * FROM outbox WHERE status = 'pending'"
    params: list = []
    if order_id:
        sql += " AND order_id = ?"
        params.append(order_id)
    rows = conn.execute(sql + " ORDER BY outbox_id", params).fetchall()

    summaries, touched = [], set()
    for row in rows:
        touched.add(row["order_id"])
        handler = handlers.get(row["kind"])
        if handler is None:
            conn.execute("UPDATE outbox SET last_error = ?, updated_at = ? WHERE outbox_id = ?",
                         (f"no handler registered for '{row['kind']}'", now_iso(), row["outbox_id"]))
            summaries.append({"key": row["idempotency_key"], "status": "pending", "error": "no handler"})
            continue

        payload = {**json.loads(row["payload_json"]), "idempotency_key": row["idempotency_key"]}
        attempts = row["attempts"] + 1
        try:
            result = handler(payload)
        except Exception as exc:  # any handler failure is recorded, never raised to the caller
            status = "failed" if attempts >= max_attempts else "pending"
            conn.execute(
                "UPDATE outbox SET status = ?, attempts = ?, last_error = ?, updated_at = ? WHERE outbox_id = ?",
                (status, attempts, f"{type(exc).__name__}: {exc}", now_iso(), row["outbox_id"]),
            )
            log_event(conn, "system", "outbox_task_error", order_id=row["order_id"],
                      details={"key": row["idempotency_key"], "attempt": attempts, "error": str(exc)})
            summaries.append({"key": row["idempotency_key"], "status": status, "error": str(exc)})
            continue

        conn.execute(
            """UPDATE outbox SET status = 'done', attempts = ?, last_error = NULL, result_json = ?, updated_at = ?
               WHERE outbox_id = ?""",
            (attempts, json.dumps(result, ensure_ascii=False, default=str), now_iso(), row["outbox_id"]),
        )
        log_event(conn, "system", "outbox_task_done", order_id=row["order_id"],
                  details={"key": row["idempotency_key"], "result": result})
        summaries.append({"key": row["idempotency_key"], "status": "done", "result": result})

    for oid in touched:
        refresh_execution_status(conn, oid)
    return summaries


def refresh_execution_status(conn: sqlite3.Connection, order_id: str) -> str | None:
    """pending_execution -> committed once every task of the committed version is done."""
    order = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    version = conn.execute(
        "SELECT MAX(version) FROM plans WHERE order_id = ? AND status = ?", (order_id, PlanStatus.COMMITTED)
    ).fetchone()[0]
    if order is None or version is None:
        return None
    statuses = [r["status"] for r in conn.execute(
        "SELECT status FROM outbox WHERE order_id = ? AND idempotency_key LIKE ?",
        (order_id, f"{order_id}-v{version}-%"))]
    if order["status"] == OrderStatus.PENDING_EXECUTION and statuses and all(s == "done" for s in statuses):
        conn.execute("UPDATE orders SET status = ?, updated_at = ? WHERE order_id = ?",
                     (OrderStatus.COMMITTED, now_iso(), order_id))
        log_event(conn, "system", "execution_completed", order_id=order_id, details={"version": version})
        return OrderStatus.COMMITTED
    return order["status"]
