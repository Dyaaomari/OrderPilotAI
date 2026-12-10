# Agent ↔ Logistics & Courier Integration Contract (Members 1 & 3)

This document aligns the integration boundary between **Member 1 (`agent/`)** and
**Member 3 (`courier_api/` and `logic/`)**. Every data structure comes strictly from
`contracts/models.py` and `contracts/constants.py` — no contract fields are added or
changed here.

> **Status:** Draft for Member 3 sign-off. Until `courier_api/` and `logic/` are
> implemented, `agent/` isolates these boundaries behind `CourierClientProtocol`
> (`agent/courier_client.py`) and an adapter layer (Stage 2) so Member 3's production
> modules drop in cleanly without rewriting the graph.

---

## 1. Courier Sandbox HTTP API (`courier_api/`, port `8001`)

Base URL configured via `.env`: `COURIER_API_URL=http://127.0.0.1:8001`.

### 1.1 Fetch Delivery Quotes
- **Request:** `GET /quotes`
  - Query params:
    - `area` (required, key from `contracts.constants.AREAS`, e.g. `"zarqa"`)
    - `ready_at` (required, naive local ISO `"YYYY-MM-DDTHH:MM"`)
    - `food` (optional bool, default `true`)
    - `food_type` (optional: `"hot" | "chilled" | "ambient"`)
    - `now` (optional naive local ISO `"YYYY-MM-DDTHH:MM"` for deterministic evaluation)
- **Response (`200 OK`):** JSON array of `contracts.models.Quote` objects (or `{"quotes": [...]}` — the agent HTTP client accepts both).
  - Returns `[]` when no courier covers the area (triggers `ReasonCode.NO_COVERAGE`).

### 1.2 Refresh / Revalidate One Quote
- **Request:** `GET /quotes/{quote_id}`
  - Query params:
    - `now` (optional naive local ISO `"YYYY-MM-DDTHH:MM"` for deterministic evaluation)
- **Response (`200 OK`):** JSON `contracts.models.Quote` object with live `status` (`"available" | "expired" | "unavailable"`) and `expires_at`.
  - If `404` or `410`, the agent treats the quote as `"unavailable"` / `"expired"` and triggers recovery.

### 1.3 Create Sandbox Courier Task (Called by Outbox Handler Only)
Aligned with `docs/BACKEND_API.md` and `db/outbox.py`:
- **Request:** `POST /tasks`
  - JSON body: the outbox `payload` dict (guaranteed to include `idempotency_key`, `order_id`, `version`, `area`, `ready_at`, `items`, `quote`, `fulfillment`, `customer_ref`).
  - Header: `Idempotency-Key: <payload["idempotency_key"]>` (also present in body).
- **Response (`200 OK` / `201 Created`):** JSON object containing `{"task_id": "<string>"}`.
  - Repeating `POST /tasks` with the same `idempotency_key` must return the same `task_id` without duplicating the task.
  - Non-2xx or transport errors raise in the handler so `db/outbox.py` keeps the task `pending` for retry.

### 1.4 Admin / Evaluation Fault Injection (Used by Eval Harness & Demo)
Aligned with `PLAN.md` and `data/cases/README.md`:
- `POST /admin/events`: inject `quote_expires`, `courier_unavailable`, scripted `courier_quotes` for an `area`, or clock freeze (`now`).

---

## 2. Deterministic Logic Layer (`logic/`, Member 3)

The agent delegates all deterministic pricing, constraint validation, ranking, and
alternative generation to Member 3's `logic/` modules using `contracts/models.py` types:

1. **Pricing (`logic/pricing.py`):**
   - Computes `CostBreakdown` from `db.repository.order_cost_inputs(conn, items)` + delivery fee / `delivery_paid_by`:
     `contribution = revenue - (ingredients + packaging + labor + delivery_merchant_paid)`.
2. **Validation (`logic/validator.py`):**
   - Evaluates hard constraints (`STOCK_SHORTAGE`, `NO_SLOT`, `QUOTE_EXPIRED`, `COURIER_UNAVAILABLE`, `NOT_FOOD_SAFE`, `FEE_CAP_EXCEEDED`, `LATE_ARRIVAL`, `LOW_MARGIN`, `NO_COVERAGE`) against `now`, returning `ValidationResult`.
3. **Ranking (`logic/ranking.py`):**
   - Ranks feasible delivery quotes by **lowest `fee_jod`**, then **earliest `eta`**.
4. **Alternatives (`logic/alternatives.py`):**
   - Produces structured `list[Alternative]` (`other_courier`, `other_slot`, `pickup`, `reduce_qty`, `revised_fee`, `escalate`) with `requires_customer_acceptance=True` whenever customer-facing terms change.
