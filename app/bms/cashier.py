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

from . import NeedsConfirm, UserError, alerts, audit, billing, cash_drawer, db, ledger, receipts, statements
from .money import format_pesos

_MONTH = re.compile(r'20\d\d-(0[1-9]|1[0-2])')
MAX_DUES_AHEAD = 12            # at most a year of dues ahead on one receipt
DUES_MONTHS_BACK = 24          # how far back a receipt that names its months may start
MAX_MISC_DETAILS = 120
MAX_PAYER_NAME = 120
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


@dataclass(frozen=True)
class Receipt:
    """The paper given and how the money came in: the same for every kind of payment."""
    type: str
    number: str
    paid_on: str
    method: str
    payer_name: str = ''
    is_drawer_settled: bool = False   # the day's drawer was asked about, or the money was counted in Excel already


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


def find_receipt(c, receipt_type, number):
    """The id of the payment already recorded under this receipt, or None."""
    return c.scalar('SELECT id FROM payments WHERE receipt_type = ? AND receipt_no = ?', (receipt_type, number))


def unused_number(c, receipt_type, number, marks):
    """The receipt number with the first mark behind it that no payment carries yet, or None."""
    return next((number + mark for mark in marks if not find_receipt(c, receipt_type, number + mark)), None)


def find_twin(c, receipt_type, number):
    """The posted dues or miscellaneous payment with this number on another kind of paper, or None. The papers of dues and
    fees have number series of their own, but the same receipt is easily typed once as SI and once as AR."""
    return c.one("SELECT p.id, p.receipt_type, p.receipt_no, p.amount_cents, p.paid_on, COALESCE(NULLIF(p.payer_name, ''), a.name) AS name "
                 'FROM payments p JOIN accounts a ON a.id = p.account_id '
                 "WHERE p.receipt_no = ? AND p.receipt_type IN ('SI', 'AR', 'OR') AND p.receipt_type <> ? AND p.status = 'posted' AND EXISTS "
                 "(SELECT 1 FROM ledger_entries l WHERE l.payment_id = p.id AND l.kind = 'payment' AND l.applies_to IN ('dues', 'misc')) "
                 'ORDER BY p.created_at LIMIT 1', (number, receipt_type))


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


def record_water(c, user, account, amounts, receipt, *, allow_over=False, imported_from=''):
    """Save one water payment; returns its id. `amounts` is {part: centavos}."""
    total = sum(amounts.values())
    if total <= 0 or any(cents < 0 for cents in amounts.values()):
        raise UserError('The amount paid must be more than zero.')
    lines = _plan_water(c, account, amounts, allow_over)
    payment_id = _insert_payment(c, user, account, total, receipt)
    kept_for = _post_water(c, user, account, payment_id, receipt, lines)
    _log(c, user, account, payment_id, receipt, total, 'bill', WATER_MEMO, imported_from,
         parts={part: cents for part, cents in amounts.items() if cents}, **({'kept_for': kept_for} if kept_for else {}))
    return payment_id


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


def record_dues(c, user, account, months, receipt, *, first_period=None, imported_from=''):
    """Save one monthly dues payment; returns its id. Months not charged yet are charged by the same receipt, from
    `first_period` (a billing month from `dues_periods_offered`, sent by a cashier page of before From/To), else from the
    billing month."""
    rate = dues_rate(c)
    entries = account_entries(c, account['id'])
    most = unpaid_dues_months(ledger.fifo_open_charges(entries), rate) + MAX_DUES_AHEAD
    if not 1 <= months <= most:
        raise UserError(f'Choose from 1 to {most} months of dues.')
    covered, new_periods = plan_dues(entries, months, _first_period(c, account, first_period), rate)
    return _save_dues(c, user, account, covered, new_periods, dues_amount(covered, new_periods, rate), rate, receipt, imported_from)


def record_dues_amount(c, user, account, amount_cents, receipt, *, first_period=None, allow_years=False, imported_from=''):
    """Save a dues receipt of any amount: unpaid dues first, then whole months ahead. What is less than a month, or more
    than a year ahead, stays as dues credit, so the payment is always exactly the amount of the receipt."""
    rate = dues_rate(c)
    if amount_cents <= 0:
        raise UserError('The amount paid must be more than zero.')
    covered, new_periods = _plan_dues_amount(c, account, amount_cents, rate, allow_years, _first_period(c, account, first_period))
    return _save_dues(c, user, account, covered, new_periods, amount_cents, rate, receipt, imported_from)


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


def default_dues_range(entries, start):
    """(From, To) billing months the cashier sees first: From is the oldest month without dues paid (Jorell, 2026-12-04),
    To the billing month `start`, or From when that is later (dues paid ahead), never past December of From's year."""
    aging = ledger.fifo_open_charges(entries)
    unpaid = sorted(ch.period for ch in aging.open_charges if ch.purpose == 'dues' and ch.kind == 'dues' and ch.period)
    charged = charged_dues_periods(entries)
    if unpaid:
        first = unpaid[0]
    elif charged:
        first = statements.add_months(max(charged), 1)
    else:
        first = start
    year_end = f'{int(statements.dues_month(first)[:4]) + 1}-01'  # the billing month that collects December's dues
    return first, min(max([first, start] + unpaid), year_end)


