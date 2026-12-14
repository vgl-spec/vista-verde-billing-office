"""Money paid out: cash/check vouchers and refunds (office request 2026-12-09, Jorell: "puro papasok pera").

A cash/check voucher pays an office expense out of one fund. A refund gives money of one receipt back (a court or pool
booking cancelled, a homeowner who paid too much). Both are written on the office's Cash Voucher pad, so both carry
the CV number, and both say where the cash came from:

    'drawer'  the day's cash drawer: the drawer should then hold that much less (cash_drawer.summarize)
    'petty'   a separate petty cash fund: listed, the drawer is not touched
    'earlier' cash of an earlier day whose drawer was never opened or is already counted and closed (an old voucher typed
              in late): listed on its day, no count changes. Never chosen on the form: 'drawer' becomes this once the
              person confirms (`NeedsConfirm('earlier_day')`)

A refund never changes the receipt it refunds: the receipt stays posted on its day, so that day's collections and
closing stay as they were counted. What the refund does to the homeowner depends on what the receipt paid:

    a fee (miscellaneous or cash bond)  the fee was charged and paid by the same receipt; once refunded nothing is owed
                                        and nothing was overpaid, so the balance does not move and no ledger line is
                                        posted
    water or dues                       the money had paid bills (or sits as credit); giving it back puts it on the
                                        balance again: one charge of that purpose (`ledger_entry_id`), asked first
                                        (`NeedsConfirm('refund_owes')`) when the homeowner then owes

A receipt with a standing refund cannot be voided (payments.void_posted): the void would take the money off its day
while the refund already paid it out.
"""
from datetime import date

from . import NeedsConfirm, UserError, audit, billing, cash_drawer, cashier, db, ledger, receipts
from .funds import FUNDS, fund_of
from .money import format_pesos

KINDS = {'voucher': 'Cash/check voucher', 'refund': 'Refund'}
CHOSEN_SOURCES = {'drawer': 'Today’s cash drawer', 'petty': 'Petty cash'}   # what the form offers
SOURCES = {**CHOSEN_SOURCES, 'earlier': 'Cash of an earlier day'}
VOUCHER_FUNDS = {fund: FUNDS[fund] for fund in ('water', 'dues', 'misc')}
MAX_VOUCHER_NO = 20
MAX_TEXT = 200
COLUMNS = ('c.id, c.kind, c.voucher_no, c.paid_on, c.source, c.fund, c.paid_to, c.particulars, c.amount_cents, c.payment_id, '
           'c.ledger_entry_id, c.drawer_id, c.status, c.created_by, c.created_at, c.void_reason, c.voided_by, c.voided_at')


def record_voucher(c, user, *, voucher_no, paid_on, source, fund, paid_to, particulars, amount_cents, confirmed=()):
    """Save one cash/check voucher; returns its id."""
    if fund not in VOUCHER_FUNDS:
        raise UserError('Choose the fund the money comes from.')
    if not paid_to or not particulars:
        raise UserError('Type who is paid and what for.')
    source, drawer = _check(c, voucher_no, paid_on, source, amount_cents, confirmed)
    return _insert(c, user, 'voucher', voucher_no, paid_on, source, fund, paid_to, particulars, amount_cents, drawer)


def record_refund(c, user, payment, *, voucher_no, paid_on, source, particulars, amount_cents, confirmed=()):
    """Give back money of one receipt; returns the refund's id. `payment` is a row of payments.load_payment."""
    if payment['status'] != 'posted':
        raise UserError(f'{receipts.receipt_label(payment)} is voided: there is no money of it to give back.')
    if payment['account_id'] == cashier.NAME_LATER_ID:
        raise UserError(f'{receipts.receipt_label(payment)} has no homeowner yet. Choose its homeowner first (Cashier > To settle).')
    if not particulars:
        raise UserError('Type why the money is given back, for example: court booking of December 20 cancelled.')
    fund = fund_of_payment(c, payment['id'])
    left = refundable_cents(c, payment)
    if amount_cents > left:
        raise UserError(f'Only {format_pesos(left)} of {receipts.receipt_label(payment)} can still be given back '
                        f'(the receipt is {format_pesos(payment["amount_cents"])}).')
    source, drawer = _check(c, voucher_no, paid_on, source, amount_cents, confirmed)
    label = receipts.receipt_label(payment)
    entry_id = None
    if fund in ('water', 'dues'):
        purpose = 'dues' if fund == 'dues' else 'bill'
        owes = amount_cents - _credit_for(c, payment['account_id'], purpose)
        if owes > 0 and 'refund_owes' not in confirmed:
            raise NeedsConfirm(f'This money already paid {payment["name"]}’s {"dues" if purpose == "dues" else "water bills"}. After the refund '
                               f'the homeowner owes {format_pesos(owes)} of it again. Give it back anyway?', 'refund_owes')
        entry_id = ledger.post(c, payment['account_id'], 'other', amount_cents, period=billing.current_period(c),
                               memo=f'Refund of {label}, CV {voucher_no}: {particulars}', user=user, posted_on=paid_on, applies_to=purpose)
    paid_to = payment['payer_name'] or payment['name']
    return _insert(c, user, 'refund', voucher_no, paid_on, source, fund, paid_to, particulars, amount_cents, drawer,
                   payment=payment, entry_id=entry_id)


