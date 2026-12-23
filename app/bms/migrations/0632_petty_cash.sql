-- Petty cash as a fund (Lucille's recording and the owner, 2026-12-22): about P20,000 of cash in one person's hands, paid out
-- under PCV numbers of its own. When it runs low a replenishment report lists what was spent, a check is made for that total
-- (one CV), and the fund is whole again. The fund's amount is the setting `petty_cash` (bms.petty_cash).
CREATE TABLE petty_replenishments (
    id TEXT PRIMARY KEY,
    report_no INTEGER NOT NULL UNIQUE,
    made_on TEXT NOT NULL,
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    -- The size of the fund when the report was made, printed on it: the fund can be changed later.
    fund_cents BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'requested' CHECK (status IN ('requested', 'filled', 'cancelled')),
    created_by TEXT NOT NULL REFERENCES users (id),
    created_at TEXT NOT NULL,
    refilled_on TEXT,
    cancel_reason TEXT,
    cancelled_by TEXT,
    cancelled_at TEXT
);

-- The check a cash/check voucher was paid with, '' when it was cash or the check is not made yet.
ALTER TABLE cash_outs ADD COLUMN check_no TEXT NOT NULL DEFAULT '';
-- On a petty cash row: the report that asks for its money back. On a cash/check row: the report whose refill it paid.
ALTER TABLE cash_outs ADD COLUMN replenishment_id TEXT REFERENCES petty_replenishments (id);
CREATE INDEX cash_outs_replenishment ON cash_outs (replenishment_id) WHERE replenishment_id IS NOT NULL;
CREATE INDEX cash_outs_petty_open ON cash_outs (paid_on) WHERE source = 'petty' AND status = 'posted' AND replenishment_id IS NULL;

-- PCV 12 and CV 12 are two papers: a number is unique within its own series.
DROP INDEX cash_outs_voucher_line;
CREATE UNIQUE INDEX cash_outs_voucher_line ON cash_outs (source, voucher_no, line_no) WHERE status = 'posted';
