from datetime import datetime, timedelta
from pathlib import Path

import pytest

from contracts.constants import Decision, Fulfillment, OrderStatus, PlanStatus
from contracts.models import ApprovalDecision, CostBreakdown, OrderItem, OrderRequest, Plan, Quote
from db import orders, repository as repo
from db.audit import list_events
from db.outbox import list_outbox, process_outbox
from db.reservations import commit_plan, release_reservations
from execution import pdf as pdf_module
from execution.commit import execute_approved_plan
from tests.conftest import NOW

TOMORROW_6PM = datetime(2026, 12, 11, 18, 0)


@pytest.fixture(autouse=True)
def pdf_to_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_module, "OUTPUT_DIR", tmp_path / "outputs")


def knafeh_request(**overrides) -> OrderRequest:
    data = dict(raw_text="بدي صينيتين كنافة بكرا الساعة ستة توصيل للزرقا بس ما يزيد عن دينارين",
                items=[OrderItem(product_id="P01", qty=2)], area="zarqa", deadline=TOMORROW_6PM,
                fulfillment=Fulfillment.DELIVERY, fee_cap_jod=2.0)
    data.update(overrides)
    return OrderRequest(**data)


def build_plan(conn, order_id, version=1, items=None, fulfillment=Fulfillment.DELIVERY,
               quote_expires=TOMORROW_6PM, slot_index=0) -> Plan:
    items = items or [OrderItem(product_id="P01", qty=2)]
    check = repo.check_resources(conn, items, ready_by=TOMORROW_6PM, now=NOW)
    slot = check.feasible_slots[slot_index]
    costs = repo.order_cost_inputs(conn, items)
    quote = None
    if fulfillment == Fulfillment.DELIVERY:
        quote = Quote(quote_id="Q-1", courier="Courier A", area="zarqa", fee_jod=1.8,
                      pickup_at=slot.ready_at, eta=slot.ready_at + timedelta(minutes=35),
                      food_suitable=True, expires_at=quote_expires)
    contribution = costs["revenue"] - costs["ingredients"] - costs["packaging"] - costs["labor"]
    return Plan(order_id=order_id, version=version, items=items, fulfillment=fulfillment, area="zarqa",
                slot=slot, quote=quote, price_jod=costs["revenue"],
                cost=CostBreakdown(revenue=costs["revenue"], ingredients=costs["ingredients"],
                                   packaging=costs["packaging"], labor=costs["labor"],
                                   contribution=contribution, margin=contribution / costs["revenue"]))


def propose_and_decide(conn, order_id, decision=Decision.APPROVE, **plan_kwargs):
    version = orders.next_plan_version(conn, order_id)
    _, plan = orders.save_plan(conn, build_plan(conn, order_id, version=version, **plan_kwargs))
    orders.record_decision(conn, ApprovalDecision(order_id=order_id, plan_version=version,
                                                  plan_hash=plan.plan_hash, decision=decision))
    return plan


def reserved(conn, ingredient_id):
    return conn.execute("SELECT reserved FROM stock WHERE ingredient_id = ?", (ingredient_id,)).fetchone()[0]


def used_min(conn, slot_id):
    return conn.execute("SELECT used_min FROM kitchen_slots WHERE slot_id = ?", (slot_id,)).fetchone()[0]


def ok_courier(payload):
    return {"task_id": "T-" + payload["idempotency_key"]}


# ------------------------------------------------------------------ orders

def test_duplicate_intake_returns_same_order(conn):
    a, created_a = orders.create_order(conn, knafeh_request(), idempotency_key="msg-1")
    b, created_b = orders.create_order(conn, knafeh_request(), idempotency_key="msg-1")
    assert (a, created_a, created_b) == ("ORD-000001", True, False)
    assert b == a
    assert orders.list_orders(conn)[0]["order_id"] == a and len(orders.list_orders(conn)) == 1


def test_missing_fields_put_order_in_clarification(conn):
    oid, _ = orders.create_order(conn, knafeh_request(area=None, missing_fields=["area"]))
    assert orders.get_order(conn, oid)["status"] == OrderStatus.NEEDS_CLARIFICATION


