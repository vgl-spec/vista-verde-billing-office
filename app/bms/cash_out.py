"""Money paid out: cash/check vouchers and refunds (office request 2026-12-09, Jorell: "puro papasok pera").

The accounting's record, for reports only (Jorell, 2026-12-14): nothing here changes the cashier's drawer, a closing, the
daily collections or the cash to deposit. The day of a voucher can therefore be any day up to today.

A cash/check voucher pays an office expense out of one fund. A refund gives money of one receipt back (a court or pool
booking cancelled, a homeowner who paid too much). Both are written on the office's Cash Voucher pad, so both carry
the CV number, and both say where the money came from:

    'earlier' the office's money, cash or check (OFFICE; the stored word is from 0627, when it meant something narrower)
    'petty'   the separate petty cash fund (bms.petty_cash), numbered in its own series: PCV, not CV

One voucher can have several lines (its words, fund and amount each): one row of `cash_outs` a line, the same CV number
and `created_at`, `line_no` from 1. They are saved together and voided together.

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
from dataclasses import dataclass

from . import NeedsConfirm, UserError, audit, billing, cashier, db, ledger, receipts
from .funds import FUNDS, fund_of
from .money import format_pesos

KINDS = {'voucher': 'Cash/check voucher', 'refund': 'Refund'}
OFFICE = 'earlier'
SOURCES = {OFFICE: 'Cash or check', 'petty': 'Petty cash'}
NUMBER_WORDS = {OFFICE: 'CV', 'petty': 'PCV'}     # two pads, two series: CV 12 and PCV 12 are two papers
MAX_VOUCHER_NO = 20
MAX_CHECK_NO = 40
MAX_TEXT = 200
COLUMNS = ('c.id, c.kind, c.voucher_no, c.paid_on, c.source, c.fund, c.paid_to, c.particulars, c.amount_cents, c.payment_id, '
           'c.ledger_entry_id, c.line_no, c.check_no, c.replenishment_id, c.status, c.created_by, c.created_at, c.void_reason, c.voided_by, c.voided_at')


@dataclass(frozen=True)
class Line:
    fund: str
    particulars: str
    amount_cents: int


@dataclass(frozen=True)
class Voucher:
    voucher_no: str
    paid_on: str
    paid_to: str
    lines: tuple    # of Line, at least one
    check_no: str = ''

    @property
    def amount_cents(self):
        return sum(line.amount_cents for line in self.lines)


def label(row):
    """'CV 1972' or 'PCV 12'."""
    return f"{NUMBER_WORDS.get(row['source'], 'CV')} {row['voucher_no']}"


def is_refill(row):
    """The check that filled the petty cash again. No total adds it: the vouchers it paid back are already counted."""
    return bool(row['replenishment_id']) and row['source'] != 'petty'


def kind_words(row):
    """What a row of a voucher list is, in words."""
    if row['kind'] == 'refund':
        return f"Refund of {row['receipt']}"
    if is_refill(row):
        return 'Petty cash refill (not in the total)'
    return 'Petty cash voucher' if row['source'] == 'petty' else KINDS['voucher']


def paid_out_cents(rows):
    return sum(row['amount_cents'] for row in rows if row['status'] == 'posted' and not is_refill(row))


def record_vouchers(c, user, vouchers, source, *, replenishment_id=None):
    """Save vouchers together, all or none; returns the id of each one's first line. `replenishment_id` is the petty cash
    report a check refills (petty_cash.refill)."""
    first_ids = []
    for voucher in vouchers:
        try:
            first_ids.append(_record_voucher(c, user, voucher, source, replenishment_id))
        except UserError as error:
            raise UserError(f'{NUMBER_WORDS[source]} {voucher.voucher_no}: {error}' if len(vouchers) > 1 else str(error)) from None
    return first_ids


def _record_voucher(c, user, voucher, source, replenishment_id):
    if not voucher.paid_to or not voucher.lines or not all(line.particulars for line in voucher.lines):
        raise UserError('Type who is paid and what for.')
    if not all(line.fund in FUNDS for line in voucher.lines):
        raise UserError('Choose the fund the money comes from.')
    if not all(line.amount_cents > 0 for line in voucher.lines):
        raise UserError('The amount must be more than zero.')
    _check(c, voucher.voucher_no, voucher.paid_on, source, voucher.amount_cents)
    saved_at = db.now()
    return [_insert(c, user, 'voucher', voucher.voucher_no, voucher.paid_on, source, line.fund, voucher.paid_to, line.particulars,
                    line.amount_cents, line_no=number, saved_at=saved_at, check_no=voucher.check_no, replenishment_id=replenishment_id) for number, line in enumerate(voucher.lines, start=1)][0]


def record_refund(c, user, payment, *, voucher_no, paid_on, source, particulars, amount_cents, fund='', confirmed=()):
    """Give back money of one receipt; returns the refund's id. `payment` is a row of payments.load_payment, `fund` the fund
    the money comes out of (needed when the receipt paid several)."""
    if payment['status'] != 'posted':
        raise UserError(f'{receipts.receipt_label(payment)} is voided: there is no money of it to give back.')
    if payment['account_id'] == cashier.NAME_LATER_ID:
        raise UserError(f'{receipts.receipt_label(payment)} has no homeowner yet. Choose its homeowner first (Cashier > To settle).')
    if not particulars:
        raise UserError('Type why the money is given back, for example: court booking of December 20 cancelled.')
    left_by_fund = refundable_by_fund(c, payment)
    if not fund and len(left_by_fund) == 1:
        [fund] = left_by_fund
    if fund not in left_by_fund:
        raise UserError('This receipt paid more than one fund. Choose which one the money is given back from.')
    left = left_by_fund[fund]
    if amount_cents > left:
        raise UserError(f'Only {format_pesos(left)} of {receipts.receipt_label(payment)}'
                        f'{f" ({FUNDS[fund]})" if len(left_by_fund) > 1 else ""} can still be given back '
                        f'(the receipt is {format_pesos(payment["amount_cents"])}).')
    _check(c, voucher_no, paid_on, source, amount_cents)
    receipt = receipts.receipt_label(payment)
    entry_id = None
    if fund in ('water', 'dues'):
        purpose = 'dues' if fund == 'dues' else 'bill'
        owes = amount_cents - _credit_for(c, payment['account_id'], purpose)
        if owes > 0 and 'refund_owes' not in confirmed:
            raise NeedsConfirm(f'This money already paid {payment["name"]}’s {"dues" if purpose == "dues" else "water bills"}. After the refund '
                               f'the homeowner owes {format_pesos(owes)} of it again. Give it back anyway?', 'refund_owes')
        entry_id = ledger.post(c, payment['account_id'], 'other', amount_cents, period=billing.current_period(c),
                               memo=f'Refund of {receipt}, {NUMBER_WORDS[source]} {voucher_no}: {particulars}', user=user, posted_on=paid_on, applies_to=purpose)
    paid_to = payment['payer_name'] or payment['name']
    return _insert(c, user, 'refund', voucher_no, paid_on, source, fund, paid_to, particulars, amount_cents,
                   payment=payment, entry_id=entry_id)


def void(c, user, cash_out, reason, *, with_report=False):
    """Take back one voucher (every line of it) or refund; False when it already was. A refund's balance line goes back with it.
    One on a petty cash report is taken off by cancelling the report (`with_report`), or the report's total would be wrong."""
    if cash_out['replenishment_id'] and cash_out['status'] == 'posted' and not with_report:
        raise UserError(f'{label(cash_out)} is on a petty cash replenishment report. Cancel the report first (Petty cash > Replenish).')
    lines, voided_at = lines_of(c, cash_out), db.now()
    for line in lines:
        if not c.transition('cash_outs', line['id'], 'status', 'posted', 'voided',
                            {'void_reason': reason, 'voided_by': user['id'], 'voided_at': voided_at}):
            return False
    if cash_out['ledger_entry_id']:
        ledger.reverse(c, cash_out['ledger_entry_id'], f'Void of refund {label(cash_out)}: {reason}', user)
    audit.log(c, user, 'cash_out.void', 'cash_out', cash_out['id'], {'status': 'posted'},
              {'status': 'voided', 'amount_cents': sum(line['amount_cents'] for line in lines)}, reason=reason)
    return True


