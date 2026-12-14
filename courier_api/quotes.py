
"""Quote creation and live quote status for the local courier sandbox."""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from contracts.constants import AREAS, FoodType
from contracts.models import Quote, money

DATA_FILE = Path(__file__).parent / "data" / "couriers.json"

COURIERS: dict[str, dict[str, Any]] = json.loads(
    DATA_FILE.read_text(encoding="utf-8")
)


def naive_now(value: datetime | None) -> datetime:
    value = value or datetime.now()
    return value.replace(tzinfo=None) if value.tzinfo else value


def build_quotes(
    area: str,
    ready_at: datetime,
    *,
    now: datetime | None = None,
    food: bool = True,
    food_type: str | None = None,
    scripted: list[dict] | None = None
) -> list[Quote]:

    if area not in AREAS:
        return []

    clock = naive_now(now)
    distance = AREAS[area]["distance_km"]
    quotes: list[Quote] = []

    if scripted is not None:
        source = scripted

        for index, row in enumerate(source, 1):
            courier = str(
                row.get("courier", f"Courier {index}")
            )

            travel = max(
                1,
                int(row.get("travel_min", 30))
            )

            pickup = ready_at

            expires = clock + timedelta(
                minutes=max(
                    0,
                    int(row.get("expires_in_min", 45))
                )
            )

            suitable = (
                bool(
                    row.get(
                        "food_suitable",
                        row.get("suitable", True)
                    )
                )
                if food else True
            )

            status = (
                "available"
                if row.get("available", True)
                else "unavailable"
            )

            quotes.append(
                Quote(
                    quote_id=str(
                        row.get(
                            "quote_id",
                            f"Q-{area}-{index:03d}"
                        )
                    ),
                    courier=courier,
                    area=area,
                    fee_jod=money(
                        float(row.get("fee_jod", 0))
                    ),
                    pickup_at=pickup,
                    eta=ready_at + timedelta(minutes=travel),
                    food_suitable=suitable,
                    expires_at=expires,
                    version=int(row.get("version", 1)),
                    status=status
                )
            )

        return quotes

    for name, cfg in COURIERS.items():
        if area not in cfg["covers"]:
            continue

        travel = max(
            5,
            math.ceil(
                distance / cfg["speed_kmh"] * 60
            ) + 8
        )

        fee = money(
            cfg["base_fee_jod"]
            + cfg["per_km_jod"] * distance
        )

        suitable = bool(cfg["food_suitable"])

        if food and food_type in (
            FoodType.HOT.value,
            FoodType.CHILLED.value,
            FoodType.AMBIENT.value
        ):
            suitable = (
                suitable
                and food_type in cfg.get(
                    "food_types",
                    ["hot", "chilled", "ambient"]
                )
            )

        expires = clock + timedelta(
            minutes=cfg["expiry_minutes"]
        )

        quotes.append(
            Quote(
                quote_id=(
                    f"Q-{area}-{name[-1]}-"
                    f"{ready_at:%Y%m%d%H%M}"
                ),
                courier=name,
                area=area,
                fee_jod=fee,
                pickup_at=ready_at,
                eta=ready_at + timedelta(minutes=travel),
                food_suitable=suitable,
                expires_at=expires,
                status="available"
            )
        )

    return quotes


def refresh_quote_status(
    quote: Quote,
    *,
    now: datetime,
    events: list[dict]
) -> Quote:

    status = quote.status
    expired_event = False
    unavailable_event = False

    for event in events:
        if event.get("courier") != quote.courier:
            continue

        kind = (
            event.get("step")
            or event.get("event")
            or event.get("type")
        )

        expired_event = (
            expired_event or kind == "quote_expires"
        )

        unavailable_event = (
            unavailable_event or kind == "courier_unavailable"
        )

    # Expiry has priority when both scripted disruptions target
    # the same quote; the agent's documented 410 recovery path
    # records both reason codes.

    if expired_event or now >= quote.expires_at:
        status = "expired"

    elif unavailable_event:
        status = "unavailable"

    return quote.model_copy(
        update={"status": status}
    )
