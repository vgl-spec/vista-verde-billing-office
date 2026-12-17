"""Receipts from the cashier's own Excel workbook, so payments taken while the office still worked in Excel are not
typed again. Sheet W<day> is water (one column per part of the bill), sheet M<day> is dues and miscellaneous.

Nothing is guessed: a receipt is matched to a homeowner only when the whole name belongs to exactly one account (of the
phase written beside it), and a receipt whose columns do not add up is left for the cashier page. The receipt number is
the key, so uploading a fuller copy of the same workbook later only adds what is new. What the workbook says is kept for
receipts already recorded too, so both records can be compared (compare.py). Receipts without a name can be recorded
under Name to follow; a later upload with the names gives them to their homeowners.
"""
import io
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from .. import UserError, audit, cashier, db, ledger, prepaid, statements
from ..money import format_pesos
from .workbook import period_words

SHEET_NAME = re.compile(r'\s*([WM])\s*(\d{1,2})\s*')
MAX_ROWS, MAX_COLUMNS, HEADER_ROWS = 400, 24, 10
MAX_RECEIPT_DIGITS = 12
LOAD_LIMIT = 400    # receipts per press: one press never holds the write lock for long
# The pad each kind of money is written on. Dues and fees share the M sheets but not a pad (office, 2026-12-08).
RECEIPT_TYPE = {'water': 'OR', 'dues': 'SI', 'misc': 'AR'}
NUMBER_HEADINGS = ('SI#', 'R#', 'OR#', 'AR#')   # the office heads the receipt number differently on some days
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
    header = next((index for index, row in enumerate(grid[:HEADER_ROWS]) if _is_header([_heading(cell) for cell in row])), None)
    if header is None and not any(_is_number(cell) and cell for row in grid for cell in row):
        return [], 0   # a day not used yet
    headings = [_heading(cell) for cell in grid[header]] if header is not None else []
    try:
        number = next(index for index, heading in enumerate(headings) if heading in NUMBER_HEADINGS)
        payer, phase, particulars, amount, remarks = (headings.index(word) for word in ('NAME', 'PHASE', 'PARTICULARS', 'AMOUNT', 'REMARKS'))
    except (StopIteration, ValueError):
        # Never skipped: the December sheets headed R# were, and 350 payments stayed unpaid without a word.
        raise UserError(f'Sheet {name} does not have the usual columns (SI#, NAME, PHASE, PARTICULARS, AMOUNT, Remarks). Correct its '
                        'headings in Excel, save it and upload it again. Nothing was read.') from None
    rows, without_amount = [], 0
    for index, cells in enumerate(grid[header + 1:], header + 2):
        receipt_no = _receipt_no(cells[number])
        if not receipt_no:
            continue
        values = {col: cells[col] for col in range(amount + 1, remarks) if _is_number(cells[col]) and cells[col]}
        if not values and not (_is_number(cells[amount]) and cells[amount]):
            without_amount += 1
            continue
        row = Row('', receipt_no, '', 'water' if kind == 'W' else 'dues', f'{name} row {index}', _words(cells[payer]),
                  _words(cells[phase]), _words(cells[particulars]), _method(_words(cells[particulars]), _words(cells[remarks])),
                  _cents(cells[amount]) if _is_number(cells[amount]) else 0)
        _split(row, kind, {headings[col]: value for col, value in values.items()})
        row.receipt_type = RECEIPT_TYPE[row.fund]
        if kind == 'M' and row.fund == 'misc' and not row.particulars:
            row.particulars = _words(cells[remarks])
        rows.append(row)
    return rows, without_amount


def _is_header(headings):
    return sum(word in headings for word in ('NAME', 'PARTICULARS', 'AMOUNT')) > 1


_EACH_KIND_ALONE = ('Type each kind at the cashier by itself, with -A, -B, -C after the receipt number (AR 687-A, AR 687-B, AR 687-C). '
                    'This line then leaves the list by itself.')