def void(c, user, cash_out, reason):
    """Take back one voucher or refund; False when it already was. A refund's balance line goes back with it."""
    if cash_out['drawer_id'] and cash_out['status'] == 'posted':
        drawer = cash_drawer.load_drawer(c, cash_out['drawer_id'])
        if drawer['status'] == 'closed':
            raise UserError('The cash drawer of that day is closed. Void its closing first, then this, then count and close the day again.')
    if not c.transition('cash_outs', cash_out['id'], 'status', 'posted', 'voided',
                        {'void_reason': reason, 'voided_by': user['id'], 'voided_at': db.now()}):
        return False
    if cash_out['ledger_entry_id']:
        ledger.reverse(c, cash_out['ledger_entry_id'], f"Void of refund CV {cash_out['voucher_no']}: {reason}", user)
    audit.log(c, user, 'cash_out.void', 'cash_out', cash_out['id'], {'status': 'posted'},
              {'status': 'voided', 'amount_cents': cash_out['amount_cents']}, reason=reason)
    return True


def load(c, cash_out_id):
    return c.one(f'SELECT {COLUMNS}, COALESCE(u.display_name, \'\') AS made_by FROM cash_outs c '
                 'LEFT JOIN users u ON u.id = c.created_by WHERE c.id = ?', (cash_out_id,))


def of_payment(c, payment_id):
    """Every refund of one receipt, voided ones too, oldest first."""
    return c.all(f'SELECT {COLUMNS} FROM cash_outs c WHERE c.payment_id = ? ORDER BY c.created_at', (payment_id,))


def standing_refunds(c, payment_id):
    return c.scalar("SELECT COUNT(*) FROM cash_outs WHERE payment_id = ? AND status = 'posted'", (payment_id,))


def refundable_cents(c, payment):
    given = c.scalar("SELECT COALESCE(SUM(amount_cents), 0) FROM cash_outs WHERE payment_id = ? AND status = 'posted'", (payment['id'],))
    return payment['amount_cents'] - given


def fund_of_payment(c, payment_id):
    """The one fund a receipt's money went to; a receipt split over two funds is refused (fail closed)."""
    lines = c.all("SELECT DISTINCT l.applies_to, l.part FROM ledger_entries l JOIN payments p ON p.id = l.payment_id "
                  "AND p.account_id = l.account_id WHERE l.payment_id = ? AND l.kind = 'payment'", (payment_id,))
    found = {fund_of(line['applies_to'], line['part']) for line in lines}
    if len(found) != 1:
        raise UserError('This receipt paid more than one fund, so the system cannot tell which fund gives the money back. '
                        'Ask the administrator to record it as a cash/check voucher.')
    return found.pop()


def of_day(c, day):
    """The day's standing vouchers and refunds, in the order they were written."""
    return c.all(f"SELECT {COLUMNS}, COALESCE(p.receipt_type || ' ' || p.receipt_no, '') AS receipt FROM cash_outs c "
                 "LEFT JOIN payments p ON p.id = c.payment_id WHERE c.paid_on = ? AND c.status = 'posted' ORDER BY c.created_at", (day,))


def between(c, first, last, limit, *, sources=()):
    """Vouchers and refunds of a date range, voided ones too, newest first, at most `limit`; only of `sources` when given."""
    if not set(sources) <= set(SOURCES):
        raise ValueError(f'Unknown source in {sources!r}.')
    only = f"AND c.source IN ({', '.join('?' * len(sources))}) " if sources else ''
    return c.all(f"SELECT {COLUMNS}, COALESCE(p.receipt_type || ' ' || p.receipt_no, '') AS receipt FROM cash_outs c "
                 f'LEFT JOIN payments p ON p.id = c.payment_id WHERE c.paid_on BETWEEN ? AND ? {only}'
                 'ORDER BY c.paid_on DESC, c.created_at DESC LIMIT ?', (first, last, *sources, limit))


def standing_between(c, first, last, limit):
    """Standing vouchers and refunds of a date range, oldest first, at most `limit` (Reports > Collections)."""
    return c.all(f"SELECT {COLUMNS}, COALESCE(p.receipt_type || ' ' || p.receipt_no, '') AS receipt FROM cash_outs c "
                 "LEFT JOIN payments p ON p.id = c.payment_id WHERE c.paid_on BETWEEN ? AND ? AND c.status = 'posted' "
                 'ORDER BY c.paid_on, c.created_at LIMIT ?', (first, last, limit))


