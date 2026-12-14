-- Cash of an earlier day as a source of a voucher or refund. Rationale: see 0627_cash_out_earlier.sqlite.sql.
ALTER TABLE cash_outs DROP CONSTRAINT IF EXISTS cash_outs_source_check;
ALTER TABLE cash_outs ADD CONSTRAINT cash_outs_source_check CHECK (source IN ('drawer', 'petty', 'earlier'));
