"""Totals per phase: the office's two yearly sheets ("Total consumption per phase" and "Total amount to collect by
phase") with every homeowner behind each total, so a person can check any figure against the workbooks.

The amount to collect is the water charge only (no dues, system loss, penalties or old balances), as on the office's
sheet. Once a draft or an issued bill exists it is that bill's own amount; before that it is worked out from the reading
with the month's water rates, the same way a draft would be (`cycle.make_drafts` bills the reading of every homeowner
who is not closed and whose type is certain).
"""
import json
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

from .. import UserError, billing, db, statements, ui, xlsx
from ..http import NotFound, Response, route
from .accounts import load_phases
from .cycle import plan_for
from .reports import REPORT_ROLES, REPORTS_CRUMB

PAGE = '/reports/phase-totals'
EXCEL_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
# The office reads the meters on the 11th, so a billing month covers the 12th of the month before to the 11th
# (their sheets: "OCT. 12 - NOV. 11, 2026" is November).
READING_DAY = 11
SOURCES = {'issued': 'Issued bill', 'draft': 'Draft bill', 'worked out': 'Worked out, no bill yet'}
STATUS_WORDS = {'disconnected': 'Disconnected', 'closed': 'Closed'}
# The office's own letters (the CATEGORY column of their sheets), which keep the table narrow.
TYPE_LETTERS = {'residential': 'R', 'commercial': 'C'}
_ROWS_SQL = (
    'SELECT r.period, r.previous, r.present, a.phase_id, a.category, a.status, a.type_check, '
    'b.status AS bill_status, b.water_cents{extra} '
    'FROM readings r JOIN accounts a ON a.id = r.account_id '
    "LEFT JOIN bills b ON b.account_id = r.account_id AND b.period = r.period AND b.status <> 'cancelled' "
    '{joins}'
    # An archived homeowner left (disconnected, moved, no tenant): the office no longer counts its m³ or amount
    # (office, 2026-12-05: the totals came out larger than Excel by exactly those rows).
    f"WHERE {billing.READ} AND a.archived_status = '' "
)


def water_amount(row, plan):
    """(centavos or None, where the amount comes from or why there is none) for one reading of `_ROWS_SQL`."""
    if row['bill_status'] in ('issued', 'draft'):
        return row['water_cents'], row['bill_status']
    if row['status'] == 'closed':
        return None, 'Closed: no bill'
    if row['type_check']:
        return None, 'Type to check first: no bill yet'
    if plan is None:
        return None, 'No water rate for this month'
    try:
        return billing.calculate(row['previous'], row['present'], billing.plan_config(plan), row['category']).water_cents, 'worked out'
    except UserError:
        return None, 'Present reading lower than the previous one'


def period_covered(period, *, with_year=True):
    """'2026-11' -> 'Oct 12 – Nov 11, 2026'; the year is written twice when the months are in different years.
    The year sheet leaves the years out: its rows already say the month and year."""
    end = statements.day_in(period, READING_DAY)
    start = (statements.day_in(period, 1) - timedelta(days=1)).replace(day=READING_DAY + 1)
    if not with_year:
        return f'{start:%b} {start.day} – {end:%b} {end.day}'
    first = f'{start:%b} {start.day}' + (f', {start.year}' if start.year != end.year else '')
    return f'{first} – {end:%b} {end.day}, {end.year}'


def month_plan(c, period):
    try:
        return plan_for(c, period)
    except UserError:
        return None


def _maynilad_figures(c, periods):
    """Saved Maynilad bill figures per billing month (Admin > Maynilad bill), in one query."""
    rows = c.all('SELECT key, value FROM settings WHERE key >= ? AND key <= ?',
                 (billing.bulk_key(periods[0]), billing.bulk_key(periods[-1])))
    return {row['key'][len(billing.BULK_KEY_PREFIX):]: json.loads(row['value']) for row in rows}


def _usage(row):
    return Decimal(row['present']) - Decimal(row['previous'])


# --- the year ---------------------------------------------------------------------------------------------

