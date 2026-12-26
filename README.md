# OrderPilot AI

Adaptive order feasibility, recovery and fulfillment agent for Jordanian home-based food businesses.
RoboCraft 2.0.0, Phase Two (Track 04, Small & Medium Businesses).

A customer writes an order in Jordanian Arabic ("بدي 2 كيلو كنافة ناعمة بكرا الساعة 4 توصيل للزرقاء…").
The agent (LangGraph + Gemini) works out what it needs and calls real tools: the SQLite kitchen database
(recipes, stock and kitchen slots) and a separate courier API over HTTP. A deterministic validator then
checks the plan and computes its price and margin. Nothing is reserved until the kitchen owner approves
that exact plan version. After approval the plan is re-checked and committed in one transaction, a
confirmation PDF is written, and a courier task is booked. If a quote expires or a courier drops out,
the agent re-plans, asks the customer when the terms change, and asks the owner to approve again.

How it is built: [TECHNICAL.md](TECHNICAL.md) · Data: [DATA_SOURCE.md](DATA_SOURCE.md) · Team plan: [PLAN.md](PLAN.md)

## Requirements

- Python **3.12**
- A Google Gemini API key (free tier works), for the agent's language model
- Windows (PowerShell), macOS or Linux. No other services: the database is a local SQLite file and the
  courier API is a local FastAPI process.

## Setup (once)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate        macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # Windows: copy .env.example .env
```

Open `.env` and set `GOOGLE_API_KEY=<your key>`. Never commit `.env`; it is in `.gitignore`.
Optional settings in `.env`:
- `GEMINI_MODEL`: the model to use. Default `gemini-3.5-flash-lite`.
- `COURIER_API_URL`: the courier API address. Default `http://127.0.0.1:8001`.
- `ORDERPILOT_DB`: the database file. Default `data/orderpilot.db`.

## Run (one command)

```powershell
.\run.ps1          # Windows PowerShell
```
```bash
./run.sh           # macOS / Linux / Git Bash
```

Each script does three things:
1. Runs `python -m db.reset`, which rebuilds the database with fresh synthetic data (seed 42). The
   kitchen calendar starts today.
2. Starts the courier API on port 8001 in the background (`uvicorn courier_api.main:app --port 8001`).
3. Opens the Streamlit UI at http://localhost:8501.

Press Ctrl+C to stop everything.

Pending approvals are checkpointed in SQLite (`data/orderpilot_checkpoints.db`). To resume one after a
restart, start the courier API and the UI by hand (skip `db.reset`, which clears everything) and reopen
the same browser URL (`?thread=...`).

To run the same steps by hand, use three terminals:

```bash
python -m db.reset
python -m uvicorn courier_api.main:app --port 8001
python -m streamlit run ui/app.py
```

The sidebar's **System check** shows whether Gemini is configured and whether the courier API is up. If
the key is missing, the app shows how to fix it instead of crashing.

## What is on the screen

- A customer's total budget ("ميزانيتي 20 دينار") is checked by the validator: an order over it is never offered for approval.
- **Retry now** appears when the PDF or courier task failed after a commit; retrying never duplicates it.
- **English / العربية** switch at the top. Customer messages are accepted in either language.
- **Waiting for your approval:** every paused order, with **Open** to return to it.
- **Available items** and **Stock levels:** read from the database. Orange is stock reserved by
  approved orders.

## Recommended first test: Kunafa to Zarqa (the Phase One story)

1. Click **Load Kunafa → Zarqa courier quotes** in the sidebar. This loads three offers into the courier
   sandbox through its admin API:
   - A: 1.80 JOD
   - B: 1.50 JOD, not suitable for hot food
   - C: 2.50 JOD
2. Pick the **Kunafa to Zarqa** example and click **Send to agent**:
   `مرحبا، بدي 2 كيلو كنافة ناعمة بكرا الساعة 4 العصر توصيل للزرقاء، بس التوصيل ما يزيد عن 2 دينار`.
   The agent should propose Courier A. B fails the food-safety check and C is over the 2 JOD cap.
   The approval screen shows:
   - the items and the kitchen slot
   - the courier, the price and the cost breakdown
   - the contribution and the margin
   - the delivery window, the explanation and the alternatives
   - the plan hash
3. Before approving, choose **Courier A** in the sidebar and click **Expire its quote**.
4. Click **Approve**. The agent re-checks the quote after approval and finds it expired. It re-plans and
   finds no courier that fits, so it asks the customer: pickup, or a higher fee with Courier C. The cap
   is never raised silently.
5. Click **Customer accepts** on the pickup alternative. A new plan version (v2, new hash) comes back for
   approval. Click **Approve**.