def totals_between(c, first, last):
    """Standing vouchers and refunds of a date range: one row per kind and where the cash came from, with n and total."""
    return c.all("SELECT kind, source, COUNT(*) AS n, SUM(amount_cents) AS total FROM cash_outs WHERE status = 'posted' "
                 'AND paid_on >= ? AND paid_on <= ? GROUP BY kind, source ORDER BY kind, source', (first, last))


def drawer_paid_out_by_fund(rows):
    """{fund: cash paid out of the drawer} of rows from of_day."""
    totals = {}
    for row in rows:
        if row['source'] == 'drawer':
            totals[row['fund']] = totals.get(row['fund'], 0) + row['amount_cents']
    return totals


def _check(c, voucher_no, paid_on, source, amount_cents, confirmed):
    """The checks every voucher and refund passes; returns (source, drawer): the drawer the cash comes out of, None for
    petty cash and for an earlier day that is not counted again."""
    if source not in CHOSEN_SOURCES:
        raise UserError('Choose where the money comes from: today’s cash drawer or petty cash.')
    if not voucher_no:
        raise UserError('Type the CV number written on the cash/check voucher.')
    if amount_cents <= 0:
        raise UserError('The amount must be more than zero.')
    if paid_on > db.today():
        raise UserError('The date cannot be after today.')
    forms = cashier.number_forms(voucher_no)
    taken = c.one(f"SELECT voucher_no, paid_to, amount_cents FROM cash_outs WHERE status = 'posted' "
                  f"AND voucher_no IN ({', '.join('?' * len(forms))})", forms)
    if taken:
        raise UserError(f"CV {taken['voucher_no']} is already recorded: {format_pesos(taken['amount_cents'])} to {taken['paid_to']}. "
                        'Check the number on the voucher.')
    if source == 'petty':
        return source, None
    drawer = cash_drawer.drawer_on(c, paid_on)
    if paid_on < db.today() and (drawer is None or drawer['status'] == 'closed'):
        if 'earlier_day' not in confirmed:
            raise NeedsConfirm(_earlier_day_question(paid_on, drawer), 'earlier_day')
        return 'earlier', None
    if drawer is None:
        raise UserError('Today’s cash drawer is not opened yet. Open it first (Cashier > Cash drawer), or choose Petty cash.')
    # Holds the day's row until this is saved, so two payouts are counted one after the other and never past a closing.
    if not c.update('cash_drawers', drawer['id'], {'status': 'open'}, only_if={'status': 'open'}):
        raise UserError('The cash drawer of that day is already closed. An administrator voids the closing first, or choose Petty cash.')
    expected = cash_drawer.summarize(c, drawer).expected_in_drawer_cents
    if amount_cents > expected:
        raise UserError(f'Only {format_pesos(expected)} should be in the drawer, so {format_pesos(amount_cents)} cannot come out of it. '
                        'Choose Petty cash if the money comes from there.')
    return source, drawer


def _earlier_day_question(paid_on, drawer):
    day = db.spoken_date(date.fromisoformat(paid_on))
    if drawer is None:
        return (f'No cash drawer was opened on {day}. This will be saved as cash of an earlier day: it is listed on {day}, '
                'and today’s drawer does not change. If the money was paid out today, go back and change the date.')
    return (f'The cash drawer of {day} is already counted and closed. This will be saved as cash of an earlier day: it is listed on '
            f'{day}, and that closing and today’s drawer do not change. If that day was short because of this money, an '
            'administrator voids its closing first, then this is saved.')


def _credit_for(c, account_id, purpose):
    """Credit the homeowner has that can pay a charge of this purpose (credit kept for it, or credit for anything)."""
    aging = ledger.aging(c, account_id)
    general = aging.credit_cents - sum(aging.credit_by_purpose.values())
    return aging.credit_by_purpose.get(purpose, 0) + general


def _insert(c, user, kind, voucher_no, paid_on, source, fund, paid_to, particulars, amount_cents, drawer, *, payment=None, entry_id=None):
    cash_out_id = c.insert('cash_outs', {
        'kind': kind, 'voucher_no': voucher_no, 'paid_on': paid_on, 'source': source, 'fund': fund, 'paid_to': paid_to,
        'particulars': particulars, 'amount_cents': amount_cents, 'payment_id': payment['id'] if payment else None,
        'ledger_entry_id': entry_id, 'drawer_id': drawer['id'] if drawer else None, 'status': 'posted',
        'created_by': user['id'], 'created_at': db.now()})
    audit.log(c, user, f'cash_out.{kind}', 'cash_out', cash_out_id, None,
              {'voucher_no': voucher_no, 'paid_on': paid_on, 'source': source, 'fund': fund, 'paid_to': paid_to,
               'amount_cents': amount_cents, 'payment_id': payment['id'] if payment else None}, reason=particulars)
    return cash_out_id