@route('GET', PAGE, roles=REPORT_ROLES)
def phase_totals(req):
    with db.connect() as c:
        current_year = billing.current_period(c)[:4]
        years = sorted({row['y'] for row in c.all('SELECT DISTINCT substr(period, 1, 4) AS y FROM readings')} | {current_year},
                       reverse=True)
        year = req.query.get('year') or current_year
        if year not in years:
            raise NotFound('There are no readings for that year.')
        periods = [f'{year}-{month:02d}' for month in range(1, 13)]
        rows = c.all(_ROWS_SQL.format(extra='', joins='') + 'AND r.period >= ? AND r.period <= ?', (periods[0], periods[-1]))
        plans = {period: month_plan(c, period) for period in {row['period'] for row in rows}}
        maynilad = _maynilad_figures(c, periods)
        phases = load_phases(c, water=True)
    cells = defaultdict(lambda: {'m3': Decimal(0), 'cents': 0, 'readings': 0, 'without': 0})
    for row in rows:
        cell = cells[(row['period'], row['phase_id'])]
        cell['readings'] += 1
        cell['m3'] += _usage(row)
        cents, _ = water_amount(row, plans[row['period']])
        if cents is None:
            cell['without'] += 1
        else:
            cell['cents'] += cents
    without = sum(cell['without'] for cell in cells.values())
    form = ui.join([
        ui.raw(f'<form class="form filters" method="get" action="{PAGE}">'),
        ui.select('Year', 'year', years, value=year),
        ui.raw('<div class="form-actions"><button class="btn btn-primary" type="submit">Show</button></div></form>'),
    ])
    body = ui.join([
        ui.heading('Totals per phase', f'{year}. Press a figure to see every homeowner behind it.',
                   actions=ui.button_link(PAGE + '/compare', 'Compare with an Excel workbook', kind='secondary'),
                   crumbs=[REPORTS_CRUMB, 'Totals per phase']),
        form,
        ui.section('Total consumption per phase', _year_table(phases, periods, cells, maynilad, year, 'm3'),
                   lead='Cubic metres from the meter readings. Losses: the Maynilad mother meter less the HOA total.'),
        ui.section('Total amount to collect per phase', _year_table(phases, periods, cells, maynilad, year, 'cents'),
                   lead='In pesos. The water charge only: no dues, system loss, penalties or old balances. A month without bills '
                        'yet is worked out from its readings with that month’s water rates, the way its draft bills will be. '
                        'Variance: the Maynilad bill less the HOA total.'),
        ui.notice(f'{without:,} readings of {year} have no amount yet (type to check first, closed, or a present '
                  'reading lower than the previous one). They count in the cubic metres; open a phase to see who.', 'warn')
        if without else '',
    ])
    return req.page('Totals per phase', body, active='reports')


def _year_table(phases, periods, cells, maynilad, year, measure):
    in_m3 = measure == 'm3'
    rows = []
    # Months the system holds nothing for (before it was used) would only be rows of dashes.
    for period in (period for period in periods if period in maynilad or any((period, phase['id']) in cells for phase in phases)):
        found = [cells[(period, phase['id'])] if (period, phase['id']) in cells else None for phase in phases]
        row = [ui.raw(f'{ui.esc(statements.short_month(period))}<span class="grid-sub">{ui.esc(period_covered(period, with_year=False))}</span>')]
        for phase, cell in zip(phases, found):
            row.append(_cell_link(cell, period, phase, year, in_m3) if cell else '—')
        hoa = [cell for cell in found if cell]
        hoa_total = sum((cell[measure] for cell in hoa), Decimal(0) if in_m3 else 0)
        figures = maynilad.get(period)
        bulk = (Decimal(str(figures['maynilad_m3'])) if in_m3 else int(figures['maynilad_bill_cents'])) if figures else None
        row.append(_shown(hoa_total, in_m3) if hoa else '—')
        row.append(_shown(bulk, in_m3) if bulk is not None else '—')
        row.append(_shown(bulk - hoa_total, in_m3) if bulk is not None and hoa else '—')
        rows.append(row)
    headers = ['Billing month', *[f"Ph {phase['code']}" for phase in phases], 'HOA total', 'Maynilad',
               'Losses' if in_m3 else 'Variance / losses']
    table = ui.table(headers, rows, numeric_cols=range(1, len(headers)), fixed_order=True,
                     empty=f'No readings and no Maynilad bill for {year} yet.')
    return ui.join([ui.raw('<div class="dense-table">'), table, ui.raw('</div>')])


