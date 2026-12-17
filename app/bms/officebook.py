"""One phase's month as an Excel workbook in the office's own layout: the same sheets and columns staff typed before the system.

The layouts are the importer's (importer/workbook.LAYOUTS), so a workbook written here can be read back by Import Excel:
  * the meter reading sheet ('R-1A', 'MRPH 1D', ...) with that phase's columns,
  * the statement sheet ('PH 1A', 'PH1D', ...) with one block per homeowner, formulas included,
  * 3 months comparison, list of water subscribers and this month's payments.
"""
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal

from . import billing, ledger, statements
from .importer.workbook import LAYOUTS, Layout
from .xlsx import Cell, Sheet, column_letter, workbook

COMPARED_MONTHS = 3
DATE_WIDTH = 15
NOTE_OFFSET = 10            # staff write payments beside the statement, ten columns from its left edge
METER_LINES = 11            # rows of the statement's left-hand side (name ... consumption)
BLOCK_GAP = 2
BRACKET_WORDS = re.compile(r'(\d+)\D+(\d+)? ?m³')
TYPE_CODES = {'residential': 'R', 'commercial': 'COMM'}


def file_name(phase, period):
    return f'Phase {phase} SOA {statements.month_label(period)}.xlsx'


def build(c, phase, period):
    """Workbook bytes for a phases row and a billing month, or None when the phase has no homeowners."""
    homeowners = _homeowners(c, phase, period)
    if not homeowners:
        return None
    layout = _layout_of(phase['code'])
    return workbook([
        _reading_sheet(layout, homeowners, period),
        _statement_sheet(layout, homeowners, period),
        _comparison_sheet(c, homeowners, period),
        _subscriber_sheet(phase, homeowners),
        _payment_sheet(c, phase, period),
    ])


def _layout_of(phase):
    # A phase the office adds later has no workbook of its own yet: it gets the columns most phases share.
    return next((layout for layout in LAYOUTS if layout.phase == phase), None) or Layout(
        phase, f'R-{phase}', 4, serial=2, name=3, address=4, type=5, meter_no=6, present=7, present_on=8, previous=9,
        previous_on=10, soa_sheets=(f'PH {phase}',), name_columns=(1,))


def _homeowners(c, phase, period):
    """Everything the sheets show about each homeowner of the phase, in account order. Seven queries, whatever the size."""
    in_phase = 'SELECT id FROM accounts WHERE phase_id = ? AND is_hidden = 0'
    of_phase = (phase['id'],)
    readings = {r['account_id']: r for r in c.all(
        f'SELECT * FROM readings r WHERE r.period = ? AND {billing.READ} AND r.account_id IN ({in_phase})', (period, *of_phase))}
    meters = {m['account_id']: m['meter_no'] for m in c.all(
        f"SELECT account_id, meter_no FROM meters WHERE removed_on IS NULL AND account_id IN ({in_phase}) "
        "ORDER BY COALESCE(installed_on, ''), id", of_phase)}
    before = {r['account_id']: r for r in c.all(
        f'SELECT account_id, MAX(period) AS period, MAX(read_on) AS read_on FROM readings r WHERE r.period < ? AND {billing.READ} '
        f'AND r.account_id IN ({in_phase}) GROUP BY account_id', (period, *of_phase))}
    bill_ids = [row['id'] for row in c.all(
        f"SELECT id FROM bills WHERE period = ? AND status <> 'cancelled' AND account_id IN ({in_phase})", (period, *of_phase))]
    models = {model['bill']['account_id']: model for model in statements.load_statements(c, bill_ids)}
    entries = statements.entries_by_account(c, in_phase, of_phase)
    paid = defaultdict(list)
    for row in c.all("SELECT account_id, receipt_type, receipt_no, paid_on, amount_cents FROM payments WHERE status = 'posted' "
                     f'AND paid_on >= ? AND paid_on < ? AND account_id IN ({in_phase}) ORDER BY paid_on, receipt_no',
                     (f'{period}-01', f'{statements.add_months(period, 1)}-01', *of_phase)):
        paid[row['account_id']].append(row)
    accounts = c.all('SELECT id, account_no, name, address, category, type_check, status, former_owner, water_source FROM accounts '
                     'WHERE phase_id = ? AND is_hidden = 0 AND has_water = 1 ORDER BY account_no', of_phase)  # dues only: not on the water sheet
    homeowners = [{
        **account, 'meter_no': meters.get(account['id'], ''), 'reading': readings.get(account['id']),
        'previous_on': (before.get(account['id']) or {'read_on': None})['read_on'], 'model': models.get(account['id']),
        'open': [] if account['id'] in models else _open_lines(entries.get(account['id'], [])), 'paid': paid[account['id']],
    } for account in accounts]
    _number(homeowners)
    return homeowners


