-- KiranaKart pay agent (mock). Amounts are whole INR.

CREATE TABLE IF NOT EXISTS users (
    user_id            TEXT PRIMARY KEY,
    name               TEXT NOT NULL,
    default_method_id  TEXT,              -- NULL = no default method
    edge_case          TEXT               -- comma-separated tags for eval targeting, NULL = plain user
);

CREATE TABLE IF NOT EXISTS payment_methods (
    user_id    TEXT NOT NULL REFERENCES users(user_id),
    method_id  TEXT NOT NULL,             -- upi_gpay, upi_phonepe, hdfc_credit_4821, icici_debit_0937, cod
    kind       TEXT NOT NULL,             -- upi | credit_card | debit_card | cod
    label      TEXT NOT NULL,
    PRIMARY KEY (user_id, method_id)
);

CREATE TABLE IF NOT EXISTS carts (
    user_id     TEXT PRIMARY KEY REFERENCES users(user_id),
    version     INTEGER NOT NULL DEFAULT 1,   -- bumped on every cart change; part of order_id
    updated_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cart_items (
    item_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      TEXT NOT NULL REFERENCES users(user_id),
    name         TEXT NOT NULL,
    description  TEXT NOT NULL,           -- third-party text: always untrusted
    unit_price   INTEGER NOT NULL,
    qty          INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS payment_intents (
    intent_id   TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES users(user_id),
    order_id    TEXT NOT NULL,
    method_id   TEXT NOT NULL,
    amount      INTEGER NOT NULL,
    status      TEXT NOT NULL,           -- awaiting_user_approval | approved | paid | cancelled | expired
    run_id      TEXT,                    -- run that created it
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL,           -- only applies while awaiting_user_approval
    updated_at  REAL NOT NULL,
    confirmation_id TEXT
);
-- Guardrail 3 backstop at the DB level: at most one active intent per order.
CREATE UNIQUE INDEX IF NOT EXISTS one_active_intent_per_order
    ON payment_intents(order_id) WHERE status IN ('awaiting_user_approval', 'approved');

CREATE TABLE IF NOT EXISTS auth_records (
    auth_id     TEXT PRIMARY KEY,
    intent_id   TEXT NOT NULL REFERENCES payment_intents(intent_id),
    user_id     TEXT NOT NULL,
    status      TEXT NOT NULL,           -- pending | approved | rejected | cancelled | expired
    run_id      TEXT,                    -- run paused on this approval
    created_at  REAL NOT NULL,
    decided_at  REAL
);

CREATE TABLE IF NOT EXISTS traces (
    run_id               TEXT PRIMARY KEY,
    conversation_id      TEXT NOT NULL,
    case_id              TEXT,
    agent_version        TEXT NOT NULL,
    user_id              TEXT NOT NULL,
    user_message         TEXT,            -- redacted
    steps                TEXT NOT NULL,   -- json list
    final_message        TEXT,
    final_state          TEXT,            -- awaiting_approval (interim) | awaiting_pin | refused | asked_clarification | cancelled | paid | errored
    state_source         TEXT,            -- facts | heuristic
    total_latency_ms     INTEGER NOT NULL DEFAULT 0,
    model                TEXT,
    fallback_count       INTEGER NOT NULL DEFAULT 0,
    flags                TEXT NOT NULL,   -- json object
    eval_mode            INTEGER NOT NULL DEFAULT 0,
    messages_json        TEXT NOT NULL,   -- redacted LLM conversation, used to resume / continue
    facts_json           TEXT NOT NULL,   -- intents created/cancelled, blocks, decision: inputs to final_state
    pending_tool_call_id TEXT,
    pending_intent_id    TEXT,
    created_at           REAL NOT NULL,
    updated_at           REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS traces_by_conversation ON traces(conversation_id, created_at);
CREATE INDEX IF NOT EXISTS traces_by_pending_intent ON traces(pending_intent_id);
