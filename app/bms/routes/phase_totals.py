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

from .. import UserError, billing, db, statements, ui
from ..http import NotFound, route
from .accounts import load_phases
from .cycle import plan_for
from .reports import REPORT_ROLES, REPORTS_CRUMB

PAGE = '/reports/phase-totals'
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
    f'WHERE {billing.READ} '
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


def _plan(c, period):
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
        rows = c.all(_ROWS_SQL.format(extra='') + 'AND r.period >= ? AND r.period <= ?', (periods[0], periods[-1]))
        plans = {period: _plan(c, period) for period in {row['period'] for row in rows}}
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
    period = req.query.get('period', '')
    if not billing.PERIOD_PATTERN.fullmatch(period):
        raise NotFound('That billing month is not valid.')
    with db.connect() as c:
        phase = c.one('SELECT id, code, name FROM phases WHERE id = ?', (req.query.get('phase', ''),))
        if phase is None:
            raise NotFound('That phase was not found.')
        rows = c.all(_ROWS_SQL.format(extra=', b.detail, a.account_no, a.name') + 'AND r.period = ? AND a.phase_id = ? '
                     'ORDER BY a.account_no, a.id', (period, phase['id']))
        plan = _plan(c, period)
    plan_lines = {}
    table_rows, total_m3, total_cents, without = [], Decimal(0), 0, 0
    for row in rows:
        cents, source = water_amount(row, plan)
        used = _usage(row)
        total_m3 += used
        if cents is None:
            without += 1
        else:
            total_cents += cents
        if row['detail']:
            lines = json.loads(row['detail'])['lines']
        elif source == 'worked out':
            key = (row['category'], used)
            if key not in plan_lines:
                calc = billing.calculate(row['previous'], row['present'], billing.plan_config(plan), row['category'])
                plan_lines[key] = [line.to_dict() for line in calc.lines]
            lines = plan_lines[key]
        else:
            lines = []
        status = STATUS_WORDS.get(row['status'])
        status_note = f'<span class="grid-sub">{ui.esc(status)}</span>' if status else ''
        source_text = ui.raw(f'{ui.esc(SOURCES.get(source, source))}{status_note}')
        table_rows.append([row['account_no'], row['name'], TYPE_LETTERS[row['category']], row['previous'], row['present'],
                           f'{used:,}', _worked_out(lines), ui.money(cents) if cents is not None else '—', source_text])
    month = statements.month_label(period)
    year = req.query.get('year', period[:4])
    foot = ['Total', f'{len(rows):,} homeowners', '', '', '', f'{total_m3:,}', '', ui.money(total_cents),
            f'{without:,} without an amount' if without else ''] if rows else None
    body = ui.join([
        ui.heading(f"{phase['name']}, {month}", f'{period_covered(period)}. Every reading of the month, with the water amount and how it is worked out.',
                   crumbs=[REPORTS_CRUMB, ('Totals per phase', f'{PAGE}?' + urlencode({'year': year})), f"{phase['name']}, {month}"]),
        ui.facts([('Homeowners with a reading', f'{len(rows):,}'), ('Total consumption', f'{total_m3:,} m³'),
                  ('Total amount to collect (water)', ui.money(total_cents)),
                  ('Readings without an amount', f'{without:,}')]),
        ui.raw('<div class="dense-table">'),
        ui.table(['Account no.', 'Homeowner', 'Type', 'Previous', 'Present', 'Used (m³)', 'How it is worked out', 'Water amount', 'From'],
                 table_rows, empty='No readings for this phase in this month.', numeric_cols=(3, 4, 5, 7), foot=foot),
        ui.raw('</div>'),
        _rates_section(plan, month),
    ])
    return req.page(f"{phase['name']}, {month}", body, active='reports')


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
