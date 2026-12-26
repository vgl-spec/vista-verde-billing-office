-- The part of a phase a homeowner belongs to for the maintenance staff (Gemma, 2026-12-26). The office divides each phase as
-- it likes: names, colours and order are in the setting phase_areas:<phase id> (areas.py), this column holds the area's id.
-- Phase 1D starts from the N / S column of the Excel workbook, which `route` keeps as it was read.
ALTER TABLE accounts ADD COLUMN area TEXT NOT NULL DEFAULT '';
UPDATE accounts SET area = route WHERE route <> '';
