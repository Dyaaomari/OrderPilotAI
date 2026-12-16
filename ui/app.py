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
from html import escape as esc
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # `streamlit run ui/app.py` puts ui/ on the path, not the project root
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import streamlit as st  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from contracts.constants import AREAS, Decision  # noqa: E402
from contracts.models import ApprovalDecision, CommitResult  # noqa: E402
from db import repository as repo  # noqa: E402
from db.audit import list_events  # noqa: E402
from db.connection import checkpoint_path, db_path  # noqa: E402
from execution.commit import execution_status  # noqa: E402
from ui.examples import EXAMPLES, ZARQA_SCENARIO  # noqa: E402
from ui.i18n import (  # noqa: E402
    ACTIONS_AR,
    EXAMPLE_LABELS_AR,
    UNITS_EN,
    alternative_text,
    is_ar,
    reason_label,
    tr,
)
from ui.panels import render_pending, render_stock
from ui.style import (  # noqa: E402
    customer_message,
    header,
    html,
    journey,
    menu_table,
    notice,
    progress,
    stamp,
    stats,
    status_dot,
    steps_timeline,
    summary,
    title,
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
            st.sidebar.success(tr("Sandbox updated", "تم تحديث بيئة التجربة"))
        else:
            st.sidebar.error(tr("Sandbox refused: ", "رفضت بيئة التجربة: ") + r.text[:200])
    except httpx.HTTPError as exc:
        st.sidebar.error(tr("Courier API not reachable: ", "خدمة التوصيل لا ترد: ") + str(exc))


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


# ------------------------------------------------------------------ rendering helpers

def product_names() -> dict[str, str]:
    rows = get_conn().execute("SELECT product_id, name_ar, name_en FROM products").fetchall()
    return {r["product_id"]: r["name_ar" if is_ar() else "name_en"] for r in rows}


def render_menu() -> None:
    """The products the agent can take orders for, read from the database."""
    products = repo.list_products(get_conn())
    with st.expander(f"{tr('Available items', 'الأصناف المتوفرة')} ({len(products)})"):
        st.caption(tr("The agent only takes orders for these items.",
                      "الوكيل بيستقبل طلبات هاي الأصناف فقط."))
        html(menu_table(products, is_ar(), UNITS_EN))


def render_steps(steps: list[dict]) -> None:
    if not steps:
        st.caption(tr("No steps yet.", "لا يوجد خطوات بعد."))
        return
    if is_ar():  # rationales are the model's English notes; the Arabic view shows the step names
        steps = [{"ok": x.get("ok", True), "action": ACTIONS_AR.get(x.get("action"), x.get("action")),
                  "node": ""} for x in steps]
    steps_timeline(steps)


def area_label(key: str | None) -> str | None:
    return AREAS.get(key or "", {}).get("name_ar" if is_ar() else "name_en")


def render_plan(plan: dict, state: dict) -> None:
    requested = (state.get("order_request") or {}).get("deadline")
    html(summary(plan, area_label(plan.get("area"))))
    left, right = st.columns([5, 6], gap="large")
    with left:
        html(ticket(plan, product_names()))
    with right:
        html(journey(plan, requested, area_label(plan.get("area"))))
        html(stats(plan.get("cost") or {}))
        rc = state.get("resource_check") or {}
        if rc:
            stock = (tr("Ingredients short.", "في نقص بالمكونات.") if rc.get("shortages")
                     else tr("Ingredients available.", "المكونات متوفرة."))
            st.caption(f"{stock} " + tr(f"Preparation takes {rc.get('prep_minutes')} minutes.",
                                        f"التحضير بياخد {rc.get('prep_minutes')} دقيقة."))
    alts = plan.get("alternatives") or []
    if alts:
        st.markdown(tr("**Alternatives considered**", "**بدائل تم فحصها**"))
        for a in alts:
            st.write(f"- {alternative_text(a, product_names())}")


def render_approval(agent, res: dict) -> None:
    gate = res["interrupt"]
    plan = gate.get("plan") or res.get("proposed_plan") or {}
    title(tr("Waiting for your approval", "بانتظار موافقتك"),
          tr("Only this exact version can be confirmed: ", "بيتأكد فقط هاي النسخة بالذات: ")
          + gate["plan_hash"][:16])
    render_plan(plan, res.get("state") or {})

    decision_base = {"order_id": gate["order_id"], "plan_version": gate["plan_version"],
                     "plan_hash": gate["plan_hash"]}
    note = st.text_input(tr("Note for the audit log (optional)", "ملاحظة لسجل التدقيق (اختياري)"),
                         key=f"owner_note_{res['thread_id']}")
    b1, b2, b3 = st.columns(3)
    if b1.button(tr("✅ Approve", "✅ موافقة"), type="primary", width="stretch"):
        call_agent(tr("Approve", "موافقة"), agent.resume_owner_decision, res["thread_id"],
                   ApprovalDecision(**decision_base, decision=Decision.APPROVE, note=note))
        st.rerun()
    if b3.button(tr("❌ Reject", "❌ رفض"), width="stretch"):
        call_agent(tr("Reject", "رفض"), agent.resume_owner_decision, res["thread_id"],
                   ApprovalDecision(**decision_base, decision=Decision.REJECT, note=note))
        st.rerun()
    with b2.popover(tr("✏️ Edit", "✏️ تعديل"), width="stretch"):
        keep = "(keep)"
        choices = {keep: tr("(keep)", "(بدون تغيير)"), "delivery": tr("delivery", "توصيل"),
                   "pickup": tr("pickup", "استلام")}
        fulfillment = st.selectbox(tr("Fulfillment", "طريقة الاستلام"), list(choices), format_func=choices.get)
        area = st.selectbox(tr("Area", "المنطقة"), [keep] + sorted(AREAS),
                            format_func=lambda k: choices[keep] if k == keep else area_label(k))
        fee_cap = st.number_input(tr("Fee cap JOD (0 = keep)", "سقف التوصيل بالدينار (0 = بدون تغيير)"),
                                  min_value=0.0, step=0.25)
        deadline = st.text_input(tr("New deadline (YYYY-MM-DDTHH:MM, empty = keep)",
                                    "موعد جديد (YYYY-MM-DDTHH:MM، فارغ = بدون تغيير)"))
        if st.button(tr("Send edit and re-plan", "أرسل التعديل وأعد التخطيط")):
            overrides = {}
            if fulfillment != keep:
                overrides["fulfillment"] = fulfillment
            if area != keep:
                overrides["area"] = area
            if fee_cap > 0:
                overrides["fee_cap_jod"] = fee_cap
            if deadline.strip():
                overrides["deadline"] = deadline.strip()
            call_agent(tr("Edit", "تعديل"), agent.resume_owner_decision, res["thread_id"],
                       ApprovalDecision(**decision_base, decision=Decision.EDIT, note=note),
                       overrides=overrides or None)
            st.rerun()


def render_customer(agent, res: dict) -> None:
    gate = res["interrupt"]
    tags = [reason_label(c) for c in gate.get("reason_codes") or []]
    if gate.get("kind") == "clarify":
        notice(tr("One detail is missing", "في معلومة ناقصة"),
               tr("Send the customer this question, then type the answer below.",
                  "ابعت للزبون هالسؤال، وبعدين اكتب جوابه تحت."), tags)
        if gate.get("prompt_ar"):
            html(f'<div class="op-card"><span class="op-label">{tr("Message to the customer", "رسالة للزبون")}</span>'
                 f'<p class="op-say" dir="auto">{esc(gate["prompt_ar"])}</p></div>')
    else:
        notice(tr("This order needs a change", "الطلب بده تعديل"),
               tr("It cannot be done as asked. Nothing changes unless the customer accepts.",
                  "ما بزبط بالشروط المطلوبة. ما بيتغير إشي إلا إذا وافق الزبون."), tags)
    names = product_names()
    for i, alt in enumerate(gate.get("alternatives") or []):
        card = st.container(key=f"alt_{i}")
        c1, c2 = card.columns([3, 1], vertical_alignment="center")
        c1.markdown(f'<span class="op-label">{tr("Suggested alternative", "البديل المقترح")}</span>'
                    f'<p class="op-say">{esc(alternative_text(alt, names))}</p>', unsafe_allow_html=True)
        if c2.button(tr("Customer accepts", "الزبون وافق"), key=f"accept{i}", type="primary", width="stretch"):
            call_agent(tr("Customer accepts", "الزبون وافق"), agent.resume_customer_reply, res["thread_id"],
                       action="accept_alternative", alternative=alt)
            st.rerun()
    with st.container(key="replybox"):
        reply = st.text_input(tr("Customer reply (Arabic or English)", "رد الزبون (عربي أو إنجليزي)"),
                              key="cust_reply")
        c1, c2 = st.columns(2)
        if c1.button(tr("Send reply", "أرسل الرد"), type="primary", width="stretch") and reply.strip():
            call_agent(tr("Customer reply", "رد الزبون"), agent.resume_customer_reply,
                       res["thread_id"], reply.strip())
            st.rerun()
        if c2.button(tr("Customer declines", "الزبون رفض"), width="stretch"):
            call_agent(tr("Customer declines", "الزبون رفض"), agent.resume_customer_reply,
                       res["thread_id"], action="decline")
            st.rerun()


def render_execution(agent, res: dict) -> None:
    cr = res.get("commit_result") or {}
    if hasattr(cr, "model_dump"):
        cr = cr.model_dump(mode="json")
    if cr.get("status") == "pending":  # the checkpoint may predate a successful retry
        cr = execution_status(get_conn(), CommitResult.model_validate(cr)).model_dump(mode="json")
    outcome = res.get("outcome")
    if cr:
        status = cr.get("status")
        icon, heading, colour = {
            "committed": ("✓", tr("Order confirmed", "تم تأكيد الطلب"), "#4B5A3C"),
            "pending": ("…", tr("Confirmed, follow-up still pending", "تأكد، وباقي خطوات"), "#A86A00"),
            "duplicate": ("=", tr("Already committed", "مؤكد من قبل"), "#2D5F9A"),
        }.get(status, ("✕", tr("Not committed", "لم يتأكد"), "#B3263E"))
        stamp(icon, heading, tr(f"Commit status: {status}. {cr.get('message', '')}",
                                f"رقم الطلب {cr.get('order_id') or '-'}"), colour)
        c1, c2, c3 = st.columns(3)
        c1.metric(tr("Order", "الطلب"), cr.get("order_id") or "-", border=True)
        c2.metric(tr("Plan version", "نسخة الخطة"), cr.get("plan_version") or "-", border=True)
        c3.metric(tr("Courier task", "مهمة التوصيل"), cr.get("courier_task_id")
                  or ("-" if res.get("proposed_plan") else tr("pickup", "استلام")), border=True)
        pdf = cr.get("pdf_path")
        if pdf and Path(pdf).exists():
            st.download_button(tr("📄 Download confirmation PDF", "📄 نزّل تأكيد PDF"), Path(pdf).read_bytes(),
                               file_name=Path(pdf).name, mime="application/pdf", type="primary")
            st.caption(tr("Saved on disk: ", "محفوظ على الجهاز: ") + f"outputs/{Path(pdf).name}")
        elif pdf:
            st.write(tr("PDF not found on disk: ", "ملف PDF غير موجود: ") + str(pdf))
        if status == "pending":
            st.warning(tr("Some follow-up work (PDF / courier task) is still queued. Retrying never "
                          "duplicates it; the order is not shown as done until it finishes.",
                          "لسا في خطوات بالانتظار (PDF أو مهمة التوصيل). إعادة المحاولة ما بتكررها."))
            if agent and st.button(tr("Retry now", "أعد المحاولة")):
                try:
                    agent.retry_pending_outbox(cr["order_id"])
                except Exception as exc:  # noqa: BLE001 - a failed retry must not take the page down
                    st.error(f"{type(exc).__name__}: {exc}")
                else:
                    st.rerun()
    else:
        msg = {
            "no_commit": tr("No reservation, no PDF, no courier task.", "لا حجز ولا PDF ولا مهمة توصيل."),
            "rejected": tr("The owner rejected the plan.", "صاحب المطبخ رفض الخطة."),
            "escalated": tr("No safe plan exists. Sent to the owner.", "ما في خطة آمنة. تحوّل لصاحب المطبخ."),
            "error": tr("The agent stopped with an error.", "الوكيل توقف بسبب خطأ."),
        }.get(outcome, str(outcome))
        stamp("✕", tr("Nothing was committed", "ما تأكد أي إشي"), msg, "#B3263E")
    if res.get("error_message"):
        st.error(res["error_message"])
    if res.get("reason_codes"):
        notice(tr("Why", "السبب"), "", [reason_label(c) for c in res["reason_codes"]])


def render_audit(order_id: str | None) -> None:
    if not order_id:
        return
    events = list_events(get_conn(), order_id)
    st.dataframe([{tr("id", "الرقم"): e["audit_id"], tr("time", "الوقت"): e.get("ts"),
                   tr("actor", "المنفّذ"): e.get("actor"), tr("action", "الحدث"): e.get("action"),
                   tr("details", "التفاصيل"): str(e.get("details"))[:200]} for e in events],
                 hide_index=True, width="stretch")


# ------------------------------------------------------------------ page

st.session_state.setdefault("result", None)
st.session_state.setdefault("error", None)
st.session_state.setdefault("thread_id", None)

lang = "ar" if is_ar() else "en"
with st.container(horizontal=True, horizontal_alignment="left" if lang == "ar" else "right"):
    picked = st.segmented_control("Language", ["en", "ar"], default=lang, label_visibility="collapsed",
                                  format_func={"en": "English", "ar": "العربية"}.get, key="lang_pick")
if picked and picked != lang:
    st.query_params["lang"] = picked
    st.rerun()

header()

if not Path(db_path()).exists():
    st.error(tr("Database not found. Run `python -m db.reset` first.", "قاعدة البيانات غير موجودة. شغّل `python -m db.reset`."))
    st.stop()

agent, agent_error = get_agent()
api_ok, api_msg = courier_health()

with st.sidebar:
    st.header(tr("System check", "فحص النظام"))
    status_dot(tr("Gemini is ready", "Gemini جاهز") if agent else tr("Gemini is not configured", "Gemini غير معدّ"), bool(agent))
    status_dot(tr("Courier API is up", "خدمة التوصيل شغالة") if api_ok else f"Courier API: {api_msg}", api_ok)
    st.header(tr("Demo controls", "أدوات العرض"))
    st.caption(tr("Simulate courier events in the sandbox.", "جرّب أحداث التوصيل في بيئة التجربة."))
    if st.button(tr("Load Kunafa → Zarqa courier quotes", "حمّل أسعار توصيل الكنافة للزرقا")):
        courier_event({"event": "reset"})
        courier_event({"event": "courier_quotes", "area": "zarqa", "quotes": ZARQA_SCENARIO})
    courier = st.selectbox(tr("Courier", "شركة التوصيل"), ["Courier A", "Courier B", "Courier C", "Courier D"])
    if st.button(tr("Expire its quote", "أنهِ صلاحية عرضها"), width="stretch"):
        courier_event({"event": "quote_expires", "courier": courier})
    if st.button(tr("Make unavailable", "اجعلها غير متاحة"), width="stretch"):
        courier_event({"event": "courier_unavailable", "courier": courier})
    if st.button(tr("Reset sandbox events", "صفّر الأحداث")):
        courier_event({"event": "reset"})
    st.header(tr("Session", "الجلسة"))
    if st.button(tr("New order", "طلب جديد")):
        st.session_state.update(result=None, error=None, thread_id=None)
        st.query_params.clear()
        st.query_params["lang"] = lang
        st.rerun()

if agent_error:
    st.error(tr("The agent cannot start: ", "الوكيل ما بقدر يشتغل: ") + agent_error + "\n\n"
             + tr("Copy `.env.example` to `.env`, set GOOGLE_API_KEY, then restart the app.",
                  "انسخ `.env.example` إلى `.env` وحط GOOGLE_API_KEY وأعد التشغيل."))
if not api_ok:
    st.warning(tr("The courier API is not reachable. Delivery orders fail safely; start it with run.ps1 / run.sh.",
                  "خدمة التوصيل لا ترد. طلبات التوصيل بتفشل بأمان؛ شغّلها بـ run.ps1 أو run.sh."))

# After a refresh or restart, reload the paused thread named in the URL.
saved_thread = st.query_params.get("thread")
if st.session_state.result is None and saved_thread and agent is not None:
    st.session_state.result = agent.load_turn(saved_thread)
    st.session_state.thread_id = saved_thread

res = st.session_state.result
progress(res)
render_pending(agent, get_conn(), st.session_state.thread_id if res else None)

if res is None:
    title(tr("New customer request", "طلب زبون جديد"))
    render_menu()
    render_stock(get_conn())
    choice = st.pills(tr("Try an example", "جرّب مثال"), list(EXAMPLES),
                      format_func=lambda k: tr(k, EXAMPLE_LABELS_AR.get(k, k))) or ""
    default = EXAMPLES.get(choice, "")
    text = st.text_area(tr("Customer message (Jordanian Arabic or English)", "رسالة الزبون (عربي أو إنجليزي)"), value=default, height=130,
                        key=f"msg_{choice}", placeholder=tr("Type the customer's message here…", "اكتب رسالة الزبون هون…"))
    if choice.startswith("Kunafa"):
        st.caption(tr("Tip: click 'Load Kunafa → Zarqa courier quotes' in the sidebar first.",
                      "نصيحة: اكبس أولاً 'حمّل أسعار توصيل الكنافة للزرقا' من الشريط الجانبي."))
    if st.button(tr("Send to agent", "أرسل للوكيل"), type="primary", disabled=agent is None, width="stretch"):
        if not text.strip():
            st.warning(tr("Please type a request first.", "اكتب الطلب أولاً."))
        else:
            st.session_state.thread_id = f"ui-{uuid.uuid4().hex[:8]}"
            st.query_params["thread"] = st.session_state.thread_id
            call_agent(tr("New request", "طلب جديد"), agent.start_order, text.strip(), thread_id=st.session_state.thread_id)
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
        render_execution(agent, res)
        render_stock(get_conn())
    st.write("")
    steps_tab, audit_tab = st.tabs([tr("What the agent did", "شو عمل الوكيل"), tr("Audit log (SQLite)", "سجل التدقيق")])
    with steps_tab:
        render_steps(res.get("agent_steps") or [])
    with audit_tab:
        render_audit(res.get("order_id") or gate.get("order_id"))

if st.session_state.error and res is None:
    st.error(st.session_state.error)