def _category_label(homeowner):
    return 'TYPE TO CHECK' if homeowner['type_check'] else homeowner['category'].upper()


def _open_lines(entries):
    """What a homeowner without a bill this month still owes, worded as on a statement."""
    aging = ledger.fifo_open_charges(entries)
    owed = defaultdict(int)
    for charge in aging.open_charges:
        owed[statements.prior_line(charge)] += charge.open_cents
    lines = list(owed.items())
    return lines + [('Advance payment (credit)', -aging.credit_cents)] if aging.credit_cents else lines


def _number(homeowners):
    """The office's running number: the digits of the account number while they are unique, else the next free one."""
    used = set()
    for homeowner in homeowners:
        digits = re.search(r'(\d+)$', homeowner['account_no'])
        number = int(digits[1]) if digits else 0
        homeowner['serial'] = number if 0 < number < 100000 and number not in used else 0
        used.add(homeowner['serial'])
    following = max(used, default=0)
    for homeowner in homeowners:
        if not homeowner['serial']:
            following += 1
            homeowner['serial'] = following


# --- the meter reading sheet ----------------------------------------------------------------------

def _reading_sheet(layout, homeowners, period):
    rows = [[] for _ in range(layout.first_row - 1)]
    _put(rows[layout.first_row - 3], layout.name, Cell(f'PHASE {layout.phase}  {statements.month_label(period).upper()}', 'title'))
    consumption = layout.previous_on + 1
    heads = {layout.name: 'NAME', layout.address: 'ADDRESS', layout.type: 'CATEGORY', layout.status_code: 'STATUS',
             layout.meter_no: 'METER NO', layout.new_meter_no: 'NEW METER NO', layout.present: 'PRESENT READING', layout.present_on: 'DATE',
             layout.previous: 'PREVIOUS READING', layout.previous_on: 'DATE', consumption: 'CONSUMPTION'}
    for column, words in heads.items():
        if column:
            _put(rows[layout.first_row - 2], column, Cell(words, 'table_head'))
    for homeowner in homeowners:
        number = len(rows) + 1
        homeowner['sheet_row'] = number
        reading = homeowner['reading']
        row = []
        _put(row, layout.serial, homeowner['serial'])
        _put(row, layout.name, homeowner['name'])
        _put(row, layout.address, homeowner['address'])
        # A question mark, never R or COMM: the office must not read a guess as a fact.
        _put(row, layout.type, '?' if homeowner['type_check'] else TYPE_CODES[homeowner['category']])
        _put(row, layout.meter_no, homeowner['meter_no'])
        if layout.status_code and homeowner['status'] == 'disconnected':
            _put(row, layout.status_code, 'TD')
        if reading:
            present, previous = Cell(_quantity(reading['present'])), Cell(_quantity(reading['previous']))
            _put(row, layout.present, present)
            _put(row, layout.present_on, _day(reading['read_on']))
            _put(row, layout.previous, previous)
            _put(row, layout.previous_on, _day(homeowner['previous_on']))
            _put(row, consumption, Cell(
                _plain(billing.reading_usage(reading)), '',
                f'{column_letter(layout.present - 1)}{number}-{column_letter(layout.previous - 1)}{number}{_old_meter_term(reading)}'))
        rows.append(row)
    widths = [12] * max(consumption, layout.type)
    for column, words in heads.items():  # a date in a narrower column shows as ########
        if column:
            widths[column - 1] = max(DATE_WIDTH if words == 'DATE' else 12, len(words) + 4)
    for column, width in ((layout.serial, 6), (layout.name, 34), (layout.address, 32), (layout.meter_no, 14)):
        widths[column - 1] = width
    return Sheet(layout.meter_sheet, rows, tuple(widths), frozen_rows=layout.first_row - 1, landscape=True)


