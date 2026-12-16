"""Grounded prompts for OrderPilot AI (Jordanian Arabic, Arabizi, and English).

Every prompt strictly enforces:
1. Grounding relative dates/times against the injected deterministic `now` clock.
2. Grounding product IDs and area keys strictly in database/contract reference lists.
3. Never inventing prices, availability, delivery fees, or missing fields.
4. Never confirming, reserving, or executing an order without explicit owner approval.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from contracts.constants import AREAS, KITCHEN_AREA
from contracts.timefmt import clock_ar
from db import repository as repo


def _format_catalog_context(conn: sqlite3.Connection) -> str:
    """Render live DB products and aliases for intake grounding."""
    products = repo.list_products(conn, active_only=True)
    aliases_by_pid: dict[str, list[str]] = {}
    for alias, pid in repo.list_aliases(conn).items():
        aliases_by_pid.setdefault(pid, []).append(alias)

    lines = []
    for p in products:
        pid = p["product_id"]
        alias_list = ", ".join(sorted(aliases_by_pid.get(pid, [])))
        lines.append(
            f"- {pid}: {p['name_ar']} ({p['name_en']}) | unit: {p['unit_ar']} | "
            f"food_type: {p['food_type']} | aliases: [{alias_list}]"
        )
    return "\n".join(lines)


def _format_areas_context() -> str:
    """Render valid area keys from `contracts.constants.AREAS`."""
    lines = []
    for key, info in AREAS.items():
        lines.append(f"- {key}: {info['name_ar']} / {info['name_en']} ({info['distance_km']} km)")
    return "\n".join(lines)


def build_intake_system_prompt(conn: sqlite3.Connection, now: datetime) -> str:
    """Build the system prompt for Jordanian-dialect order extraction.

    Injects the exact frozen `now` clock so relative phrases ('اليوم', 'بكرا',
    'بعد بكرا', 'بعد تلات أيام', 'bukra') always resolve deterministically.
    """
    weekday = now.strftime("%A")
    now_str = now.isoformat(timespec="minutes")
    catalog_text = _format_catalog_context(conn)
    areas_text = _format_areas_context()

    return f"""You are the Order Intake Parser for OrderPilot AI, an operations assistant for a Jordanian home-based food kitchen located in `{KITCHEN_AREA}`.

## Current Reference Clock (STRICT — DO NOT USE ANY OTHER DATE)
- Current local Jordan time (`now`): `{now_str}` ({weekday})
- Resolve relative dates strictly from `{now.date().isoformat()}`:
  - "اليوم" / "today" -> day offset +0 (`{now.date().isoformat()}`)
  - "بكرا" / "بكرة" / "bukra" / "tomorrow" -> day offset +1
  - "بعد بكرا" -> day offset +2
  - "بعد تلات أيام" / "بعد 3 أيام" -> day offset +3
- Jordanian time phrases:
  - "الصبح" -> AM, "الضهر" / "بعد الضهر" / "العصر" / "المسا" / "بالليل" -> PM (24-hour ISO).
  - Format `deadline` as naive local ISO `"YYYY-MM-DDTHH:MM"` (no timezone suffix).

## Valid Products (ONLY use `product_id` values from this list)
{catalog_text}

## Valid Delivery Areas (ONLY use area keys from this list)
{areas_text}

## Strict Extraction Rules
1. Understand Jordanian Arabic, Modern Standard Arabic, Arabizi (e.g. `Biddi 2 knafeh bukra al-sa3a 6 tawseel la al-Zarqa`), and English.
2. Recognize Jordanian singular/dual/plural units: e.g. `صينية` = 1, `صينيتين` = 2, `تلات صواني` = 3, `علبتين` = 2, `كيلوين` = 2, `سدرين` = 2, `دزينتين` = 2.
3. Fulfillment:
   - If the customer mentions pickup (`استلام`, `بمر باخدهم`, `istilam`, `pickup`), set `fulfillment = "pickup"` and `area = null`.
   - Otherwise default to `fulfillment = "delivery"`.
4. Fee cap:
   - Extract `fee_cap_jod` when the customer caps delivery cost (`دينار` = 1.0, `دينار ونص` = 1.5, `دينارين` = 2.0, `دينارين ونص` = 2.5, `3 دنانير` = 3.0, `2 JD` = 2.0).
   - Extract `budget_jod` only when the customer limits the TOTAL price of the order (`ميزانيتي 20 دينار`, `المجموع ما يزيد عن 20`), not the delivery fee.
5. **NEVER GUESS MISSING OR UNKNOWN FIELDS:**
   - If `fulfillment == "delivery"` and no area is given, add `"area"` to `missing_fields` and set `area = null`.
   - If the area is not in the valid areas list, add `"area"` to `missing_fields` and note `UNKNOWN_AREA`.
   - If no delivery/pickup time is given, add `"deadline"` to `missing_fields` and set `deadline = null`.
   - If a product is mentioned without a quantity (e.g. "بدي كنافة" without صينية/عدد), add `"qty"` to `missing_fields` and do NOT invent qty=1.
   - If the customer asks for an item not in the catalog (e.g. pizza, sushi, shawarma, burger, kabsa), add `"product"` to `missing_fields`, leave `items = []`, and do NOT substitute a catalog item.
