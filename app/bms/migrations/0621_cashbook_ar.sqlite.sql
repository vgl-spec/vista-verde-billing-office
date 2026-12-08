-- Fees in the cashier's workbook are written on the Acknowledgement Receipt pad and dues on the Service Invoice pad
-- (office, 2026-12-08); every M sheet receipt was kept as SI. Payments already recorded from such a row are put right at
-- the next start (importer/cashbook.py, fees_to_ar).
--
-- SQLite cannot change a CHECK, so the rows move to a new table. The old one stays, unused, as cashbook_rows_0620:
-- nothing of the office's is removed by an update. PostgreSQL: 0621_cashbook_ar.postgres.sql.
ALTER TABLE cashbook_rows RENAME TO cashbook_rows_0620;
CREATE TABLE cashbook_rows (
    id TEXT PRIMARY KEY,
    receipt_type TEXT NOT NULL CHECK (receipt_type IN ('OR', 'SI', 'AR')),
    receipt_no TEXT NOT NULL,
    paid_on TEXT NOT NULL,
    fund TEXT NOT NULL CHECK (fund IN ('water', 'dues', 'misc')),
    source TEXT NOT NULL,
    payer_name TEXT NOT NULL DEFAULT '',
    phase TEXT NOT NULL DEFAULT '',
    particulars TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL,
    amount_cents BIGINT NOT NULL,
    amounts TEXT NOT NULL,
    problem TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    account_id TEXT REFERENCES accounts (id),
    is_picked INTEGER NOT NULL DEFAULT 0,
    is_left_out INTEGER NOT NULL DEFAULT 0,
    payment_id TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL,
    uploaded_at TEXT NOT NULL,
    twin_id TEXT NOT NULL DEFAULT '',
    is_not_twin INTEGER NOT NULL DEFAULT 0,
    UNIQUE (receipt_type, receipt_no)
);
INSERT INTO cashbook_rows (id, receipt_type, receipt_no, paid_on, fund, source, payer_name, phase, particulars, method, amount_cents,
                           amounts, problem, note, account_id, is_picked, is_left_out, payment_id, filename, uploaded_at, twin_id, is_not_twin)
SELECT id, CASE WHEN receipt_type = 'SI' AND fund = 'misc' THEN 'AR' ELSE receipt_type END, receipt_no, paid_on, fund, source, payer_name, phase,
       particulars, method, amount_cents, amounts, problem, note, account_id, is_picked, is_left_out, payment_id, filename, uploaded_at,
       twin_id, is_not_twin FROM cashbook_rows_0620;
