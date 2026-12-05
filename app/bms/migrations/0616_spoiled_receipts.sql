-- A spoiled receipt (office visit 2026-12-05): a pre-printed receipt written wrong or torn, kept with no money. Its number
-- is used: no payment may take it without the cashier confirming. Local to the office server, like the cash drawer.
CREATE TABLE spoiled_receipts (
    id TEXT PRIMARY KEY,
    receipt_type TEXT NOT NULL CHECK (receipt_type IN ('SI', 'OR', 'AR')),
    receipt_no TEXT NOT NULL,
    spoiled_on TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'spoiled' CHECK (status IN ('spoiled', 'withdrawn')),
    created_by TEXT NOT NULL REFERENCES users (id),
    created_at TEXT NOT NULL,
    withdrawn_by TEXT REFERENCES users (id),
    withdrawn_at TEXT,
    withdraw_reason TEXT NOT NULL DEFAULT ''
);
-- One standing entry per receipt: a second press of Save finds the first and changes nothing.
CREATE UNIQUE INDEX spoiled_receipts_number ON spoiled_receipts (receipt_type, receipt_no) WHERE status = 'spoiled';
CREATE INDEX spoiled_receipts_day ON spoiled_receipts (spoiled_on);
