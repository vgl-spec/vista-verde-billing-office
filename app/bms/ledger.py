"""Append-only account ledger. Balance = SUM(amount_cents); positive = owed, negative = credit.

Entries are never edited or deleted: a correction posts a `reversal` that points at the original
(UNIQUE reverses_id, so an entry can be reversed at most once).
"""
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache

from . import UserError, db
from .billing import PERIOD_PATTERN

CHARGE_KINDS = frozenset({'water', 'dues', 'penalty', 'system_loss', 'other'})
SIGNED_KINDS = frozenset({'opening', 'adjustment'})  # either direction
POSTABLE_KINDS = CHARGE_KINDS | SIGNED_KINDS | {'payment'}  # 'reversal' only via reverse()
# What a line is for (column applies_to). A payment line tagged with a purpose pays charges of that purpose
# first; an untagged credit (older payments, opening credits, adjustments) pays the oldest charges first.
PURPOSES = ('bill', 'dues', 'misc')
# The office's columns for money received (its daily sheet "W"), in the order its statement and receipt list them.
WATER_PARTS = {'current': 'Current bill', 'previous': 'Previous bill', 'old': 'Old accounts', 'system_loss': 'System loss',
               'penalty': 'Penalty'}
ADVANCE = 'advance'            # money no charge was waiting for: credit for the next bill (or dues month)
STATEMENT = 'statement'        # recorded before 2026-12: paid the water bill and the dues printed on the same statement
# What a miscellaneous receipt is for, in the order of Jorell's list (2026-12-11); what exactly (the penalty's name, the
# permit, the rental) is typed into the line's `detail`. A cash bond and a deposit that is not income are not fees: they
# go to a bank account of their own, so they make a fund of their own (funds.fund_of).
CASH_BOND = 'cash_bond'
DEPOSIT = 'deposit'
GATE = 'gate'           # the guards' daily gate collection: entered by the admin as one amount a day, never at the cashier
PENALTY = 'penalty'
MISC_KINDS = {GATE: 'Gate collection', 'sticker': 'Sticker', 'membership': 'Membership', 'certification': 'Certification / clearance',
              'permits': 'Permits', 'water_meter': 'Water meter', 'donation': 'Donation', PENALTY: 'Penalty', 'damages': 'Damages',
              'services': 'Services', 'rentals': 'Rentals', CASH_BOND: 'Cash bond', DEPOSIT: 'Other deposit (not income)',
              'others': 'Others',
              # The columns of the office's sheet "M" and the cashier's list before 2026-12-11: still read and recorded from
              # Excel, no longer chosen at the cashier. Never renamed in the ledger (append-only); reports group them.
              'permit': 'Business permit / certification', 'construction': 'Construction / fencing / right of way permit',
              'connection': 'New connection / reconnection'}
OLD_MISC_KINDS = {'permit': 'permits', 'construction': 'permits', 'connection': 'water_meter'}   # -> the kind it is now
PARTS = frozenset(WATER_PARTS) | frozenset(MISC_KINDS) | {ADVANCE, STATEMENT, ''}
_MONTH_NUMBERS = {name: number for number, name in enumerate(
    ('JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC'), start=1)}
_MEMO_TRACE = re.compile(r'\(EXCEL (?:[^()]|\([^()]*\))*\)\s*$')   # where an imported balance came from; not part of its words
_MEMO_MONTH = re.compile(r'\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?(?:\s*\d{1,2}(?!\d))?(?:\s*,?\s*(20\d\d))?')
_MEMO_KIND = re.compile(r'(WATER BILL|SYSTEM LOSS|PENALTY),', re.IGNORECASE)
_MEMO_WATER_MONTH = re.compile(r'^WATER BILL, [A-Z]+ 20\d\d$')  # 'Water bill, September 2026': the month the period STARTED


@dataclass(frozen=True)
class OpenCharge:
    entry_id: str
    kind: str
    period: str
    posted_on: str
    memo: str
    original_cents: int
    open_cents: int
    purpose: str = 'bill'  # which cashier tick box pays it (charge_purpose)


