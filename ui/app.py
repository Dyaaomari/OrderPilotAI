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
from db import repository as repo  # noqa: E402
from db.audit import list_events  # noqa: E402
from db.connection import checkpoint_path, db_path  # noqa: E402
from ui.examples import EXAMPLES, ZARQA_SCENARIO  # noqa: E402
from ui.style import (  # noqa: E402
    customer_message,
    header,
    html,
    journey,
    progress,
    stamp,
    stats,
    status_dot,
    steps_timeline,
    ticket,
)

load_dotenv(ROOT / ".env", override=True)  # a key saved after the first run must win over the empty one

st.set_page_config(page_title="OrderPilot AI", page_icon="🍲", layout="wide")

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


def reason_badges(codes: list) -> str:
    return " ".join(f":orange-badge[{str(c).replace('_', ' ').capitalize()}]" for c in codes)


UNITS_EN = {"صينية": "tray", "كيلو": "kg", "علبة 1 كغ": "1 kg box", "دزينة": "dozen",
            "سدر (4 أشخاص)": "platter (serves 4)", "طنجرة (4 أشخاص)": "pot (serves 4)",
            "صينية (4 أرغفة)": "tray (4 loaves)", "مرطبان": "jar", "قالب": "cake"}


def render_menu() -> None:
    """The products the agent can take orders for, read from the database."""
    products = repo.list_products(get_conn())
    with st.expander(f"الأصناف المتوفرة · Available items ({len(products)})"):
        st.caption("The agent only takes orders for these items. "
                   "الوكيل بيستقبل طلبات هاي الأصناف فقط.")
        st.dataframe(
            [{"الصنف": p["name_ar"], "Item": p["name_en"],
              "الوحدة": p["unit_ar"], "Unit": UNITS_EN.get(p["unit_ar"], ""),
              "السعر · Price (JOD)": f"{p['price_jod']:.2f}"} for p in products],
            hide_index=True, width="stretch",
        )


def render_steps(steps: list[dict]) -> None:
    if not steps:
        st.caption("No steps yet.")
        return
    steps_timeline(steps)


def render_plan(plan: dict, state: dict) -> None:
    area = AREAS.get(plan.get("area") or "", {}).get("name_en")
    requested = (state.get("order_request") or {}).get("deadline")
    left, right = st.columns([5, 6], gap="large")
    with left:
        html(ticket(plan, product_names()))
    with right:
        html(journey(plan, requested, area))
        html(stats(plan.get("cost") or {}))
        rc = state.get("resource_check") or {}
        if rc:
            stock = "shortage" if rc.get("shortages") else "available"
            st.caption(f"Ingredients {stock}. Preparation takes {rc.get('prep_minutes')} minutes.")
    if plan.get("explanation_ar"):
        st.info(plan["explanation_ar"])
    if plan.get("reason_codes"):
        st.markdown(reason_badges(plan["reason_codes"]))
    alts = plan.get("alternatives") or []
    if alts:
        st.markdown("**Alternatives considered**")
        for a in alts:
            st.write(f"- {a.get('kind')}: {a.get('description_ar')}")


