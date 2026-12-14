"""The day's collections the way the office reports and banks them: water, monthly dues, miscellaneous and cash bonds
are separate sheets and separate bank accounts (setup visit, 2026-11-30). Reads only.

A payment line belongs to exactly one fund, so the funds of a day always add up to its collections.
"""
import re
from collections import defaultdict
from dataclasses import dataclass, field

from . import cashier, ledger, receipts

FUNDS = {'water': 'Water', 'dues': 'Monthly dues', 'misc': 'Miscellaneous', 'cash_bond': 'Cash bond and deposits'}
NAME_TO_FOLLOW = 'To follow'
NOT_SPLIT = 'not_split'   # water payments recorded before 2026-12 have no columns
# The columns of each fund's sheet, in the office's order.
COLUMNS = {
    'water': {'current': 'Current', 'previous': 'Previous', 'old': 'Old', 'system_loss': 'Sys. loss', 'penalty': 'Penalty',
              ledger.ADVANCE: 'Advance', NOT_SPLIT: 'Not split'},
    'dues': {'current': 'Current', 'previous': 'Previous', 'old': 'Old', ledger.ADVANCE: 'Advance', NOT_SPLIT: 'Not split'},
    'misc': {}, 'cash_bond': {},
}
_OPTIONAL_COLUMNS = (ledger.ADVANCE, NOT_SPLIT)   # shown only on days that have them
# The same rule as fund_of(), for totals counted by the database.
DEPOSIT_PARTS = (ledger.CASH_BOND, ledger.DEPOSIT)   # money held for someone, not income: the fund 'cash_bond'
FUND_SQL = (f"CASE WHEN l.applies_to = 'dues' THEN 'dues' WHEN l.applies_to = 'misc' AND l.part IN {DEPOSIT_PARTS} THEN 'cash_bond' "
            "WHEN l.applies_to = 'misc' THEN 'misc' ELSE 'water' END")


# The kinds of fee a receipt is looked up by: what the cashier offers, without the gate collection (never a receipt).
# An old kind is found under the kind that replaced it (a Construction receipt is a permit).
FEE_KINDS = {kind: label for kind, label in ledger.MISC_KINDS.items() if kind not in ledger.OLD_MISC_KINDS and kind != ledger.GATE}


_KIND_ORDER = {kind: index for index, kind in enumerate(ledger.MISC_KINDS)}


def fund_of(applies_to, part):
    if applies_to == 'dues':
        return 'dues'
    if applies_to == 'misc':
        return 'cash_bond' if part in DEPOSIT_PARTS else 'misc'
    return 'water'


@dataclass
class Line:
    """One receipt on a fund's sheet. A receipt for several kinds of fees has a line for each kind (receipt_count)."""
    payment_id: str
    receipt: str
    name: str
    phase: str            # '' for a payer who is not a homeowner, NAME_TO_FOLLOW when the homeowner is named later
    method: str
    particulars: str = ''
    kind: str = ''        # what a miscellaneous receipt is for (ledger.MISC_KINDS)
    cents: int = 0
    columns: dict = field(default_factory=lambda: defaultdict(int))
    recorded_at: str = ''     # when the cashier saved it (UTC): the transmittal slip's morning or afternoon batch
    detail: str = ''          # what exactly a miscellaneous receipt was for (ledger_entries.detail)
    # The system loss it paid, by the billing month of each charge: the transmittal slip splits previous and old.
    loss_by_period: dict = field(default_factory=lambda: defaultdict(int))


def day_sheets(c, day):
    """{fund: [Line, ...]} of one day's posted payments, receipts in number order."""
    rows = c.all(
        "SELECT p.id, p.receipt_type, p.receipt_no, p.method, p.created_at, COALESCE(NULLIF(p.payer_name, ''), a.name) AS name, "
        f"CASE WHEN a.id = '{cashier.NAME_LATER_ID}' THEN '{NAME_TO_FOLLOW}' WHEN a.is_hidden = 1 THEN '' ELSE ph.code END AS phase, "
        'l.id AS line_id, l.kind, l.period, l.pays_id, l.posted_on, l.applies_to, l.part, l.detail, -l.amount_cents AS cents, l.memo, '
        'ch.id AS charge_id, ch.kind AS charge_kind, ch.period AS charge_period, ch.memo AS charge_memo, ch.posted_on AS charge_posted_on '
        'FROM payments p JOIN accounts a ON a.id = p.account_id JOIN phases ph ON ph.id = a.phase_id '
        "JOIN ledger_entries l ON l.payment_id = p.id AND l.account_id = p.account_id AND l.kind = 'payment' LEFT JOIN ledger_entries ch ON ch.id = l.pays_id "
        "WHERE p.paid_on = ? AND p.status = 'posted'", (day,))
    sheets = {fund: {} for fund in FUNDS}
    water_paid = defaultdict(list)
    for row in rows:
        fund = fund_of(row['applies_to'], row['part'])
        kind = (row['part'] or 'others') if row['applies_to'] == 'misc' else ''
        line = sheets[fund].setdefault((row['id'], kind), Line(row['id'], f"{row['receipt_type']} {row['receipt_no']}", row['name'], row['phase'],
                                                       row['method'], kind=kind, recorded_at=row['created_at']))
        line.cents += row['cents']
        if fund == 'water':
            line.columns[row['part'] if row['part'] in COLUMNS['water'] else NOT_SPLIT] += row['cents']
            if row['part'] == 'system_loss' and row['charge_id']:
                line.loss_by_period[ledger.charge_period({'period': row['charge_period'], 'posted_on': row['charge_posted_on'],
                                                          'memo': row['charge_memo'], 'kind': row['charge_kind']})] += row['cents']
            charge = _charge(row)
            if charge:
                water_paid[row['id']].append(receipts.Allocation(charge, row['cents'], row['part']))
        else:
            line.particulars = row['memo'].split(' · ', 1)[-1].removeprefix('Miscellaneous: ')
            if fund == 'dues':
                line.columns[row['part'] if row['part'] in COLUMNS['dues'] else NOT_SPLIT] += row['cents']
            else:
                line.detail = row['detail']
    for payment_id, allocations in water_paid.items():
        sheets['water'][payment_id, ''].particulars = receipts.office_period_words(allocations)
    return {fund: sorted(lines.values(), key=_receipt_order) for fund, lines in sheets.items()}


