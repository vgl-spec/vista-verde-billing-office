"""Recording money received: the only place that writes payments and the ledger lines they post.

A water receipt is split the way the office splits it (Current / Previous / Old accounts / System loss / Penalty), one
payment line per charge paid, so the receipt, the daily report and the balance always agree. Monthly dues and
miscellaneous receipts are payments of their own with their own (handwritten) receipt numbers. Used by the cashier
page and by the cashier-workbook import; callers own the transaction, the role check and the duplicate-number answer.
"""
import uuid
from dataclasses import dataclass

from . import UserError, audit, billing, cash_drawer, db, ledger, receipts, statements
from .money import format_pesos

MAX_DUES_AHEAD = 12            # at most a year of dues ahead on one receipt
MAX_MISC_DETAILS = 120
MAX_PAYER_NAME = 120
WATER_MEMO = 'Water bill and balance'
# Payers who are not homeowners (court, pool and hall rentals) are kept on one hidden account, made the first time it
# is needed. A fixed id, so every office and every copy of the records uses the same one.
WALK_IN_ID = str(uuid.uuid5(uuid.UUID('6f1d0000-0000-4000-8000-000000000000'), 'payers who are not homeowners'))
WALK_IN_NAME = 'Not a homeowner'


@dataclass(frozen=True)
class Receipt:
    """The paper given and how the money came in: the same for every kind of payment."""
    type: str
    number: str
    paid_on: str
    method: str
    payer_name: str = ''


def statement_period(c):
    """The month the office calls "current" at the cashier: the newest month with issued statements (the December
    statements come out on the 21st; until then November is still the current bill)."""
    return c.scalar("SELECT MAX(period) FROM bills WHERE status = 'issued'") or billing.current_period(c)


def is_bill_waiting(c, account_id, period):
    """The homeowner was read this month but the statement is not issued: money paid now has no charge to pay yet."""
    return bool(c.scalar(f"SELECT 1 FROM readings r WHERE r.account_id = ? AND r.period = ? AND {billing.READ} AND NOT EXISTS "
                         "(SELECT 1 FROM bills b WHERE b.account_id = r.account_id AND b.period = r.period AND b.status = 'issued')",
                         (account_id, period)))


def account_entries(c, account_id):
    return c.all(f'SELECT {statements.LEDGER_COLUMNS} FROM ledger_entries WHERE account_id = ?', (account_id,))


def find_receipt(c, receipt_type, number):
    """The id of the payment already recorded under this receipt, or None."""
    return c.scalar('SELECT id FROM payments WHERE receipt_type = ? AND receipt_no = ?', (receipt_type, number))


def last_receipt_no(c, receipt_type, purpose):
    """The receipt number typed last for this purpose ('' when none): a guide for the cashier, newest first by index."""
    return c.scalar('SELECT p.receipt_no FROM payments p WHERE p.receipt_type = ? AND EXISTS (SELECT 1 FROM ledger_entries l '
                    "WHERE l.payment_id = p.id AND l.kind = 'payment' AND l.applies_to = ?) ORDER BY p.created_at DESC LIMIT 1",
                    (receipt_type, purpose)) or ''


# --- water ----------------------------------------------------------------------------------------------

def water_owed(aging, period):
    """{part: centavos still owed} for the five boxes of a water receipt."""
    owed = dict.fromkeys(ledger.WATER_PARTS, 0)
    for charge in aging.open_charges:
        if charge.purpose == 'bill':
            owed[ledger.water_part(charge, period)] += charge.open_cents
    return owed


def split_oldest_first(aging, period, amount_cents):
    """One amount spread over the water charges, oldest first -> {part: centavos}. What is left is for the next bill."""
    amounts = dict.fromkeys(ledger.WATER_PARTS, 0)
    for charge, cents in receipts.spread([ch for ch in aging.open_charges if ch.purpose == 'bill'], amount_cents):
        amounts['current' if charge is None else ledger.water_part(charge, period)] += cents
    return amounts


