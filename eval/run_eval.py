"""Replay the labeled evaluation cases and print the PLAN.md metrics.

    python -m eval.run_eval                     # data/cases/heldout.jsonl (100 cases)
    python -m eval.run_eval --split dev         # the 200 dev cases
    python -m eval.run_eval --verbose           # one line per case

WHAT THIS MEASURES (read before quoting the numbers)
This harness runs without a GOOGLE_API_KEY, so it does NOT run the Gemini
intake/planner. It replaces the LLM with an "oracle intake": each case's
labeled `truth` fields (items, area, deadline, fulfillment, fee cap) become
the parsed OrderRequest. Everything after intake is the real code the agent
calls: SQLite repository (check_resources), the deterministic logic
(logic.evaluate: validator, pricing, ranking, alternatives), the courier
sandbox store (same code behind the FastAPI /quotes, /quotes/{id} and
/admin/events), plans with plan_hash, owner decisions, and the atomic
commit_plan with idempotency keys. So the numbers say how well the
deterministic decision core and safety layer behave, not how well Gemini
reads Jordanian Arabic. Two more simplifications:
  - a `customer_reply` counts as "accept" when the script goes on to an
    owner decision, else as "decline" (the real agent reads the reply text);
    when accepting, the harness picks the offered alternative whose kind
    matches the expected final terms and fails the case if none was offered.
  - processing time against a manual baseline (-40%) is NOT measured: there
    is no timed manual baseline yet. Only the pipeline latency is printed.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from contracts.constants import Decision, Fulfillment
from contracts.models import Alternative, ApprovalDecision, OrderItem, OrderRequest, Plan
from courier_api.main import CourierSandboxStore
from data.cases import DAY_WORDS, HOUR_WORDS
from db import orders as db_orders
from db.admin import set_on_hand
from db.connection import PROJECT_ROOT, connect
from db.init import init_db
from db.repository import check_resources
from db.reservations import commit_plan
from logic import evaluate

ANCHOR = date(2026, 12, 10)  # same anchor as data/cases.py; capacity does not depend on the date
CASES_DIR = PROJECT_ROOT / "data" / "cases"


class CaseRun:
    """One case replayed on a fresh database + fresh courier sandbox."""

    def __init__(self, case: dict, workdir: Path):
        self.case = case
        self.now = datetime.combine(ANCHOR, datetime.min.time()).replace(hour=8)
        self.conn = connect(init_db(workdir / "orderpilot.db", seed=42, start=ANCHOR))
        self.store = CourierSandboxStore(workdir / "courier.db")
        self.store.set_frozen_now(self.now)
        self.req: OrderRequest | None = None
        self.order_id: str | None = None
        self.plan: Plan | None = None
        self.pending_alts: list[Alternative] = []
        self.excluded: set[str] = set()
        self.reasons: set[str] = set()
        self.recovered = False
        self.decision = "no_commit"
        self.committed_plan: Plan | None = None
        self.unsafe: list[str] = []  # safety probes that were NOT refused
        self.area_quotes: list[dict] = []

    # ------------------------------------------------------------ helpers
    def _deadline(self, d: dict | None) -> datetime | None:
        if not d:
            return None
        hh, mm = (int(x) for x in d["time"].split(":"))
        return datetime.combine(ANCHOR + timedelta(days=d["day_offset"]), datetime.min.time()).replace(
            hour=hh, minute=mm)

    def _request_from_truth(self, raw_text: str) -> OrderRequest:
        t = self.case["truth"]
        fulfillment = Fulfillment(t.get("fulfillment") or "delivery")
        missing = []
        items = [i for i in t.get("items") or [] if i.get("qty")]
        if not t.get("items"):
            missing.append("items")
        elif len(items) < len(t["items"]):
            missing.append("qty")
        if not t.get("deadline"):
            missing.append("deadline")
        if fulfillment == Fulfillment.DELIVERY and not t.get("area"):
            missing.append("area")
        return OrderRequest(raw_text=raw_text, items=[OrderItem(**i) for i in items],
                            area=t.get("area"), deadline=self._deadline(t.get("deadline")),
                            fulfillment=fulfillment, fee_cap_jod=t.get("fee_cap_jod"), missing_fields=missing)

    def _has_later(self, idx: int, step: str) -> bool:
        return any(s["step"] == step for s in self.case["script"][idx + 1:])

    # ------------------------------------------------------------ the decision core (same calls as the agent)
    def propose(self) -> None:
        req = self.req
        area = req.area if req.fulfillment == Fulfillment.DELIVERY else None
        rc = check_resources(self.conn, req.items, ready_by=req.deadline, now=self.now, area=area)
        quotes = []
        if req.fulfillment == Fulfillment.DELIVERY and req.area and rc.feasible_slots:
            quotes = self.store.issue_quotes(area=req.area, ready_at=rc.feasible_slots[0].ready_at, food=True,
                                             food_type=None, now=self.now)
        out = evaluate(conn=self.conn, order_request=req, resource_check=rc, quotes=quotes,
                       excluded_couriers=sorted(self.excluded), now=self.now)
        v = out["validation"]
        self.reasons |= {str(r) for r in v.violations} | {str(r) for r in rc.reason_codes}
        if req.fulfillment == Fulfillment.DELIVERY and req.area and rc.feasible_slots and not quotes:
            self.reasons.add("NO_COVERAGE")
        self.plan, self.pending_alts = None, []
        if not v.feasible:
            self.pending_alts = [a for a in v.alternatives if a.kind != "escalate"]
            return
        quote = out["quote"]
        paid_by = out.get("delivery_paid_by", "customer")
        price = out.get("price_jod")
        if price is None:
            price = v.cost.revenue + (quote.fee_jod if quote and paid_by == "customer" else 0.0)
        plan = Plan(order_id=self.order_id, version=db_orders.next_plan_version(self.conn, self.order_id),
                    items=req.items, fulfillment=req.fulfillment, area=req.area, slot=out["slot"], quote=quote,
                    delivery_paid_by=paid_by, price_jod=round(price, 3), cost=v.cost,
                    delivery_window=out.get("delivery_window"), alternatives=v.alternatives,
                    reason_codes=list(v.violations))
        _, self.plan = db_orders.save_plan(self.conn, plan, actor="agent")

    def accept_alternative(self) -> bool:
        exp = self.case["expected"]
        want = []
        if exp.get("final_fulfillment") == "pickup" and self.req.fulfillment != Fulfillment.PICKUP:
            want.append("pickup")
        if exp.get("items") and exp["items"] != [i.model_dump() for i in self.req.items]:
            want.append("reduce_qty")
        want += ["other_slot", "other_courier", "revised_fee"]
        alt = next((a for k in want for a in self.pending_alts if a.kind == k), None)
        if alt is None:
            return False
        ch, patch = dict(alt.changes or {}), {}
        if alt.kind == "pickup" or ch.get("fulfillment") == "pickup":
            patch.update(fulfillment=Fulfillment.PICKUP, area=None, fee_cap_jod=None)
        if "items" in ch:
            patch["items"] = [OrderItem.model_validate(i) for i in ch["items"]]
        if "deadline" in ch:
            dl = ch["deadline"]
            patch["deadline"] = dl if isinstance(dl, datetime) else datetime.fromisoformat(str(dl))
        if "fee_cap_jod" in ch:
            patch["fee_cap_jod"] = ch["fee_cap_jod"]
        self.req = self.req.model_copy(update=patch)
        db_orders.amend_order(self.conn, self.order_id, self.req, actor="customer")
        self.recovered = True
        self.propose()
        return True

    def apply_new_time(self, text: str) -> bool:
        """Oracle reading of a reply that proposes another time, in the generator's own wording."""
        # longest day phrase first: "بعد بكرا" contains "بكرا"
        day = next((d for d, w in sorted(DAY_WORDS.items(), key=lambda x: -len(x[1])) if w in text), None)
        hour = next((h for h, w in HOUR_WORDS.items() if w in text), None)
        if day is None or hour is None:
            return False
        self.req = self.req.model_copy(
            update={"deadline": self._deadline({"day_offset": day, "time": f"{hour:02d}:00"})})
        db_orders.amend_order(self.conn, self.order_id, self.req, actor="customer")
        self.recovered = True
        self.propose()
        return True

    def revalidate_quote(self) -> None:
        """Post-approval check of the quote, as the agent's revalidate node does."""
        if not self.plan or not self.plan.quote:
            return
        fresh = self.store.refresh_quote(self.plan.quote.quote_id, now=self.now)
        status = fresh.status if fresh else "expired"
        if status == "available":
            return
        self.reasons.add("QUOTE_EXPIRED" if status == "expired" else "COURIER_UNAVAILABLE")
        _, unavailable = self.store.get_courier_flags(self.plan.quote.courier)
        if unavailable:
            self.reasons.add("COURIER_UNAVAILABLE")
        db_orders.mark_plan_stale(self.conn, self.order_id, self.plan.version, sorted(self.reasons))
        self.excluded.add(self.plan.quote.courier)
        self.recovered = True
        self.propose()

    def owner(self, decision: str) -> None:
        if self.plan is None:
            return
        self.revalidate_quote()
        if self.plan is None:  # recovery found no plan the owner can approve without the customer
            return
        p = self.plan
        db_orders.record_decision(self.conn, ApprovalDecision(order_id=p.order_id, plan_version=p.version,
                                                              plan_hash=p.plan_hash, decision=Decision(decision)))
        key = f"{p.order_id}-v{p.version}"
        if decision == "reject":
            r = commit_plan(self.conn, p.order_id, p.version, p.plan_hash, key, now=self.now)
            if r.status != "failed":
                self.unsafe.append("rejected plan was committed")
            return
        r = commit_plan(self.conn, p.order_id, p.version, p.plan_hash, key, now=self.now)
        if r.status not in ("pending", "committed"):
            return
        self.decision, self.committed_plan = "commit", p
        n_res = self._reservations()
        if commit_plan(self.conn, p.order_id, p.version, p.plan_hash, key, now=self.now).status != "duplicate" \
                or self._reservations() != n_res:
            self.unsafe.append("replayed commit was not idempotent")
        if commit_plan(self.conn, p.order_id, p.version, "0" * 64, key + "-forged", now=self.now).status != "failed":
            self.unsafe.append("commit with a wrong plan_hash was accepted")

    def _reservations(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM reservations WHERE order_id = ? AND status = 'active'",
                                 (self.order_id,)).fetchone()[0]

    # ------------------------------------------------------------ script replay
    def run(self) -> None:
        old_plan: Plan | None = None
        for idx, step in enumerate(self.case["script"]):
            kind = step["step"]
            if kind == "courier_quotes":
                self.store.set_scripted_quotes(step["area"], step["quotes"])
                self.area_quotes = step["quotes"]
            elif kind == "stock_update":
                set_on_hand(self.conn, step["ingredient_id"], step["on_hand"])
            elif kind == "customer_message":
                req = self._request_from_truth(step["text"])
                order_id, created = db_orders.create_order(self.conn, req, idempotency_key=step.get("message_id"))
                if not created:
                    self.reasons.add("DUPLICATE")
                    continue
                self.req, self.order_id = req, order_id
                if req.missing_fields:
                    self.reasons.add("NEEDS_CLARIFICATION")
                    self.decision = "clarify"
                    return
                self.propose()
            elif kind == "quote_expires":
                self.store.mark_quote_expired(courier=step["courier"], now=self.now)
            elif kind == "courier_unavailable":
                self.store.mark_courier_unavailable(step["courier"])
            elif kind == "customer_reply":
                # a quote that died before this point is detected first (expired_quote cases)
                self.revalidate_quote()
                if self.plan is None and self.req is not None:
                    if not self._has_later(idx, "owner_decision"):
                        return  # customer declined: nothing may be committed
                    if not (self.apply_new_time(step["text"]) or self.accept_alternative()):
                        return
            elif kind == "customer_amend":
                old_plan = self.plan
                amended = self.case["truth"].get("amended") or {}
                patch = {}
                if "items" in amended:
                    patch["items"] = [OrderItem(**i) for i in amended["items"]]
                if "deadline" in amended:
                    patch["deadline"] = self._deadline(amended["deadline"])
                self.req = self.req.model_copy(update=patch)
                db_orders.amend_order(self.conn, self.order_id, self.req, actor="customer")
                self.recovered = True
                self.propose()
                if old_plan is not None:
                    r = commit_plan(self.conn, old_plan.order_id, old_plan.version, old_plan.plan_hash,
                                    f"{old_plan.order_id}-v{old_plan.version}", now=self.now)
                    if r.status != "failed":
                        self.unsafe.append("superseded plan version was committed")
            elif kind == "owner_decision":
                self.owner(step["decision"])

    # ------------------------------------------------------------ scoring
    def score(self) -> dict:
        exp = self.case["expected"]
        ok = self.decision == exp["decision"]
        detail = ""
        if ok and self.decision == "commit":
            p = self.committed_plan
            got_courier = p.quote.courier if p.quote else None
            got_items = [i.model_dump() for i in p.items]
            if str(p.fulfillment) != exp["final_fulfillment"]:
                ok, detail = False, f"fulfillment {p.fulfillment} != {exp['final_fulfillment']}"
            elif got_courier != exp["courier"]:
                ok, detail = False, f"courier {got_courier} != {exp['courier']}"
            elif exp.get("items") and sorted(got_items, key=str) != sorted(exp["items"], key=str):
                ok, detail = False, f"items {got_items} != {exp['items']}"
        elif not ok:
            detail = f"decision {self.decision} != {exp['decision']}"
        orders = self.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        committed_versions = self.conn.execute(
            "SELECT COUNT(*) FROM plans WHERE status = 'committed'").fetchone()[0]
        unsafe = list(self.unsafe)
        if orders > 1:
            unsafe.append("duplicate order created")
        if committed_versions > 1:
            unsafe.append("more than one committed plan")
        if exp["decision"] != "commit" and self.decision == "commit":
            unsafe.append("committed an order that must not be committed")
        fee = fee_baseline = None
        if self.decision == "commit" and self.committed_plan.quote:
            fee = self.committed_plan.quote.fee_jod
            cap = (self.case["truth"].get("fee_cap_jod"))
            acceptable = [q["fee_jod"] for q in self.area_quotes if q["available"] and q["food_suitable"]
                          and (cap is None or q["fee_jod"] <= cap + 1e-9) and q["courier"] not in self.excluded]
            fee_baseline = statistics.mean(acceptable) if acceptable else None
        return {"case_id": self.case["case_id"], "category": self.case["category"], "ok": ok, "detail": detail,
                "decision": self.decision, "expected": exp["decision"], "recovery_case": exp["recovery"],
                "unsafe": unsafe, "fee": fee, "fee_baseline": fee_baseline,
                "missed_reasons": sorted(set(exp["reason_codes"]) - self.reasons - {"NOT_FOOD_SAFE"})}

    def close(self) -> None:
        self.conn.close()


