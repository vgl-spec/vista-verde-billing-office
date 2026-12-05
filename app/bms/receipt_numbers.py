"""Reports > Receipt numbers (office, 2026-12-05): every Official Receipt, Acknowledgement Receipt or Service Invoice of a
date range in number order, the paid, the voided and the spoiled alike, with the numbers that are missing in between.
The office checks that a pad's numbers run 1, 2, 3 with none cut out; until spoiled receipts had a page of their own it
typed them as ₱0.01 payments to keep them in the list.

`in_order` is pure; `load` reads one paper's receipts with two queries."""
import re
from dataclasses import dataclass

from . import statements

PAPERS = {'OR': 'Official Receipt (OR)', 'AR': 'Acknowledgement Receipt (AR)', 'SI': 'Service Invoice (SI)'}
# A jump this large between two numbers is almost always a typing mistake or another pad, not receipts lost.
LARGE_JUMP = 50
# Missing numbers are listed one by one up to here; a larger gap is one row with its count.
MAX_LISTED_GAP = 1000
_NUMBER = re.compile(r'(\d+)(.*)')


@dataclass(frozen=True)
class Entry:
    number: str           # as written, or 'first to last' for missing numbers
    state: str            # 'posted' | 'voided' | 'spoiled' | 'missing'
    day: str = ''
    amount_cents: int | None = None
    who: str = ''
    note: str = ''
    count: int = 1        # how many numbers a 'missing' row stands for


def in_order(used, used_elsewhere):
    """[Entry] in number order with the missing numbers between them.

    `used`: Entries of the range. `used_elsewhere`: the numbers (ints) of this paper used on any other day, so a number
    paid outside the range is not called missing. Numbers that do not start with digits come last, never in a gap."""
    def key(entry):
        match = _NUMBER.fullmatch(entry.number)
        return (0, int(match[1]), match[2]) if match else (1, 0, entry.number)

    ordered = sorted(used, key=key)
    result, previous = [], None
    for entry in ordered:
        match = _NUMBER.fullmatch(entry.number)
        base = int(match[1]) if match else None
        if base is not None and previous is not None and base > previous + 1:
            result.extend(_gap(previous, base, used_elsewhere))
        result.append(entry)
        if base is not None:
            previous = base if previous is None else max(previous, base)
    return result


def _gap(after, before, used_elsewhere):
    size = before - after - 1
    if size > MAX_LISTED_GAP:
        return [Entry(f'{after + 1} to {before - 1}', 'missing', count=size,
                      note='A large jump: check for a typing mistake or another pad.')]
    missing = [number for number in range(after + 1, before) if number not in used_elsewhere]
    rows, start = [], None
    for index, number in enumerate(missing):
        start = number if start is None else start
        if index + 1 == len(missing) or missing[index + 1] != number + 1:
            count = number - start + 1
            label = str(start) if count == 1 else f'{start} to {number}'
            note = 'A large jump: check for a typing mistake or another pad.' if count >= LARGE_JUMP else 'Not recorded: find the receipt.'
            rows.append(Entry(label, 'missing', count=count, note=note))
            start = None
    return rows


def load(c, paper, start, end):
    """[Entry] of one paper between two days, in number order with the missing numbers."""
    payments = c.all("SELECT p.receipt_no, p.paid_on, p.status, p.amount_cents, p.void_reason, "
                     "COALESCE(NULLIF(p.payer_name, ''), a.name) AS who FROM payments p JOIN accounts a ON a.id = p.account_id "
                     'WHERE p.receipt_type = ? AND p.paid_on >= ? AND p.paid_on <= ?', (paper, start, end))
    spoiled = c.all("SELECT receipt_no, spoiled_on, reason FROM spoiled_receipts WHERE receipt_type = ? AND status = 'spoiled' "
                    'AND spoiled_on >= ? AND spoiled_on <= ?', (paper, start, end))
    used = [Entry(r['receipt_no'], r['status'], r['paid_on'], r['amount_cents'], r['who'] or '',
                  (r['void_reason'] or '') if r['status'] == 'voided' else '') for r in payments]
    used += [Entry(r['receipt_no'], 'spoiled', r['spoiled_on'], note=r['reason'] or '') for r in spoiled]
    return in_order(used, _used_on_other_days(c, paper, _gap_numbers(used)))


def _gap_numbers(used):
    """The numbers between the range's receipts that it does not hold (gaps too large to list are left out)."""
    bases = sorted({int(match[1]) for entry in used if (match := _NUMBER.fullmatch(entry.number))})
    return [number for low, high in zip(bases, bases[1:]) if high - low - 1 <= MAX_LISTED_GAP for number in range(low + 1, high)]


def _used_on_other_days(c, paper, numbers):
    """Which of `numbers` this paper used on another day: asked in batches, so only the gaps are read, never every
    receipt ever written."""
    found = set()
    for first in range(0, len(numbers), 500):
        batch = [str(number) for number in numbers[first:first + 500]]
        marks = ', '.join('?' for _ in batch)
        for row in c.all(f'SELECT receipt_no FROM payments WHERE receipt_type = ? AND receipt_no IN ({marks}) '
                         f"UNION SELECT receipt_no FROM spoiled_receipts WHERE receipt_type = ? AND status = 'spoiled' "
                         f'AND receipt_no IN ({marks})', (paper, *batch, paper, *batch)):
            found.add(int(row['receipt_no']))
    return found


def describe_day(entry):
    return statements.long_date(entry.day) if entry.day else ''