def water_lines(aging, period, amounts, *, allow_over=False):
    """[(open charge or None, centavos, part)]: which charges each box pays, oldest first inside a box. Pure.

    Money beyond what is owed is accepted on Current only (credit for the next bill), and only when nothing else is
    owed; otherwise it is nearly always a typing mistake. `allow_over` keeps it, under its own box, for receipts the
    office already gave.
    """
    lines = []
    owed = water_owed(aging, period)
    left = {part: max(0, owed[part] - amounts.get(part, 0)) for part in ledger.WATER_PARTS if part != 'current'}
    for part, label in ledger.WATER_PARTS.items():
        mine = [ch for ch in aging.open_charges if ch.purpose == 'bill' and ledger.water_part(ch, period) == part]
        for charge, cents in receipts.spread(mine, amounts.get(part, 0)):
            if charge is not None:
                lines.append((charge, cents, part))
            elif part == 'current' and (allow_over or not any(left.values())):
                lines.append((None, cents, ledger.ADVANCE))
            elif allow_over:
                lines.append((None, cents, part))
            elif part == 'current':
                others = ', '.join(f'{ledger.WATER_PARTS[key]} {format_pesos(unpaid)}' for key, unpaid in left.items() if unpaid)
                raise UserError(f'{label}: only {format_pesos(owed[part])} is owed there, {format_pesos(owed[part] + cents)} was typed, and '
                                f'there is still an unpaid balance: {others}. Type the extra in that box.')
            else:
                raise UserError(f'{label}: only {format_pesos(owed[part])} is owed there, {format_pesos(owed[part] + cents)} was typed. Type '
                                'any extra under Current bill (it becomes credit), or ask an administrator to correct the balance first.')
    return lines


def record_water(c, user, account, amounts, receipt, *, allow_over=False, imported_from=''):
    """Save one water payment; returns its id. `amounts` is {part: centavos}."""
    total = sum(amounts.values())
    if total <= 0 or any(cents < 0 for cents in amounts.values()):
        raise UserError('The amount paid must be more than zero.')
    aging = ledger.fifo_open_charges(account_entries(c, account['id']))
    lines = water_lines(aging, statement_period(c), amounts, allow_over=allow_over)
    payment_id = _insert_payment(c, user, account, total, receipt)
    for charge, cents, part in lines:
        _post_line(c, user, account, payment_id, receipt, cents, 'bill', part, charge.entry_id if charge else None, WATER_MEMO)
    _log(c, user, account, payment_id, receipt, total, 'bill', WATER_MEMO, imported_from,
         parts={part: cents for part, cents in amounts.items() if cents})
    return payment_id


# --- monthly dues -------------------------------------------------------------------------------------------

def dues_owed(aging):
    return sum(ch.open_cents for ch in aging.open_charges if ch.purpose == 'dues')