_EACH_KIND_ITS_BOX = ('Type it at the cashier as one receipt under Miscellaneous, each kind in its own box. This line then leaves the list '
                      'by itself.')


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
        row.problem = 'One receipt number is used for dues and for something else. ' + _EACH_KIND_ALONE
    elif not row.problem and len(other) > 1:
        row.problem = 'One receipt number is used for more than one kind of miscellaneous payment. ' + _EACH_KIND_ITS_BOX


def _part(heading, known):
    return next((part for words, part in known if heading.startswith(words)), '')


def _heading(cell):
    return ' '.join(str(cell).split()).upper().replace('’', "'").replace(' #', '#') if isinstance(cell, str) else ''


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
        for account in c.all('SELECT a.id, a.name, ph.code FROM accounts a JOIN phases ph ON ph.id = a.phase_id '
                             "WHERE a.is_hidden = 0 AND a.archived_status = ''"):
            self.by_name.setdefault(name_key(account['name']), []).append(account)

    def account_id(self, row):
        found = self.by_name.get(name_key(row.payer_name), []) if name_key(row.payer_name) else []
        if row.phase:
            found = [account for account in found if account['code'] == phase_code(row.phase)]
        return found[0]['id'] if len(found) == 1 else None


def stage(c, rows, filename, user):
    """Keep the receipts for checking. Returns {'new', 'updated', 'recorded'}: a payment already recorded is never changed."""
    payments = c.all('SELECT id, status, receipt_type, receipt_no, amount_cents, paid_on FROM payments')
    recorded = {(p['receipt_type'], p['receipt_no']): p['id'] for p in payments}
    written_otherwise = {}   # (paper, number without zeros in front) -> posted payments: "651" in Excel is AR 0651 on the pad
    for payment in payments:
        if payment['status'] == 'posted':
            written_otherwise.setdefault((payment['receipt_type'], payment['receipt_no'].lstrip('0')), []).append(payment)
    known = {(r['receipt_type'], r['receipt_no']): r for r in c.all('SELECT * FROM cashbook_rows')}
    twins = _twins(c)
    matcher, now, counts = Matcher(c), db.now(), Counter(new=0, updated=0, recorded=0)
    for row in rows:
        key = (row.receipt_type, row.receipt_no)
        old = known.get(key) or {'id': None, 'payment_id': '', 'is_picked': 0, 'is_not_twin': 0, 'account_id': None}
        is_asked = row.fund != 'water' and not old['is_not_twin']
        twin = next((p for p in twins.get(row.receipt_no.lstrip('0'), ()) if p['receipt_type'] != row.receipt_type), None) if is_asked else None
        same = next((p for p in written_otherwise.get((row.receipt_type, row.receipt_no.lstrip('0')), ()) if _is_same(p, row)), None)
        payment_id = old['payment_id'] or recorded.get(key, '') or (same or {}).get('id', '') or (twin['id'] if _is_same(twin, row) else '')
        values = {**{name: getattr(row, name) for name in ('paid_on', 'fund', 'source', 'payer_name', 'phase', 'particulars', 'method',
                                                           'amount_cents', 'problem')},
                  'amounts': json.dumps(row.amounts, sort_keys=True), 'filename': filename[:200], 'uploaded_at': now,
                  'payment_id': payment_id, 'twin_id': '' if payment_id or twin is None else twin['id'], 'note': ''}
        if old['is_picked']:   # what a person chose stays
            values = {name: value for name, value in values.items() if name not in ('method', 'payer_name')}
        else:
            values['account_id'] = matcher.account_id(row) or (old['account_id'] if payment_id else None)
        if old['id'] is None:
            row_id = c.insert('cashbook_rows', {'receipt_type': row.receipt_type, 'receipt_no': row.receipt_no, **values})
            known[key] = {**old, **values, 'id': row_id}
        else:
            c.update('cashbook_rows', old['id'], values, only_if={'payment_id': old['payment_id']})
        counts['recorded' if payment_id else 'updated' if old['id'] else 'new'] += 1
    audit.log(c, user, 'cashbook.upload', 'cashbook', 'upload', None, {'filename': filename[:200], **counts})
    return counts


