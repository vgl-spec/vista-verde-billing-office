-- Old vouchers typed in late (Lucille, 2026-12-14): CV 1972 of December 3 was refused because that day had no drawer, and a
-- day already closed was refused too. Their cash came out of an earlier day that nobody counts again: source 'earlier',
-- which has no drawer, so no opening, closing or deposit changes.
--
-- SQLite cannot change a CHECK, so the rows move to a new table. The old one stays, unused, as cash_outs_0622:
-- nothing of the office's is removed by an update. PostgreSQL: 0627_cash_out_earlier.postgres.sql.
DROP INDEX cash_outs_voucher_no;
DROP INDEX cash_outs_day;
DROP INDEX cash_outs_payment;
DROP INDEX cash_outs_drawer;
ALTER TABLE cash_outs RENAME TO cash_outs_0622;
CREATE TABLE cash_outs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('voucher', 'refund')),
    voucher_no TEXT NOT NULL,
    paid_on TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('drawer', 'petty', 'earlier')),
    fund TEXT NOT NULL CHECK (fund IN ('water', 'dues', 'misc', 'cash_bond')),
    paid_to TEXT NOT NULL,
    particulars TEXT NOT NULL,
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    payment_id TEXT REFERENCES payments (id),
    ledger_entry_id TEXT,
    drawer_id TEXT REFERENCES cash_drawers (id),
    status TEXT NOT NULL DEFAULT 'posted' CHECK (status IN ('posted', 'voided')),
    created_by TEXT NOT NULL REFERENCES users (id),
    created_at TEXT NOT NULL,
    void_reason TEXT,
    voided_by TEXT,
    voided_at TEXT,
    CHECK ((kind = 'refund') = (payment_id IS NOT NULL)),
    CHECK ((source = 'drawer') = (drawer_id IS NOT NULL))
);
INSERT INTO cash_outs (id, kind, voucher_no, paid_on, source, fund, paid_to, particulars, amount_cents, payment_id, ledger_entry_id,
                       drawer_id, status, created_by, created_at, void_reason, voided_by, voided_at)
SELECT id, kind, voucher_no, paid_on, source, fund, paid_to, particulars, amount_cents, payment_id, ledger_entry_id,
       drawer_id, status, created_by, created_at, void_reason, voided_by, voided_at FROM cash_outs_0622;
CREATE UNIQUE INDEX cash_outs_voucher_no ON cash_outs (voucher_no) WHERE status = 'posted';
CREATE INDEX cash_outs_day ON cash_outs (paid_on, status);
CREATE INDEX cash_outs_payment ON cash_outs (payment_id) WHERE payment_id IS NOT NULL;
CREATE INDEX cash_outs_drawer ON cash_outs (drawer_id) WHERE drawer_id IS NOT NULL;