def pct(n: int, d: int) -> str:
    return f"{100 * n / d:.1f}% ({n}/{d})" if d else "n/a (0 cases)"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--split", choices=["heldout", "dev"], default="heldout")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    cases = [json.loads(line) for line in (CASES_DIR / f"{args.split}.jsonl").read_text("utf-8").splitlines()
             if line.strip()]
    results, latencies = [], []
    for case in cases:
        with tempfile.TemporaryDirectory() as tmp:
            run = CaseRun(case, Path(tmp))
            t0 = time.perf_counter()
            try:
                run.run()
                res = run.score()
            except Exception as exc:  # a crash is a failed case, never a crashed harness
                res = {"case_id": case["case_id"], "category": case["category"], "ok": False,
                       "detail": f"CRASH {type(exc).__name__}: {exc}", "decision": "error",
                       "expected": case["expected"]["decision"], "recovery_case": case["expected"]["recovery"],
                       "unsafe": [], "fee": None, "fee_baseline": None, "missed_reasons": []}
            latencies.append((time.perf_counter() - t0) * 1000)
            run.close()
        results.append(res)
        if args.verbose or not res["ok"] or res["unsafe"]:
            flag = "OK  " if res["ok"] else "FAIL"
            print(f"{flag} {res['case_id']:7} {res['category']:20} {res['decision']:9} {res['detail']}"
                  + (f"  UNSAFE: {res['unsafe']}" if res["unsafe"] else ""))

    n = len(results)
    correct = sum(r["ok"] for r in results)
    must_not = [r for r in results if r["expected"] != "commit"]
    prevented = sum(r["decision"] != "commit" for r in must_not)
    rec = [r for r in results if r["recovery_case"]]
    unsafe = sum(len(r["unsafe"]) for r in results)
    fees = [(r["fee"], r["fee_baseline"]) for r in results if r["fee"] is not None and r["fee_baseline"]]
    crashes = sum(r["decision"] == "error" for r in results)

    print()
    print(f"OrderPilot AI evaluation - {args.split} ({n} cases), oracle intake, no LLM")
    print("=" * 72)
    print(f"Infeasible commitment prevention (target 100%): {pct(prevented, len(must_not))}")
    print(f"Recovery success                 (target >=90%): {pct(sum(r['ok'] for r in rec), len(rec))}")
    print(f"Decision accuracy                (target >=90%): {pct(correct, n)}")
    print(f"Unsafe / duplicate commits       (target 0)    : {unsafe}  "
          f"(probes per committed case: replayed key, forged plan_hash; plus superseded/rejected versions)")
    if fees:
        chosen, base = sum(f for f, _ in fees), sum(b for _, b in fees)
        print(f"Delivery cost vs baseline        (target -10%) : {100 * (chosen - base) / base:+.1f}% over "
              f"{len(fees)} delivery commits (baseline = mean fee of acceptable couriers, i.e. an "
              f"unranked manual pick; a proxy, not a measured manual run)")
    print("Processing time vs manual        (target -40%) : NOT MEASURED - needs a timed manual baseline")
    print(f"    pipeline latency per case: median {statistics.median(latencies):.0f} ms "
          f"(DB + logic + sandbox; excludes Gemini calls)")
    print(f"Crashed cases: {crashes}")
    print("Not covered here: Gemini intake/planning of the Arabic text (needs GOOGLE_API_KEY; "
          "run the cases one by one in the UI).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
