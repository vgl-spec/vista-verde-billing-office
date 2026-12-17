"""November receipts for September dues that the system put on the October dues (office, 2026-12-17).

Excel had already counted the receipts given before cashier.BALANCES_FROM. The ones for "SEP 2026 MD" that were recorded
after the November statements were issued paid those statements' dues (October) all the same, so October reads as paid and
the homeowner is asked ₱100 too little. The start-up repair (cashbook.settle_excel_days) never saw them: it only moves
charges a receipt made itself. What a homeowner paid afterwards decides what is wrong, so a person ticks each one.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass

from . import UserError, audit, cashier, ledger, statements
from .importer.cashbook import last_month_named

OCTOBER_BILLED = cashier.EXCEL_STATEMENT_PERIOD   # the November statement collects the dues of October
ACTION = 'payment.september_dues'
NOT_REVERSED = 'NOT EXISTS (SELECT 1 FROM ledger_entries x WHERE x.reverses_id = {0}.id)'


@dataclass(frozen=True)
class Later:
    """A receipt given after the Excel days that was moved one month on, because October already read as paid."""
    payment_id: str
    receipt: str
    paid_on: str
    says: str        # what the cashier workbook says it paid, '' when it was typed at the cashier
    charge_id: str
    period: str      # the billing month it was put on
    is_with_november: bool   # the November water bill was paid the same day, so it is that statement's dues


@dataclass(frozen=True)
class Found:
    payment_id: str
    account_id: str
    account_no: str
    name: str
    phase_id: str
    receipt: str
    paid_on: str
    says: str
    charge_id: str   # the October dues it paid
    cents: int
    later: Later | None
    is_billed: bool  # a statement after November's is already issued: it would not show the change
    is_one_of_two: bool   # another receipt of these days names the same month: one of them may be for another month


def find(c):
    """Every receipt still to be put right, by account number. Five queries, however many there are."""
    rows = c.all(
        'SELECT p.id, p.account_id, p.receipt_type, p.receipt_no, p.paid_on, r.particulars, a.account_no, a.name, a.phase_id, '
        'ch.id AS charge_id, ch.amount_cents '
        'FROM payments p JOIN cashbook_rows r ON r.payment_id = p.id JOIN accounts a ON a.id = p.account_id '
        "JOIN ledger_entries l ON l.payment_id = p.id AND l.kind = 'payment' AND l.applies_to = 'dues' "
        "JOIN ledger_entries ch ON ch.id = l.pays_id AND ch.kind = 'dues' AND ch.period = ? AND ch.bill_id IS NOT NULL "
        "AND ch.amount_cents = -l.amount_cents "
        "WHERE p.status = 'posted' AND p.paid_on < ? AND a.is_hidden = 0 AND a.archived_status = '' "
        f"AND {NOT_REVERSED.format('ch')} AND {NOT_REVERSED.format('l')} ORDER BY a.account_no, p.receipt_no",
        (OCTOBER_BILLED, cashier.BALANCES_FROM))
    october = statements.dues_month(OCTOBER_BILLED)
    rows = [row for row in rows if '' < last_month_named(row['particulars']) < october]
    if not rows:
        return []
    ids = tuple({row['account_id'] for row in rows})
    marks = ', '.join('?' for _ in ids)
    charged = defaultdict(list)
    for charge in c.all(
            'SELECT d.id, d.account_id, d.period, d.payment_id, p.paid_on, p.receipt_type, p.receipt_no, r.particulars '
            'FROM ledger_entries d LEFT JOIN payments p ON p.id = d.payment_id LEFT JOIN cashbook_rows r ON r.payment_id = p.id '
            f"WHERE d.account_id IN ({marks}) AND d.kind = 'dues' AND d.bill_id IS NULL AND {NOT_REVERSED.format('d')} "
            'ORDER BY d.period', ids):
        charged[charge['account_id']].append(charge)
    billed = {row['account_id'] for row in c.all(
        f"SELECT DISTINCT account_id FROM bills WHERE account_id IN ({marks}) AND period > ? AND status = 'issued'", ids + (OCTOBER_BILLED,))}
    water_days = {(row['account_id'], row['paid_on']) for row in c.all(
        'SELECT l.account_id, p.paid_on FROM ledger_entries l JOIN payments p ON p.id = l.payment_id JOIN ledger_entries ch ON ch.id = l.pays_id '
        f"WHERE l.account_id IN ({marks}) AND l.kind = 'payment' AND p.status = 'posted' AND ch.kind = 'water' AND ch.period = ?",
        ids + (OCTOBER_BILLED,))}
    same_month = Counter((row['account_id'], last_month_named(row['particulars'])) for row in c.all(
        'SELECT p.account_id, r.particulars FROM payments p JOIN cashbook_rows r ON r.payment_id = p.id '
        f"WHERE p.account_id IN ({marks}) AND p.status = 'posted' AND r.fund = 'dues' AND p.paid_on < ?", ids + (cashier.BALANCES_FROM,)))
    found = []
    for row in rows:
        own = charged[row['account_id']]
        if any(charge['period'] < OCTOBER_BILLED for charge in own):
            continue   # the cashier charged September by itself, so the homeowner's two receipts paid two months
        found.append(Found(row['id'], row['account_id'], row['account_no'], row['name'], row['phase_id'],
                           f"{row['receipt_type']} {row['receipt_no']}", row['paid_on'], row['particulars'], row['charge_id'],
                           row['amount_cents'], _moved_on(own, water_days), row['account_id'] in billed,
                           same_month[(row['account_id'], last_month_named(row['particulars']))] > 1))
    return found


def _moved_on(charges, water_days):
    """The later receipt that was for October but was put on the month after the last one it paid, or None."""
    ahead = [ch for ch in charges if ch['payment_id'] and ch['period'] > OCTOBER_BILLED and ch['paid_on'] >= cashier.BALANCES_FROM]
    if not ahead:
        return None
    last = ahead[-1]
    named = last_month_named(last['particulars'])
    if named:
        is_moved = statements.add_months(named, 1) < last['period']
    else:   # typed at the cashier: one month of dues after the November statement is taken for the October it asked for
        is_moved = sum(1 for ch in ahead if ch['payment_id'] == last['payment_id']) == 1
    return Later(last['payment_id'], f"{last['receipt_type']} {last['receipt_no']}", last['paid_on'], last['particulars'] or '',
                 last['id'], last['period'], (last['account_id'], last['paid_on']) in water_days) if is_moved else None


def put_right(c, user, found, reason):
    """The November receipt goes on a "settled in Excel" charge of its own and October's dues are owed again. A later
    receipt that was moved one month on pays October instead, and its month is charged by that month's statement.
    The receipts, their payment lines and the cash stay as they are (day totals sum them)."""
    if found.is_billed:
        raise UserError(f'{found.account_no} already has an issued statement after November. Cancel it first.')
    words = f'{found.receipt} was for September'
    charge = c.one('SELECT * FROM ledger_entries WHERE id = ?', (found.charge_id,))
    entries = cashier.account_entries(c, found.account_id)
    oldest = min(ledger.charge_period(e) for e in entries if e['amount_cents'] > 0 and e['kind'] != 'reversal')
    ledger.reverse(c, charge['id'], f'Owed again: {words}', user)
    october_id = ledger.post(c, found.account_id, 'dues', charge['amount_cents'], period=charge['period'], memo=charge['memo'], user=user,
                             bill_id=charge['bill_id'], posted_on=charge['posted_on'], applies_to=charge['applies_to'])
    # Older than every other line, so the receipt's freed money pays it before anything a statement asks for.
    settled_id = ledger.post(c, found.account_id, 'opening', found.cents, period=statements.add_months(oldest, -1), user=user,
                             payment_id=found.payment_id, posted_on=found.paid_on, applies_to='dues',
                             memo=f'{cashier.DUES_SETTLED_IN_EXCEL}: paid with {found.receipt}, {cashier.OFF_STATEMENT}')
    if found.later:
        ledger.reverse(c, found.later.charge_id, f'{found.later.receipt} pays October: {words}', user)
    aging = ledger.fifo_open_charges(cashier.account_entries(c, found.account_id))
    still_open = {ch.entry_id: ch.open_cents for ch in aging.open_charges}
    expected = 0 if found.later else found.cents
    if settled_id in still_open or still_open.get(october_id, 0) != expected:
        raise UserError(f'{found.account_no}: other dues on this homeowner would take the money first. Put it right by hand.')
    audit.log(c, user, ACTION, 'payment', found.payment_id, None,
              {'october_cents': found.cents, 'settled_entry': settled_id,
               **({'later_payment': found.later.payment_id, 'later_receipt': found.later.receipt,
                   'month_moved': found.later.period} if found.later else {})}, reason=reason)


def take_back(c, user, payment, after, reason):
    """Undo put_right: October reads as paid by the November receipt again, the later receipt by the month it was on."""
    account_id = payment['account_id']
    if c.scalar("SELECT 1 FROM bills WHERE account_id = ? AND period > ? AND status = 'issued'", (account_id, OCTOBER_BILLED)):
        raise UserError('This homeowner already has an issued statement after November. Cancel it first.')
    ledger.reverse(c, after['settled_entry'], f'Taken back: {reason}', user)
    if after.get('month_moved'):
        later = c.one("SELECT paid_on FROM payments WHERE id = ? AND status = 'posted'", (after['later_payment'],))
        if later is None:
            raise UserError('The later receipt is voided, so this cannot be taken back as it was.')
        ledger.post(c, account_id, 'dues', after['october_cents'], period=after['month_moved'], memo='Monthly dues (paid at the cashier)',
                    user=user, payment_id=after['later_payment'], posted_on=later['paid_on'])
