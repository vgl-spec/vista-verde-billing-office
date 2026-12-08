"""The homeowner a workbook receipt most likely belongs to, when its name is not written like the one in the system
(a letter wrong, the spouse or the lot left out). Only a suggestion: a person ticks each one before anything is recorded.

A suggestion needs the name AND the money: a water receipt pays exactly what the homeowner owes in those columns; dues are
suggested only to a homeowner without another dues receipt since the balances were brought in, or with the same name on a
water receipt of that day. Homeowners with several lots share one name, so two that fit equally well mean no suggestion.
"""
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache

from .. import cashier, ledger, statements
from . import cashbook

CLOSE_ENOUGH = 0.80   # below this the names are different people more often than not (read on the 2026 receipts)
SURE = 0.90           # from here on the line is ticked already
CLEARLY_BETTER = 0.06
OTHER_PHASE = 0.97    # a phase mistyped beside a name written out in full
BATCH = 400           # homeowners per query


@dataclass
class Suggestion:
    row: dict
    account: dict
    score: float

    @property
    def is_sure(self):
        return self.score >= SURE


def suggestions(c):
    """[Suggestion], oldest receipt first, for water and dues receipts with a name and no homeowner (recorded under Name to
    follow or not yet). No homeowner is suggested for two receipts of the same kind."""
    rows = c.all("SELECT r.* FROM cashbook_rows r WHERE r.fund IN ('water', 'dues') AND r.payer_name <> '' "
                 f'AND {cashbook.WAITING_SQL} ORDER BY r.paid_on, LENGTH(r.receipt_no), r.receipt_no')
    if not rows:
        return []
    names = _Names(c)
    near = {row['id']: names.near(row) for row in rows}
    taken = _receipts_since_the_balances(c)
    owed = _owed(c, {account['id'] for found in near.values() for _, account in found})
    chosen, water_that_day = {}, defaultdict(list)
    # Two passes: what the first one takes can leave only one lot for a receipt that fitted two.
    for _ in range(2):
        for row in (row for row in rows if row['fund'] == 'water' and row['id'] not in chosen):
            parts = {part: cents for part, cents in json.loads(row['amounts']).items() if cents}
            _choose(chosen, taken, row, [(score, account) for score, account in near[row['id']]
                                         if all(owed[account['id']].get(part) == cents for part, cents in parts.items())])
    for row in rows:
        if row['id'] in chosen and row['fund'] == 'water':
            water_that_day[row['paid_on'], _letters(row['payer_name'])].append(chosen[row['id']])
    dues = [row for row in rows if row['fund'] == 'dues']
    for row in dues:   # the same person at the window, so the name is spelled the same wrong way on both receipts
        same = [found for found in water_that_day[row['paid_on'], _letters(row['payer_name'])] if ('dues', found.account['id']) not in taken]
        if len(same) == 1:
            _take(chosen, taken, row, same[0].score, same[0].account)
    for _ in range(2):
        for row in (row for row in dues if row['id'] not in chosen):
            _choose(chosen, taken, row, near[row['id']])
    return [chosen[row['id']] for row in rows if row['id'] in chosen]


def _choose(chosen, taken, row, fitting):
    free = [(score, account) for score, account in fitting if (row['fund'], account['id']) not in taken]
    if not free:
        return
    best = [(score, account) for score, account in free if score > free[0][0] - CLEARLY_BETTER]
    if len(best) > 1:
        best = [(score, account) for score, account in best if _lot(account['name']) == _lot(row['payer_name'])]
    if len(best) == 1:
        _take(chosen, taken, row, *best[0])


def _take(chosen, taken, row, score, account):
    chosen[row['id']] = Suggestion(row, account, score)
    taken.add((row['fund'], account['id']))


def _receipts_since_the_balances(c):
    """{(fund, homeowner)} of every receipt already known, from the workbook or typed at the cashier."""
    found = {(row['fund'], row['account_id']) for row in c.all('SELECT DISTINCT fund, account_id FROM cashbook_rows WHERE account_id IS NOT NULL')}
    for row in c.all("SELECT DISTINCT p.account_id FROM payments p JOIN ledger_entries l ON l.payment_id = p.id WHERE p.status = 'posted' "
                     "AND p.paid_on >= ? AND l.kind = 'payment' AND l.applies_to = 'dues'", (cashier.BALANCES_FROM,)):
        found.add(('dues', row['account_id']))
    return found


def _owed(c, account_ids):
    """{homeowner: {part of the water bill: centavos}}."""
    period, entries = cashier.statement_period(c), {account_id: [] for account_id in account_ids}
    ids = sorted(account_ids)
    for start in range(0, len(ids), BATCH):
        some = ids[start:start + BATCH]
        for entry in c.all(f"SELECT {statements.LEDGER_COLUMNS}, account_id FROM ledger_entries WHERE account_id IN ({', '.join('?' * len(some))})", some):
            entries[entry['account_id']].append(entry)
    return {account_id: cashier.water_owed(ledger.fifo_open_charges(lines), period) for account_id, lines in entries.items()}


# --- names ------------------------------------------------------------------------------------------------

class _Names:
    """Homeowners by the beginnings of the words of their names, so a receipt is compared with a few and not with all."""

    def __init__(self, c):
        self.by_start, self.codes = defaultdict(list), set()
        for account in c.all('SELECT a.id, a.name, a.account_no, a.address, ph.code FROM accounts a JOIN phases ph ON ph.id = a.phase_id '
                             "WHERE a.is_hidden = 0 AND a.archived_status = '' ORDER BY a.account_no"):
            self.codes.add(account['code'])
            for start in _starts(account['name']):
                self.by_start[start].append(account)

    def near(self, row):
        """[(likeness, homeowner)], the closest name first."""
        code = re.sub(r'^P(?=\d)', '', cashbook.phase_code(row['phase']))
        found = {account['id']: account for start in _starts(row['payer_name']) for account in self.by_start[start]}
        scored = []
        for account in found.values():
            score = likeness(row['payer_name'], account['name'])
            if score >= (CLOSE_ENOUGH if code not in self.codes or account['code'] == code else OTHER_PHASE):
                scored.append((score, account))
        mine = [item for item in scored if item[1]['code'] == code] or scored
        return sorted(mine, key=lambda item: -item[0])


def _plain(name):
    return name.upper().replace('Ñ', 'N')


def _words(name):
    return cashbook.name_key(_plain(name)).split()


def _letters(name):
    return re.sub(r'[^A-Z0-9]', '', _plain(name))


def _starts(name):
    return {word[:3] for word in _words(name) if len(word) >= 3}


def _lot(name):
    """The marks that tell the lots of one owner apart: the A of "CRUZ, ANA - A", the 2 of "# 2", MAIN."""
    return {word for word in _words(name) if re.fullmatch(r'[A-Z]|\d{1,3}|MAIN', word)}


def likeness(a, b):
    """0 to 1: how alike two names are, word by word in any order. The shorter name counts most, because the office leaves
    out the spouse or the middle name; what only the longer one has still lowers it a little."""
    a, b = _words(a), _words(b)
    if not a or not b:
        return 0
    short, long = sorted((a, b), key=lambda words: sum(map(len, words)))
    return 0.75 * _found_in(short, long) + 0.25 * _found_in(long, short)


def _found_in(words, others):
    return sum(len(word) * max(_word_likeness(word, other) for other in others) for word in words) / sum(map(len, words))


@lru_cache(maxsize=50_000)
def _word_likeness(a, b):
    if len(a) == 1 or len(b) == 1:
        return 0.9 if a[0] == b[0] else 0
    return SequenceMatcher(None, a, b).ratio()
