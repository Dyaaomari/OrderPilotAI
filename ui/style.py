"""Look and feel of the Streamlit app.

Every function returns or renders static HTML. Anything that comes from a customer,
the model or the database goes through `esc` first.
"""

from __future__ import annotations

import base64
from datetime import datetime
from functools import lru_cache
from html import escape
from pathlib import Path

import streamlit as st

FONT_DIR = Path(__file__).parent / "fonts"
LATIN = "U+0000-00FF,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212"
ARABIC = "U+0600-06FF,U+0750-077F,U+08A0-08FF,U+FB50-FDFF,U+FE70-FEFF"

# Eight-point star tile, a common motif in Levantine ornament.
TILE = base64.b64encode(
    b'<svg xmlns="http://www.w3.org/2000/svg" width="56" height="56" fill="none" '
    b'stroke="#FF8F3A" stroke-width="1" opacity=".28">'
    b'<rect x="14" y="14" width="28" height="28"/>'
    b'<rect x="14" y="14" width="28" height="28" transform="rotate(45 28 28)"/>'
    b'<path d="M0 28h8M48 28h8M28 0v8M28 48v8"/></svg>'
).decode()

CSS = """
html, body, [data-testid="stApp"], button, input, textarea, h1, h2, h3, h4, p, label {
  font-family: 'Readex', 'Segoe UI', Tahoma, sans-serif !important;}
[data-testid="stHeader"] {background: transparent;}
.block-container {padding-top: 1.6rem; max-width: 1120px;}

.op-hero {position: relative; overflow: hidden; border-radius: 1.4rem; padding: 1.8rem 2.2rem;
  background: #4B5A3C; color: #fff; display: flex; justify-content: space-between;
  align-items: center; gap: 1.5rem; flex-wrap: wrap;}
.op-hero::after {content: ""; position: absolute; inset: 0 0 0 55%; background: url(data:image/svg+xml;base64,__TILE__);
  -webkit-mask-image: linear-gradient(90deg, transparent, #000); mask-image: linear-gradient(90deg, transparent, #000);}
.op-hero > * {position: relative; z-index: 1;}
.op-hero .name {font-size: 2.3rem; font-weight: 600; line-height: 1.2;}
.op-hero .sub {color: #E4D5C3; max-width: 34rem; margin-top: .3rem;}
.op-hero .ar {font-size: 1.7rem; font-weight: 600; color: #FF8F3A; direction: rtl;}

.op-steps {display: flex; margin: 1.3rem 0 1.6rem;}
.op-step {flex: 1; position: relative; text-align: center; color: #6F6A58; font-size: .9rem;}
.op-step::before {content: ""; position: absolute; top: 1rem; left: -50%; width: 100%; height: 3px; background: #D3C1AA;}
.op-step:first-child::before {display: none;}
.op-step i {position: relative; z-index: 1; display: grid; place-items: center; width: 2.1rem; height: 2.1rem;
  margin: 0 auto .35rem; border-radius: 50%; background: #F7F2EB; border: 2px solid #D3C1AA; font-style: normal; font-weight: 600;}
.op-step.done::before, .op-step.now::before {background: #4B5A3C;}
.op-step.done {color: #4B5A3C;}
.op-step.done i {background: #4B5A3C; border-color: #4B5A3C; color: #fff;}
.op-step.now {color: #2A2F22; font-weight: 600;}
.op-step.now i {background: #FF8F3A; border-color: #FF8F3A; color: #2A2F22; box-shadow: 0 0 0 6px #FF8F3A40;}

.op-msg {direction: rtl; unicode-bidi: plaintext; background: #F7F2EB; border-radius: 1.2rem 1.2rem .2rem 1.2rem;
  padding: .85rem 1.2rem; max-width: 34rem; margin: 0 0 1.2rem auto; font-size: 1.05rem; line-height: 1.8;}
.op-msg small {display: block; color: #5E6B4C; font-size: .75rem;}

.op-ticket {background: #F7F2EB; border-radius: 1rem 1rem 0 0; padding: 1.3rem 1.5rem 1.6rem; position: relative;
  border-top: 8px solid #FF8F3A; filter: drop-shadow(0 10px 18px #4B5A3C26); margin-bottom: 1.4rem;}
.op-ticket::after {content: ""; position: absolute; left: 0; right: 0; bottom: -10px; height: 10px;
  background: linear-gradient(-45deg, transparent 7px, #F7F2EB 0) 0 0/14px 10px,
              linear-gradient(45deg, transparent 7px, #F7F2EB 0) 0 0/14px 10px;}
.op-ticket h4 {margin: 0 0 .6rem; padding: 0; font-size: 1rem; color: #5E6B4C; font-weight: 400;}
.op-row {display: flex; justify-content: space-between; gap: 1rem; padding: .28rem 0;}
.op-row.item {font-size: 1.15rem; font-weight: 600;}
.op-row.muted {color: #6F6A58; font-size: .9rem;}
.op-cut {border-top: 2px dashed #D3C1AA; margin: .7rem 0;}
.op-total {display: flex; justify-content: space-between; align-items: baseline;}
.op-total b {font-size: 2.3rem; font-weight: 600; color: #4B5A3C;}

.op-card {background: #F7F2EB; border-radius: 1rem; padding: 1.2rem 1.5rem; border: 1px solid #D3C1AA; margin-bottom: 1rem;}
.op-line {list-style: none; margin: 0; padding: 0;}
.op-line li {position: relative; margin: 0; padding: 0 0 1rem 1.6rem; display: flex; justify-content: space-between; gap: 1rem;}
.op-line li::before {content: ""; position: absolute; left: 0; top: .4rem; width: .75rem; height: .75rem; border-radius: 50%; background: #4B5A3C;}
.op-line li::after {content: ""; position: absolute; left: .32rem; top: 1.2rem; bottom: -.3rem; width: 2px; background: #D3C1AA;}
.op-line li:last-child {padding-bottom: 0;} .op-line li:last-child::after {display: none;}
.op-line li.ask::before {background: #FF8F3A;}
.op-line li.bad::before {background: #B3263E;}
.op-line small {display: block; color: #6F6A58;}
.op-line time {white-space: nowrap; font-weight: 600;}

.op-stats {display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; margin-bottom: 1rem;}
.op-stats div {background: #4B5A3C; color: #E4D5C3; border-radius: 1rem; padding: .9rem 1.2rem;}
.op-stats b {display: block; color: #fff; font-size: 1.7rem; font-weight: 600;}

.op-stamp {display: flex; align-items: center; gap: 1.2rem; border-radius: 1.2rem; padding: 1.3rem 1.7rem; margin-bottom: 1rem;
  background: #F7F2EB; border: 2px solid var(--c);}
.op-stamp i {font-style: normal; font-size: 1.9rem; width: 4rem; height: 4rem; flex: none; border-radius: 50%; display: grid;
  place-items: center; color: var(--c); border: 3px double var(--c); transform: rotate(-9deg); animation: stamp .45s ease-out;}
.op-stamp b {display: block; font-size: 1.35rem; color: var(--c);}
@keyframes stamp {from {transform: rotate(-9deg) scale(1.8); opacity: 0;}}
@media (prefers-reduced-motion: reduce) {.op-stamp i {animation: none;}}

.op-status {display: flex; align-items: center; gap: .6rem; padding: .25rem 0;}
.op-status i {width: .65rem; height: .65rem; border-radius: 50%; background: #6FE09A; box-shadow: 0 0 0 4px #6FE09A2E;}
.op-status.off i {background: #FF7B7B; box-shadow: 0 0 0 4px #FF7B7B2E;}

[data-testid="stAlertContainer"] {background: #F7F2EB; border-left: 5px solid #FF8F3A;}
[data-testid="stAlertContainer"] p, [data-testid="stAlertContainer"] li {color: #2A2F22;}
textarea, input, [data-testid="stAlert"] p {unicode-bidi: plaintext; text-align: start;}
textarea {font-size: 1.05rem !important; line-height: 1.8 !important;}
.stButton button {font-weight: 600;}
@media (max-width: 640px) {.op-hero .name {font-size: 1.7rem;} .op-step {font-size: .72rem;}}
"""

