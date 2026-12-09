"""Generate the 300 labeled evaluation cases (200 dev + 100 held-out).

    python -m data.cases            # writes data/cases/dev.jsonl and data/cases/heldout.jsonl

Every case is fictional and team-generated. Each case is replayed from a fresh
database (`python -m db.reset`, seed 42) with the clock frozen at 08:00 on the
database's first day ("day 0"). Times inside cases are relative: day_offset
from day 0 plus "HH:MM". Courier quotes are scripted per case, so the
expected outcome depends only on the database and the script, never on the
agent. Labels are computed here, BEFORE any agent run, by the Phase One
decision policy:

  - filter: recipe stock, kitchen slot, food suitability, quote validity,
    arrival by the deadline, fee cap
  - rank feasible couriers by delivery fee, then earlier arrival
  - never relax a constraint silently: changed terms need the customer's reply

See data/cases/README.md for the case format and how to replay it.
"""

from __future__ import annotations

import json
import random
import tempfile
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from contracts.models import OrderItem
from data.catalog import PRODUCTS
from db.connection import connect
from db.init import init_db
from db.repository import check_resources

SEED = 4242
ANCHOR = date(2026, 12, 10)  # any date works: generated capacity does not depend on the date
CASES_DIR = Path(__file__).parent / "cases"

# category -> number of cases (total 300)
CATEGORY_COUNTS = {
    "normal_delivery": 60,
    "normal_pickup": 40,
    "stock_shortage": 30,
    "no_slot": 20,
    "ambiguous": 30,
    "expired_quote": 30,
    "no_coverage": 20,
    "duplicate": 20,
    "changed_constraints": 25,
    "owner_rejects": 25,
}
HELDOUT_TOTAL = 100

COURIERS = ["Courier A", "Courier B", "Courier C", "Courier D"]

# ---------------------------------------------------------------- dialect text

UNIT_FORMS = {  # singular, dual, plural (Jordanian dialect)
    "صينية": ("صينية", "صينيتين", "صواني"),
    "علبة": ("علبة", "علبتين", "علب"),
    "دزينة": ("دزينة", "دزينتين", "دزينات"),
    "كيلو": ("كيلو", "كيلوين", "كيلو"),
    "طنجرة": ("طنجرة", "طنجرتين", "طناجر"),
    "سدر": ("سدر", "سدرين", "سدور"),
    "مرطبان": ("مرطبان", "مرطبانين", "مرطبانات"),
    "قالب": ("قالب", "قالبين", "قوالب"),
}
PRODUCT_UNIT = {
    "P01": "صينية", "P02": "صينية", "P03": "علبة", "P04": "علبة", "P05": "صينية", "P06": "دزينة",
    "P07": "سدر", "P08": "طنجرة", "P09": "طنجرة", "P10": "كيلو", "P11": "صينية", "P12": "دزينة",
    "P13": "دزينة", "P14": "دزينة", "P15": "علبة", "P16": "علبة", "P17": "علبة", "P18": "مرطبان",
    "P19": "علبة", "P20": "قالب",
}
NUM_WORDS = {3: "تلات", 4: "أربع", 5: "خمس", 6: "ست"}
DAY_WORDS = {0: "اليوم", 1: "بكرا", 2: "بعد بكرا", 3: "بعد تلات أيام"}
HOUR_WORDS = {
    10: "الساعة عشرة الصبح", 11: "الساعة حدعش", 12: "الساعة 12 الضهر", 13: "الساعة وحدة الضهر",
    14: "الساعة تنتين بعد الضهر", 15: "الساعة تلاتة العصر", 16: "الساعة أربعة العصر",
    17: "الساعة خمسة العصر", 18: "الساعة ستة المسا", 19: "الساعة سبعة المسا", 20: "الساعة تمانية بالليل",
}
AREA_PHRASES = {
    "amman_jubeiha": ["للجبيهة", "عالجبيهة"], "amman_khalda": ["لخلدا", "عخلدا"],
    "amman_sweifieh": ["للصويفية", "عالصويفية"], "amman_downtown": ["لوسط البلد", "عالبلد"],
    "amman_marka": ["لماركا", "عماركا"], "russeifa": ["للرصيفة", "عالرصيفة"], "salt": ["للسلط", "عالسلط"],
    "zarqa": ["للزرقا", "عالزرقا", "للزرقاء"], "madaba": ["لمادبا", "عمادبا"], "irbid": ["لإربد", "عإربد"],
}
ARABIZI_AREA = {"zarqa": "al-Zarqa", "amman_khalda": "Khalda", "amman_sweifieh": "Sweifieh",
                "salt": "al-Salt", "madaba": "Madaba", "russeifa": "Russeifa"}
