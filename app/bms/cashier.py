"""Recording money received: the only place that writes payments and the ledger lines they post.

A water receipt is split the way the office splits it (Current / Previous / Old accounts / System loss / Penalty), one
payment line per charge paid, so the receipt, the daily report and the balance always agree. Monthly dues and
miscellaneous receipts are payments of their own with their own (handwritten) receipt numbers. Used by the cashier
page and by the cashier-workbook import; callers own the transaction, the role check and the duplicate-number answer.

A payer at the window is never sent away (owner, 2026-12-01). Money for a bill that is not issued yet is kept for that
month; money of a homeowner not known yet is kept on a hidden account until a person names the homeowner; anything
unusual raises NeedsConfirm, which the cashier may confirm, instead of a refusal.
"""
import re
import uuid
from dataclasses import dataclass

from . import NeedsConfirm, UserError, alerts, audit, billing, cash_drawer, db, ledger, payment_details, receipts, statements
from .money import format_pesos

_MONTH = re.compile(r'20\d\d-(0[1-9]|1[0-2])')
MAX_DUES_AHEAD = 12            # at most a year of dues ahead on one receipt
DUES_MONTHS_BACK = 24          # how far back a receipt that names its months may start
PREPAID_MONTHS_BACK = 120      # dues paid before the system: every month this far back counts as paid, past any receipt's reach
MAX_MISC_DETAILS = 120
FREED_MARK = '-VOID'          # behind the number of a voided payment whose receipt number may be used again
# What the cashier may type as the details of each kind of miscellaneous payment (Jorell's list, 2026-12-11): offered as
# suggestions only, other words are taken too ("sila na bahala maglagay ano klaseng rentals").
MISC_SUGGESTIONS = {
    'certification': ('Certification', 'Clearance'),
    'permits': ('Business permit', 'Construction permit', 'Fencing permit', 'Right of way', 'Gate pass'),
    'water_meter': ('New connection', 'Sub meter', 'Reconnection', 'Change meter'),
    ledger.PENALTY: ('Water tampering',),
    'damages': ('Water loss due to pipe damage',),
    'services': ('Hauling', 'Fencing', 'Renovation', 'Notarization'),
    'rentals': ('Parking', 'Barracks', 'NPC rental', 'Swimming pool', 'Function hall', 'Tennis court', 'Basketball court 1A',
                'Basketball court 1D', 'Videoke / Iwata'),
}
# Kinds that say nothing without their details: the Penalties report sorts by the penalty's name, a deposit is given back
# by what it was for, and "Others" has no other words.
MISC_NEEDS_DETAILS = {ledger.PENALTY: 'Type which penalty it is, e.g. Water tampering.',
                      'permits': 'Type which permit it is, e.g. Business permit.',
                      'water_meter': 'Type what was done to the water meter, e.g. New connection.',
                      'damages': 'Type what was damaged, e.g. Water loss due to pipe damage.',
                      'services': 'Type which service it is, e.g. Hauling.',
                      'rentals': 'Type what was rented, e.g. Function hall.',
                      ledger.DEPOSIT: 'Type what the deposit is for.',
                      'others': 'Type what the miscellaneous payment is for.'}
MAX_PAYER_NAME = 120
MAX_PADDED_DIGITS = 12          # the longest receipt number written with zeros in front
WATER_MEMO = 'Water bill and balance'
# Payers who are not homeowners (court, pool and hall rentals) are kept on one hidden account, made the first time it
# is needed. A fixed id, so every office and every copy of the records uses the same one.
_HIDDEN_NAMESPACE = uuid.UUID('6f1d0000-0000-4000-8000-000000000000')
WALK_IN_ID = str(uuid.uuid5(_HIDDEN_NAMESPACE, 'payers who are not homeowners'))
WALK_IN_NAME = 'Not a homeowner'
# Payments taken before the homeowner is known (peak hours, a receipt without a name, a homeowner not in the system yet).
NAME_LATER_ID = str(uuid.uuid5(_HIDDEN_NAMESPACE, 'payments whose homeowner is named later'))
NAME_LATER_NAME = 'Name to follow'
_HIDDEN_ACCOUNTS = {WALK_IN_ID: ('NOT-A-HOMEOWNER', WALK_IN_NAME), NAME_LATER_ID: ('NAME-TO-FOLLOW', NAME_LATER_NAME)}
KEPT_PARTS = ('current', 'system_loss')   # the boxes whose money is kept for a bill not issued yet
MAX_NOTE = 300
# Payments made before this day are counted in the balances brought from the November statements (cut-off proven on the
# data, 2026-12-01). A receipt of those Excel days can only have paid what Excel still showed: never a bill the system
# made, all of which are from November on.
BALANCES_FROM = '2026-11-21'
SETTLED_IN_EXCEL = 'Bill already settled in Excel, not brought into the system'
DUES_SETTLED_IN_EXCEL = 'Dues already settled in Excel, not brought into the system'
# Ends the words of a settled charge that a person decided on; the start-up repair leaves such a receipt alone.
OFF_STATEMENT = 'already off the Excel statement'
PAID_NOVEMBER = 'paid the November statement'   # ends the memo of early_receipts' reversal; the start-up repair leaves such a receipt alone


@dataclass(frozen=True)
class Receipt:
    """The paper given and how the money came in: the same for every kind of payment."""
    type: str
    number: str
    paid_on: str
    method: str
    payer_name: str = ''
    is_drawer_settled: bool = False   # the day's drawer was asked about, or the money was counted in Excel already
    details: payment_details.Details = payment_details.NONE   # bank, check or reference number, remarks
    # The payment id of the receipt this one is saved together with by the same press, when both are paid by one check and
    # no amount of the check was typed: `join_check` then gives both the check's amount (their sum).
    shares_check_with: str = ''


def statement_period(c):
    """The month the office calls "current" at the cashier: the newest month with issued statements (the December
    statements come out on the 21st; until then November is still the current bill)."""
    return c.scalar("SELECT MAX(period) FROM bills WHERE status = 'issued'") or billing.current_period(c)


def is_bill_waiting(c, account_id, period):
    """The homeowner was read this month but the statement is not issued: money paid now has no charge to pay yet."""
    return bool(c.scalar(f"SELECT 1 FROM readings r JOIN accounts a ON a.id = r.account_id WHERE r.account_id = ? AND r.period = ? AND {billing.READ} "
                         "AND a.status <> 'closed' AND NOT EXISTS (SELECT 1 FROM bills b WHERE b.account_id = r.account_id "
                         "AND b.period = r.period AND b.status = 'issued')", (account_id, period)))


def dues_start(c, account_id):
    """The first month a dues receipt may charge: the billing month, or the statement month while its bill is waiting."""
    period, current = statement_period(c), billing.current_period(c)
    return min(period, current) if is_bill_waiting(c, account_id, period) else current


def account_entries(c, account_id):
    return c.all(f'SELECT {statements.LEDGER_COLUMNS} FROM ledger_entries WHERE account_id = ?', (account_id,))


def still_owed(c, account_id, purpose):
    """Centavos still owed of one purpose ('bill', 'dues' or 'misc')."""
    aging = ledger.fifo_open_charges(account_entries(c, account_id))
    return sum(charge.open_cents for charge in aging.open_charges if charge.purpose == purpose)


def find_receipt(c, receipt_type, number):
    """The id of the payment already recorded under this receipt, or None."""
    return c.scalar('SELECT id FROM payments WHERE receipt_type = ? AND receipt_no = ?', (receipt_type, number))


def unused_number(c, receipt_type, number, marks):
    """The receipt number with the first mark behind it that no payment carries yet, or None."""
    return next((number + mark for mark in marks if not find_receipt(c, receipt_type, number + mark)), None)


_TYPED_PART = re.compile(r'(\d+)\s*-?\s*([A-Za-z])')


