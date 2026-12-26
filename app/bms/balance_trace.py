"""How a homeowner's balance was reached, line by line (Lucille, Phase 1F, 2026-12-10).

The office checks a balance against its own Excel statements. When the two differ, staff must be able to lay the
system's lines beside the paper and find where they part: what was brought from Excel and from which statement, what
each statement charged, which receipt paid which line, what is still owed, and any month that a meter reading shows but
nothing ever charged. Everything here reads; nothing writes.
"""
import json
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from . import billing, ledger, statements, ui

PART_WORDS = {'bill': 'Water bill', 'dues': 'Monthly dues', 'misc': 'Fees'}
_KIND_WORDS = {'water': 'Water bill', 'system_loss': 'System loss', 'penalty': 'Penalty'}


@dataclass(frozen=True)
class Line:
    """One ledger line as staff read it, with what it paid or what paid it and the balance after it."""
    posted_on: str
    words: str
    source: str
    charged_cents: int
    paid_cents: int
    settled: str
    owed_after: dict       # part (PART_WORDS key) -> cents owed after this line; below zero is credit
    balance_after: int
    is_taken_back: bool


@dataclass(frozen=True)
class Owed:
    """A charge not paid in full yet."""
    month: str
    words: str
    part: str
    charged_cents: int
    open_cents: int
    paid_by: str


@dataclass(frozen=True)
class Credit:
    """Money received that no charge has used yet."""
    words: str
    part: str
    cents: int


@dataclass(frozen=True)
class Unbilled:
    """A month with a meter reading that neither a statement here nor the balance brought from Excel charged."""
    period: str
    previous: str
    present: str
    old_meter_used: Decimal = Decimal(0)   # a meter replaced that month: the old meter's last m³

    @property
    def used(self):
        return f'{Decimal(self.present) - Decimal(self.previous) + self.old_meter_used:f}'


@dataclass(frozen=True)
class Statement:
    month: str
    statement_no: str
    issued_on: str
    prior_cents: int
    this_month_cents: int
    due_cents: int


@dataclass(frozen=True)
class ExcelStart:
    """Where the balance started: the previous balance printed on an office Excel statement."""
    filename: str
    month: str           # the billing month of that workbook's statements
    total_cents: int     # the previous balance brought in from it
    through: str         # the last billing month inside that previous balance


@dataclass(frozen=True)
class Trace:
    balance_cents: int
    by_part: dict        # part -> cents owed (below zero = paid ahead)
    lines: list          # oldest first
    owed: list
    credits: list
    unbilled: list
    statements: list
    excel_start: ExcelStart | None
    aging: ledger.Aging | None = None


def load(c, account_id):
    """The whole trace of one homeowner: five queries, plus statements.load_statements for its issued statements."""
    entries = c.all(
        'SELECT l.id, l.kind, l.amount_cents, l.period, l.posted_on, l.created_at, l.memo, l.reverses_id, l.bill_id, '
        'l.applies_to, l.part, l.pays_id, l.payment_id, p.receipt_type, p.receipt_no, p.paid_on, '
        'b.statement_no, b.detail AS bill_detail, u.display_name AS posted_by '
        'FROM ledger_entries l LEFT JOIN payments p ON p.id = l.payment_id LEFT JOIN bills b ON b.id = l.bill_id '
        'LEFT JOIN users u ON u.id = l.created_by WHERE l.account_id = ? ORDER BY l.posted_on, l.created_at, l.id', (account_id,))
    readings = c.all(f'SELECT r.period, r.previous, r.present, r.old_meter_used FROM readings r '
                     f'WHERE r.account_id = ? AND {billing.READ} '
                     'ORDER BY r.period', (account_id,))
    bill_ids = [row['id'] for row in c.all("SELECT id FROM bills WHERE account_id = ? AND status = 'issued'", (account_id,))]
    batch = c.one("SELECT b.filename, b.period FROM import_rows r JOIN import_batches b ON b.id = r.batch_id "
                  "WHERE r.account_id = ? AND b.status = 'applied' ORDER BY b.period DESC, b.applied_at DESC LIMIT 1", (account_id,))
    dues_cents = int(statements.office_settings(c)['dues_cents'])
    return build(entries, readings, statements.load_statements(c, bill_ids), batch, dues_cents)


