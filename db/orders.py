"""Orders, plan versions and owner decisions (member 2).

Flow: create_order -> save_plan (proposed) -> record_decision
      approve -> commit (db/reservations.py) | edit -> new plan version | reject -> closed / escalated
Every state change writes an audit_log row in the same transaction.
"""

from __future__ import annotations

import json
import sqlite3

from contracts.constants import Decision, OrderStatus, PlanStatus
from contracts.models import ApprovalDecision, OrderRequest, Plan
from db.audit import log_event
from db.connection import now_iso, transaction


class OrderError(Exception):
    """Base class for refused order/plan operations."""


class NotFound(OrderError):
    pass


class ApprovalMismatch(OrderError):
    """The decision does not match the exact plan version the owner was shown."""


class InvalidState(OrderError):
    pass


def _iso(value) -> str | None:
    return value.isoformat(timespec="minutes") if value else None


# ------------------------------------------------------------------ orders

def create_order(conn: sqlite3.Connection, req: OrderRequest, idempotency_key: str | None = None,
                 actor: str = "agent") -> tuple[str, bool]:
    """Store a new order. Returns (order_id, created).

    The same idempotency_key returns the existing order with created=False,
    so a repeated message never creates a duplicate order.
    """
    with transaction(conn):
        if idempotency_key:
            row = conn.execute("SELECT order_id FROM orders WHERE idempotency_key = ?",
                               (idempotency_key,)).fetchone()
            if row:
                log_event(conn, actor, "duplicate_order_ignored", order_id=row["order_id"],
                          details={"idempotency_key": idempotency_key})
                return row["order_id"], False

        next_no = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] + 1
        order_id = f"ORD-{next_no:06d}"
        status = OrderStatus.NEEDS_CLARIFICATION if req.missing_fields else OrderStatus.DRAFT
        ts = now_iso()
        conn.execute(
            """INSERT INTO orders (order_id, customer_ref, raw_text, status, version, area, deadline,
                                   fulfillment, fee_cap_jod, budget_jod, idempotency_key, created_at, updated_at)
               VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (order_id, req.customer_ref, req.raw_text, status, req.area, _iso(req.deadline),
             req.fulfillment, req.fee_cap_jod, req.budget_jod, idempotency_key, ts, ts),
        )
        _replace_items(conn, order_id, req)
        log_event(conn, actor, "order_created", order_id=order_id,
                  details=req.model_dump(mode="json", exclude={"raw_text"}))
    return order_id, True


def amend_order(conn: sqlite3.Connection, order_id: str, req: OrderRequest, actor: str = "agent") -> int:
    """Change an order's terms. Bumps the version and supersedes open plans.

    Existing reservations stay active: only an approved, committed amendment
    replaces them (see reservations.commit_plan).
    """
    with transaction(conn):
        order = _order_row(conn, order_id)
        new_version = order["version"] + 1
        if _has_active_reservations(conn, order_id):
            status = order["status"]
        else:
            status = OrderStatus.NEEDS_CLARIFICATION if req.missing_fields else OrderStatus.DRAFT
        conn.execute(
            """UPDATE orders SET version = ?, area = ?, deadline = ?, fulfillment = ?, fee_cap_jod = ?,
                                 budget_jod = ?, status = ?, updated_at = ?
               WHERE order_id = ?""",
            (new_version, req.area, _iso(req.deadline), req.fulfillment, req.fee_cap_jod,
             req.budget_jod, status, now_iso(), order_id),
        )
        _replace_items(conn, order_id, req)
        conn.execute(
            "UPDATE plans SET status = ? WHERE order_id = ? AND status IN (?, ?)",
            (PlanStatus.SUPERSEDED, order_id, PlanStatus.PROPOSED, PlanStatus.APPROVED),
        )
        log_event(conn, actor, "order_amended", order_id=order_id,
                  details={"from_version": order["version"], "to_version": new_version,
                           **req.model_dump(mode="json", exclude={"raw_text"})})
    return new_version


def set_order_status(conn: sqlite3.Connection, order_id: str, status: OrderStatus,
                     actor: str = "agent", note: str = "") -> None:
    with transaction(conn):
        _order_row(conn, order_id)
        conn.execute("UPDATE orders SET status = ?, updated_at = ? WHERE order_id = ?",
                     (status, now_iso(), order_id))
        log_event(conn, actor, "order_status_changed", order_id=order_id,
                  details={"status": status, "note": note})


def get_order(conn: sqlite3.Connection, order_id: str) -> dict:
    order = dict(_order_row(conn, order_id))
    order["items"] = [dict(r) for r in conn.execute(
        """SELECT oi.product_id, p.name_ar, p.name_en, oi.qty
           FROM order_items oi JOIN products p USING (product_id)
           WHERE oi.order_id = ? ORDER BY oi.product_id""", (order_id,))]
    return order


def get_order_context(conn: sqlite3.Connection, order_id: str) -> dict:
    """Order context tool: the order, its latest plan and active reservations."""
    order = get_order(conn, order_id)
    latest = get_plan(conn, order_id)
    order["latest_plan"] = (
        {"plan_id": latest[0], "status": latest[1], "plan": latest[2].model_dump(mode="json")}
        if latest else None
    )
    order["active_reservations"] = [dict(r) for r in conn.execute(
        "SELECT * FROM reservations WHERE order_id = ? AND status = 'active'", (order_id,))]
    return order


def list_orders(conn: sqlite3.Connection, status: str | None = None, limit: int = 100) -> list[dict]:
    sql = "SELECT * FROM orders"
    params: list = []
    if status:
        sql += " WHERE status = ?"
        params.append(status)
    sql += " ORDER BY created_at DESC, order_id DESC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in conn.execute(sql, params)]


# ------------------------------------------------------------------ plans

def save_plan(conn: sqlite3.Connection, plan: Plan, actor: str = "agent") -> tuple[int, Plan]:
    """Store a proposed plan version and put the order in awaiting_approval.

    The plan hash is computed here if missing; a wrong hash is refused.
    Older open plans of the order become superseded. Returns (plan_id, plan).
    """
    if not plan.plan_hash:
        plan = plan.with_hash()
    elif plan.plan_hash != plan.compute_hash():
        raise ApprovalMismatch("plan_hash does not match plan contents")

    with transaction(conn):
        _order_row(conn, plan.order_id)
        if conn.execute("SELECT 1 FROM plans WHERE order_id = ? AND version = ?",
                        (plan.order_id, plan.version)).fetchone():
            raise InvalidState(f"plan version {plan.version} already exists for {plan.order_id}")
        conn.execute(
            "UPDATE plans SET status = ? WHERE order_id = ? AND status IN (?, ?)",
            (PlanStatus.SUPERSEDED, plan.order_id, PlanStatus.PROPOSED, PlanStatus.APPROVED),
        )
        cur = conn.execute(
            """INSERT INTO plans (order_id, version, payload_json, plan_hash, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (plan.order_id, plan.version, plan.model_dump_json(), plan.plan_hash,
             PlanStatus.PROPOSED, now_iso()),
        )
        plan_id = cur.lastrowid
        if not _has_active_reservations(conn, plan.order_id):
            conn.execute("UPDATE orders SET status = ?, updated_at = ? WHERE order_id = ?",
                         (OrderStatus.AWAITING_APPROVAL, now_iso(), plan.order_id))
        log_event(conn, actor, "plan_proposed", order_id=plan.order_id, plan_id=plan_id,
                  details={"version": plan.version, "plan_hash": plan.plan_hash,
                           "price_jod": plan.price_jod, "contribution": plan.cost.contribution})
    return plan_id, plan


def next_plan_version(conn: sqlite3.Connection, order_id: str) -> int:
    row = conn.execute("SELECT MAX(version) FROM plans WHERE order_id = ?", (order_id,)).fetchone()
    return (row[0] or 0) + 1


def get_plan(conn: sqlite3.Connection, order_id: str,
             version: int | None = None) -> tuple[int, str, Plan] | None:
    """(plan_id, status, Plan) for a version, or the latest version if None."""
    if version is None:
        row = conn.execute("SELECT * FROM plans WHERE order_id = ? ORDER BY version DESC LIMIT 1",
                           (order_id,)).fetchone()
    else:
        row = conn.execute("SELECT * FROM plans WHERE order_id = ? AND version = ?",
                           (order_id, version)).fetchone()
    if not row:
        return None
    return row["plan_id"], row["status"], Plan.model_validate_json(row["payload_json"])


def mark_plan_stale(conn: sqlite3.Connection, order_id: str, version: int, reasons: list[str],
                    actor: str = "agent") -> None:
    """Revalidation failed after approval: the plan cannot be committed; replan and re-approve."""
    with transaction(conn):
        _mark_stale(conn, order_id, version, reasons, actor)


def _mark_stale(conn, order_id: str, version: int, reasons: list[str], actor: str) -> None:
    row = conn.execute("SELECT plan_id FROM plans WHERE order_id = ? AND version = ?",
                       (order_id, version)).fetchone()
    if not row:
        raise NotFound(f"plan {order_id} v{version}")
    conn.execute("UPDATE plans SET status = ? WHERE plan_id = ?", (PlanStatus.STALE, row["plan_id"]))
    # A brand-new order goes back to draft; an already committed order keeps its status
    # (its old reservations remain valid until an approved amendment replaces them).
    if not _has_active_reservations(conn, order_id):
        conn.execute("UPDATE orders SET status = ?, updated_at = ? WHERE order_id = ?",
                     (OrderStatus.DRAFT, now_iso(), order_id))
    log_event(conn, actor, "plan_stale", order_id=order_id, plan_id=row["plan_id"],
              details={"version": version, "reasons": reasons})


# ------------------------------------------------------------------ decisions

def record_decision(conn: sqlite3.Connection, decision: ApprovalDecision) -> int:
    """Record the owner's approve / edit / reject for one exact plan version.

    Refused (ApprovalMismatch) if the hash differs from the stored version, and
    (InvalidState) if that version is no longer awaiting a decision.
    Returns approval_id.
    """
    row = conn.execute("SELECT * FROM plans WHERE order_id = ? AND version = ?",
                       (decision.order_id, decision.plan_version)).fetchone()
    if not row:
        raise NotFound(f"plan {decision.order_id} v{decision.plan_version}")
    if row["plan_hash"] != decision.plan_hash:
        log_event(conn, decision.actor, "decision_refused_hash_mismatch", order_id=decision.order_id,
                  plan_id=row["plan_id"], details={"given": decision.plan_hash, "decision": decision.decision})
        raise ApprovalMismatch("decision is for a different plan version than the one stored")

    with transaction(conn):
        row = conn.execute("SELECT * FROM plans WHERE plan_id = ?", (row["plan_id"],)).fetchone()
        if row["status"] != PlanStatus.PROPOSED:
            raise InvalidState(f"plan v{decision.plan_version} is {row['status']}, not awaiting a decision")

        cur = conn.execute(
            """INSERT INTO approvals (plan_id, plan_hash, decision, actor, note, decided_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (row["plan_id"], decision.plan_hash, decision.decision, decision.actor, decision.note, now_iso()),
        )
        approval_id = cur.lastrowid

        has_active = _has_active_reservations(conn, decision.order_id)
        if decision.decision == Decision.APPROVE:
            plan_status, order_status = PlanStatus.APPROVED, OrderStatus.APPROVED
        elif decision.decision == Decision.EDIT:
            plan_status, order_status = PlanStatus.SUPERSEDED, OrderStatus.DRAFT
        else:  # reject: closes a new request, escalates an order that already holds reservations
            plan_status = PlanStatus.REJECTED
            order_status = OrderStatus.ESCALATED if has_active else OrderStatus.REJECTED
        if has_active and decision.decision != Decision.REJECT:
            order_status = None  # amendment of a committed order: keep its current status

        conn.execute("UPDATE plans SET status = ? WHERE plan_id = ?", (plan_status, row["plan_id"]))
        if order_status:
            conn.execute("UPDATE orders SET status = ?, updated_at = ? WHERE order_id = ?",
                         (order_status, now_iso(), decision.order_id))
        log_event(conn, decision.actor, f"plan_{decision.decision}", order_id=decision.order_id,
                  plan_id=row["plan_id"],
                  details={"version": decision.plan_version, "plan_hash": decision.plan_hash,
                           "note": decision.note, "approval_id": approval_id})
    return approval_id


# ------------------------------------------------------------------ helpers

def _has_active_reservations(conn, order_id: str) -> bool:
    """True for an order already committed: its status stays as is until an approved
    amendment is committed (or a rejected amendment escalates it)."""
    return conn.execute("SELECT 1 FROM reservations WHERE order_id = ? AND status = 'active'",
                        (order_id,)).fetchone() is not None


def _order_row(conn, order_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not row:
        raise NotFound(f"order {order_id}")
    return row


def _replace_items(conn, order_id: str, req: OrderRequest) -> None:
    conn.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
    merged: dict[str, int] = {}
    for item in req.items:
        merged[item.product_id] = merged.get(item.product_id, 0) + item.qty
    conn.executemany("INSERT INTO order_items (order_id, product_id, qty) VALUES (?, ?, ?)",
                     [(order_id, pid, qty) for pid, qty in merged.items()])


def plan_payload(conn: sqlite3.Connection, plan_id: int) -> dict:
    row = conn.execute("SELECT payload_json FROM plans WHERE plan_id = ?", (plan_id,)).fetchone()
    if not row:
        raise NotFound(f"plan_id {plan_id}")
    return json.loads(row["payload_json"])