def _shown(value, in_m3):
    return f'{value:,}' if in_m3 else _pesos(value)


def _pesos(cents):
    """Pesos without the sign, and centavos only when there are any: thirteen columns of '₱1,022,645.00' do not fit a
    laptop screen, and the office's own sheet reads the same figures."""
    whole, centavos = divmod(abs(cents), 100)
    return ('-' if cents < 0 else '') + f'{whole:,}' + (f'.{centavos:02d}' if centavos else '')


def _cell_link(cell, period, phase, year, in_m3):
    href = f'{PAGE}/detail?' + urlencode({'period': period, 'phase': phase['id'], 'year': year})
    text = ui.esc(_shown(cell['m3'] if in_m3 else cell['cents'], in_m3))
    note = '' if in_m3 or not cell['without'] else f'<span class="grid-sub">{cell["without"]:,} left out</span>'
    return ui.raw(f'<a href="{ui.esc(href)}">{text}</a>{note}')


# --- one phase, one month -----------------------------------------------------------------------------------

@route('GET', PAGE + '/detail', roles=REPORT_ROLES)
def phase_month(req):
    period, phase, lines, plan = _month_lines(req)
    month = statements.month_label(period)
    year = req.query.get('year', period[:4])
    total_m3 = sum((line['used'] for line in lines), Decimal(0))
    total_cents = sum(line['cents'] for line in lines if line['cents'] is not None)
    without = sum(1 for line in lines if line['cents'] is None)
    table_rows = []
    for line in lines:
        table_rows.append([line['account_no'], line['name'], TYPE_LETTERS[line['category']], line['previous'], line['present'],
                           f"{line['used']:,}", _worked_out(line['lines']),
                           ui.money(line['cents']) if line['cents'] is not None else '—', _trace_cell(line)])
    foot = ['Total', f'{len(lines):,} homeowners', '', '', '', f'{total_m3:,}', '', ui.money(total_cents),
            f'{without:,} without an amount' if without else ''] if lines else None
    download = ui.button_link(f'{PAGE}/detail.xlsx?' + urlencode({'period': period, 'phase': phase['id']}), 'Download Excel',
                              kind='secondary')
    body = ui.join([
        ui.heading(f"{phase['name']}, {month}", f'{period_covered(period)}. Every reading of the month, with the water amount, how it '
                   'is worked out and where each figure comes from. Lay it beside the office workbook to compare.',
                   actions=download,
                   crumbs=[REPORTS_CRUMB, ('Totals per phase', f'{PAGE}?' + urlencode({'year': year})), f"{phase['name']}, {month}"]),
        ui.facts([('Homeowners with a reading', f'{len(lines):,}'), ('Total consumption', f'{total_m3:,} m³'),
                  ('Total amount to collect (water)', ui.money(total_cents)),
                  ('Readings without an amount', f'{without:,}'),
                  ('Rates of the month (every row unless the row names others)', _rates_words(plan) if plan else 'None saved')]),
        ui.raw('<div class="dense-table">'),
        ui.table(['Account no.', 'Homeowner', 'Type', 'Previous', 'Present', 'Used (m³)', 'How it is worked out', 'Amount',
                  'Where the figures come from'],
                 table_rows, empty='No readings for this phase in this month.', numeric_cols=(3, 4, 5, 7), foot=foot),
        ui.raw('</div>'),
        _rates_section(plan, month),
    ])
    return req.page(f"{phase['name']}, {month}", body, active='reports')


