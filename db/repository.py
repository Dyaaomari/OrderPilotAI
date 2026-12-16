"""Read access to catalog, stock and kitchen capacity (member 2).

These are the database tool functions the agent (member 1), the logic layer
(member 3) and the UI (member 4) call. Every answer is computed from the
database at call time; nothing here returns fixed values.

Write operations (orders, plans, approvals, atomic commit) come next in
db/orders.py and db/reservations.py (planned for 10-12 Dec).
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta

from contracts.constants import AREAS, ReasonCode
from contracts.models import OrderItem, ResourceCheck, Shortage, SlotOption, money


# ------------------------------------------------------------------ catalog

def list_products(conn: sqlite3.Connection, active_only: bool = True) -> list[dict]:
    sql = "SELECT * FROM products" + (" WHERE active = 1" if active_only else "") + " ORDER BY product_id"
    return [dict(r) for r in conn.execute(sql)]


def get_product(conn: sqlite3.Connection, product_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM products WHERE product_id = ?", (product_id,)).fetchone()
    return dict(row) if row else None


def list_aliases(conn: sqlite3.Connection) -> dict[str, str]:
    """alias (lowercase) -> product_id. Useful in the agent's intake prompt."""
    return {r["alias"]: r["product_id"] for r in conn.execute("SELECT alias, product_id FROM product_aliases")}


def find_product(conn: sqlite3.Connection, text: str) -> str | None:
    """Exact alias or product name match (case-insensitive). None if unknown."""
    key = text.strip().lower()
    row = conn.execute("SELECT product_id FROM product_aliases WHERE alias = ?", (key,)).fetchone()
    if row:
        return row["product_id"]
    row = conn.execute(
        "SELECT product_id FROM products WHERE lower(name_ar) = ? OR lower(name_en) = ?", (key, key)
    ).fetchone()
    return row["product_id"] if row else None


