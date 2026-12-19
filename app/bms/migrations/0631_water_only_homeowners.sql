-- A homeowner with a water bill but no monthly dues: the club houses, the association's own offices, the guard house and
-- the chapel (Phase 1D, 2026-12-19: their statements in Excel carry no dues, the system charged them every month).
-- The opposite of has_water = 0 (monthly dues only, 0626); a homeowner is never both.
ALTER TABLE accounts ADD COLUMN has_dues INTEGER NOT NULL DEFAULT 1;
