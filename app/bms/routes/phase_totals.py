"""Totals per phase: the office's two yearly sheets ("Total consumption per phase" and "Total amount to collect by
phase") with every homeowner behind each total, so a person can check any figure against the workbooks. The office's own
sheets can be brought in (year_sheets.py): they fill the months the system has no readings for, and every figure that is
not the same is circled in red.

The amount to collect is the water charge only (no dues, system loss, penalties or old balances), as on the office's
sheet. Once a draft or an issued bill exists it is that bill's own amount; before that it is worked out from the reading
with the month's water rates, the same way a draft would be (`cycle.make_drafts` bills the reading of every homeowner
who is not closed and whose type is certain).
"""
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

from .. import UserError, billing, db, statements, ui, xlsx, year_sheets
from ..http import MAX_BODY_UPLOAD, NotFound, Redirect, Response, route
from .accounts import load_phases
from .cycle import plan_for
from .importer import workbook_problem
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
    'SELECT r.period, r.previous, r.present, r.old_meter_used, a.phase_id, a.category, a.status, a.type_check, '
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
        return billing.calculate_reading(row, billing.plan_config(plan), row['category']).water_cents, 'worked out'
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
    return billing.reading_usage(row)


# --- one month: the homeowners' side of the system loss --------------------------------------------------------

@dataclass(frozen=True)
class MonthUse:
    """What the homeowners of every water phase used (m³) and are charged for water (centavos) in one billing month: the
    HOA side of the system loss, which is the Maynilad bill less these (Jorell, 2026-12-18). phases: [{'code', 'name', 'm3',
    'cents', 'readings', 'not_read', 'without'}]. `waiting` says, in words, why the totals are not final yet; empty = final."""
    phases: list
    m3: Decimal
    cents: int
    waiting: list


def month_use(c, period):
    """The month's totals per phase, worked out the same way as the yearly sheet (`year_sheet`): two grouped reads, never one
    query per homeowner. Not final while a homeowner on water is not read, or a reading has no water amount yet (type to check):
    the m³ or the pesos would be short, and the loss charged to every homeowner too high."""
    rows = c.all(_ROWS_SQL.format(extra='', joins='') + 'AND r.period = ?', (period,))
    plan = month_plan(c, period)
    phases = load_phases(c, water=True)
    # A homeowner added after the month's reading day (a new connection) was not there to be read that month.
    not_read = {row['phase_id']: row['n'] for row in c.all(
        f'SELECT a.phase_id, COUNT(*) AS n FROM accounts a WHERE {billing.ON_WATER} AND a.created_at < ? AND NOT EXISTS '
        f'(SELECT 1 FROM readings r WHERE r.account_id = a.id AND r.period = ? AND {billing.READ}) GROUP BY a.phase_id',
        ((statements.day_in(period, READING_DAY) + timedelta(days=1)).isoformat(), period))}
    cells = {phase['id']: {'code': phase['code'], 'name': phase['name'], 'm3': Decimal(0), 'cents': 0, 'readings': 0,
                           'not_read': not_read.get(phase['id'], 0), 'without': 0} for phase in phases}
    for row in rows:
        cell = cells.get(row['phase_id'])
        if cell is None:
            continue    # a phase with no HOA water
        cell['readings'] += 1
        cell['m3'] += _usage(row)
        cents, _ = water_amount(row, plan)
        if cents is not None:
            cell['cents'] += cents
        elif row['status'] != 'closed':     # a closed home is never billed: its water is lost water, not waiting
            cell['without'] += 1
    shown = [cell for cell in (cells[phase['id']] for phase in year_sheets.in_office_order(phases))
             if cell['readings'] or cell['not_read']]
    waiting = [f"{cell['name']}: {cell['not_read']:,} homeowner{'s' if cell['not_read'] != 1 else ''} not read yet"
               for cell in shown if cell['not_read']]
    waiting += [f"{cell['name']}: {cell['without']:,} reading{'s' if cell['without'] != 1 else ''} with no water amount yet (type to check)"
                for cell in shown if cell['without']]
    if not shown:
        waiting.append('No phase has readings for this month yet')
    return MonthUse(shown, sum((cell['m3'] for cell in shown), Decimal(0)), sum(cell['cents'] for cell in shown), waiting)


