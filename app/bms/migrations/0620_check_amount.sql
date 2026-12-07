-- One check can pay several receipts (office, 2026-12-07): a ₱7,500 check paid a ₱7,300 water OR and ₱200 of dues on
-- another receipt. Each receipt stays its own payment; check_amount_cents is the amount written on the check, the same
-- on every payment it pays, so the system can tell how much of the check is recorded. 0 = not given (cash, other
-- methods, and every check saved before this).
ALTER TABLE payments ADD COLUMN check_amount_cents BIGINT NOT NULL DEFAULT 0 CHECK (check_amount_cents >= 0);
-- The other receipts paid by the same check are found by its check number.
CREATE INDEX payments_check_no ON payments (reference_no) WHERE method = 'check' AND status = 'posted';