def build(entries, readings, statement_models, batch, dues_cents):
    """Pure: the trace from the account's ledger lines (oldest first), its readings, its issued statements (as
    statements.load_statements gives them), the Excel workbook its balance was brought from (or None) and one month of
    dues (to count the months of a dues balance Excel gave as one amount)."""
    entries = [dict(entry) for entry in entries]
    by_id = {entry['id']: entry for entry in entries}
    names = {entry['id']: words(entry, dues_cents) for entry in entries}
    aging = ledger.fifo_open_charges(entries)
    pays = defaultdict(list)       # credit id -> [(charge id, cents)]
    paid_by = defaultdict(list)    # charge id -> [(credit id, cents)]
    for credit_id, charge_id, cents in aging.paid:
        pays[credit_id].append((charge_id, cents))
        paid_by[charge_id].append((credit_id, cents))
    unspent = defaultdict(list)    # credit id -> [(part, cents)]
    for credit_id, purpose, cents in aging.unspent:
        unspent[credit_id].append((purpose or 'bill', cents))
    taken_back = {entry['reverses_id']: entry for entry in entries if entry['reverses_id']}

    owed_now = defaultdict(int)
    lines = []
    for entry in entries:
        for part, cents in _part_deltas(entry, by_id, pays, unspent).items():
            owed_now[part] += cents
        lines.append(Line(
            posted_on=entry['posted_on'], words=names[entry['id']], source=source(entry),
            charged_cents=max(entry['amount_cents'], 0), paid_cents=max(-entry['amount_cents'], 0),
            settled=_settled(entry, by_id, names, pays, paid_by, unspent, taken_back), owed_after=dict(owed_now),
            balance_after=sum(owed_now.values()), is_taken_back=entry['id'] in taken_back or entry['kind'] == 'reversal'))

    owed = [Owed(month=_month_words(charge), words=names[charge.entry_id], part=charge.purpose,
                 charged_cents=charge.original_cents, open_cents=charge.open_cents,
                 paid_by=_receipts(paid_by[charge.entry_id], by_id, names)) for charge in aging.open_charges]
    credits = [Credit(words=names[credit_id], part=purpose or 'bill', cents=cents) for credit_id, purpose, cents in aging.unspent]
    excel = _excel_start(entries, batch)
    billed = {model['bill']['period'] for model in statement_models}
    return Trace(
        balance_cents=sum(entry['amount_cents'] for entry in entries), by_part=dict(owed_now), lines=lines, owed=owed,
        credits=credits, unbilled=unbilled_months(readings, billed, charged_periods(entries), excel.through if excel else ''),
        statements=[_statement(model) for model in sorted(statement_models, key=lambda model: model['bill']['period'])],
        excel_start=excel, aging=aging)


def unbilled_months(readings, billed_periods, charged, excel_through):
    """Readings of months that nothing charged although a later month was billed here (office, 2026-12-10: Phase 1F
    was brought in from its October workbook while the system billed from November, so October's water was charged
    nowhere). A month up to `excel_through` is inside the balance brought from Excel; a month with a water charge of its
    own (`charged`: a statement, or an old balance an administrator added for it) is charged. Months after the newest
    statement are still to be billed, not missing."""
    if not billed_periods:
        return []
    newest = max(billed_periods)
    oldest = excel_through or min(billed_periods)
    return [Unbilled(r['period'], r['previous'], r['present'], billing.old_meter_usage(r)) for r in readings
            if oldest < r['period'] < newest and r['period'] not in billed_periods and r['period'] not in charged]


def charged_periods(entries):
    """Billing months a water charge stands for: a statement's water, or an old balance whose words name the month.
    `entries` are ledger lines with id, kind, amount_cents, period, posted_on, memo, reverses_id and applies_to."""
    taken_back = {entry['reverses_id'] for entry in entries if entry['reverses_id']}
    return {ledger.charge_period(entry) for entry in entries
            if entry['id'] not in taken_back and entry['kind'] in ('water', 'opening') and entry['amount_cents'] > 0
            and ledger.charge_purpose(entry) == 'bill'}


def words(entry, dues_cents=0):
    """What a ledger line is, in the office's words."""
    kind, period = entry['kind'], entry['period']
    memo = statements.EXCEL_TRACE.sub('', entry['memo'] or '').strip()
    if kind == 'water':
        detail = json.loads(entry['bill_detail']) if entry.get('bill_detail') else {}
        text = f'Water bill, {statements.month_label(period)}'
        if detail.get('usage') is not None:
            text += f": reading {detail['previous']} to {detail['present']}, {detail['usage']} m³"
        return text
    if kind == 'dues':
        return f'Monthly dues, {statements.month_label(statements.dues_month(period))}'
    if kind in _KIND_WORDS:
        text = f'{_KIND_WORDS[kind]}, {statements.month_label(period)}' if period else _KIND_WORDS[kind]
        return f'{text} ({memo})' if memo else text
    if kind == 'payment':
        receipt = f"{entry['receipt_type']} {entry['receipt_no']}" if entry.get('receipt_no') else 'Payment'
        return f'{receipt}: {memo}' if memo and not memo.startswith(receipt) else memo or receipt
    if kind == 'adjustment':
        return f'Correction: {memo}' if memo else 'Correction'
    if kind == 'reversal':
        return f'Taken back: {memo}' if memo else 'Taken back'
    if kind == 'opening' and entry['amount_cents'] < 0:
        return f'Credit from Excel: {memo}' if memo else 'Credit from Excel'
    text = memo or statements.KIND_LABELS.get(kind, kind)
    # Excel keeps dues beyond one month as one amount with no months (the import's "Monthly dues - extra months").
    if kind == 'opening' and entry['applies_to'] == 'dues' and dues_cents and entry['amount_cents'] % dues_cents == 0:
        months = entry['amount_cents'] // dues_cents
        text += f" ({months} month{'s' if months > 1 else ''}; Excel does not name which)"
    return text