STEPS = ["Request", "Checks & customer", "Owner approval", "Execution"]


def esc(value) -> str:
    return escape(str(value))


def html(markup: str) -> None:
    st.markdown(markup, unsafe_allow_html=True)


@lru_cache(maxsize=1)
def _stylesheet() -> str:
    faces = ""
    for script, ranges in (("latin", LATIN), ("arabic", ARABIC)):
        for weight in (400, 600):
            data = base64.b64encode(
                (FONT_DIR / f"readex-pro-{script}-{weight}-normal.woff2").read_bytes()
            ).decode()
            faces += (
                f"@font-face {{font-family:'Readex'; font-weight:{weight}; unicode-range:{ranges};"
                f"src:url(data:font/woff2;base64,{data}) format('woff2');}}"
            )
    return f"<style>{faces}{CSS.replace('__TILE__', TILE)}</style>"


def header() -> None:
    html(_stylesheet())
    html(
        '<div class="op-hero"><div><div class="name">OrderPilot AI</div>'
        '<div class="sub">Every home-kitchen order is checked before it is promised, and nothing '
        "is reserved without the owner. All data is synthetic.</div></div>"
        '<div class="ar">اتأكّد قبل ما توعد</div></div>'
    )


def current_step(result: dict | None) -> int:
    if result is None:
        return 0
    if result.get("interrupted"):
        gate = (result.get("interrupt") or {}).get("gate")
        return 2 if gate == "owner_approval" else 1
    return 3