@route('GET', PAGE + '/detail.xlsx', roles=REPORT_ROLES)
def phase_month_download(req):
    period, phase, lines, plan = _month_lines(req)
    headers = ['Account no.', 'Homeowner', 'Type', 'Previous reading', 'Read on (previous)', 'Present reading', 'Read on (present)',
               'Used (m3)', 'Water amount', 'How it is worked out', 'Amount from', 'Statement no.', 'Rates used',
               'Readings from', 'Type confirmed']
    rows = [[xlsx.Cell(text, 'head') for text in headers]]
    for line in lines:
        rows.append([line['account_no'], line['name'], line['category'].title(), xlsx.Cell(Decimal(line['previous'])),
                     line['previous_on'], xlsx.Cell(Decimal(line['present'])), line['present_on'], xlsx.Cell(line['used']),
                     xlsx.Cell(Decimal(line['cents']) / 100, 'money') if line['cents'] is not None else None,
                     ' + '.join(_step_text(step) for step in line['lines']), line['amount_from'],
                     line['statement_no'], line['rates'], line['reading_from'], line['type_note']])
    total_cents = sum(line['cents'] for line in lines if line['cents'] is not None)
    rows.append([xlsx.Cell('Total', 'total'), xlsx.Cell(f'{len(lines):,} homeowners', 'total'), '', '', '', '', '',
                 xlsx.Cell(sum((line['used'] for line in lines), Decimal(0)), 'total'), xlsx.Cell(Decimal(total_cents) / 100, 'total_money')])
    sheet = xlsx.Sheet(f"{phase['code']} {period}", rows, widths=(12, 30, 12, 10, 18, 10, 18, 9, 13, 60, 22, 18, 40, 50, 30),
                       frozen_rows=1, landscape=True)
    return Response.download(xlsx.workbook([sheet]), EXCEL_TYPE, f"water-{phase['code']}-{period}.xlsx")


def _month_lines(req):
    """(period, phase, lines, the month's rate plan) for the page and its Excel download, so both always say the same."""
    period = req.query.get('period', '')
    if not billing.PERIOD_PATTERN.fullmatch(period):
        raise NotFound('That billing month is not valid.')
    with db.connect() as c:
        phase = c.one('SELECT id, code, name FROM phases WHERE id = ?', (req.query.get('phase', ''),))
        if phase is None:
            raise NotFound('That phase was not found.')
        lines, plan = month_lines(c, period, phase)
    return period, phase, lines, plan


def month_lines(c, period, phase):
    """(one dict per reading of the phase-month, the month's rate plan): every figure the system holds for the month and
    where each comes from. Also what Reports > Compare with an Excel workbook holds the workbook against."""
    rows = c.all(_ROWS_SQL.format(extra=_TRACE_COLUMNS, joins=_TRACE_JOINS) + 'AND r.period = ? AND a.phase_id = ? '
                 'ORDER BY a.account_no, a.id', (period, phase['id']))
    plan = month_plan(c, period)
    imported = _imported_rows(c, period, phase['code'])
    previous_on = _previous_read_on(c, period, phase['id'])
    plan_lines, lines = {}, []
    for row in rows:
        cents, source = water_amount(row, plan)
        used = _usage(row)
        if row['detail']:
            steps = json.loads(row['detail'])['lines']
        elif source == 'worked out':
            key = (row['category'], used)
            if key not in plan_lines:
                calc = billing.calculate(row['previous'], row['present'], billing.plan_config(plan), row['category'])
                plan_lines[key] = [step.to_dict() for step in calc.lines]
            steps = plan_lines[key]
        else:
            steps = []
        if row['bill_status'] in ('issued', 'draft'):
            rates, rates_id = row['bill_rates'] or 'Rates saved with the bill', row['bill_rate_plan_id']
        elif plan is not None and source == 'worked out':
            rates, rates_id = _rates_words(plan), plan['id']
        else:
            rates, rates_id = '', None
        lines.append({
            'account_no': row['account_no'], 'name': row['name'], 'category': row['category'],
            'previous': row['previous'], 'present': row['present'], 'used': used, 'cents': cents, 'lines': steps,
            'amount_from': _amount_from(SOURCES.get(source, source), STATUS_WORDS.get(row['status'], '')),
            'statement_no': row['statement_no'] if row['bill_status'] == 'issued' else '',
            'rates': rates, 'is_month_rates': plan is not None and rates_id == plan['id'],
            'present_on': statements.long_date(row['read_on']) if row['read_on'] else '',
            'previous_on': previous_on.get(row['account_id'], ''),
            'reading_from': _reading_from(row, imported.get(row['account_id'])),
            'type_note': f"To check: {row['type_check']}" if row['type_check'] else 'Yes',
            'is_bill': row['bill_status'] in ('issued', 'draft'),
        })
    return lines, plan


_TRACE_COLUMNS = (', b.detail, b.statement_no, a.account_no, a.name, r.account_id, r.read_on, r.flag, r.entered_at, '
                  'u.display_name AS entered_by_name, rp.label AS bill_rates, b.rate_plan_id AS bill_rate_plan_id')


