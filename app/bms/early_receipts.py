"""Receipts given before the November statements that the system used for the wrong lines (office, 2026-12-17).

The November statements were printed on November 20 to 22 (cashier.BALANCES_FROM). A receipt given before that and recorded
afterwards went to the oldest line the statement still asked for, whatever it says it paid:

- "SEP 12 - OCT 11" paid the system loss of June, though the statement, printed after the receipt, still asks for that loss:
  the homeowner is asked too little (Found.kind OWED_AGAIN).
- "OCT 12 - NOV 11" was taken as a bill Excel had settled, though it is the very bill of the November statement: the
  homeowner is asked for it again (Found.kind PAID_AHEAD).

The receipt's own words decide, so one with no words is never listed, and an administrator ticks each one
(routes/november_receipts.py). September dues that paid the October dues are the same mistake on a bill the system made:
september_dues.py.
"""
import re
from collections import defaultdict
from dataclasses import dataclass

from . import UserError, audit, cashier, ledger, statements
from .importer.cashbook import last_month_named

NOVEMBER = cashier.EXCEL_STATEMENT_PERIOD   # the water read in November and the dues of October
ACTION = 'payment.early_receipt'
OWED_AGAIN, PAID_AHEAD = 'owed_again', 'paid_ahead'
NOT_REVERSED = 'NOT EXISTS (SELECT 1 FROM ledger_entries x WHERE x.reverses_id = {0}.id)'
_MONTHS = {name: number for number, name in enumerate(('JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC'), 1)}
_MONTH = re.compile(r'\b(' + '|'.join(_MONTHS) + r')[A-Z]*')
_EXCEL_DATE = re.compile(r'^(\d{4}-\d{2})-\d{2}\b')          # "AUG 2026" typed in a cell Excel turned into a date
_WATER_BILL = re.compile(r'^(WATER BILL|PREV)')              # a whole month's bill; anything else is a balance, loss or fee
_NAMES_A_BALANCE = re.compile(r'LOSS|BAL|PENAL|RECON')


@dataclass(frozen=True)
class Line:
    charge_id: str
    words: str
    cents: int       # how much of it goes back to owed (OWED_AGAIN) or is paid (PAID_AHEAD)


@dataclass(frozen=True)
class Found:
    kind: str
    payment_id: str
    account_id: str
    account_no: str
    name: str
    phase_id: str
    receipt: str
    paid_on: str
    says: str
    purpose: str     # 'bill' or 'dues'
    lines: tuple
    settled_id: str  # PAID_AHEAD: the "settled in Excel" charge the receipt pays now
    is_billed: bool  # a statement after November's is already issued: it would not show the change

    @property
    def cents(self):
        return sum(line.cents for line in self.lines)


def water_months(says):
    """The bills a water receipt names, by the month each period ends: "AUG 12 - SEP 11/ SEP 12 - OCT 11" -> September and
    October. A month without a year is the latest one up to November 2026, when these receipts were given."""
    found = set()
    for period in says.upper().split('/'):
        names = _MONTH.findall(period)
        if names:
            number = _MONTHS[names[-1]]
            found.add(f'{int(NOVEMBER[:4]) - (number > int(NOVEMBER[5:])):04d}-{number:02d}')
    return found


def last_dues_month(says):
    as_date = _EXCEL_DATE.match(says)
    return as_date.group(1) if as_date else last_month_named(says)


def readable(says):
    as_date = _EXCEL_DATE.match(says)
    return statements.month_label(as_date.group(1)) if as_date else says


