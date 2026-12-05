-- How a payment came in, beyond the method (office, 2026-12-05): a check is traced to the bank by its bank, account
-- number and check number; a GCash or bank transfer by its reference. The cashier's remarks are kept on the payment
-- too, so the collections report can show them. '' = not given (cash, and every payment saved before this).
ALTER TABLE payments ADD COLUMN bank TEXT NOT NULL DEFAULT '';
ALTER TABLE payments ADD COLUMN bank_account_no TEXT NOT NULL DEFAULT '';
-- The check number, or the GCash / bank transfer reference number.
ALTER TABLE payments ADD COLUMN reference_no TEXT NOT NULL DEFAULT '';
-- The date written on the check (YYYY-MM-DD), when the cashier typed one: a post-dated check is not money yet.
ALTER TABLE payments ADD COLUMN check_date TEXT NOT NULL DEFAULT '';
ALTER TABLE payments ADD COLUMN remarks TEXT NOT NULL DEFAULT '';
-- The report by method reads one date range per method.
CREATE INDEX payments_method_day ON payments (method, paid_on) WHERE status = 'posted';