def load(c, cash_out_id):
    return c.one(f'SELECT {COLUMNS}, COALESCE(u.display_name, \'\') AS made_by FROM cash_outs c '
                 'LEFT JOIN users u ON u.id = c.created_by WHERE c.id = ?', (cash_out_id,))


def lines_of(c, cash_out):
    """Every line saved with this one on the same voucher, in order (a refund has one)."""
    return c.all(f'SELECT {COLUMNS} FROM cash_outs c WHERE c.source = ? AND c.voucher_no = ? AND c.created_at = ? ORDER BY c.line_no',
                 (cash_out['source'], cash_out['voucher_no'], cash_out['created_at']))


def set_check_no(c, user, cash_out, check_no):
    """The check is often made after its voucher was typed: add its number, or put a wrong one right, on every line."""
    if cash_out['source'] != OFFICE or cash_out['status'] != 'posted':
        raise UserError('Only a standing cash/check voucher has a check number.')
    for line in lines_of(c, cash_out):
        c.update('cash_outs', line['id'], {'check_no': check_no})
    audit.log(c, user, 'cash_out.check_no', 'cash_out', cash_out['id'], {'check_no': cash_out['check_no']}, {'check_no': check_no})


def of_payment(c, payment_id):
    """Every refund of one receipt, voided ones too, oldest first."""
    return c.all(f'SELECT {COLUMNS} FROM cash_outs c WHERE c.payment_id = ? ORDER BY c.created_at', (payment_id,))


