"""The transmittal slip to the bank (Lucille, the accountant, 2026-12-11): what each fund's deposit holds, by cash, check
and bank transfer or GCash, with water and dues money split the way she books it. Built from the day's receipts
(funds.day_sheets), so it always agrees with Daily collections. Reads only.

A day goes to the bank in two batches. A receipt saved before the day's cut-off (office time) is in the morning batch, the
rest in the afternoon batch. The cut-off is noon unless the office set another for that day: they close the morning when the
money leaves for the bank, not by the clock (Jorell, 2026-12-23: "pag nag cut off ng AM dapat wala na"). A receipt voided and saved again under its own number stays in the batch it was
first saved in: its money already went to the bank with that batch (_first_saved). The gate collection is one amount a day,
so it rides the afternoon batch and the whole day. A slip takes the gate collection of every day since the last day with receipts (office, 2026-12-12: two days or more go to the
bank together, a weekend with Monday), one row per day; the person can choose the first day.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from . import UserError, audit, billing, cashier, db, funds, gate, ledger

BANK = 'EASTWEST - NOVALICHES'
BATCHES = {'day': 'Whole day', 'am': 'Morning (AM)', 'pm': 'Afternoon (PM)'}
NOON = time(12)
CUT_KEY = 'morning_cut:'        # + the day: the office time its morning batch ended, saved only when it is not noon
GATE_BATCHES = ('day', 'pm')
MAX_GATE_DAYS = 31     # the gate days one slip can carry: a month, never a whole history by a typing slip
# How the money came in, as the slip's rows. A bank transfer and GCash are one row on the office's slip.
METHOD_GROUPS = {'cash': 'Cash', 'check': 'Check', 'transfer': 'Bank transfer / GCash', 'other': 'Other'}
_GROUP_OF = {'cash': 'cash', 'check': 'check', 'bank': 'transfer', 'gcash': 'transfer'}
# The water breakdown in Lucille's order. The system loss is split by the age of the bill it was charged on.
WATER_ROWS = {ledger.ADVANCE: 'Advance', 'current': 'Current', 'previous': 'Previous', 'loss_previous': 'Previous sys. loss',
              'old': 'Old account', 'loss_old': 'Old sys. loss', 'loss_current': 'Current sys. loss', 'penalty': 'Penalty',
              funds.NOT_SPLIT: 'Not split (before December 2026)'}
_ALWAYS_SHOWN = (ledger.ADVANCE, 'current', 'previous', 'loss_previous', 'old', 'loss_old')
DUES_ROWS = {'current': 'Current', 'previous': 'Previous', 'old': 'Old account', ledger.ADVANCE: 'Advance',
             funds.NOT_SPLIT: 'Not split (before December 2026)'}
_DUES_ALWAYS = ('current', 'previous', 'old')
# A fee is listed by what it was (Construction permit, BB court 1A, New connection) when the cashier typed one of the
# usual ones, as the office writes it on the slip; anything else is listed under its kind.
# The lines printed on the office's own slip come first and are always shown, paid or not.
PRINTED_MISC_LINES = ('Sticker', 'Basketball court 1A', 'Basketball court 1D', 'Swimming pool')


@dataclass
class Fund:
    methods: dict = field(default_factory=lambda: defaultdict(int))   # METHOD_GROUPS key -> centavos
    rows: list = field(default_factory=list)                           # [(label, centavos)]: breakdown or kinds
    receipts: int = 0

    @property
    def total(self):
        return sum(self.methods.values())


@dataclass
class Slip:
    day: str
    batch: str
    water: Fund
    dues: Fund
    misc: Fund
    cash_bond: Fund
    deposits: Fund          # deposits that are not income, one row per receipt: the accountant gives each back by it
    gate: list              # [(business day, centavos)] of the gate collection carried by this slip, oldest first
    receipts: int = 0
    saved: tuple = ('', '')     # when its first and last receipts were saved (UTC), for staff to match it with a slip already sent

    @property
    def gate_cents(self):
        return sum(cents for _, cents in self.gate)

    @property
    def methods(self):
        totals = defaultdict(int)
        for fund in (self.water, self.dues, self.misc, self.cash_bond, self.deposits):
            for group, cents in fund.methods.items():
                totals[group] += cents
        totals['cash'] += self.gate_cents
        return totals

    @property
    def total(self):
        return sum(self.methods.values())


def build(c, day, batch, gate_from=None):
    """The slip of one day's batch ('day', 'am' or 'pm')."""
    if batch not in BATCHES:
        raise ValueError(f'Unknown batch {batch!r}.')
    return build_all(c, day, gate_from)[batch]


