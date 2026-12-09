-- Money paid out (office request 2026-12-09, Jorell): until now the system knew only money coming in. A cash voucher
-- pays an office expense; a refund gives back money of a receipt (a court or pool booking cancelled, an overpayment).
-- Both are written on the office's Cash Voucher pad, so each carries its CV number. The money comes out of the day's
-- cash drawer or out of a separate petty cash fund: only the drawer's lowers what the drawer should hold.
-- Local only, like the drawer. A refund that changes a homeowner's balance posts a ledger line, and that line is synced.
CREATE TABLE cash_outs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('voucher', 'refund')),
    voucher_no TEXT NOT NULL,
    paid_on TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('drawer', 'petty')),
    -- The fund (and bank account) the money belongs to, as on the daily collections report. A refund takes its receipt's.
    fund TEXT NOT NULL CHECK (fund IN ('water', 'dues', 'misc', 'cash_bond')),
    paid_to TEXT NOT NULL,
    particulars TEXT NOT NULL,
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    -- The receipt a refund gives money back from; a voucher has none.
    payment_id TEXT REFERENCES payments (id),
    -- The line that puts a refunded water or dues payment back on the homeowner's balance (none for fees and vouchers).
    ledger_entry_id TEXT,
    -- The day's drawer the cash came out of (source 'drawer' only).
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

-- One CV number is one paper: a second voucher under the same number is refused (a voided one frees its number).
CREATE UNIQUE INDEX cash_outs_voucher_no ON cash_outs (voucher_no) WHERE status = 'posted';
CREATE INDEX cash_outs_day ON cash_outs (paid_on, status);
CREATE INDEX cash_outs_payment ON cash_outs (payment_id) WHERE payment_id IS NOT NULL;
CREATE INDEX cash_outs_drawer ON cash_outs (drawer_id) WHERE drawer_id IS NOT NULL;
