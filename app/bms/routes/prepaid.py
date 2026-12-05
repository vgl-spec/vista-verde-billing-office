"""Homeowners > Dues paid before the system (prepaid.py): read the office's Monthly Due Payers list and SOA workbooks,
let a person check every month, then save the ticked homeowners in one batch. Reading saves nothing and keeps no file."""
import json

from .. import UserError, billing, cashier, db, prepaid, statements, ui
from ..http import MAX_BODY_UPLOAD, Redirect, route
from ..money import format_pesos
from .accounts import EDIT_ROLES
from .cycle import plan_for, refresh_draft
from .importer import _short_name, workbook_problem

PAGE = '/accounts/dues-paid-before'
TITLE = 'Dues paid before the system'
CRUMBS = [('Homeowners', '/accounts'), TITLE]
UPLOADS = {'payers_list': 'Monthly Due Payers list (.xlsx)', 'statements': 'SOA workbook (.xlsx)'}
MAX_ROWS = 2000
ADDED_ROWS = 5         # blank rows on the check page for homeowners the files do not name


@route('GET', PAGE, roles=EDIT_ROLES)
def prepaid_page(req):
    return _page(req)


def _page(req, *, problem='', status=200):
    with db.connect() as c:
        saved = prepaid.prepaid_accounts(c)
    read_form = ui.form(f'{PAGE}/read', req.user['csrf'], ui.join([
        ui.field(UPLOADS['payers_list'], 'payers_list', type='file', required=False, attrs='accept=".xlsx"',
                 hint='The office\'s list with NAME, PHASE and MONTHS COVERED, any year. Its homeowners are found by name in their phase.'),
        ui.field(UPLOADS['statements'], 'statements', type='file', required=False, attrs='accept=".xlsx"',
                 hint='A monthly SOA workbook of any phase: every statement that says PAID UNTIL or PAID TILL.')]),
        'Read the files', multipart=True, attrs='data-read-only')
    one_form = ui.form(f'{PAGE}/one', req.user['csrf'], ui.join([
        ui.field('Account no.', 'account_no', attrs='autocomplete="off"', hint='For example 1D-0104.'),
        ui.field('Dues paid until', 'until', type='month', hint='The last month of dues paid, as written on the receipt or the list. '
                 'Leave it empty to clear it.', required=False),
        ui.field('Where it is written', 'note', required=False, attrs=f'maxlength="{prepaid.MAX_NOTE}" autocomplete="off"',
                 hint='For example: OR 89652, January to December 2026.'),
        ui.reason('Why is it set?', hint='Required. Kept in the activity log.')]),
        'Save', confirm='Save it? Dues the statements charged for those months are taken back.')
    rows = [[row['account_no'], row['name'], row['phase'] or '', prepaid.month_words(row['dues_prepaid_through']), row['dues_prepaid_note']]
            for row in saved]
    body = ui.join([
        ui.heading(TITLE, 'Homeowners who paid their monthly dues ahead in the Excel days. Their statements do not charge those months '
                   'and the cashier counts them as paid.', crumbs=CRUMBS),
        ui.notice(problem, 'danger') if problem else '',
        ui.section('Read the office\'s files', ui.well(read_form),
                   lead='Nothing is saved when the files are read, and the files are not kept. You check every month on the next page.'),
        ui.section('Set one homeowner by hand', ui.well(one_form)),
        ui.section(f'Homeowners with dues paid before the system ({len(saved):,})', ui.table(
            ['Account no.', 'Homeowner', 'Phase', 'Paid until', 'Where it is written'], rows, empty='None yet.')),
    ])
    return req.page(TITLE, body, active='accounts', status=status, live=False)