@dataclass(frozen=True)
class Aging:
    open_charges: list     # oldest first, each with open_cents > 0
    credit_cents: int      # payments not yet matched to any charge
    # Part of credit_cents kept for one purpose, e.g. {'dues': 20000} = two months of dues paid ahead.
    credit_by_purpose: dict = field(default_factory=dict)
    # Which credit paid which charge, for explaining a balance line by line (balance_trace):
    # (credit entry id, charge entry id, cents), in the order they were matched.
    paid: tuple = ()
    # Credit not matched to any charge yet: (credit entry id, purpose or '' for any charge, cents).
    unspent: tuple = ()

    @property
    def owed_cents(self):
        return sum(charge.open_cents for charge in self.open_charges)


def post(c, account_id, kind, amount_cents, *, period, memo, user, bill_id=None, payment_id=None, posted_on=None,
         entry_id=None, applies_to='', part='', pays_id=None, detail=''):
    """Post one ledger entry and return its id. The sign must match the kind (fail closed).

    `entry_id` lets a caller derive a deterministic id (uuid5) so the same charge can never be posted twice,
    even from two nodes that later sync. `applies_to` is the line's purpose (see PURPOSES), `part` its column in the
    office's daily report, `pays_id` the one charge a payment line (or an adjustment that lowers one month) pays, `detail` what a miscellaneous line was for
    beyond its kind (MISC_KINDS). A payment line has a `period` only when it is
    kept for that month's bill (is_kept_for_month).
    """
    _check_entry(kind, amount_cents, period)
    if applies_to and applies_to not in PURPOSES:
        raise ValueError(f'Unknown purpose {applies_to!r}; use one of {PURPOSES}.')
    # An adjustment names the part it corrects either way (office, 2026-12-10: dues raised by a correction landed on water).
    if applies_to and kind not in ('payment', 'adjustment') and (amount_cents < 0 or kind not in CHARGE_KINDS | {'opening'}):
        raise ValueError('Only payments, adjustments and charges carry a purpose.')
    if part not in PARTS:
        raise ValueError(f'Unknown part {part!r}.')
    if pays_id and not (kind == 'payment' or (kind == 'adjustment' and amount_cents < 0)):
        raise ValueError('Only a payment line or a lowering adjustment pays a charge.')
    row = {
        'account_id': account_id,
        'posted_on': posted_on or db.today(),
        'kind': kind,
        'amount_cents': amount_cents,
        'period': period,
        'bill_id': bill_id,
        'payment_id': payment_id,
        'memo': memo,
        'created_by': user['id'] if user else None,
        'created_at': db.now(),
        'applies_to': applies_to,
        'part': part,
        'pays_id': pays_id,
        'detail': detail,
    }
    if entry_id:
        row['id'] = entry_id
    posted = c.insert('ledger_entries', row)
    if kind == 'dues' and bill_id is None:
        _refresh_draft_dues(c, account_id)
    return posted


def _refresh_draft_dues(c, account_id):
    """A month's dues were charged or taken back outside its statement (a receipt, a void, an old balance): the homeowner's
    draft SOA loses or gets back its dues line at once, whichever screen did it."""
    # NOTE: cycle imports this module, so it is imported here, when a charge is posted.
    from .routes import cycle
    try:
        cycle.refresh_drafts(c, account_id=account_id)
    except UserError:
        pass    # a draft that cannot be worked out never stops a payment at the window; issuing tries again and says why


def reverse(c, entry_id, reason, user):
    """Post the exact opposite of an entry. Returns the reversal's id; UserError if not allowed."""
    if not reason or not reason.strip():
        raise UserError('Give a reason for the reversal.')
    entry = c.one('SELECT * FROM ledger_entries WHERE id = ?', (entry_id,))
    if entry is None:
        raise UserError('That ledger entry does not exist.')
    if entry['kind'] == 'reversal':
        raise UserError('A reversal cannot be reversed. Post a new entry instead.')
    if c.scalar('SELECT 1 FROM ledger_entries WHERE reverses_id = ?', (entry_id,)):
        raise UserError('That entry was already reversed.')
    try:
        reversal = c.insert('ledger_entries', {
            'account_id': entry['account_id'],
            'posted_on': db.today(),
            'kind': 'reversal',
            'amount_cents': -entry['amount_cents'],
            'period': entry['period'],
            'bill_id': entry['bill_id'],
            'payment_id': entry['payment_id'],
            'reverses_id': entry_id,
            'memo': reason.strip(),
            'created_by': user['id'] if user else None,
            'created_at': db.now(),
        })
    except db.IntegrityError:
        # Lost a race with a concurrent reversal of the same entry.
        raise UserError('That entry was already reversed.') from None
    if entry['kind'] == 'dues' and entry['bill_id'] is None:
        _refresh_draft_dues(c, entry['account_id'])
    return reversal


