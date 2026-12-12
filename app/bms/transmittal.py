"""The transmittal slip to the bank (Lucille, the accountant, 2026-12-11): what each fund's deposit holds, by cash, check
and bank transfer or GCash, with water and dues money split the way she books it. Built from the day's receipts
(funds.day_sheets), so it always agrees with Daily collections. Reads only.

A day goes to the bank in two batches. A receipt saved before noon (office time) is in the morning batch, the rest in
the afternoon batch. The gate collection is one amount a day, so it rides the afternoon batch and the whole day. A slip
takes the gate collection of every day since the last day with receipts (office, 2026-12-12: two days or more go to the
bank together, a weekend with Monday), one row per day; the person can choose the first day.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import billing, cash_out, cashier, db, funds, gate, ledger

BANK = 'EASTWEST - NOVALICHES'
BATCHES = {'day': 'Whole day', 'am': 'Morning (AM)', 'pm': 'Afternoon (PM)'}
NOON = 12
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
    paid_out: list          # cash vouchers and refunds paid with the drawer's cash in this batch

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
    def paid_out_cents(self):
        return sum(row['amount_cents'] for row in self.paid_out)


def build(c, day, batch, gate_from=None):
    """The slip of one day's batch ('day', 'am' or 'pm'). Its gate collection runs from `gate_from` (default:
    gate_start) to `day`, on the afternoon and whole day slips only."""
    if batch not in BATCHES:
        raise ValueError(f'Unknown batch {batch!r}.')
    sheets = {fund: [line for line in lines if is_in_batch(line.recorded_at, batch)] for fund, lines in funds.day_sheets(c, day).items()}
    gate_days = []
    if batch in GATE_BATCHES:
        gate_days = [(row['business_date'], row['amount_cents']) for row in reversed(gate.between(c, gate_from or gate_start(c, day), day))
                     if row['status'] == 'posted']
    current = _statement_period_on(c, day)
    bonds = [line for line in sheets['cash_bond'] if line.kind != ledger.DEPOSIT]
    return Slip(day, batch, _water(sheets['water'], current), _dues(sheets['dues']), _misc(sheets['misc']),
                _methods_only(bonds), _deposits([line for line in sheets['cash_bond'] if line.kind == ledger.DEPOSIT]),
                gate_days,
                [row for row in cash_out.of_day(c, day) if row['source'] == 'drawer' and is_in_batch(row['created_at'], batch)])


def gate_start(c, day):
    """The first day whose gate collection rides `day`'s slip: the day after the last earlier day with a receipt (that day's
    own slip took its gate money), or `day` itself. Never more than MAX_GATE_DAYS back."""
    earliest = (date.fromisoformat(day) - timedelta(days=MAX_GATE_DAYS - 1)).isoformat()
    last = c.scalar("SELECT MAX(paid_on) FROM payments WHERE status = 'posted' AND paid_on < ? AND paid_on >= ?", (day, earliest))
    return (date.fromisoformat(last) + timedelta(days=1)).isoformat() if last else day


def is_in_batch(recorded_at, batch):
    if batch == 'day':
        return True
    is_morning = db.office_time(recorded_at).hour < NOON
    return is_morning if batch == 'am' else not is_morning


def method_group(method):
    return _GROUP_OF.get(method, 'other')


def _statement_period_on(c, day):
    """The billing month that was "current" at the cashier on `day` (cashier.statement_period, as of that day)."""
    next_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    return (c.scalar("SELECT MAX(period) FROM bills WHERE status = 'issued' AND issued_on < ?", (next_day,))
            or billing.current_period(c))


def _methods_only(lines):
    fund = Fund(receipts=len(lines))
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