@route('POST', f'{PAGE}/read', roles=EDIT_ROLES, raw=True, max_body=MAX_BODY_UPLOAD)
def read_files(req):
    """Raw: reading writes nothing, so pressing twice only reads twice."""
    uploads = [(name, req.files.get(name)) for name in UPLOADS]
    uploads = [(name, upload) for name, upload in uploads if upload is not None and upload.data]
    if not uploads:
        return _page(req, problem='Choose the Monthly Due Payers list, an SOA workbook, or both.', status=400)
    found = []
    with db.connect() as c:
        dues_cents = billing.get_setting(c, 'dues_cents')
        for name, upload in uploads:
            problem = workbook_problem(upload)
            if problem:
                return _page(req, problem=problem, status=400)
            try:
                found += prepaid.read_file(upload.data, _short_name(upload.filename), dues_cents)
            except UserError as error:
                return _page(req, problem=f'{_short_name(upload.filename)}: {error}', status=400)
        suggestions, unmatched, old = prepaid.suggest(c, found)
        phase_accounts = _phase_accounts(c, {line.phase for line in unmatched})
    return req.page(TITLE, _review(req, suggestions, unmatched, old, phase_accounts, len(found)), active='accounts', live=False)


def _phase_accounts(c, phases):
    """{phase code: [(account id, 'name · account no.')]} for choosing the homeowner of a line no name matched."""
    chosen = {}
    for phase in phases:
        chosen[phase] = [(row['id'], f"{row['name']} · {row['account_no']}") for row in c.all(
            "SELECT a.id, a.name, a.account_no FROM accounts a JOIN phases p ON p.id = a.phase_id WHERE p.code = ? "
            "AND a.is_hidden = 0 AND a.archived_status = '' ORDER BY a.name", (phase,))]
    return chosen


def _review(req, suggestions, unmatched, old, phase_accounts, lines_read):
    ticked = [s for s in suggestions if s.is_ticked]
    back_cents = sum(ch['amount_cents'] for s in ticked for ch in s.take_back)
    back_count = sum(len(s.take_back) for s in ticked)
    by_phase = {}
    for suggestion in suggestions:
        by_phase.setdefault(suggestion.account['phase'] or '', []).append(suggestion)
    phases = [ui.section(f'Phase {phase or "not set"} ({len(rows):,}, {sum(s.is_ticked for s in rows):,} ticked)', ui.join([
        ui.raw('<div class="dense-table">'),
        ui.table(['Save', 'Account no.', 'Homeowner', 'Paid until', 'What the file says', 'Check', 'Taken back on save'],
                 [_suggestion_row(s) for s in rows]),
        ui.raw('</div>')])) for phase, rows in sorted(by_phase.items())]
    loose = [_unmatched_row(index, line, phase_accounts.get(line.phase, [])) for index, line in enumerate(unmatched)]
    fields = ui.join([
        *(phases or [ui.notice('No homeowner of the files was found in the system.', 'info')]),
        ui.section(f'Lines that matched no homeowner ({len(unmatched):,})', ui.join([
            ui.raw('<div class="dense-table">'),
            ui.table(['Save', 'Homeowner', 'Paid until', 'What the file says'], loose),
            ui.raw('</div>')]),
            lead='The name on the list is written another way in the system, or two homeowners share it. Choose the homeowner to save '
                 'one; the closest names are listed first.') if unmatched else '',
        ui.notice(f'{old:,} more line{"s" if old != 1 else ""} matched no homeowner but {"end" if old != 1 else "ends"} before the '
                  'first month the system charged, so nothing would change for them.', 'info') if old else '',
        ui.section('Add homeowners who are not in the files', ui.join([
            ui.raw('<div class="dense-table">'),
            ui.table(['Account no.', 'Paid until', 'Where it is written'], [_added_row(index) for index in range(ADDED_ROWS)]),
            ui.raw('</div>')]),
            lead='A homeowner who paid ahead but is not on the list: type the account number and the last month paid. Empty rows are '
                 'left out.'),
        ui.reason('Why are they saved?', hint='Required. For example: Monthly Due Payers 2026, checked with Gemma.'),
    ])
    confirm = (f'Save the ticked homeowners? As suggested, {back_count:,} dues charge{"s" if back_count != 1 else ""} '
               f'({format_pesos(back_cents)}) already on statements {"are" if back_count != 1 else "is"} taken back.')
    return ui.join([
        ui.heading('Check the months before saving', f'{lines_read:,} lines read: {len(suggestions):,} homeowners found, '
                   f'{len(ticked):,} ticked. Nothing is saved yet.', crumbs=[CRUMBS[0], (TITLE, PAGE), 'Check the months']),
        ui.notice('Check each month against what the file says. A year that is not written is guessed; the notes say so. Untick '
                  'anyone you are not sure of. Dues charged by a receipt in the system are never taken back.', 'warn'),
        ui.raw('<div class="wide">'), ui.form(PAGE, req.user['csrf'], fields, 'Save the ticked homeowners', confirm=confirm), ui.raw('</div>'),
    ])


