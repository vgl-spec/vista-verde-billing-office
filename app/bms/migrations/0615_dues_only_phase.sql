-- A phase whose homeowners pay the association only monthly dues: their water does not come from the HOA (Phase 2A, Jorell
-- 2026-12-03, "Need ng name dun. Kc kaninong monthly dues un"). Its homeowners are listed and pay on the Monthly dues tab, but
-- they are never asked for a reading, never get a water bill and are left out of every water count, sheet and workbook.
ALTER TABLE phases ADD COLUMN dues_only INTEGER NOT NULL DEFAULT 0;

INSERT INTO phases (id, code, name, dues_only)
SELECT '6f1d0000-0000-4000-8000-0000000002a0', '2A', 'Phase 2A', 1
WHERE NOT EXISTS (SELECT 1 FROM phases WHERE code = '2A');