def progress(result: dict | None) -> None:
    now = current_step(result)
    cells = ""
    for i, label in enumerate(STEPS):
        state = "done" if i < now else "now" if i == now else ""
        cells += f'<div class="op-step {state}"><i>{"✓" if i < now else i + 1}</i>{label}</div>'
    html(f'<div class="op-steps">{cells}</div>')


def status_dot(label: str, ok: bool) -> None:
    html(f'<div class="op-status {"" if ok else "off"}"><i></i>{esc(label)}</div>')


def customer_message(text: str) -> None:
    html(f'<div class="op-msg"><small>رسالة الزبون</small>{esc(" ".join(str(text).split()))}</div>')


def _when(value) -> str:
    try:
        return datetime.fromisoformat(str(value)).strftime("%a %d %b · %H:%M")
    except ValueError:
        return "-"


def ticket(plan: dict, names: dict[str, str]) -> str:
    """The order as a kitchen ticket: what was ordered, what it costs, what is kept."""
    cost = plan.get("cost") or {}
    items = "".join(
        f'<div class="op-row item"><span>{esc(names.get(i["product_id"], i["product_id"]))}</span>'
        f'<span>× {esc(i["qty"])}</span></div>'
        for i in plan.get("items", [])
    )
    lines = [
        ("Food", cost.get("revenue", 0)),
        ("Ingredients", -cost.get("ingredients", 0)),
        ("Packaging", -cost.get("packaging", 0)),
        ("Labor", -cost.get("labor", 0)),
        ("Delivery paid by kitchen", -cost.get("delivery_merchant_paid", 0)),
    ]
    rows = "".join(
        f'<div class="op-row muted"><span>{label}</span><span>{value or 0.0:.2f}</span></div>'
        for label, value in lines
    )
    return (
        f'<div class="op-ticket"><h4>Kitchen ticket</h4>{items}<div class="op-cut"></div>{rows}'
        f'<div class="op-cut"></div><div class="op-total"><span>Customer pays</span>'
        f'<b>{plan.get("price_jod", 0):.2f} <small>JOD</small></b></div></div>'
    )


def journey(plan: dict, requested: str | None, area_name: str | None) -> str:
    """Kitchen-to-customer timeline, ending next to the time the customer asked for."""
    slot = plan.get("slot") or {}
    quote = plan.get("quote")
    stops = [("", "Food ready", "Kitchen slot " + str(slot.get("slot_id", "")), slot.get("ready_at"))]
    if quote:
        courier = f'{quote["courier"]} · {quote["fee_jod"]:.2f} JOD'
        stops.append(("", "Courier picks up", courier, quote.get("pickup_at")))
        stops.append(("", "Arrives in " + (area_name or "area"), "Quote valid until "
                      + _when(quote.get("expires_at")), quote.get("eta")))
    else:
        stops.append(("", "Customer collects", "From the kitchen", slot.get("ready_at")))
    if requested:
        stops.append(("ask", "Customer asked for", "Deadline", requested))
    items = "".join(
        f'<li class="{kind}"><span>{esc(title)}<small>{esc(note)}</small></span>'
        f"<time>{_when(when)}</time></li>"
        for kind, title, note, when in stops
    )
    return f'<div class="op-card"><ul class="op-line">{items}</ul></div>'


def stats(cost: dict) -> str:
    return (
        f'<div class="op-stats"><div>Kitchen keeps<b>{cost.get("contribution", 0):.2f} JOD</b></div>'
        f'<div>Margin<b>{100 * cost.get("margin", 0):.1f}%</b></div></div>'
    )


def stamp(icon: str, title: str, detail: str, colour: str) -> None:
    html(
        f'<div class="op-stamp" style="--c:{colour}"><i>{icon}</i>'
        f"<div><b>{esc(title)}</b>{esc(detail)}</div></div>"
    )


def steps_timeline(steps: list[dict]) -> None:
    items = "".join(
        f'<li class="{"" if s.get("ok", True) else "bad"}"><span>{esc(s.get("action", ""))}'
        f'<small>{esc(" ".join(str(s.get("rationale") or s.get("summary") or "").split()))}</small></span>'
        f'<time>{esc(s.get("node", ""))}</time></li>'
        for s in steps
    )
    html(f'<div class="op-card"><ul class="op-line">{items}</ul></div>')
