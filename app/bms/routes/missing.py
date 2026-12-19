"""Readings that are missing: who has no reading in one of the last months, typing them in, or taking them from a workbook.

A month with no reading makes the next bill start at an older month, so it charges two months at once. An old month that is
filled in is not billed: what was owed for it is already in the old balance.
"""
import math
from collections import defaultdict
from datetime import date
from decimal import Decimal
from urllib.parse import urlencode

from .. import UserError, audit, billing, db, statements, ui
from ..http import MAX_BODY_UPLOAD, Redirect, Response, ShowPage, route
from ..importer import batches, workbook
from ..money import format_reading, parse_reading
from . import cycle
from .accounts import LISTED, _load_account, load_phases, phase_field, refuse_archived, search_clause
from .importer import workbook_problem

PAGE = '/cycle/missing-readings'
EDIT_ROLES = cycle.EDIT_ROLES
PAGE_SIZE = 40
MONTHS_CHECKED = 3
MONTHS_ON_FORM = (6, 12, 24)
# What can be wrong with a homeowner's months: value -> (filter label, is it in the usual list).
KINDS = {
    'gap': ('A month is missing', True), 'late': ('First months missing', True),
    'differs': ('Does not continue', True), 'none': ('Never read', False),
}
OTHER_COMPUTER = 'These readings were saved on another computer while you typed. Open the page again to see them.'


# --- finding them -----------------------------------------------------------------------------------------------------

def last_month_to_check(c):
    """The billing month once most of it is read; until then everybody would be listed, so the month before."""
    period = billing.current_period(c)
    active = c.scalar(f'SELECT COUNT(*) FROM accounts a WHERE {billing.ON_WATER}')
    read = c.scalar(f'SELECT COUNT(*) FROM readings r WHERE r.period = ? AND {billing.READ}', (period,))
    return period if read * 2 >= active else statements.add_months(period, -1)


def months_to_check(c, last):
    """Up to three months ending with `last`, none from before the first reading in the system."""
    first = c.scalar(f'SELECT MIN(r.period) FROM readings r WHERE {billing.READ}')
    months = [statements.add_months(last, -back) for back in reversed(range(MONTHS_CHECKED))]
    return [month for month in months if first and month >= first]


def is_real(reading):
    """False for a month that only holds the previous reading an import found beside the next month's."""
    return reading is not None and reading['flag'] != batches.PREVIOUS_ONLY_FLAG


def does_not_continue(earlier, later):
    """The later month starts at another number than the earlier one ended. A start at 0 is a new meter."""
    return (earlier is not None and later is not None and later['flag'] != 'meter replaced'
            and Decimal(later['previous']) not in (0, Decimal(earlier['present'])))


def findings(months, readings, has_older):
    """{kind: words} for one homeowner; `readings` maps month -> row."""
    if not has_older and not any(is_real(readings.get(month)) for month in months):
        return {'none': 'Never read'}
    missing = {'gap': [], 'late': []}
    has_started = has_older
    for month in months:
        if is_real(readings.get(month)):
            has_started = True
        else:
            missing['gap' if has_started else 'late'].append(statements.month_label(month))
    found = {}
    if missing['gap']:
        found['gap'] = 'No reading: ' + ', '.join(missing['gap'])
    if missing['late']:
        found['late'] = 'No first reading: ' + ', '.join(missing['late'])
    breaks = _breaks(readings, months)
    if breaks:
        found['differs'] = '. '.join(breaks)
    return found


