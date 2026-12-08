"""Seeded generator for synthetic stock and kitchen capacity.

Same seed + same start date => identical data on every machine.
Run `python -m data.generator` to export the fixtures as CSV for review.
"""

from __future__ import annotations

import argparse
import csv
import random
from datetime import date, timedelta
from pathlib import Path

from contracts.constants import CAPACITY_DAYS, SLOT_TEMPLATES
from data.catalog import INGREDIENTS, PRODUCTS, STOCK_OVERRIDES

DEFAULT_SEED = 42
FIXTURES_DIR = Path(__file__).parent / "fixtures"


def generate_stock(rng: random.Random) -> dict[str, float]:
    """on_hand per ingredient: 2.5-4x the amount needed to make 2 units of every product using it."""
    demand: dict[str, float] = {ing[0]: 0.0 for ing in INGREDIENTS}
    for product in PRODUCTS.values():
        for ingredient_id, qty in product["recipe"].items():
            demand[ingredient_id] += qty * 2

    stock: dict[str, float] = {}
    for ingredient_id, _name_ar, _name_en, unit, _cost in INGREDIENTS:
        qty = demand[ingredient_id] * rng.uniform(2.5, 4.0)
        stock[ingredient_id] = float(round(qty) if unit == "piece" else round(qty, -1))
    stock.update(STOCK_OVERRIDES)
    return stock


def generate_slots(rng: random.Random, start: date, days: int = CAPACITY_DAYS) -> list[dict]:
    """Kitchen slots for `days` days. used_min simulates existing commitments."""
    slots = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        for start_time, end_time in SLOT_TEMPLATES:
            capacity = rng.choice([120, 150, 150, 180])
            used = rng.choice([0, 0, 15, 30, 45, 60])
            slots.append({
                "slot_date": day.isoformat(),
                "start_time": start_time,
                "end_time": end_time,
                "capacity_min": capacity,
                "used_min": min(used, capacity),
            })
    return slots


def export_csv(seed: int, start: date) -> list[Path]:
    """Write catalog, stock and slot fixtures to data/fixtures/*.csv."""
    rng = random.Random(seed)
    stock = generate_stock(rng)
    slots = generate_slots(rng, start)
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)

    tables: dict[str, tuple[list[str], list[list]]] = {
        "products.csv": (
            ["product_id", "name_ar", "name_en", "unit_ar", "price_jod", "packaging_cost_jod",
             "labor_cost_jod", "prep_minutes", "food_type"],
            [[pid, p["name_ar"], p["name_en"], p["unit_ar"], p["price"], p["packaging"],
              p["labor"], p["prep"], p["food_type"]] for pid, p in PRODUCTS.items()],
        ),
        "ingredients.csv": (
            ["ingredient_id", "name_ar", "name_en", "unit", "unit_cost_jod", "on_hand"],
            [[*ing, stock[ing[0]]] for ing in INGREDIENTS],
        ),
        "recipes.csv": (
            ["product_id", "ingredient_id", "qty_per_unit"],
            [[pid, iid, qty] for pid, p in PRODUCTS.items() for iid, qty in p["recipe"].items()],
        ),
        "kitchen_slots.csv": (
            ["slot_date", "start_time", "end_time", "capacity_min", "used_min"],
            [list(s.values()) for s in slots],
        ),
    }
    written = []
    for name, (header, rows) in tables.items():
        path = FIXTURES_DIR / name
        with path.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            writer.writerows(rows)
        written.append(path)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description="Export synthetic fixtures to CSV.")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--start-date", type=date.fromisoformat, default=date.today())
    args = parser.parse_args()
    for path in export_csv(args.seed, args.start_date):
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
