-- The checks in the drawer and the GCash and bank transfers the cashier counted at closing (office, 2026-12-05): a JSON
-- list of {method, amount_cents, bank, bank_account_no, reference_no}, each method compared with the payments of that
-- method recorded that day. '[]' = nothing counted besides cash (every closing saved before this).
ALTER TABLE cash_drawer_closings ADD COLUMN non_cash_counts TEXT NOT NULL DEFAULT '[]';
