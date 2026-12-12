-- A homeowner who pays the association only monthly dues, in a phase whose other homeowners get HOA water (office,
-- 2026-12-12: "may homeowner na wala talagang water, only monthly dues"). Like every homeowner of Phase 2A
-- (phases.dues_only), they are never asked for a reading, never get a water bill or a notice, and are never charged
-- dues: paying them is optional, and a year paid January to December earns the gate sticker.
ALTER TABLE accounts ADD COLUMN has_water INTEGER NOT NULL DEFAULT 1;
