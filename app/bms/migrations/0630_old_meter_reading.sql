-- A meter replaced in the middle of a month: the water of the meter(s) taken off that month (Jorell, 2026-12-17). The office
-- bills both meters ("OLD METER 22 CUM, NEW METER 25 CUM, TOTAL 47 CUM"); before this the system billed only the new one.
-- previous/present stay the meter now on the house, so next month starts from it. old_meter_used = m³ of every meter taken
-- off that month ('' = none), what all totals add; old_meters = JSON list of them [{"meter_no", "previous", "present"}] for the
-- statement ('' = none). A second meter can come off in the same month, so it is a list.
ALTER TABLE readings ADD COLUMN old_meter_used TEXT NOT NULL DEFAULT '';
ALTER TABLE readings ADD COLUMN old_meters TEXT NOT NULL DEFAULT '';