def written_part(number):
    """'687a' or '687 - A' as 687-A. One receipt for several kinds of fees is saved once per kind with a letter behind
    the number (office, 2026-12-10), written the one way the duplicate marks (-B, -C) already are."""
    match = _TYPED_PART.fullmatch(number.strip())
    return f'{match[1]}-{match[2].upper()}' if match else number


# The paper is chosen in its own box, yet staff also type it in the number box ("AR 582-B", office 2026-12-10): such a
# number never meets the same receipt written plainly (Excel, the pad's series), so the name in front is dropped.
_PAPER_IN_FRONT = re.compile(r'(?:OR|AR|SI)?[\s.#:]*(?:NO\.?)?[\s.#:]*(?=\d)', re.IGNORECASE)


def typed_number(number):
    """A receipt number as typed at the window, saved one way: 'AR 582-B', 'OR# 17391', 'No. 651a' as 582-B, 17391, 651-A.
    Only a paper name, "No." and marks before the first digit are dropped; anything else is kept as typed."""
    number = number.strip()
    front = _PAPER_IN_FRONT.match(number)
    return written_part(number[front.end():] if front else number)


def drop_paper_from_numbers(c):
    """Posted receipts saved before `typed_number` with the paper in the number ("AR 582-B") get the plain number; returns
    (changed, left). Runs at every start and finds nothing once done. Left as typed: a receipt whose plain number is
    already another payment or a spoiled receipt on that paper (a person decides which is right)."""
    digits = ', '.join(f"'{digit}'" for digit in '0123456789')
    payments = c.all(f"SELECT id, receipt_type, receipt_no FROM payments WHERE status = 'posted' AND SUBSTR(receipt_no, 1, 1) NOT IN ({digits})")
    changed = left = 0
    for payment in payments:
        plain = typed_number(payment['receipt_no'])
        if plain == payment['receipt_no']:
            continue
        if find_receipt(c, payment['receipt_type'], plain) or c.scalar(
                "SELECT 1 FROM spoiled_receipts WHERE receipt_type = ? AND receipt_no = ? AND status = 'spoiled'", (payment['receipt_type'], plain)):
            left += 1
            continue
        if c.update('payments', payment['id'], {'receipt_no': plain}, only_if={'receipt_no': payment['receipt_no']}):
            audit.log(c, None, 'payment.number', 'payment', payment['id'], {'receipt_no': payment['receipt_no']}, {'receipt_no': plain},
                      reason='The paper was typed in the receipt number box; the paper is kept in its own box (office, December 10, 2026).')
            changed += 1
    return changed, left


def number_forms(number):
    """Every way one receipt number is written: the pads print zeros in front ("AR 0651") that Excel drops ("651")."""
    bare = number.lstrip('0')
    if not (number.isascii() and number.isdigit() and bare):
        return (number,)
    return tuple(bare.zfill(width) for width in range(len(bare), max(MAX_PADDED_DIGITS, len(number)) + 1))


def _in_forms(number):
    forms = number_forms(number)
    return f"IN ({', '.join('?' * len(forms))})", forms


def find_written_otherwise(c, receipt_type, number):
    """The posted payment on this paper whose number is this one with other zeros in front, or None."""
    others = [form for form in number_forms(number) if form != number]
    if not others:
        return None
    return c.one("SELECT p.id, p.account_id, p.status, p.receipt_type, p.receipt_no, p.amount_cents, p.paid_on, p.payer_name, "
                 "COALESCE(NULLIF(p.payer_name, ''), a.name) AS name FROM payments p JOIN accounts a ON a.id = p.account_id "
                 f"WHERE p.receipt_type = ? AND p.status = 'posted' AND p.receipt_no IN ({', '.join('?' * len(others))}) "
                 'ORDER BY p.created_at LIMIT 1', (receipt_type, *others))


def find_twin(c, receipt_type, number):
    """The posted dues or miscellaneous payment with this number on another kind of paper, or None. The papers of dues and
    fees have number series of their own, but the same receipt is easily typed once as SI and once as AR."""
    same_number, forms = _in_forms(number)
    return c.one("SELECT p.id, p.receipt_type, p.receipt_no, p.amount_cents, p.paid_on, COALESCE(NULLIF(p.payer_name, ''), a.name) AS name "
                 'FROM payments p JOIN accounts a ON a.id = p.account_id '
                 f"WHERE p.receipt_no {same_number} AND p.receipt_type IN ('SI', 'AR', 'OR') AND p.receipt_type <> ? AND p.status = 'posted' AND EXISTS "
                 "(SELECT 1 FROM ledger_entries l WHERE l.payment_id = p.id AND l.kind = 'payment' AND l.applies_to IN ('dues', 'misc')) "
                 'ORDER BY p.created_at LIMIT 1', (*forms, receipt_type))


def last_receipt_no(c, receipt_type, purpose):
    """The receipt number typed last for this purpose ('' when none): a guide for the cashier, newest first by index."""
    return c.scalar('SELECT p.receipt_no FROM payments p WHERE p.receipt_type = ? AND EXISTS (SELECT 1 FROM ledger_entries l '
                    "WHERE l.payment_id = p.id AND l.kind = 'payment' AND l.applies_to = ?) ORDER BY p.created_at DESC LIMIT 1",
                    (receipt_type, purpose)) or ''


# --- water ----------------------------------------------------------------------------------------------

def takes_water_payment(c, account_id, owed_cents):
    """Whether the cashier offers Water Bills for this homeowner. One who pays monthly dues only has the dues and the fees
    (office, 2026-12-12), except while an old water bill is still owed: that money must stay payable."""
    return owed_cents > 0 or bool(c.scalar(f'SELECT 1 FROM accounts a WHERE a.id = ? AND {billing.HAS_WATER}', (account_id,)))


def takes_dues_payment(c, account_id, owed_cents):
    """Whether the cashier offers Monthly Dues: not for a homeowner with a water bill only (accounts.has_dues), except while old
    dues are still owed."""
    return owed_cents > 0 or bool(c.scalar('SELECT has_dues FROM accounts WHERE id = ?', (account_id,)))


def column_months(period):
    """{part: which month's bill} in words, for the five boxes of a water receipt."""
    previous = statements.add_months(period, -1)
    return {'current': statements.month_label(period), 'previous': statements.month_label(previous),
            'old': f'before {statements.month_label(previous)}', 'system_loss': 'any month', 'penalty': 'any month'}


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


def water_lines(aging, period, amounts, *, allow_over=False, is_waiting=False):
    """[(open charge or None, centavos, part)]: which charges each box pays, oldest first inside a box. Pure.

    Money beyond what is owed is accepted on Current only (credit for the next bill), and only when nothing else is
    owed; otherwise it is nearly always a typing mistake and has to be confirmed. `allow_over` keeps it, under its own
    box. `is_waiting`: the month's bill is not issued yet, so Current and System loss have no charge to pay but are right.
    """
    lines = []
    owed = water_owed(aging, period)
    left = {part: max(0, owed[part] - amounts.get(part, 0)) for part in ledger.WATER_PARTS if part != 'current'}
    for part, label in ledger.WATER_PARTS.items():
        mine = [ch for ch in aging.open_charges if ch.purpose == 'bill' and ledger.water_part(ch, period) == part]
        for charge, cents in receipts.spread(mine, amounts.get(part, 0)):
            if charge is not None:
                lines.append((charge, cents, part))
            elif is_waiting and part in KEPT_PARTS:
                lines.append((None, cents, part))
            elif part == 'current' and (allow_over or not any(left.values())):
                lines.append((None, cents, ledger.ADVANCE))
            elif allow_over:
                lines.append((None, cents, part))
            elif part == 'current':
                others = ', '.join(f'{ledger.WATER_PARTS[key]} {format_pesos(unpaid)}' for key, unpaid in left.items() if unpaid)
                raise NeedsConfirm(f'{label}: only {format_pesos(owed[part])} is owed there, {format_pesos(owed[part] + cents)} was typed, and '
                                   f'there is still an unpaid balance: {others}. Type the extra in that box, unless the receipt really says this.', 'over')
            else:
                raise NeedsConfirm(f'{label}: only {format_pesos(owed[part])} is owed there, {format_pesos(owed[part] + cents)} was typed. Type any '
                                   'extra under Current bill (it becomes credit), unless the receipt really says this.', 'over')
    return lines