# --- the statement sheet --------------------------------------------------------------------------

def _statement_sheet(layout, homeowners, period):
    base = layout.name_columns[0]
    sheet_head = []
    issue_day = next((h['model']['bill']['issued_on'] for h in homeowners if h['model'] and h['model']['bill']['issued_on']), '')
    _put(sheet_head, 1, 'DATE ISSUED')
    # Written as words: the importer recognises the sheet's month from them.
    _put(sheet_head, 6, _office_day(issue_day) or statements.month_label(period).upper())
    rows = [sheet_head, []]
    for homeowner in homeowners:
        rows += _statement_block(layout, homeowner, period, base, len(rows) + 1)
    widths = [DATE_WIDTH] * (base + NOTE_OFFSET)
    widths[base - 1], widths[base], widths[base + 4], widths[-1] = 18, 34, 30, 48
    return Sheet(layout.soa_sheets[0], rows, tuple(widths))


def _statement_block(layout, homeowner, period, base, first_row):
    """The rows of one homeowner's statement, as printed by the office: details and readings on the left, charges on
    the right, payments beside it. `first_row` is the sheet row the block starts on (its formulas name cells)."""
    model, reading = homeowner['model'], homeowner['reading']
    rows = [[] for _ in range(METER_LINES)]

    def put(line, offset, value):
        while len(rows) <= line:
            rows.append([])
        _put(rows[line], base + offset, value)

    def at(line, offset):
        return f'{column_letter(base + offset - 1)}{first_row + line}'

    start, end = statements.add_months(period, -1), period
    for line, label, value in ((0, 'NAME        : ', homeowner['name']), (1, 'ADDRESS   :', homeowner['address']),
                               (2, 'METER NO.:', homeowner['meter_no'])):
        put(line, 0, label)
        put(line, 1, value)
    put(0, 5, 'DATE ISSUED:')
    put(0, 6, _day(model['bill']['issued_on']) if model else '')
    put(0, 9, _category_label(homeowner))
    put(1, 5, 'DUE DATE     :')
    put(1, 6, _day(model['bill']['due_on']) if model else '')
    put(2, 6, Cell(f'BILLING FOR THE MONTH OF {statements.month_label(period).upper()}', 'red'))
    for line, offset, words in ((4, 1, 'PERIOD COVERED'), (5, 0, 'FROM'), (5, 2, 'TO')):
        put(line, offset, words)
    put(6, 0, statements.month_label(start))
    put(6, 2, statements.month_label(end))
    if reading:
        sheet = f"'{layout.meter_sheet}'!"
        for line, label, column, key in ((8, 'PRESENT READING ', layout.present, 'present'), (9, 'PREVIOUS READING ', layout.previous, 'previous')):
            put(line, 0, label)
            put(line, 3, Cell(_quantity(reading[key]), '', f"{sheet}{column_letter(column - 1)}{homeowner['sheet_row']}"))
            put(line, 4, 'cu m')
        put(10, 0, 'CONSUMPTION ')
        put(10, 3, Cell(_plain(billing.reading_usage(reading)), '', f'{at(8, 3)}-{at(9, 3)}{_old_meter_term(reading)}'))
        put(10, 4, 'cu m')

    line = 4
    amounts = []   # the cells the total adds up
    if model:
        line, amounts = _charges(put, at, model, reading, line)
    for label, cents in (model['prior_items'] if model else homeowner['open']):
        style = 'dues' if statements.is_dues_line(label) else ''
        put(line, 5, Cell(label, style))
        put(line, 9, Cell(_pesos(cents), f'{style}_money' if style else 'money'))
        amounts.append(at(line, 9))
        line += 1
    owed = model['amount_due_cents'] if model else sum(cents for _, cents in homeowner['open'])
    put(line, 5, Cell('TOTAL AMOUNT DUE', 'total'))
    put(line, 9, Cell(_pesos(owed), 'total_money', '+'.join(amounts) or '0'))

    notes = ['TEMPORARY DISCONNECTED'] if homeowner['status'] == 'disconnected' else []
    if homeowner['former_owner']:
        notes.append(f"FORMER: {homeowner['former_owner']}")
    notes += [f"PAID {_office_day(p['paid_on'])} {p['receipt_type']} # {p['receipt_no']}  {_pesos(p['amount_cents']):,.2f}" for p in homeowner['paid']]
    for number, note in enumerate(notes):
        put(number, NOTE_OFFSET, note)
    return rows + [[] for _ in range(BLOCK_GAP)]


