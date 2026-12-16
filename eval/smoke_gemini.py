"""Run the five demo messages through the REAL Gemini model and check where each one stops.

    python -m eval.smoke_gemini

Needs GOOGLE_API_KEY. Uses a temporary database and courier sandbox, so demo data is
untouched. Waits between cases to stay under free-tier rate limits.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import httpx

WORK = Path(tempfile.mkdtemp(prefix="orderpilot-smoke-"))
# Must be set before the project modules are imported.
os.environ["ORDERPILOT_DB"] = str(WORK / "smoke.db")
os.environ["ORDERPILOT_OUTPUT_DIR"] = str(WORK / "outputs")
os.environ["COURIER_SANDBOX_DB"] = str(WORK / "sandbox.db")

from agent import HttpCourierClient, LLMConfigError, OrderPilotAgent, create_gemini_llm  # noqa: E402
from contracts.constants import Decision  # noqa: E402
from contracts.models import ApprovalDecision  # noqa: E402
from db.connection import connect  # noqa: E402
from db.init import init_db  # noqa: E402
from logic import evaluate  # noqa: E402
from ui.examples import EXAMPLES, ZARQA_SCENARIO  # noqa: E402

PAUSE_SEC = 20
# example -> (expected gate, expected fulfillment, expected total quantity)
EXPECTED = {
    "Kunafa to Zarqa (recommended first)": ("owner_approval", "delivery", 2),
    "Normal pickup": ("owner_approval", "pickup", 1),
    "Mansaf x2 (stock shortage)": ("customer", None, None),
    "Missing area (clarification)": ("customer", None, None),
    "Odd input": ("customer", None, None),
}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(url: str) -> None:
    for _ in range(50):
        try:
            httpx.get(f"{url}/health", timeout=1)
            return
        except httpx.HTTPError:
            time.sleep(0.2)
    raise SystemExit("courier sandbox did not start")


def check(agent: OrderPilotAgent, name: str, thread_id: str) -> str | None:
    """Return None if the example behaves as expected, else a short description."""
    turn = agent.start_order(EXAMPLES[name], thread_id=thread_id, now=datetime.now())
    gate = turn["interrupt"] or {}
    plan = gate.get("plan") or {}
    want_gate, want_fulfillment, want_qty = EXPECTED[name]
    if gate.get("gate") != want_gate:
        return (f"stopped at {gate.get('gate')} (outcome={turn['outcome']}, "
                f"reasons={turn['reason_codes']}, error={turn['error_message']})")
    if want_gate != "owner_approval":
        return None
    qty = sum(item["qty"] for item in plan.get("items", []))
    if (plan.get("fulfillment"), qty) != (want_fulfillment, want_qty):
        return f"read as {plan.get('fulfillment')} x{qty}"
    decision = ApprovalDecision(
        order_id=gate["order_id"], plan_version=gate["plan_version"],
        plan_hash=gate["plan_hash"], decision=Decision.APPROVE,
    )
    done = agent.resume_owner_decision(thread_id, decision, now=datetime.now())
    status = (done["commit_result"] or {}).get("status")
    return None if status == "committed" else f"approve ended with {status or done['outcome']}"


def main() -> int:
    try:
        llm = create_gemini_llm()
    except LLMConfigError as exc:
        print(exc)
        return 2
    init_db(reset=True)
    url = f"http://127.0.0.1:{free_port()}"
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "courier_api.main:app", "--port", url.rsplit(":", 1)[1],
         "--log-level", "warning"]
    )
    failed = 0
    try:
        wait_for(url)
        httpx.post(f"{url}/admin/events", json={
            "event": "courier_quotes", "area": "zarqa", "quotes": ZARQA_SCENARIO,
        }).raise_for_status()
        agent = OrderPilotAgent(conn=connect(), courier_client=HttpCourierClient(url),
                                logic=evaluate, llm=llm)
        for i, name in enumerate(EXPECTED):
            if i:
                time.sleep(PAUSE_SEC)
            problem = check(agent, name, f"smoke-{i}")
            failed += problem is not None
            print(f"{'FAIL' if problem else 'PASS'}  {name}" + (f": {problem}" if problem else ""))
    finally:
        server.terminate()
    print(f"\n{len(EXPECTED) - failed}/{len(EXPECTED)} passed with the real model")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