def standing_refunds(c, payment_id):
    return c.scalar("SELECT COUNT(*) FROM cash_outs WHERE payment_id = ? AND status = 'posted'", (payment_id,))


def refundable_cents(c, payment):
    given = c.scalar("SELECT COALESCE(SUM(amount_cents), 0) FROM cash_outs WHERE payment_id = ? AND status = 'posted'", (payment['id'],))
    return payment['amount_cents'] - given


def refundable_by_fund(c, payment):
    """{fund the receipt paid: what can still be given back of it}. One receipt can pay a fee and a cash bond, two funds."""
    left = {}
    for line in c.all("SELECT l.applies_to, l.part, -SUM(l.amount_cents) AS cents FROM ledger_entries l JOIN payments p ON p.id = l.payment_id "
                      "AND p.account_id = l.account_id WHERE l.payment_id = ? AND l.kind = 'payment' GROUP BY l.applies_to, l.part",
                      (payment['id'],)):
        fund = fund_of(line['applies_to'], line['part'])
        left[fund] = left.get(fund, 0) + line['cents']
    for given in c.all("SELECT fund, SUM(amount_cents) AS cents FROM cash_outs WHERE payment_id = ? AND status = 'posted' GROUP BY fund",
                       (payment['id'],)):
        left[given['fund']] = left.get(given['fund'], 0) - given['cents']
    return left


def between(c, first, last, limit, *, sources=()):
    """Vouchers and refunds of a date range, voided ones too, newest first, at most `limit`; only of `sources` when given."""
    if not set(sources) <= set(SOURCES):
        raise ValueError(f'Unknown source in {sources!r}.')
    only = f"AND c.source IN ({', '.join('?' * len(sources))}) " if sources else ''
    return c.all(f"SELECT {COLUMNS}, COALESCE(p.receipt_type || ' ' || p.receipt_no, '') AS receipt FROM cash_outs c "
                 f'LEFT JOIN payments p ON p.id = c.payment_id WHERE c.paid_on BETWEEN ? AND ? {only}'
                 'ORDER BY c.paid_on DESC, c.created_at DESC, c.line_no LIMIT ?', (first, last, *sources, limit))


