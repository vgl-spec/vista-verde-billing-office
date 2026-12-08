-- Fees in the cashier's workbook are on the AR pad, dues on the SI pad. Rationale: see 0621_cashbook_ar.sqlite.sql.
ALTER TABLE cashbook_rows DROP CONSTRAINT IF EXISTS cashbook_rows_receipt_type_check;
ALTER TABLE cashbook_rows ADD CONSTRAINT cashbook_rows_receipt_type_check CHECK (receipt_type IN ('OR', 'SI', 'AR'));
UPDATE cashbook_rows SET receipt_type = 'AR' WHERE receipt_type = 'SI' AND fund = 'misc';
