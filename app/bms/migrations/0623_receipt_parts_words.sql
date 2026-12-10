-- One receipt for several kinds is typed at the cashier as 687-A, 687-B, 687-C (office, 2026-12-10), never 687 then 687A:
-- the Excel receipts already uploaded keep the advice they were given at upload, so it is reworded here.
-- importer/cashbook.RECORDED_SQL then finds such a receipt recorded by its parts.
UPDATE cashbook_rows
SET problem = REPLACE(problem,
                      'Record each kind by itself: the first with this number, the next with a letter after it (1394, 1394A).',
                      'Type each kind at the cashier by itself, with -A, -B, -C after the receipt number (AR 687-A, AR 687-B, AR 687-C). '
                      || 'This line then leaves the list by itself.')
WHERE problem LIKE '%with a letter after it (1394, 1394A).';