def _twins(c):
    """{number without zeros in front: [the dues and miscellaneous payments recorded with it, oldest first]}: cashier.find_twin
    for a whole workbook."""
    found = {}
    for payment in c.all(
            "SELECT p.id, p.receipt_type, p.receipt_no, p.amount_cents, p.paid_on FROM payments p WHERE p.status = 'posted' "
            "AND EXISTS (SELECT 1 FROM ledger_entries l WHERE l.payment_id = p.id AND l.kind = 'payment' AND l.applies_to IN ('dues', 'misc')) "
            'ORDER BY p.created_at'):
        found.setdefault(payment['receipt_no'].lstrip('0'), []).append(payment)
    return found


def _is_same(twin, row):
    """Same number, amount and day: the same receipt, typed at the cashier with another kind of paper."""
    amount, day = (row['amount_cents'], row['paid_on']) if isinstance(row, dict) else (row.amount_cents, row.paid_on)
    return twin is not None and twin['amount_cents'] == amount and twin['paid_on'] == day


def _number_taken(payment):
    return (f"{payment['receipt_type']} {payment['receipt_no']} is already recorded for {payment['name']}: {format_pesos(payment['amount_cents'])} on "
            f"{statements.long_date(payment['paid_on'])}. Check the number on the paper copy.")


def _typed_with_another_number(c, row):
    """A payment of this homeowner, day, kind and amount that was typed at the cashier (no workbook receipt is linked to it).
    The office wrote both records side by side from December 4: one mistyped number would count the money twice."""
    return c.one(
        "SELECT p.id FROM payments p JOIN accounts a ON a.id = p.account_id WHERE p.account_id = ? AND p.paid_on = ? AND p.amount_cents = ? "
        "AND p.status = 'posted' AND a.is_hidden = 0 AND EXISTS (SELECT 1 FROM ledger_entries l WHERE l.payment_id = p.id "
        "AND l.kind = 'payment' AND l.applies_to = ?) AND NOT EXISTS (SELECT 1 FROM cashbook_rows r WHERE r.payment_id = p.id "
        'OR (r.receipt_type = p.receipt_type AND r.receipt_no = p.receipt_no)) ORDER BY p.created_at LIMIT 1',
        (row['account_id'], row['paid_on'], row['amount_cents'], {'water': 'bill', 'dues': 'dues', 'misc': 'misc'}[row['fund']]))


# --- recording --------------------------------------------------------------------------------------------

# Already a payment, whether from here or typed at the cashier (then the receipt number is taken).
# A receipt with a problem is typed at the cashier: whole, each kind in its own box (2026-12-14), or one payment per kind
# (office, 2026-12-10: AR 687-A, AR 687-B, AR 687-C); with the pad's zeros in front or without. '_' is one character, so
# 687-VOID (a freed number) is no part. The CASE keeps the LIKE to those few rows.
_PART_FORMS = ' OR '.join(f"p.receipt_no = '{'0' * zeros}' || r.receipt_no OR p.receipt_no LIKE '{'0' * zeros}' || r.receipt_no || '-_'"
                          for zeros in range(3))
PARTS_SQL = (f"CASE WHEN r.problem = '' THEN FALSE ELSE EXISTS (SELECT 1 FROM payments p WHERE p.receipt_type = r.receipt_type "
             f"AND p.status = 'posted' AND ({_PART_FORMS})) END")
RECORDED_SQL = ("(r.payment_id <> '' OR EXISTS (SELECT 1 FROM payments p WHERE p.receipt_type = r.receipt_type AND p.receipt_no = r.receipt_no) "
                f'OR {PARTS_SQL})')
TWIN_SQL = "(r.twin_id <> '' AND r.is_not_twin = 0)"   # perhaps recorded already on another kind of paper: a person says
OPEN_SQL = f"NOT {RECORDED_SQL} AND r.is_left_out = 0 AND r.problem = '' AND NOT {TWIN_SQL}"
READY_SQL = f'{OPEN_SQL} AND r.account_id IS NOT NULL'
UNNAMED_SQL = f'{OPEN_SQL} AND r.account_id IS NULL'
NAME_LATER_SQL = ("EXISTS (SELECT 1 FROM payments p WHERE p.id = r.payment_id AND p.status = 'posted' "
                  f"AND p.account_id = '{cashier.NAME_LATER_ID}')")
