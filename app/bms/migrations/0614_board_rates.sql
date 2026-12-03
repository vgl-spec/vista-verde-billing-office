-- The rates the board approved and the office's workbooks have charged since September 2026 (owner, 2026-12-03):
-- residential 61-70 m3 at P95 and 71 m3 and above at P100, where NEW BRACKETING RATE SEPT 2026.xlsx (the seeded version) says
-- P100 and P105. Same start as the seeded version and created later, so it replaces it for every month; a version the office
-- saves afterwards still wins (the newest counts). Issued bills keep their amounts; drafts are worked out again at start-up.
INSERT INTO rate_plans (id, label, config, effective_from, created_at, note)
SELECT '6f1d0000-0000-4000-8000-0000000000a2', 'Board-approved rates (61-70 m3 P95, 71+ P100)',
       '{"commercial": {"minimums": ["400", "800"], "steps": ["90", "95", "100", "105", "110", "115", "120"]}, "residential": {"minimums": ["300", "600"], "steps": ["70", "75", "80", "85", "90", "95", "100"]}}',
       '2026-09-01', '2026-12-03T00:00:00.000000Z',
       'Added by the December 3 update: the rates the board approved and the office workbooks use.'
WHERE NOT EXISTS (SELECT 1 FROM rate_plans WHERE id = '6f1d0000-0000-4000-8000-0000000000a2');
