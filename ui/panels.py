"""Owner panels: orders waiting for approval, stock levels and dish photos.

Everything is read from the SQLite database, the checkpoints and ui/photos; nothing
is written here.
"""

from __future__ import annotations

import base64
import sqlite3
from functools import lru_cache
from io import BytesIO
from pathlib import Path

import streamlit as st
from PIL import Image

from db import repository as repo
from ui.i18n import is_ar, tr, when
from ui.style import esc, html

PHOTO_DIR = Path(__file__).parent / "photos"
UNITS_AR = {"g": "غ", "ml": "مل", "piece": "حبة"}
MAX_PENDING = 10


def pending_approvals(agent, conn: sqlite3.Connection) -> list[dict]:
    """Paused turns that are waiting for the owner, newest order first."""
    rows = conn.execute(
        "SELECT order_id FROM orders WHERE status = 'awaiting_approval' LIMIT 1"
    ).fetchone()
    if rows is None or agent is None:
        return []
    found: dict[str, dict] = {}
    # Drain the listing before loading turns: SqliteSaver holds its lock while it iterates.
    threads = dict.fromkeys(
        c.config["configurable"]["thread_id"] for c in agent.graph.checkpointer.list(None)
    )  # newest first
    for thread_id in threads:
        turn = agent.load_turn(thread_id)
        gate = (turn or {}).get("interrupt") or {}
        if gate.get("gate") != "owner_approval":
            continue
        order = conn.execute(
            "SELECT status, raw_text FROM orders WHERE order_id = ?", (gate["order_id"],)
        ).fetchone()
        if order and order["status"] == "awaiting_approval":
            found.setdefault(gate["order_id"], {"thread_id": thread_id, "order_id": gate["order_id"],
                                                "text": order["raw_text"], "plan": gate.get("plan") or {}})
    return sorted(found.values(), key=lambda p: p["order_id"], reverse=True)


def render_pending(agent, conn: sqlite3.Connection, current_thread: str | None) -> None:
    try:
        pending = [p for p in pending_approvals(agent, conn) if p["thread_id"] != current_thread]
    except Exception as exc:  # noqa: BLE001 - a damaged checkpoint must not take the page down
        st.warning(tr("Could not list waiting orders: ", "تعذر عرض الطلبات المنتظرة: ") + type(exc).__name__)
        return
    if not pending:
        return
    label = tr("Waiting for your approval", "بانتظار موافقتك")
    with st.expander(f"{label} ({len(pending)})", expanded=current_thread is None):
        for item in pending[:MAX_PENDING]:
            with st.container(key=f"pending_{item['order_id']}"):
                text_col, button_col = st.columns([5, 1], vertical_alignment="center")
                price = item["plan"].get("price_jod", 0)
                ready = when((item["plan"].get("slot") or {}).get("ready_at"))
                with text_col:
                    html(
                        f'<div class="op-pending"><b><bdi>{esc(item["order_id"])}</bdi> · '
                        f'<bdi>{price:.2f} {tr("JOD", "دينار")}</bdi> · <bdi>{esc(ready)}</bdi></b>'
                        f'<p dir="auto">{esc(item["text"])}</p></div>'
                    )
                if button_col.button(tr("Open", "افتح"), key=f"open_{item['thread_id']}", width="stretch"):
                    st.session_state.update(result=None, error=None, thread_id=item["thread_id"])
                    st.query_params["thread"] = item["thread_id"]
                    st.rerun()


def render_stock(conn: sqlite3.Connection) -> None:
    """Free and reserved quantity per ingredient; the most reserved or lowest first."""
    rows = conn.execute(
        "SELECT i.name_ar, i.name_en, i.unit, s.on_hand, s.reserved FROM stock s "
        "JOIN ingredients i USING (ingredient_id)"
    ).fetchall()

    def free_share(row) -> float:
        return (row["on_hand"] - row["reserved"]) / row["on_hand"] if row["on_hand"] else 0.0

    bars = []
    for row in sorted(rows, key=lambda r: (free_share(r), r["name_en"])):
        free, share = row["on_hand"] - row["reserved"], free_share(row)
        unit = UNITS_AR.get(row["unit"], row["unit"]) if is_ar() else row["unit"]
        level = "out" if share <= 0 else ""
        amount = (f'متاح {free:g} {unit} من {row["on_hand"]:g}' if is_ar()
                  else f'{free:g} of {row["on_hand"]:g} {unit} free')
        bars.append(
            f'<div class="op-bar {level}"><span>{esc(row["name_ar" if is_ar() else "name_en"])}</span>'
            f'<small><bdi>{amount}</bdi></small>'
            f'<i><u style="width:{100 * share:.0f}%"></u></i></div>'
        )
    with st.expander(tr("Stock levels", "مستوى المخزون")):
        st.caption(tr("Green is free, orange is reserved by approved orders.",
                      "الأخضر متاح، والبرتقالي محجوز لطلبات تمت الموافقة عليها."))
        html(f'<div class="op-bars">{"".join(bars)}</div>')


@lru_cache(maxsize=64)
def _thumbnail(path: str, modified: float) -> str:
    with Image.open(path) as image:
        image = image.convert("RGB")
        image.thumbnail((420, 420))
        out = BytesIO()
        image.save(out, "JPEG", quality=82)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


def photo_gallery(products: list[dict] | None = None, conn: sqlite3.Connection | None = None) -> str:
    """Cards for the products that have a photo; empty when there are none."""
    products = products if products is not None else repo.list_products(conn)
    cards = []
    for p in products:
        for suffix in ("jpg", "jpeg", "png", "webp"):
            path = PHOTO_DIR / f"{p['product_id']}.{suffix}"
            if not path.is_file():
                continue
            try:
                source = _thumbnail(str(path), path.stat().st_mtime)
            except OSError:  # unreadable image: leave the product in the table only
                break
            name = esc(p["name_ar" if is_ar() else "name_en"])
            cards.append(f'<figure><img src="{source}" alt="{name}"><figcaption>{name}'
                         f'<b><bdi>{p["price_jod"]:.2f} {tr("JOD", "دينار")}</bdi></b></figcaption></figure>')
            break
    return f'<div class="op-gallery">{"".join(cards)}</div>' if cards else ""