# Recorded without a name, and the homeowner is known by now (the name was typed in Excel and uploaded again, or chosen).
NAMED_SQL = f'r.account_id IS NOT NULL AND {NAME_LATER_SQL}'
# No homeowner yet, whether still open or already recorded under Name to follow.
WAITING_SQL = f'(({UNNAMED_SQL}) OR (r.account_id IS NULL AND r.is_left_out = 0 AND {NAME_LATER_SQL}))'


def load_ready(c, user):
    """Record the receipts that are ready, oldest first, at most LOAD_LIMIT. Returns (recorded, held back)."""
    return _load(c, user, READY_SQL, 'cashbook.load', _record)


def load_unnamed(c, user):
    """Record the receipts without a homeowner under Name to follow, so the collections of their days are complete."""
    return _load(c, user, UNNAMED_SQL, 'cashbook.load_unnamed', _record_unnamed)


def _load(c, user, where, action, record):
    rows = c.all(f'SELECT r.* FROM cashbook_rows r WHERE {where} ORDER BY CASE WHEN r.note = \'\' THEN 0 ELSE 1 END, r.paid_on, '
                 f'r.receipt_type, r.receipt_no LIMIT {LOAD_LIMIT}')
    recorded = held = 0
    for row in rows:
        # The claim and the payment are one transaction: a second press finds the row taken and records nothing.
        if not c.update('cashbook_rows', row['id'], {'payment_id': SAVING}, only_if={'payment_id': ''}):
            continue
        same = cashier.find_written_otherwise(c, row['receipt_type'], row['receipt_no'])
        if same:   # typed at the cashier with the zeros the pad prints ("651" in Excel is AR 0651)
            is_same = _is_same(same, row)
            c.update('cashbook_rows', row['id'], {'payment_id': same['id'], 'note': ''} if is_same else {'payment_id': '', 'note': _number_taken(same)})
            held += not is_same
            continue
        twin = cashier.find_twin(c, row['receipt_type'], row['receipt_no']) if row['fund'] != 'water' and not row['is_not_twin'] else None
        if twin and _is_same(twin, row):  # typed at the cashier since the upload
            c.update('cashbook_rows', row['id'], {'payment_id': twin['id'], 'note': ''})
            continue
        twin = twin or (None if row['is_not_twin'] else _typed_with_another_number(c, row))
        if twin:
            c.update('cashbook_rows', row['id'], {'payment_id': '', 'twin_id': twin['id'], 'note': ''})
            held += 1
            continue
        try:
            payment_id, note = record(c, user, row), ''
            recorded += 1
        except UserError as error:
            payment_id, note = '', str(error)
            held += 1
        c.update('cashbook_rows', row['id'], {'payment_id': payment_id, 'note': note})
    if recorded:
        audit.log(c, user, action, 'cashbook', 'load', None, {'recorded': recorded, 'held': held})
    return recorded, held


def _record(c, user, row):
    """Every refusal below happens before the first line is written (cashier.py checks first, then saves)."""
    account = c.one('SELECT id, name, account_no, is_hidden FROM accounts WHERE id = ?', (row['account_id'],))
    amounts = json.loads(row['amounts'])
    # The money was counted with that day's Excel, so a drawer already closed (or never opened) here is not asked about.
    receipt = cashier.Receipt(row['receipt_type'], row['receipt_no'], row['paid_on'], row['method'],
                              row['payer_name'] if account['is_hidden'] else '', is_drawer_settled=True)
    origin = _origin(row)
    if account['is_hidden'] and (row['fund'] != 'misc' or not row['payer_name']):
        raise UserError('Choose the homeowner: only a miscellaneous receipt with a name on it can be of somebody who is not one.')
    if row['fund'] == 'water':
        parts = {part: amounts.get(part, 0) for part in ledger.WATER_PARTS}
        return cashier.record_water(c, user, account, parts, receipt, allow_over=True, settle_excel_days=True, imported_from=origin)
    if row['fund'] == 'dues':
        return cashier.record_dues_amount(c, user, account, row['amount_cents'], receipt, settle_excel_days=True,
                                          named_until=last_month_named(row['particulars']), imported_from=origin)
    return cashier.record_misc(c, user, account, [_fee(row, amounts)], receipt, imported_from=origin)


