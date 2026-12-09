"""Owner-side updates to kitchen state (member 2).

Used by the UI when the owner reports stock, and by the evaluation harness to
apply scripted events from the test cases (e.g. "an ingredient ran out").
"""

from __future__ import annotations

import sqlite3

from db.audit import log_event
from db.connection import now_iso, transaction


def set_on_hand(conn: sqlite3.Connection, ingredient_id: str, on_hand: float,
                actor: str = "owner", note: str = "") -> None:
    """Set the physical quantity of an ingredient. Cannot go below what is already reserved."""
    with transaction(conn):
        row = conn.execute("SELECT on_hand, reserved FROM stock WHERE ingredient_id = ?",
                           (ingredient_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown ingredient: {ingredient_id}")
        if on_hand < row["reserved"]:
            raise ValueError(f"{ingredient_id}: {on_hand} is below reserved {row['reserved']}")
        conn.execute("UPDATE stock SET on_hand = ?, updated_at = ? WHERE ingredient_id = ?",
                     (on_hand, now_iso(), ingredient_id))
        log_event(conn, actor, "stock_updated",
                  details={"ingredient_id": ingredient_id, "from": row["on_hand"], "to": on_hand, "note": note})