def find(c):
    """Every receipt still to be put right, by account number. Five queries, however many there are."""
    rows = c.all(
        'SELECT p.id, p.account_id, p.receipt_type, p.receipt_no, p.paid_on, r.particulars, a.account_no, a.name, a.phase_id, '
        'l.applies_to, -l.amount_cents AS paid_cents, ch.id AS charge_id, ch.payment_id AS charge_made_by, ch.memo, ch.period, ch.kind '
        'FROM payments p JOIN cashbook_rows r ON r.payment_id = p.id JOIN accounts a ON a.id = p.account_id '
        "JOIN ledger_entries l ON l.payment_id = p.id AND l.kind = 'payment' AND l.applies_to IN ('bill', 'dues') "
        "JOIN ledger_entries ch ON ch.id = l.pays_id AND ch.kind = 'opening' "
        "WHERE p.status = 'posted' AND p.paid_on < ? AND a.is_hidden = 0 AND a.archived_status = '' "
        f"AND {NOT_REVERSED.format('ch')} AND {NOT_REVERSED.format('l')} ORDER BY a.account_no, p.receipt_no, ch.id",
        (cashier.BALANCES_FROM,))
    if not rows:
        return []
    ids = tuple({row['account_id'] for row in rows})
    marks = ', '.join('?' for _ in ids)
    by_hand = _corrected_by_hand(c, ids, marks)
    november = {(row['account_id'], 'dues' if row['kind'] == 'dues' else 'bill'): row for row in c.all(
        f"SELECT id, account_id, kind, amount_cents FROM ledger_entries ch WHERE account_id IN ({marks}) AND kind IN ('water', 'dues') "
        f"AND period = ? AND bill_id IS NOT NULL AND {NOT_REVERSED.format('ch')}", ids + (NOVEMBER,))}
    paid_on_charge = {row['pays_id']: row['cents'] for row in c.all(
        f"SELECT l.pays_id, -SUM(l.amount_cents) AS cents FROM ledger_entries l WHERE l.account_id IN ({marks}) AND l.kind = 'payment' "
        f"AND l.pays_id IS NOT NULL AND {NOT_REVERSED.format('l')} GROUP BY l.pays_id", ids)}
    billed = {row['account_id'] for row in c.all(
        f"SELECT DISTINCT account_id FROM bills WHERE account_id IN ({marks}) AND period > ? AND status = 'issued'", ids + (NOVEMBER,))}
    rate = cashier.dues_rate(c)
    receipts = defaultdict(list)
    for row in rows:
        receipts[(row['id'], row['applies_to'])].append(row)
    found = []
    for (_, purpose), paid in receipts.items():
        row, says = paid[0], (paid[0]['particulars'] or '').strip()
        from_excel = [line for line in paid if line['charge_made_by'] is None and statements.EXCEL_TRACE.search(line['memo'] or '')]
        settled = [line for line in paid if line['charge_made_by'] == row['id']]
        kind, settled_id = OWED_AGAIN, ''
        lines = () if (row['account_id'], purpose) in by_hand else _not_named(from_excel, says, purpose, rate)
        charge = november.get((row['account_id'], purpose))
        if not lines and len(settled) == 1 and charge and _names_november(says, purpose):
            open_cents = charge['amount_cents'] - paid_on_charge.get(charge['id'], 0)
            cents = min(open_cents, settled[0]['paid_cents'])
            if cents > 0:
                kind, settled_id = PAID_AHEAD, settled[0]['charge_id']
                lines = (Line(charge['id'], 'November water bill' if purpose == 'bill' else 'October dues', cents),)
        if lines:
            found.append(Found(kind, row['id'], row['account_id'], row['account_no'], row['name'], row['phase_id'],
                               f"{row['receipt_type']} {row['receipt_no']}", row['paid_on'], says, purpose, lines, settled_id,
                               row['account_id'] in billed))
    return found


def _corrected_by_hand(c, ids, marks):
    """{(homeowner, purpose)} where somebody already typed an old balance back, or charged dues of September or before:
    owing the statement's line again would ask for it twice."""
    return {(row['account_id'], 'dues' if row['kind'] == 'dues' or row['applies_to'] == 'dues' else 'bill') for row in c.all(
        f"SELECT account_id, kind, applies_to, memo FROM ledger_entries e WHERE account_id IN ({marks}) AND {NOT_REVERSED.format('e')} "
        "AND ((kind = 'opening' AND payment_id IS NULL) OR (kind = 'dues' AND period < ?))", ids + (NOVEMBER,))
        if row['kind'] == 'dues' or not statements.EXCEL_TRACE.search(row['memo'] or '')}