def worked_out_loss(figures, use):
    """(m³, centavos) of the system loss: the Maynilad bill less what the homeowners used and are charged. None while the
    homeowners' totals are not final or the Maynilad bill and its m³ are not typed yet."""
    figures = figures or {}
    if use.waiting or figures.get('maynilad_bill_cents') is None or figures.get('maynilad_m3') is None:
        return None
    return Decimal(figures['maynilad_m3']) - use.m3, int(figures['maynilad_bill_cents']) - use.cents


def saved_loss(figures):
    """(m³, centavos) of the system loss saved for the month, or None."""
    figures = figures or {}
    if figures.get('loss_m3') is None or figures.get('loss_cents') is None:
        return None
    return Decimal(figures['loss_m3']), int(figures['loss_cents'])


# --- the year ---------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class YearMonth:
    """One billing month of the year's two sheets. m3, cents: {column: year_sheets.Figure}; readings: {phase code: cell of
    the system, {'m3', 'cents', 'readings', 'without'}}; office: the workbook's figures and where they were read."""
    period: str
    m3: dict
    cents: dict
    readings: dict
    office: dict

    def figures(self, measure):
        return self.m3 if measure == 'm3' else self.cents


@dataclass(frozen=True)
class YearSheet:
    """Every figure of one year, so the page, the printout and the Excel file always agree."""
    year: str
    phases: list
    months: list        # YearMonth, only the months the system or the workbook has something for
    without: int        # readings with no amount yet

    def month(self, period):
        return next((month for month in self.months if month.period == period), None)

    def has_meters(self, measure):
        return any('meters' in month.figures(measure) for month in self.months)


@route('GET', PAGE, roles=REPORT_ROLES)
def phase_totals(req):
    with db.connect() as c:
        year, years = _year(req, c)
        sheet = year_sheet(c, year)
    is_big = req.is_big_view
    form = ui.join([
        ui.raw(f'<form class="form filters" method="get" action="{PAGE}">'),
        ui.select('Year', 'year', years, value=year), ui.big_view_field(is_big),
        ui.raw('<div class="form-actions"><button class="btn btn-primary" type="submit">Show</button></div></form>'),
    ])
    body = ui.join([
        ui.heading('Totals per phase', f'{year}. Press a figure to see every homeowner behind it.',
                   actions=ui.join([ui.big_view_link(PAGE, {'year': year}, is_big),
                                    '' if is_big else ui.button_link(PAGE + '/compare', 'Compare with an Excel workbook', kind='secondary')]),
                   crumbs=[REPORTS_CRUMB, 'Totals per phase']),
        form,
        _charts(sheet),
        ui.section('Total consumption per phase', ui.join([_sheet_buttons(year, 'm3'), _year_table(sheet, 'm3', is_big)]),
                   lead='Cubic metres from the meter readings. Losses: Maynilad less the HOA total. A figure in a red circle is not '
                        'the same in the office’s Excel sheet. A slanted figure comes from that sheet: the system has no readings '
                        'for it.'),
        ui.section('Total amount to collect per phase', ui.join([_sheet_buttons(year, 'cents'), _year_table(sheet, 'cents', is_big)]),
                   lead='In pesos. The water charge only: no dues, system loss, penalties or old balances. A month without bills '
                        'yet is worked out from its readings with that month’s water rates, the way its draft bills will be. '
                        'Variance: the Maynilad bill less the HOA total.'
                        + ('' if is_big else ' Centavos are left out here; Full screen, the printed sheet and the Excel file have them.')),
        _meter_section(sheet),
        ui.notice(f'{sheet.without:,} readings of {year} have no amount yet (type to check first, closed, or a present '
                  'reading lower than the previous one). They count in the cubic metres; open a phase to see who.', 'warn')
        if sheet.without else '',
        _clash_section(sheet),
        '' if is_big else _upload_section(req),
    ])
    return req.page('Totals per phase', body, active='reports', big_view=is_big)


@route('POST', PAGE + '/office-sheet', roles=REPORT_ROLES, max_body=MAX_BODY_UPLOAD)
def save_office_sheet(req, c):
    """The office's yearly sheets read into the report. The same file again changes nothing (year_sheets.save)."""
    upload = req.files.get('workbook')
    if upload is None or not upload.data:
        raise UserError('Choose the office’s yearly workbook first.')
    problem = workbook_problem(upload)
    if problem:
        raise UserError(problem)
    months, notes = year_sheets.read_workbook(upload.data, year_sheets.load(c))
    if not months:
        raise UserError('The yearly sheets in this workbook have no month filled in. ' + ' '.join(notes))
    changed = year_sheets.save(c, req.user, months, (upload.filename or 'no name')[:120])
    periods = sorted({month.period for month in months})
    words = (f'{len(periods)} months read from the Excel sheets, {statements.month_label(periods[0])} to '
             f'{statements.month_label(periods[-1])}; {changed} new or changed. ' + ' '.join(notes))
    return Redirect(f'{PAGE}?' + urlencode({'year': periods[-1][:4]}), ('success', words.strip()))


