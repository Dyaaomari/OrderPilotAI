"""Create the database and load synthetic data.

    python -m db.init                 # create if missing (keeps existing data)
    python -m db.init --reset         # delete and rebuild from the seed
    python -m db.init --start-date 2026-12-10 --seed 42
"""

from __future__ import annotations

import argparse
import random
from datetime import date
from pathlib import Path

from data.catalog import INGREDIENTS, PRODUCTS
from data.generator import DEFAULT_SEED, generate_slots, generate_stock
from db.connection import SCHEMA_PATH, connect, db_path, now_iso, transaction


def _seed(conn, seed: int, start: date) -> None:
    rng = random.Random(seed)
    stock = generate_stock(rng)
    slots = generate_slots(rng, start)
    ts = now_iso()

    with transaction(conn):
        conn.executemany(
            "INSERT INTO ingredients (ingredient_id, name_ar, name_en, unit, unit_cost_jod) VALUES (?, ?, ?, ?, ?)",
            INGREDIENTS,
        )
        conn.executemany(
            """INSERT INTO products (product_id, name_ar, name_en, unit_ar, price_jod, packaging_cost_jod,
                                     labor_cost_jod, prep_minutes, food_type)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(pid, p["name_ar"], p["name_en"], p["unit_ar"], p["price"], p["packaging"],
              p["labor"], p["prep"], p["food_type"]) for pid, p in PRODUCTS.items()],
        )
        conn.executemany(
            "INSERT INTO recipes (product_id, ingredient_id, qty_per_unit) VALUES (?, ?, ?)",
            [(pid, iid, qty) for pid, p in PRODUCTS.items() for iid, qty in p["recipe"].items()],
        )
        conn.executemany(
            "INSERT INTO product_aliases (alias, product_id) VALUES (?, ?)",
            [(alias.lower(), pid) for pid, p in PRODUCTS.items() for alias in p["aliases"]],
        )
        conn.executemany(
            "INSERT INTO stock (ingredient_id, on_hand, reserved, updated_at) VALUES (?, ?, 0, ?)",
            [(iid, qty, ts) for iid, qty in stock.items()],
        )
        conn.executemany(
            """INSERT INTO kitchen_slots (slot_date, start_time, end_time, capacity_min, used_min)
               VALUES (:slot_date, :start_time, :end_time, :capacity_min, :used_min)""",
            slots,
        )
        conn.execute(
            "INSERT INTO audit_log (ts, actor, action, details_json) VALUES (?, 'system', 'db_seeded', ?)",
            (ts, f'{{"seed": {seed}, "start_date": "{start.isoformat()}"}}'),
        )


def init_db(path: str | Path | None = None, *, reset: bool = False,
            seed: int = DEFAULT_SEED, start: date | None = None) -> Path:
    """Create the schema and seed data. Returns the database path."""
    path = Path(path or db_path())
    if reset and path.exists():
        path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)

    conn = connect(path)
    try:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        already_seeded = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] > 0
        if not already_seeded:
            _seed(conn, seed, start or date.today())
    finally:
        conn.close()
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description="Create and seed the OrderPilot AI database.")
    parser.add_argument("--reset", action="store_true", help="delete the database and rebuild it")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--start-date", type=date.fromisoformat, default=None,
                        help="first day of kitchen capacity (default: today)")
    args = parser.parse_args()
    path = init_db(reset=args.reset, seed=args.seed, start=args.start_date)
    print(f"database ready: {path}")


if __name__ == "__main__":
    main()