def _flat_quantity(usage, bounds, flat_lines):
    """The m³ a flat line stands for, so the workbook's "Total cu m" adds up to the use. A bill with one flat line (a
    minimum for 0 to 10 m³, or a 6–10 m³ minimum of a version saved before 2026-12-15) counts from 0 m³; with two
    (0–5 and 6–10 m³ both charged) each counts the m³ inside its own bracket."""
    top = usage if not bounds or not bounds[2] else min(usage, Decimal(bounds[2]))
    if flat_lines == 1 or not bounds or bounds[1] == '0':
        return top
    return max(Decimal(0), top - (Decimal(bounds[1]) - 1))


def _charges(put, at, model, reading, line):
    """This month's own charges; returns the next free line and the amount cells."""
    detail, bill = model['detail'], model['bill']
    put(line, 5, 'Water Bill Bracketing')
    line += 1
    first = line
    flat_lines = sum(charge['rate_cents'] is None for charge in detail['lines'])
    for charge in detail['lines']:
        bounds = BRACKET_WORDS.search(charge['label'])
        put(line, 5, f"{bounds[1]} CUM - {bounds[2]} CUM" if bounds and bounds[2] else f"{bounds[1]} CUM UP" if bounds else charge['label'])
        quantity = charge['qty'] or _flat_quantity(Decimal(detail['usage']), bounds, flat_lines)
        put(line, 6, Cell(_quantity(quantity)))
        put(line, 7, 'cu.m.     x ')
        amount = _pesos(charge['amount_cents'])
        if charge['rate_cents'] is None:
            put(line, 9, amount)
        else:
            put(line, 8, _pesos(charge['rate_cents']))
            put(line, 9, Cell(amount, 'money', f'{at(line, 6)}*{at(line, 8)}'))
        line += 1
    put(line, 5, 'Total cu m')
    put(line, 6, Cell(_quantity(detail['usage']), 'head', f'SUM({at(first, 6)}:{at(line - 1, 6)})'))
    put(line, 7, 'Total water')
    put(line, 9, Cell(_pesos(bill['water_cents']), 'money', f'SUM({at(first, 9)}:{at(line - 1, 9)})'))
    amounts = [at(line, 9)]
    line += 1
    rest = []
    loss = detail.get('system_loss')
    if loss:
        rest.append(('System Loss', f"{loss['m3']} cu.m. x {_pesos(loss['rate_cents'])}", loss['amount_cents'], ''))
    if detail['dues_months']:
        rest.append(('Monthly Dues -', statements.month_label(bill['period']), bill['dues_cents'], 'dues'))
    rest += [(statements.other_line_label(other), '', other['amount_cents'], '') for other in detail.get('other_lines', [])]
    for label, words, cents, style in rest:
        put(line, 5, Cell(label, style))
        put(line, 6, Cell(words, style))
        put(line, 9, Cell(_pesos(cents), f'{style}_money' if style else 'money'))
        amounts.append(at(line, 9))
        line += 1
    return line, amounts


# --- the other sheets -------------------------------------------------------------------------------

