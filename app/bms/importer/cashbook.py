"""Receipts from the cashier's own Excel workbook, so payments taken while the office still worked in Excel are not
typed again. Sheet W<day> is water (one column per part of the bill), sheet M<day> is dues and miscellaneous.

Nothing is guessed: a receipt is matched to a homeowner only when the whole name belongs to exactly one account (of the
phase written beside it), and a receipt whose columns do not add up is left for the cashier page. The receipt number is
the key, so uploading a fuller copy of the same workbook later only adds what is new.
"""
import io
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from .. import UserError, audit, cashier, db, ledger
from ..money import format_pesos
from .workbook import period_words

SHEET_NAME = re.compile(r'\s*([WM])\s*(\d{1,2})\s*')
MAX_ROWS, MAX_COLUMNS, HEADER_ROWS = 400, 24, 10
MAX_RECEIPT_DIGITS = 12
LOAD_LIMIT = 400    # receipts per press: one press never holds the write lock for long
RECEIPT_TYPE = {'W': 'OR', 'M': 'SI'}
SAVING = 'saving'   # the claim on a row inside the transaction that records it
# What each column heading means. Longest words first is not needed: no heading holds two of them.
WATER_HEADINGS = (('CURRENT', 'current'), ('PREVIOUS', 'previous'), ('OLD ACCOUNT', 'old'), ('SYS LOSS', 'system_loss'),
                  ('SYSTEM LOSS', 'system_loss'), ('PENALTY', 'penalty'))
DUES_HEADINGS = (("MD'S CURRENT", 'current'), ("PREV. MD'S", 'previous'), ("OLD MD'S", 'old'))
MISC_HEADINGS = (('STICKER', 'sticker'), ('RENTALS', 'rentals'), ('BUSINESS PERMIT', 'permit'), ('MEMBERSHIP', 'membership'),
                 ('CONSTRUCTION', 'construction'), ('NEW CONNECTION', 'connection'), ('CASH BOND', ledger.CASH_BOND), ('OTHERS', 'others'))
CHECK_WORDS = re.compile(r'\b(?:CHECK|CHEQUE|BDO|BPI)\b', re.IGNORECASE)   # "BDO # 123456" is a check of that bank
GCASH_WORDS = re.compile(r'\bG-?CASH\b', re.IGNORECASE)
PHASE_WORDS = re.compile(r'(?:PHASE|PH)?\s*([0-9]?[A-Z]?)')


@dataclass
class Row:
    receipt_type: str
    receipt_no: str
    paid_on: str
    fund: str
    source: str
    payer_name: str
    phase: str
    particulars: str
    method: str
    amount_cents: int
    amounts: dict = field(default_factory=dict)
    problem: str = ''


def parse(data, from_date):
    """(receipts paid on or after from_date, how many numbers have no amount). Cancelled receipts have no amount."""
    import openpyxl
    try:
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise UserError('This file could not be opened as an Excel workbook.') from None
    try:
        sheets = {}
        for name in book.sheetnames:
            match = SHEET_NAME.fullmatch(name.upper())
            if match:
                grid = [list(row) for row in book[name].iter_rows(min_row=1, max_row=MAX_ROWS, max_col=MAX_COLUMNS, values_only=True)]
                sheets[name.strip()] = (match[1], int(match[2]), grid)
    finally:
        book.close()
    if not sheets:
        raise UserError('This is not the cashier’s collection workbook: it has no sheets named W1, M1, W2, M2 and so on.')
    # The day is in the sheet's name; a date typed in the sheet can be a copy of another day's, so only its month is used.
    months = Counter(f'{cell:%Y-%m}' for _, _, grid in sheets.values() for row in grid for cell in row[:1] if isinstance(cell, (date, datetime)))
    if not months:
        raise UserError('No date was found in the first column of any sheet, so the month of this workbook is not known.')
    month = months.most_common(1)[0][0]
    rows, without_amount = [], 0
    for name, (kind, day, grid) in sheets.items():
        found, empty = _read_sheet(name, kind, grid)
        if not found and not empty:
            continue
        try:
            paid_on = date(int(month[:4]), int(month[5:]), day).isoformat()
        except ValueError:
            raise UserError(f'Sheet {name} has receipts, but {period_words(month)} has no day {day}.') from None
        if paid_on < from_date:
            continue
        for row in found:
            row.paid_on = paid_on
        rows += found
        without_amount += empty
    numbers = Counter((row.receipt_type, row.receipt_no) for row in rows)
    for row in rows:
        if numbers[row.receipt_type, row.receipt_no] > 1:
            row.problem = row.problem or 'This receipt number is in the workbook more than once.'
    return rows, without_amount