def test_save_plan_awaits_approval(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    plan_id, plan = orders.save_plan(conn, build_plan(conn, oid))
    assert plan.plan_hash
    ctx = orders.get_order_context(conn, oid)
    assert ctx["status"] == OrderStatus.AWAITING_APPROVAL
    assert ctx["latest_plan"]["plan_id"] == plan_id and ctx["latest_plan"]["status"] == PlanStatus.PROPOSED


def test_decision_for_wrong_hash_is_refused_and_audited(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    orders.save_plan(conn, build_plan(conn, oid))
    with pytest.raises(orders.ApprovalMismatch):
        orders.record_decision(conn, ApprovalDecision(order_id=oid, plan_version=1, plan_hash="0" * 64,
                                                      decision=Decision.APPROVE))
    assert list_events(conn, oid)[0]["action"] == "decision_refused_hash_mismatch"


# ------------------------------------------------------------------ commit gate

def test_commit_without_approval_is_refused(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    _, plan = orders.save_plan(conn, build_plan(conn, oid))
    result = commit_plan(conn, oid, 1, plan.plan_hash, "k1", now=NOW)
    assert result.status == "failed" and "not approved" in result.message
    assert reserved(conn, "I05") == 0
    assert list_events(conn, oid)[0]["action"] == "commit_refused"


def test_rejected_plan_cannot_be_committed(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    plan = propose_and_decide(conn, oid, Decision.REJECT)
    assert orders.get_order(conn, oid)["status"] == OrderStatus.REJECTED
    assert commit_plan(conn, oid, 1, plan.plan_hash, "k1", now=NOW).status == "failed"


def test_edit_supersedes_plan_and_returns_to_draft(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    propose_and_decide(conn, oid, Decision.EDIT)
    assert orders.get_plan(conn, oid)[1] == PlanStatus.SUPERSEDED
    assert orders.get_order(conn, oid)["status"] == OrderStatus.DRAFT


# ------------------------------------------------------------------ happy path

def test_approved_delivery_commits_once_with_pdf_and_courier_task(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    plan = propose_and_decide(conn, oid)
    slot_before = used_min(conn, plan.slot.slot_id)

    result = execute_approved_plan(conn, oid, 1, plan.plan_hash, f"{oid}-v1",
                                   handlers={"courier_task": ok_courier}, now=NOW)

    assert result.status == "committed", result.message
    assert Path(result.pdf_path).read_bytes()[:4] == b"%PDF"
    assert result.courier_task_id == f"T-{oid}-v1-courier_task"
    assert reserved(conn, "I05") == 1200            # 2 trays x 600 g cheese
    assert used_min(conn, plan.slot.slot_id) == slot_before + 90
    assert orders.get_order(conn, oid)["status"] == OrderStatus.COMMITTED
    assert orders.get_plan(conn, oid)[1] == PlanStatus.COMMITTED
    actions = [e["action"] for e in list_events(conn, oid)]
    assert {"order_created", "plan_proposed", "plan_approve", "committed", "execution_completed"} <= set(actions)

    again = execute_approved_plan(conn, oid, 1, plan.plan_hash, f"{oid}-v1",
                                  handlers={"courier_task": ok_courier}, now=NOW)
    assert again.status == "duplicate"
    assert reserved(conn, "I05") == 1200            # nothing reserved twice
    assert len([t for t in list_outbox(conn, oid)]) == 2


def test_pickup_skips_courier_task(conn):
    oid, _ = orders.create_order(conn, knafeh_request(fulfillment=Fulfillment.PICKUP, area=None))
    plan = propose_and_decide(conn, oid, fulfillment=Fulfillment.PICKUP)
    result = execute_approved_plan(conn, oid, 1, plan.plan_hash, f"{oid}-v1", now=NOW)
    assert result.status == "committed" and result.courier_task_id is None
    assert [t["kind"] for t in list_outbox(conn, oid)] == ["pdf"]


# ------------------------------------------------------------------ stale state

def test_expired_quote_makes_plan_stale_and_reserves_nothing(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    plan = propose_and_decide(conn, oid, quote_expires=NOW - timedelta(minutes=1))
    result = commit_plan(conn, oid, 1, plan.plan_hash, "k1", now=NOW)
    assert result.status == "failed" and "QUOTE_EXPIRED" in result.message
    assert orders.get_plan(conn, oid)[1] == PlanStatus.STALE
    assert orders.get_order(conn, oid)["status"] == OrderStatus.DRAFT
    assert reserved(conn, "I05") == 0


def test_stock_taken_after_approval_makes_plan_stale(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    plan = propose_and_decide(conn, oid)
    conn.execute("UPDATE stock SET reserved = on_hand WHERE ingredient_id = 'I05'")  # another order took the cheese
    result = commit_plan(conn, oid, 1, plan.plan_hash, "k1", now=NOW)
    assert result.status == "failed" and "STOCK_SHORTAGE" in result.message
    assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0


def test_kitchen_slot_filled_after_approval_makes_plan_stale(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    plan = propose_and_decide(conn, oid)
    conn.execute("UPDATE kitchen_slots SET used_min = capacity_min WHERE slot_id = ?", (plan.slot.slot_id,))
    assert "NO_SLOT" in commit_plan(conn, oid, 1, plan.plan_hash, "k1", now=NOW).message


# ------------------------------------------------------------------ outbox retries

def test_courier_failure_stays_pending_then_retry_completes(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    plan = propose_and_decide(conn, oid)

    def down(_payload):
        raise ConnectionError("courier API unreachable")

    first = execute_approved_plan(conn, oid, 1, plan.plan_hash, f"{oid}-v1",
                                  handlers={"courier_task": down}, now=NOW)
    assert first.status == "pending" and "courier API unreachable" in first.message
    assert first.pdf_path is not None
    assert orders.get_order(conn, oid)["status"] == OrderStatus.PENDING_EXECUTION

    process_outbox(conn, {"courier_task": ok_courier}, order_id=oid)
    assert orders.get_order(conn, oid)["status"] == OrderStatus.COMMITTED
    assert reserved(conn, "I05") == 1200


# ------------------------------------------------------------------ amendments

def test_approved_amendment_replaces_reservations(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    plan1 = propose_and_decide(conn, oid)
    execute_approved_plan(conn, oid, 1, plan1.plan_hash, f"{oid}-v1", handlers={"courier_task": ok_courier}, now=NOW)

    orders.amend_order(conn, oid, knafeh_request(items=[OrderItem(product_id="P01", qty=1)],
                                                 fulfillment=Fulfillment.PICKUP))
    plan2 = propose_and_decide(conn, oid, items=[OrderItem(product_id="P01", qty=1)],
                               fulfillment=Fulfillment.PICKUP)
    assert orders.get_order(conn, oid)["status"] == OrderStatus.COMMITTED  # old commitment still holds

    result = execute_approved_plan(conn, oid, 2, plan2.plan_hash, f"{oid}-v2", now=NOW)
    assert result.status == "committed"
    assert reserved(conn, "I05") == 600
    statuses = {r["status"] for r in conn.execute("SELECT status FROM reservations WHERE plan_id IN "
                                                   "(SELECT plan_id FROM plans WHERE version = 1)")}
    assert statuses == {"superseded"}


def test_rejected_amendment_escalates_and_keeps_reservations(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    plan1 = propose_and_decide(conn, oid)
    execute_approved_plan(conn, oid, 1, plan1.plan_hash, f"{oid}-v1", handlers={"courier_task": ok_courier}, now=NOW)
    orders.amend_order(conn, oid, knafeh_request(fulfillment=Fulfillment.PICKUP))
    propose_and_decide(conn, oid, Decision.REJECT, fulfillment=Fulfillment.PICKUP)
    assert orders.get_order(conn, oid)["status"] == OrderStatus.ESCALATED
    assert reserved(conn, "I05") == 1200


def test_release_needs_owner_note(conn):
    oid, _ = orders.create_order(conn, knafeh_request())
    plan = propose_and_decide(conn, oid, fulfillment=Fulfillment.PICKUP)
    execute_approved_plan(conn, oid, 1, plan.plan_hash, f"{oid}-v1", now=NOW)
    with pytest.raises(ValueError):
        release_reservations(conn, oid, approval_note=" ")
    release_reservations(conn, oid, approval_note="owner approved cancellation by phone")
    assert reserved(conn, "I05") == 0
    assert orders.get_order(conn, oid)["status"] == OrderStatus.CANCELLED