def _upload_section(req):
    fields = ui.field('Yearly workbook', 'workbook', type='file', attrs='accept=".xlsx,.xlsm"',
                      hint='The Excel file with the sheets "TOTAL CONSUMPTION PER PHASE" and "TOTAL AMOUNT TO COLLECT BY PHASE". An old '
                           '.xls: open it in Excel, File, Save As, Excel Workbook (.xlsx).')
    return ui.section('Bring in the office’s yearly Excel sheet',
                      ui.form(PAGE + '/office-sheet', req.user['csrf'], fields, 'Read the sheet', multipart=True),
                      lead='It fills the months the system has no readings for, and marks in red every figure that is not the same. '
                           'Readings, bills and balances never change.')


def _year(req, c):
    """(the year asked for, every year with readings or a yearly Excel sheet) or 404."""
    current_year = billing.current_period(c)[:4]
    years = sorted({row['y'] for row in c.all('SELECT DISTINCT substr(period, 1, 4) AS y FROM readings')} | {current_year}
                   | {period[:4] for period in year_sheets.load(c)}, reverse=True)
    year = req.query.get('year') or current_year
    if year not in years:
        raise NotFound('There are no readings for that year.')
    return year, years


def year_sheet(c, year):
    periods = [f'{year}-{month:02d}' for month in range(1, 13)]
    rows = c.all(_ROWS_SQL.format(extra='', joins='') + 'AND r.period >= ? AND r.period <= ?', (periods[0], periods[-1]))
    plans = {period: month_plan(c, period) for period in {row['period'] for row in rows}}
    maynilad = _maynilad_figures(c, periods)
    office = year_sheets.load(c, periods[0], periods[-1])
    phases = year_sheets.in_office_order(load_phases(c, water=True))
    codes = {phase['id']: phase['code'] for phase in phases}
    readings = defaultdict(lambda: defaultdict(lambda: {'m3': Decimal(0), 'cents': 0, 'readings': 0, 'without': 0}))
    for row in rows:
        if row['phase_id'] not in codes:
            continue    # a phase with no HOA water has no column
        cell = readings[row['period']][codes[row['phase_id']]]
        cell['readings'] += 1
        cell['m3'] += _usage(row)
        cents, _ = water_amount(row, plans[row['period']])
        if cents is None:
            cell['without'] += 1
        else:
            cell['cents'] += cents
    months = [_year_month(period, tuple(codes.values()), readings.get(period, {}), maynilad.get(period), office.get(period, {}))
              for period in periods if period in readings or maynilad.get(period) or period in office]
    return YearSheet(year, phases, months, sum(cell['without'] for month in readings.values() for cell in month.values()))


def _year_month(period, codes, readings, maynilad, office):
    m3 = {code: cell['m3'] for code, cell in readings.items()}
    cents = {code: cell['cents'] for code, cell in readings.items()}
    loss_m3 = loss_cents = None
    if maynilad:    # a figure the office has not typed yet stays out, so the yearly workbook's stands in for it
        m3 |= {key: Decimal(text) for key, text in {'bulk': maynilad.get('maynilad_m3'), **maynilad.get('meters', {})}.items() if text is not None}
        if maynilad.get('maynilad_bill_cents') is not None:
            cents['bulk'] = int(maynilad['maynilad_bill_cents'])
        loss_m3 = Decimal(maynilad['loss_m3']) if maynilad.get('loss_m3') is not None else None
        loss_cents = maynilad.get('loss_cents')
    excel = {measure: office.get(measure, {}).get('figures', {}) for measure in year_sheets.MEASURES}
    return YearMonth(period, year_sheets.reconcile(codes, m3, excel['m3'], typed_loss=loss_m3),
                     year_sheets.reconcile(codes, cents, excel['cents'], typed_loss=loss_cents), readings, office)


