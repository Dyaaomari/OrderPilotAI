"""OrderPilot AI - Streamlit front end.

    streamlit run ui/app.py      (or ./run.ps1 / ./run.sh, which also start the courier API)

Drives the real LangGraph agent (agent.OrderPilotAgent) with the real tools:
Gemini (GOOGLE_API_KEY from .env), the SQLite database (data/orderpilot.db),
the courier sandbox over HTTP (COURIER_API_URL, default http://127.0.0.1:8001)
and the deterministic logic package. Nothing here is mocked: every plan,
price and courier comes from the agent's tool calls.
"""

from __future__ import annotations

import sqlite3
import sys
import uuid
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # `streamlit run ui/app.py` puts ui/ on the path, not the project root
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import streamlit as st  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from contracts.constants import AREAS, Decision  # noqa: E402
from contracts.models import ApprovalDecision  # noqa: E402
from db.audit import list_events  # noqa: E402
from db.connection import checkpoint_path, db_path  # noqa: E402

load_dotenv(ROOT / ".env", override=True)  # a key saved after the first run must win over the empty one

st.set_page_config(page_title="OrderPilot AI", layout="wide")

EXAMPLES = {
    "Kunafa to Zarqa (recommended first)":
        "مرحبا، بدي 2 كنافة ناعمة بكرا الساعة 4 العصر توصيل للزرقاء، بس التوصيل ما يزيد عن 2 دينار",
    "Normal pickup":
        "بدي 3 صواني مقلوبة بعد بكرا الساعة 2 الظهر، رح اجي آخذهم من المطبخ",
    "Mansaf x2 (stock shortage)":
        "بدي 2 منسف بكرا الساعة 1 الظهر، بمر آخذهم من المطبخ",
    "Missing area (clarification)":
        "بدي علبة ورق عنب بكرا الساعة 5 توصيل",
    "Odd input":
        "شو الأخبار؟",
}

# Courier quotes for the Phase One Kunafa -> Zarqa story. They are loaded into the
# courier sandbox through its admin API; the agent still has to fetch, rank, refresh
# and validate them itself.
ZARQA_SCENARIO = [
    {"courier": "Courier A", "fee_jod": 1.80, "travel_min": 40, "food_suitable": True, "available": True,
     "expires_in_min": 60},
    {"courier": "Courier B", "fee_jod": 1.50, "travel_min": 40, "food_suitable": False, "available": True,
     "expires_in_min": 60},
    {"courier": "Courier C", "fee_jod": 2.50, "travel_min": 35, "food_suitable": True, "available": True,
     "expires_in_min": 60},
]


# ------------------------------------------------------------------ resources

