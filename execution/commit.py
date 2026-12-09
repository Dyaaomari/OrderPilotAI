"""Durable execution of an approved plan: commit, then run the outbox.

This is the single function the agent's commit node calls after the owner
approved and the plan was revalidated:

    result = execute_approved_plan(conn, order_id, version, plan_hash,
                                   idempotency_key=f"{order_id}-v{version}",
                                   handlers={"courier_task": my_courier_handler})

result.status:
    "committed" reservations made, PDF written, courier task created (if delivery)
    "pending"   reservations made, but a PDF/courier task is still failing (retried later)
    "duplicate" already done with this key; the stored result, nothing repeated
    "failed"    not approved, or state changed: replan and ask for approval again
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from contracts.constants import OrderStatus
from contracts.models import CommitResult
from db.outbox import Handler, list_outbox, process_outbox
from db.reservations import commit_plan
from execution.pdf import generate_confirmation

DEFAULT_HANDLERS: dict[str, Handler] = {"pdf": generate_confirmation}


def execute_approved_plan(conn: sqlite3.Connection, order_id: str, plan_version: int, plan_hash: str,
                          idempotency_key: str, handlers: dict[str, Handler] | None = None,
                          now: datetime | None = None, actor: str = "agent") -> CommitResult:
    result = commit_plan(conn, order_id, plan_version, plan_hash, idempotency_key, now=now, actor=actor)
    if result.status == "failed":
        return result

    process_outbox(conn, {**DEFAULT_HANDLERS, **(handlers or {})}, order_id=order_id)
    return execution_status(conn, result)


def execution_status(conn: sqlite3.Connection, result: CommitResult) -> CommitResult:
    """Fill in PDF path / courier task id from the outbox and the order's real status."""
    prefix = f"{result.order_id}-v{result.plan_version}-"
    pdf_path = courier_task_id = None
    errors = []
    for task in list_outbox(conn, result.order_id):
        if not task["idempotency_key"].startswith(prefix):
            continue
        if task["status"] == "done" and task["result"]:
            pdf_path = task["result"].get("pdf_path", pdf_path)
            courier_task_id = task["result"].get("task_id", courier_task_id)
        elif task["status"] != "done":
            errors.append(f"{task['kind']}: {task['last_error'] or 'not run yet'}")

    order_status = conn.execute("SELECT status FROM orders WHERE order_id = ?", (result.order_id,)).fetchone()[0]
    update = {"pdf_path": pdf_path, "courier_task_id": courier_task_id}
    if result.status != "duplicate":
        update["status"] = "committed" if order_status == OrderStatus.COMMITTED else "pending"
        update["message"] = "done" if not errors else "pending: " + "; ".join(errors)
    return result.model_copy(update=update)
