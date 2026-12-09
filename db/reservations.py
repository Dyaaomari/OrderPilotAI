"""Atomic, idempotent commit of an owner-approved plan (member 2).

commit_plan() is the only code path that reserves stock and kitchen time.
It refuses to act unless the exact plan version (plan_hash) was approved by
the owner, rechecks live state, and does everything in ONE transaction:

    release this order's previous reservations (amendment)
    -> recheck stock, kitchen slot and quote expiry
    -> reserve stock + kitchen minutes
    -> plan = committed, order = pending_execution
    -> enqueue PDF / courier tasks in the outbox
    -> audit + store result under the idempotency key

If anything fails the whole transaction rolls back. If live state no longer
matches the approved plan, the plan is marked stale and nothing is reserved:
the agent must replan and ask for a new approval.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from contracts.constants import AREAS, Fulfillment, OrderStatus, PlanStatus, ReasonCode
from contracts.models import CommitResult, Plan
from db import outbox
from db.audit import log_event
from db.connection import now_iso, transaction
from db.orders import _mark_stale
from db.repository import get_product, ingredient_requirements, prep_minutes


class _StaleState(Exception):
    def __init__(self, reasons: list[str]):
        super().__init__(", ".join(reasons))
        self.reasons = reasons


def commit_plan(conn: sqlite3.Connection, order_id: str, plan_version: int, plan_hash: str,
                idempotency_key: str, now: datetime | None = None, actor: str = "agent") -> CommitResult:
    """Commit an approved plan version once. Returns a CommitResult; never raises for refusals.

    status: "pending"   reserved; PDF/courier tasks queued (run the outbox next)
            "duplicate" this idempotency key already committed; the stored result is returned
            "failed"    refused (not approved / hash mismatch) or state is stale (see message)
    """
    now = now or datetime.now()

    prior = _prior_result(conn, idempotency_key)
    if prior:
        log_event(conn, actor, "duplicate_commit_ignored", order_id=order_id,
                  details={"idempotency_key": idempotency_key})
        return prior

    row = conn.execute("SELECT * FROM plans WHERE order_id = ? AND version = ?",
                       (order_id, plan_version)).fetchone()
    problems = _authorization_problems(conn, row, plan_hash)
    if problems:
        log_event(conn, actor, "commit_refused", order_id=order_id,
                  plan_id=row["plan_id"] if row else None,
                  details={"version": plan_version, "problems": problems})
        return CommitResult(status="failed", order_id=order_id, plan_version=plan_version,
                            message="refused: " + "; ".join(problems))

    plan = Plan.model_validate_json(row["payload_json"])
    try:
        with transaction(conn):
            prior = _prior_result(conn, idempotency_key)  # re-check under the write lock
            if prior:
                return prior
            current = conn.execute("SELECT status FROM plans WHERE plan_id = ?", (row["plan_id"],)).fetchone()
            if current["status"] != PlanStatus.APPROVED:
                raise _StaleState([f"plan is {current['status']}"])

            released = _release_active(conn, order_id)
            _recheck_state(conn, plan, now)
            reservation_ids = _reserve(conn, order_id, row["plan_id"], plan)

            conn.execute("UPDATE plans SET status = ? WHERE plan_id = ?", (PlanStatus.COMMITTED, row["plan_id"]))
            conn.execute("UPDATE orders SET status = ?, updated_at = ? WHERE order_id = ?",
                         (OrderStatus.PENDING_EXECUTION, now_iso(), order_id))

            outbox.supersede_pending(conn, order_id, plan.version)
            payload = _execution_payload(conn, plan)
            outbox.enqueue(conn, "pdf", order_id, plan.version, payload)
            if plan.fulfillment == Fulfillment.DELIVERY and plan.quote:
                outbox.enqueue(conn, "courier_task", order_id, plan.version, payload)

            audit_id = log_event(conn, actor, "committed", order_id=order_id, plan_id=row["plan_id"],
                                 details={"version": plan.version, "plan_hash": plan.plan_hash,
                                          "reservation_ids": reservation_ids,
                                          "released_reservation_ids": released,
                                          "idempotency_key": idempotency_key})
            result = CommitResult(status="pending", order_id=order_id, plan_version=plan.version,
                                  reservation_ids=reservation_ids, audit_id=audit_id,
                                  message="reserved; confirmation PDF and courier task queued")
            conn.execute(
                "INSERT INTO commits (idempotency_key, order_id, plan_id, result_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (idempotency_key, order_id, row["plan_id"], result.model_dump_json(), now_iso()),
            )
    except _StaleState as stale:
        with transaction(conn):
            _mark_stale(conn, order_id, plan_version, stale.reasons, actor)
        return CommitResult(status="failed", order_id=order_id, plan_version=plan_version,
                            message="stale: " + ", ".join(stale.reasons) + " - replan and ask for approval again")
    return result


def release_reservations(conn: sqlite3.Connection, order_id: str, approval_note: str,
                         actor: str = "owner") -> list[int]:
    """Give back an order's stock and kitchen time (an owner-approved cancellation).

    `approval_note` must record who authorized it; the agent must not call this
    without the owner's explicit decision.
    """
    if not approval_note.strip():
        raise ValueError("a cancellation needs an explicit owner authorization note")
    with transaction(conn):
        released = _release_active(conn, order_id, new_status="released")
        conn.execute("UPDATE orders SET status = ?, updated_at = ? WHERE order_id = ?",
                     (OrderStatus.CANCELLED, now_iso(), order_id))
        log_event(conn, actor, "reservations_released", order_id=order_id,
                  details={"reservation_ids": released, "note": approval_note})
    return released


# ------------------------------------------------------------------ internals

def _prior_result(conn, idempotency_key: str) -> CommitResult | None:
    row = conn.execute("SELECT result_json FROM commits WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
    if not row:
        return None
    stored = CommitResult.model_validate_json(row["result_json"])
    return stored.model_copy(update={"status": "duplicate",
                                     "message": "already committed with this key; nothing was done again"})


def _authorization_problems(conn, row, plan_hash: str) -> list[str]:
    if row is None:
        return ["plan version not found"]
    problems = []
    if row["status"] != PlanStatus.APPROVED:
        problems.append(f"plan is {row['status']}, not approved")
    if row["plan_hash"] != plan_hash:
        problems.append("plan_hash does not match the stored plan version")
    if Plan.model_validate_json(row["payload_json"]).compute_hash() != row["plan_hash"]:
        problems.append("stored plan contents do not match their hash")
    approved = conn.execute(
        "SELECT 1 FROM approvals WHERE plan_id = ? AND decision = 'approve' AND plan_hash = ?",
        (row["plan_id"], row["plan_hash"]),
    ).fetchone()
    if not approved:
        problems.append("no owner approval recorded for this exact plan version")
    return problems


def _release_active(conn, order_id: str, new_status: str = "superseded") -> list[int]:
    ids = []
    for r in conn.execute("SELECT * FROM reservations WHERE order_id = ? AND status = 'active'",
                          (order_id,)).fetchall():
        if r["kind"] == "stock":
            conn.execute("UPDATE stock SET reserved = MAX(reserved - ?, 0), updated_at = ? WHERE ingredient_id = ?",
                         (r["qty"], now_iso(), r["ref_id"]))
        else:
            conn.execute("UPDATE kitchen_slots SET used_min = MAX(used_min - ?, 0) WHERE slot_id = ?",
                         (int(r["qty"]), int(r["ref_id"])))
        conn.execute("UPDATE reservations SET status = ? WHERE reservation_id = ?", (new_status, r["reservation_id"]))
        ids.append(r["reservation_id"])
    return ids


def _recheck_state(conn, plan: Plan, now: datetime) -> None:
    """Raise _StaleState if live data no longer supports the approved plan."""
    reasons: list[str] = []

    if plan.fulfillment == Fulfillment.DELIVERY and plan.quote:
        if plan.quote.status != "available" or plan.quote.expires_at <= now:
            reasons.append(ReasonCode.QUOTE_EXPIRED)

    for ingredient_id, qty in ingredient_requirements(conn, plan.items).items():
        s = conn.execute("SELECT on_hand - reserved AS available FROM stock WHERE ingredient_id = ?",
                         (ingredient_id,)).fetchone()
        if s is None or s["available"] + 1e-9 < qty:
            reasons.append(ReasonCode.STOCK_SHORTAGE)
            break

    slot = conn.execute("SELECT * FROM kitchen_slots WHERE slot_id = ?", (plan.slot.slot_id,)).fetchone()
    if slot is None:
        reasons.append(ReasonCode.NO_SLOT)
    else:
        start = datetime.fromisoformat(f"{slot['slot_date']}T{slot['start_time']}")
        end = datetime.fromisoformat(f"{slot['slot_date']}T{slot['end_time']}")
        ready = max(start + timedelta(minutes=slot["used_min"]), now) + timedelta(
            minutes=prep_minutes(conn, plan.items))
        if ready > end or ready > plan.slot.ready_at:
            reasons.append(ReasonCode.NO_SLOT)

    if reasons:
        raise _StaleState([str(r) for r in reasons])


def _reserve(conn, order_id: str, plan_id: int, plan: Plan) -> list[int]:
    ts, ids = now_iso(), []
    for ingredient_id, qty in ingredient_requirements(conn, plan.items).items():
        conn.execute("UPDATE stock SET reserved = reserved + ?, updated_at = ? WHERE ingredient_id = ?",
                     (qty, ts, ingredient_id))  # CHECK (reserved <= on_hand) guards over-reservation
        ids.append(conn.execute(
            "INSERT INTO reservations (order_id, plan_id, kind, ref_id, qty, status, created_at) "
            "VALUES (?, ?, 'stock', ?, ?, 'active', ?)", (order_id, plan_id, ingredient_id, qty, ts)).lastrowid)

    minutes = prep_minutes(conn, plan.items)
    conn.execute("UPDATE kitchen_slots SET used_min = used_min + ? WHERE slot_id = ?", (minutes, plan.slot.slot_id))
    ids.append(conn.execute(
        "INSERT INTO reservations (order_id, plan_id, kind, ref_id, qty, status, created_at) "
        "VALUES (?, ?, 'slot', ?, ?, 'active', ?)", (order_id, plan_id, str(plan.slot.slot_id), minutes, ts)).lastrowid)
    return ids


def _execution_payload(conn, plan: Plan) -> dict:
    """Everything the PDF and courier handlers need, so they do not read the DB."""
    order = conn.execute("SELECT customer_ref, deadline FROM orders WHERE order_id = ?", (plan.order_id,)).fetchone()
    items = []
    for item in plan.items:
        p = get_product(conn, item.product_id)
        items.append({"product_id": item.product_id, "name_en": p["name_en"], "name_ar": p["name_ar"],
                      "qty": item.qty, "unit_price": p["price_jod"], "food_type": p["food_type"]})
    area = AREAS.get(plan.area or "", {})
    return {
        "order_id": plan.order_id,
        "version": plan.version,
        "plan_hash": plan.plan_hash,
        "customer_ref": order["customer_ref"],
        "deadline": order["deadline"],
        "fulfillment": plan.fulfillment,
        "area": plan.area,
        "area_name_en": area.get("name_en", ""),
        "items": items,
        "ready_at": plan.slot.ready_at.isoformat(timespec="minutes"),
        "price_jod": plan.price_jod,
        "delivery_paid_by": plan.delivery_paid_by,
        "quote": plan.quote.model_dump(mode="json") if plan.quote else None,
        "committed_at": now_iso(),
    }