def check_all(c, months, where='', params=()):
    """[(account, readings by month, findings)] of the active homeowners with something to look at. Reads three rows per
    homeowner (about 6,000 today): the kinds cannot be told apart without comparing the months."""
    if not months:
        return []
    marks = ', '.join('?' for _ in months)
    active = f'{billing.ON_WATER} AND {LISTED}'
    accounts = c.all(f'SELECT a.id, a.account_no, a.name, a.address FROM accounts a WHERE {active}{where} ORDER BY a.account_no, a.id', params)
    readings = defaultdict(dict)
    for row in c.all('SELECT r.account_id, r.period, r.previous, r.present, r.flag FROM readings r JOIN accounts a ON a.id = r.account_id '
                     f'WHERE r.period IN ({marks}) AND {billing.READ} AND {active}', tuple(months)):
        readings[row['account_id']][row['period']] = row
    older = {row['account_id'] for row in c.all(
        f'SELECT DISTINCT r.account_id FROM readings r WHERE r.period < ? AND {billing.READ} AND r.flag <> ?',
        (months[0], batches.PREVIOUS_ONLY_FLAG))}
    checked = ((account, readings[account['id']], findings(months, readings[account['id']], account['id'] in older)) for account in accounts)
    return [entry for entry in checked if entry[2]]


def needs_a_look(found):
    return any(KINDS[kind][1] for kind in found)


def count_to_look_at(c):
    return sum(1 for _, _, found in check_all(c, months_to_check(c, last_month_to_check(c))) if needs_a_look(found))


# --- the list ---------------------------------------------------------------------------------------------------------

@route('GET', PAGE, roles=cycle.READ_ROLES)
def missing_page(req):
    return _missing_page(req)