def record_water(c, user, account, amounts, receipt, *, allow_over=False, settle_excel_days=False, imported_from=''):
    """Save one water payment; returns its id. `amounts` is {part: centavos}.

    A receipt dated before BALANCES_FROM pays only what was owed on its day: the balances brought from Excel and any
    charge posted by then, oldest first. What it paid beyond them was a bill Excel had already settled and left off the
    November statement (office visit 2026-12-05: OR 15398 paid ₱2,050 still on the statement and ₱1,090 already taken
    off, and the ₱1,090 had lowered the December bill). That part is recorded as a charge the receipt itself pays, so the
    paper's amount is kept and no balance moves. NeedsConfirm('excel_days') asks first; `settle_excel_days` is the yes."""
    total = sum(amounts.values())
    if total <= 0 or any(cents < 0 for cents in amounts.values()):
        raise UserError('The amount paid must be more than zero.')
    if receipt.paid_on < BALANCES_FROM:
        lines, settled = _plan_excel_days_water(c, account, total, receipt.paid_on)
    else:
        lines, settled = _plan_water(c, account, amounts, allow_over), 0
    payment_id = _insert_payment(c, user, account, total, receipt)  # the day's cash drawer is asked about first
    if settled and not settle_excel_days:
        # Raised inside the caller's transaction, so the payment just inserted is rolled back with it.
        raise NeedsConfirm(excel_days_question(receipt, total - settled, settled), 'excel_days')
    if settled:
        lines.append((_settled_in_excel_charge(c, user, account, payment_id, receipt, settled), settled, 'old', None))
    kept_for = _post_water(c, user, account, payment_id, receipt, lines)
    _log(c, user, account, payment_id, receipt, total, 'bill', WATER_MEMO, imported_from,
         parts={part: cents for part, cents in amounts.items() if cents}, **({'kept_for': kept_for} if kept_for else {}),
         **({'settled_in_excel': settled} if settled else {}))
    return payment_id


def excel_days_question(receipt, on_balances, settled, what='a bill'):
    paid = (f'{format_pesos(on_balances)} of it pays the balance owed on that day. The other {format_pesos(settled)}'
            if on_balances else f'Nothing was owed here on that day, so all {format_pesos(settled)} of it')
    return (f'{receipt.type} {receipt.number} is dated {statements.long_date(receipt.paid_on)}, before the balances were taken '
            f'from the November statements ({statements.long_date(BALANCES_FROM)}). {paid} paid {what} Excel had already settled, '
            'which is not in the system: it is recorded as paid on this receipt and changes no balance. If this receipt is '
            'for this homeowner, save it.')


def _plan_excel_days_water(c, account, total, paid_on):
    """([(open charge, centavos, part, None)], centavos beyond them): the receipt pays the water balances brought from
    Excel and the charges posted by its day, oldest first; never a bill the system issued after it."""
    aging = ledger.fifo_open_charges(account_entries(c, account['id']))
    period = statement_period(c)
    payable = [ch for ch in aging.open_charges if ch.purpose == 'bill' and (ch.kind == 'opening' or ch.posted_on <= paid_on)]
    lines = [(charge, cents, ledger.water_part(charge, period), None) for charge, cents in receipts.spread(payable, total) if charge]
    return lines, total - sum(cents for _, cents, _, _ in lines)


def _plan_excel_days_dues(c, account, total, paid_on):
    """([(open dues charge, centavos)], centavos beyond them): like _plan_excel_days_water. Without it a receipt of the
    Excel days paid the dues of the billing month, though Excel had already counted it: a month given for free."""
    aging = ledger.fifo_open_charges(account_entries(c, account['id']))
    payable = [ch for ch in aging.open_charges if ch.purpose == 'dues' and (ch.kind == 'opening' or ch.posted_on <= paid_on)]
    covered = [(charge, cents) for charge, cents in receipts.spread(payable, total) if charge]
    return covered, total - sum(cents for _, cents in covered)


def _settled_in_excel_charge(c, user, account, payment_id, receipt, cents, purpose='bill'):
    """What the receipt paid that Excel settled and never passed on. It carries the payment's id, so a void takes it
    back together with the money that paid it."""
    period = receipt.paid_on[:7]
    words = SETTLED_IN_EXCEL if purpose == 'bill' else DUES_SETTLED_IN_EXCEL
    entry_id = ledger.post(c, account['id'], 'opening', cents, period=period, user=user, payment_id=payment_id,
                           posted_on=receipt.paid_on, applies_to=purpose,
                           memo=f'{words}: paid with {receipt.type} {receipt.number}')
    return ledger.OpenCharge(entry_id, 'opening', period, receipt.paid_on, words, cents, cents, purpose)


def _plan_water(c, account, amounts, allow_over):
    """[(open charge or None, centavos, part, month the money is kept for or None)]."""
    aging = ledger.fifo_open_charges(account_entries(c, account['id']))
    period = statement_period(c)
    is_waiting = is_bill_waiting(c, account['id'], period)
    return [(charge, cents, part, period if charge is None and is_waiting and part in KEPT_PARTS else None)
            for charge, cents, part in water_lines(aging, period, amounts, allow_over=allow_over, is_waiting=is_waiting)]


def _post_water(c, user, account, payment_id, receipt, lines):
    """Returns the month some of the money is kept for, or ''."""
    for charge, cents, part, kept_for in lines:
        memo = WATER_MEMO if kept_for is None else f'Water bill {statements.month_label(kept_for)}, paid before it was issued'
        _post_line(c, user, account, payment_id, receipt, cents, 'bill', part, charge.entry_id if charge else None, memo, period=kept_for)
    return next((kept_for for *_, kept_for in lines if kept_for), '')


# --- monthly dues -------------------------------------------------------------------------------------------

def dues_owed(aging):
    return sum(ch.open_cents for ch in aging.open_charges if ch.purpose == 'dues')