def _charge(row):
    if ledger.is_kept_for_month(row):
        return receipts.kept_charge({**row, 'id': row['line_id'], 'amount_cents': -row['cents']})
    if not row['charge_id']:
        return None
    entry = {'id': row['charge_id'], 'kind': row['charge_kind'], 'period': row['charge_period'], 'memo': row['charge_memo'],
             'posted_on': row['charge_posted_on'], 'amount_cents': row['cents']}
    return receipts.as_open_charge(entry, row['cents'])


def _receipt_order(line):
    """By paper, then by the number's digits, so the parts of one receipt (AR 687-A, AR 687-B) follow AR 686 in order."""
    kind, _, number = line.receipt.partition(' ')
    digits = re.match(r'\d+', number)
    return (kind, digits is None, int(digits[0]) if digits else 0, number, _KIND_ORDER.get(line.kind, len(_KIND_ORDER)))


def receipt_count(lines):
    return len({line.payment_id for line in lines})


def used_columns(fund, lines):
    """[(part, label)] of the columns to show: always the office's own, the rest only when something is in them."""
    return [(part, label) for part, label in COLUMNS[fund].items()
            if part not in _OPTIONAL_COLUMNS or any(line.columns.get(part) for line in lines)]


def method_totals(lines):
    totals = defaultdict(int)
    for line in lines:
        totals[line.method] += line.cents
    return totals


def kind_totals(lines):
    """[(what it is for, receipts, centavos)] of a miscellaneous sheet, in the office's column order."""
    found = {}
    for line in lines:
        count, cents = found.get(line.kind, (0, 0))
        found[line.kind] = (count + 1, cents + line.cents)
    return [(label, *found[kind]) for kind, label in ledger.MISC_KINDS.items() if kind in found]


def deposit_counts(c, day):
    """{fund: the pieces counted for its bank deposit} of one day."""
    return {row['fund']: row for row in c.all(
        "SELECT d.*, COALESCE(u.display_name, '') AS counted_name FROM deposit_counts d LEFT JOIN users u ON u.id = d.counted_by "
        'WHERE d.business_date = ?', (day,))}


# --- penalties paid (Jorell, 2026-12-11: "magkakaron ng tab penalties") ------------------------------------------

LATE_PAYMENT = 'Late payment (water bill)'   # the penalty a statement charges, paid in the water sheet's Penalty column


@dataclass
class Penalty:
    payment_id: str
    paid_on: str
    receipt: str
    name: str
    account_no: str
    penalty: str          # the penalty typed at the cashier (Water tampering), or LATE_PAYMENT
    cents: int


def penalties_between(c, start, end):
    """[Penalty] paid from `start` to `end`, by date and receipt: what the cashier took under Miscellaneous > Penalty and
    the water bills' late payment penalties. One receipt is one row per kind of penalty it paid."""
    rows = c.all(
        "SELECT p.id, p.paid_on, p.receipt_type, p.receipt_no, COALESCE(NULLIF(p.payer_name, ''), a.name) AS name, "
        "CASE WHEN a.is_hidden = 1 THEN '' ELSE a.account_no END AS account_no, l.applies_to, l.detail, -l.amount_cents AS cents "
        'FROM payments p JOIN accounts a ON a.id = p.account_id '
        "JOIN ledger_entries l ON l.payment_id = p.id AND l.account_id = p.account_id AND l.kind = 'payment' "
        f"WHERE p.paid_on >= ? AND p.paid_on <= ? AND p.status = 'posted' AND l.part = '{ledger.PENALTY}' "
        'ORDER BY p.paid_on, p.receipt_type, p.receipt_no', (start, end))
    found = {}
    for row in rows:
        penalty = (' '.join(row['detail'].split()) or '(not typed)') if row['applies_to'] == 'misc' else LATE_PAYMENT
        key = (row['id'], penalty.casefold())
        if key not in found:
            found[key] = Penalty(row['id'], row['paid_on'], f"{row['receipt_type']} {row['receipt_no']}", row['name'],
                                 row['account_no'], penalty, 0)
        found[key].cents += row['cents']
    return list(found.values())


def penalty_totals(penalties):
    """[(penalty, receipts, centavos)], the largest total first. The same words in other capitals are one penalty."""
    groups = {}
    for item in penalties:
        name, count, cents = groups.get(item.penalty.casefold(), (item.penalty, 0, 0))
        groups[item.penalty.casefold()] = (name, count + 1, cents + item.cents)
    return sorted(groups.values(), key=lambda group: (-group[2], group[0].casefold()))
