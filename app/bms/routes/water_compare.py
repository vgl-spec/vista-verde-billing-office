"""Reports > Totals per phase > Compare with an Excel workbook: upload an office SOA workbook and see, per homeowner, where
its water charges differ from what the system holds, why, and what to do (water_compare.py). Read only: the file is not
kept and nothing is recorded."""
import copy

from .. import UserError, billing, db, statements, ui, water_compare
from ..http import MAX_BODY_UPLOAD, Response, route
from ..importer import batches, workbook
from .importer import _short_name, workbook_problem
from .missing import homeowners_of_rows
from .phase_totals import EXCEL_TYPE, PAGE as TOTALS_PAGE, TYPE_LETTERS, month_lines, month_plan
from .reports import REPORT_ROLES, REPORTS_CRUMB

PAGE = TOTALS_PAGE + '/compare'
TITLE = 'Compare with an Excel workbook'
CRUMBS = [REPORTS_CRUMB, ('Totals per phase', TOTALS_PAGE), 'Compare with Excel']


@route('GET', PAGE, roles=REPORT_ROLES)
def compare_page(req):
    return _page(req)


@route('POST', PAGE, roles=REPORT_ROLES, raw=True, max_body=MAX_BODY_UPLOAD)
def compare_workbook(req):
    """Raw: reading the workbook takes seconds and writes nothing, so pressing twice only compares twice."""
    upload_file = req.files.get('workbook')
    if upload_file is None or not upload_file.data:
        return _page(req, problem='Choose the SOA workbook first.', status=400)
    problem = workbook_problem(upload_file)
    if problem:
        return _page(req, problem=problem, status=400)
    with db.connect() as c:
        try:
            books = workbook.parse(upload_file.data, billing.get_setting(c, 'dues_cents'))
        except UserError as error:
            return _page(req, problem=f'{_short_name(upload_file.filename)}: {error}', status=400)
        lines, plans, every_plan = _system_side(c, books)
        archived = _leave_out_archived(c, books, lines)
        findings = water_compare.compare(books, lines, plans, every_plan)
    if req.form.get('as') == 'excel':
        months = '-'.join(sorted({book.period for book in books}))
        phases = '-'.join(book.phase for book in books)
        return Response.download(water_compare.workbook_bytes(findings), EXCEL_TYPE, f'compare-{phases}-{months}.xlsx')
    return _page(req, findings=findings, filename=_short_name(upload_file.filename), archived=archived)


def _system_side(c, books):
    """(system lines per month and phase, the rates in force per month, every rate version) for the workbook's months.
    Each workbook row first gets the account number of its homeowner, matched by name, meter and address ('' when none):
    the workbook's own numbers follow its row order, which changes between months."""
    lines, month_plans = {}, {}
    for book in books:
        phase = c.one('SELECT id, code, name FROM phases WHERE code = ?', (book.phase,))
        if phase is not None:
            for row, account in homeowners_of_rows(c, book.phase, book.period, book.rows):
                row.account_no = account['account_no'] if account else ''
        if phase is not None and (book.period, book.phase) not in lines:
            lines[(book.period, book.phase)], month_plans[book.period] = month_lines(c, book.period, phase)
        month_plans.setdefault(book.period, month_plan(c, book.period))
    every_plan = c.all('SELECT * FROM rate_plans ORDER BY effective_from, created_at')
    return lines, month_plans, every_plan


def _leave_out_archived(c, books, lines):
    """Take the homeowners archived in the system out of both sides; returns how many workbook rows were theirs.

    The office archives a homeowner who left; the workbook may still have the row (office, 2026-12-05: an archived
    homeowner showed as "not in the system"). Only rows no listed homeowner took are looked at, matched to the archived
    ones by name, meter and address as Import Excel does. Run after _system_side, which gives rows their homeowner."""
    left_out = 0
    for book in books:
        phase_id = c.scalar('SELECT id FROM phases WHERE code = ?', (book.phase,))
        archived = c.all("SELECT a.id, a.account_no, a.name, a.address, a.status FROM accounts a "
                         "WHERE a.phase_id = ? AND a.is_hidden = 0 AND a.archived_status <> ''", (phase_id,)) if phase_id else []
        if not archived:
            continue
        numbers = {account['account_no'] for account in archived}
        unmatched = [row for row in book.rows if not row.account_no]
        twins = [copy.copy(row) for row in unmatched]  # match_homeowners renumbers the rows it is given
        batches.match_homeowners(c, twins, archived, book.phase)
        theirs = {id(row) for row, twin in zip(unmatched, twins) if twin.account_no in numbers}
        left_out += len(theirs)
        book.rows[:] = [row for row in book.rows if id(row) not in theirs]
        key = (book.period, book.phase)
        if key in lines:
            lines[key] = [line for line in lines[key] if line['account_no'] not in numbers]
    return left_out