def _amount_from(source, status):
    """"Issued bill", or "Issued bill (homeowner disconnected)": the status only when the source does not already say it."""
    if not status or source.startswith(status):
        return source
    return f'{source} (homeowner {status.lower()})'


def _rates_words(plan):
    return f"{plan['label']}, from {statements.long_date(plan['effective_from'])}"
_TRACE_JOINS = ('LEFT JOIN users u ON u.id = r.entered_by LEFT JOIN rate_plans rp ON rp.id = b.rate_plan_id ')


def _imported_rows(c, period, phase_code):
    """{account id: (workbook file, row of its readings sheet)} for the month's applied imports of this phase, one query."""
    found = {}
    for row in c.all('SELECT ir.account_id, ir.sheet_row, ib.filename FROM import_rows ir JOIN import_batches ib ON ib.id = ir.batch_id '
                     "WHERE ib.period = ? AND ib.phase = ? AND ib.status = 'applied' AND ir.account_id IS NOT NULL "
                     'ORDER BY ib.applied_at', (period, phase_code)):
        found[row['account_id']] = (row['filename'], row['sheet_row'])
    return found


def _previous_read_on(c, period, phase_id):
    """{account id: date of last month's reading}: the previous reading of this month is last month's present one."""
    rows = c.all('SELECT r.account_id, r.read_on FROM readings r JOIN accounts a ON a.id = r.account_id '
                 f'WHERE r.period = ? AND a.phase_id = ? AND {billing.READ}', (statements.add_months(period, -1), phase_id))
    return {row['account_id']: statements.long_date(row['read_on']) for row in rows if row['read_on']}


def _reading_from(row, imported):
    if imported:
        filename, sheet_row = imported
        return f'Excel workbook "{filename}", readings sheet row {sheet_row}'
    who = row['entered_by_name'] or 'someone'
    when = db.office_minute(row['entered_at']) if row['entered_at'] else ''
    words = f'Entered by {who}' + (f', {when}' if when else '')
    return words + (f" ({row['flag']})" if row['flag'] else '')


def _trace_cell(line):
    parts = [f"Amount: {line['amount_from']}", f"Readings: {line['reading_from']}"]
    if line['rates'] and not line['is_month_rates']:  # the month's own rates are named once above the table
        parts.append(f"Rates: {line['rates']}")
    if line['statement_no']:
        parts.append(f"Statement {line['statement_no']}")
    return ui.raw(''.join(f'<span class="trace-step">{ui.esc(part)}</span>' for part in parts))


def _step_text(step):
    amount = _pesos(step['amount_cents'])
    if step['qty'] is None:
        return f"{step['label']}: {amount}"
    return f"{step['label']}: {step['qty']} x {_pesos(step['rate_cents'])} = {amount}"


def _worked_out(lines):
    """One bracket per line, the way the office writes it: '11–20 m³: 10 × ₱70 = ₱700'."""
    parts = []
    for line in lines:
        amount = '₱' + _pesos(line['amount_cents'])
        if line['qty'] is None:
            parts.append(f"{line['label']}: {amount}")
        else:
            parts.append(f"{line['label']}: {line['qty']} × ₱{_pesos(line['rate_cents'])} = {amount}")
    return ui.raw(''.join(f'<span class="bill-step">{ui.esc(part)}</span>' for part in parts)) if parts else '—'


def _rates_section(plan, month):
    if plan is None:
        return ui.notice(f'No water rate is in effect for {month}. Ask the administrator to add one.', 'warn')
    config = billing.plan_config(plan)
    labels = [f'{label} (minimum)' for label in billing.MINIMUM_LABELS] + list(billing.STEP_LABELS)
    columns = {category: [ui.money(cents) for cents in (*minimums, *steps)]
               for category, (minimums, steps) in ((category, billing.plan_rates(config, category)) for category in billing.CATEGORIES)}
    rows = [[label, columns['residential'][index] + ('' if index < 2 else ' per m³'),
             columns['commercial'][index] + ('' if index < 2 else ' per m³')] for index, label in enumerate(labels)]
    return ui.section(f'Water rates for {month}', ui.table(['Cubic metres', 'Residential', 'Commercial'], rows, fixed_order=True),
                      lead=f"{plan['label']}, from {statements.long_date(plan['effective_from'])}. Bills already made keep the rates they were made with.")