def _comparison_sheet(c, homeowners, period):
    months = [statements.add_months(period, -back) for back in range(COMPARED_MONTHS)]
    ids = [homeowner['id'] for homeowner in homeowners]
    marks = ', '.join('?' for _ in ids)
    found = {(r['account_id'], r['period']): r for r in c.all(
        f'SELECT account_id, period, previous, present, old_meter_used FROM readings r '
        f'WHERE r.period >= ? AND r.period <= ? AND {billing.READ} '
        f'AND r.account_id IN ({marks})', (months[-1], months[0], *ids))}
    heads = ['NO', 'NAME', 'ADDRESS']
    for month in months:
        heads += [f'{statements.short_month(month).upper()} PRESENT', 'PREVIOUS', 'CONSUMPTION']
    rows = [[Cell('3 MONTHS COMPARISON', 'title')], [Cell(words, 'table_head') for words in heads]]
    for homeowner in homeowners:
        row = [homeowner['serial'], homeowner['name'], homeowner['address']]
        for month in months:
            reading = found.get((homeowner['id'], month))
            row += ([Cell(_quantity(reading['present'])), Cell(_quantity(reading['previous'])),
                     Cell(_plain(billing.reading_usage(reading)))] if reading else ['', '', ''])
        rows.append(row)
    return Sheet('3 MONTHS COMPARISON', rows, (6, 34, 32) + (20, 14, 16) * COMPARED_MONTHS, frozen_rows=2, landscape=True)


def _subscriber_sheet(phase, homeowners):
    rows = [[Cell(f"{phase['name'].upper()} LIST OF WATER SUBSCRIBERS", 'title')],
            [Cell(words, 'table_head') for words in ('NO', 'ACCOUNT NO', 'NAME', 'ADDRESS', 'CATEGORY', 'METER NO', 'STATUS', 'WATER SOURCE')]]
    rows += [[h['serial'], h['account_no'], h['name'], h['address'], _category_label(h), h['meter_no'], h['status'].upper(), h['water_source']]
             for h in homeowners]
    return Sheet('LIST OF WATER SUBSCRIBERS', rows, (6, 13, 34, 32, 14, 14, 14, 16), frozen_rows=2, landscape=True)


def _payment_sheet(c, phase, period):
    rows = [[Cell(f'PAYMENTS RECEIVED {statements.month_label(period).upper()}', 'title')],
            [Cell(words, 'table_head') for words in ('DATE', 'RECEIPT', 'NUMBER', 'ACCOUNT NO', 'NAME', 'AMOUNT', 'PAID BY', 'STATUS')]]
    payments = c.all(
        'SELECT p.paid_on, p.receipt_type, p.receipt_no, p.amount_cents, p.method, p.status, a.account_no, a.name FROM payments p '
        'JOIN accounts a ON a.id = p.account_id WHERE a.phase_id = ? AND a.is_hidden = 0 AND p.paid_on >= ? AND p.paid_on < ? ORDER BY p.paid_on, p.receipt_no',
        (phase['id'], f'{period}-01', f'{statements.add_months(period, 1)}-01'))
    rows += [[_day(p['paid_on']), p['receipt_type'], p['receipt_no'], p['account_no'], p['name'], _pesos(p['amount_cents']),
              p['method'].upper(), '' if p['status'] == 'posted' else 'VOIDED'] for p in payments]
    total = sum(p['amount_cents'] for p in payments if p['status'] == 'posted')
    rows.append(['', '', '', '', Cell('TOTAL (without voided)', 'total'),
                 Cell(_pesos(total), 'total_money', f'SUMIF(H3:H{len(rows)},"",F3:F{len(rows)})' if payments else '')])
    return Sheet('PAYMENTS', rows, (16, 10, 12, 13, 34, 14, 12, 12), frozen_rows=2, landscape=True)


# --- cells ----------------------------------------------------------------------------------------

def _put(row, column, value):
    """Set the 1-based column of a row that grows as needed."""
    row.extend([None] * (column - len(row)))
    row[column - 1] = value


def _quantity(value):
    return _plain(Decimal(value))


def _old_meter_term(reading):
    """'+22' added to a consumption formula in the month a meter was replaced: the office's own sheets add the old meter's
    last m³ by hand the same way. '' in any other month."""
    used = billing.old_meter_usage(reading)
    return f'+{_plain(used)}' if used else ''


def _plain(number):
    """A whole reading as a whole number (Excel shows 120, not 120.00); anything else keeps its decimals as typed.
    Put it on the sheet inside a Cell: a bare Decimal is taken for money."""
    return int(number) if number == number.to_integral_value() else number


def _pesos(cents):
    return statements.money_decimal(cents)


def _day(iso_day):
    return date.fromisoformat(iso_day) if iso_day else ''


def _office_day(iso_day):
    return statements.long_date(iso_day).upper()