def balance(c, account_id):
    return c.scalar('SELECT COALESCE(SUM(amount_cents), 0) FROM ledger_entries WHERE account_id = ?', (account_id,))


def aging(c, account_id):
    entries = c.all(
        'SELECT id, kind, amount_cents, period, posted_on, created_at, memo, reverses_id, bill_id, applies_to, part, pays_id '
        'FROM ledger_entries WHERE account_id = ?',
        (account_id,),
    )
    return fifo_open_charges(entries)


def aging_by_account(c, account_ids):
    """{account_id: Aging} for all given ids in one query (lists use this instead of querying once per row)."""
    ids = tuple(dict.fromkeys(account_ids))
    if not ids:
        return {}
    by_account = defaultdict(list)
    marks = ', '.join('?' for _ in ids)
    for row in c.all(
        'SELECT account_id, id, kind, amount_cents, period, posted_on, created_at, memo, reverses_id, bill_id, applies_to, part, pays_id '
        f'FROM ledger_entries WHERE account_id IN ({marks})', ids):
        by_account[row['account_id']].append(row)
    return {account_id: fifo_open_charges(by_account.get(account_id, ())) for account_id in ids}


def dues_credit(c, account_id):
    """Dues paid ahead and not yet used by any dues charge."""
    return aging(c, account_id).credit_by_purpose.get('dues', 0)


def dues_not_on_statement(dues_credit_cents, dues_on_bill_cents):
    """The part of the dues paid ahead that a statement charging `dues_on_bill_cents` of dues must not take off its
    total. Dues money pays dues only (fifo_open_charges), so the rest waits for the later months' statements; taking it
    off the water left the statement below what the cashier asks (Lucille, 2026-12-16: dues paid for November and
    December took ₱200 off a bill of ₱600 water and November's ₱100 dues)."""
    return max(0, dues_credit_cents - dues_on_bill_cents)


def charge_purpose(entry):
    """Which part of the cashier pays this charge: dues, a miscellaneous charge, or the water bill.

    Every dues charge is paid with the dues receipt, also the one printed on a water statement: the office banks
    dues and water in different accounts (setup visit, 2026-11-30).
    """
    if entry.get('applies_to'):  # tagged when posted: cashier misc charges, imported dues arrears
        return entry['applies_to']
    return 'dues' if entry['kind'] == 'dues' else 'bill'


def _on_statement(entry):
    """Paid by a payment taken before 2026-12, which covered the whole water statement with its dues."""
    return charge_purpose(entry) == 'bill' or (entry['kind'] == 'dues' and bool(entry.get('bill_id')))


