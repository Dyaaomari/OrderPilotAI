import sqlite3
from datetime import datetime, timedelta

import pytest

from contracts.constants import AREAS, CAPACITY_DAYS, SLOT_TEMPLATES, ReasonCode
from contracts.models import OrderItem
from db import repository as repo
from db.audit import list_events, log_event
from db.connection import connect, transaction
from db.init import init_db
from tests.conftest import NOW, START


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# ------------------------------------------------------------ seeding

def test_seed_sizes_match_phase_one(conn):
    assert count(conn, "products") == 20
    assert count(conn, "ingredients") == 40
    assert count(conn, "kitchen_slots") == CAPACITY_DAYS * len(SLOT_TEMPLATES)


def test_every_ingredient_is_used_by_a_recipe(conn):
    used = conn.execute("SELECT COUNT(DISTINCT ingredient_id) FROM recipes").fetchone()[0]
    assert used == 40


def test_seed_is_deterministic(tmp_path):
    def snapshot(name):
        c = connect(init_db(tmp_path / name, seed=42, start=START))
        data = (c.execute("SELECT * FROM stock ORDER BY ingredient_id").fetchall(),
                c.execute("SELECT * FROM kitchen_slots ORDER BY slot_id").fetchall())
        c.close()
        return [[tuple(r)[:3] for r in t] for t in data]  # ignore updated_at timestamps
    assert snapshot("a.db") == snapshot("b.db")


def test_init_keeps_existing_data_unless_reset(tmp_path):
    path = init_db(tmp_path / "x.db", start=START)
    c = connect(path)
    c.execute("UPDATE stock SET on_hand = 1 WHERE ingredient_id = 'I01'")
    c.close()
    init_db(path, start=START)
    c = connect(path)
    assert c.execute("SELECT on_hand FROM stock WHERE ingredient_id='I01'").fetchone()[0] == 1
    c.close()
    init_db(path, reset=True, start=START)
    c = connect(path)
    assert c.execute("SELECT on_hand FROM stock WHERE ingredient_id='I01'").fetchone()[0] > 1
    c.close()


# ------------------------------------------------------------ safety constraints