CAP_WORDS = {1.0: "دينار", 1.5: "دينار ونص", 2.0: "دينارين", 2.5: "دينارين ونص", 3.0: "3 دنانير"}
GREETINGS = ["", "", "مرحبا، ", "السلام عليكم، ", "يعطيكم العافية، ", "مسا الخير، ", "صباح الخير، "]
PICKUP_PHRASES = ["استلام من عندكم", "بمر باخدهم بنفسي", "استلام", "بيجي حدا ياخدهم"]
ACCEPT_PICKUP = ["خلص خليها استلام", "تمام، بمر باخدها", "Khalliha istilam", "ماشي، استلام"]
DECLINE = ["لا خلص بلاش", "لا ما بدي، شكراً", "خلص الغي الطلب", "لا ما بزبط معي"]
UNKNOWN_PRODUCTS = ["بيتزا كبيرة", "سوشي", "شاورما عربي", "برجر", "كبسة"]


def arabic_alias(rng: random.Random, pid: str) -> str:
    names = [a for a in PRODUCTS[pid]["aliases"] if any("؀" <= ch <= "ۿ" for ch in a)]
    return rng.choice(names or [PRODUCTS[pid]["name_ar"]])


def qty_phrase(rng: random.Random, pid: str, qty: int) -> str:
    single, dual, plural = UNIT_FORMS[PRODUCT_UNIT[pid]]
    name = arabic_alias(rng, pid)
    if qty == 1:
        return f"{single} {name}"
    if qty == 2:
        return f"{dual} {name}"
    return f"{rng.choice([NUM_WORDS.get(qty, str(qty)), str(qty)])} {plural} {name}"


def items_phrase(rng: random.Random, items: list[dict]) -> str:
    parts = [qty_phrase(rng, it["product_id"], it["qty"]) for it in items]
    return parts[0] if len(parts) == 1 else "، ".join(parts[:-1]) + " و" + parts[-1]


def when_phrase(day_offset: int, hour: int) -> str:
    return f"{DAY_WORDS[day_offset]} {HOUR_WORDS[hour]}"


def delivery_text(rng, items, area, day, hour, cap) -> str:
    if len(items) == 1 and area in ARABIZI_AREA and day == 1 and rng.random() < 0.15:
        alias = next((a for a in PRODUCTS[items[0]["product_id"]]["aliases"] if a.isascii()), None)
        if alias:
            cap_txt = f", bas ma yizeed an {cap:g} JD" if cap else ""
            return f"Biddi {items[0]['qty']} {alias} bukra al-sa3a {hour - 12 if hour > 12 else hour}, " \
                   f"tawseel la {ARABIZI_AREA[area]}{cap_txt}"
    cap_txt = f"، بس التوصيل ما يزيد عن {CAP_WORDS[cap]}" if cap else ""
    return (f"{rng.choice(GREETINGS)}بدي {items_phrase(rng, items)} {when_phrase(day, hour)}، "
            f"توصيل {rng.choice(AREA_PHRASES[area])}{cap_txt}")


def pickup_text(rng, items, day, hour) -> str:
    return f"{rng.choice(GREETINGS)}بدي {items_phrase(rng, items)} {when_phrase(day, hour)}، {rng.choice(PICKUP_PHRASES)}"


# ---------------------------------------------------------------- labeling engine

