-- A homeowner whose type (residential or commercial) is not certain gets no water bill until a person confirms it.
-- accounts.type_check: '' = confirmed; otherwise why it needs checking, in plain words.
ALTER TABLE accounts ADD COLUMN type_check TEXT NOT NULL DEFAULT '';
CREATE INDEX accounts_type_check ON accounts (phase_id) WHERE type_check <> '';

-- What the workbook itself proves about the type, kept apart from what somebody chose for a whole code.
ALTER TABLE import_rows ADD COLUMN charged_type TEXT NOT NULL DEFAULT '';
ALTER TABLE import_rows ADD COLUMN proven_type TEXT NOT NULL DEFAULT '';
ALTER TABLE import_rows ADD COLUMN type_check TEXT NOT NULL DEFAULT '';
ALTER TABLE import_rows ADD COLUMN type_chosen INTEGER NOT NULL DEFAULT 0;

-- Homeowners imported before this version whose workbook row had no R / COMM got a guessed type: have them checked.
UPDATE accounts SET type_check = 'The workbook gives no type'
 WHERE id IN (SELECT account_id FROM import_rows WHERE account_id IS NOT NULL AND skip_account = 0
              AND type_code NOT IN ('R', 'COMM', 'C', 'RESIDENTIAL', 'COMMERCIAL'));