def test_stock_cannot_be_over_reserved(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE stock SET reserved = on_hand + 1 WHERE ingredient_id = 'I01'")


def test_slot_cannot_be_overbooked(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE kitchen_slots SET used_min = capacity_min + 1 WHERE slot_id = 1")


def test_transaction_rolls_back_on_error(conn):
    before = conn.execute("SELECT reserved FROM stock WHERE ingredient_id='I01'").fetchone()[0]
    with pytest.raises(RuntimeError):
        with transaction(conn):
            conn.execute("UPDATE stock SET reserved = reserved + 10 WHERE ingredient_id='I01'")
            raise RuntimeError("simulated failure")
    after = conn.execute("SELECT reserved FROM stock WHERE ingredient_id='I01'").fetchone()[0]
    assert after == before


def test_audit_log_is_append_only(conn):
    audit_id = log_event(conn, "system", "test_event", details={"x": 1})
    assert list_events(conn)[0]["details"] == {"x": 1}
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE audit_log SET action = 'tampered' WHERE audit_id = ?", (audit_id,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM audit_log WHERE audit_id = ?", (audit_id,))


# ------------------------------------------------------------ repository

def test_find_product_by_dialect_and_arabizi(conn):
    assert repo.find_product(conn, "كنافة") == "P01"
    assert repo.find_product(conn, "Knafeh") == "P01"
    assert repo.find_product(conn, "منسف") == "P07"
    assert repo.find_product(conn, "pizza") is None


def test_knafeh_scenario_from_proposal_is_feasible(conn):
    """Two knafeh trays, ready before 6 p.m. tomorrow (proposal's worked scenario)."""
    items = [OrderItem(product_id="P01", qty=2)]
    check = repo.check_resources(conn, items, ready_by=datetime(2026, 12, 11, 18, 0), now=NOW)
    assert check.ok
    assert check.prep_minutes == 90
    assert check.shortages == []
    assert all(s.ready_at <= datetime(2026, 12, 11, 18, 0) for s in check.feasible_slots)
    assert check.feasible_slots == sorted(check.feasible_slots, key=lambda s: s.start, reverse=True)


def test_two_mansaf_hit_jameed_shortage(conn):
    check = repo.check_resources(conn, [OrderItem(product_id="P07", qty=2)], now=NOW)
    assert not check.ok
    assert ReasonCode.STOCK_SHORTAGE in check.reason_codes
    jameed = next(s for s in check.shortages if s.ingredient_id == "I16")
    assert jameed.needed == 1000 and jameed.available == 600


def test_one_mansaf_is_fine(conn):
    check = repo.check_resources(conn, [OrderItem(product_id="P07", qty=1)], now=NOW)
    assert check.shortages == []


def test_reserved_stock_is_not_available(conn):
    conn.execute("UPDATE stock SET reserved = 200 WHERE ingredient_id = 'I16'")  # 400 left < 500
    check = repo.check_resources(conn, [OrderItem(product_id="P07", qty=1)], now=NOW)
    assert ReasonCode.STOCK_SHORTAGE in check.reason_codes


def test_no_slot_when_deadline_is_too_close(conn):
    check = repo.check_resources(conn, [OrderItem(product_id="P01", qty=2)],
                                 ready_by=datetime(2026, 12, 10, 9, 30), now=NOW)
    assert ReasonCode.NO_SLOT in check.reason_codes


def test_no_slot_when_order_is_bigger_than_any_slot(conn):
    check = repo.check_resources(conn, [OrderItem(product_id="P07", qty=2)], now=NOW)  # 240 min
    assert ReasonCode.NO_SLOT in check.reason_codes


def test_unknown_product(conn):
    check = repo.check_resources(conn, [OrderItem(product_id="P99", qty=1)], now=NOW)
    assert check.reason_codes == [ReasonCode.UNKNOWN_PRODUCT]


def test_cost_inputs_add_up(conn):
    costs = repo.order_cost_inputs(conn, [OrderItem(product_id="P01", qty=2)])
    assert costs["revenue"] == 17.0
    assert costs["packaging"] == pytest.approx(0.7) and costs["labor"] == pytest.approx(1.4)
    assert costs["ingredients"] == pytest.approx(11.062, abs=0.001)
    assert costs["revenue"] > costs["ingredients"] + costs["packaging"] + costs["labor"]


def test_all_products_have_positive_contribution_before_delivery(conn):
    for p in repo.list_products(conn):
        c = repo.order_cost_inputs(conn, [OrderItem(product_id=p["product_id"], qty=1)])
        assert c["revenue"] > c["ingredients"] + c["packaging"] + c["labor"], p["product_id"]


def test_areas_include_proposal_scenario():
    assert "zarqa" in AREAS


def test_owner_stock_update_is_audited_and_guarded(conn):
    from db.admin import set_on_hand
    set_on_hand(conn, "I05", 500, note="cheese running out")
    assert conn.execute("SELECT on_hand FROM stock WHERE ingredient_id='I05'").fetchone()[0] == 500
    assert list_events(conn)[0]["action"] == "stock_updated"
    conn.execute("UPDATE stock SET reserved = 400 WHERE ingredient_id = 'I05'")
    with pytest.raises(ValueError):
        set_on_hand(conn, "I05", 300)  # below what is already reserved
    with pytest.raises(KeyError):
        set_on_hand(conn, "I99", 1)


def test_food_is_made_just_in_time(conn):
    """Pickup: ready at the requested time. Delivery: ready one transit allowance earlier."""
    items = [OrderItem(product_id="P01", qty=1)]
    deadline = datetime(2026, 12, 11, 16, 0)
    pickup = repo.check_resources(conn, items, ready_by=deadline, now=NOW)
    delivery = repo.check_resources(conn, items, ready_by=deadline, now=NOW, area="zarqa")
    assert pickup.feasible_slots[0].ready_at <= deadline
    assert delivery.feasible_slots[0].ready_at <= deadline - timedelta(minutes=repo.transit_allowance_min("zarqa"))
    assert {s.ready_at.date() for s in pickup.feasible_slots + delivery.feasible_slots} == {deadline.date()}
