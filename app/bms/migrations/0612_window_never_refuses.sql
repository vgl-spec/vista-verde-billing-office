-- Nobody who pays at the window is sent away (owner, 2026-12-01): what the office still has to put right is kept on a list.

-- Local to the office server, like the cash drawer.
CREATE TABLE cashier_notes (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
    words TEXT NOT NULL,
    payment_id TEXT REFERENCES payments (id),
    account_id TEXT REFERENCES accounts (id),
    created_by TEXT NOT NULL REFERENCES users (id),
    created_at TEXT NOT NULL,
    done_by TEXT REFERENCES users (id),
    done_at TEXT
);
CREATE INDEX cashier_notes_open ON cashier_notes (created_at) WHERE status = 'open';

-- A payment line with a month and no charge of its own is kept for the bill of that month, not issued yet when it was paid.
CREATE INDEX ledger_kept_for_month ON ledger_entries (period, account_id) WHERE kind = 'payment' AND period IS NOT NULL;

-- A workbook receipt whose number is already recorded on another kind of paper (dues typed as AR or OR): the payment it
-- may be, until a person says whether it is the same receipt.
ALTER TABLE cashbook_rows ADD COLUMN twin_id TEXT NOT NULL DEFAULT '';
ALTER TABLE cashbook_rows ADD COLUMN is_not_twin INTEGER NOT NULL DEFAULT 0;