def _charts(sheet):
    """Each bar is what Maynilad billed, split into what the homeowners' meters read and the rest, lost. One chart per
    measure, never two scales on one chart."""
    charts = []
    for measure, title, parts in (('m3', 'Maynilad cubic metres', ('Homeowners', 'Losses')),
                                  ('cents', 'Maynilad bill', ('Homeowners', 'Variance / losses'))):
        sign, unit = ('', ' m³') if measure == 'm3' else ('₱', '')
        rows = []
        for month in sheet.months:
            figures = month.figures(measure)
            if 'loss' not in figures:
                continue
            hoa, bulk, loss = (figures[column].value for column in ('hoa', 'bulk', 'loss'))
            rows.append((statements.short_month(month.period), hoa, max(loss, 0), f'{sign}{_shown(hoa, measure)}{unit}',
                         f'{sign}{_shown(loss, measure)}{unit}', f'{loss * 100 / bulk:.0f}% lost'))
        charts.append(ui.split_chart(title, parts, rows))
    shown = ui.join(charts)
    return ui.section('Where the Maynilad water goes', ui.raw(f'<div class="chart-pair">{shown}</div>')) if str(shown) else ''


COLUMN_WORDS = {'hoa': 'HOA total', 'bulk': 'Maynilad', 'meters': 'Gen. Luis + Llano', **dict(billing.MOTHER_METERS)}


def _column_words(column, measure):
    if column == 'loss':
        return 'Losses' if measure == 'm3' else 'Variance / losses'
    return COLUMN_WORDS.get(column) or f'Phase {column}'


def _clash_section(sheet):
    """Every figure that differs, with both sides and the difference. A total that is off only because a figure it is
    added up from is off is left out: it would say the same thing twice."""
    phase_ids = {phase['code']: phase['id'] for phase in sheet.phases}
    rows = []
    for month in sheet.months:
        for measure in year_sheets.MEASURES:
            figures = month.figures(measure)
            off = {column for column, figure in figures.items() if figure.clashes}
            for column, figure in figures.items():
                for where, other in figure.clashes:
                    if where == year_sheets.EXCEL and ((column == 'hoa' and off & phase_ids.keys())
                                                       or (column == 'loss' and off - {'loss', 'meters'})):
                        continue
                    words = _column_words(column, measure)
                    if column in month.readings:
                        href = f'{PAGE}/detail?' + urlencode({'period': month.period, 'phase': phase_ids[column], 'year': sheet.year})
                        words = ui.raw(f'<a href="{ui.esc(href)}">{ui.esc(words)}</a>')
                    rows.append([statements.short_month(month.period), 'Cubic metres' if measure == 'm3' else 'Pesos', words,
                                 _shown(figure.value, measure), f'{where}: {_shown(other, measure)}', _shown(figure.value - other, measure)])
    if not rows:
        return ''
    return ui.section(f'Figures that are not the same ({len(rows):,})', ui.table(
        ['Billing month', 'Sheet', 'Figure', 'Here', 'The other says', 'Difference'], rows, numeric_cols=(3, 4, 5)),
        lead='Open a phase to see every homeowner behind it and find the one that differs.')


def _sheet_buttons(year, measure):
    query = urlencode({'year': year, 'measure': measure})
    return ui.join([ui.raw('<div class="ys-actions">'),
                    ui.button_link(f'{PAGE}/print?{query}', 'Print this sheet', kind='secondary'),
                    ui.button_link(f'{PAGE}/sheet.xlsx?{query}', 'Download Excel', kind='secondary'), ui.raw('</div>')])


def _year_table(sheet, measure, exact):
    columns = ('hoa', 'bulk', 'loss')
    rows = []
    for month in sheet.months:
        figures = month.figures(measure)
        row = [ui.raw(f'{ui.esc(statements.short_month(month.period))}'
                      f'<span class="grid-sub">{ui.esc(period_covered(month.period, with_year=False))}</span>')]
        row += [_phase_cell(month, phase, sheet.year, measure, exact) for phase in sheet.phases]
        row += [_figure_cell(figures.get(column), measure, href=_total_href(month, column, sheet.year), exact=exact)
                for column in columns]
        rows.append(row)
    headers = ['Billing month', *[f"Ph {phase['code']}" for phase in sheet.phases], 'HOA total', 'Maynilad',
               _column_words('loss', measure)]
    table = ui.table(headers, rows, numeric_cols=range(1, len(headers)), fixed_order=True,
                     empty=f'No readings and no Maynilad bill for {sheet.year} yet.')
    return ui.join([ui.raw('<div class="dense-table year-table">'), table, ui.raw('</div>')])