@st.cache_resource
def get_conn() -> sqlite3.Connection:
    # Same settings as db.connection.connect(), but usable from Streamlit's worker threads.
    conn = sqlite3.connect(db_path(), timeout=10, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def courier_url() -> str:
    from agent import courier_api_url
    return courier_api_url()


def courier_health() -> tuple[bool, str]:
    try:
        r = httpx.get(f"{courier_url()}/health", timeout=2)
        return r.status_code == 200, f"HTTP {r.status_code}"
    except httpx.HTTPError as exc:
        return False, type(exc).__name__


def courier_event(payload: dict) -> None:
    try:
        r = httpx.post(f"{courier_url()}/admin/events", json=payload, timeout=5)
        if r.status_code == 200:
            st.sidebar.success(f"Sandbox: {payload.get('event')} OK")
        else:
            st.sidebar.error(f"Sandbox refused: {r.text[:200]}")
    except httpx.HTTPError as exc:
        st.sidebar.error(f"Courier API not reachable: {exc}")


def get_agent():
    """One agent per browser session; checkpoints are persisted in SQLite."""
    if "agent" in st.session_state:
        return st.session_state.agent, None
    from agent import (
        HttpCourierClient,
        LLMConfigError,
        OrderPilotAgent,
        create_gemini_llm,
        sqlite_checkpointer,
    )
    from logic import evaluate

    try:
        llm = create_gemini_llm()
    except LLMConfigError as exc:
        return None, str(exc)
    except Exception as exc:  # bad model name, missing package, ...
        return None, f"Gemini could not be initialised: {exc}"
    st.session_state.agent = OrderPilotAgent(conn=get_conn(), courier_client=HttpCourierClient(),
                                             logic=evaluate, llm=llm,
                                             checkpointer=sqlite_checkpointer(checkpoint_path()))
    return st.session_state.agent, None


def call_agent(label: str, fn, *args, **kwargs) -> None:
    """Run one agent turn; never let an exception crash the page."""
    with st.spinner(f"{label} ..."):
        try:
            # Always pass the wall clock: a resume must not reuse the order's start time.
            result = fn(*args, **kwargs, now=datetime.now())
        except Exception as exc:
            st.session_state.error = f"{label} failed: {type(exc).__name__}: {exc}"
            return
    st.session_state.error = None
    st.session_state.result = result
    st.session_state.history.append((label, result.get("outcome")))


# ------------------------------------------------------------------ rendering helpers

def product_names() -> dict[str, str]:
    rows = get_conn().execute("SELECT product_id, name_ar, name_en FROM products").fetchall()
    return {r["product_id"]: f"{r['name_ar']} ({r['name_en']})" for r in rows}


def fmt_dt(value) -> str:
    if not value:
        return "-"
    try:
        return datetime.fromisoformat(str(value)).strftime("%a %d %b %H:%M")
    except ValueError:
        return str(value)


def render_steps(steps: list[dict]) -> None:
    st.subheader("Agent steps (tools called)")
    if not steps:
        st.caption("No steps yet.")
        return
    rows = [{"#": i + 1, "ok": "✅" if s.get("ok", True) else "❌", "node": s.get("node"),
             "action": s.get("action"), "why": s.get("rationale", ""), "result": s.get("summary", "")}
            for i, s in enumerate(steps)]
    st.dataframe(rows, hide_index=True, width="stretch")


def render_plan(plan: dict, state: dict) -> None:
    names = product_names()
    c1, c2, c3 = st.columns(3)
    with c1:
        st.markdown("**Items**")
        for it in plan.get("items", []):
            st.write(f"- {it['qty']} × {names.get(it['product_id'], it['product_id'])}")
        st.markdown(f"**Fulfillment:** {plan.get('fulfillment')}"
                    + (f" → {AREAS.get(plan.get('area') or '', {}).get('name_en', plan.get('area'))}"
                       if plan.get("area") else ""))
    with c2:
        slot = plan.get("slot") or {}
        st.markdown("**Kitchen slot**")
        st.write(f"{fmt_dt(slot.get('start'))} – {fmt_dt(slot.get('end'))}")
        st.write(f"Ready at {fmt_dt(slot.get('ready_at'))} · free {slot.get('free_min')} min")
        rc = state.get("resource_check") or {}
        if rc:
            st.write(f"Stock check: {'OK' if not rc.get('shortages') else 'SHORTAGE'} · "
                     f"prep {rc.get('prep_minutes')} min")
    with c3:
        q = plan.get("quote")
        st.markdown("**Courier**")
        if q:
            st.write(f"{q['courier']} · {q['fee_jod']:.2f} JOD (paid by {plan.get('delivery_paid_by')})")
            st.write(f"Pickup {fmt_dt(q.get('pickup_at'))} · arrives {fmt_dt(q.get('eta'))}")
            st.write(f"Quote {q['quote_id']} expires {fmt_dt(q.get('expires_at'))}")
        else:
            st.write("Pickup from the kitchen (no courier)")
        win = plan.get("delivery_window")
        if win:
            st.write(f"Delivery window: {fmt_dt(win[0])} – {fmt_dt(win[1])}")

    cost = plan.get("cost") or {}
    m1, m2, m3 = st.columns(3)
    m1.metric("Customer price", f"{plan.get('price_jod', 0):.2f} JOD")
    m2.metric("Contribution", f"{cost.get('contribution', 0):.2f} JOD")
    m3.metric("Margin", f"{100 * cost.get('margin', 0):.1f}%")
    st.markdown("**Cost breakdown (JOD)**")
    st.table({k: [cost.get(k)] for k in ("revenue", "ingredients", "packaging", "labor",
                                         "delivery_merchant_paid", "contribution")})
    if plan.get("explanation_ar"):
        st.markdown("**Explanation**")
        st.info(plan["explanation_ar"])
    if plan.get("reason_codes"):
        st.write("Reason codes:", ", ".join(plan["reason_codes"]))
    alts = plan.get("alternatives") or []
    if alts:
        st.markdown("**Alternatives considered**")
        for a in alts:
            st.write(f"- {a.get('kind')}: {a.get('description_ar')}")


def render_approval(agent, res: dict) -> None:
    gate = res["interrupt"]
    plan = gate.get("plan") or res.get("proposed_plan") or {}
    st.header(f"Owner approval · {gate['order_id']} · plan v{gate['plan_version']}")
    st.caption(f"plan_hash {gate['plan_hash'][:16]}… — the commit only accepts this exact version and hash.")
    render_plan(plan, res.get("state") or {})

    decision_base = {"order_id": gate["order_id"], "plan_version": gate["plan_version"],
                     "plan_hash": gate["plan_hash"]}
    note = st.text_input("Note for the audit log (optional)", key="owner_note")
    b1, b2, b3 = st.columns(3)
    if b1.button("✅ Approve", type="primary", width="stretch"):
        call_agent("Approve", agent.resume_owner_decision, res["thread_id"],
                   ApprovalDecision(**decision_base, decision=Decision.APPROVE, note=note))
        st.rerun()
    if b3.button("❌ Reject", width="stretch"):
        call_agent("Reject", agent.resume_owner_decision, res["thread_id"],
                   ApprovalDecision(**decision_base, decision=Decision.REJECT, note=note))
        st.rerun()
    with b2.popover("✏️ Edit", width="stretch"):
        fulfillment = st.selectbox("Fulfillment", ["(keep)", "delivery", "pickup"])
        area = st.selectbox("Area", ["(keep)"] + sorted(AREAS))
        fee_cap = st.number_input("Fee cap JOD (0 = keep)", min_value=0.0, step=0.25)
        deadline = st.text_input("New deadline (YYYY-MM-DDTHH:MM, empty = keep)")
        if st.button("Send edit and re-plan"):
            overrides = {}
            if fulfillment != "(keep)":
                overrides["fulfillment"] = fulfillment
            if area != "(keep)":
                overrides["area"] = area
            if fee_cap > 0:
                overrides["fee_cap_jod"] = fee_cap
            if deadline.strip():
                overrides["deadline"] = deadline.strip()
            call_agent("Edit", agent.resume_owner_decision, res["thread_id"],
                       ApprovalDecision(**decision_base, decision=Decision.EDIT, note=note),
                       overrides=overrides or None)
            st.rerun()


def render_customer(agent, res: dict) -> None:
    gate = res["interrupt"]
    title = "The agent needs more information" if gate.get("kind") == "clarify" \
        else "Terms changed: the customer must accept an alternative"
    st.header(title)
    if gate.get("prompt_ar"):
        st.info(gate["prompt_ar"])
    if gate.get("missing_fields"):
        st.write("Missing:", ", ".join(gate["missing_fields"]))
    if gate.get("reason_codes"):
        st.write("Reason codes:", ", ".join(gate["reason_codes"]))
    for i, alt in enumerate(gate.get("alternatives") or []):
        c1, c2 = st.columns([4, 1])
        c1.write(f"**{alt.get('kind')}** — {alt.get('description_ar')}")
        if c2.button("Customer accepts", key=f"alt{i}"):
            call_agent("Customer accepts alternative", agent.resume_customer_reply, res["thread_id"],
                       action="accept_alternative", alternative=alt)
            st.rerun()
    reply = st.text_input("Customer reply (free text, Arabic is fine)", key="cust_reply")
    c1, c2 = st.columns(2)
    if c1.button("Send reply") and reply.strip():
        call_agent("Customer reply", agent.resume_customer_reply, res["thread_id"], reply.strip())
        st.rerun()
    if c2.button("Customer declines"):
        call_agent("Customer declines", agent.resume_customer_reply, res["thread_id"], action="decline")
        st.rerun()


def render_execution(res: dict) -> None:
    cr = res.get("commit_result") or {}
    if hasattr(cr, "model_dump"):
        cr = cr.model_dump(mode="json")
    outcome = res.get("outcome")
    st.header("Execution status")
    if cr:
        status = cr.get("status")
        colour = {"committed": "success", "pending": "warning", "duplicate": "info"}.get(status, "error")
        getattr(st, colour)(f"Commit status: **{status}** — {cr.get('message', '')}")
        c1, c2, c3 = st.columns(3)
        c1.metric("Order", cr.get("order_id") or "-")
        c2.metric("Plan version", cr.get("plan_version") or "-")
        c3.metric("Courier task", cr.get("courier_task_id") or ("-" if res.get("proposed_plan") else "pickup"))
        pdf = cr.get("pdf_path")
        if pdf and Path(pdf).exists():
            st.download_button("📄 Download confirmation PDF", Path(pdf).read_bytes(),
                               file_name=Path(pdf).name, mime="application/pdf")
            st.caption(f"Saved on disk: {pdf}")
        elif pdf:
            st.write(f"PDF path: {pdf} (not found on disk)")
        if status == "pending":
            st.warning("Some follow-up work (PDF / courier task) is still queued in the outbox. "
                       "It is retried without duplicates; the order is not shown as done until it finishes.")
    else:
        msg = {"no_commit": "Nothing was committed (no reservation, no PDF, no courier task).",
               "rejected": "The owner rejected the plan. Nothing was committed.",
               "escalated": "No safe plan exists. Escalated to the owner; nothing was committed.",
               "error": "The agent stopped with an error. Nothing was committed."}.get(
            outcome, f"Finished with outcome: {outcome}")
        st.info(msg)
    if res.get("error_message"):
        st.error(res["error_message"])
    if res.get("reason_codes"):
        st.write("Reason codes:", ", ".join(map(str, res["reason_codes"])))


def render_audit(order_id: str | None) -> None:
    if not order_id:
        return
    st.subheader(f"Audit log (SQLite) · {order_id}")
    events = list_events(get_conn(), order_id)
    st.dataframe([{"id": e["audit_id"], "time": e.get("ts"), "actor": e.get("actor"),
                   "action": e.get("action"), "details": str(e.get("details"))[:200]} for e in events],
                 hide_index=True, width="stretch")


# ------------------------------------------------------------------ page

st.session_state.setdefault("result", None)
st.session_state.setdefault("error", None)
st.session_state.setdefault("history", [])
st.session_state.setdefault("thread_id", None)

st.title("OrderPilot AI")
st.caption("Feasibility check and recovery before commitment, for Jordanian home-food kitchens. "
           "All data is synthetic.")

if not Path(db_path()).exists():
    st.error("Database not found. Run `python -m db.reset` first (run.ps1 / run.sh do this for you).")
    st.stop()

agent, agent_error = get_agent()
api_ok, api_msg = courier_health()

with st.sidebar:
    st.header("System check")
    (st.success if agent else st.error)("Gemini: ready" if agent else "Gemini: not configured")
    (st.success if api_ok else st.error)(f"Courier API {courier_url()}: {'up' if api_ok else api_msg}")
    st.header("Courier sandbox (demo events)")
    if st.button("Load Kunafa → Zarqa courier quotes"):
        courier_event({"event": "reset"})
        courier_event({"event": "courier_quotes", "area": "zarqa", "quotes": ZARQA_SCENARIO})
    courier = st.selectbox("Courier", ["Courier A", "Courier B", "Courier C", "Courier D"])
    c1, c2 = st.columns(2)
    if c1.button("Expire its quote"):
        courier_event({"event": "quote_expires", "courier": courier})
    if c2.button("Make unavailable"):
        courier_event({"event": "courier_unavailable", "courier": courier})
    if st.button("Reset sandbox events"):
        courier_event({"event": "reset"})
    st.header("Session")
    if st.button("New order"):
        st.session_state.update(result=None, error=None, history=[], thread_id=None)
        st.query_params.clear()
        st.rerun()
    for label, outcome in st.session_state.history:
        st.caption(f"{label} → {outcome}")

if agent_error:
    st.error(f"The agent cannot start: {agent_error}\n\nCopy `.env.example` to `.env`, set "
             "GOOGLE_API_KEY, then restart the app.")
if not api_ok:
    st.warning("The courier API is not reachable. Delivery orders will fail safely (nothing is committed); "
               "start it with `uvicorn courier_api.main:app --port 8001` or use run.ps1 / run.sh.")

# After a refresh or restart, reload the paused thread named in the URL.
saved_thread = st.query_params.get("thread")
if st.session_state.result is None and saved_thread and agent is not None:
    st.session_state.result = agent.load_turn(saved_thread)
    st.session_state.thread_id = saved_thread

res = st.session_state.result

if res is None:
    st.header("New customer request")
    choice = st.radio("Examples (one click fills the box)", ["(type your own)"] + list(EXAMPLES), horizontal=False)
    default = EXAMPLES.get(choice, "")
    text = st.text_area("Customer message (Jordanian Arabic or English)", value=default, height=100,
                        key=f"msg_{choice}")
    if choice.startswith("Kunafa"):
        st.caption("Tip: click 'Load Kunafa → Zarqa courier quotes' in the sidebar first.")
    if st.button("Send to agent", type="primary", disabled=agent is None):
        if not text.strip():
            st.warning("Please type a request first.")
        else:
            st.session_state.thread_id = f"ui-{uuid.uuid4().hex[:8]}"
            st.query_params["thread"] = st.session_state.thread_id
            call_agent("New request", agent.start_order, text.strip(), thread_id=st.session_state.thread_id)
            st.rerun()
else:
    if st.session_state.error:
        st.error(st.session_state.error)
    gate = res.get("interrupt") or {}
    if res.get("interrupted") and gate.get("gate") == "owner_approval":
        render_approval(agent, res)
    elif res.get("interrupted") and gate.get("gate") == "customer":
        render_customer(agent, res)
    else:
        render_execution(res)
    render_steps(res.get("agent_steps") or [])
    render_audit(res.get("order_id") or gate.get("order_id"))

if st.session_state.error and res is None:
    st.error(st.session_state.error)
