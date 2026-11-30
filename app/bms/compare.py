"""The cashier's workbook beside this system, receipt by receipt, while both are kept (December 2026). Reads only.

Both sides are read once for the days asked for; a receipt is matched by the payment it became or by its number.
"""
import json
from collections import defaultdict
from dataclasses import dataclass, field

from . import cashier, funds, ledger, receipts, statements

WORKBOOK_FUNDS = ('water', 'dues', 'misc')   # the workbook keeps cash bonds on the same sheet as the other fees


@dataclass
class Receipt:
    """One receipt on either side; None where that side does not have it."""
    label: str
    excel_cents: int | None
    system_cents: int | None
    differences: list
    name: str = ''
    payment_id: str = ''
    row_id: str = ''
    is_unnamed: bool = False


@dataclass
class Day:
    day: str
    receipts: list = field(default_factory=list)
    excel: dict = field(default_factory=lambda: defaultdict(int))     # fund -> centavos
    system: dict = field(default_factory=lambda: defaultdict(int))

    @property
    def different(self):
        return [receipt for receipt in self.receipts if receipt.differences]


def compare_days(c, start, end):
    """[Day] for every day from start to end that the workbook has receipts on."""
    rows = c.all('SELECT * FROM cashbook_rows WHERE paid_on >= ? AND paid_on <= ? ORDER BY paid_on, receipt_type, LENGTH(receipt_no), receipt_no',
                 (start, end))
    if not rows:
        return []
    payments = {p['id']: p for p in c.all(
        "SELECT p.id, p.account_id, p.receipt_type, p.receipt_no, p.paid_on, p.method, p.status, p.amount_cents, "
        "COALESCE(NULLIF(p.payer_name, ''), a.name) AS name, a.is_hidden FROM payments p JOIN accounts a ON a.id = p.account_id "
        'WHERE (p.paid_on >= ? AND p.paid_on <= ?) OR EXISTS (SELECT 1 FROM cashbook_rows r WHERE r.payment_id = p.id '
        'AND r.paid_on >= ? AND r.paid_on <= ?)', (start, end, start, end))}
    _add_splits(c, payments, start, end)
    by_number = {(p['receipt_type'], p['receipt_no']): p for p in payments.values()}
    days, matched = {row['paid_on']: Day(row['paid_on']) for row in rows}, set()
    for row in rows:
        day = days[row['paid_on']]
        payment = payments.get(row['payment_id']) or by_number.get((row['receipt_type'], row['receipt_no']))
        if payment:
            matched.add(payment['id'])
        if row['is_left_out']:
            continue
        day.excel[row['fund']] += row['amount_cents']
        day.receipts.append(_match(row, payment))
    for payment in payments.values():
        if payment['status'] != 'posted' or payment['paid_on'] not in days:
            continue
        day = days[payment['paid_on']]
        for fund, cents in payment['funds'].items():
            day.system[fund] += cents
        if payment['id'] not in matched:
            day.receipts.append(Receipt(receipts.receipt_label(payment), None, payment['amount_cents'], ['Not in the Excel workbook'],
                                        payment['name'], payment['id'], is_unnamed=payment['account_id'] == cashier.NAME_LATER_ID))
    return list(days.values())


def _add_splits(c, payments, start, end):
    for payment in payments.values():
        payment['funds'], payment['parts'] = defaultdict(int), defaultdict(int)
    for line in c.all(
            "SELECT l.payment_id, l.applies_to, l.part, -SUM(l.amount_cents) AS cents FROM ledger_entries l "
            "JOIN payments p ON p.id = l.payment_id AND p.account_id = l.account_id WHERE l.kind = 'payment' AND ((p.paid_on >= ? AND p.paid_on <= ?) "
            'OR EXISTS (SELECT 1 FROM cashbook_rows r WHERE r.payment_id = p.id AND r.paid_on >= ? AND r.paid_on <= ?)) '
            'GROUP BY l.payment_id, l.applies_to, l.part', (start, end, start, end)):
        payment = payments[line['payment_id']]
        fund = funds.fund_of(line['applies_to'], line['part'])
        payment['funds']['misc' if fund == 'cash_bond' else fund] += line['cents']
        # Money above what was owed is in the Current column in Excel.
        payment['parts']['current' if line['part'] == ledger.ADVANCE else line['part']] += line['cents']


def _match(row, payment):
    label = f"{row['receipt_type']} {row['receipt_no']}"
    if payment is None:
        why = row['problem'] or row['note'] or ('No homeowner chosen yet' if row['account_id'] is None else 'Ready to record')
        return Receipt(label, row['amount_cents'], None, [f'Not recorded here: {why}'], row['payer_name'], row_id=row['id'])
    if payment['status'] != 'posted':
        return Receipt(label, row['amount_cents'], None, ['Voided here'], row['payer_name'], payment['id'], row['id'])
    differences = []
    if payment['receipt_type'] != row['receipt_type']:
        differences.append(f"Recorded here as {payment['receipt_type']}")
    if payment['amount_cents'] != row['amount_cents']:
        differences.append('Amount')
    if payment['paid_on'] != row['paid_on']:
        differences.append(f"Date: here it is {statements.long_date(payment['paid_on'])}")
    if payment['method'] != row['method']:
        differences.append(f"Paid by: Excel {receipts.METHOD_LABELS[row['method']]}, here {receipts.METHOD_LABELS[payment['method']]}")
    if set(payment['funds']) != {row['fund']}:
        differences.append(f"Fund: Excel {funds.FUNDS[row['fund']]}, here {', '.join(funds.FUNDS[fund] for fund in payment['funds'])}")
    elif row['fund'] == 'water' and 'Amount' not in differences:
        differences += _column_difference({part: cents for part, cents in json.loads(row['amounts']).items() if cents}, payment['parts'])
    if row['account_id'] and not payment['is_hidden'] and row['account_id'] != payment['account_id']:
        differences.append('Homeowner: not the one named in Excel')
    return Receipt(label, row['amount_cents'], payment['amount_cents'], differences, payment['name'], payment['id'], row['id'],
                   payment['account_id'] == cashier.NAME_LATER_ID)


def _column_difference(excel, system):
    moved = [f'{label} {"more" if system.get(part, 0) > excel.get(part, 0) else "less"} here' for part, label in ledger.WATER_PARTS.items()
             if system.get(part, 0) != excel.get(part, 0)]
    if not moved:
        return []
    return ['Columns: ' + ', '.join(moved)]