def render_approval(agent, res: dict) -> None:
    gate = res["interrupt"]
    plan = gate.get("plan") or res.get("proposed_plan") or {}
    st.subheader(f"Your approval: order {gate['order_id']}, plan v{gate['plan_version']}")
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
        st.markdown(reason_badges(gate["reason_codes"]))
    for i, alt in enumerate(gate.get("alternatives") or []):
        card = st.container(border=True)
        c1, c2 = card.columns([4, 1], vertical_alignment="center")
        c1.markdown(f"**{str(alt.get('kind')).replace('_', ' ').capitalize()}**")
        c1.write(alt.get("description_ar"))
        if c2.button("Customer accepts", key=f"alt{i}", type="primary", width="stretch"):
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
    if cr:
        status = cr.get("status")
        icon, title, colour = {
            "committed": ("✓", "Order confirmed", "#4B5A3C"),
            "pending": ("…", "Confirmed, follow-up still pending", "#A86A00"),
            "duplicate": ("=", "Already committed", "#2D5F9A"),
        }.get(status, ("✕", "Not committed", "#B3263E"))
        stamp(icon, title, f"Commit status: {status}. {cr.get('message', '')}", colour)
        c1, c2, c3 = st.columns(3)
        c1.metric("Order", cr.get("order_id") or "-", border=True)
        c2.metric("Plan version", cr.get("plan_version") or "-", border=True)
        c3.metric("Courier task", cr.get("courier_task_id")
                  or ("-" if res.get("proposed_plan") else "pickup"), border=True)
        pdf = cr.get("pdf_path")
        if pdf and Path(pdf).exists():
            st.download_button("📄 Download confirmation PDF", Path(pdf).read_bytes(),
                               file_name=Path(pdf).name, mime="application/pdf", type="primary")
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
        stamp("✕", "Nothing was committed", msg, "#B3263E")
    if res.get("error_message"):
        st.error(res["error_message"])
    if res.get("reason_codes"):
        st.markdown(reason_badges(res["reason_codes"]))


def render_audit(order_id: str | None) -> None:
    if not order_id:
        return
    events = list_events(get_conn(), order_id)
    st.dataframe([{"id": e["audit_id"], "time": e.get("ts"), "actor": e.get("actor"),
                   "action": e.get("action"), "details": str(e.get("details"))[:200]} for e in events],
                 hide_index=True, width="stretch")


# ------------------------------------------------------------------ page

st.session_state.setdefault("result", None)
st.session_state.setdefault("error", None)
st.session_state.setdefault("history", [])
st.session_state.setdefault("thread_id", None)

header()

if not Path(db_path()).exists():
    st.error("Database not found. Run `python -m db.reset` first (run.ps1 / run.sh do this for you).")
    st.stop()

agent, agent_error = get_agent()
api_ok, api_msg = courier_health()

with st.sidebar:
    st.header("System check")
    status_dot("Gemini is ready" if agent else "Gemini is not configured", bool(agent))
    status_dot("Courier API is up" if api_ok else f"Courier API: {api_msg}", api_ok)
    st.header("Demo controls")
    st.caption("Simulate courier events in the sandbox.")
    if st.button("Load Kunafa → Zarqa courier quotes"):
        courier_event({"event": "reset"})
        courier_event({"event": "courier_quotes", "area": "zarqa", "quotes": ZARQA_SCENARIO})
    courier = st.selectbox("Courier", ["Courier A", "Courier B", "Courier C", "Courier D"])
    if st.button("Expire its quote", width="stretch"):
        courier_event({"event": "quote_expires", "courier": courier})
    if st.button("Make unavailable", width="stretch"):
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
progress(res)

if res is None:
    st.subheader("New customer request")
    render_menu()
    choice = st.pills("Try an example", list(EXAMPLES)) or ""
    default = EXAMPLES.get(choice, "")
    text = st.text_area("Customer message (Jordanian Arabic or English)", value=default, height=130,
                        key=f"msg_{choice}", placeholder="اكتب رسالة الزبون هون…")
    if choice.startswith("Kunafa"):
        st.caption("Tip: click 'Load Kunafa → Zarqa courier quotes' in the sidebar first.")
    if st.button("Send to agent", type="primary", disabled=agent is None, width="stretch"):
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
    message = (res.get("state") or {}).get("raw_text")
    if message:
        customer_message(message)
    if res.get("interrupted") and gate.get("gate") == "owner_approval":
        render_approval(agent, res)
    elif res.get("interrupted") and gate.get("gate") == "customer":
        render_customer(agent, res)
    else:
        render_execution(res)
    st.write("")
    steps_tab, audit_tab = st.tabs(["What the agent did", "Audit log (SQLite)"])
    with steps_tab:
        render_steps(res.get("agent_steps") or [])
    with audit_tab:
        render_audit(res.get("order_id") or gate.get("order_id"))

if st.session_state.error and res is None:
    st.error(st.session_state.error)
