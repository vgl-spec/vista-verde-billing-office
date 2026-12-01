-- Archived homeowners (owner, 2026-12-01): out of every list, records kept. The value is the status the homeowner had, so it
-- can be brought back as it was; '' means not archived. A homeowner deleted from the archive is also hidden (is_hidden = 1).
ALTER TABLE accounts ADD COLUMN archived_status TEXT NOT NULL DEFAULT '';
CREATE INDEX accounts_archived ON accounts (name) WHERE archived_status <> '';