def _read_sheet(name, kind, grid):
    header = next((index for index, row in enumerate(grid[:HEADER_ROWS]) if 'SI#' in [_heading(cell) for cell in row]), None)
    if header is None:
        return [], 0
    headings = [_heading(cell) for cell in grid[header]]
    try:
        number, payer, phase, particulars, amount = (headings.index(word) for word in ('SI#', 'NAME', 'PHASE', 'PARTICULARS', 'AMOUNT'))
        remarks = headings.index('REMARKS')
    except ValueError:
        raise UserError(f'Sheet {name} does not have the usual columns (SI#, NAME, PHASE, PARTICULARS, AMOUNT, Remarks). '
                        'Nothing was read.') from None
    rows, without_amount = [], 0
    for index, cells in enumerate(grid[header + 1:], header + 2):
        receipt_no = _receipt_no(cells[number])
        if not receipt_no:
            continue
        values = {col: cells[col] for col in range(amount + 1, remarks) if _is_number(cells[col]) and cells[col]}
        if not values and not (_is_number(cells[amount]) and cells[amount]):
            without_amount += 1
            continue
        row = Row(RECEIPT_TYPE[kind], receipt_no, '', 'water' if kind == 'W' else 'dues', f'{name} row {index}', _words(cells[payer]),
                  _words(cells[phase]), _words(cells[particulars]), _method(_words(cells[particulars]), _words(cells[remarks])),
                  _cents(cells[amount]) if _is_number(cells[amount]) else 0)
        _split(row, kind, {headings[col]: value for col, value in values.items()})
        if kind == 'M' and row.fund == 'misc' and not row.particulars:
            row.particulars = _words(cells[remarks])
        rows.append(row)
    return rows, without_amount


def _split(row, kind, values):
    """Fill in the fund and the parts of one receipt, or say why it cannot be split."""
    dues, other = {}, {}
    for heading, value in values.items():
        cents = _cents(value)
        part = _part(heading, WATER_HEADINGS if kind == 'W' else DUES_HEADINGS)
        misc = _part(heading, MISC_HEADINGS) if kind == 'M' else ''
        if part:
            dues[part] = dues.get(part, 0) + cents
        elif misc:
            other[misc] = other.get(misc, 0) + cents
        else:
            row.problem = f'An amount is in a column that is not known ({heading or "no heading"}).'
    row.amounts = {**dues, **other}
    if other and not dues:
        row.fund = 'misc'
    if any(cents < 0 for cents in row.amounts.values()):
        row.problem = 'One of the amounts is below zero.'
    elif not row.problem and sum(row.amounts.values()) != row.amount_cents:
        row.problem = (f'The columns add up to {format_pesos(sum(row.amounts.values()))} but the receipt is '
                       f'{format_pesos(row.amount_cents)}.')
    elif not row.problem and dues and other:
        row.problem = 'One receipt number is used for dues and for something else.'
    elif not row.problem and len(other) > 1:
        row.problem = 'One receipt number is used for more than one kind of miscellaneous payment.'


def _part(heading, known):
    return next((part for words, part in known if heading.startswith(words)), '')


def _heading(cell):
    return ' '.join(str(cell).split()).upper().replace('’', "'") if isinstance(cell, str) else ''


def _words(cell):
    if isinstance(cell, float) and cell.is_integer():
        cell = int(cell)
    return ' '.join(str(cell).split())[:120] if cell is not None else ''


def _is_number(cell):
    return isinstance(cell, (int, float, Decimal)) and not isinstance(cell, bool)


def _receipt_no(cell):
    """The number as digits; totals and headings have none. A number typed as text counts too."""
    if isinstance(cell, float) and cell.is_integer():
        cell = int(cell)
    text = str(cell).strip() if isinstance(cell, (int, str)) and not isinstance(cell, bool) else ''
    return text if text.isascii() and text.isdigit() and len(text) <= MAX_RECEIPT_DIGITS and int(text) else ''


def _cents(value):
    return int((Decimal(str(value)) * 100).to_integral_value(rounding='ROUND_HALF_UP'))


def _method(*texts):
    text = ' '.join(texts)
    return 'check' if CHECK_WORDS.search(text) else 'gcash' if GCASH_WORDS.search(text) else 'cash'


# --- matching and staging ---------------------------------------------------------------------------------

def name_key(name):
    """The words of a name in any order: "CRUZ, ANA M." and "ANA M. CRUZ" are the same person."""
    return ' '.join(sorted(re.sub(r'[^A-Z0-9Ñ]', ' ', name.upper()).split()))


def phase_code(text):
    match = PHASE_WORDS.fullmatch(text.upper().strip())
    return match[1] if match else text.upper().strip()


class Matcher:
    def __init__(self, c):
        self.by_name = {}
        for account in c.all('SELECT a.id, a.name, ph.code FROM accounts a JOIN phases ph ON ph.id = a.phase_id WHERE a.is_hidden = 0'):
            self.by_name.setdefault(name_key(account['name']), []).append(account)

    def account_id(self, row):
        found = self.by_name.get(name_key(row.payer_name), []) if name_key(row.payer_name) else []
        if row.phase:
            found = [account for account in found if account['code'] == phase_code(row.phase)]
        return found[0]['id'] if len(found) == 1 else None