def unpaid_dues_months(aging, rate):
    """How many months the unpaid dues are. A balance from Excel is one line however many months it holds."""
    return -(-dues_owed(aging) // rate) if rate > 0 else 0


def plan_dues(entries, months, period, rate):
    """What paying `months` months of dues covers: ([(open dues charge, centavos)], [new months to charge]).

    Unpaid dues come first, oldest first; the rest are the next months from the billing month on that have no dues
    charge yet (dues paid ahead). Pure function, so the amounts on the screen and the save agree.
    """
    aging = ledger.fifo_open_charges(entries)
    unpaid = unpaid_dues_months(aging, rate)
    pay = min(dues_owed(aging), months * rate)
    covered = [(ch, cents) for ch, cents in receipts.spread([ch for ch in aging.open_charges if ch.purpose == 'dues'], pay) if ch]
    charged = charged_dues_periods(entries)
    new_periods, cursor = [], period
    while unpaid + len(new_periods) < months:
        if cursor not in charged:
            new_periods.append(cursor)
        cursor = statements.add_months(cursor, 1)
    return covered, new_periods


def charged_dues_periods(entries):
    reversed_ids = {e['reverses_id'] for e in entries if e['reverses_id']}
    return {e['period'] for e in entries if e['kind'] == 'dues' and e['period'] and e['id'] not in reversed_ids}


def dues_amount(covered, new_periods, rate):
    return sum(cents for _, cents in covered) + rate * len(new_periods)


def record_dues(c, user, account, months, receipt, *, imported_from=''):
    """Save one monthly dues payment; returns its id. Months not charged yet are charged by the same receipt."""
    rate = int(statements.office_settings(c)['dues_cents'])
    if rate <= 0:
        raise UserError('The monthly dues amount is not set. An administrator sets it in Admin > Settings.')
    entries = account_entries(c, account['id'])
    most = unpaid_dues_months(ledger.fifo_open_charges(entries), rate) + MAX_DUES_AHEAD
    if not 1 <= months <= most:
        raise UserError(f'Choose from 1 to {most} months of dues.')
    covered, new_periods = plan_dues(entries, months, billing.current_period(c), rate)
    return _save_dues(c, user, account, covered, new_periods, dues_amount(covered, new_periods, rate), rate, receipt, imported_from)


def record_dues_amount(c, user, account, amount_cents, receipt, *, imported_from=''):
    """Save a dues receipt the office already gave, of any amount: unpaid dues first, then whole months ahead. What is
    less than a month stays as dues credit, so the payment is always exactly the amount of the receipt."""
    rate = int(statements.office_settings(c)['dues_cents'])
    entries = account_entries(c, account['id'])
    if amount_cents <= 0 or rate <= 0:
        raise UserError('The amount paid and the monthly dues in Admin > Settings must be more than zero.')
    aging = ledger.fifo_open_charges(entries)
    ahead = max(0, amount_cents - dues_owed(aging)) // rate
    if ahead > MAX_DUES_AHEAD:
        raise UserError(f'This receipt pays {ahead} months of dues ahead. Check it, then record it at the cashier.')
    covered = [(ch, cents) for ch, cents in receipts.spread([ch for ch in aging.open_charges if ch.purpose == 'dues'], amount_cents) if ch]
    charged, new_periods, cursor = charged_dues_periods(entries), [], billing.current_period(c)
    while len(new_periods) < ahead:
        if cursor not in charged:
            new_periods.append(cursor)
        cursor = statements.add_months(cursor, 1)
    return _save_dues(c, user, account, covered, new_periods, amount_cents, rate, receipt, imported_from)


def _save_dues(c, user, account, covered, new_periods, total, rate, receipt, imported_from):
    current = statement_period(c)
    payment_id = _insert_payment(c, user, account, total, receipt)
    label = dues_label(covered, new_periods)
    for charge, cents in covered:
        for part, share in _dues_parts(charge, cents, current, rate):
            _post_line(c, user, account, payment_id, receipt, share, 'dues', part, charge.entry_id, label)
    # Charges this payment creates carry its payment_id, so voiding the payment takes them back too.
    for month in new_periods:
        charge_id = ledger.post(c, account['id'], 'dues', rate, period=month, memo='Monthly dues (paid at the cashier)', user=user,
                                payment_id=payment_id, posted_on=receipt.paid_on)
        part = ledger.month_part(month, current) if month <= current else ledger.ADVANCE
        _post_line(c, user, account, payment_id, receipt, rate, 'dues', part, charge_id, label)
    credit = total - dues_amount(covered, new_periods, rate)
    if credit:
        _post_line(c, user, account, payment_id, receipt, credit, 'dues', ledger.ADVANCE, None, label)
    _log(c, user, account, payment_id, receipt, total, 'dues', label, imported_from,
         dues_months=sorted({ch.period for ch, _ in covered} | set(new_periods)))
    return payment_id


def _dues_parts(charge, cents, current, rate):
    """[(part, centavos)]. A balance from Excel holds several months in one line: its newest month is that of the
    line, whatever is above one month of dues is older."""
    newest = ledger.month_part(charge.period, current)
    older = min(cents, max(0, charge.open_cents - rate)) if charge.kind == 'opening' else 0
    return [(part, share) for part, share in (('old', older), (newest, cents - older)) if share]


def dues_label(covered, new_periods):
    """'Monthly dues Oct 2026', 'Monthly dues Oct 2026 to Dec 2026', 'Monthly dues, earlier months and Oct 2026'."""
    months = sorted({ch.period for ch, _ in covered if ch.kind == 'dues'} | set(new_periods))
    has_old = any(ch.kind == 'opening' for ch, _ in covered)
    words = [statements.short_month(statements.dues_month(month)) for month in months]
    span = words[0] if len(words) == 1 else f'{words[0]} to {words[-1]}' if words else ''
    if has_old:
        return 'Monthly dues, earlier months' + (f' and {span}' if span else '')
    return f'Monthly dues {span}'.strip()


# --- miscellaneous -------------------------------------------------------------------------------------------

def record_misc(c, user, account, kind, details, amount_cents, receipt, *, imported_from=''):
    """Save one miscellaneous payment (or cash bond); returns its id. The fee is charged and paid by the same receipt."""
    if kind not in ledger.MISC_KINDS:
        raise UserError('Choose what the miscellaneous payment is for.')
    if amount_cents <= 0:
        raise UserError('The amount paid must be more than zero.')
    if kind == 'others' and not details:
        raise UserError('Type what the miscellaneous payment is for.')
    words = details if kind == 'others' else ledger.MISC_KINDS[kind] + (f', {details}' if details else '')
    label = f'Miscellaneous: {words}'
    payment_id = _insert_payment(c, user, account, amount_cents, receipt)
    charge_id = ledger.post(c, account['id'], 'other', amount_cents, period=billing.current_period(c), memo=label, user=user,
                            payment_id=payment_id, posted_on=receipt.paid_on, applies_to='misc', part=kind)
    _post_line(c, user, account, payment_id, receipt, amount_cents, 'misc', kind, charge_id, label)
    _log(c, user, account, payment_id, receipt, amount_cents, 'misc', label, imported_from)
    return payment_id


def walk_in_account(c, user):
    """The hidden account for payers who are not homeowners, made on first use."""
    found = c.one('SELECT id, name, account_no FROM accounts WHERE id = ?', (WALK_IN_ID,))
    if found:
        return found
    phase_id = c.scalar('SELECT id FROM phases ORDER BY code LIMIT 1')
    if phase_id is None:
        raise UserError('Add a phase first.')
    now = db.now()
    try:
        # Closed and hidden: never read, billed, listed or counted as a homeowner.
        c.insert('accounts', {'id': WALK_IN_ID, 'phase_id': phase_id, 'account_no': 'NOT-A-HOMEOWNER', 'name': WALK_IN_NAME, 'address': '',
                              'category': 'residential', 'status': 'closed', 'is_hidden': 1, 'created_at': now, 'updated_at': now,
                              'updated_by': user['id']})
    except db.IntegrityError:
        raise UserError('Someone else recorded the first such payment at the same moment. Press Save again.') from None
    return {'id': WALK_IN_ID, 'name': WALK_IN_NAME, 'account_no': 'NOT-A-HOMEOWNER'}


# --- shared ----------------------------------------------------------------------------------------------

def _insert_payment(c, user, account, amount_cents, receipt):
    if receipt.paid_on > db.today():
        raise UserError('The date paid cannot be in the future.')
    if receipt.method == 'cash':
        cash_drawer.check_cash_payment(c, receipt.paid_on)
    return c.insert('payments', {
        'account_id': account['id'], 'receipt_type': receipt.type, 'receipt_no': receipt.number, 'amount_cents': amount_cents,
        'paid_on': receipt.paid_on, 'method': receipt.method, 'status': 'posted', 'payer_name': receipt.payer_name,
        'created_by': user['id'], 'created_at': db.now()})


def _post_line(c, user, account, payment_id, receipt, cents, purpose, part, pays_id, label):
    ledger.post(c, account['id'], 'payment', -cents, period=None, memo=f'{receipt.type} {receipt.number} · {label}', user=user,
                payment_id=payment_id, posted_on=receipt.paid_on, applies_to=purpose, part=part, pays_id=pays_id)


def _log(c, user, account, payment_id, receipt, amount_cents, purpose, label, imported_from, **more):
    audit.log(c, user, 'payment.record', 'payment', payment_id, None,
              {'receipt_type': receipt.type, 'receipt_no': receipt.number, 'amount_cents': amount_cents, 'account_id': account['id'],
               'paid_on': receipt.paid_on, 'method': receipt.method, 'purpose': purpose, 'for': label,
               **({'payer': receipt.payer_name} if receipt.payer_name else {}),
               **({'imported_from': imported_from} if imported_from else {}), **more})