def _meter_section(sheet):
    """What each mother meter brought in, beside their sum. A table of its own: on the yearly sheets its columns would be
    off a laptop screen."""
    if not any(sheet.has_meters(measure) for measure in year_sheets.MEASURES):
        return ''
    columns = [(measure, column) for measure in year_sheets.MEASURES for column in (*year_sheets.METERS, 'meters')]
    names = [*dict(billing.MOTHER_METERS).values(), 'Both']
    rows = [[statements.short_month(month.period), *(_figure_cell(month.figures(measure).get(column), measure, exact=True)
                                                     for measure, column in columns)]
            for month in sheet.months if any(column in month.figures(measure) for measure, column in columns)]
    return ui.section('The two Maynilad mother meters', ui.table(
        ['Billing month', *(f'{name} (m³)' for name in names), *(f'{name} (₱)' for name in names)], rows,
        numeric_cols=range(1, 7), fixed_order=True),
        lead='Both must add up to the Maynilad figure of the month. A red circle: they do not.')


def _phase_cell(month, phase, year, measure, exact):
    href = f'{PAGE}/detail?' + urlencode({'period': month.period, 'phase': phase['id'], 'year': year})
    cell = month.readings.get(phase['code'])
    note = f'{cell["without"]:,} left out' if cell and cell['without'] and measure == 'cents' else ''
    return _figure_cell(month.figures(measure).get(phase['code']), measure, href=href if cell else '', note=note, exact=exact)


def _total_href(month, column, year):
    """Where a total comes from: the month per phase, or the Maynilad figures of the year."""
    if column in ('hoa', 'loss') and month.readings:
        return '/reports/consumption?' + urlencode({'period': month.period})
    if column == 'bulk' and 'bulk' in month.m3 and month.m3['bulk'].is_system:
        return '/reports/maynilad?' + urlencode({'year': year})
    return ''


def _figure_cell(figure, measure, *, href='', note='', exact=False):
    """Whole pesos unless `exact`: twelve columns with centavos do not fit a laptop screen."""
    if figure is None:
        return '—'

    def shown(value):
        return _shown(value, measure) if exact or measure == 'm3' else f'{Decimal(value) / 100:,.0f}'

    text = ui.esc(shown(figure.value))
    if href:
        text = f'<a href="{ui.esc(href)}">{text}</a>'
    elif not figure.is_system:
        text = f'<span class="from-excel">{text}</span>'
    if figure.clashes:
        text = f'<span class="clash">{text}</span>'
    notes = [*(f'{where}: {shown(other)}' for where, other in figure.clashes), *([note] if note else [])]
    return ui.raw(text + ''.join(f'<span class="grid-sub">{ui.esc(words)}</span>' for words in notes))


def _shown(value, measure):
    return f'{value:,}' if measure == 'm3' else _pesos(value)


def _pesos(cents):
    """Pesos without the sign, and centavos only when there are any: thirteen columns of '₱1,022,645.00' do not fit a
    laptop screen, and the office's own sheet reads the same figures."""
    whole, centavos = divmod(abs(cents), 100)
    return ('-' if cents < 0 else '') + f'{whole:,}' + (f'.{centavos:02d}' if centavos else '')


# --- the year on paper and in Excel ---------------------------------------------------------------------------

SHEET_TITLES = {'m3': 'TOTAL CONSUMPTION PER PHASE', 'cents': 'TOTAL AMOUNT TO COLLECT BY PHASE'}
# The office writes the months this way on its sheets ("SEPT. 12 - OCT. 11, 2026").
OFFICE_MONTHS = ('JAN.', 'FEB.', 'MARCH', 'APRIL', 'MAY', 'JUNE', 'JULY', 'AUG.', 'SEPT.', 'OCT.', 'NOV.', 'DEC.')
NOTED_BY = 'Chairman, Water Committee'


def office_months(period):
    """'2026-11' -> 'OCT. 12 - NOV. 11, 2026'; "DEC. 12'25 - JAN. 11, 2026" across the new year, as on the office's sheet."""
    end = statements.day_in(period, READING_DAY)
    start = (statements.day_in(period, 1) - timedelta(days=1)).replace(day=READING_DAY + 1)
    first = f'{OFFICE_MONTHS[start.month - 1]} {start.day}' + (f"'{start.year % 100:02d}" if start.year != end.year else '')
    return f'{first} - {OFFICE_MONTHS[end.month - 1]} {end.day}, {end.year}'