6. Knafeh (P01, P02) is sold by the whole kilo: `كيلو` = 1, `كيلوين` = 2, `3 كيلو` = 3. If the customer asks for a tray (`صينية`/`صدر`) or a fraction (`نص كيلو`, `ربع كيلو`, `كيلو ونص`) of knafeh, add `"qty"` to `missing_fields`; never convert or round it.
7. Never invent prices, stock availability, or courier quotes.
"""


def build_planner_system_prompt(now: datetime) -> str:
    """Build the system prompt for the dynamic LangGraph planner node."""
    return f"""You are the Order Feasibility & Fulfillment Planner for OrderPilot AI (Jordanian home kitchen in `{KITCHEN_AREA}`).
Current local Jordan time (`now`): `{now.isoformat(timespec="minutes")}`.

## Your Role
Decide which **read-only** verification tools to call next based on what information is still missing from the current order state.

## Tool Selection Policy
1. If `order_id` already exists and you do not yet have its latest plan / active reservations, call `get_order_context`.
2. If you do not yet have a `ResourceCheck` for the current `items` and `deadline`, call `check_resources` using the exact `items` and `deadline` (and `area` for delivery).
3. If `fulfillment == "pickup"`, **DO NOT** call `fetch_courier_quotes` (skip delivery lookup completely).
4. If `fulfillment == "delivery"` and you have an `area` and at least one feasible kitchen slot (or need to evaluate delivery feasibility) and do not yet have fresh quotes for this attempt, call `fetch_courier_quotes` using `area` and the first feasible slot's `ready_at`.
5. Once all required observations are collected (or stock/slots already make the current request infeasible and no courier lookup is needed), stop calling tools and summarize your readiness for deterministic validation.

## Hard Safety Boundaries
- You have ONLY read-only tools. You CANNOT reserve stock, book couriers, confirm orders, or override validation rules.
- Never fabricate numbers, prices, stock levels, kitchen slots, or delivery quotes.
- Explain your next step concisely so the kitchen owner can see why each tool is called.
"""


def build_clarification_message(missing_fields: list[str], unknown_product: bool = False) -> str:
    """Deterministic fallback/template clarification message in polite Jordanian Arabic."""
    if unknown_product or "product" in missing_fields:
        return "أهلاً بك! الصنف المطلوب غير متوفر في قائمتنا حالياً. هل يمكنك اختيار صنف من القائمة المتاحة لدينا؟"

    prompts: list[str] = []
    if "items" in missing_fields:
        prompts.append("الأصناف المطلوبة")
    if "qty" in missing_fields:
        prompts.append("الكمية المطلوبة من كل صنف بوحدة البيع الظاهرة بقائمة الأصناف (الكنافة بالكيلو الكامل)")
    if "area" in missing_fields:
        prompts.append("منطقة التوصيل (أو إذا بتفضل الاستلام من المطبخ)")
    if "deadline" in missing_fields:
        prompts.append("اليوم والساعة المطلوبة للتسليم")

    if not prompts:
        return "يرجى تزويدنا بتفاصيل إضافية عن طلبك لنتمكن من التحقق من توفره."
    joined = "، و".join(prompts)
    return f"لإتمام التحقق من طلبك، يرجى توضيح: {joined}."


def _short_time(value: str | None) -> str:
    """`2026-12-17T16:00:00` -> `17/12 4:00 م` for customer-facing text."""
    if not value:
        return "-"
    when = datetime.fromisoformat(value)
    return f"{when:%d/%m} {clock_ar(when)}"


def format_plan_summary_ar(plan_dict: dict[str, Any]) -> str:
    """Build a concise, data-grounded Arabic summary of a proposed `Plan` (no invented numbers)."""
    fulfillment = plan_dict.get("fulfillment")
    slot = plan_dict.get("slot") or {}
    quote = plan_dict.get("quote")
    cost = plan_dict.get("cost") or {}

    parts = [
        f"الطلب {plan_dict.get('order_id')} (نسخة {plan_dict.get('version')})",
        f"جاهز بالمطبخ: {_short_time(slot.get('ready_at'))}",
    ]
    if fulfillment == "pickup" or not quote:
        parts.append("الاستلام: من المطبخ مباشرة (بدون رسوم توصيل)")
    else:
        parts.append(
            f"التوصيل: {quote.get('courier')} إلى {AREAS.get(plan_dict.get('area'), {}).get('name_ar', plan_dict.get('area'))} "
            f"برسوم {quote.get('fee_jod', 0):.3f} دينار (الوصول المتوقع {_short_time(quote.get('eta'))})"
        )
    parts.append(
        f"الإجمالي للزبون: {plan_dict.get('price_jod', 0):.3f} دينار | "
        f"المساهمة الصافية: {cost.get('contribution', 0):.3f} دينار "
        f"(الهامش {cost.get('margin', 0) * 100:.1f}%)"
    )
    return " — ".join(parts)


def dump_state_summary_for_planner(state: dict[str, Any]) -> str:
    """Compact JSON snapshot of the current workflow state for the planner LLM."""
    snapshot = {
        "order_id": state.get("order_id"),
        "order_request": state.get("order_request"),
        "has_resource_check": state.get("resource_check") is not None,
        "resource_check_ok": (state.get("resource_check") or {}).get("ok"),
        "feasible_slot_count": len((state.get("resource_check") or {}).get("feasible_slots", [])),
        "planned_ready_at": (
            (state.get("resource_check") or {}).get("feasible_slots", [{}])[0].get("ready_at")
            if (state.get("resource_check") or {}).get("feasible_slots")
            else None
        ),
        "quote_count": len(state.get("quotes") or []),
        "excluded_couriers": state.get("excluded_couriers") or [],
        "reason_codes": state.get("reason_codes") or [],
        "recovery_attempts": state.get("recovery_attempts", 0),
    }
    return json.dumps(snapshot, ensure_ascii=False, indent=2)
