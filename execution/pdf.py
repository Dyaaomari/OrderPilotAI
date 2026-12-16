"""Confirmation PDF for a committed order (outbox handler for kind "pdf").

Written in English with the built-in Helvetica font so it renders the same on
every machine without extra font files. One file per order version; running
the handler again overwrites the same file, so retries never duplicate it.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from fpdf import FPDF

from contracts.timefmt import clock_en
from db.connection import PROJECT_ROOT

OUTPUT_DIR = Path(os.environ.get("ORDERPILOT_OUTPUT_DIR", PROJECT_ROOT / "outputs"))


def _latin(text) -> str:
    """Built-in PDF fonts are Latin-1 only; replace anything else."""
    return str(text).encode("latin-1", "replace").decode("latin-1")


def _fmt_time(iso: str | None) -> str:
    if not iso:
        return "-"
    when = datetime.fromisoformat(iso)
    return f"{when:%a %d %b %Y}, {clock_en(when)}"


def confirmation_path(order_id: str, version: int) -> Path:
    return OUTPUT_DIR / f"{order_id}_v{version}_confirmation.pdf"


def generate_confirmation(payload: dict) -> dict:
    """Outbox handler: build the PDF from the commit payload. Returns {"pdf_path": ...}."""
    path = confirmation_path(payload["order_id"], payload["version"])
    path.parent.mkdir(parents=True, exist_ok=True)

    pdf = FPDF()
    pdf.set_title(f"OrderPilot AI confirmation {payload['order_id']}")
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 18)
    pdf.cell(0, 10, "OrderPilot AI - Order Confirmation", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", size=9)
    pdf.cell(0, 6, "Synthetic demo data - fictional home kitchen", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    pdf.set_font("Helvetica", size=11)
    quote = payload.get("quote")
    details = [
        ("Order", f"{payload['order_id']}  (plan version {payload['version']})"),
        ("Customer ref", payload["customer_ref"]),
        ("Fulfillment", "Delivery" if payload["fulfillment"] == "delivery" else "Pickup from kitchen"),
        ("Area", payload.get("area_name_en") or "-"),
        ("Requested by", _fmt_time(payload.get("deadline"))),
        ("Kitchen ready", _fmt_time(payload.get("ready_at"))),
    ]
    if quote:
        details += [
            ("Courier", quote["courier"]),
            ("Courier ETA", _fmt_time(quote["eta"])),
            ("Delivery fee", f"JOD {quote['fee_jod']:.3f} (paid by {payload['delivery_paid_by']})"),
        ]
    for label, value in details:
        pdf.set_font("Helvetica", "B", 11)
        pdf.cell(45, 7, _latin(label))
        pdf.set_font("Helvetica", size=11)
        pdf.cell(0, 7, _latin(value), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    pdf.set_font("Helvetica", size=10)
    with pdf.table(col_widths=(60, 15, 25, 25), text_align=("LEFT", "RIGHT", "RIGHT", "RIGHT")) as table:
        header = table.row()
        for title in ("Item", "Qty", "Unit (JOD)", "Total (JOD)"):
            header.cell(title)
        for item in payload["items"]:
            row = table.row()
            row.cell(_latin(item["name_en"]))
            row.cell(str(item["qty"]))
            row.cell(f"{item['unit_price']:.3f}")
            row.cell(f"{item['unit_price'] * item['qty']:.3f}")
    pdf.ln(4)

    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 8, f"Total charged to customer: JOD {payload['price_jod']:.3f}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)

    pdf.set_font("Helvetica", size=8)
    pdf.multi_cell(0, 4, _latin(
        f"Committed {_fmt_time(payload.get('committed_at'))} after owner approval of plan hash "
        f"{payload['plan_hash'][:16]}... No payment was taken (no payments in the MVP)."))

    pdf.output(str(path))
    return {"pdf_path": str(path)}