def build_all(c, day, gate_from=None):
    """{batch: Slip} of one day, its receipts read once. The gate collection runs from `gate_from` (default: gate_start)
    to `day`, on the afternoon and whole day slips only."""
    sheets, cut = batch_sheets(c, day)
    gate_days = [(row['business_date'], row['amount_cents']) for row in reversed(gate.between(c, gate_from or gate_start(c, day), day))
                 if row['status'] == 'posted']
    current = _statement_period_on(c, day)
    return {batch: _slip(day, batch, sheets[batch], current, gate_days if batch in GATE_BATCHES else []) for batch in BATCHES}


def batch_sheets(c, day):
    """({batch: that part of funds.day_sheets}, the time the morning ended). Daily collections and the slip both split the
    day here, so a morning report always lists the receipts of the morning slip."""
    whole_day, first_saved, cut = funds.day_sheets(c, day), _first_saved(c, day), morning_cut(c, day) or NOON
    for line in (line for lines in whole_day.values() for line in lines):
        line.recorded_at = first_saved.get(line.payment_id, line.recorded_at)
    return {batch: {fund: [line for line in lines if is_in_batch(line.recorded_at, batch, cut)] for fund, lines in whole_day.items()}
            for batch in BATCHES}, cut


def cut_words(cut):
    return '12 noon' if cut == NOON else db.spoken_clock(cut)


def _slip(day, batch, sheets, current, gate_days):
    bonds = [line for line in sheets['cash_bond'] if line.kind != ledger.DEPOSIT]
    deposits = [line for line in sheets['cash_bond'] if line.kind == ledger.DEPOSIT]
    lines = [line for fund_lines in sheets.values() for line in fund_lines]
    saved = sorted(line.recorded_at for line in lines)
    return Slip(day, batch, _water(sheets['water'], current), _dues(sheets['dues']), _misc(sheets['misc']),
                _methods_only(bonds), _deposits(deposits), gate_days, receipts=funds.receipt_count(lines),
                saved=(saved[0], saved[-1]) if saved else ('', ''))


def _first_saved(c, day):
    """{payment id: when its receipt was first saved} of the day's receipts that were voided, their number freed, and
    saved again. Another homeowner with another amount under the same number is another receipt, not a correction."""
    return {row['id']: row['first_saved'] for row in c.all(
        'SELECT p.id, MIN(v.created_at) AS first_saved FROM payments v JOIN payments p ON p.paid_on = v.paid_on '
        "AND p.receipt_type = v.receipt_type AND p.status = 'posted' AND (p.account_id = v.account_id OR p.amount_cents = v.amount_cents) "
        "AND SUBSTR(v.receipt_no, 1, LENGTH(p.receipt_no) + ?) = p.receipt_no || ? "
        "WHERE v.paid_on = ? AND v.status = 'voided' GROUP BY p.id", (len(cashier.FREED_MARK), cashier.FREED_MARK, day))}


def gate_start(c, day):
    """The first day whose gate collection rides `day`'s slip: the day after the last earlier day with a receipt (that day's
    own slip took its gate money), or `day` itself. Never more than MAX_GATE_DAYS back."""
    earliest = (date.fromisoformat(day) - timedelta(days=MAX_GATE_DAYS - 1)).isoformat()
    last = c.scalar("SELECT MAX(paid_on) FROM payments WHERE status = 'posted' AND paid_on < ? AND paid_on >= ?", (day, earliest))
    return (date.fromisoformat(last) + timedelta(days=1)).isoformat() if last else day