def _missing_page(req, problem='', status=200):
    search = req.query.get('q', '').strip()[:80]
    kind = req.list_filter('kind', ('all', *KINDS))
    with db.connect() as c:
        phases = load_phases(c, water=True)
        phase_id = req.list_filter('phase', ('all', *(p['id'] for p in phases)))
        usual = last_month_to_check(c)
        known = sorted({usual, *(row['period'] for row in c.all('SELECT DISTINCT period FROM readings'))}, reverse=True)
        last = req.list_filter('month', known, default=usual)
        months = months_to_check(c, last)
        where, params = search_clause(search)
        where = where.replace(' WHERE ', ' AND ', 1)
        if phase_id != 'all':
            where, params = where + ' AND a.phase_id = ?', params + (phase_id,)
        everyone = check_all(c, months, where, params)
    counts = {key: sum(1 for _, _, found in everyone if key in found) for key in KINDS}
    chosen = [entry for entry in everyone if (needs_a_look(entry[2]) if kind == 'all' else kind in entry[2])]
    pages = max(1, math.ceil(len(chosen) / PAGE_SIZE))
    page = min(max(cycle._int_or(req.query.get('page'), 1), 1), pages)
    shown = chosen[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    query = {key: value for key, value in (('q', search), ('phase', phase_id), ('kind', kind), ('month', last))
             if value and value != 'all' and not (key == 'month' and last == usual)}
    filters = ui.join([
        phase_field(phases, phase_id),
        ui.select('Show', 'kind', [('all', 'All to look at'), *((key, f'{words[0]} ({counts[key]:,})') for key, words in KINDS.items())],
                  value=kind),
        ui.select('Up to', 'month', [(month, statements.month_label(month)) for month in known], value=last),
    ])
    span = f'{statements.month_label(months[0])} to {statements.month_label(months[-1])}' if months else 'No readings yet'
    body = ui.join([
        ui.notice(problem, 'danger') if problem else '',
        ui.heading('Missing readings', f'{span} · {len(chosen):,} homeowner{"" if len(chosen) == 1 else "s"} in this list',
                   crumbs=[cycle.CYCLE_CRUMB, 'Missing readings']),
        ui.notice('Every homeowner should have each month, starting where the month before ended. A month with no reading makes the next '
                  'bill charge two months at once. An old month that is filled in is not billed again.'),
        ui.search_form(PAGE, search, label='Find a homeowner', placeholder='Name, account, address', extra=filters, filtered=bool(query)),
        ui.table(['Account no.', 'Name', *(statements.short_month(month) for month in months), 'To check', ''],
                 [_list_row(*entry, months) for entry in shown],
                 empty='No homeowner matches these filters.' if query else 'Every homeowner has a reading in every month.',
                 keys=[account['id'] for account, _, _ in shown], fixed_order=True),
        ui.pagination(page, pages, PAGE + '?' + urlencode(query), total=len(chosen), noun='homeowner'),
        _excel_section(req),
    ])
    return req.page('Missing readings', body, active='cycle', status=status)


def _list_row(account, readings, found, months):
    cells = []
    for month in months:
        reading = readings.get(month)
        cells.append(f"{reading['previous']} to {reading['present']}" if is_real(reading)
                     else ui.pill('Missing', 'neutral' if 'none' in found else 'warn'))
    link = ui.raw(f'<a href="/accounts/{ui.esc(account["id"])}">{ui.esc(account["name"])}</a>')
    return [ui.copyable(account['account_no']), link, *cells, '. '.join(found.values()),
            ui.raw(f'<a class="btn btn-secondary btn-small grid-status" href="/accounts/{ui.esc(account["id"])}/readings">Fill in</a>')]


def _excel_section(req):
    form = ui.form(f'{PAGE}/excel', req.user['csrf'],
                   ui.field('Excel workbook (.xlsx)', 'workbook', type='file', attrs='accept=".xlsx"',
                            hint='The monthly SOA workbook of any phase, of this month or an older one. Up to 25 MB.'),
                   'Add the missing readings', multipart=True,
                   confirm='Add the missing readings from this workbook? Only empty months are filled in; readings already saved are kept.')
    return ui.section('Take them from a workbook', form, lead=(
        'Adds only the readings that are missing. Nothing already in the system changes: no reading, name, type or balance. '
        'A file already imported can be used. Each added reading is in the activity log and can be taken back there.'))


# --- typing them in ---------------------------------------------------------------------------------------------------

@route('GET', '/accounts/{id}/readings', roles=EDIT_ROLES)
def account_readings_page(req):
    count = int(req.list_filter('months', tuple(str(n) for n in MONTHS_ON_FORM), default=str(MONTHS_ON_FORM[0])))
    with db.connect() as c:
        account = _load_account(c, req.params['id'])
        refuse_archived(account)
        body = _account_form(c, req, account, count)
    return req.page(f"Readings of {account['name']}", body, active='cycle', live=False)


def _form_months(c, account, count):
    period = billing.current_period(c)
    months = [statements.add_months(period, -back) for back in reversed(range(count))]
    # The billing month is read only for an active homeowner, as in the readings grid.
    return months if account['status'] == 'active' else months[:-1]


def _rows_of(c, account_id):
    return {row['period']: row for row in c.all('SELECT * FROM readings WHERE account_id = ? ORDER BY period', (account_id,))}


def _bills_of(c, account_id):
    return {row['period']: row for row in c.all("SELECT id, period, status FROM bills WHERE account_id = ? AND status <> 'cancelled'",
                                                (account_id,))}


def _is_read(row):
    return row is not None and row['flag'] != billing.TAKEN_BACK


def _used(row):
    """The month's m³; a month just typed here has no old meter columns yet."""
    return billing.reading_usage({'old_meter_used': '', **row})


def _breaks(rows, months):
    """Sentences for the months that do not start where the month before ended."""
    read = {month: row for month, row in rows.items() if _is_read(row)}
    return [f"{statements.month_label(earlier)} ended at {read[earlier]['present']} but {statements.month_label(later)} starts at "
            f"{read[later]['previous']}" for earlier, later in zip(months, months[1:]) if does_not_continue(read.get(earlier), read.get(later))]


def _last_before(rows, month):
    """The present reading of the newest month read before this one, '' when there is none."""
    return max(((period, row['present']) for period, row in rows.items() if _is_read(row) and period < month), default=('', ''))[1]


def _account_form(c, req, account, count, typed=None, problems=()):
    months, rows, bills = _form_months(c, account, count), _rows_of(c, account['id']), _bills_of(c, account['id'])
    ended_at = _last_before(rows, months[0])
    first = c.scalar(f'SELECT MIN(r.period) FROM readings r WHERE {billing.READ}')
    table = []
    for month in months:
        row = rows.get(month)
        table.append(_form_row(month, row, bills.get(month), ended_at, typed, is_expected=bool(first) and month >= first))
        # Only the first missing month gets its start filled in: the one after it starts where this one will end.
        ended_at = row['present'] if _is_read(row) else ''
    wider = [n for n in MONTHS_ON_FORM if n > count]
    fields = ui.join([
        ui.raw(f'<input type="hidden" name="months" value="{count}">'),
        ui.raw('<div class="grid-wrap">') + ui.table(['Month', 'Previous reading', 'Present reading', 'Date read', 'Used (m³)', ''], table,
                                                     numeric_cols=(4,), fixed_order=True) + ui.raw('</div>'),
        ui.reason(hint='Required. For example: copied from the October reading sheet.', value=(typed or {}).get('reason', '')),
    ])
    buttons = ui.join([
        ui.button_link(PAGE, 'All missing readings', kind='secondary'),
        ui.button_link(f"/accounts/{account['id']}/readings?months={wider[0]}", 'Show older months', kind='secondary') if wider else '',
    ])
    return ui.join([
        *(ui.notice(problem, 'danger') for problem in problems),
        ui.heading('Monthly readings', f"{account['name']} · {account['account_no']}", crumbs=[
            ('Homeowners', '/accounts'), (account['name'], f"/accounts/{account['id']}"), 'Monthly readings']),
        *(ui.notice(f'{words}. Correct the wrong one below. After a meter was replaced, the new one starts at its own number.', 'warn')
          for words in _breaks(rows, months)),
        ui.notice('Type the present reading of each missing month. A blank previous reading is taken from the month before. '
                  'A month with no present reading stays missing. '
                  'An old month is not billed again; a draft bill of the same month is recalculated.'),
        ui.raw('<div class="wide">') + ui.form(f"/accounts/{account['id']}/readings", req.user['csrf'], fields, 'Save readings',
                                              secondary=buttons) + ui.raw('</div>'),
    ])


def _form_row(month, saved, bill, ended_at, typed, *, is_expected):
    e = ui.esc
    row = saved if _is_read(saved) else None
    is_locked = bill is not None and bill['status'] == 'issued'
    shown = {'previous': row['previous'] if row else ended_at, 'present': row['present'] if is_real(row) else '',
             'read_on': (row['read_on'] or '') if row else ''}
    if typed is not None:
        shown = {field: typed.get(f'{field}_{month}', value) for field, value in shown.items()}
    label = statements.month_label(month)

    def box(field, words, attrs):
        return ui.raw(f'<input name="{field}_{month}" value="{e(shown[field])}" autocomplete="off" aria-label="{e(words)} of {e(label)}" '
                      f'{attrs}{" disabled" if is_locked else ""}>')
    if is_locked:
        state = ui.raw(f'<a href="/cycle/bills/{e(bill["id"])}">Bill issued</a>')
    elif is_real(row):
        state = ui.pill('Saved', 'success')
    else:
        # Months from before the first reading in the system are missing for everybody.
        state = ui.pill('Previous only' if row else 'Missing', 'warn') if is_expected else ui.pill('No record', 'neutral')
    version = ui.raw(f'<input type="hidden" name="v_{month}" value="{saved["version"] if saved else 0}">')
    number = 'class="grid-input" inputmode="decimal"'
    return [label, box('previous', 'Previous reading', number), box('present', 'Present reading', number),
            box('read_on', 'Date read', 'type="date"'), format_reading(_used(row)) if is_real(row) else '', ui.join([state, version])]


@route('POST', '/accounts/{id}/readings', roles=EDIT_ROLES, reason=True)
def save_account_readings(req, c):
    account = _load_account(c, req.params['id'])
    refuse_archived(account)
    count = int(req.choice('months', tuple(str(n) for n in MONTHS_ON_FORM), 'Months shown'))
    months, rows, bills = _form_months(c, account, count), _rows_of(c, account['id']), _bills_of(c, account['id'])
    changes, problems = [], []
    ended_at = _last_before(rows, months[0])
    for month in months:
        try:
            values = _typed_month(req, month, rows.get(month), bills.get(month), ended_at)
        except UserError as error:
            problems.append(f'{statements.month_label(month)}: {error}')
            continue
        if values:
            changes.append((month, values))
            ended_at = values['present']
        elif _is_read(rows.get(month)):
            ended_at = rows[month]['present']
    if problems:
        raise ShowPage(f"Readings of {account['name']}", _account_form(c, req, account, count, req.form, problems), active='cycle', status=400)
    if any(req.form.get(f'v_{month}', '') != str(rows[month]['version'] if month in rows else 0) for month, _ in changes):
        raise UserError(OTHER_COMPUTER)
    meters = _meters_of(c, [account['id']])[account['id']]
    for month, values in changes:
        _write(c, req.user, account, month, values, rows, meters)
        if month in bills:
            cycle.refresh_draft(c, bills[month]['id'], cycle.plan_for(c, month), statements.office_settings(c))
    cycle.sync_readings_alert(c, billing.current_period(c))
    target = f"/accounts/{account['id']}/readings" + (f'?months={count}' if count != MONTHS_ON_FORM[0] else '')
    if not changes:
        return Redirect(target, ('info', 'Nothing was changed.'))
    saved = ', '.join(statements.month_label(month) for month, _ in changes)
    broken = _breaks(rows, months)
    if broken:
        return Redirect(target, ('warn', f'Saved: {saved}. Please look: ' + '. '.join(broken) + '.'))
    return Redirect(target, ('success', f'Saved: {saved}.'))


def _typed_month(req, month, row, bill, ended_at):
    """The typed readings of one month when they differ from the saved ones, else None."""
    if f'present_{month}' not in req.form:
        return None  # an issued bill locks the month: its boxes are not sent
    previous, present, read_on = (req.form.get(f'{field}_{month}', '').strip() for field in ('previous', 'present', 'read_on'))
    saved = row if _is_read(row) and is_real(row) else None
    if not present:
        if saved:
            raise UserError('a saved reading cannot be emptied here. An administrator takes it back in the Activity log.')
        return None
    try:
        previous, present = format_reading(parse_reading(previous or ended_at)), format_reading(parse_reading(present))
    except UserError:
        raise UserError('type both readings as numbers.') from None
    if read_on:
        try:
            read_on = date.fromisoformat(read_on).isoformat()
        except ValueError:
            raise UserError('the date read is not a real date.') from None
    values = {'previous': previous, 'present': present, 'read_on': read_on or None}
    if saved and (Decimal(saved['previous']), Decimal(saved['present']), saved['read_on'] or None) == (
            Decimal(previous), Decimal(present), values['read_on']):
        return None
    if bill is not None and bill['status'] == 'issued':
        raise UserError('this month already has an issued bill. Cancel the bill first.')
    if Decimal(present) < Decimal(previous):
        raise UserError('the present reading is lower than the previous one. After a meter was replaced, the previous reading is the '
                        'number the new meter started at.')
    return values


# --- writing ----------------------------------------------------------------------------------------------------------

def _meters_of(c, account_ids):
    meters = defaultdict(list)
    if account_ids:
        marks = ', '.join('?' for _ in account_ids)
        for meter in c.all(f"SELECT id, account_id, installed_on FROM meters WHERE account_id IN ({marks}) "
                           "ORDER BY COALESCE(installed_on, ''), id", tuple(account_ids)):
            meters[meter['account_id']].append(meter)
    return meters


def _meter_at(meters, day):
    """The meter that was there on that day, so that a meter replaced later does not look as if it was read before."""
    there = [meter for meter in meters if (meter['installed_on'] or '') <= day]
    return (there or meters)[-1]['id'] if meters else None


def _write(c, user, account, month, values, rows, meters, *, reason=''):
    """Save one month's reading and log it. `rows` (month -> reading) is brought up to date."""
    row = rows.get(month)
    history = [_used(r) for m, r in rows.items()
               if statements.add_months(month, -3) <= m < month and _is_read(r) and is_real(r) and not billing.never_ran({'old_meter_used': '', **r})]
    used = _used({**(row or {}), **values})
    flag = 'meter replaced' if row and row['flag'] == 'meter replaced' else cycle.reading_flag(used, history)
    values = {**values, 'flag': flag}
    stamp = {'entered_by': user['id'], 'entered_at': db.now()}
    day = values['read_on'] or statements.day_in(month, 11).isoformat()
    if row:
        if not c.update('readings', row['id'], {**values, **stamp}, expected_version=row['version']):
            raise UserError(OTHER_COMPUTER)
        reading_id = row['id']
    else:
        reading_id = c.insert('readings', {'account_id': account['id'], 'period': month, 'meter_id': _meter_at(meters, day), **values, **stamp})
    if _is_read(row):
        before = {field: row[field] for field in values if row[field] != values[field]}
        audit.log(c, user, 'reading.edit', 'reading', reading_id, before, {field: values[field] for field in before}, reason=reason)
    else:
        audit.log(c, user, 'reading.save', 'reading', reading_id, None, values, reason=reason)
    rows[month] = {**(row or {}), **values, 'id': reading_id}
    if month == billing.current_period(c):
        cycle._sync_flag_alert(c, account, month, flag, used)


# --- from a workbook --------------------------------------------------------------------------------------------------

@route('POST', f'{PAGE}/excel', roles=EDIT_ROLES, raw=True, max_body=MAX_BODY_UPLOAD)
def fill_from_excel(req):
    """Raw: reading the file takes seconds and must not hold the write lock. Sent twice, the second one finds every
    reading already there (one reading per homeowner and month) and adds nothing."""
    upload = req.files.get('workbook')
    if upload is None or not upload.data:
        return _missing_page(req, 'Choose the Excel file first.', 400)
    problem = workbook_problem(upload)
    if problem:
        return _missing_page(req, problem, 400)
    try:
        books = workbook.parse_readings(upload.data)
        with db.transaction() as c:
            done = [_fill(c, req.user, *book, upload.filename) for book in books]
    except UserError as error:
        return _missing_page(req, f'{upload.filename[:120]}: {error}', 400)
    except db.IntegrityError:  # the same file from two computers at once: the other one added them
        return Response.redirect(PAGE, ('info', 'Another computer is adding these readings. Reload the page to see them.'))
    added = sum(count for count, _ in done)
    return Response.redirect(PAGE, ('success' if added else 'info', ' '.join(words for _, words in done)))


def _fill(c, user, phase, period, rows, filename):
    """Add what is missing of one phase's month. Returns (readings added, sentence)."""
    month = statements.month_label(period)
    current = billing.current_period(c)
    phase_id = batches.phase_id_of(c, phase)
    newest = c.scalar("SELECT MAX(period) FROM import_batches WHERE phase = ? AND status = 'applied'", (phase,)) or ''
    if period > current or period > newest:
        # The month's old balances are on its statements, and only Import Excel reads those.
        raise UserError(f'The {month} workbook of Phase {phase} is newer than the one imported last. Use Import Excel: it brings the '
                        'readings and the old balances together.')
    saved, readings = _phase_homeowners(c, phase_id, period)
    in_phase = f'account_id IN (SELECT a.id FROM accounts a WHERE a.phase_id = ? AND {LISTED})'
    billed = {row['account_id'] for row in c.all(f"SELECT account_id FROM bills WHERE period = ? AND status <> 'cancelled' AND {in_phase}",
                                                 (period, phase_id))}
    meters = _meters_of(c, [account['id'] for account in saved])
    added, unmatched = 0, 0
    for row, account in _pair(c, phase, period, rows, saved, readings):
        if not row.present or not row.previous or Decimal(row.present) < Decimal(row.previous):
            continue
        if account is None:
            unmatched += 1
            continue
        held = readings[account['id']].get(period)
        # Saved readings stay as they are, also one that a person took back.
        if (held and is_real(held)) or account['id'] in billed or (period == current and account['status'] != 'active'):
            continue
        _write(c, user, account, period, {'previous': row.previous, 'present': row.present, 'read_on': row.present_on or None},
               readings[account['id']], meters[account['id']], reason=f'From the workbook {filename[:100]}')
        added += 1
    cycle.sync_readings_alert(c, current)
    words = f'Phase {phase}, {month}: {added:,} reading{"" if added == 1 else "s"} added.'
    if unmatched:
        words += f' {unmatched:,} in the workbook match no homeowner.'
    return added, words


def homeowners_of_rows(c, phase, period, rows):
    """[(workbook row, homeowner or None)] for the rows of one phase's month, matched as Import Excel and Missing readings
    match them. The workbook's own numbers follow its row order, which the office changes between months, so a number
    alone never says who a row is (Phase 2: no September row kept its October number)."""
    phase_id = batches.phase_id_of(c, phase)
    saved, readings = _phase_homeowners(c, phase_id, period)
    return _pair(c, phase, period, rows, saved, readings)


def _phase_homeowners(c, phase_id, period):
    """(homeowners listed in the phase, {account id: {month: reading}} from three months before `period` to one after)."""
    saved = c.all(f'SELECT a.id, a.account_no, a.name, a.address, a.status FROM accounts a WHERE a.phase_id = ? AND {LISTED}', (phase_id,))
    in_phase = f'account_id IN (SELECT a.id FROM accounts a WHERE a.phase_id = ? AND {LISTED})'
    readings = defaultdict(dict)
    for row in c.all(f'SELECT * FROM readings WHERE {in_phase} AND period >= ? AND period <= ?',
                     (phase_id, statements.add_months(period, -3), statements.add_months(period, 1))):
        readings[row['account_id']][row['period']] = row
    return saved, readings


def _pair(c, phase, period, rows, saved, readings):
    """[(workbook row, homeowner or None)]. Beyond the import's own matching (name, meter, address), a row belongs to the
    homeowner with its number when that homeowner has the same name (an address typed another way, no meter), or when
    their months join: it ends where the next month starts, or starts where the last ended."""
    numbers = {row.sheet_row: row.account_no for row in rows}  # match_homeowners renumbers what it cannot match
    batches.match_homeowners(c, rows, saved, phase)
    by_number = {account['account_no']: account for account in saved}
    taken = {row.account_no for row in rows if row.account_no in by_number}
    pairs = []
    for row in rows:
        account = by_number.get(row.account_no)
        candidate = by_number.get(numbers[row.sheet_row])
        if account is None and candidate and candidate['account_no'] not in taken and (
                workbook.normalize_name(candidate['name']) == workbook.normalize_name(row.name)
                or _joins(row, period, readings[candidate['id']])):
            account = candidate
            taken.add(candidate['account_no'])
        pairs.append((row, account))
    return pairs


def _joins(row, period, readings):
    if not row.present or not row.previous:
        return False
    after, before = readings.get(statements.add_months(period, 1)), readings.get(statements.add_months(period, -1))
    return ((_is_read(after) and Decimal(after['previous']) == Decimal(row.present) > 0)
            or (_is_read(before) and Decimal(before['present']) == Decimal(row.previous) > 0))