def stage(c, rows, filename, user):
    """Keep the receipts for checking. Returns {'new', 'updated', 'recorded'}: a receipt already recorded is left alone."""
    recorded = {(p['receipt_type'], p['receipt_no']) for p in c.all("SELECT receipt_type, receipt_no FROM payments WHERE receipt_type IN ('OR', 'SI')")}
    known = {(r['receipt_type'], r['receipt_no']): r for r in c.all('SELECT * FROM cashbook_rows')}
    matcher, now, counts = Matcher(c), db.now(), Counter(new=0, updated=0, recorded=0)
    for row in rows:
        key = (row.receipt_type, row.receipt_no)
        old = known.get(key)
        if key in recorded or (old and old['payment_id']):
            counts['recorded'] += 1
            continue
        values = {**{name: getattr(row, name) for name in ('paid_on', 'fund', 'source', 'payer_name', 'phase', 'particulars', 'method',
                                                           'amount_cents', 'problem')},
                  'amounts': json.dumps(row.amounts, sort_keys=True), 'filename': filename[:200], 'uploaded_at': now}
        if old is None:
            row_id = c.insert('cashbook_rows', {'receipt_type': row.receipt_type, 'receipt_no': row.receipt_no, **values,
                                                'account_id': matcher.account_id(row)})
            known[key] = {'id': row_id, 'payment_id': '', 'is_picked': 0}
            counts['new'] += 1
        else:
            if old['is_picked']:   # what a person chose stays
                values = {name: value for name, value in values.items() if name not in ('method', 'payer_name')}
            else:
                values['account_id'] = matcher.account_id(row)
            c.update('cashbook_rows', old['id'], {**values, 'note': ''}, only_if={'payment_id': ''})
            counts['updated'] += 1
    audit.log(c, user, 'cashbook.upload', 'cashbook', 'upload', None, {'filename': filename[:200], **counts})
    return counts


# --- recording --------------------------------------------------------------------------------------------

# Already a payment, whether from here or typed at the cashier (then the receipt number is taken).
RECORDED_SQL = ("(r.payment_id <> '' OR EXISTS (SELECT 1 FROM payments p WHERE p.receipt_type = r.receipt_type AND p.receipt_no = r.receipt_no))")
READY_SQL = f"NOT {RECORDED_SQL} AND r.is_left_out = 0 AND r.problem = '' AND r.account_id IS NOT NULL"


def load_ready(c, user):
    """Record the receipts that are ready, oldest first, at most LOAD_LIMIT. Returns (recorded, held back)."""
    rows = c.all(f'SELECT r.* FROM cashbook_rows r WHERE {READY_SQL} ORDER BY CASE WHEN r.note = \'\' THEN 0 ELSE 1 END, r.paid_on, '
                 f'r.receipt_type, r.receipt_no LIMIT {LOAD_LIMIT}')
    period = cashier.statement_period(c)
    recorded = held = 0
    for row in rows:
        # The claim and the payment are one transaction: a second press finds the row taken and records nothing.
        if not c.update('cashbook_rows', row['id'], {'payment_id': SAVING}, only_if={'payment_id': ''}):
            continue
        try:
            payment_id, note = _record(c, user, row, period), ''
            recorded += 1
        except UserError as error:
            payment_id, note = '', str(error)
            held += 1
        c.update('cashbook_rows', row['id'], {'payment_id': payment_id, 'note': note})
    if recorded:
        audit.log(c, user, 'cashbook.load', 'cashbook', 'load', None, {'recorded': recorded, 'held': held})
    return recorded, held


def _record(c, user, row, period):
    """Every refusal below happens before the first line is written (cashier.py checks first, then saves)."""
    account = c.one('SELECT id, name, account_no, is_hidden FROM accounts WHERE id = ?', (row['account_id'],))
    amounts = json.loads(row['amounts'])
    receipt = cashier.Receipt(row['receipt_type'], row['receipt_no'], row['paid_on'], row['method'],
                              row['payer_name'] if account['is_hidden'] else '')
    origin = f"cashier workbook, {row['source']}"
    if account['is_hidden'] and (row['fund'] != 'misc' or not row['payer_name']):
        raise UserError('Choose the homeowner: only a miscellaneous receipt with a name on it can be of somebody who is not one.')
    if row['fund'] == 'water':
        if cashier.is_bill_waiting(c, account['id'], period):
            raise UserError(f'Issue the {period_words(period)} bill of this homeowner first (Reading & SOA > Bills and statements).')
        parts = {part: amounts.get(part, 0) for part in ledger.WATER_PARTS}
        return cashier.record_water(c, user, account, parts, receipt, allow_over=True, imported_from=origin)
    if row['fund'] == 'dues':
        if cashier.is_bill_waiting(c, account['id'], period):
            raise UserError(f'Issue the {period_words(period)} bill of this homeowner first (Reading & SOA > Bills and statements).')
        return cashier.record_dues_amount(c, user, account, row['amount_cents'], receipt, imported_from=origin)
    kind = next(iter(amounts))
    details = row['particulars'] or ('Others' if kind == 'others' else '')
    return cashier.record_misc(c, user, account, kind, details, row['amount_cents'], receipt, imported_from=origin)
