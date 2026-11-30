-- Receipts read from the cashier's own Excel workbook (sheets W<day> and M<day>), waiting to be recorded as payments.
-- Local to this computer, like the other import tables; the payments they become are ordinary synced payments.
CREATE TABLE cashbook_rows (
    id TEXT PRIMARY KEY,
    receipt_type TEXT NOT NULL CHECK (receipt_type IN ('OR', 'SI')),
    receipt_no TEXT NOT NULL,
    paid_on TEXT NOT NULL,
    fund TEXT NOT NULL CHECK (fund IN ('water', 'dues', 'misc')),
    source TEXT NOT NULL,                      -- sheet and row, e.g. 'W24 row 12'
    payer_name TEXT NOT NULL DEFAULT '',
    phase TEXT NOT NULL DEFAULT '',            -- as written in the workbook
    particulars TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL,
    amount_cents BIGINT NOT NULL,
    amounts TEXT NOT NULL,                     -- JSON {part or kind: centavos}
    problem TEXT NOT NULL DEFAULT '',          -- why it can only be recorded by hand at the cashier
    note TEXT NOT NULL DEFAULT '',             -- why the last try to record it was refused
    account_id TEXT REFERENCES accounts (id),
    is_picked INTEGER NOT NULL DEFAULT 0,      -- a person chose the homeowner: a later upload must not change it
    is_left_out INTEGER NOT NULL DEFAULT 0,
    payment_id TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL,
    uploaded_at TEXT NOT NULL,
    UNIQUE (receipt_type, receipt_no)          -- the same workbook uploaded again never adds a receipt twice
);