def _added_row(index):
    key = f'n{index}'
    return [ui.raw(f'<input type="hidden" name="row[]" value="{key}"><input type="text" name="number_{key}" autocomplete="off" '
                   f'aria-label="Account no., added row {index + 1}" placeholder="1D-0104">'),
            _month_input(key, '', f'added row {index + 1}'),
            ui.raw(f'<input type="text" name="note_{key}" maxlength="{prepaid.MAX_NOTE}" autocomplete="off" '
                   f'aria-label="Where it is written, added row {index + 1}" placeholder="OR 89652">')]


def _suggestion_row(suggestion):
    account, key = suggestion.account, suggestion.account['id']
    tick = ' checked' if suggestion.is_ticked else ''
    note = '; '.join(_source_words(line) for line in suggestion.found)[:prepaid.MAX_NOTE]
    hidden = (f'<input type="hidden" name="row[]" value="{ui.esc(key)}"><input type="hidden" name="account_{ui.esc(key)}" '
              f'value="{ui.esc(key)}"><input type="hidden" name="note_{ui.esc(key)}" value="{ui.esc(note)}">')
    take_back = (ui.join([ui.raw(f'<span class="trace-step">{ui.esc(prepaid.month_words(ch["period"]))}: '
                                 f'{ui.esc(format_pesos(ch["amount_cents"]))}</span>') for ch in suggestion.take_back])
                 if suggestion.take_back else 'Nothing')
    return [ui.raw(f'{hidden}<input class="tick" type="checkbox" name="pick_{ui.esc(key)}" value="yes"{tick} '
                   f'aria-label="Save {ui.esc(account["account_no"])}">'),
            account['account_no'], account['name'], _month_input(key, suggestion.until, account['account_no']),
            _found_cell(suggestion.found), ui.join([ui.raw(f'<span class="trace-step">{ui.esc(n)}</span>') for n in suggestion.notes]),
            take_back]


def _unmatched_row(index, line, choices):
    key = f'u{index}'
    choices = sorted(choices, key=lambda choice: -prepaid.closeness(line.name, choice[1].rsplit(' · ', 1)[0]))
    options = ''.join(f'<option value="{ui.esc(value)}">{ui.esc(label)}</option>' for value, label in choices)
    choose = (f'<input type="hidden" name="row[]" value="{key}"><input type="hidden" name="note_{key}" '
              f'value="{ui.esc(_source_words(line)[:prepaid.MAX_NOTE])}">'
              f'<select name="account_{key}" aria-label="Homeowner for {ui.esc(line.name)}"><option value="">Choose ...</option>{options}</select>'
              f'<span class="trace-step">In the file: {ui.esc(line.name)}, phase {ui.esc(line.phase)}</span>')
    return [ui.raw(f'<input class="tick" type="checkbox" name="pick_{key}" value="yes" aria-label="Save this line">'), ui.raw(choose),
            _month_input(key, line.until, line.name), _found_cell([line])]


def _month_input(key, until, who):
    return ui.raw(f'<input type="month" name="until_{ui.esc(key)}" value="{ui.esc(until)}" aria-label="Dues paid until, {ui.esc(who)}">')


def _found_cell(lines):
    parts = []
    for line in lines:
        extra = ', '.join(part for part in (f'OR {line.receipt}' if line.receipt else '', line.paid_on) if part)
        parts.append(f'<span class="trace-step"><strong>{ui.esc(line.text)}</strong>{" (" + ui.esc(extra) + ")" if extra else ""}</span>'
                     f'<span class="trace-step" title="{ui.esc(line.file)}">{ui.esc(line.source)}, {ui.esc(line.where)}</span>')
    return ui.raw(''.join(parts))


