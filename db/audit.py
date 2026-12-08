"""Append-only audit log. The table rejects UPDATE and DELETE (see schema.sql)."""

from __future__ import annotations

import json
import sqlite3

from db.connection import now_iso


def log_event(conn: sqlite3.Connection, actor: str, action: str, *,
              order_id: str | None = None, plan_id: int | None = None,
              details: dict | None = None) -> int:
    """Record one event and return its audit_id. Runs inside the caller's transaction."""
    cur = conn.execute(
        "INSERT INTO audit_log (ts, actor, action, order_id, plan_id, details_json) VALUES (?, ?, ?, ?, ?, ?)",
        (now_iso(), actor, action, order_id, plan_id,
         json.dumps(details or {}, ensure_ascii=False, default=str)),
    )
    return cur.lastrowid


def list_events(conn: sqlite3.Connection, order_id: str | None = None, limit: int = 200) -> list[dict]:
    """Newest first; all events, or only one order's."""
    if order_id:
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE order_id = ? ORDER BY audit_id DESC LIMIT ?", (order_id, limit))
    else:
        rows = conn.execute("SELECT * FROM audit_log ORDER BY audit_id DESC LIMIT ?", (limit,))
    return [{**dict(r), "details": json.loads(r["details_json"])} for r in rows]