def _page(req, *, findings=None, filename='', problem='', status=200, archived=0):
    form = ui.form(PAGE, req.user['csrf'], ui.field(
        'SOA workbook (.xlsx)', 'workbook', type='file', attrs='accept=".xlsx"',
        hint='The office\'s monthly SOA workbook of any phase (1A to 2). Up to 25 MB. The file is not kept.'),
        'Compare', multipart=True, attrs='data-read-only',
        secondary=ui.raw('<button class="btn btn-secondary" type="submit" name="as" value="excel">Compare and download Excel</button>'))
    parts = [
        ui.heading(TITLE, 'Per homeowner: the water charged on the workbook\'s statements beside what the system holds for that '
                   'month, with the reason for every difference, what to do, and where each figure comes from. Nothing is saved.',
                   crumbs=CRUMBS),
        ui.notice(problem, 'danger') if problem else '',
        ui.well(form),
    ]
    if findings is not None:
        if archived:
            parts.append(ui.notice(f'{archived:,} workbook row{"s belong" if archived != 1 else " belongs"} to homeowners archived in the '
                                   'system, so they are left out of the comparison.'))
        parts.append(_results(findings, filename))
    return req.page(TITLE, ui.join(parts), active='reports', status=status, live=False)


def _results(findings, filename):
    if not findings:
        return ui.notice(f'{filename}: no homeowner with readings was found in the workbook.', 'warn')
    differ = [finding for finding in findings if not finding.is_same]
    excel_total = sum(finding.excel_cents or 0 for finding in findings)
    system_total = sum(finding.system_cents or 0 for finding in findings)
    totals_rows = [[statements.month_label(period), phase, f'{count:,}', f'{excel_m3:,}', f'{system_m3:,}', ui.money(excel),
                    ui.money(system), ui.money(system - excel)]
                   for period, phase, count, excel_m3, system_m3, excel, system in water_compare.totals(findings)]
    verdict_rows = [[water_compare.VERDICTS[verdict][0], f'{count:,}', ui.money(excel), ui.money(system), ui.money(system - excel),
                     water_compare.VERDICTS[verdict][1]]
                    for verdict, count, excel, system in water_compare.summary(findings)]
    rows = [[finding.account_no or '—', finding.name, _side(finding.excel_previous, finding.excel_present, finding.excel_used,
                                                           finding.excel_category, finding.excel_cents),
             _system_cell(finding), ui.money(finding.difference) if finding.difference is not None else '—',
             ui.raw(f'<strong>{ui.esc(water_compare.VERDICTS[finding.verdict][0])}</strong>'
                    f'<span class="trace-step">{ui.esc(finding.why)}</span>'),
             _trace(finding.trace)] for finding in differ]
    return ui.join([
        ui.section(f'Results for {filename}', ui.join([
            ui.facts([('Homeowners compared', f'{len(findings):,}'), ('Same in both', f'{len(findings) - len(differ):,}'),
                      ('Different', f'{len(differ):,}'), ('Excel water total', ui.money(excel_total)),
                      ('System water total', ui.money(system_total)), ('Difference (system less Excel)', ui.money(system_total - excel_total))]),
            ui.table(['Month', 'Phase', 'Homeowners', 'Excel m³', 'System m³', 'Excel total', 'System total', 'Difference'],
                     totals_rows, numeric_cols=(2, 3, 4, 5, 6, 7)),
        ])),
        ui.section('Where the difference comes from', ui.table(
            ['Verdict', 'Homeowners', 'Excel', 'System', 'Difference', 'What to do'], verdict_rows, numeric_cols=(1, 2, 3, 4)),
            lead='Each homeowner is counted under the first reason that fits.'),
        ui.section('Homeowners that differ', ui.join([
            ui.raw('<div class="dense-table">'),
            ui.table(['Account no.', 'Homeowner', 'Excel', 'System', 'Difference', 'Verdict', 'Where the figures come from'], rows,
                     empty='Every homeowner is the same in both.', numeric_cols=(4,)),
            ui.raw('</div>')])),
    ])


def _side(previous, present, used, category, cents):
    def number(value):
        return '?' if value is None else f'{value:,}'
    lines = [f'{number(previous)} to {number(present)}, {number(used)} m³']
    if category:
        lines.append(TYPE_LETTERS.get(category, category))
    lines.append(ui.money(cents) if cents is not None else 'no amount')
    return _trace(lines)


def _system_cell(finding):
    line = finding.system
    if line is None:
        return 'not in the system'
    return _side(water_compare.as_number(line['previous']), water_compare.as_number(line['present']), line['used'], line['category'],
                 line['cents'])


def _trace(parts):
    return ui.raw(''.join(f'<span class="trace-step">{ui.esc(part)}</span>' for part in parts))
