-- The guards' gate collection (Jorell, 2026-12-11): the admin enters what was collected each day, never the cashier, and
-- the transmittal slip to the bank lists it. Local only, like the cash drawer and the cash outs.
CREATE TABLE gate_collections (
    id TEXT PRIMARY KEY,
    business_date TEXT NOT NULL,
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'posted' CHECK (status IN ('posted', 'voided')),
    created_by TEXT NOT NULL REFERENCES users (id),
    created_at TEXT NOT NULL,
    void_reason TEXT,
    voided_by TEXT,
    voided_at TEXT
);

-- One amount a day: a correction voids the day's amount and enters it again.
CREATE UNIQUE INDEX gate_collections_day ON gate_collections (business_date) WHERE status = 'posted';