def dues_month_costs(entries, periods, rate):
    """{billing month: centavos that month's dues cost on this receipt, or None when the month cannot be paid here}."""
    open_by_period, charged = _dues_open_by_period(entries), charged_dues_periods(entries)
    return {period: _dues_month_cost(open_by_period, charged, period, rate) for period in periods}


def plan_dues_months(entries, periods, rate):
    """What paying the dues months `periods` covers: ([(open dues charge, centavos)], [months to charge]). Pure.

    Each month is one month of dues: what is unpaid of its charge, or a new charge when the month has none. A month
    already paid, or charged on a water statement, is refused, so a receipt never pays a month twice."""
    open_by_period, charged = _dues_open_by_period(entries), charged_dues_periods(entries)
    covered, new_periods = [], []
    for period in periods:
        month = statements.month_label(statements.dues_month(period))
        if _dues_month_cost(open_by_period, charged, period, rate) is None:
            raise UserError(f'The dues of {month} are already paid, or they are on a water statement (pay those on the Water Bills '
                            'tab). Choose the months again.')
        if period not in charged:
            new_periods.append(period)
            continue
        remaining = rate
        for charge in open_by_period[period]:
            share = min(remaining, charge.open_cents)
            covered.append((charge, share))
            remaining -= share
            if remaining == 0:
                break
    return covered, new_periods


def record_dues_months(c, user, account, periods, receipt, *, imported_from=''):
    """Save one dues receipt that names its months (`periods`, billing months from `dues_range`); returns its id."""
    rate = dues_rate(c)
    covered, new_periods = plan_dues_months(account_entries(c, account['id']), periods, rate)
    return _save_dues(c, user, account, covered, new_periods, dues_amount(covered, new_periods, rate), rate, receipt, imported_from)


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
    made = dues_months_of(c, payment)
    if not made:
        raise UserError('This receipt did not charge any months of dues, so there are no months to change.')
    old = [row['period'] for row in made]
    if periods == old:
        return False
    if len(periods) != len(old):
        raise UserError(f'This receipt paid {len(old)} month{"s" if len(old) != 1 else ""} of dues. Choose {len(old)} months '
                        '(the months in From and To both count).')
    entries = account_entries(c, payment['account_id'])
    unpaid_before = [ch for ch in ledger.fifo_open_charges(entries).open_charges if ch.purpose == 'dues']
    charged = charged_dues_periods(entries) - set(old)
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


def _dues_open_by_period(entries):
    """{billing month: [unpaid monthly dues charges of that month]}. Dues brought from Excel as one balance have no
    month of their own; they are paid with an amount."""
    open_by_period = {}
    for charge in ledger.fifo_open_charges(entries).open_charges:
        if charge.purpose == 'dues' and charge.kind == 'dues' and charge.period:
            open_by_period.setdefault(charge.period, []).append(charge)
    return open_by_period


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
    charged, new_periods, cursor = charged_dues_periods(entries), [], start
    while len(new_periods) < ahead:
        if cursor not in charged:
            new_periods.append(cursor)
        cursor = statements.add_months(cursor, 1)
    return covered, new_periods


def _save_dues(c, user, account, covered, new_periods, total, rate, receipt, imported_from):
    payment_id = _insert_payment(c, user, account, total, receipt)
    label = _post_dues(c, user, account, payment_id, receipt, covered, new_periods, total, rate)
    _log(c, user, account, payment_id, receipt, total, 'dues', label, imported_from,
         dues_months=sorted({ch.period for ch, _ in covered} | set(new_periods)))
    return payment_id


def _post_dues(c, user, account, payment_id, receipt, covered, new_periods, total, rate):
    current = statement_period(c)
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
    return label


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
    _post_misc(c, user, account, payment_id, receipt, kind, label, amount_cents)
    _log(c, user, account, payment_id, receipt, amount_cents, 'misc', label, imported_from)
    return payment_id


def _post_misc(c, user, account, payment_id, receipt, kind, label, amount_cents):
    charge_id = ledger.post(c, account['id'], 'other', amount_cents, period=billing.current_period(c), memo=label, user=user,
                            payment_id=payment_id, posted_on=receipt.paid_on, applies_to='misc', part=kind)
    _post_line(c, user, account, payment_id, receipt, amount_cents, 'misc', kind, charge_id, label)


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