def _office_grid(sheet, measure):
    """(headings, twelve rows of (number, month, [Figure or None per column])) in the office's columns."""
    columns = [*(phase['code'] for phase in sheet.phases), 'hoa', 'bulk', 'loss']
    heads = [*(f"PH {phase['code']}" for phase in sheet.phases),
             *(('HOA TOTAL CU.M', 'MAYNILAD', 'LOSSES') if measure == 'm3' else ('HOA TOTAL', 'MAYNILAD', 'VARIANCE / LOSSES'))]
    if sheet.has_meters(measure):
        columns += [*year_sheets.METERS, 'meters']
        heads += [*(label.upper() for _, label in billing.MOTHER_METERS), 'TOTAL']
    rows = []
    for number in range(1, 13):
        period = f'{sheet.year}-{number:02d}'
        month = sheet.month(period)
        figures = month.figures(measure) if month else {}
        rows.append((number, office_months(period), [figures.get(column) for column in columns]))
    return heads, rows


def _sheet_request(req):
    measure = req.list_filter('measure', year_sheets.MEASURES, default='m3')
    with db.connect() as c:
        year, _ = _year(req, c)
        return measure, year_sheet(c, year), statements.office_settings(c)


@route('GET', PAGE + '/print', roles=REPORT_ROLES)
def print_year_sheet(req):
    """The office's yearly sheet on paper: its letterhead, columns, twelve numbered months and signatures."""
    measure, sheet, settings = _sheet_request(req)
    with_marks = req.list_filter('marks', ('on', 'off'), default='on') == 'on'
    heads, grid = _office_grid(sheet, measure)
    e = ui.esc
    first_meter = len(sheet.phases) + 3     # the mother meters stand apart from the sheet, as on the office's own

    def days(months):
        """'OCT. 12 - NOV. 11, 2026' that may break only after the dash."""
        first, last = months.split(' - ')
        return f'<span class="ys-day">{e(first)} -</span> <span class="ys-day">{e(last)}</span>'

    def cell(index, figure):
        css = 'num' + (' ys-loss' if index == first_meter - 1 else '') + (' ys-apart' if index == first_meter else '')
        text = e(_shown(figure.value, measure)) if figure else ''
        if with_marks and figure and figure.clashes:
            text = f'<span class="clash">{text}</span>'
        return f'<td class="{css}">{text}</td>'

    rows = ''.join(f'<tr><td class="ys-no">{number}</td><td class="ys-month">{days(months)}</td>'
                   + ''.join(cell(index, figure) for index, figure in enumerate(figures)) + '</tr>' for number, months, figures in grid)
    headings = ''.join(f'<th{" class=ys-apart" if index == first_meter else ""}>{e(text)}</th>' for index, text in enumerate(heads))
    has_clash = any(figure and figure.clashes for _, _, figures in grid for figure in figures)
    note = '<p class="ys-note">In a circle: not the same as the office’s Excel sheet.</p>' if with_marks and has_clash else ''
    page = f"""<section class="doc doc-page ys-sheet">
<header class="ys-head"><img class="ys-logo" src="/assets/vistaverde-logo.png" alt="" width="64" height="64">
<div><p class="ys-org">{e(settings['association_name'])}</p><p class="ys-unit">Water Management</p>
<h1>{e(SHEET_TITLES[measure])} {e(sheet.year)}</h1></div></header>
<table class="ys-table{' ys-money' if measure == 'cents' else ''}"><thead><tr><th></th><th>MONTH</th>{headings}</tr></thead><tbody>{rows}</tbody></table>
{note}
<div class="ys-sign"><div><p>PREPARED BY:</p><p class="ys-line">&nbsp;</p></div>
<div><p>NOTED BY:</p><p class="ys-line">&nbsp;</p><p>{e(NOTED_BY)}</p></div></div>
</section>"""
    back = f'{PAGE}?' + urlencode({'year': sheet.year})
    other = f'{PAGE}/print?' + urlencode({'year': sheet.year, 'measure': measure, 'marks': 'off' if with_marks else 'on'})
    marks_button = (f'<a class="btn btn-secondary" href="{e(other)}">{"Without the red circles" if with_marks else "With the red circles"}</a>'
                    if has_clash else '')
    toolbar = (f'<div class="doc-toolbar no-print">{ui.crumbs([REPORTS_CRUMB, ("Totals per phase", back), "Print"])}'
               f'<button class="btn btn-primary" type="button" data-print>Print</button>{marks_button}'
               f'<a class="btn btn-secondary" href="{e(back)}">Back</a></div>')
    return Response(200, ui.document(f'{SHEET_TITLES[measure].capitalize()} {sheet.year}', ui.raw(toolbar + page),
                                     stylesheet='print-landscape.css').encode('utf-8'))


