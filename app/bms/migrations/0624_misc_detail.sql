-- What a miscellaneous receipt was for, beyond its kind (Jorell, 2026-12-11): the penalty's name ("Water tampering"),
-- which permit, which rental. Kept apart from the memo so the Penalties report can sort by it. '' = not given, and every
-- line saved before this (their words are still in the memo).
ALTER TABLE ledger_entries ADD COLUMN detail TEXT NOT NULL DEFAULT '';