def record_name_later(c, user, purpose, parts, receipt, *, details='', imported_from=''):
    """Save a water or dues receipt, or a fee, whose homeowner is not known yet; returns its id. `parts` is {column or
    kind of fee: centavos}. It counts in the day's collections at once; nothing is paid on any account until assign()."""
    total = sum(parts.values())
    if total <= 0 or any(cents < 0 for cents in parts.values()):
        raise UserError('The amount paid must be more than zero.')
    account = name_later_account(c, user)
    if purpose == 'misc':
        [kind] = parts
        payment_id = record_misc(c, user, account, kind, details, total, receipt, imported_from=imported_from)
    else:
        label = WATER_MEMO if purpose == 'bill' else 'Monthly dues'
        payment_id = _insert_payment(c, user, account, total, receipt)
        for part, cents in parts.items():
            if cents:
                _post_line(c, user, account, payment_id, receipt, cents, purpose, part, None, label)
        _log(c, user, account, payment_id, receipt, total, purpose, label, imported_from)
    alerts.sync_to_settle(c)
    return payment_id


def assign(c, user, payment, account, *, payer_name='', reason=''):
    """Give a payment taken without a name to its homeowner; False when somebody already did (or it was voided). A fee may
    also turn out to be of somebody who is not a homeowner (the walk-in account, with `payer_name`).

    Its lines on the hidden account are reversed and posted on the homeowner's account under the same receipt, so a
    payment's lines are always the ones on the payment's own account (other readers rely on it).
    """
    moved = c.update('payments', payment['id'], {'account_id': account['id'], 'payer_name': payer_name},
                     only_if={'account_id': NAME_LATER_ID, 'status': 'posted'})
    if not moved:
        return False
    lines = c.all("SELECT id, kind, amount_cents, applies_to, part, memo FROM ledger_entries WHERE payment_id = ? AND account_id = ? "
                  "AND kind <> 'reversal' AND id NOT IN (SELECT reverses_id FROM ledger_entries WHERE reverses_id IS NOT NULL)",
                  (payment['id'], NAME_LATER_ID))
    for line in lines:
        ledger.reverse(c, line['id'], f"Given to homeowner {account['account_no']}", user)
    paid = [line for line in lines if line['kind'] == 'payment']
    purpose, total = paid[0]['applies_to'], -sum(line['amount_cents'] for line in paid)
    if account['id'] == WALK_IN_ID and (purpose != 'misc' or not payer_name):
        raise UserError('Only a miscellaneous payment, with a name on it, can be of somebody who is not a homeowner.')
    receipt = Receipt(payment['receipt_type'], payment['receipt_no'], payment['paid_on'], payment['method'])
    kept_for = ''
    if purpose == 'bill':
        amounts = dict.fromkeys(ledger.WATER_PARTS, 0)
        for line in paid:
            amounts[line['part']] -= line['amount_cents']
        kept_for = _post_water(c, user, account, payment['id'], receipt, _plan_water(c, account, amounts, True))
    elif purpose == 'dues':
        rate = dues_rate(c)
        covered, new_periods = _plan_dues_amount(c, account, total, rate, True, dues_start(c, account['id']))
        _post_dues(c, user, account, payment['id'], receipt, covered, new_periods, total, rate)
    else:
        [charge] = [line for line in lines if line['kind'] == 'other']
        _post_misc(c, user, account, payment['id'], receipt, charge['part'], charge['memo'], total)
    for note in c.all("SELECT id FROM cashier_notes WHERE payment_id = ? AND status = 'open'", (payment['id'],)):
        settle_note(c, user, note['id'])  # what was written to find the homeowner by
    audit.log(c, user, 'payment.assign', 'payment', payment['id'], {'account_id': NAME_LATER_ID, 'payer': payment['payer_name']},
              {'account_id': account['id'], 'amount_cents': total, **({'kept_for': kept_for} if kept_for else {})}, reason=reason)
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
    return c.insert('payments', {
        'account_id': account['id'], 'receipt_type': receipt.type, 'receipt_no': receipt.number, 'amount_cents': amount_cents,
        'paid_on': receipt.paid_on, 'method': receipt.method, 'status': 'posted', 'payer_name': receipt.payer_name,
        'created_by': user['id'], 'created_at': db.now()})


def _post_line(c, user, account, payment_id, receipt, cents, purpose, part, pays_id, label, *, period=None):
    ledger.post(c, account['id'], 'payment', -cents, period=period, memo=f'{receipt.type} {receipt.number} · {label}', user=user,
                payment_id=payment_id, posted_on=receipt.paid_on, applies_to=purpose, part=part, pays_id=pays_id)


def _log(c, user, account, payment_id, receipt, amount_cents, purpose, label, imported_from, **more):
    audit.log(c, user, 'payment.record', 'payment', payment_id, None,
              {'receipt_type': receipt.type, 'receipt_no': receipt.number, 'amount_cents': amount_cents, 'account_id': account['id'],
               'paid_on': receipt.paid_on, 'method': receipt.method, 'purpose': purpose, 'for': label,
               **({'payer': receipt.payer_name} if receipt.payer_name else {}),
               **({'imported_from': imported_from} if imported_from else {}), **more})