def unpaid_dues_months(aging, rate):
    """How many months the unpaid dues are. A balance from Excel is one line however many months it holds."""
    return -(-dues_owed(aging) // rate) if rate > 0 else 0


def plan_dues(entries, months, period, rate, prepaid=''):
    """What paying `months` months of dues covers: ([(open dues charge, centavos)], [new months to charge]).

    Unpaid dues come first, oldest first; the rest are the next months from the billing month on that have no dues
    charge yet (dues paid ahead). Pure function, so the amounts on the screen and the save agree.
    """
    aging = ledger.fifo_open_charges(entries)
    unpaid = unpaid_dues_months(aging, rate)
    pay = min(dues_owed(aging), months * rate)
    covered = [(ch, cents) for ch, cents in receipts.spread([ch for ch in aging.open_charges if ch.purpose == 'dues'], pay) if ch]
    charged = charged_dues_periods(entries, prepaid)
    new_periods, cursor = [], period
    while unpaid + len(new_periods) < months:
        if cursor not in charged:
            new_periods.append(cursor)
        cursor = statements.add_months(cursor, 1)
    return covered, new_periods


def charged_dues_periods(entries, prepaid=''):
    """Billing months whose dues are charged (paid or not), the months a receipt paid out of dues brought from Excel
    (is_excel_dues_month), and every month up to `prepaid`: the dues the homeowner paid before the system, in the Excel
    days (prepaid.py). Those count as charged and paid, so nothing charges them again."""
    reversed_ids = {e['reverses_id'] for e in entries if e['reverses_id']}
    charged = {e['period'] for e in entries if (e['kind'] == 'dues' or is_excel_dues_month(e)) and e['period']
               and e['id'] not in reversed_ids}
    return charged | prepaid_periods(prepaid)


def is_excel_dues_month(entry):
    """A dues payment line that paid one named month out of a dues balance brought from Excel as one line ("Monthly dues
    - extra months"): it pays that balance (pays_id) and keeps the month it was for in `period`. Lines kept for a bill not
    issued yet name a month but no charge (ledger.is_kept_for_month), so the two never mix."""
    return (entry['kind'] == 'payment' and entry.get('applies_to') == 'dues' and bool(entry.get('pays_id'))
            and bool(entry['period']))


def prepaid_periods(prepaid):
    """The billing months up to `prepaid` that any receipt or statement could still name ('' -> none)."""
    if not prepaid:
        return set()
    return {statements.add_months(prepaid, -back) for back in range(PREPAID_MONTHS_BACK + 1)}


def prepaid_through(c, account_id):
    """The billing month whose dues were the last paid before the system, '' when none."""
    return c.scalar('SELECT dues_prepaid_through FROM accounts WHERE id = ?', (account_id,)) or ''


def dues_amount(covered, new_periods, rate):
    return sum(cents for _, cents in covered) + rate * len(new_periods)


def record_dues(c, user, account, months, receipt, *, first_period=None, imported_from=''):
    """Save one monthly dues payment; returns its id. Months not charged yet are charged by the same receipt, from
    `first_period` (a billing month from `dues_periods_offered`, sent by a cashier page of before From/To), else from the
    billing month."""
    rate = dues_rate(c)
    entries = account_entries(c, account['id'])
    most = unpaid_dues_months(ledger.fifo_open_charges(entries), rate) + MAX_DUES_AHEAD
    if not 1 <= months <= most:
        raise UserError(f'Choose from 1 to {most} months of dues.')
    covered, new_periods = plan_dues(entries, months, _first_period(c, account, first_period), rate, prepaid_through(c, account['id']))
    return _save_dues(c, user, account, covered, new_periods, dues_amount(covered, new_periods, rate), rate, receipt, imported_from)


def record_dues_amount(c, user, account, amount_cents, receipt, *, first_period=None, allow_years=False, settle_excel_days=False,
                       named_until='', imported_from=''):
    """Save a dues receipt of any amount: unpaid dues first, then whole months ahead. What is less than a month, or more
    than a year ahead, stays as dues credit, so the payment is always exactly the amount of the receipt.

    A receipt dated before BALANCES_FROM pays only the dues balances brought from Excel and the dues charged by its day,
    then the months after the Excel statements that it names (`named_until`, a dues month): those were paid ahead. The rest
    was settled in Excel, like record_water. NeedsConfirm('excel_days') asks first; `settle_excel_days` is the yes."""
    rate = dues_rate(c)
    if amount_cents <= 0:
        raise UserError('The amount paid must be more than zero.')
    if receipt.paid_on >= BALANCES_FROM:
        covered, new_periods = _plan_dues_amount(c, account, amount_cents, rate, allow_years, _first_period(c, account, first_period))
        return _save_dues(c, user, account, covered, new_periods, amount_cents, rate, receipt, imported_from)
    covered, left = _plan_excel_days_dues(c, account, amount_cents, receipt.paid_on)
    new_periods = excel_days_months_ahead(account_entries(c, account['id']), named_until, left, rate, prepaid_through(c, account['id']))
    settled = left - rate * len(new_periods)
    payment_id = _insert_payment(c, user, account, amount_cents, receipt)   # the day's cash drawer is asked about first
    if settled and not settle_excel_days:
        raise NeedsConfirm(excel_days_question(receipt, amount_cents - settled, settled, 'dues'), 'excel_days')
    if settled:
        covered.append((_settled_in_excel_charge(c, user, account, payment_id, receipt, settled, 'dues'), settled))
    label = _post_dues(c, user, account, payment_id, receipt, covered, new_periods, amount_cents, rate)
    _log(c, user, account, payment_id, receipt, amount_cents, 'dues', label, imported_from,
         dues_months=sorted({ch.period for ch, _ in covered if ch.kind == 'dues'} | set(new_periods)),
         **({'settled_in_excel': settled} if settled else {}))
    return payment_id


# The last statements made in Excel: their balances came into the system, so a receipt of the Excel days paid the dues of
# their months and older, but not those of the months after them, which a receipt may name ("NOV 2026 - OCT 2027 MD").
EXCEL_STATEMENT_PERIOD = BALANCES_FROM[:7]


def excel_days_months_ahead(entries, named_until, cents, rate, prepaid=''):
    """The billing months a receipt of the Excel days paid ahead: from the first statement after the Excel ones up to the
    one that collects `named_until` (the last dues month written on the receipt, '' when none), skipping months already
    charged or paid before the system, as many as `cents` pays. Pure."""
    if not named_until or rate <= 0:
        return []
    last, charged = statements.add_months(named_until, 1), charged_dues_periods(entries, prepaid)
    months, period = [], statements.add_months(EXCEL_STATEMENT_PERIOD, 1)
    while period <= last and len(months) < min(cents // rate, MAX_DUES_AHEAD):
        if period not in charged:
            months.append(period)
        period = statements.add_months(period, 1)
    return months


def dues_periods_offered(c):
    """The billing months a dues receipt may name (Jorell, 2026-12-04: a receipt of November 14 paid January to December
    2026, and the system put it on October 2026 to September 2027). Two years back covers a homeowner who never paid in
    the system (Phase 2A). Ahead, they reach the dues of December of next year (office visit 2026-12-05: paid in December
    for October to December 2026 and all of 2027), and at least a year."""
    current = billing.current_period(c)
    first = statements.add_months(current, -DUES_MONTHS_BACK)
    # The billing month that collects December's dues is the January after it.
    last = max(f'{int(current[:4]) + 2}-01', statements.add_months(current, MAX_DUES_AHEAD))
    periods = [first]
    while periods[-1] < last:
        periods.append(statements.add_months(periods[-1], 1))
    return periods


def is_dues_month(text):
    """True for a month as From and To send it (YYYY-MM)."""
    return bool(_MONTH.fullmatch(text or ''))


def dues_range(c, first_month, last_month, *, one_year=True):
    """The billing months that collect the dues of `first_month` to `last_month` (YYYY-MM, the months as the office and the
    receipt name them), both counted: "from October to November" is two months. A new receipt covers one year (Jorell,
    2026-12-05): October 2026 to March 2027 is refused, the next year is a receipt of its own. `one_year=False` is for
    correcting a receipt already given: the office wrote receipts across two years until then (53 in 2026 alone)."""
    if not (is_dues_month(first_month) and is_dues_month(last_month)):
        raise UserError('Choose the months of dues in From and To.')  # fail closed: a typed or stale value is refused
    if last_month < first_month:
        raise UserError('The month in "To" is before the month in "From". Choose the months again.')
    if one_year and first_month[:4] != last_month[:4]:
        raise UserError(f'One receipt covers one year: choose From and To in {first_month[:4]}. '
                        f'The months of {last_month[:4]} are paid on a receipt of their own.')
    offered = dues_periods_offered(c)
    first, last = statements.add_months(first_month, 1), statements.add_months(last_month, 1)
    if first not in offered or last not in offered:
        raise UserError(f'Choose months from {statements.month_label(statements.dues_month(offered[0]))} to '
                        f'{statements.month_label(statements.dues_month(offered[-1]))}.')
    return offered[offered.index(first):offered.index(last) + 1]


def default_dues_range(entries, start, prepaid=''):
    """(From, To) billing months the cashier sees first: From is the oldest month without dues paid (Jorell, 2026-12-04),
    To the billing month `start`, or From when that is later (dues paid ahead), never past December of From's year."""
    aging = ledger.fifo_open_charges(entries)
    unpaid = sorted(ch.period for ch in aging.open_charges if ch.purpose == 'dues' and ch.kind == 'dues' and ch.period)
    charged = charged_dues_periods(entries, prepaid)
    if unpaid:
        first = unpaid[0]
    elif charged:
        first = statements.add_months(max(charged), 1)
    else:
        first = start
    year_end = f'{int(statements.dues_month(first)[:4]) + 1}-01'  # the billing month that collects December's dues
    return first, min(max([first, start] + unpaid), year_end)


def dues_month_costs(entries, periods, rate, prepaid=''):
    """{billing month: centavos that month's dues cost on this receipt, or None when the month cannot be paid here}."""
    open_by_period, charged = _dues_open_by_period(entries), charged_dues_periods(entries, prepaid)
    return {period: _dues_month_cost(open_by_period, charged, period, rate) for period in periods}


def plan_dues_months(entries, periods, rate, prepaid=''):
    """What paying the dues months `periods` (oldest first) covers: ([(open dues charge, centavos)], [months to charge],
    [(dues balance from Excel, centavos, month)]). Pure.

    Each month is one month of dues: what is unpaid of its charge; else a month's worth of a dues balance brought from
    Excel, when the month is old enough to be in it; else a new charge. A month already paid, or charged on a water
    statement, is refused, so a receipt never pays a month twice.

    Why the Excel balance comes before a new charge (office visit 2026-12-05): a statement's "AUGUST-SEPT ₱200" came in as
    one ₱100 line of earlier months with no month named. A receipt for August and September then charged both months
    again and left that ₱100 owing, though it was the same August."""
    open_by_period, charged = _dues_open_by_period(entries), charged_dues_periods(entries, prepaid)
    balances = excel_dues_balances(entries)
    left = {balance.entry_id: balance.open_cents for balance in balances}
    covered, new_periods, from_excel = [], [], []
    for period in periods:
        month = statements.month_label(statements.dues_month(period))
        if _dues_month_cost(open_by_period, charged, period, rate) is None:
            raise UserError(f'The dues of {month} are already paid, or they are on a water statement (pay those on the Water Bills '
                            'tab). Choose the months again.')
        if period not in charged:
            # The balance belongs to the statement after its own month, so it holds only months up to that one.
            balance = next((b for b in balances if period <= b.period and left[b.entry_id] >= rate), None)
            if balance is None:
                new_periods.append(period)
            else:
                left[balance.entry_id] -= rate
                from_excel.append((balance, rate, period))
            continue
        remaining = rate
        for charge in open_by_period[period]:
            share = min(remaining, charge.open_cents)
            covered.append((charge, share))
            remaining -= share
            if remaining == 0:
                break
    return covered, new_periods, from_excel


def record_dues_months(c, user, account, periods, receipt, *, imported_from=''):
    """Save one dues receipt that names its months (`periods`, billing months from `dues_range`); returns its id."""
    rate = dues_rate(c)
    covered, new_periods, from_excel = plan_dues_months(account_entries(c, account['id']), periods, rate,
                                                        prepaid_through(c, account['id']))
    total = dues_amount(covered, new_periods, rate) + sum(cents for _, cents, _ in from_excel)
    return _save_dues(c, user, account, covered, new_periods, total, rate, receipt, imported_from, from_excel=from_excel)


def dues_months_of(c, payment):
    """The dues charges a receipt made and that still stand, oldest month first: [{id, period, amount_cents}]."""
    return c.all("SELECT id, period, amount_cents FROM ledger_entries WHERE payment_id = ? AND account_id = ? AND kind = 'dues' "
                 'AND id NOT IN (SELECT reverses_id FROM ledger_entries WHERE reverses_id IS NOT NULL) ORDER BY period',
                 (payment['id'], payment['account_id']))


def change_dues_months(c, user, payment, periods, reason):
    """Put the dues months a receipt paid on the months it really named (office visit 2026-12-05: a year of dues taken before
    From and To landed on the wrong months). The receipt, its amount and the cash stay as they are: the months that move are
    taken back and charged again on the new months, with the same receipt. Returns False when the months are already these.

    The receipt's money then pays the new months. When other dues months are still unpaid, the money would pay those first
    (oldest first), so that is refused: the office settles them before moving the months."""
    if payment['status'] != 'posted':
        raise UserError('This payment is voided. Only a posted dues receipt can have its months changed.')
    entries = account_entries(c, payment['account_id'])
    reversed_ids = {e['reverses_id'] for e in entries if e['reverses_id']}
    if any(e['payment_id'] == payment['id'] and is_excel_dues_month(e) and e['id'] not in reversed_ids for e in entries):
        raise UserError('Part of this receipt paid dues brought from Excel, so its months cannot be moved here. '
                        'Void the receipt and record it again with the right months.')
    made = dues_months_of(c, payment)
    if not made:
        raise UserError('This receipt did not charge any months of dues, so there are no months to change.')
    old = [row['period'] for row in made]
    if periods == old:
        return False
    if len(periods) != len(old):
        raise UserError(f'This receipt paid {len(old)} month{"s" if len(old) != 1 else ""} of dues. Choose {len(old)} months '
                        '(the months in From and To both count).')
    unpaid_before = [ch for ch in ledger.fifo_open_charges(entries).open_charges if ch.purpose == 'dues']
    charged = charged_dues_periods(entries, prepaid_through(c, payment['account_id'])) - set(old)
    for period in periods:
        if period in charged:
            raise UserError(f'The dues of {statements.month_label(statements.dues_month(period))} already have a charge (a water statement '
                            'or another receipt). Choose other months.')
    memo = f'Months of {receipts.receipt_label(payment)} changed: {reason}'
    leaving = [row for row in made if row['period'] not in periods]
    for row in leaving:
        ledger.reverse(c, row['id'], memo, user)
    # Each new month costs what the month it replaces cost, so the receipt's amount is spread exactly as before.
    for row, period in zip(leaving, [period for period in periods if period not in old]):
        ledger.post(c, payment['account_id'], 'dues', row['amount_cents'], period=period, memo='Monthly dues (paid at the cashier)',
                    user=user, payment_id=payment['id'], posted_on=payment['paid_on'])
    after = ledger.fifo_open_charges(account_entries(c, payment['account_id'])).open_charges
    if any(ch.purpose == 'dues' and ch.kind == 'dues' and ch.period in periods for ch in after):
        others = sorted({statements.month_label(statements.dues_month(ch.period)) if ch.kind == 'dues' and ch.period
                         else 'dues brought from Excel' for ch in unpaid_before})
        raise UserError(f'Other unpaid dues ({", ".join(others)}) would take this receipt’s money first, and the months chosen '
                        'would stay unpaid. Settle those first, then change the months.')
    audit.log(c, user, 'payment.dues_months', 'payment', payment['id'], {'months': old}, {'months': periods}, reason=reason)
    return True


def settle_off_statement(c, user, payment, reason):
    """A receipt that paid bills the office's Excel statement had already taken off (office, 2026-12-10: a receipt of
    November 21 for the July to September bills, while the statement printed that day still asked for all of its lines).
    Its money goes to a "settled in Excel" charge of its own, one per purpose, older than every other line, and the lines
    of the statement it had paid are owed again. The receipt, its payment lines and the cash stay as they are (day totals
    sum them): the statement lines a line was tied to (pays_id) are taken back and posted again unchanged, which frees
    that money to pay the settled charge. Refused when the receipt made charges of its own (dues months, fees, an earlier
    settlement), or when another receipt also paid one of those lines."""
    if payment['status'] != 'posted':
        raise UserError('This payment is voided. Only a posted receipt can be put on bills already off the Excel statement.')
    entries = account_entries(c, payment['account_id'])
    reversed_ids = {e['reverses_id'] for e in entries if e['reverses_id']}
    standing = [e for e in entries if e['kind'] != 'reversal' and e['id'] not in reversed_ids]
    if any(e['payment_id'] == payment['id'] and e['amount_cents'] > 0 for e in standing):
        raise UserError('This receipt already made charges of its own (dues months, fees or bills settled in Excel), so it is '
                        'not changed here. Void it and record it again if it is wrong.')
    lines = [e for e in standing if e['payment_id'] == payment['id'] and e['kind'] == 'payment']
    paid = {}
    for line in lines:
        purpose = line['applies_to'] or 'bill'
        if purpose not in ('bill', 'dues'):
            raise UserError('Only water bill and monthly dues receipts can be put on bills already off the Excel statement.')
        paid[purpose] = paid.get(purpose, 0) - line['amount_cents']
    charges = {e['id']: e for e in standing if e['amount_cents'] > 0}
    tied = {line['pays_id'] for line in lines if line['pays_id'] in charges}
    if any(e['pays_id'] in tied and e['payment_id'] != payment['id'] for e in standing if e['kind'] == 'payment'):
        raise UserError('Another receipt also paid the statement lines this receipt paid, so they cannot be freed here.')
    # Older than every line on the account, so the freed money pays it before anything the statement asks for.
    period = statements.add_months(min(ledger.charge_period(e) for e in charges.values()), -1)
    words = f'paid with {payment["receipt_type"]} {payment["receipt_no"]}, {OFF_STATEMENT}'
    for charge_id in sorted(tied):
        charge = charges[charge_id]
        ledger.reverse(c, charge_id, f'Owed again: {words}', user)
        ledger.post(c, payment['account_id'], charge['kind'], charge['amount_cents'], period=charge['period'], memo=charge['memo'],
                    user=user, bill_id=charge['bill_id'], posted_on=charge['posted_on'], applies_to=charge['applies_to'])
    settled = {}
    for purpose, cents in sorted(paid.items()):
        memo = f'{SETTLED_IN_EXCEL if purpose == "bill" else DUES_SETTLED_IN_EXCEL}: {words}'
        settled[purpose] = cents
        ledger.post(c, payment['account_id'], 'opening', cents, period=period, memo=memo, user=user, payment_id=payment['id'],
                    posted_on=payment['paid_on'], applies_to=purpose)
    audit.log(c, user, 'payment.off_statement', 'payment', payment['id'], None,
              {'settled_cents': settled, 'lines_owed_again': len(tied)}, reason=reason)


def _dues_open_by_period(entries):
    """{billing month: [unpaid monthly dues charges of that month]}. Dues brought from Excel as one balance have no
    month of their own; they are paid with an amount."""
    open_by_period = {}
    for charge in ledger.fifo_open_charges(entries).open_charges:
        if charge.purpose == 'dues' and charge.kind == 'dues' and charge.period:
            open_by_period.setdefault(charge.period, []).append(charge)
    return open_by_period


def excel_dues_balances(entries):
    """Unpaid dues balances brought from Excel as one line, oldest first (the import tags them 'dues', kind 'opening')."""
    return [charge for charge in ledger.fifo_open_charges(entries).open_charges
            if charge.purpose == 'dues' and charge.kind == 'opening' and charge.open_cents > 0]


def _dues_month_cost(open_by_period, charged, period, rate):
    if period not in charged:
        return rate
    if period in open_by_period:
        return min(rate, sum(charge.open_cents for charge in open_by_period[period]))
    return None


def _first_period(c, account, first_period):
    if not first_period:
        return dues_start(c, account['id'])
    if first_period not in dues_periods_offered(c):
        raise UserError('Choose the first month of dues from the list.')  # fail closed: a typed or stale month is refused
    return first_period


def dues_rate(c):
    rate = int(statements.office_settings(c)['dues_cents'])
    if rate <= 0:
        raise UserError('The monthly dues amount is not set. An administrator sets it in Admin > Settings.')
    return rate


def _plan_dues_amount(c, account, amount_cents, rate, allow_years, start):
    entries = account_entries(c, account['id'])
    aging = ledger.fifo_open_charges(entries)
    ahead = max(0, amount_cents - dues_owed(aging)) // rate
    if ahead > MAX_DUES_AHEAD:
        if not allow_years:
            raise NeedsConfirm(f'This receipt pays {ahead} months of dues ahead. Check the amount. If it is right, {MAX_DUES_AHEAD} months are '
                               'charged now and the rest stays as dues credit.', 'years')
        ahead = MAX_DUES_AHEAD
    covered = [(ch, cents) for ch, cents in receipts.spread([ch for ch in aging.open_charges if ch.purpose == 'dues'], amount_cents) if ch]
    charged, new_periods, cursor = charged_dues_periods(entries, prepaid_through(c, account['id'])), [], start
    while len(new_periods) < ahead:
        if cursor not in charged:
            new_periods.append(cursor)
        cursor = statements.add_months(cursor, 1)
    return covered, new_periods


def _save_dues(c, user, account, covered, new_periods, total, rate, receipt, imported_from, *, from_excel=()):
    payment_id = _insert_payment(c, user, account, total, receipt)
    label = _post_dues(c, user, account, payment_id, receipt, covered, new_periods, total, rate, from_excel)
    _log(c, user, account, payment_id, receipt, total, 'dues', label, imported_from,
         dues_months=sorted({ch.period for ch, _ in covered} | set(new_periods) | {month for *_, month in from_excel}))
    return payment_id


def _post_dues(c, user, account, payment_id, receipt, covered, new_periods, total, rate, from_excel=()):
    current = statement_period(c)
    label = dues_label(covered, new_periods, from_excel)
    for charge, cents in covered:
        for part, share in _dues_parts(charge, cents, current, rate):
            _post_line(c, user, account, payment_id, receipt, share, 'dues', part, charge.entry_id, label)
    for balance, cents, month in from_excel:   # the month goes on the line, so no later receipt charges it again
        _post_line(c, user, account, payment_id, receipt, cents, 'dues', ledger.month_part(month, current), balance.entry_id, label,
                   period=month)
    # Charges this payment creates carry its payment_id, so voiding the payment takes them back too.
    for month in new_periods:
        charge_id = ledger.post(c, account['id'], 'dues', rate, period=month, memo='Monthly dues (paid at the cashier)', user=user,
                                payment_id=payment_id, posted_on=receipt.paid_on)
        part = ledger.month_part(month, current) if month <= current else ledger.ADVANCE
        _post_line(c, user, account, payment_id, receipt, rate, 'dues', part, charge_id, label)
    credit = total - dues_amount(covered, new_periods, rate) - sum(cents for _, cents, _ in from_excel)
    if credit:
        _post_line(c, user, account, payment_id, receipt, credit, 'dues', ledger.ADVANCE, None, label)
    return label


def _dues_parts(charge, cents, current, rate):
    """[(part, centavos)]. A balance from Excel holds several months in one line: its newest month is that of the
    line, whatever is above one month of dues is older."""
    newest = ledger.month_part(charge.period, current)
    older = min(cents, max(0, charge.open_cents - rate)) if charge.kind == 'opening' else 0
    return [(part, share) for part, share in (('old', older), (newest, cents - older)) if share]


def dues_label(covered, new_periods, from_excel=()):
    """'Monthly dues Oct 2026', 'Monthly dues Oct 2026 to Dec 2026', 'Monthly dues, earlier months and Oct 2026'."""
    months = sorted({ch.period for ch, _ in covered if ch.kind == 'dues'} | set(new_periods) | {month for *_, month in from_excel})
    has_old = any(ch.kind == 'opening' for ch, _ in covered)
    words = [statements.short_month(statements.dues_month(month)) for month in months]
    span = words[0] if len(words) == 1 else f'{words[0]} to {words[-1]}' if words else ''
    if has_old:
        return 'Monthly dues, earlier months' + (f' and {span}' if span else '')
    return f'Monthly dues {span}'.strip()


# --- miscellaneous -------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Fee:
    """One kind of miscellaneous payment on a receipt; a receipt has each kind at most once."""
    kind: str           # ledger.MISC_KINDS
    details: str        # what exactly: the penalty's name, the rental
    amount_cents: int


def record_misc(c, user, account, fees, receipt, *, imported_from=''):
    """Save one miscellaneous receipt, for one kind of fee or several (Jorell, 2026-12-14: "tig box"); returns its id.
    Each fee is charged and paid by the same receipt, on lines of its own, so every report still counts it by its kind."""
    if not fees:
        raise UserError('Type the amount beside what is paid.')
    for fee in fees:
        _check_fee(fee)
    if len({fee.kind for fee in fees}) != len(fees):
        raise UserError('One kind of payment is on this receipt twice. Type its total once.')
    total, labels = sum(fee.amount_cents for fee in fees), [_fee_label(fee) for fee in fees]
    payment_id = _insert_payment(c, user, account, total, receipt)
    for fee, label in zip(fees, labels):
        _post_misc(c, user, account, payment_id, receipt, fee, label)
    _log(c, user, account, payment_id, receipt, total, 'misc', '; '.join(labels), imported_from)
    return payment_id


def _check_fee(fee):
    if fee.kind not in ledger.MISC_KINDS:
        raise UserError('Choose what the miscellaneous payment is for.')
    if fee.kind == ledger.GATE:
        raise UserError('The gate collection is not taken at the cashier: it is entered once a day under Accounting > Gate collection.')
    if fee.amount_cents <= 0:
        raise UserError(f'{ledger.MISC_KINDS[fee.kind]}: the amount paid must be more than zero.')
    if fee.kind in MISC_NEEDS_DETAILS and not fee.details:
        raise UserError(MISC_NEEDS_DETAILS[fee.kind])


def _fee_label(fee):
    kind = ledger.MISC_KINDS[fee.kind]
    return 'Miscellaneous: ' + (fee.details if fee.kind == 'others' else f'{kind}, {fee.details}' if fee.details else kind)


def _post_misc(c, user, account, payment_id, receipt, fee, label):
    charge_id = ledger.post(c, account['id'], 'other', fee.amount_cents, period=billing.current_period(c), memo=label, user=user,
                            payment_id=payment_id, posted_on=receipt.paid_on, applies_to='misc', part=fee.kind, detail=fee.details)
    _post_line(c, user, account, payment_id, receipt, fee.amount_cents, 'misc', fee.kind, charge_id, label, detail=fee.details)


# --- payers without a homeowner account -------------------------------------------------------------------

def walk_in_account(c, user):
    """The hidden account for payers who are not homeowners, made on first use."""
    return _hidden_account(c, user, WALK_IN_ID)


def name_later_account(c, user):
    """The hidden account for payments whose homeowner is named later, made on first use."""
    return _hidden_account(c, user, NAME_LATER_ID)


def _hidden_account(c, user, account_id):
    found = c.one('SELECT id, name, account_no FROM accounts WHERE id = ?', (account_id,))
    if found:
        return found
    phase_id = c.scalar('SELECT id FROM phases ORDER BY code LIMIT 1')
    if phase_id is None:
        raise UserError('Add a phase first.')
    account_no, name = _HIDDEN_ACCOUNTS[account_id]
    now = db.now()
    try:
        # Closed and hidden: never read, billed, listed or counted as a homeowner.
        c.insert('accounts', {'id': account_id, 'phase_id': phase_id, 'account_no': account_no, 'name': name, 'address': '',
                              'category': 'residential', 'status': 'closed', 'is_hidden': 1, 'created_at': now, 'updated_at': now,
                              'updated_by': user['id']})
    except db.IntegrityError:
        raise UserError('Someone else recorded the first such payment at the same moment. Press Save again.') from None
    return {'id': account_id, 'name': name, 'account_no': account_no}


def record_name_later(c, user, purpose, parts, receipt, *, imported_from=''):
    """Save a water or dues receipt whose homeowner is not known yet; returns its id. `parts` is {column: centavos}. It
    counts in the day's collections at once; nothing is paid on any account until assign()."""
    total = sum(parts.values())
    if total <= 0 or any(cents < 0 for cents in parts.values()):
        raise UserError('The amount paid must be more than zero.')
    account = name_later_account(c, user)
    label = WATER_MEMO if purpose == 'bill' else 'Monthly dues'
    payment_id = _insert_payment(c, user, account, total, receipt)
    for part, cents in parts.items():
        if cents:
            _post_line(c, user, account, payment_id, receipt, cents, purpose, part, None, label)
    _log(c, user, account, payment_id, receipt, total, purpose, label, imported_from)
    alerts.sync_to_settle(c)
    return payment_id


def record_misc_name_later(c, user, fees, receipt, *, imported_from=''):
    """record_misc for a receipt whose homeowner is not known yet."""
    payment_id = record_misc(c, user, name_later_account(c, user), fees, receipt, imported_from=imported_from)
    alerts.sync_to_settle(c)
    return payment_id


def assign(c, user, payment, account, *, payer_name='', reason='', named_until=''):
    """Give a payment taken without a name to its homeowner; False when somebody already did (or it was voided). A fee may
    also turn out to be of somebody who is not a homeowner (the walk-in account, with `payer_name`).

    Its lines on the hidden account are reversed and posted on the homeowner's account under the same receipt, so a
    payment's lines are always the ones on the payment's own account (other readers rely on it).
    """
    moved = c.update('payments', payment['id'], {'account_id': account['id'], 'payer_name': payer_name},
                     only_if={'account_id': NAME_LATER_ID, 'status': 'posted'})
    if not moved:
        return False
    lines = c.all("SELECT id, kind, amount_cents, applies_to, part, memo, detail FROM ledger_entries WHERE payment_id = ? AND account_id = ? "
                  "AND kind <> 'reversal' AND id NOT IN (SELECT reverses_id FROM ledger_entries WHERE reverses_id IS NOT NULL)",
                  (payment['id'], NAME_LATER_ID))
    for line in lines:
        ledger.reverse(c, line['id'], f"Given to homeowner {account['account_no']}", user)
    paid = [line for line in lines if line['kind'] == 'payment']
    purpose, total = paid[0]['applies_to'], -sum(line['amount_cents'] for line in paid)
    if account['id'] == WALK_IN_ID and (purpose != 'misc' or not payer_name):
        raise UserError('Only a miscellaneous payment, with a name on it, can be of somebody who is not a homeowner.')
    receipt = Receipt(payment['receipt_type'], payment['receipt_no'], payment['paid_on'], payment['method'])
    kept_for, settled = '', 0
    # A receipt of the Excel days pays only what was owed on its day, as when it is recorded with its homeowner: the
    # homeowner was already chosen by a person, so what Excel settled is settled without asking again.
    if purpose == 'bill' and payment['paid_on'] < BALANCES_FROM:
        lines, settled = _plan_excel_days_water(c, account, total, payment['paid_on'])
        if settled:
            lines.append((_settled_in_excel_charge(c, user, account, payment['id'], receipt, settled), settled, 'old', None))
        _post_water(c, user, account, payment['id'], receipt, lines)
    elif purpose == 'bill':
        amounts = dict.fromkeys(ledger.WATER_PARTS, 0)
        for line in paid:
            amounts[line['part']] -= line['amount_cents']
        kept_for = _post_water(c, user, account, payment['id'], receipt, _plan_water(c, account, amounts, True))
    elif purpose == 'dues' and payment['paid_on'] < BALANCES_FROM:
        rate = dues_rate(c)
        covered, left = _plan_excel_days_dues(c, account, total, payment['paid_on'])
        ahead = excel_days_months_ahead(account_entries(c, account['id']), named_until, left, rate, prepaid_through(c, account['id']))
        settled = left - rate * len(ahead)
        if settled:
            covered.append((_settled_in_excel_charge(c, user, account, payment['id'], receipt, settled, 'dues'), settled))
        _post_dues(c, user, account, payment['id'], receipt, covered, ahead, total, rate)
    elif purpose == 'dues':
        rate = dues_rate(c)
        covered, new_periods = _plan_dues_amount(c, account, total, rate, True, dues_start(c, account['id']))
        _post_dues(c, user, account, payment['id'], receipt, covered, new_periods, total, rate)
    else:
        for charge in lines:
            if charge['kind'] == 'other':
                _post_misc(c, user, account, payment['id'], receipt, Fee(charge['part'], charge['detail'], charge['amount_cents']), charge['memo'])
    for note in c.all("SELECT id FROM cashier_notes WHERE payment_id = ? AND status = 'open'", (payment['id'],)):
        settle_note(c, user, note['id'])  # what was written to find the homeowner by
    audit.log(c, user, 'payment.assign', 'payment', payment['id'], {'account_id': NAME_LATER_ID, 'payer': payment['payer_name']},
              {'account_id': account['id'], 'amount_cents': total, **({'kept_for': kept_for} if kept_for else {}),
               **({'settled_in_excel': settled} if settled else {})}, reason=reason)
    alerts.sync_to_settle(c)
    return True


# --- notes for the office ------------------------------------------------------------------------------------

def leave_note(c, user, words, *, payment_id=None, account_id=None):
    """Something the office still has to put right; it stays on the To settle list until somebody marks it done."""
    note_id = db.new_id()
    c.insert('cashier_notes', {'id': note_id, 'words': words[:MAX_NOTE], 'payment_id': payment_id, 'account_id': account_id,
                               'created_by': user['id'], 'created_at': db.now()})
    audit.log(c, user, 'cashier_note.add', 'cashier_note', note_id, None, {'words': words[:MAX_NOTE]})
    alerts.sync_to_settle(c)
    return note_id


def settle_note(c, user, note_id):
    """Mark a note done; False when it already was."""
    if not c.transition('cashier_notes', note_id, 'status', 'open', 'done', {'done_by': user['id'], 'done_at': db.now()}):
        return False
    audit.log(c, user, 'cashier_note.done', 'cashier_note', note_id)
    alerts.sync_to_settle(c)
    return True


# --- shared ----------------------------------------------------------------------------------------------

def _insert_payment(c, user, account, amount_cents, receipt):
    if receipt.paid_on > db.today():
        raise UserError('The date paid cannot be in the future.')
    if receipt.method == 'cash' and not receipt.is_drawer_settled:
        cash_drawer.check_cash_payment(c, receipt.paid_on)
    details = receipt.details.as_row()
    if receipt.method == 'check' and receipt.details.reference_no:   # a check from an Excel receipt has no details
        details['check_amount_cents'] = (amount_cents if receipt.shares_check_with
                                         else check_room(c, receipt.details, amount_cents))
    return c.insert('payments', {
        'account_id': account['id'], 'receipt_type': receipt.type, 'receipt_no': receipt.number, 'amount_cents': amount_cents,
        'paid_on': receipt.paid_on, 'method': receipt.method, 'status': 'posted', 'payer_name': receipt.payer_name,
        **details, 'created_by': user['id'], 'created_at': db.now()})


def check_room(c, details, amount_cents, *, exclude=()):
    """The amount of the check to store for a payment of `amount_cents` made with it, or UserError.

    One check may pay several receipts (water and dues, 2026-12-07), so what the check is worth must agree on every
    payment it pays and the receipts together must not take more than the check. An amount not typed is the payment's own.
    Old checks with no amount of the check count what their payment took."""
    face = details.check_amount_cents or amount_cents
    if face < amount_cents:
        raise UserError(f'The check is {format_pesos(face)} but this receipt is {format_pesos(amount_cents)}.')
    others = [p for p in same_check_payments(c, details.bank_account_no, details.reference_no) if p['id'] not in exclude]
    number = details.reference_no
    for other in others:
        if other['check_amount_cents'] and other['check_amount_cents'] != face:
            raise UserError(f"Check no. {number} was recorded on {receipts.receipt_label(other)} as a "
                            f"{format_pesos(other['check_amount_cents'])} check. Type the same amount of the check.")
    recorded = sum(p['amount_cents'] for p in others)
    if recorded + amount_cents > face:
        where = ' and '.join(receipts.receipt_label(p) for p in others)
        raise UserError(f'Check no. {number} is {format_pesos(face)}. {format_pesos(recorded)} is already recorded on {where}, '
                        f'so at most {format_pesos(max(face - recorded, 0))} is left for this receipt.')
    return face


def same_check_payments(c, bank_account_no, reference_no):
    """Posted payments made with the same check (same account number and check number, ignoring spaces, dashes and case).
    The SQL narrows by the check number on the partial index of posted checks; Python decides what "the same" means."""
    key = payment_details.check_key(bank_account_no, reference_no)
    if not key[1]:
        return []
    squeezed = ''.join(ch for ch in str(reference_no).upper() if ch not in ' -./_')
    candidates = c.all(
        'SELECT id, receipt_type, receipt_no, amount_cents, check_amount_cents, bank_account_no, reference_no FROM payments '
        "WHERE method = 'check' AND status = 'posted' AND "
        "UPPER(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(reference_no, ' ', ''), '-', ''), '.', ''), '/', ''), '_', '')) = ? "
        'ORDER BY created_at, id', (squeezed,))
    return [p for p in candidates if payment_details.check_key(p['bank_account_no'], p['reference_no']) == key]


def check_status(c, payment):
    """(amount of the check, the other payments made with it, what is not recorded yet) for a posted check payment, or
    None. The amount is 0 for checks saved before it was asked."""
    if payment['method'] != 'check' or payment['status'] != 'posted' or not payment['reference_no']:
        return None
    group = same_check_payments(c, payment['bank_account_no'], payment['reference_no'])
    face = max([p['check_amount_cents'] for p in group], default=0)
    others = [p for p in group if p['id'] != payment['id']]
    unrecorded = max(face - sum(p['amount_cents'] for p in group), 0)
    return face, others, unrecorded


def join_check(c, payment_ids, details):
    """Two receipts saved by one press with one check and no amount of the check typed: the check pays both, so its
    amount is their sum on each."""
    rows = [c.one('SELECT id, amount_cents FROM payments WHERE id = ?', (payment_id,)) for payment_id in payment_ids]
    face = check_room(c, details, sum(row['amount_cents'] for row in rows), exclude=set(payment_ids))
    for payment_id in payment_ids:
        c.update('payments', payment_id, {'check_amount_cents': face})


def _post_line(c, user, account, payment_id, receipt, cents, purpose, part, pays_id, label, *, period=None, detail=''):
    ledger.post(c, account['id'], 'payment', -cents, period=period, memo=f'{receipt.type} {receipt.number} · {label}', user=user,
                payment_id=payment_id, posted_on=receipt.paid_on, applies_to=purpose, part=part, pays_id=pays_id, detail=detail)


def _log(c, user, account, payment_id, receipt, amount_cents, purpose, label, imported_from, **more):
    audit.log(c, user, 'payment.record', 'payment', payment_id, None,
              {'receipt_type': receipt.type, 'receipt_no': receipt.number, 'amount_cents': amount_cents, 'account_id': account['id'],
               'paid_on': receipt.paid_on, 'method': receipt.method, 'purpose': purpose, 'for': label,
               **({'payer': receipt.payer_name} if receipt.payer_name else {}),
               **({'imported_from': imported_from} if imported_from else {}), **more})