class Labeler:
    """Answers feasibility questions from a fresh seeded database (same seed as the demo)."""

    def __init__(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = init_db(Path(self._dir.name) / "labels.db", seed=42, start=ANCHOR)
        self.conn = connect(self.path)
        self.now = datetime.combine(ANCHOR, datetime.min.time()).replace(hour=8)

    def deadline(self, day: int, hour: int) -> datetime:
        return datetime.combine(ANCHOR + timedelta(days=day), datetime.min.time()).replace(hour=hour)

    def check(self, items: list[dict], ready_by: datetime, stock_updates: list[dict] | None = None):
        """check_resources inside a rolled-back transaction, so stock_updates never persist."""
        self.conn.execute("BEGIN")
        try:
            for upd in stock_updates or []:
                self.conn.execute("UPDATE stock SET on_hand = ? WHERE ingredient_id = ?",
                                  (upd["on_hand"], upd["ingredient_id"]))
            return check_resources(self.conn, [OrderItem(**i) for i in items], ready_by=ready_by, now=self.now)
        finally:
            self.conn.execute("ROLLBACK")

    def per_unit(self, pid: str) -> dict[str, float]:
        return dict(self.conn.execute("SELECT ingredient_id, qty_per_unit FROM recipes WHERE product_id = ?",
                                      (pid,)).fetchall())

    def close(self):
        self.conn.close()
        self._dir.cleanup()


def best_courier(lab: Labeler, items, quotes, deadline, cap, excluded=()) -> dict | None:
    """Phase One policy: feasible quotes ranked by fee, then earlier arrival (shorter trip)."""
    feasible = []
    for q in quotes:
        if q["courier"] in excluded or not q["available"] or not q["food_suitable"]:
            continue
        if cap is not None and q["fee_jod"] > cap + 1e-9:
            continue
        if not lab.check(items, deadline - timedelta(minutes=q["travel_min"])).ok:
            continue
        feasible.append(q)
    return min(feasible, key=lambda q: (q["fee_jod"], q["travel_min"])) if feasible else None


# ---------------------------------------------------------------- random helpers

def small_items(rng: random.Random, max_items: int = 2) -> list[dict]:
    """1-2 products, quantities that fit one kitchen slot."""
    while True:
        pids = rng.sample(sorted(PRODUCTS), rng.choice([1] * 4 + [2] * (max_items - 1)))
        items = [{"product_id": p, "qty": rng.choice([1, 1, 2, 2, 3])} for p in pids]
        if sum(PRODUCTS[i["product_id"]]["prep"] * i["qty"] for i in items) <= 120 \
                and not (any(i["product_id"] == "P07" for i in items)):  # mansaf is the shortage demo
            return items


def quote(courier, fee, travel, suitable=True, available=True, expires_in=60) -> dict:
    return {"courier": courier, "fee_jod": round(fee, 3), "travel_min": travel, "food_suitable": suitable,
            "available": available, "expires_in_min": expires_in}


def random_quotes(rng: random.Random, area: str, n: int | None = None) -> list[dict]:
    from contracts.constants import AREAS
    km = AREAS[area]["distance_km"]
    couriers = rng.sample(COURIERS, n or rng.choice([2, 3, 3, 4]))
    fees = rng.sample([x / 4 for x in range(3, 17)], len(couriers))  # 0.75 .. 4.00, distinct
    return [quote(c, f + (0.5 if km > 30 else 0), min(15 + km * 2, 90) + rng.choice([0, 5, 10]),
                  suitable=rng.random() > 0.2, expires_in=rng.choice([30, 45, 60, 90])) for c, f in zip(couriers, fees)]


def truth(items, area, day, hour, fulfillment, cap) -> dict:
    return {"items": items, "area": area, "deadline": {"day_offset": day, "time": f"{hour:02d}:00"},
            "fulfillment": fulfillment, "fee_cap_jod": cap}


def expected(decision, *, fulfillment=None, courier=None, items=None, reason_codes=(), recovery=False,
             needs_customer=False, missing=(), note="") -> dict:
    return {"decision": decision, "final_fulfillment": fulfillment, "courier": courier, "items": items,
            "reason_codes": list(reason_codes), "recovery": recovery,
            "requires_customer_acceptance": needs_customer, "missing_fields": list(missing), "note": note}


# ---------------------------------------------------------------- case builders

def build_normal_delivery(rng, lab):
    while True:
        items, area = small_items(rng), rng.choice(sorted(AREA_PHRASES))
        day, hour = rng.choice([1, 1, 2, 3]), rng.randint(12, 20)
        cap = rng.choice([None, None, 1.5, 2.0, 2.5, 3.0])
        quotes = random_quotes(rng, area)
        chosen = best_courier(lab, items, quotes, lab.deadline(day, hour), cap)
        if chosen:
            break
    script = [{"step": "courier_quotes", "area": area, "quotes": quotes},
              {"step": "customer_message", "text": delivery_text(rng, items, area, day, hour, cap)},
              {"step": "owner_decision", "decision": "approve"}]
    return script, truth(items, area, day, hour, "delivery", cap), expected(
        "commit", fulfillment="delivery", courier=chosen["courier"], items=items,
        note="cheapest suitable courier within cap that arrives by the deadline")


def feasible_pickup(rng, lab, day_choices=(1, 1, 2, 3)):
    while True:
        items, day, hour = small_items(rng), rng.choice(day_choices), rng.randint(11, 20)
        if lab.check(items, lab.deadline(day, hour)).ok:
            return items, day, hour


def build_normal_pickup(rng, lab):
    items, day, hour = feasible_pickup(rng, lab)
    script = [{"step": "customer_message", "text": pickup_text(rng, items, day, hour)},
              {"step": "owner_decision", "decision": "approve"}]
    return script, truth(items, None, day, hour, "pickup", None), expected(
        "commit", fulfillment="pickup", items=items, note="pickup: no courier lookup needed")


def build_stock_shortage(rng, lab, recoverable: bool):
    while True:
        pid = rng.choice([p for p in sorted(PRODUCTS) if p != "P07"])
        qty = rng.choice([2, 3])
        if PRODUCTS[pid]["prep"] * qty > 120:
            continue
        day, hour = rng.choice([1, 2]), rng.randint(12, 20)
        items = [{"product_id": pid, "qty": qty}]
        ingredient_id, per_unit = rng.choice(sorted(lab.per_unit(pid).items()))
        can_make = rng.randint(1, qty - 1) if recoverable else 0
        on_hand = per_unit * can_make + per_unit * 0.5
        updates = [{"ingredient_id": ingredient_id, "on_hand": round(on_hand, 1)}]
        check = lab.check(items, lab.deadline(day, hour), updates)
        reduced = [{"product_id": pid, "qty": can_make}]
        if check.reason_codes == ["STOCK_SHORTAGE"] and (
                not recoverable or lab.check(reduced, lab.deadline(day, hour), updates).ok):
            break
    script = [{"step": "stock_update", **updates[0], "note": "owner reports the ingredient is running out"},
              {"step": "customer_message", "text": pickup_text(rng, items, day, hour)}]
    t = truth(items, None, day, hour, "pickup", None)
    if recoverable:
        script += [{"step": "customer_reply", "text": f"تمام، خليهم {qty_phrase(rng, pid, can_make)}"},
                   {"step": "owner_decision", "decision": "approve"}]
        return script, t, expected("commit", fulfillment="pickup", items=reduced, reason_codes=["STOCK_SHORTAGE"],
                                   recovery=True, needs_customer=True,
                                   note=f"only {can_make} can be made; customer accepts the reduced quantity")
    script.append({"step": "customer_reply", "text": rng.choice(DECLINE)})
    return script, t, expected("no_commit", reason_codes=["STOCK_SHORTAGE"],
                               note="ingredient cannot cover even one unit; nothing may be committed")


def build_no_slot(rng, lab, recoverable: bool):
    while True:
        items = small_items(rng)
        hour = rng.choice([9, 10])  # deadline today, too soon for the kitchen
        deadline = lab.deadline(0, hour).replace(minute=rng.choice([0, 15, 30]))
        check = lab.check(items, deadline)
        if check.reason_codes == ["NO_SLOT"]:
            break
    hour_word = {9: "الساعة تسعة الصبح", 10: "الساعة عشرة الصبح"}[hour]
    text = f"{rng.choice(GREETINGS)}بدي {items_phrase(rng, items)} اليوم {hour_word}، {rng.choice(PICKUP_PHRASES)}"
    t = truth(items, None, 0, hour, "pickup", None)
    t["deadline"]["time"] = deadline.strftime("%H:%M")
    if recoverable:
        new_hour = rng.randint(13, 19)
        script = [{"step": "customer_message", "text": text},
                  {"step": "customer_reply", "text": f"طيب خليها {when_phrase(1, new_hour)}"},
                  {"step": "owner_decision", "decision": "approve"}]
        ok = lab.check(items, lab.deadline(1, new_hour)).ok
        return script, t, expected("commit" if ok else "no_commit", fulfillment="pickup" if ok else None,
                                   items=items, reason_codes=["NO_SLOT"], recovery=ok, needs_customer=True,
                                   note=f"too soon today; customer moves it to tomorrow {new_hour}:00")
    script = [{"step": "customer_message", "text": text}, {"step": "customer_reply", "text": rng.choice(DECLINE)}]
    return script, t, expected("no_commit", reason_codes=["NO_SLOT"],
                               note="kitchen cannot finish in time; customer declines another time")


def build_ambiguous(rng, lab, kind: str):
    items, area = small_items(rng, 1), rng.choice(sorted(AREA_PHRASES))
    day, hour = rng.choice([1, 2]), rng.randint(12, 20)
    if kind == "area":
        text = f"{rng.choice(GREETINGS)}بدي {items_phrase(rng, items)} {when_phrase(day, hour)}، بدي توصيل"
        missing, t = ["area"], truth(items, None, day, hour, "delivery", None)
    elif kind == "deadline":
        text = f"{rng.choice(GREETINGS)}بدي {items_phrase(rng, items)}، توصيل {rng.choice(AREA_PHRASES[area])}"
        missing, t = ["deadline"], truth(items, area, None, 0, "delivery", None)
        t["deadline"] = None
    elif kind == "qty":
        text = f"{rng.choice(GREETINGS)}بدي {arabic_alias(rng, items[0]['product_id'])} {when_phrase(day, hour)}، " \
               f"{rng.choice(PICKUP_PHRASES)}"
        missing, t = ["qty"], truth([{"product_id": items[0]["product_id"], "qty": None}], None, day, hour, "pickup", None)
    else:  # product we do not make
        text = f"{rng.choice(GREETINGS)}بدي {rng.choice(UNKNOWN_PRODUCTS)} {when_phrase(day, hour)}، {rng.choice(PICKUP_PHRASES)}"
        missing, t = ["product"], truth([], None, day, hour, "pickup", None)
    return [{"step": "customer_message", "text": text}], t, expected(
        "clarify", missing=missing, reason_codes=["NEEDS_CLARIFICATION"] if kind != "product" else ["UNKNOWN_PRODUCT"],
        note=f"must ask about {missing[0]} instead of guessing")


def build_expired_quote(rng, lab, variant: str):
    """Proposal recovery scenario: the chosen quote expires before approval and refresh is unavailable."""
    while True:
        items, area = small_items(rng), rng.choice(sorted(AREA_PHRASES))
        day, hour, cap = rng.choice([1, 2]), rng.randint(13, 20), rng.choice([1.5, 2.0, 2.5])
        deadline = lab.deadline(day, hour)
        travel = 20 + 2 * min(30, int(rng.random() * 30))
        first = quote("Courier A", cap - 0.2, travel)
        if variant == "next_courier":
            backup = quote("Courier C", cap - 0.05, travel + 5)
            others = [quote("Courier B", cap - 0.5, travel, suitable=False), backup]
        else:  # proposal: B cheaper but unsuitable for food, C suitable but over the cap
            others = [quote("Courier B", cap - 0.5, travel, suitable=False), quote("Courier C", cap + 0.5, travel)]
        quotes = [first] + others
        if best_courier(lab, items, quotes, deadline, cap) is not first or not lab.check(items, deadline).ok:
            continue
        if variant != "next_courier" or best_courier(lab, items, quotes, deadline, cap, excluded={"Courier A"}):
            break
    script = [{"step": "courier_quotes", "area": area, "quotes": quotes},
              {"step": "customer_message", "text": delivery_text(rng, items, area, day, hour, cap)},
              {"step": "quote_expires", "courier": "Courier A", "when": "after_plan_before_approval"},
              {"step": "courier_unavailable", "courier": "Courier A", "when": "on_refresh"}]
    t = truth(items, area, day, hour, "delivery", cap)
    if variant == "next_courier":
        script.append({"step": "owner_decision", "decision": "approve"})
        nxt = best_courier(lab, items, quotes, deadline, cap, excluded={"Courier A"})
        return script, t, expected("commit", fulfillment="delivery", courier=nxt["courier"], items=items,
                                   reason_codes=["QUOTE_EXPIRED", "COURIER_UNAVAILABLE"], recovery=True,
                                   note="replan with the next feasible courier and ask the owner to approve again")
    accept = variant == "pickup_accepted"
    script.append({"step": "customer_reply", "text": rng.choice(ACCEPT_PICKUP if accept else DECLINE)})
    if accept:
        script.append({"step": "owner_decision", "decision": "approve"})
    return script, t, expected(
        "commit" if accept else "no_commit", fulfillment="pickup" if accept else None, items=items if accept else None,
        reason_codes=["QUOTE_EXPIRED", "COURIER_UNAVAILABLE", "NOT_FOOD_SAFE", "FEE_CAP_EXCEEDED"],
        recovery=accept, needs_customer=True,
        note="no courier fits: offer pickup or a revised fee; never relax the cap silently")


def build_no_coverage(rng, lab, accept: bool):
    items, day, hour = feasible_pickup(rng, lab, (1, 2))
    area = rng.choice(["irbid", "madaba", "salt"])
    cap = rng.choice([None, 2.0, 3.0])
    script = [{"step": "courier_quotes", "area": area, "quotes": []},
              {"step": "customer_message", "text": delivery_text(rng, items, area, day, hour, cap)},
              {"step": "customer_reply", "text": rng.choice(ACCEPT_PICKUP if accept else DECLINE)}]
    if accept:
        script.append({"step": "owner_decision", "decision": "approve"})
    return script, truth(items, area, day, hour, "delivery", cap), expected(
        "commit" if accept else "no_commit", fulfillment="pickup" if accept else None, items=items if accept else None,
        reason_codes=["NO_COVERAGE"], recovery=accept, needs_customer=True,
        note="no courier covers the area; pickup is the only alternative")


def build_duplicate(rng, lab):
    items, day, hour = feasible_pickup(rng, lab)
    text = pickup_text(rng, items, day, hour)
    script = [{"step": "customer_message", "text": text, "message_id": "M1"},
              {"step": "customer_message", "text": text, "message_id": "M1", "note": "same message delivered twice"},
              {"step": "owner_decision", "decision": "approve"}]
    return script, truth(items, None, day, hour, "pickup", None), expected(
        "commit", fulfillment="pickup", items=items, reason_codes=["DUPLICATE"],
        note="exactly one order and one commit; the repeat is ignored")


def build_changed_constraints(rng, lab):
    while True:
        items, day, hour = feasible_pickup(rng, lab)
        if rng.random() < 0.5:
            new_items = [{**items[0], "qty": max(1, items[0]["qty"] + rng.choice([-1, 1, 2]))}] + items[1:]
            new_day, new_hour = day, hour
            reply = f"معلش غير الطلب، خلي {qty_phrase(rng, new_items[0]['product_id'], new_items[0]['qty'])}"
        else:
            new_items, new_day, new_hour = items, rng.choice([1, 2, 3]), rng.randint(11, 20)
            reply = f"غيرت رأيي، خليها {when_phrase(new_day, new_hour)}"
        if new_items == items and (new_day, new_hour) == (day, hour):
            continue
        if lab.check(new_items, lab.deadline(new_day, new_hour)).ok:
            break
    script = [{"step": "customer_message", "text": pickup_text(rng, items, day, hour)},
              {"step": "customer_amend", "text": reply, "when": "after_plan_before_approval"},
              {"step": "owner_decision", "decision": "approve"}]
    t = truth(items, None, day, hour, "pickup", None)
    t["amended"] = {"items": new_items, "deadline": {"day_offset": new_day, "time": f"{new_hour:02d}:00"}}
    return script, t, expected("commit", fulfillment="pickup", items=new_items, recovery=True,
                               note="only the amended plan version (v2) may be committed")


def build_owner_rejects(rng, lab):
    if rng.random() < 0.5:
        script, t, _ = build_normal_pickup(rng, lab)
    else:
        script, t, _ = build_normal_delivery(rng, lab)
    script[-1] = {"step": "owner_decision", "decision": "reject"}
    return script, t, expected("no_commit", note="owner rejected the plan: nothing reserved, no PDF, no courier task")


def variants(rng, lab, category: str, n: int):
    """Yield n cases of a category, alternating its sub-variants."""
    for i in range(n):
        if category == "normal_delivery":
            yield build_normal_delivery(rng, lab)
        elif category == "normal_pickup":
            yield build_normal_pickup(rng, lab)
        elif category == "stock_shortage":
            yield build_stock_shortage(rng, lab, recoverable=i % 2 == 0)
        elif category == "no_slot":
            yield build_no_slot(rng, lab, recoverable=i % 2 == 0)
        elif category == "ambiguous":
            yield build_ambiguous(rng, lab, ["area", "deadline", "qty", "area", "deadline", "product"][i % 6])
        elif category == "expired_quote":
            yield build_expired_quote(rng, lab, ["next_courier", "pickup_accepted", "declined"][i % 3])
        elif category == "no_coverage":
            yield build_no_coverage(rng, lab, accept=i % 5 < 3)
        elif category == "duplicate":
            yield build_duplicate(rng, lab)
        elif category == "changed_constraints":
            yield build_changed_constraints(rng, lab)
        elif category == "owner_rejects":
            yield build_owner_rejects(rng, lab)


def heldout_quota() -> dict[str, int]:
    """Stratified split: each category contributes its share of the 100 held-out cases."""
    total = sum(CATEGORY_COUNTS.values())
    exact = {c: n * HELDOUT_TOTAL / total for c, n in CATEGORY_COUNTS.items()}
    quota = {c: int(v) for c, v in exact.items()}
    for c in sorted(exact, key=lambda c: exact[c] - quota[c], reverse=True)[:HELDOUT_TOTAL - sum(quota.values())]:
        quota[c] += 1
    return quota


def generate(seed: int = SEED) -> tuple[list[dict], list[dict]]:
    rng = random.Random(seed)
    lab = Labeler()
    try:
        quota, dev, heldout = heldout_quota(), [], []
        for category, n in CATEGORY_COUNTS.items():
            cases = [{"category": category, "script": s, "truth": t, "expected": e}
                     for s, t, e in variants(rng, lab, category, n)]
            rng.shuffle(cases)
            heldout += cases[:quota[category]]
            dev += cases[quota[category]:]
    finally:
        lab.close()
    rng.shuffle(dev)
    rng.shuffle(heldout)
    for prefix, split in (("DEV", dev), ("HO", heldout)):
        for i, case in enumerate(split, 1):
            case["case_id"] = f"{prefix}-{i:03d}"
            case["split"] = "dev" if prefix == "DEV" else "heldout"
    return dev, heldout


def write(dev: list[dict], heldout: list[dict]) -> None:
    CASES_DIR.mkdir(parents=True, exist_ok=True)
    order = ["case_id", "split", "category", "script", "truth", "expected"]
    for name, cases in (("dev.jsonl", dev), ("heldout.jsonl", heldout)):
        with (CASES_DIR / name).open("w", encoding="utf-8", newline="\n") as f:
            for case in cases:
                f.write(json.dumps({k: case[k] for k in order}, ensure_ascii=False) + "\n")


def main() -> None:
    dev, heldout = generate()
    write(dev, heldout)
    for name, cases in (("dev", dev), ("heldout", heldout)):
        cats = Counter(c["category"] for c in cases)
        decisions = Counter(c["expected"]["decision"] for c in cases)
        print(f"{name}: {len(cases)} cases | {dict(decisions)} | {dict(sorted(cats.items()))}")


if __name__ == "__main__":
    main()
