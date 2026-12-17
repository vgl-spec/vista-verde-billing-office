"""Homeowners > Dues paid before the system (prepaid.py): read the office's Monthly Due Payers list and SOA workbooks,
let a person check every month, then save the ticked homeowners in one batch. Reading saves nothing and keeps no file."""
import json

from .. import UserError, audit, billing, cashier, db, prepaid, statements, ui
from ..http import MAX_BODY_UPLOAD, Redirect, route
from ..importer import workbook
from ..money import format_pesos
from .accounts import EDIT_ROLES, next_account_numbers
from .cycle import plan_for, refresh_draft
from .importer import _short_name, workbook_problem

PAGE = '/accounts/dues-paid-before'
TITLE = 'Dues paid before the system'
CRUMBS = [('Homeowners', '/accounts'), TITLE]
UPLOADS = {'payers_list': 'Monthly Due Payers list (.xlsx)', 'statements': 'SOA workbook (.xlsx)'}
MAX_ROWS = 2000
ADDED_ROWS = 5         # blank rows on the check page for homeowners the files do not name
NEW = 'new'            # a line saved as a new homeowner who pays monthly dues only (never an account id: those are hex)
CLOSE_NAME = 0.85      # a homeowner this alike may be the same person written another way: a person chooses, nothing is ticked
ALL_PHASES = 'all'
NEWCOMER_LEAD = ('No homeowner of the system has these names. Most pay monthly dues only (no HOA water), so they were never in the '
                 'water workbooks: "Add as a new homeowner" gives them an account with monthly dues only (no reading, no water bill, '
                 'no dues charged). When the name is a homeowner written another way, choose that homeowner instead; the closest '
                 'names are listed first. Names paid only before the system began, and names that share a surname with a '
                 'homeowner of the phase, are not ticked.')


@route('GET', PAGE, roles=EDIT_ROLES)
def prepaid_page(req):
    return _page(req)