def _record_unnamed(c, user, row):
    amounts = json.loads(row['amounts'])
    receipt = cashier.Receipt(row['receipt_type'], row['receipt_no'], row['paid_on'], row['method'], row['payer_name'], is_drawer_settled=True)
    if row['fund'] == 'misc':
        return cashier.record_misc_name_later(c, user, [_fee(row, amounts)], receipt, imported_from=_origin(row))
    return cashier.record_name_later(c, user, {'water': 'bill', 'dues': 'dues'}[row['fund']], amounts, receipt, imported_from=_origin(row))


def _origin(row):
    return f"cashier workbook, {row['source']}"


def _fee(row, amounts):
    kind = next(iter(amounts))   # a row of several kinds has a problem and is never recorded from here (_split)
    return cashier.Fee(kind, row['particulars'] or ('Others' if kind == 'others' else ''), row['amount_cents'])


def name_row(c, user, row_id, account_id):
    """Give one receipt without a homeowner to the one a person confirmed; False when it has one by now or was left out."""
    if c.one("SELECT id FROM accounts WHERE id = ? AND is_hidden = 0 AND archived_status = ''", (account_id,)) is None:
        raise UserError('One of the homeowners is no longer on the list. Open the page again.')
    named = c.execute("UPDATE cashbook_rows SET account_id = ?, is_picked = 1, note = '' WHERE id IN "
                      f'(SELECT r.id FROM cashbook_rows r WHERE r.id = ? AND {WAITING_SQL})', (account_id, row_id)).rowcount
    if not named:
        return False
    audit.log(c, user, 'cashbook.pick', 'cashbook', row_id, {'account_id': None}, {'account_id': account_id})
    return True


def name_recorded(c, user):
    """Give the payments recorded without a name to the homeowners known by now, at most LOAD_LIMIT. Returns how many."""
    rows = c.all('SELECT p.* FROM cashbook_rows r JOIN payments p ON p.id = r.payment_id '
                 f'JOIN accounts a ON a.id = r.account_id WHERE {NAMED_SQL} AND a.is_hidden = 0 ORDER BY r.paid_on, r.receipt_no LIMIT {LOAD_LIMIT}')
    homeowners = {row['payment']: row for row in c.all(
        f'SELECT r.payment_id AS payment, r.particulars, a.id, a.name, a.account_no FROM cashbook_rows r JOIN accounts a ON a.id = r.account_id '
        f'WHERE {NAMED_SQL}')}
    named = sum(cashier.assign(c, user, row, homeowners[row['id']], reason='Name in the cashier workbook',
                               named_until=last_month_named(homeowners[row['id']]['particulars'])) for row in rows)
    if named:
        audit.log(c, user, 'cashbook.name', 'cashbook', 'load', None, {'named': named})
    return named


def fees_to_ar(c):
    """Give the fees recorded from the workbook as SI, before 2026-12-08, the paper they were really written on; returns how
    many. Runs at every start and finds nothing once done. Left alone: a fee typed at the cashier as SI (a person chose it),
    a voided one (its AR number may be typed again) and a number that is an AR of its own already."""
    payments = c.all(
        "SELECT p.id, p.receipt_no FROM payments p JOIN cashbook_rows r ON r.payment_id = p.id WHERE r.receipt_type = 'AR' AND p.receipt_type = 'SI' "
        "AND p.status = 'posted' AND EXISTS (SELECT 1 FROM audit_log e WHERE e.entity = 'payment' AND e.entity_id = p.id AND e.action = 'payment.record' "
        "AND e.after LIKE '%\"imported_from\"%') "
        "AND NOT EXISTS (SELECT 1 FROM payments o WHERE o.receipt_type = 'AR' AND o.receipt_no = p.receipt_no) "
        "AND NOT EXISTS (SELECT 1 FROM spoiled_receipts s WHERE s.receipt_type = 'AR' AND s.receipt_no = p.receipt_no AND s.status = 'spoiled')")
    for payment in payments:
        c.update('payments', payment['id'], {'receipt_type': 'AR'}, only_if={'receipt_type': 'SI'})
        audit.log(c, None, 'payment.paper', 'payment', payment['id'], {'receipt': f"SI {payment['receipt_no']}"},
                  {'receipt': f"AR {payment['receipt_no']}"},
                  reason='Miscellaneous payments in the cashier workbook are on the AR pad (office, December 8, 2026).')
    return len(payments)