def get_recipe(conn: sqlite3.Connection, product_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT r.ingredient_id, i.name_ar, i.unit, r.qty_per_unit, i.unit_cost_jod
           FROM recipes r JOIN ingredients i USING (ingredient_id)
           WHERE r.product_id = ? ORDER BY r.ingredient_id""",
        (product_id,),
    )
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ stock

def get_stock(conn: sqlite3.Connection) -> list[dict]:
    """Every ingredient with on_hand, reserved and available (= on_hand - reserved)."""
    rows = conn.execute(
        """SELECT s.ingredient_id, i.name_ar, i.name_en, i.unit, s.on_hand, s.reserved,
                  s.on_hand - s.reserved AS available, s.updated_at
           FROM stock s JOIN ingredients i USING (ingredient_id)
           ORDER BY s.ingredient_id"""
    )
    return [dict(r) for r in rows]


def ingredient_requirements(conn: sqlite3.Connection, items: list[OrderItem]) -> dict[str, float]:
    """ingredient_id -> total quantity needed for these items."""
    needed: dict[str, float] = defaultdict(float)
    for item in items:
        for row in conn.execute(
            "SELECT ingredient_id, qty_per_unit FROM recipes WHERE product_id = ?", (item.product_id,)
        ):
            needed[row["ingredient_id"]] += row["qty_per_unit"] * item.qty
    return dict(needed)


def find_shortages(conn: sqlite3.Connection, items: list[OrderItem]) -> list[Shortage]:
    shortages = []
    for ingredient_id, qty in ingredient_requirements(conn, items).items():
        row = conn.execute(
            """SELECT i.name_ar, i.unit, s.on_hand - s.reserved AS available
               FROM stock s JOIN ingredients i USING (ingredient_id) WHERE ingredient_id = ?""",
            (ingredient_id,),
        ).fetchone()
        available = row["available"] if row else 0.0
        if available + 1e-9 < qty:
            shortages.append(Shortage(
                ingredient_id=ingredient_id,
                name_ar=row["name_ar"] if row else ingredient_id,
                unit=row["unit"] if row else "",
                needed=round(qty, 3),
                available=round(available, 3),
            ))
    return shortages


# ------------------------------------------------------------- kitchen

def list_slots(conn: sqlite3.Connection, date_from: str | None = None, date_to: str | None = None) -> list[dict]:
    """Kitchen slots between two dates ("YYYY-MM-DD", inclusive), with free_min."""
    sql = "SELECT *, capacity_min - used_min AS free_min FROM kitchen_slots WHERE 1 = 1"
    params: list = []
    if date_from:
        sql += " AND slot_date >= ?"
        params.append(date_from)
    if date_to:
        sql += " AND slot_date <= ?"
        params.append(date_to)
    return [dict(r) for r in conn.execute(sql + " ORDER BY slot_date, start_time", params)]


def prep_minutes(conn: sqlite3.Connection, items: list[OrderItem]) -> int:
    total = 0
    for item in items:
        row = conn.execute("SELECT prep_minutes FROM products WHERE product_id = ?", (item.product_id,)).fetchone()
        if row:
            total += row["prep_minutes"] * item.qty
    return total


def find_slots(conn: sqlite3.Connection, minutes: int, ready_by: datetime | None = None,
               now: datetime | None = None, limit: int = 10, same_day: bool = False) -> list[SlotOption]:
    """Slots where `minutes` of work fits and finishes by `ready_by`.

    With `ready_by`, the food is prepared just in time: each slot is scheduled as
    late as it allows, latest first (`same_day` keeps to the day of `ready_by`).
    Without it, earliest first.

    The kitchen works a slot sequentially: work starts after minutes already
    committed (used_min), and never before `now`. The whole order is prepared
    inside one slot.
    """
    now = now or datetime.now()
    date_to = ready_by.date().isoformat() if ready_by else None
    options = []
    date_from = max(now.date(), ready_by.date()) if ready_by and same_day else now.date()
    slots = list_slots(conn, date_from.isoformat(), date_to)
    for slot in reversed(slots) if ready_by else slots:
        start = datetime.fromisoformat(f"{slot['slot_date']}T{slot['start_time']}")
        end = datetime.fromisoformat(f"{slot['slot_date']}T{slot['end_time']}")
        begin = max(start + timedelta(minutes=slot["used_min"]), now)
        ready_at = begin + timedelta(minutes=minutes)
        latest = min(end, ready_by) if ready_by else end
        if ready_at > latest:
            continue
        if ready_by:
            ready_at = latest
        options.append(SlotOption(slot_id=slot["slot_id"], start=start, end=end,
                                  free_min=slot["free_min"], ready_at=ready_at))
        if len(options) >= limit:
            break
    return options


def transit_allowance_min(area: str) -> int:
    """Planning estimate of courier travel plus margin, from the area's distance."""
    return min(100, round(20 + 2.1 * AREAS[area]["distance_km"]))


# ------------------------------------------------------- the resource tool

def check_resources(conn: sqlite3.Connection, items: list[OrderItem], ready_by: datetime | None = None,
                    now: datetime | None = None, limit: int = 10,
                    area: str | None = None) -> ResourceCheck:
    """Resource check tool: ingredients from recipes vs available stock, and kitchen slots.

    `ready_by` is the customer's deadline. For delivery pass `area` so the food
    is ready early enough for the courier; if the kitchen cannot make that,
    any time up to the deadline is accepted and the quotes decide.
    """
    reasons: list[ReasonCode] = []
    unknown = [i.product_id for i in items if get_product(conn, i.product_id) is None]
    if unknown or not items:
        return ResourceCheck(ok=False, prep_minutes=0, reason_codes=[ReasonCode.UNKNOWN_PRODUCT])

    shortages = find_shortages(conn, items)
    if shortages:
        reasons.append(ReasonCode.STOCK_SHORTAGE)

    minutes = prep_minutes(conn, items)
    # Preference order: same day and early enough for the courier, same day, any earlier day.
    attempts: list[tuple[datetime | None, bool]] = [(ready_by, True), (ready_by, False)]
    if ready_by and area in AREAS:
        attempts.insert(0, (ready_by - timedelta(minutes=transit_allowance_min(area)), True))
    for latest, same_day in attempts:
        found = find_slots(conn, minutes, ready_by=latest, now=now, limit=1000, same_day=same_day)
        slots = [s for s in found if s.free_min >= minutes]
        if slots:
            break
    # Nothing has the capacity: report the time-feasible slots and let the validator reject them.
    slots = (slots or found)[:limit]
    if not slots:
        reasons.append(ReasonCode.NO_SLOT)

    return ResourceCheck(ok=not reasons, prep_minutes=minutes, shortages=shortages,
                         feasible_slots=slots, reason_codes=reasons)


# ------------------------------------------------------ cost inputs

def order_cost_inputs(conn: sqlite3.Connection, items: list[OrderItem]) -> dict:
    """Revenue and variable costs of the items, from the database.

    Returns {"revenue", "ingredients", "packaging", "labor", "lines": [...]}
    in JOD. Member 3's pricing adds merchant-paid delivery and computes
    contribution and margin.
    """
    totals = {"revenue": 0.0, "ingredients": 0.0, "packaging": 0.0, "labor": 0.0}
    lines = []
    for item in items:
        product = get_product(conn, item.product_id)
        if product is None:
            raise ValueError(f"unknown product: {item.product_id}")
        ingredient_cost = sum(r["qty_per_unit"] * r["unit_cost_jod"] for r in get_recipe(conn, item.product_id))
        line = {
            "product_id": item.product_id,
            "name_ar": product["name_ar"],
            "qty": item.qty,
            "unit_price": product["price_jod"],
            "revenue": money(product["price_jod"] * item.qty),
            "ingredients": money(ingredient_cost * item.qty),
            "packaging": money(product["packaging_cost_jod"] * item.qty),
            "labor": money(product["labor_cost_jod"] * item.qty),
        }
        lines.append(line)
        for key in totals:
            totals[key] += line[key]
    return {**{k: money(v) for k, v in totals.items()}, "lines": lines}