@route('GET', PAGE + '/sheet.xlsx', roles=REPORT_ROLES)
def year_sheet_download(req):
    """The same sheet as an Excel file, in the office's own layout (office, 2026-12-12). Red: not the same as their sheet."""
    measure, sheet, settings = _sheet_request(req)
    heads, grid = _office_grid(sheet, measure)
    kind = 'box' if measure == 'm3' else 'box_money'

    def cell(figure):
        if figure is None:
            return xlsx.Cell(None, 'box')
        value = figure.value if measure == 'm3' else Decimal(figure.value) / 100
        return xlsx.Cell(value, kind + ('_red' if figure.clashes else ''))

    rows = [['', '', xlsx.Cell(settings['association_name'], 'head')], ['', '', 'Water Management'],
            ['', '', xlsx.Cell(f'{SHEET_TITLES[measure]} {sheet.year}', 'title')], [],
            [xlsx.Cell(text, 'table_head') for text in ('', 'MONTH', *heads)]]
    rows += [[xlsx.Cell(number, 'box'), xlsx.Cell(months, 'box'), *map(cell, figures)] for number, months, figures in grid]
    rows += [[], ['', 'Red: not the same as the office’s Excel sheet.'], [], ['', 'PREPARED BY:', '', '', '', 'NOTED BY:'], [],
             ['', '____________________', '', '', '', '____________________'], ['', '', '', '', '', NOTED_BY]]
    phase_width = 10 if measure == 'm3' else 14
    book = xlsx.workbook([xlsx.Sheet(f'{sheet.year} {"CONSUMPTION" if measure == "m3" else "AMOUNT"}', rows,
                                     widths=(4, 28, *[phase_width] * len(sheet.phases), 17, 15, 20, 15, 15, 15), landscape=True)])
    return Response.download(book, EXCEL_TYPE, f'{"consumption" if measure == "m3" else "amount"}-per-phase-{sheet.year}.xlsx')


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
                  ('Readings without an amount', f'{without:,}'), *_excel_facts(period, phase['code'], total_m3, total_cents),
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


def _excel_facts(period, code, total_m3, total_cents):
    """What the office's yearly sheets say for this phase and month, the difference, and the sheet and row it was read from."""
    with db.connect() as c:
        office = year_sheets.load(c, period, period).get(period, {})
    facts = []
    for measure, ours in (('m3', total_m3), ('cents', total_cents)):
        kept = office.get(measure, {})
        theirs = kept.get('figures', {}).get(code)
        if theirs is None:
            continue
        unit = ' m³' if measure == 'm3' else ' pesos'
        gap = 'the same' if ours == theirs else f"here {_shown(abs(ours - theirs), measure)} {'more' if ours > theirs else 'less'}"
        shown = ui.esc(f'{_shown(theirs, measure)}{unit}, {gap}')
        facts.append((f"Excel sheet \"{kept['sheet']}\", row {kept['row']}", shown if ours == theirs else ui.raw(f'<span class="clash">{shown}</span>')))
    return facts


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
                calc = billing.calculate_reading(row, billing.plan_config(plan), row['category'])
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
            'old_meter_used': billing.old_meter_usage(row),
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
    rows = []
    for index, (bracket, *amounts) in enumerate(billing.shared_brackets(billing.plan_config(plan))):
        label = billing.bracket_label(bracket) + (' (minimum)' if index == 0 and bracket.flat else '')
        rows.append([label, *[ui.money(cents) + ('' if bracket.flat else ' per m³') for cents in amounts]])
    return ui.section(f'Water rates for {month}', ui.table(['Cubic metres', 'Residential', 'Commercial'], rows, fixed_order=True),
                      lead=f"{plan['label']}, from {statements.long_date(plan['effective_from'])}. Bills already made keep the rates they were made with.")