def void_recorded_twice(c, void):
    """Void the workbook copy of a receipt the cashier also typed with the zeros the pad prints in front of the number (Excel
    "651", cashier AR 0651): same paper, homeowner, day and amount. Before 2026-12-09 the two numbers were not compared, so
    both were recorded and the day's collection counted the receipt twice. The cashier's payment stays (its cash was counted
    in the drawer) and the workbook row points to it from now on. `void` is routes.payments.void_posted. Returns how many;
    runs at every start and finds nothing once done."""
    payments = c.all("SELECT p.id, p.account_id, p.receipt_type, p.receipt_no, p.amount_cents, p.paid_on, p.status, r.id AS row_id "
                     "FROM payments p LEFT JOIN cashbook_rows r ON r.payment_id = p.id WHERE p.status = 'posted'")
    def same_receipt(payment):
        return (payment['receipt_type'], payment['receipt_no'].lstrip('0'), payment['account_id'], payment['paid_on'], payment['amount_cents'])
    typed = {}
    for payment in payments:
        if payment['row_id'] is None:
            typed.setdefault(same_receipt(payment), []).append(payment)
    voided = 0
    for payment in payments:
        kept = next((other for other in typed.get(same_receipt(payment), ()) if other['receipt_no'] != payment['receipt_no']), None)
        if payment['row_id'] is None or kept is None:
            continue
        label = f"{kept['receipt_type']} {kept['receipt_no']}"
        if void(c, None, payment, f'Recorded twice: the same receipt was typed at the cashier as {label} (Excel left out the zeros in front)'):
            voided += 1
        c.update('cashbook_rows', payment['row_id'], {'payment_id': kept['id']})
    return voided


def last_month_named(particulars):
    """The last dues month a receipt names ("NOV 2026 - OCT 2027 MD" -> 2027-10), '' when none can be read."""
    return prepaid.covered_until(particulars or '')[0]


def settle_excel_days(c):
    """Put the workbook dues receipts dated before the balances were brought in (cashier.BALANCES_FROM) on what they paid:
    the old dues balances, the months after the Excel statements that the receipt names, and the rest settled in Excel.
    Builds before 2026-12-08 charged the months from the billing month on whatever the receipt said (December given for
    free), and the first build of 2026-12-08 settled everything, also the months a receipt paid ahead. Only the charges
    the receipt made move; its payment lines and the cash stay (day totals sum them). Returns (put right, left for a
    person); runs at every start and finds nothing once done."""
    payments = c.all(
        "SELECT p.id, p.account_id, p.receipt_type, p.receipt_no, p.paid_on, p.amount_cents, COALESCE(r.particulars, '') AS particulars "
        "FROM payments p JOIN accounts a ON a.id = p.account_id LEFT JOIN cashbook_rows r ON r.payment_id = p.id "
        "WHERE p.status = 'posted' AND p.paid_on < ? AND a.is_hidden = 0 "
        "AND EXISTS (SELECT 1 FROM ledger_entries l WHERE l.payment_id = p.id AND l.account_id = p.account_id AND l.kind = 'payment' "
        "AND l.applies_to = 'dues') "
        "AND EXISTS (SELECT 1 FROM audit_log e WHERE e.entity = 'payment' AND e.entity_id = p.id AND e.action = 'payment.record' "
        "AND e.after LIKE '%\"imported_from\"%')", (cashier.BALANCES_FROM,))
    if not payments:
        return 0, 0
    rate, fixed, left = cashier.dues_rate(c), 0, 0
    for payment in payments:
        change = _excel_days_change(c, payment, rate)
        if change is None:
            continue
        c.execute('SAVEPOINT excel_days')
        if _apply_excel_days(c, payment, *change):
            c.execute('RELEASE SAVEPOINT excel_days')
            fixed += 1
        else:   # older unpaid dues would take the money, and the wrong line would show as owed
            c.execute('ROLLBACK TO SAVEPOINT excel_days')
            c.execute('RELEASE SAVEPOINT excel_days')
            left += 1
    return fixed, left


