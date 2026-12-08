-- OrderPilot AI - SQLite schema (owner: member 2, Backend & Database)
-- All data is fictional and team-generated. Times are local ISO text "YYYY-MM-DDTHH:MM".
-- Money is JOD (REAL, 3 decimals).

PRAGMA foreign_keys = ON;

-- ------------------------------------------------------------ catalog

CREATE TABLE IF NOT EXISTS products (
    product_id         TEXT PRIMARY KEY,                 -- "P01"
    name_ar            TEXT NOT NULL,
    name_en            TEXT NOT NULL,
    unit_ar            TEXT NOT NULL,                    -- صينية / علبة / دزينة ...
    price_jod          REAL NOT NULL CHECK (price_jod > 0),
    packaging_cost_jod REAL NOT NULL DEFAULT 0 CHECK (packaging_cost_jod >= 0),
    labor_cost_jod     REAL NOT NULL DEFAULT 0 CHECK (labor_cost_jod >= 0),  -- variable labor per unit
    prep_minutes       INTEGER NOT NULL CHECK (prep_minutes > 0),            -- kitchen minutes per unit
    food_type          TEXT NOT NULL CHECK (food_type IN ('hot', 'chilled', 'ambient')),
    active             INTEGER NOT NULL DEFAULT 1
);

-- Names customers may use (Arabic, dialect, Arabizi) to help intake matching.
CREATE TABLE IF NOT EXISTS product_aliases (
    alias      TEXT PRIMARY KEY,
    product_id TEXT NOT NULL REFERENCES products(product_id)
);

CREATE TABLE IF NOT EXISTS ingredients (
    ingredient_id TEXT PRIMARY KEY,                      -- "I01"
    name_ar       TEXT NOT NULL,
    name_en       TEXT NOT NULL,
    unit          TEXT NOT NULL CHECK (unit IN ('g', 'ml', 'piece')),
    unit_cost_jod REAL NOT NULL CHECK (unit_cost_jod >= 0)
);

CREATE TABLE IF NOT EXISTS recipes (
    product_id    TEXT NOT NULL REFERENCES products(product_id),
    ingredient_id TEXT NOT NULL REFERENCES ingredients(ingredient_id),
    qty_per_unit  REAL NOT NULL CHECK (qty_per_unit > 0),
    PRIMARY KEY (product_id, ingredient_id)
);

-- ------------------------------------------------------- resources

-- available = on_hand - reserved. The CHECK makes over-reservation impossible.
CREATE TABLE IF NOT EXISTS stock (
    ingredient_id TEXT PRIMARY KEY REFERENCES ingredients(ingredient_id),
    on_hand       REAL NOT NULL CHECK (on_hand >= 0),
    reserved      REAL NOT NULL DEFAULT 0 CHECK (reserved >= 0),
    updated_at    TEXT NOT NULL,
    CHECK (reserved <= on_hand)
);

CREATE TABLE IF NOT EXISTS kitchen_slots (
    slot_id      INTEGER PRIMARY KEY,
    slot_date    TEXT NOT NULL,                          -- "YYYY-MM-DD"
    start_time   TEXT NOT NULL,                          -- "HH:MM"
    end_time     TEXT NOT NULL,
    capacity_min INTEGER NOT NULL CHECK (capacity_min >= 0),
    used_min     INTEGER NOT NULL DEFAULT 0 CHECK (used_min >= 0),
    CHECK (used_min <= capacity_min),
    UNIQUE (slot_date, start_time)
);

-- ------------------------------------------------------- orders & plans

CREATE TABLE IF NOT EXISTS orders (
    order_id        TEXT PRIMARY KEY,                    -- "ORD-000001"
    customer_ref    TEXT NOT NULL,                       -- pseudonymous, e.g. "C-0001"
    raw_text        TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN (
                        'draft', 'needs_clarification', 'awaiting_approval', 'approved',
                        'committed', 'pending_execution', 'rejected', 'escalated', 'cancelled')),
    version         INTEGER NOT NULL DEFAULT 1,          -- bumps on every amendment
    area            TEXT,
    deadline        TEXT,
    fulfillment     TEXT NOT NULL DEFAULT 'delivery' CHECK (fulfillment IN ('delivery', 'pickup')),
    fee_cap_jod     REAL,
    budget_jod      REAL,
    idempotency_key TEXT UNIQUE,                         -- blocks duplicate intake of the same request
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_items (
    order_id   TEXT NOT NULL REFERENCES orders(order_id),
    product_id TEXT NOT NULL REFERENCES products(product_id),
    qty        INTEGER NOT NULL CHECK (qty > 0),
    PRIMARY KEY (order_id, product_id)
);

CREATE TABLE IF NOT EXISTS plans (
    plan_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     TEXT NOT NULL REFERENCES orders(order_id),
    version      INTEGER NOT NULL,
    payload_json TEXT NOT NULL,                          -- contracts.models.Plan as JSON
    plan_hash    TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN (
                     'proposed', 'approved', 'rejected', 'stale', 'superseded', 'committed')),
    created_at   TEXT NOT NULL,
    UNIQUE (order_id, version)
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id     INTEGER NOT NULL REFERENCES plans(plan_id),
    plan_hash   TEXT NOT NULL,                           -- the exact version the owner saw
    decision    TEXT NOT NULL CHECK (decision IN ('approve', 'edit', 'reject')),
    actor       TEXT NOT NULL DEFAULT 'owner',
    note        TEXT,
    decided_at  TEXT NOT NULL
);

-- ------------------------------------------------------- execution

CREATE TABLE IF NOT EXISTS reservations (
    reservation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id       TEXT NOT NULL REFERENCES orders(order_id),
    plan_id        INTEGER NOT NULL REFERENCES plans(plan_id),
    kind           TEXT NOT NULL CHECK (kind IN ('stock', 'slot')),
    ref_id         TEXT NOT NULL,                        -- ingredient_id or slot_id
    qty            REAL NOT NULL CHECK (qty > 0),        -- ingredient units or kitchen minutes
    status         TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'released', 'superseded')),
    created_at     TEXT NOT NULL
);

-- One row per commit attempt key: repeating a commit returns the stored result.
CREATE TABLE IF NOT EXISTS commits (
    idempotency_key TEXT PRIMARY KEY,
    order_id        TEXT NOT NULL REFERENCES orders(order_id),
    plan_id         INTEGER NOT NULL REFERENCES plans(plan_id),
    result_json     TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

-- Durable outbox: PDF and courier-task work is retried without duplicates.
CREATE TABLE IF NOT EXISTS outbox (
    outbox_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL CHECK (kind IN ('pdf', 'courier_task')),
    order_id        TEXT NOT NULL REFERENCES orders(order_id),
    payload_json    TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    result_json     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- ------------------------------------------------------- audit (append-only)

CREATE TABLE IF NOT EXISTS audit_log (
    audit_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL,
    actor        TEXT NOT NULL,                          -- agent / owner / system / courier_api
    action       TEXT NOT NULL,                          -- e.g. order_created, plan_proposed, committed
    order_id     TEXT,
    plan_id      INTEGER,
    details_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TRIGGER IF NOT EXISTS audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;

CREATE TRIGGER IF NOT EXISTS audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;

CREATE INDEX IF NOT EXISTS idx_slots_date ON kitchen_slots(slot_date);
CREATE INDEX IF NOT EXISTS idx_plans_order ON plans(order_id);
CREATE INDEX IF NOT EXISTS idx_reservations_order ON reservations(order_id, status);
CREATE INDEX IF NOT EXISTS idx_audit_order ON audit_log(order_id);
