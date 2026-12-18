-- Private application volume. All currency amounts are integer kopecks.
CREATE TABLE IF NOT EXISTS loan_checkpoints (
    as_of TEXT PRIMARY KEY NOT NULL,
    extra_label TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS loan_contract_balances (
    as_of TEXT NOT NULL REFERENCES loan_checkpoints(as_of),
    scope INTEGER NOT NULL CHECK (scope IN (1, 2)),
    lender TEXT NOT NULL,
    contract TEXT NOT NULL,
    balance INTEGER NOT NULL CHECK (balance >= 0),
    ref TEXT,
    draw_date TEXT,
    confirmed_draw INTEGER,
    PRIMARY KEY (as_of, lender, contract),
    UNIQUE (as_of, lender, ref),
    CHECK ((draw_date IS NULL) = (confirmed_draw IS NULL)),
    CHECK (draw_date <= as_of AND confirmed_draw > 0)
);
CREATE TABLE IF NOT EXISTS loan_event_decisions (
    as_of TEXT NOT NULL REFERENCES loan_checkpoints(as_of),
    event_id TEXT NOT NULL,
    target TEXT NOT NULL,
    contract TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (as_of, event_id)
);
