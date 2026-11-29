-- All phases of the village (1D came with 0001). The ids are fixed so every node agrees on them.
INSERT INTO phases (id, code, name) SELECT '6f1d0000-0000-4000-8000-0000000001a0', '1A', 'Phase 1A' WHERE NOT EXISTS (SELECT 1 FROM phases WHERE code = '1A');
INSERT INTO phases (id, code, name) SELECT '6f1d0000-0000-4000-8000-0000000001b0', '1B', 'Phase 1B' WHERE NOT EXISTS (SELECT 1 FROM phases WHERE code = '1B');
INSERT INTO phases (id, code, name) SELECT '6f1d0000-0000-4000-8000-0000000001c0', '1C', 'Phase 1C' WHERE NOT EXISTS (SELECT 1 FROM phases WHERE code = '1C');
INSERT INTO phases (id, code, name) SELECT '6f1d0000-0000-4000-8000-0000000001e0', '1E', 'Phase 1E' WHERE NOT EXISTS (SELECT 1 FROM phases WHERE code = '1E');
INSERT INTO phases (id, code, name) SELECT '6f1d0000-0000-4000-8000-000000000160', '1G', 'Phase 1G' WHERE NOT EXISTS (SELECT 1 FROM phases WHERE code = '1G');
INSERT INTO phases (id, code, name) SELECT '6f1d0000-0000-4000-8000-000000000200', '2', 'Phase 2' WHERE NOT EXISTS (SELECT 1 FROM phases WHERE code = '2');
INSERT INTO phases (id, code, name) SELECT '6f1d0000-0000-4000-8000-000000000300', '3', 'Phase 3' WHERE NOT EXISTS (SELECT 1 FROM phases WHERE code = '3');

-- Which phase an Excel upload is for; every import before this one was Phase 1D.
ALTER TABLE import_batches ADD COLUMN phase TEXT NOT NULL DEFAULT '1D';

-- Activity log: why it was done, which record in words (kept as it read at the time), whose account it
-- concerns, and, on an undo entry, the entry it undid. An entry can be undone once.
ALTER TABLE audit_log ADD COLUMN reason TEXT NOT NULL DEFAULT '';
ALTER TABLE audit_log ADD COLUMN record TEXT NOT NULL DEFAULT '';
ALTER TABLE audit_log ADD COLUMN account_id TEXT;
ALTER TABLE audit_log ADD COLUMN reverts_id TEXT;
CREATE UNIQUE INDEX audit_log_reverts ON audit_log (reverts_id) WHERE reverts_id IS NOT NULL;
CREATE INDEX audit_log_account ON audit_log (account_id, at);