def fifo_open_charges(entries):
    """Match credits to charges; what is left open is owed, oldest first.

    1. A line that names its charge (pays_id: a payment, a correction of one month) pays exactly that charge. What the charge does not need, or a
       charge that was taken back since, turns the money into credit for the line's purpose.
       A payment line that names a month instead is kept for that month's bill, not issued yet when it was paid: it pays
       no older balance in the meantime. Once that bill (or a later one) is there, what is left is ordinary credit.
    2. A payment line tagged with a purpose (monthly dues, say) pays charges of that purpose, oldest first. What it
       does not use stays as credit for that purpose only (dues paid ahead never pay an old water bill).
    3. A credit brought from Excel (a negative opening balance: change from a water bill, a water rate offset) is water
       money and pays only water bill charges (office visit 2026-12-05: it had paid a homeowner's October dues, which
       the office keeps apart and collects on a dues receipt).
    4. Untagged credits (payments recorded before tick boxes existed, adjustments) then pay whatever is still open,
       oldest first; penalties before principal within a period.

    "Oldest first" is among the charges owed when the money came in. A charge added later takes only what is still unspent
    then, even when it is for an older month (_pay_oldest).

    Reversed entries and their reversals cancel out and are skipped. Pure function over dicts with
    id, kind, amount_cents, period, posted_on, created_at, memo, reverses_id and (optional) applies_to, part, pays_id.
    """
    reversed_ids = {entry['reverses_id'] for entry in entries if entry['reverses_id']}
    live = [e for e in entries if e['kind'] != 'reversal' and e['id'] not in reversed_ids]
    charges = sorted((e for e in live if e['amount_cents'] > 0), key=_charge_order)
    remaining = {e['id']: e['amount_cents'] for e in charges}

    # Credit is kept as pools of [credit entry id, cents still unspent, when it came in], so what paid each charge can
    # be told.
    paid = []
    targeted = defaultdict(list)
    kept = defaultdict(list)     # (purpose, month) -> money kept for that month's bill
    statement_credit, general = [], []
    for entry in live:
        if entry['amount_cents'] >= 0:
            continue
        credit = -entry['amount_cents']
        if entry.get('pays_id') in remaining:
            applied = min(credit, remaining[entry['pays_id']])
            remaining[entry['pays_id']] -= applied
            credit -= applied
            if applied:
                paid.append((entry['id'], entry['pays_id'], applied))
        if not credit:
            continue
        source = [entry['id'], credit, _took_effect(entry)]
        if is_kept_for_month(entry):
            kept[entry['applies_to'], entry['period']].append(source)
        elif entry.get('part') == STATEMENT:
            statement_credit.append(source)
        elif entry.get('applies_to'):
            targeted[entry['applies_to']].append(source)
        elif entry['kind'] == 'opening':
            targeted['bill'].append(source)
        else:
            general.append(source)

    left_by_purpose = defaultdict(list)
    for (purpose, month), pool in sorted(kept.items()):
        _pay_oldest(charges, remaining, pool, paid,
                    lambda entry, purpose=purpose, month=month: charge_purpose(entry) == purpose and charge_period(entry) == month)
        is_billed = any(entry.get('bill_id') and charge_purpose(entry) == purpose and charge_period(entry) >= month for entry in charges)
        (targeted if is_billed else left_by_purpose)[purpose].extend(pool)
    _pay_oldest(charges, remaining, statement_credit, paid, _on_statement)
    targeted['bill'].extend(statement_credit)
    for purpose, pool in targeted.items():
        _pay_oldest(charges, remaining, pool, paid, lambda entry, purpose=purpose: charge_purpose(entry) == purpose)
        left_by_purpose[purpose].extend(pool)
    _pay_oldest(charges, remaining, general, paid, lambda entry: True)

    open_charges = [OpenCharge(entry['id'], entry['kind'], charge_period(entry), entry['posted_on'], entry['memo'],
                               entry['amount_cents'], remaining[entry['id']], charge_purpose(entry))
                    for entry in charges if remaining[entry['id']]]
    unspent = tuple((credit_id, purpose, cents) for purpose, pool in left_by_purpose.items() for credit_id, cents, _ in pool)
    unspent += tuple((credit_id, '', cents) for credit_id, cents, _ in general)
    credit_by_purpose = {purpose: total for purpose, pool in left_by_purpose.items() if (total := sum(cents for _, cents, _ in pool))}
    return Aging(open_charges, sum(cents for _, _, cents in unspent), credit_by_purpose, tuple(paid), unspent)


def is_kept_for_month(entry):
    """A payment line kept for a bill that was not issued yet: it names the month, not a charge."""
    return entry['kind'] == 'payment' and bool(entry['period']) and bool(entry.get('applies_to')) and not entry.get('pays_id')


def _pay_oldest(charges, remaining, pool, paid, is_payable):
    """Spend the pool's credits, first received first, on the payable charges (`charges` is sorted oldest month first).
    Each match is added to `paid`; what is left of the credits stays in `pool`.

    A credit first pays the charges that were owed when it came in, oldest month first, then the later ones in the order
    they were added. An old balance typed afterwards must not take back money that already paid something else
    (office, 2026-12-17: an August system loss added by hand took over a November payment, so it read as paid and the
    water bill went up by its amount)."""
    payable = [entry for entry in charges if is_payable(entry) and remaining[entry['id']]]
    pool.sort(key=lambda source: source[2])
    for source in pool:
        owed_then = [entry for entry in payable if _took_effect(entry) <= source[2]]
        added_later = sorted((entry for entry in payable if _took_effect(entry) > source[2]), key=_took_effect)
        for entry in owed_then + added_later:
            if not source[1]:
                break
            applied = min(source[1], remaining[entry['id']])
            if applied:
                remaining[entry['id']] -= applied
                source[1] -= applied
                paid.append((source[0], entry['id'], applied))
    pool[:] = [source for source in pool if source[1]]


# --- which column of the office's daily sheet a charge belongs to ----------------------------------------

