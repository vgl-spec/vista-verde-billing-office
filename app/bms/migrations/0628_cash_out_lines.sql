-- One voucher can have several lines (Jorell, 2026-12-14: "multiple inputs dapat dito"), each with its own words, fund and
-- amount: one row a line under the same CV number, numbered from 1. The number is still one paper: a second voucher under
-- it would need its line 1 again.
ALTER TABLE cash_outs ADD COLUMN line_no INTEGER NOT NULL DEFAULT 1;
DROP INDEX cash_outs_voucher_no;
CREATE UNIQUE INDEX cash_outs_voucher_line ON cash_outs (voucher_no, line_no) WHERE status = 'posted';