def standing_between(c, first, last, limit):
    """Standing vouchers and refunds of a date range, oldest first, at most `limit` (Reports > Collections). Petty cash
    refills are left out: they only pay back vouchers listed here (`is_refill`)."""
    return c.all(f"SELECT {COLUMNS}, COALESCE(p.receipt_type || ' ' || p.receipt_no, '') AS receipt FROM cash_outs c "
                 "LEFT JOIN payments p ON p.id = c.payment_id WHERE c.paid_on BETWEEN ? AND ? AND c.status = 'posted' "
                 "AND (c.replenishment_id IS NULL OR c.source = 'petty') "
                 'ORDER BY c.paid_on, c.created_at, c.line_no LIMIT ?', (first, last, limit))


def totals_between(c, first, last):
    """Standing vouchers and refunds of a date range: one row per kind and where the cash came from, with n and total.
    Petty cash refills are left out, as in `standing_between`."""
    return c.all("SELECT kind, source, COUNT(DISTINCT voucher_no) AS n, SUM(amount_cents) AS total FROM cash_outs WHERE status = 'posted' "
                 "AND paid_on >= ? AND paid_on <= ? AND (replenishment_id IS NULL OR source = 'petty') GROUP BY kind, source ORDER BY kind, source", (first, last))


def _check(c, voucher_no, paid_on, source, amount_cents):
    """The checks every voucher and refund passes."""
    if source not in SOURCES:
        raise UserError('Choose where the money comes from: cash or check, or petty cash.')
    if not voucher_no:
        raise UserError(f'Type the {NUMBER_WORDS[source]} number written on the voucher.')
    if amount_cents <= 0:
        raise UserError('The amount must be more than zero.')
    if paid_on > db.today():
        raise UserError('The date cannot be after today.')
    forms = cashier.number_forms(voucher_no)
    taken = c.one(f"SELECT voucher_no, paid_to, amount_cents FROM cash_outs WHERE status = 'posted' AND source = ? "
                  f"AND voucher_no IN ({', '.join('?' * len(forms))})", (source, *forms))
    if taken:
        raise UserError(f"{NUMBER_WORDS[source]} {taken['voucher_no']} is already recorded: {format_pesos(taken['amount_cents'])} to {taken['paid_to']}. "
                        'Check the number on the voucher.')


def _credit_for(c, account_id, purpose):
    """Credit the homeowner has that can pay a charge of this purpose (credit kept for it, or credit for anything)."""
    aging = ledger.aging(c, account_id)
    general = aging.credit_cents - sum(aging.credit_by_purpose.values())
    return aging.credit_by_purpose.get(purpose, 0) + general


def _insert(c, user, kind, voucher_no, paid_on, source, fund, paid_to, particulars, amount_cents, *, payment=None, entry_id=None,
            line_no=1, saved_at=None, check_no='', replenishment_id=None):
    cash_out_id = c.insert('cash_outs', {
        'kind': kind, 'voucher_no': voucher_no, 'paid_on': paid_on, 'source': source, 'fund': fund, 'paid_to': paid_to,
        'particulars': particulars, 'amount_cents': amount_cents, 'payment_id': payment['id'] if payment else None,
        'ledger_entry_id': entry_id, 'line_no': line_no, 'check_no': check_no, 'replenishment_id': replenishment_id, 'status': 'posted',
        'created_by': user['id'], 'created_at': saved_at or db.now()})
    audit.log(c, user, f'cash_out.{kind}', 'cash_out', cash_out_id, None,
              {'voucher_no': voucher_no, 'paid_on': paid_on, 'source': source, 'fund': fund, 'paid_to': paid_to,
               'amount_cents': amount_cents, 'payment_id': payment['id'] if payment else None, **({'check_no': check_no} if check_no else {})}, reason=particulars)
    return cash_out_id