def source(entry):
    """Where the line came from, so it can be found on paper."""
    trace = statements.EXCEL_TRACE.search(entry['memo'] or '')
    if trace:
        return f"From the Excel statement: {trace.group(0).strip()[len('(Excel '):-1]}"
    if entry.get('statement_no'):
        return f"Statement {entry['statement_no']}"
    if entry['kind'] == 'payment':
        return f"Paid {statements.long_date(entry['paid_on'] or entry['posted_on'])}"
    if entry.get('receipt_no'):
        return f"Charged with {entry['receipt_type']} {entry['receipt_no']}"
    if entry.get('posted_by'):
        return f"Entered by {entry['posted_by']}"
    return ''


def _part_deltas(entry, by_id, pays, unspent):
    """How the line moves each part of the balance. A credit moves the part of each charge it paid, then the part it
    is kept for; a line taken back (and its reversal) moves the part it names."""
    deltas = defaultdict(int)
    amount = entry['amount_cents']
    if entry['kind'] == 'reversal':
        original = by_id.get(entry['reverses_id'])
        deltas[_own_part(original) if original else 'bill'] += amount
    elif amount > 0:
        deltas[ledger.charge_purpose(entry)] += amount
    elif entry['id'] in pays or entry['id'] in unspent:
        for charge_id, cents in pays.get(entry['id'], ()):
            deltas[ledger.charge_purpose(by_id[charge_id])] -= cents
        for part, cents in unspent.get(entry['id'], ()):
            deltas[part] -= cents
    else:   # a credit that was taken back: the matching skips it and its reversal alike
        deltas[_own_part(entry)] += amount
    return deltas


def _own_part(entry):
    if entry['amount_cents'] > 0:
        return ledger.charge_purpose(entry)
    return entry['applies_to'] or 'bill'


def _settled(entry, by_id, names, pays, paid_by, unspent, taken_back):
    if entry['id'] in taken_back:
        return f"Taken back on {statements.long_date(taken_back[entry['id']]['posted_on'])}"
    if entry['kind'] == 'reversal':
        original = by_id.get(entry['reverses_id'])
        return f"Takes back the line of {statements.long_date(original['posted_on'])}" if original else ''
    if entry['amount_cents'] > 0:
        matches = paid_by[entry['id']]
        left = entry['amount_cents'] - sum(cents for _, cents in matches)
        text = f'Paid by {_receipts(matches, by_id, names)}' if matches else ''
        if left:
            text += ('; ' if text else '') + f'{ui.money(left)} still owed'
        return text
    parts = [f'{_short(names[charge_id])} {ui.money(cents)}' for charge_id, cents in pays.get(entry['id'], ())]
    parts += [f'{ui.money(cents)} kept as credit for the {PART_WORDS[part].lower()}' for part, cents in unspent.get(entry['id'], ())]
    return ('Paid: ' + '; '.join(parts)) if parts else ''


def _receipts(matches, by_id, names):
    """'OR 16473 (November 26, 2026)' for each credit that paid a charge; how much each when several did."""
    named = {}   # a receipt saved as several lines (one per part it paid) is named once
    for credit_id, cents in matches:
        credit = by_id[credit_id]
        receipt = f"{credit['receipt_type']} {credit['receipt_no']}" if credit.get('receipt_no') else names[credit_id]
        text = f"{receipt} ({statements.long_date(credit['paid_on'] or credit['posted_on'])})"
        named[text] = named.get(text, 0) + cents
    return ', '.join(f'{text} {ui.money(cents)}' if len(named) > 1 else text for text, cents in named.items())


def _short(name):
    """A charge named inside the list of what a payment paid: without its reading."""
    return name.split(': reading')[0]


def _month_words(charge):
    return statements.month_label(statements.dues_month(charge.period) if charge.kind == 'dues' else charge.period)


def excel_through(entries, batch_period):
    """The last billing month inside the balance brought from Excel ('' when none was): the month before the workbook's
    own (its statements' previous balance), also when that balance was nothing; without a known workbook, the month
    the imported lines were posted with."""
    if batch_period:
        return statements.add_months(batch_period, -1)
    return max((entry['period'] for entry in _imported(entries)), default='')


def _imported(entries):
    return [entry for entry in entries if entry['kind'] == 'opening' and statements.EXCEL_TRACE.search(entry['memo'] or '')]


def _excel_start(entries, batch):
    """The workbook a balance was brought from, or None."""
    through = excel_through(entries, batch['period'] if batch else '')
    if not through:
        return None
    return ExcelStart(filename=batch['filename'] if batch else '', month=statements.add_months(through, 1),
                      total_cents=sum(entry['amount_cents'] for entry in _imported(entries)), through=through)


def _statement(model):
    bill = model['bill']
    return Statement(month=statements.month_label(bill['period']), statement_no=bill['statement_no'], issued_on=bill['issued_on'] or '',
                     prior_cents=model['prior_cents'], this_month_cents=bill['total_cents'], due_cents=model['amount_due_cents'])