def water_part(charge, current_period):
    """Current / Previous / Old accounts / System loss / Penalty, as the office splits a water receipt.

    Current is the newest statement's month, Previous the month before it, Old everything earlier. System loss and
    penalties have columns of their own whatever their month. `charge` is an OpenCharge.
    """
    words = old_balance_kind(_MEMO_TRACE.sub('', (charge.memo or '').upper())) if charge.kind == 'opening' else ''
    if charge.kind == 'system_loss' or 'LOSS' in words:
        return 'system_loss'
    if charge.kind == 'penalty' or 'PENALT' in words:
        return 'penalty'
    return month_part(charge.period, current_period)


def old_balance_kind(memo):
    """The words that say what an old balance is. A line that starts by naming its kind ("Water bill, see penalty letter,
    October 2026") is that kind whatever its note says; any other line is told by all its words."""
    named = _MEMO_KIND.match(memo)
    return named.group(1) if named else memo


def month_part(period, current_period):
    if period >= current_period:
        return 'current'
    return 'previous' if period == month_before(current_period) else 'old'


def charge_period(entry):
    """The billing month a charge is for. A balance imported from Excel was posted with the month before the import;
    its own month is in its words ("PREV. BILL, AUG. 12, 2026 SEPT. 11, 2026" is the September bill)."""
    period = entry['period'] or entry['posted_on'][:7]
    return old_balance_period(entry['memo'] or '', period) if entry['kind'] == 'opening' else period


@lru_cache(maxsize=4096)
def old_balance_period(memo, posted_period):
    """The billing month named by an imported balance's words, never later than the month it was posted with; that
    month itself when the words name none."""
    words = _MEMO_TRACE.sub('', memo.upper()).strip()
    months = _MEMO_MONTH.findall(words)
    if not months:
        return posted_period
    name, year = months[-1]
    number = _MONTH_NUMBERS[name]
    if not year:  # 'BALANCE WATER ( SEPT. BILL )': the latest such month up to the one it was posted with
        year = int(posted_period[:4]) - (number > int(posted_period[5:]))
    period = f'{int(year):04d}-{number:02d}'
    # Only the import writes the month a period STARTED, and it always ends its words with "(Excel ... row N)". A line
    # an administrator typed names the bill itself ("Water bill, OCTOBER 2026" is the October bill: office, 2026-12-17,
    # it was read as November and paid as Current at the cashier).
    if _MEMO_WATER_MONTH.match(words) and _MEMO_TRACE.search(memo.upper()):
        period = month_after(period)
    return min(period, posted_period)


def month_before(period):
    year, month = int(period[:4]), int(period[5:])
    return f'{year - (month == 1):04d}-{(month - 2) % 12 + 1:02d}'


def month_after(period):
    year, month = int(period[:4]), int(period[5:])
    return f'{year + (month == 12):04d}-{month % 12 + 1:02d}'


def _took_effect(entry):
    """When a ledger line counts from, in UTC: the moment it was saved, or the start of its own day when it was saved on
    another one. A receipt typed days later came in on its day, and a charge the office back-dates to a receipt
    (cashier.settle_off_statement) was owed on that day, so the receipt pays it."""
    start, end = _office_day_bounds(entry['posted_on'])
    return entry['created_at'] if start <= entry['created_at'] < end else start


@lru_cache(maxsize=4096)
def _office_day_bounds(day):
    return db.office_day_start(day), db.office_day_start((date.fromisoformat(day) + timedelta(days=1)).isoformat())


def _charge_order(entry):
    # Penalty first inside a period is the proposed policy, flagged for the office to confirm.
    return (charge_period(entry), 0 if entry['kind'] == 'penalty' else 1, entry['posted_on'], entry['created_at'], entry['id'])


def _check_entry(kind, amount_cents, period):
    if kind not in POSTABLE_KINDS:
        raise ValueError(f'Cannot post a ledger entry of kind {kind!r}.')
    if not isinstance(amount_cents, int) or isinstance(amount_cents, bool) or amount_cents == 0:
        raise ValueError('Ledger amounts are non-zero whole centavos.')
    if kind in CHARGE_KINDS and amount_cents < 0:
        raise ValueError(f'A {kind} entry is a charge and must be positive.')
    if kind == 'payment' and amount_cents > 0:
        raise ValueError('A payment entry is a credit and must be negative.')
    if period is not None and not PERIOD_PATTERN.fullmatch(period):
        raise ValueError(f'Bad period {period!r}; use YYYY-MM.')