def _source_words(line):
    extra = f', OR {line.receipt}' if line.receipt else ''
    return f'{line.source}: {line.text}{extra}'


@route('POST', PAGE, roles=EDIT_ROLES, reason=True)
def save_batch(req, c):
    keys = req.form_lists.get('row[]', [])
    if len(keys) > MAX_ROWS:
        raise UserError(f'At most {MAX_ROWS:,} lines can be saved at once.')
    picked, seen = [], set()
    for key in keys:
        account_id = _picked_account(c, req, key)
        if account_id is None:
            continue
        if account_id in seen:
            raise UserError('The same homeowner is ticked twice. Untick one of the lines.')
        seen.add(account_id)
        picked.append((account_id, _through(req.form.get(f'until_{key}', '')), req.form.get(f'note_{key}', '')))
    if not picked:
        return Redirect(PAGE, ('info', 'No homeowner was ticked, so nothing was saved.'))
    reason = req.text('reason', 'Reason', limit=ui.REASON_MAX)
    saved, taken_back = _save_all(c, req.user, picked, reason)
    return Redirect(PAGE, ('success', _done_words(saved, taken_back)))


def _picked_account(c, req, key):
    """The account id a row asks to save, None when the row is not ticked (or, an added row, left empty)."""
    if key.startswith('n'):  # added rows; account ids are hex UUIDs, never 'n' or 'u'
        number = req.form.get(f'number_{key}', '').strip().upper()
        if not number:
            return None
        account = c.one('SELECT id FROM accounts WHERE UPPER(account_no) = ? AND is_hidden = 0', (number,))
        if account is None:
            raise UserError(f'No homeowner has the account number {number}.')
        return account['id']
    if req.form.get(f'pick_{key}') != 'yes':
        return None
    account_id = req.form.get(f'account_{key}', '').strip()
    if not account_id:
        raise UserError('A ticked line has no homeowner chosen. Choose the homeowner or untick the line.')
    return account_id


@route('POST', f'{PAGE}/one', roles=EDIT_ROLES, reason=True)
def save_one(req, c):
    number = req.text('account_no', 'Account no.', limit=40).upper()
    account = c.one('SELECT id FROM accounts WHERE UPPER(account_no) = ? AND is_hidden = 0', (number,))
    if account is None:
        raise UserError(f'No homeowner has the account number {number}.')
    until = req.form.get('until', '').strip()
    through = _through(until) if until else ''
    saved, taken_back = _save_all(c, req.user, [(account['id'], through, req.form.get('note', ''))],
                                  req.text('reason', 'Reason', limit=ui.REASON_MAX))
    if not saved:
        return Redirect(PAGE, ('info', 'That homeowner already had this month. Nothing was changed.'))
    return Redirect(PAGE, ('success', _done_words(saved, taken_back)))


def _through(dues_month):
    """The billing month from a dues month the page sent (YYYY-MM); a typed or stale value is refused."""
    if not cashier.is_dues_month(dues_month.strip()):
        raise UserError('A ticked line has no month of dues paid. Choose the month or untick the line.')
    return prepaid.to_period(dues_month.strip())


def _save_all(c, user, picked, reason):
    """Save every (account, billing month, note); drafts of the covered months lose their dues line at once."""
    saved, taken_back, settings = 0, [], statements.office_settings(c)
    for account_id, through, note in picked:
        result = prepaid.save(c, user, account_id, through, note, reason)
        if result is None:
            continue
        saved += 1
        taken_back += result
        if through:
            for bill in c.all("SELECT id, period, detail FROM bills WHERE account_id = ? AND status = 'draft' AND period <= ?",
                              (account_id, through)):
                if json.loads(bill['detail']).get('dues_months') == 1:
                    refresh_draft(c, bill['id'], plan_for(c, bill['period']), settings, dues_months=0)
    return saved, taken_back


def _done_words(saved, taken_back):
    back = (f' {len(taken_back):,} dues charge{"s" if len(taken_back) != 1 else ""} taken back '
            f'({format_pesos(sum(ch["amount_cents"] for ch in taken_back))}).') if taken_back else ''
    return f'Saved {saved:,} homeowner{"s" if saved != 1 else ""}.{back}'