def _page(req, *, problem='', status=200, phase=ALL_PHASES):
    with db.connect() as c:
        saved = prepaid.prepaid_accounts(c)
        phase_codes = _phase_codes(c)
    read_form = ui.form(f'{PAGE}/read', req.user['csrf'], ui.join([
        ui.select('Phase to check', 'phase', [(ALL_PHASES, 'All phases'), *((code, f'Phase {code}') for code in phase_codes)],
                  value=phase, hint='Each person checks their own phase: only its homeowners are shown, and only they are saved.'),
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
    phase = req.form.get('phase', ALL_PHASES).strip() or ALL_PHASES
    uploads = [(name, req.files.get(name)) for name in UPLOADS]
    uploads = [(name, upload) for name, upload in uploads if upload is not None and upload.data]
    with db.connect() as c:
        known_phases = set(_phase_codes(c))
    if phase != ALL_PHASES and phase not in known_phases:   # fail closed: an unknown phase never shows everyone
        return _page(req, problem='Choose a phase from the list.', status=400)
    if not uploads:
        return _page(req, problem='Choose the Monthly Due Payers list, an SOA workbook, or both.', status=400, phase=phase)
    found = []
    with db.connect() as c:
        dues_cents = billing.get_setting(c, 'dues_cents')
        for name, upload in uploads:
            problem = workbook_problem(upload)
            if problem:
                return _page(req, problem=problem, status=400, phase=phase)
            try:
                found += prepaid.read_file(upload.data, _short_name(upload.filename), dues_cents)
            except UserError as error:
                return _page(req, problem=f'{_short_name(upload.filename)}: {error}', status=400, phase=phase)
        suggestions, newcomers = prepaid.suggest(c, found)
        if phase != ALL_PHASES:
            suggestions = [s for s in suggestions if s.account['phase'] == phase]
            newcomers = [n for n in newcomers if n.phase == phase]
        phase_accounts = _phase_accounts(c, {newcomer.phase for newcomer in newcomers})
    review = _review(req, suggestions, newcomers, phase_accounts, known_phases, len(found), phase)
    return req.page(TITLE, review, active='accounts', live=False)


def _phase_codes(c):
    return [row['code'] for row in c.all('SELECT code FROM phases ORDER BY code')]


def _phase_accounts(c, phases):
    """{phase code: [(account id, 'name · account no.')]} for choosing the homeowner of a line no name matched."""
    chosen = {}
    for phase in phases:
        chosen[phase] = [(row['id'], f"{row['name']} · {row['account_no']}") for row in c.all(
            "SELECT a.id, a.name, a.account_no FROM accounts a JOIN phases p ON p.id = a.phase_id WHERE p.code = ? "
            "AND a.is_hidden = 0 AND a.archived_status = '' ORDER BY a.name", (phase,))]
    return chosen


def _review(req, suggestions, newcomers, phase_accounts, known_phases, lines_read, phase=ALL_PHASES):
    ticked = [s for s in suggestions if s.is_ticked]
    by_phase = {}
    for suggestion in suggestions:
        by_phase.setdefault(suggestion.account['phase'] or '', []).append(suggestion)
    phases = [ui.section(f'Phase {code or "not set"}: found in the system ({len(rows):,}, {sum(s.is_ticked for s in rows):,} ticked)',
                         ui.join([
        ui.raw('<div class="dense-table">'),
        ui.table(['Save', 'Account no.', 'Homeowner', 'Water from the HOA', 'Paid until', 'What the file says', 'Check', 'Taken back on save'],
                 [_suggestion_row(s) for s in rows]),
        ui.raw('</div>')])) for code, rows in sorted(by_phase.items())]
    # Keys u0, u1 ... number the newcomers across every phase, so each row's fields stay unique in the one form.
    loose_by_phase = {}
    for index, newcomer in enumerate(newcomers):
        loose_by_phase.setdefault(newcomer.phase, []).append(
            _newcomer_row(index, newcomer, phase_accounts.get(newcomer.phase, []), newcomer.phase in known_phases))
    loose = [ui.section(f'Phase {code or "not written"}: not in the system ({len(rows):,}, '
                        f'{sum(is_ticked for _, is_ticked in rows):,} ticked)', ui.join([
        ui.raw('<div class="dense-table">'),
        ui.table(['Save', 'Name in the file', 'Save as', 'Paid until', 'What the file says'], [cells for cells, _ in rows]),
        ui.raw('</div>')]), lead=NEWCOMER_LEAD if number == 0 else '') for number, (code, rows) in enumerate(sorted(loose_by_phase.items()))]
    fields = ui.join([
        *(phases or [ui.notice('No homeowner of the files was found in the system.', 'info')]),
        *loose,
        ui.section('Add homeowners who are not in the files', ui.join([
            ui.raw('<div class="dense-table">'),
            ui.table(['Account no.', 'Paid until', 'Where it is written'], [_added_row(index) for index in range(ADDED_ROWS)]),
            ui.raw('</div>')]),
            lead='A homeowner who paid ahead but is not on the list: type the account number and the last month paid. Empty rows are '
                 'left out.'),
        ui.reason('Why are they saved?', hint='Required. For example: Monthly Due Payers 2026, checked with Gemma.'),
    ])
    # No total here: the person unticks lines after the page is drawn, so a count written now would be wrong
    # (2026-12-17: the box said 37 charges while the 25 still ticked were saved).
    confirm = 'Save the ticked homeowners? For each ticked line, the dues in "Taken back on save" are taken back.'
    which = f'Phase {phase}' if phase != ALL_PHASES else 'All phases'
    return ui.join([
        ui.heading('Check the months before saving', f'{which}. {lines_read:,} lines read: {len(suggestions):,} homeowners found, '
                   f'{len(ticked):,} ticked, {len(newcomers):,} names not in the system. Nothing is saved yet.',
                   crumbs=[CRUMBS[0], (TITLE, PAGE), 'Check the months']),
        ui.notice('Check each month against what the file says. A year that is not written is guessed; the notes say so. Untick '
                  'anyone you are not sure of. Dues charged by a receipt in the system are never taken back. A search only hides '
                  'rows: a ticked row is still saved.', 'warn'),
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
            account['account_no'], account['name'], _water_words(account), _month_input(key, suggestion.until, account['account_no']),
            _found_cell(suggestion.found), ui.join([ui.raw(f'<span class="trace-step">{ui.esc(n)}</span>') for n in suggestion.notes]),
            take_back]


def _newcomer_row(index, newcomer, choices, is_known_phase):
    key = f'u{index}'
    ranked = sorted(((prepaid.closeness(newcomer.name, label.rsplit(' · ', 1)[0]), value, label) for value, label in choices), reverse=True)
    is_close = bool(ranked) and ranked[0][0] >= CLOSE_NAME
    closest = ranked[0][2] if ranked else ''
    # The list writes a household its own way ("SURNAME, HUSBAND / WIFE", the tenant instead of the owner): a homeowner of
    # the phase with the same surname is likely the same home (2026-12-17: 17 of 82 unmatched names), so it is listed
    # first and the line is never ticked as new.
    surname = _surname(newcomer.name)
    kin = [label for _, _, label in ranked if surname and _surname(label.rsplit(' · ', 1)[0]) == surname]
    ranked.sort(key=lambda item: (surname != '' and _surname(item[2].rsplit(' · ', 1)[0]) == surname, item[0]), reverse=True)
    is_new = is_known_phase and not is_close and not kin
    adding = (f'<option value="{NEW}"{" selected" if is_new else ""}>Add as a new homeowner (monthly dues only)</option>'
              if is_known_phase else '')
    options = ''.join(f'<option value="{ui.esc(value)}">{ui.esc(label)}</option>' for _, value, label in ranked)
    is_ticked = is_new and not newcomer.is_old and bool(newcomer.until)
    tick = ' checked' if is_ticked else ''
    notes = [f'In the file: phase {newcomer.phase or "not written"}']
    if not is_known_phase:
        notes.append('This phase is not in the system: choose the homeowner')
    if is_close:
        notes.append(f'A homeowner has a close name: {closest}. Check before adding a new one')
    elif kin:
        notes.append(f'Same surname as {kin[0]}' + (f' and {len(kin) - 1:,} more' if len(kin) > 1 else '') +
                     '. Choose the homeowner, or "Add as a new homeowner" if it is another home')
    if newcomer.is_old:
        notes.append('Paid only for months before the system began')
    choose = (f'<input type="hidden" name="row[]" value="{key}"><input type="hidden" name="note_{key}" '
              f'value="{ui.esc("; ".join(_source_words(line) for line in newcomer.found)[:prepaid.MAX_NOTE])}">'
              f'<input type="hidden" name="name_{key}" value="{ui.esc(newcomer.name)}">'
              f'<input type="hidden" name="phase_{key}" value="{ui.esc(newcomer.phase)}">'
              f'<select name="account_{key}" aria-label="Save {ui.esc(newcomer.name)} as"><option value="">Choose ...</option>'
              f'{adding}{options}</select>')
    cells = [ui.raw(f'<input class="tick" type="checkbox" name="pick_{key}" value="yes"{tick} aria-label="Save {ui.esc(newcomer.name)}">'),
             ui.join([ui.raw(f'<strong>{ui.esc(newcomer.name)}</strong>'),
                      *(ui.raw(f'<span class="trace-step">{ui.esc(note)}</span>') for note in notes)]),
             ui.raw(choose), _month_input(key, newcomer.until, newcomer.name), _found_cell(newcomer.found)]
    return cells, is_ticked


def _surname(name):
    """The family name as the office writes it: before the comma ("DELA CRUZ, JUAN"), '' when there is no comma."""
    family, comma, _ = name.partition(',')
    return ' '.join(prepaid.name_words(family)) if comma else ''


def _water_words(account):
    if not account.get('on_water'):
        return 'No, monthly dues only'
    readings = account.get('readings') or 0
    return f'Yes, {readings:,} reading{"s" if readings != 1 else ""}' if readings else 'Yes, but no reading in the system'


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
        through = _through(req.form.get(f'until_{key}', ''))
        note = req.form.get(f'note_{key}', '')
        if account_id == NEW:
            picked.append((NEW, through, note, _newcomer_fields(req, key)))
            continue
        if account_id in seen:
            raise UserError('The same homeowner is ticked twice. Untick one of the lines.')
        seen.add(account_id)
        picked.append((account_id, through, note, None))
    if not picked:
        return Redirect(PAGE, ('info', 'No homeowner was ticked, so nothing was saved.'))
    reason = req.text('reason', 'Reason', limit=ui.REASON_MAX)
    added, picked = _add_newcomers(c, req.user, picked, reason)
    if len({account_id for account_id, *_ in picked}) != len(picked):
        raise UserError('The same homeowner is ticked twice. Untick one of the lines.')
    saved, taken_back = _save_all(c, req.user, [(account_id, through, note) for account_id, through, note, _ in picked], reason)
    return Redirect(PAGE, ('success', _done_words(saved, taken_back, added)))


def _newcomer_fields(req, key):
    """(phase code, name) of a line saved as a new homeowner: the file's own words, checked like a typed name."""
    name = ' '.join(req.form.get(f'name_{key}', '').split())
    if not name or len(name) > 120:
        raise UserError('A line to add as a new homeowner has no name. Read the file again.')
    return req.form.get(f'phase_{key}', '').strip(), name


def _add_newcomers(c, user, picked, reason):
    """Give every NEW line an account: a new homeowner with monthly dues only, numbered after the phase's last one. A
    homeowner of the phase with the same name (added meanwhile, or twice in the file) is used instead of a second one.
    Returns (how many were added, picked with account ids)."""
    phases = {row['code']: row for row in c.all('SELECT id, code, dues_only FROM phases')}
    numbers, in_phase, added, result = {}, {}, 0, []
    for account_id, through, note, fields in picked:
        if account_id != NEW:
            result.append((account_id, through, note, fields))
            continue
        code, name = fields
        phase = phases.get(code)
        if phase is None:
            raise UserError(f'Phase {code or "(not written)"} is not in the system. Choose the homeowner for {name}.')
        if phase['id'] not in in_phase:
            in_phase[phase['id']] = {workbook.normalize_name(row['name']): row['id'] for row in c.all(
                'SELECT id, name FROM accounts WHERE phase_id = ? AND is_hidden = 0', (phase['id'],))}
        same = in_phase[phase['id']].get(workbook.normalize_name(name))
        if same is None:
            if phase['id'] not in numbers:
                numbers[phase['id']] = next_account_numbers(c, [phase])[phase['id']]
            same = _add_dues_only_homeowner(c, user, phase, numbers[phase['id']], name, reason)
            numbers[phase['id']] = _next_number(numbers[phase['id']])
            in_phase[phase['id']][workbook.normalize_name(name)] = same
            added += 1
        result.append((same, through, note, fields))
    return added, result


def _next_number(account_no):
    prefix, digits = account_no.rsplit('-', 1)
    return f'{prefix}-{int(digits) + 1:0{len(digits)}d}'


def _add_dues_only_homeowner(c, user, phase, account_no, name, reason):
    now = db.now()
    values = {'phase_id': phase['id'], 'account_no': account_no, 'name': name, 'address': '', 'category': 'residential',
              'status': 'active', 'has_water': 0, 'notes': f'Added from the {prepaid.SOURCE_LIST} (monthly dues only).'}
    account_id = c.insert('accounts', {**values, 'created_at': now, 'updated_at': now, 'updated_by': user['id']})
    audit.log(c, user, 'account.create', 'account', account_id, None, values, reason=reason)
    return account_id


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
    if account_id != NEW and not c.scalar('SELECT 1 FROM accounts WHERE id = ? AND is_hidden = 0', (account_id,)):
        raise UserError('A ticked line names a homeowner that is not in the system. Read the file again.')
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


def _done_words(saved, taken_back, added=0):
    back = (f' {len(taken_back):,} dues charge{"s" if len(taken_back) != 1 else ""} taken back '
            f'({format_pesos(sum(ch["amount_cents"] for ch in taken_back))}).') if taken_back else ''
    new = f' {added:,} new homeowner{"s" if added != 1 else ""} with monthly dues only added.' if added else ''
    return f'Saved {saved:,} homeowner{"s" if saved != 1 else ""}.{new}{back}'
