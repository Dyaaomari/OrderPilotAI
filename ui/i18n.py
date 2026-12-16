"""Arabic / English text for the Streamlit app. The language lives in the URL (?lang=ar)."""

from __future__ import annotations

from datetime import datetime

import streamlit as st

from contracts.timefmt import clock_ar, clock_en

DAYS_AR = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]

UNITS_EN = {"صينية": "tray", "كيلو": "kg", "علبة 1 كغ": "1 kg box", "دزينة": "dozen",
            "سدر (4 أشخاص)": "platter (serves 4)", "طنجرة (4 أشخاص)": "pot (serves 4)",
            "صينية (4 أرغفة)": "tray (4 loaves)", "مرطبان": "jar", "قالب": "cake"}

REASONS = {
    "STOCK_SHORTAGE": ("Stock shortage", "نقص بالمخزون"),
    "NO_SLOT": ("No kitchen time", "ما في وقت بالمطبخ"),
    "QUOTE_EXPIRED": ("Quote expired", "انتهى عرض التوصيل"),
    "COURIER_UNAVAILABLE": ("Courier unavailable", "شركة التوصيل غير متاحة"),
    "NOT_FOOD_SAFE": ("Not food safe", "غير مناسب للأكل"),
    "FEE_CAP_EXCEEDED": ("Over fee cap", "أعلى من سقف التوصيل"),
    "BUDGET_EXCEEDED": ("Over the customer's budget", "أعلى من ميزانية الزبون"),
    "LATE_ARRIVAL": ("Arrives late", "بيوصل متأخر"),
    "LOW_MARGIN": ("Low margin", "هامش ربح قليل"),
    "NO_COVERAGE": ("No coverage", "المنطقة غير مغطاة"),
    "NEEDS_CLARIFICATION": ("Needs details", "بده توضيح"),
    "DUPLICATE": ("Duplicate", "طلب مكرر"),
    "UNKNOWN_PRODUCT": ("Unknown item", "صنف غير متوفر"),
    "UNKNOWN_AREA": ("Unknown area", "منطقة غير معروفة"),
}

EXAMPLE_LABELS_AR = {
    "Kunafa to Zarqa (recommended first)": "كنافة للزرقا (ابدأ فيه)",
    "Normal pickup": "استلام من المطبخ",
    "Mansaf pickup": "منسف استلام",
    "Missing area (clarification)": "منطقة ناقصة",
    "Odd input": "رسالة غريبة",
}

ACTIONS_AR = {
    "order_parsed": "فهم الطلب",
    "select_tools": "اختيار الأداة التالية",
    "get_order_context": "قراءة سجل الطلب",
    "check_resources": "فحص المخزون ووقت المطبخ",
    "fetch_courier_quotes": "جلب أسعار التوصيل",
    "lookup_catalog": "البحث بالأصناف",
    "ready_to_validate": "جاهز للتحقق",
    "plan_saved": "حفظ الخطة",
    "alternatives_proposed": "اقتراح بدائل",
    "infeasible_no_alternatives": "لا يوجد بديل",
    "alternative_accepted": "الزبون وافق على البديل",
    "customer_declined": "الزبون رفض",
    "owner_approved": "صاحب المطبخ وافق",
    "owner_rejected": "صاحب المطبخ رفض",
    "owner_edited": "صاحب المطبخ عدّل",
    "revalidated_ok": "إعادة التحقق قبل التأكيد",
    "commit_committed": "تم التأكيد",
    "commit_pending": "تأكد وباقي خطوات",
    "commit_duplicate": "مؤكد من قبل",
    "commit_rejected": "رفض التأكيد",
    "atomic_recheck_stale": "تغيّرت البيانات قبل التأكيد",
    "commit_guard_blocked": "منع التأكيد",
    "commit_refused": "رفض التأكيد",
    "courier_fetch_failed": "فشل جلب أسعار التوصيل",
    "customer_amend_before_approval": "الزبون عدّل الطلب",
    "customer_replied": "رد الزبون",
    "decision_refused": "رفض القرار",
    "decision_target_mismatch": "القرار لا يطابق الخطة",
    "duplicate_ignored": "تجاهل طلب مكرر",
    "empty_input": "رسالة فارغة",
    "extract_failed": "ما انفهمت الرسالة",
    "invalid_decision_schema": "قرار غير صالح",
    "invalid_payload": "بيانات غير صالحة",
    "invalid_resume": "استئناف غير صالح",
    "logic_error": "خطأ بالتحقق",
    "missing_cost": "التكلفة ناقصة",
    "missing_llm": "النموذج غير معدّ",
    "missing_order": "الطلب غير موجود",
    "missing_slot": "ما في فترة مطبخ",
    "needs_clarification": "طلب توضيح",
    "owner_requested_edit": "صاحب المطبخ طلب تعديل",
    "plan_stale": "الخطة صارت قديمة",
    "planner_failed": "تعذر اختيار الأداة",
    "recovery_budget_exhausted": "انتهت محاولات الإصلاح",
    "replan_after_stale": "إعادة التخطيط",
    "step_cap_reached": "وصلنا حد الخطوات",
}


def is_ar() -> bool:
    return st.query_params.get("lang") == "ar"


def tr(en: str, ar: str) -> str:
    return ar if is_ar() else en


def when(value) -> str:
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return "-"
    if is_ar():
        return f"{DAYS_AR[dt.weekday()]} {dt:%d/%m} · {clock_ar(dt)}"
    return f"{dt:%a %d %b} · {clock_en(dt)}"


def courier_label(name) -> str:
    """"Courier A" reads badly inside an Arabic line, so the Arabic view names it in Arabic."""
    if not is_ar():
        return str(name)
    letters = {"A": "أ", "B": "ب", "C": "ج", "D": "د"}
    prefix, _, letter = str(name).partition(" ")
    return f"شركة التوصيل {letters[letter]}" if prefix == "Courier" and letter in letters else str(name)


def reason_label(code) -> str:
    en, ar = REASONS.get(str(code), (str(code), str(code)))
    return tr(en, ar)


def alternative_text(alt: dict, names: dict[str, str]) -> str:
    """The Arabic text comes from the logic layer; the English one is built from the same data."""
    if is_ar():
        return alt.get("description_ar", "")
    kind, changes = alt.get("kind"), alt.get("changes") or {}
    if kind == "reduce_qty":
        items = ", ".join(f"{i['qty']} × {names.get(i['product_id'], i['product_id'])}"
                          for i in changes.get("items", []))
        return f"Reduce the order to {items}"
    if kind == "pickup":
        return "Collect from the kitchen, with no delivery fee"
    if kind == "other_slot":
        return f"Prepare it in another kitchen slot, ready {when(changes.get('ready_at'))}"
    if kind == "other_courier":
        return (f"Switch delivery to {changes.get('courier')} for {changes.get('fee_jod', 0):.2f} JOD, "
                f"arriving {when(changes.get('eta'))}")
    if kind == "revised_fee":
        return f"Accept a {changes.get('fee_cap_jod', 0):.2f} JOD delivery fee with {changes.get('courier')}"
    return "The owner has to review this order"
