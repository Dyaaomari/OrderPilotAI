"""Deterministic unit tests for `logic/alternatives.py` (Member 3)."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime

from contracts.constants import Fulfillment, ReasonCode
from contracts.models import (
    OrderItem,
    OrderRequest,
    Quote,
    ResourceCheck,
    Shortage,
    SlotOption,
    ValidationResult,
)
from logic.alternatives import generate_alternatives
from tests.conftest import NOW

TOMORROW_6PM = datetime(2026, 12, 11, 18, 0)


def _make_quote(
    quote_id: str = "Q-1",
    courier: str = "Courier A",
    *,
    area: str = "zarqa",
    fee_jod: float = 1.8,
    pickup_at: datetime = datetime(2026, 12, 11, 16, 30),
    eta: datetime = datetime(2026, 12, 11, 17, 15),
    food_suitable: bool = True,
    expires_at: datetime = datetime(2026, 12, 11, 18, 0),
    status: str = "available",
) -> Quote:
    return Quote(
        quote_id=quote_id,
        courier=courier,
        area=area,
        fee_jod=fee_jod,
        pickup_at=pickup_at,
        eta=eta,
        food_suitable=food_suitable,
        expires_at=expires_at,
        status=status,
    )


def _delivery_req(
    *,
    items: list[OrderItem] | None = None,
    area: str | None = "zarqa",
    deadline: datetime | None = TOMORROW_6PM,
    fee_cap_jod: float | None = 2.0,
) -> OrderRequest:
    return OrderRequest(
        raw_text="بدي صينية كنافة ناعمة بكرا الساعة ستة توصيل للزرقا",
        items=items if items is not None else [OrderItem(product_id="P02", qty=1)],
        area=area,
        deadline=deadline,
        fulfillment=Fulfillment.DELIVERY,
        fee_cap_jod=fee_cap_jod,
    )


def _pickup_req(
    *,
    items: list[OrderItem] | None = None,
    deadline: datetime | None = TOMORROW_6PM,
) -> OrderRequest:
    return OrderRequest(
        raw_text="بدي سدرين منسف بكرا الساعة ستة استلام",
        items=items if items is not None else [OrderItem(product_id="P02", qty=1)],
        area=None,
        deadline=deadline,
        fulfillment=Fulfillment.PICKUP,
        fee_cap_jod=None,
    )


# ------------------------------------------------------------ 1. other_courier

def test_other_courier_suggests_only_valid_ranked_couriers(conn):
    req = _delivery_req(fee_cap_jod=2.0)
    validation = ValidationResult(feasible=False, violations=[ReasonCode.QUOTE_EXPIRED])
    quotes = [
        _make_quote("Q-EXP", "Courier Exp", fee_jod=1.0, expires_at=NOW),
        _make_quote("Q-DOWN", "Courier Down", fee_jod=1.0, status="unavailable"),
        _make_quote("Q-EXCL", "Courier Excl", fee_jod=1.0),
        _make_quote("Q-UNSAFE", "Courier Unsafe", fee_jod=1.0, food_suitable=False),
        _make_quote("Q-AREA", "Courier Area", area="madaba", fee_jod=1.0),
        _make_quote("Q-LATE", "Courier Late", fee_jod=1.0, eta=datetime(2026, 12, 11, 18, 30)),
        _make_quote("Q-CAP", "Courier Cap", fee_jod=2.5),
        _make_quote("Q-C", "Courier C", fee_jod=1.95, eta=datetime(2026, 12, 11, 17, 20)),
        _make_quote("Q-B", "Courier B", fee_jod=1.75, eta=datetime(2026, 12, 11, 17, 30)),
    ]

    alts = generate_alternatives(
        conn,
        req,
        validation,
        quotes=quotes,
        excluded_couriers=["Courier Excl"],
        now=NOW,
    )
    courier_alts = [a for a in alts if a.kind == "other_courier"]
    assert [a.changes["courier"] for a in courier_alts] == ["Courier B", "Courier C"]
    assert all(a.requires_customer_acceptance is False for a in courier_alts)
    assert all(a.description_ar for a in courier_alts)


# ------------------------------------------------------------ 2. other_slot

def test_other_slot_filters_past_under_capacity_and_past_deadline_slots(conn):
    req = _pickup_req(items=[OrderItem(product_id="P02", qty=1)], deadline=TOMORROW_6PM)
    validation = ValidationResult(feasible=False, violations=[ReasonCode.NO_SLOT])
    empty_rc = ResourceCheck(
        ok=False, prep_minutes=45, shortages=[], feasible_slots=[], reason_codes=[ReasonCode.NO_SLOT]
    )

    candidate_slots = [
        # Past slot -> rejected
        SlotOption(
            slot_id=1,
            start=datetime(2026, 12, 10, 6, 0),
            end=datetime(2026, 12, 10, 9, 0),
            free_min=120,
            ready_at=datetime(2026, 12, 10, 7, 30),
        ),
        # Insufficient prep capacity (free_min=30 < 45) -> rejected
        SlotOption(
            slot_id=2,
            start=datetime(2026, 12, 11, 9, 0),
            end=datetime(2026, 12, 11, 12, 0),
            free_min=30,
            ready_at=datetime(2026, 12, 11, 10, 0),
        ),
        # Outside deadline (ready_at 18:15 > 18:00) -> rejected
        SlotOption(
            slot_id=3,
            start=datetime(2026, 12, 11, 18, 0),
            end=datetime(2026, 12, 11, 21, 0),
            free_min=120,
            ready_at=datetime(2026, 12, 11, 18, 15),
        ),
        # Valid later slot
        SlotOption(
            slot_id=5,
            start=datetime(2026, 12, 11, 12, 0),
            end=datetime(2026, 12, 11, 15, 0),
            free_min=90,
            ready_at=datetime(2026, 12, 11, 13, 0),
        ),
        # Valid earlier slot
        SlotOption(
            slot_id=4,
            start=datetime(2026, 12, 11, 9, 0),
            end=datetime(2026, 12, 11, 12, 0),
            free_min=90,
            ready_at=datetime(2026, 12, 11, 10, 0),
        ),
    ]

    alts = generate_alternatives(
        conn,
        req,
        validation,
        resource_check=empty_rc,
        alternative_slots=candidate_slots,
        now=NOW,
    )
    slot_alts = [a for a in alts if a.kind == "other_slot"]
    assert [a.changes["slot_id"] for a in slot_alts] == [5, 4]  # closest to the deadline first
    assert all(a.requires_customer_acceptance is True for a in slot_alts)


def test_no_slot_with_only_invalid_slots_returns_empty(conn):
    req = _pickup_req(deadline=datetime(2026, 12, 10, 8, 30))
    validation = ValidationResult(feasible=False, violations=[ReasonCode.NO_SLOT])
    empty_rc = ResourceCheck(
        ok=False, prep_minutes=45, shortages=[], feasible_slots=[], reason_codes=[ReasonCode.NO_SLOT]
    )
    past_deadline_slot = SlotOption(
        slot_id=9,
        start=datetime(2026, 12, 10, 9, 0),
        end=datetime(2026, 12, 10, 12, 0),
        free_min=120,
        ready_at=datetime(2026, 12, 10, 9, 45),
    )

    alts = generate_alternatives(
        conn,
        req,
        validation,
        resource_check=empty_rc,
        alternative_slots=[past_deadline_slot],
        now=NOW,
    )
    assert alts == []


# ------------------------------------------------------------ 3. revised_fee & 4. pickup

def test_revised_fee_and_pickup_proposed_without_silently_relaxing_cap(conn):
    req = _delivery_req(fee_cap_jod=2.0)
    validation = ValidationResult(
        feasible=False,
        violations=[ReasonCode.QUOTE_EXPIRED, ReasonCode.NOT_FOOD_SAFE, ReasonCode.FEE_CAP_EXCEEDED],
    )
    quotes = [
        _make_quote("Q-A", "Courier A", fee_jod=1.8, status="expired"),
        _make_quote("Q-B", "Courier B", fee_jod=1.5, food_suitable=False),
        _make_quote("Q-C", "Courier C", fee_jod=2.5, food_suitable=True),
    ]

    alts = generate_alternatives(conn, req, validation, quotes=quotes, now=NOW)
    kinds = [a.kind for a in alts]
    assert kinds == ["revised_fee", "pickup"]

    fee_alt = alts[0]
    assert fee_alt.changes["fee_cap_jod"] == 2.5
    assert fee_alt.changes["courier"] == "Courier C"
    assert fee_alt.requires_customer_acceptance is True
    assert req.fee_cap_jod == 2.0  # caller's fee cap untouched

    pickup_alt = alts[1]
    assert pickup_alt.changes["fulfillment"] == "pickup"
    assert pickup_alt.requires_customer_acceptance is True


def test_pickup_not_suggested_when_already_pickup_or_kitchen_cannot_fulfill(conn):
    # Already pickup -> never suggest pickup
    pickup_req = _pickup_req(deadline=datetime(2026, 12, 10, 8, 30))
    alts_already = generate_alternatives(
        conn,
        pickup_req,
        ValidationResult(feasible=False, violations=[ReasonCode.NO_SLOT]),
        now=NOW,
    )
    assert all(a.kind != "pickup" for a in alts_already)

    # Delivery with NO_COVERAGE AND STOCK_SHORTAGE (0 available) -> pickup is not feasible
    conn.execute("UPDATE stock SET on_hand = 0 WHERE ingredient_id = 'I05'")
    deliv_req = _delivery_req(items=[OrderItem(product_id="P02", qty=1)], area="irbid")
    alts_short = generate_alternatives(
        conn,
        deliv_req,
        ValidationResult(feasible=False, violations=[ReasonCode.NO_COVERAGE, ReasonCode.STOCK_SHORTAGE]),
        quotes=[],
        now=NOW,
    )
    assert alts_short == []


# ------------------------------------------------------------ 5. reduce_qty

def test_reduce_qty_only_when_inventory_proves_reduced_qty_is_feasible(conn):
    # 2x Mansaf (P07) needs 1000g jameed; DB seeded with 600g -> 1x Mansaf (500g) is proven feasible
    req = _pickup_req(items=[OrderItem(product_id="P07", qty=2)])
    validation = ValidationResult(feasible=False, violations=[ReasonCode.STOCK_SHORTAGE])

    alts = generate_alternatives(conn, req, validation, now=NOW)
    assert len(alts) == 1
    assert alts[0].kind == "reduce_qty"
    assert alts[0].requires_customer_acceptance is True
    assert alts[0].changes == {"items": [{"product_id": "P07", "qty": 1}]}

    # If jameed drops to 200g (cannot make even 1 Mansaf) -> returns []
    conn.execute("UPDATE stock SET on_hand = 200 WHERE ingredient_id = 'I16'")
    alts_none = generate_alternatives(conn, req, validation, now=NOW)
    assert alts_none == []

    # Explicit resource_check shortage cap is also respected
    conn.execute("UPDATE stock SET on_hand = 2000 WHERE ingredient_id = 'I16'")
    strict_rc = ResourceCheck(
        ok=False,
        prep_minutes=240,
        shortages=[Shortage(ingredient_id="I16", name_ar="جميد", unit="g", needed=1000, available=300)],
        feasible_slots=[],
        reason_codes=[ReasonCode.STOCK_SHORTAGE],
    )
    alts_capped = generate_alternatives(conn, req, validation, resource_check=strict_rc, now=NOW)
    assert alts_capped == []


# ------------------------------------------------------------ 6. escalate & unsupported data

def test_escalate_for_low_margin_and_empty_for_unknown_or_feasible(conn):
    # P01 has 18.3% margin (< 20%) -> cannot invent price/discount -> escalate for owner review
    req_low_margin = _pickup_req(items=[OrderItem(product_id="P01", qty=1)])
    alts_margin = generate_alternatives(
        conn,
        req_low_margin,
        ValidationResult(feasible=False, violations=[ReasonCode.LOW_MARGIN]),
        now=NOW,
    )
    assert len(alts_margin) == 1
    assert alts_margin[0].kind == "escalate"
    assert alts_margin[0].requires_customer_acceptance is False
    assert "غير قابل للتنفيذ تلقائياً" in alts_margin[0].description_ar

    # Unknown product -> no invented substitute -> empty list
    req_unknown = _pickup_req(items=[OrderItem(product_id="P99", qty=1)])
    assert generate_alternatives(
        conn,
        req_unknown,
        ValidationResult(feasible=False, violations=[ReasonCode.UNKNOWN_PRODUCT]),
        now=NOW,
    ) == []

    # Already feasible -> empty list
    assert generate_alternatives(
        conn,
        _pickup_req(),
        ValidationResult(feasible=True, violations=[]),
        now=NOW,
    ) == []


# ------------------------------------------------------------ determinism, deduplication & immutability

def test_deterministic_ordering_deduplication_and_no_input_mutation(conn):
    req = _delivery_req(fee_cap_jod=2.0)
    validation = ValidationResult(
        feasible=False,
        violations=[ReasonCode.QUOTE_EXPIRED, ReasonCode.FEE_CAP_EXCEEDED],
    )
    q_ok_1 = _make_quote("Q-1", "Courier B", fee_jod=1.8, eta=datetime(2026, 12, 11, 17, 15))
    q_ok_dup = _make_quote("Q-1", "Courier B", fee_jod=1.8, eta=datetime(2026, 12, 11, 17, 15))
    q_over_1 = _make_quote("Q-3", "Courier C", fee_jod=2.5, eta=datetime(2026, 12, 11, 17, 10))
    q_over_dup = _make_quote("Q-3", "Courier C", fee_jod=2.5, eta=datetime(2026, 12, 11, 17, 10))
    quotes = [q_over_dup, q_ok_dup, q_over_1, q_ok_1]
    excluded = ["Courier A"]

    req_before = deepcopy(req)
    val_before = deepcopy(validation)
    quotes_before = deepcopy(quotes)
    excluded_before = list(excluded)

    alts_a = generate_alternatives(
        conn, req, validation, quotes=quotes, excluded_couriers=excluded, now=NOW
    )
    alts_b = generate_alternatives(
        conn, req, validation, quotes=list(reversed(quotes)), excluded_couriers=excluded, now=NOW
    )

    assert [a.model_dump() for a in alts_a] == [a.model_dump() for a in alts_b]
    # Canonical kind order & no duplicates
    assert [a.kind for a in alts_a] == ["other_courier", "revised_fee", "pickup"]

    # Caller inputs untouched
    assert req == req_before
    assert validation == val_before
    assert quotes == quotes_before
    assert excluded == excluded_before


# ------------------------------------------------------------ delivery empty-quotes regressions

def test_delivery_other_slot_requires_proven_valid_courier_quote(conn):
    req = _delivery_req(items=[OrderItem(product_id="P02", qty=1)], area="zarqa", fee_cap_jod=2.0)
    validation = ValidationResult(feasible=False, violations=[ReasonCode.NO_SLOT])
    empty_rc = ResourceCheck(
        ok=False, prep_minutes=45, shortages=[], feasible_slots=[], reason_codes=[ReasonCode.NO_SLOT]
    )
    alt_slot = SlotOption(
        slot_id=40,
        start=datetime(2026, 12, 11, 12, 0),
        end=datetime(2026, 12, 11, 15, 0),
        free_min=120,
        ready_at=datetime(2026, 12, 11, 13, 0),
    )

    # Empty quotes -> must NOT generate other_slot for delivery
    alts_empty = generate_alternatives(
        conn,
        req,
        validation,
        resource_check=empty_rc,
        quotes=[],
        alternative_slots=[alt_slot],
        now=NOW,
    )
    assert [a for a in alts_empty if a.kind == "other_slot"] == []

    # Invalid quotes only (food_suitable=False for hot P02, expired, over-cap) -> no other_slot
    invalid_quotes = [
        _make_quote("Q-UNSAFE", "Courier U", fee_jod=1.5, food_suitable=False),
        _make_quote("Q-EXP", "Courier E", fee_jod=1.5, expires_at=NOW),
        _make_quote("Q-CAP", "Courier C", fee_jod=2.5),
    ]
    alts_invalid = generate_alternatives(
        conn,
        req,
        validation,
        resource_check=empty_rc,
        quotes=invalid_quotes,
        alternative_slots=[alt_slot],
        now=NOW,
    )
    assert [a for a in alts_invalid if a.kind == "other_slot"] == []

    # Valid quote compatible with alt_slot -> generates other_slot
    valid_quote = _make_quote(
        "Q-OK",
        "Courier A",
        area="zarqa",
        fee_jod=1.8,
        pickup_at=datetime(2026, 12, 11, 13, 30),
        eta=datetime(2026, 12, 11, 14, 15),
    )
    alts_valid = generate_alternatives(
        conn,
        req,
        validation,
        resource_check=empty_rc,
        quotes=[valid_quote],
        alternative_slots=[alt_slot],
        now=NOW,
    )
    slot_alts = [a for a in alts_valid if a.kind == "other_slot"]
    assert len(slot_alts) == 1
    assert slot_alts[0].changes["slot_id"] == 40
    assert slot_alts[0].requires_customer_acceptance is True


def test_delivery_reduce_qty_requires_proven_valid_courier_quote(conn):
    # 2x Mansaf (P07, hot, margin 21.5% >= 20%) exceeds 600g jameed; 1x Mansaf fits stock & slots
    req = _delivery_req(items=[OrderItem(product_id="P07", qty=2)], area="zarqa", fee_cap_jod=2.0)
    validation = ValidationResult(feasible=False, violations=[ReasonCode.STOCK_SHORTAGE])

    # Empty quotes -> must NOT generate reduce_qty for delivery
    alts_empty = generate_alternatives(conn, req, validation, quotes=[], now=NOW)
    assert [a for a in alts_empty if a.kind == "reduce_qty"] == []

    # None quotes -> must NOT generate reduce_qty for delivery
    alts_none = generate_alternatives(conn, req, validation, quotes=None, now=NOW)
    assert [a for a in alts_none if a.kind == "reduce_qty"] == []

    # Only invalid quote (excluded / unsafe) -> must NOT generate reduce_qty
    bad_quote = _make_quote("Q-BAD", "Courier Bad", fee_jod=1.5, food_suitable=False)
    alts_bad = generate_alternatives(conn, req, validation, quotes=[bad_quote], now=NOW)
    assert [a for a in alts_bad if a.kind == "reduce_qty"] == []

    # Valid quote -> generates reduce_qty (qty=1)
    good_quote = _make_quote("Q-GOOD", "Courier A", area="zarqa", fee_jod=1.8)
    alts_good = generate_alternatives(conn, req, validation, quotes=[good_quote], now=NOW)
    reduce_alts = [a for a in alts_good if a.kind == "reduce_qty"]
    assert len(reduce_alts) == 1
    assert reduce_alts[0].changes == {"items": [{"product_id": "P07", "qty": 1}]}
    assert reduce_alts[0].requires_customer_acceptance is True