def morning_cut(c, day):
    """The office time the morning of `day` ended, when somebody set it; None while it is the usual noon."""
    try:
        return time.fromisoformat(billing.get_setting(c, CUT_KEY + day))
    except KeyError:
        return None


def set_morning_cut(c, user, day, cut):
    """End the morning of `day` at `cut` (office time): receipts saved from then on are the afternoon's."""
    if day > db.today():
        raise UserError('That day has not come yet.')
    before = morning_cut(c, day)
    billing.set_setting(c, CUT_KEY + day, cut.isoformat(), user)
    audit.log(c, user, 'transmittal.cut', 'setting', CUT_KEY + day, {'cut': (before or NOON).isoformat('minutes')},
              {'cut': cut.isoformat('minutes')})


def office_now():
    return datetime.now(db.OFFICE_TZ).time()


def is_in_batch(recorded_at, batch, cut=NOON):
    if batch == 'day':
        return True
    is_morning = db.office_time(recorded_at).time() < cut
    return is_morning if batch == 'am' else not is_morning


def method_group(method):
    return _GROUP_OF.get(method, 'other')


def _statement_period_on(c, day):
    """The billing month that was "current" at the cashier on `day` (cashier.statement_period, as of that day)."""
    next_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    return (c.scalar("SELECT MAX(period) FROM bills WHERE status = 'issued' AND issued_on < ?", (next_day,))
            or billing.current_period(c))


def _methods_only(lines):
    fund = Fund(receipts=funds.receipt_count(lines))
    for line in lines:
        fund.methods[method_group(line.method)] += line.cents
    return fund


def _water(lines, current):
    fund = _methods_only(lines)
    split = defaultdict(int)
    for line in lines:
        for part, cents in line.columns.items():
            if part != 'system_loss':
                split[part] += cents
        aged = 0
        for period, cents in line.loss_by_period.items():
            split[f'loss_{ledger.month_part(period, current)}'] += cents
            aged += cents
        # System loss whose charge is not known (none so far) still counts, as old.
        split['loss_old'] += line.columns.get('system_loss', 0) - aged
    fund.rows = [(label, split[key]) for key, label in WATER_ROWS.items() if key in _ALWAYS_SHOWN or split[key]]
    return fund


def _dues(lines):
    fund = _methods_only(lines)
    split = defaultdict(int)
    for line in lines:
        for part, cents in line.columns.items():
            split[part] += cents
    fund.rows = [(label, split[key]) for key, label in DUES_ROWS.items() if key in _DUES_ALWAYS or split[key]]
    return fund


def _misc(lines):
    """The office slip's printed lines, then each other fee with its total in the cashier's order of kinds."""
    fund = _methods_only(lines)
    totals = defaultdict(int, {label: 0 for label in PRINTED_MISC_LINES})
    for line in lines:
        totals[_misc_label(line)] += line.cents
    order = [*PRINTED_MISC_LINES, *(label for kind, label in ledger.MISC_KINDS.items() for label in _labels_of(kind))]
    fund.rows = sorted(totals.items(), key=lambda item: (order.index(item[0]) if item[0] in order else len(order), item[0]))
    return fund


def _misc_label(line):
    typed = ' '.join(line.detail.split()).casefold()
    for usual in cashier.MISC_SUGGESTIONS.get(line.kind, ()):
        if typed == usual.casefold():
            return usual
    return ledger.MISC_KINDS.get(line.kind, ledger.MISC_KINDS['others'])


def _labels_of(kind):
    return (*cashier.MISC_SUGGESTIONS.get(kind, ()), ledger.MISC_KINDS[kind])


def _deposits(lines):
    fund = _methods_only(lines)
    fund.rows = [(f'{line.receipt}: {line.detail}' if line.detail else line.receipt, line.cents) for line in lines]
    return fund
