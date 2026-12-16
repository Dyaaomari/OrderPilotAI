# OrderPilot AI: Technical Description

An order agent for Jordanian home kitchens. The kitchen owner uses it; it reserves and books nothing
without the owner's approval.

## Architecture

```
Streamlit UI (Arabic/English): message in; plan, approval buttons, status out
LangGraph agent (agent/) with Gemini:
  intake → planner ⇄ tools → validate → [customer]* → approval* → revalidate
  → commit → [recover → planner] → close                       (* = interrupt)
SQLite (db/)  |  Courier API (courier_api/, :8001, over HTTP)  |  Rules (logic/)
execution/: atomic commit + outbox → confirmation PDF + courier task
```

- **Intake (LLM)** turns the message into a structured order; missing details lead to a question.
- **Planner (LLM tool calling)** picks the next read-only tool (catalog, resources, order context,
  courier quotes).
- **Validation is plain Python:** stock, kitchen time, food suitability, quote validity, arrival time,
  fee cap and minimum margin. It saves a versioned, hashed plan.

## External tools

| Tool | Role |
|---|---|
| SQLite | Stock, capacity, orders, approvals, reservations, outbox, append-only audit log |
| Courier API (FastAPI, separate process) | Computed or scenario quotes, quote refresh, task booking |
| PDF (fpdf2) | Order confirmation file written after the commit |

## Language model and why

**Gemini `gemini-3.5-flash-lite`** (configurable with `GEMINI_MODEL`): it has the tool calling the
planner needs, handles Jordanian Arabic well enough for intake, and is cheap and fast. It never
decides feasibility, price or commitment, so a wrong reading cannot commit anything by itself.

## Human approval point (enforced in code)

The graph pauses with LangGraph `interrupt()`. The owner sees one exact plan (items, kitchen slot,
courier, price, cost, margin, delivery time, alternatives, plan hash) and chooses **Approve, Edit or
Reject**. A decision whose version or hash does not match is refused. Commit re-checks stock, slots and
the quote, and reserves only an approved version, once. Any change marks the plan stale and needs a new
approval. The PDF and courier task go through a durable outbox. There are no payments.

## Done

The full agent loop with customer and owner gates; recovery with alternatives (pickup, other slot,
smaller quantity, revised fee); atomic commit, PDF, courier task and audit log; Arabic and English UI
with waiting orders and stock levels; 300 labeled synthetic cases; automated tests; `run.ps1` / `run.sh`.

**Evaluation** (`python -m eval.run_eval`, 100 held-out cases):

| Metric | Result | Target |
|---|---|---|
| Infeasible-commit prevention | 100% (29/29) | 100% |
| Unsafe or duplicate commits | 0 | 0 |
| Decision accuracy | 97% (97/100) | ≥90% |
| Recovery success | 90.3% (28/31) | ≥90% |
| Delivery cost vs. a proxy baseline | −12.3% | −10% |

The baseline is the mean fee of the acceptable couriers, a proxy rather than a measured manual process.
The first held-out run gave 92% accuracy and 74.2% recovery: the evaluation script ignored the new time a
customer proposed. We fixed the script after seeing those results (labels and agent logic unchanged), so
these figures are no longer a blind test. On the 200 development cases: 92.5% accuracy, 88.2% recovery.

## Not done, and limits

- **The evaluation does not run Gemini.** It feeds each case's labeled fields in place of the model's
  reading, so it measures the decision core and safety layer, not Arabic understanding. Agent tests
  use a scripted model. Real Gemini is tried order by order in the UI.
- **No recovery after confirmation.** A courier failure after commit is only retried (at most 5 times).
  Releasing reservations and amending a committed order exist in the database layer but are not wired in.
- The customer's budget is enforced by the validator, but the evaluation cases do not cover it.
- **Processing time (target −40%) was not measured:** there is no timed manual baseline.
- Part of the Arabic screen is still English: the agent's step notes, audit details and the PDF.
- Local, single-user. `run.ps1` / `run.sh` reset all data on each start.
- All data is synthetic (see `DATA_SOURCE.md`).

## Estimated monthly cost

Assumptions: 30 orders a day (900 a month), about 6 model calls per order, about 3,000 input and 300
output tokens per call. That is about 16M input and 1.6M output tokens a month.

At USD 0.30 per 1M input and USD 2.50 per 1M output tokens (published list price, December 2026), that
is **about USD 9 a month**. A small kitchen may fit in the free tier. Hosting is USD 0 on the owner's
laptop; a small cloud VM would add about USD 5–10.