6. The execution screen shows:
   - the commit status, the order id and the PDF download (in `outputs/`)
   - the agent's step list
   - the SQLite audit log for the order

## More demo inputs (one click in the UI)

| Example | What it shows |
|---|---|
| Normal pickup: `بدي صينية مقلوبة باذنجان بعد بكرا الساعة 2 الظهر، رح اجي آخذها من المطبخ` | normal order, no courier needed, approve → commit |
| Mansaf pickup: `بدي منسف واحد بكرا الساعة 4 العصر، بمر آخذه من المطبخ` | a large order that still fits stock and kitchen time |
| Type: `بدي 2 منسف بكرا الساعة 1 الظهر، بمر آخذهم من المطبخ` | stock shortage (jameed in stock covers 1 only) → reduced quantity offered to the customer |
| Missing area: `بدي علبة ورق عنب بكرا الساعة 5 توصيل` | the agent asks for the area instead of guessing |
| Odd input: `شو الأخبار؟` | no order found → asks for clarification, no crash |
| Any plan → **Reject** | owner rejection: nothing reserved, no PDF, no courier task |
| Any plan → **Edit** | the owner changes terms (for example, switches to pickup) → new plan version |

## Tests and evaluation

```bash
pytest                                  # all unit and integration tests
python -m eval.smoke_gemini             # 5 demo messages through the real Gemini model (needs the key)
python -m eval.run_eval                 # replay the 100 held-out cases, print the PLAN.md metrics
python -m eval.run_eval --split dev --verbose  # 200 dev cases, one line per case
```

`eval/run_eval.py` runs without a Gemini key, using an "oracle intake": each case's labeled fields stand
in for the LLM's parsing. Everything after that is the real code: database, logic, courier sandbox,
approval and commit. It therefore measures the decision core and the safety layer, not Gemini's
understanding of Arabic. What is and is not measured is printed with the results and explained in
TECHNICAL.md.

### The six required cases (Phase One definition of done)

| # | Case | How to run it in the UI |
|---|---|---|
| 1 | Normal order succeeds | Normal pickup example → Approve |
| 2 | Stale quote → re-plan | Kunafa to Zarqa, steps 1–5 above (expire the quote before approving) |
| 3 | Stock shortage | Type the 2-mansaf message above → the customer accepts the reduced quantity → Approve |
| 4 | Pickup alternative | Kunafa to Zarqa → the customer accepts pickup |
| 5 | Owner rejection | Any example → Reject |
| 6 | Approved, verified commit | After any Approve: commit status, PDF download and the audit log on the execution screen |

You can also check the result outside the UI:

```bash
sqlite3 data/orderpilot.db "select order_id,status from orders; select * from reservations;"
```

The PDFs are in `outputs/`.

## Layout

| Folder | Owner | Contents |
|---|---|---|
| `contracts/` | all | Shared Pydantic models and constants (areas, reason codes, statuses) |
| `db/` | member 2 | SQLite schema, repository (stock, recipes, kitchen slots), orders and plans, reservations, audit log, outbox |
| `data/` | member 2 | Synthetic catalog, seeded generator, 300 labeled cases |
| `agent/` | member 1 | LangGraph agent with Gemini, courier HTTP client |
| `courier_api/` | member 3 | FastAPI courier sandbox |
| `logic/` | member 3 | Validator, pricing, ranking, alternatives |
| `ui/` | member 4 | Streamlit app |
| `execution/` | members 1 and 2 | Commit and confirmation PDF |
| `eval/` | member 4 | Evaluation on held-out cases |
| `tests/` | all | pytest |

## Data

All data is synthetic and team-generated by a seeded Python generator (`data/generator.py`, seed 42).
It contains no real names, phone numbers, addresses or other personal data. See [DATA_SOURCE.md](DATA_SOURCE.md).

## Courier sandbox API

A FastAPI process on `http://127.0.0.1:8001` (interactive docs at `/docs`). All couriers and offers are
synthetic; it books nothing real.

- `GET /health`: liveness check.
- `GET /quotes`: offers for an area and ready time.
- `GET /quotes/{quote_id}`: current status of one offer.
- `POST /tasks`: simulated courier task, with an idempotency key.
- `POST /admin/events`: simulate events (scripted quotes, expiry, courier unavailable).
## Voice Order Feature

OrderPilot AI supports voice-based customer orders
in Jordanian Arabic and English.

### How it works

1. Record the customer's voice using the microphone.
2. Convert the recording into text using Gemini.
3. Review and edit the generated transcription.
4. Send the confirmed text to the existing AI agent.
5. Continue with the normal validation and approval workflow.

### Technologies

- Streamlit Audio Input
- Google Gemini API
- Speech-to-Text
- Python

The maximum recording duration is 45 seconds.