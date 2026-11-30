-- The office's own split of a payment (setup visit 2026-11-30): Current / Previous / Old accounts / System loss /
-- Penalty on a water receipt, what a miscellaneous receipt is for, and payers who are not homeowners.

-- ledger_entries.pays_id: the exact charge a payment line pays. NULL = pays the oldest charges of its purpose.
ALTER TABLE ledger_entries ADD COLUMN pays_id TEXT;
-- ledger_entries.part: which column of the office's daily report the line belongs to, fixed on the day it was paid
-- (this month's "current" is next month's "previous"). Values: ledger.PARTS.
ALTER TABLE ledger_entries ADD COLUMN part TEXT NOT NULL DEFAULT '';
-- Until now the dues printed on a water statement were paid with the water bill. From now on they have their own
-- receipt, so payments already recorded are marked and keep paying both, exactly as when they were taken.
UPDATE ledger_entries SET part = 'statement' WHERE kind = 'payment' AND applies_to = 'bill';

-- payments.payer_name: who paid, for a payer who is not a homeowner (the payment is kept on one hidden account).
ALTER TABLE payments ADD COLUMN payer_name TEXT NOT NULL DEFAULT '';
-- Hidden accounts are for the system's own use: never listed, read, billed or counted as homeowners.
ALTER TABLE accounts ADD COLUMN is_hidden INTEGER NOT NULL DEFAULT 0;

-- The pieces counted for each bank deposit: one count per day and fund, kept for the daily collection report.
CREATE TABLE deposit_counts (
    id TEXT PRIMARY KEY,
    business_date TEXT NOT NULL,
    fund TEXT NOT NULL CHECK (fund IN ('water', 'dues', 'misc', 'cash_bond')),
    counts TEXT NOT NULL,
    total_cents BIGINT NOT NULL CHECK (total_cents >= 0),
    counted_by TEXT NOT NULL REFERENCES users (id),
    counted_at TEXT NOT NULL,
    UNIQUE (business_date, fund)
);

-- Cash carried to the bank while the day is still open. The day keeps one opening and one closing; without these
-- lines a deposit made at noon would look like missing money at closing.
CREATE TABLE cash_drawer_takeouts (
    id TEXT PRIMARY KEY,
    drawer_id TEXT NOT NULL REFERENCES cash_drawers (id),
    status TEXT NOT NULL DEFAULT 'posted' CHECK (status IN ('posted', 'voided')),
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    note TEXT NOT NULL DEFAULT '',
    taken_by TEXT NOT NULL REFERENCES users (id),
    taken_at TEXT NOT NULL,
    void_reason TEXT,
    voided_by TEXT,
    voided_at TEXT
);
CREATE INDEX cash_drawer_takeouts_drawer ON cash_drawer_takeouts (drawer_id);

-- The Official Receipt's positions were measured again from the office's own printing pages (Letter paper), so a
-- calibration saved for the old positions would move the new ones off their lines: start from the measured ones.
UPDATE settings SET value = '{}' WHERE key = 'receipt_form_OR';

-- "Last number used" on the cashier page: newest payment of one receipt type first.
CREATE INDEX payments_type_created ON payments (receipt_type, created_at);

-- Phase 1F has readings and statements of its own (34 homeowners); its workbook comes in through Import Excel.
INSERT INTO phases (id, code, name) SELECT '6f1d0000-0000-4000-8000-0000000001f0', '1F', 'Phase 1F' WHERE NOT EXISTS (SELECT 1 FROM phases WHERE code = '1F');
