-- Monthly dues paid before the system, in the Excel days (office visit, 2026-12-05): homeowners who paid a year ahead were
-- charged the month again on their statements. The billing month (as the ledger names it: November collects October's dues)
-- whose dues were the last paid that way, '' when none, and where it was read from. Set by a person (prepaid.py).
ALTER TABLE accounts ADD COLUMN dues_prepaid_through TEXT NOT NULL DEFAULT '';
ALTER TABLE accounts ADD COLUMN dues_prepaid_note TEXT NOT NULL DEFAULT '';
CREATE INDEX accounts_dues_prepaid ON accounts (dues_prepaid_through) WHERE dues_prepaid_through <> '';