def _excel_days_change(c, payment, rate):
    """(charges to take back, months to charge, settled in Excel to post), or None when the receipt is already right."""
    entries = cashier.account_entries(c, payment['account_id'])
    reversed_ids = {e['reverses_id'] for e in entries if e['reverses_id']}
    standing = [e for e in entries if e['kind'] != 'reversal' and e['id'] not in reversed_ids]
    made = [e for e in standing if e['payment_id'] == payment['id'] and e['amount_cents'] > 0]
    made_ids = {e['id'] for e in made}
    ever_made = {e['id'] for e in entries if e['payment_id'] == payment['id'] and e['kind'] != 'reversal' and e['amount_cents'] > 0}
    if any(e['memo'].endswith(cashier.OFF_STATEMENT) for e in made if e['kind'] == 'opening') \
            or any((e['memo'] or '').endswith(cashier.PAID_NOVEMBER) for e in entries if e['reverses_id'] in ever_made):
        return None   # an administrator already said what it paid; its own charge would look wrong to the sums below
    # What the receipt paid on charges it did not make (old balances), and what is left for the rest.
    on_others = -sum(e['amount_cents'] for e in standing if e['payment_id'] == payment['id'] and e['kind'] == 'payment'
                     and e['pays_id'] and e['pays_id'] not in ever_made)
    others = [e for e in entries if e['id'] not in made_ids and not (e['reverses_id'] in made_ids)]
    ahead = cashier.excel_days_months_ahead(others, last_month_named(payment['particulars']), payment['amount_cents'] - on_others,
                                            rate, cashier.prepaid_through(c, payment['account_id']))
    settled = payment['amount_cents'] - on_others - rate * len(ahead)
    months = sorted(e['period'] for e in made if e['kind'] == 'dues')
    settled_now = [e for e in made if e['kind'] == 'opening']
    if months == ahead and sum(e['amount_cents'] for e in settled_now) == settled and len(settled_now) <= 1:
        return None
    keep = set(ahead)
    take_back = [e for e in made if e['kind'] == 'opening' or e['kind'] != 'dues' or e['period'] not in keep or months.count(e['period']) > 1]
    if any(e['kind'] not in ('dues', 'opening') for e in take_back):
        return None   # a receipt that also made another kind of charge was typed by hand: never touched here
    kept = {e['period'] for e in made if e['kind'] == 'dues' and e not in take_back}
    return take_back, [month for month in ahead if month not in kept], settled


def _apply_excel_days(c, payment, take_back, months, settled):
    account = {'id': payment['account_id']}
    receipt = cashier.Receipt(payment['receipt_type'], payment['receipt_no'], payment['paid_on'], '')
    for charge in take_back:
        ledger.reverse(c, charge['id'], 'Receipt of the Excel days: put on the months it paid', None)
    new_ids = [ledger.post(c, payment['account_id'], 'dues', cashier.dues_rate(c), period=month, memo='Monthly dues (paid at the cashier)',
                           user=None, payment_id=payment['id'], posted_on=payment['paid_on']) for month in months]
    if settled > 0:
        new_ids.append(cashier._settled_in_excel_charge(c, None, account, payment['id'], receipt, settled, 'dues').entry_id)
    open_ids = {charge.entry_id for charge in ledger.fifo_open_charges(cashier.account_entries(c, payment['account_id'])).open_charges}
    if open_ids & set(new_ids):
        return False
    audit.log(c, None, 'payment.excel_days', 'payment', payment['id'],
              {'months_charged': sorted(e['period'] for e in take_back if e['kind'] == 'dues')},
              {'months_charged': months, 'settled_in_excel': max(settled, 0)},
              reason=f'Dated before {cashier.BALANCES_FROM}: the November statements had already counted what it paid up to October 2026.')
    return True
