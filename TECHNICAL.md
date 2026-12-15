# OrderPilot AI: Technical Description

## Architecture

```
Streamlit UI (ui/app.py)  ── text in, plan / approval buttons / execution status out
        │
LangGraph agent (agent/graph.py, agent/nodes.py)  ── Gemini via langchain-google-genai
   intake → planner ⇄ tools → validate_and_propose → [customer_negotiation]* → approval* →
   revalidate → commit → [recover → planner] → close_or_escalate          (* = interrupt())
        │                         │                               │
SQLite (db/)              Courier sandbox (courier_api/)     Deterministic logic (logic/)
recipes, stock, slots,    separate FastAPI process on :8001  validator, pricing (contribution
orders, plans, approvals, /quotes, /quotes/{id}, /tasks,     and margin), ranking (fee → ETA),
reservations, audit_log,  /admin/events (fault injection)    alternatives (reason codes)
outbox                    reached over real HTTP (httpx)
        │
execution/: atomic commit (db/reservations.py) + outbox → confirmation PDF (outputs/) + courier task
```

- **intake (Gemini):** turns the Jordanian-Arabic message into an `OrderRequest`. Products are grounded
  in the catalog, and missing fields lead to a clarification question instead of a guess.
- **planner (Gemini with tool calling):** chooses which read-only tool to call next:
  - `lookup_catalog`
  - `check_resources`
  - `get_order_context`
  - `fetch_courier_quotes` (skipped for pickup)
- **validate_and_propose (deterministic, not the LLM):** runs `logic.evaluate`, then saves a versioned
  plan with a `plan_hash`.
- **Every step** is recorded in `agent_steps`, which the UI shows.

## External tools and their role

| Tool | Role | What makes it real |
|---|---|---|
| **SQLite** (`data/orderpilot.db`) | Source of truth for stock, recipes, kitchen capacity, orders, plan versions, approvals, reservations, outbox and an append-only audit log | Writes use `BEGIN IMMEDIATE`; triggers block updates and deletes on `audit_log`; CHECK constraints stop reserved stock or slot minutes from going over capacity |
| **Courier API** (FastAPI, port 8001) | Quotes per area and ready time, quote refresh (expired or unavailable), courier task booking with an `Idempotency-Key` | A separate process with its own DB (`data/courier_sandbox.db`), called over HTTP by `agent/courier_client.py`; quotes are computed from fleet data, time and area, or loaded by scenario through `/admin/events` |
| **Gemini** (`gemini-2.5-flash`, configurable) | Understanding the Arabic message, deciding the order of tool calls, the customer-facing wording | Called through `langchain-google-genai`; 30 s timeout and 2 retries; a missing key or an API failure becomes a clear error, never a crash |
| **PDF** (fpdf2, `outputs/`) | Order confirmation document | Written by the outbox after the commit; the file exists on disk and can be downloaded in the UI |

## Why Gemini

- It has native tool calling through LangChain, which the planner needs.
- It handles Arabic, including dialect, well enough for order intake.
- The free tier was enough for development, and `gemini-2.5-flash` is cheap and fast enough for an
  interactive loop.
- The LLM never decides feasibility, price or commitment. Those are deterministic code. So a model
  error can at worst produce a wrong reading, which the owner sees on the approval screen. It cannot
  produce an unsafe commit.

## Human approval point (enforced in code)

1. The `approval` node pauses the graph with LangGraph `interrupt()`. It shows the owner one exact plan:
   `order_id`, `plan_version` and `plan_hash`. The hash is a sha256 over the plan's contents.
2. The owner's Approve, Edit or Reject is recorded by `db.orders.record_decision`. That call refuses any
   decision whose version or hash does not match the stored plan.
3. `db.reservations.commit_plan` reserves stock and kitchen minutes only if that exact version is
   approved and has the same hash. Before reserving, it re-checks stock and slots inside one
   transaction.
4. The agent re-checks the courier quote after approval. If the quote is stale or the courier is
   unavailable, the plan is marked stale and the agent re-plans. Changed terms need the customer's
   acceptance and a new owner approval.
5. Duplicate protection: commits are idempotent (`{order_id}-v{version}`), and repeated customer
   messages map to the same order through an idempotency key.
6. The PDF and the courier task go through a durable outbox. The order stays `pending_execution` until
   both succeed, and retries never duplicate them.

No step can confirm, reserve, book a courier, change a price or cancel an order without this approval.
There are no payments.

## Done / not done

**Done (in the code):**
- The full agent loop with two interrupt gates: the customer gate and the owner gate.
- Re-planning after an expired quote or an unavailable courier.
- Alternatives that need the customer's acceptance: pickup, another slot, a reduced quantity, a revised
  fee.
- Atomic, idempotent commit, the outbox, the PDF and the audit log.
- The Streamlit UI with Approve, Edit and Reject, sandbox fault-injection buttons and the audit log.
- 300 labeled synthetic cases.
- pytest suites for the DB, logic, courier API, agent gates and workflow.
- `run.ps1` and `run.sh`.

**Evaluation (`python -m eval.run_eval`, 100 held-out cases):**

| Metric | Result | Target |
|---|---|---|
| Infeasible-commit prevention | 100% (29/29) | 100% |
| Unsafe or duplicate commits | 0 | 0 |
| Decision accuracy | 87% | ≥90% (missed) |
| Recovery success | 71% | ≥90% (missed) |
| Delivery cost vs. a proxy baseline | −10.9% | −10% |

The unsafe/duplicate check covers replayed keys, forged hashes, and superseded or rejected versions.
The delivery-cost baseline is the mean fee of the acceptable couriers.

**Not done / limits, stated honestly:**
- **The evaluation does not run Gemini.** Without an API key in bulk runs, `run_eval` uses an
  "oracle intake": the labeled fields replace the LLM's parsing. A customer reply counts as accept or
  decline from the script. So the numbers measure the deterministic core and the safety layer, not
  the Arabic understanding. The agent graph (gates, re-planning, commit) is covered by
  `tests/test_agent_*.py` with a scripted LLM test double. Real Gemini runs happen through the UI, one
  order at a time.
- **Processing time (−40%) was not measured.** There is no timed manual baseline yet. The pipeline
  itself takes about 50 ms per case without LLM calls.
- **Known misses behind the 87%:**
  - Coarse knafeh (P01) has an 18.3% margin, so the 20% minimum-margin rule rejects it (LOW_MARGIN),
    which the case labels did not expect. The demo uses fine knafeh (P02).
  - The logic requires a food-safe courier only for hot or chilled food, but the labels require it for
    all food.
  - Some cases need the customer to propose a new time in free text, which needs the LLM.
- `courier_api/quotes.py` and `courier_api/data/couriers.json` are earlier drafts. The running fleet is
  defined in `courier_api/main.py`.
- **Single-user, local deployment.** The LangGraph checkpointer is in memory, so a paused conversation
  does not survive an app restart. Orders, plans and the audit log in SQLite do survive.

## Estimated monthly cost

These are assumptions:
- 30 orders a day, so about 900 a month.
- About 6 Gemini calls per order (intake, planning, wording), around 3k input and 300 output tokens each.
- That is roughly 16M input and 1.6M output tokens a month.

At current `gemini-2.5-flash` list prices, that is about **USD 5–10 a month**; check Google's price
page before relying on it. A small kitchen's volume may fit inside the free tier. Hosting is USD 0:
everything runs locally on the owner's laptop. SQLite, FastAPI and Streamlit are free. A small cloud VM,
if wanted, would add about USD 5–10 a month.