def _not_named(lines, says, purpose, rate):
    """The lines of the November statement this receipt paid though its words name something else."""
    if purpose == 'dues':
        last = last_dues_month(says)
        september = statements.add_months(NOVEMBER, -2)
        months = 0
        while last and statements.add_months(last, months) < september:
            months += 1
        return _dues_left(lines, months * rate)
    named = water_months(says)
    if not named:
        return ()
    has_balance = bool(_NAMES_A_BALANCE.search(says.upper()))
    return tuple(_line(row, row['paid_cents']) for row in lines
                 if (ledger.charge_period(row) not in named if _WATER_BILL.match((row['memo'] or '').upper()) else not has_balance))


def _dues_left(lines, cents):
    """The dues balance is one amount up to September, so the months after the receipt's last one are its newest part."""
    left = []
    for row in reversed(lines):
        take = min(cents, row['paid_cents'])
        if take > 0:
            left.append(_line(row, take))
            cents -= take
    return tuple(left)


def _line(row, cents):
    return Line(row['charge_id'], statements.EXCEL_TRACE.sub('', row['memo'] or ''), cents)


def _names_november(says, purpose):
    if purpose == 'bill':
        return NOVEMBER in water_months(says)
    return last_dues_month(says) == statements.dues_month(NOVEMBER)


def put_right(c, user, found, reason):
    """Only charges move. The receipt, its payment lines and the cash stay as they are (day totals sum them)."""
    if found.is_billed:
        raise UserError(f'{found.account_no} already has an issued statement after November. Cancel it first.')
    before = _open(c, found.account_id)
    if found.kind == OWED_AGAIN:
        settled_id, is_paid = _owe_again(c, user, found), True
        after = _open(c, found.account_id)
    else:
        settled_id = _pay_november(c, user, found)
        after = _open(c, found.account_id)
        november_id = found.lines[0].charge_id
        is_paid = before.get(november_id, 0) - after.get(november_id, 0) == found.cents
    if settled_id in after or not is_paid:
        raise UserError(f'{found.account_no}: another balance on this homeowner would take the money first. Put it right by hand.')
    audit.log(c, user, ACTION, 'payment', found.payment_id, None,
              {'change': found.kind, 'cents': found.cents, 'lines': [line.words for line in found.lines]}, reason=reason)


def _open(c, account_id):
    return {charge.entry_id: charge.open_cents for charge in ledger.fifo_open_charges(cashier.account_entries(c, account_id)).open_charges}


def _owe_again(c, user, found):
    """The id of the charge the receipt pays instead."""
    entries = cashier.account_entries(c, found.account_id)
    charges = {entry['id']: entry for entry in entries}
    oldest = min(ledger.charge_period(e) for e in entries if e['amount_cents'] > 0 and e['kind'] != 'reversal')
    words = f'paid with {found.receipt}, {cashier.OFF_STATEMENT}'
    for line in found.lines:
        charge = charges[line.charge_id]
        ledger.reverse(c, charge['id'], f'Owed again: {words}', user)
        ledger.post(c, found.account_id, charge['kind'], charge['amount_cents'], period=charge['period'], memo=charge['memo'], user=user,
                    posted_on=charge['posted_on'], applies_to=charge['applies_to'])
    # Older than every other line, so the receipt's freed money pays it before anything the statement asks for.
    return ledger.post(c, found.account_id, 'opening', found.cents, period=statements.add_months(oldest, -1), user=user,
                       payment_id=found.payment_id, posted_on=found.paid_on, applies_to=found.purpose,
                       memo=f'{cashier.SETTLED_IN_EXCEL if found.purpose == "bill" else cashier.DUES_SETTLED_IN_EXCEL}: {words}')


def _pay_november(c, user, found):
    """The id of what is left of the receipt's "settled in Excel" charge, None when nothing is."""
    settled = c.one('SELECT * FROM ledger_entries WHERE id = ?', (found.settled_id,))
    ledger.reverse(c, settled['id'], f'{found.receipt} {cashier.PAID_NOVEMBER}', user)
    rest = settled['amount_cents'] - found.cents
    if rest <= 0:
        return None
    # The receipt also paid the bill before it, which Excel had settled.
    return ledger.post(c, found.account_id, 'opening', rest, period=settled['period'], memo=settled['memo'], user=user,
                       payment_id=found.payment_id, posted_on=settled['posted_on'], applies_to=found.purpose)
