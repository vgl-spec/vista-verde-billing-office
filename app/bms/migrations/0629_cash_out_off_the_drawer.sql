-- Vouchers and refunds are the accounting's record and never move the cashier's drawer (Jorell, 2026-12-14): every closing
-- tallied without them, and the one day they were counted (39,361.35 on December 14) read as "Over". Those saved as
-- "today's cash drawer" join the rest. Nothing is lost: their drawer was always the one of `paid_on`.
UPDATE cash_outs SET source = 'earlier', drawer_id = NULL WHERE source = 'drawer';
