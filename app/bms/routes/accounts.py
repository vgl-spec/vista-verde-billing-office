"""Homeowner accounts: search, add, edit and the account page with its ledger."""
import json
import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Optional
from urllib.parse import urlencode

from .. import UserError, alerts, areas, audit, billing, cashier, corrections, db, editing, ledger, statements, ui
from ..http import NotFound, Redirect, ShowPage, route
from ..money import format_pesos

READ_ROLES = ('admin', 'staff', 'cashier')
EDIT_ROLES = ('admin', 'staff')
PAGE_SIZE = 20
LEDGER_ROWS_SHOWN = 100
READING_ROWS_SHOWN = 24
CATEGORY_OPTIONS = (('residential', 'Residential'), ('commercial', 'Commercial'))
TYPE_TO_CHECK = 'check'  # list filter: the type is not certain (accounts.type_check)
WATER_ONLY = 'water_only'  # list filter: a water bill without monthly dues (accounts.has_dues)
STATUS_OPTIONS = (('active', 'Active'), ('disconnected', 'Disconnected'), ('closed', 'Closed'))
# accounts.has_dues = 0 is the opposite: a water bill without dues (club houses, HOA offices, 2026-12-19).
# accounts.has_water: a homeowner who pays only monthly dues gets no reading, no water bill and no dues charge (office, 2026-12-12).
WATER_OPTIONS = (('yes', 'Yes: meter reading and water bill'), ('no', 'No: monthly dues and misc only'))
# The edit form's fields, for locking, versions and the merge (editing.py).
EDIT_FIELDS = {'account_no': 'Account number', 'name': 'Name', 'address': 'Address', 'category': 'Type',
               'has_water': 'Water from the HOA', 'water_source': 'Water source', 'former_owner': 'Former owner', 'notes': 'Notes',
               'status': 'Status'}
STATUS_PILLS = {'active': 'success', 'disconnected': 'warn', 'closed': 'neutral'}
KIND_LABELS = {
    'water': 'Water', 'dues': 'Monthly dues', 'penalty': 'Penalty', 'system_loss': 'System loss',
    'other': 'Other charge', 'opening': 'Opening balance', 'payment': 'Payment', 'reversal': 'Reversal',
    'adjustment': 'Adjustment',
}
# Sortable list columns: column index -> public key, and key -> SQL (whitelist; nothing else reaches ORDER BY).
LIST_SORT_COLUMNS = {0: 'account', 1: 'name', 2: 'address', 3: 'phase', 4: 'type', 5: 'status', 6: 'balance'}
LIST_ORDER = {
    'account': 'a.account_no', 'name': 'LOWER(a.name)', 'address': 'LOWER(a.address)', 'phase': 'p.code',
    'type': 'a.category', 'status': 'a.status',
    # The full expression, not the column alias: Postgres does not allow an alias inside an ORDER BY expression.
    'balance': '(SELECT COALESCE(SUM(l.amount_cents), 0) FROM ledger_entries l WHERE l.account_id = a.id)',
}
LIKE_ESCAPE = '!'
# Homeowners people find and choose: not the system's own accounts, not archived, not deleted.
LISTED = "a.is_hidden = 0 AND a.archived_status = ''"


# --- list ------------------------------------------------------------------------------------------------------

@route('GET', '/accounts', roles=READ_ROLES)
def account_list(req):
    search = req.query.get('q', '').strip()[:80]
    status = req.list_filter('status', ('all',) + tuple(value for value, _ in STATUS_OPTIONS))
    category = req.list_filter('type', ('all', TYPE_TO_CHECK, WATER_ONLY) + tuple(value for value, _ in CATEGORY_OPTIONS))
    where, params = search_clause(search)
    where += (' AND' if where else ' WHERE') + f' {LISTED}'
    with db.connect() as c:
        phases = load_phases(c)
        phase_id = req.list_filter('phase', ('all',) + tuple(p['id'] for p in phases))
        if category == WATER_ONLY:
            where += ' AND a.has_dues = 0'
        elif category != 'all':  # a type nobody confirmed counts as neither residential nor commercial
            where += " AND a.type_check " + ('<>' if category == TYPE_TO_CHECK else '=') + " ''"
        for column, value in (('a.phase_id', phase_id), ('a.status', status), ('a.category', category)):
            if value not in ('all', TYPE_TO_CHECK, WATER_ONLY):
                where, params = where + f' AND {column} = ?', params + (value,)
        query = {k: v for k, v in (('q', search), ('phase', phase_id), ('status', status), ('type', category)) if v and v != 'all'}
        sort = ui.Sort.from_query(req.query, '/accounts' + ('?' + urlencode(query) if query else ''), LIST_SORT_COLUMNS)
        types_to_check = c.scalar(f"SELECT COUNT(*) FROM accounts a WHERE a.type_check <> '' AND {LISTED}")
        total = c.scalar(f'SELECT COUNT(*) FROM accounts a{where}', params)
        pages = max(1, math.ceil(total / PAGE_SIZE))
        page = min(max(_int_or(req.query.get('page'), 1), 1), pages)
        order_sql, order_params = sort.order(LIST_ORDER, 'LOWER(a.name), a.id', 'LOWER(a.name), a.id')
        rows = c.all(
            'SELECT a.id, a.account_no, a.name, a.address, a.category, a.type_check, a.has_dues, a.status, p.code AS phase, '
            f'CASE WHEN {billing.HAS_WATER} THEN 1 ELSE 0 END AS on_water '
            f'FROM accounts a JOIN phases p ON p.id = a.phase_id{where} ORDER BY {order_sql} LIMIT ? OFFSET ?',
            params + order_params + (PAGE_SIZE, (page - 1) * PAGE_SIZE))
        agings = ledger.aging_by_account(c, [r['id'] for r in rows])
    table = ui.table(
        ['Account no.', 'Name', 'Address', 'Phase', 'Type', 'Status', 'To pay', 'Advance'],
        [[ui.copyable(r['account_no']), ui.copyable(r['name'], _link(f"/accounts/{r['id']}", r['name'])), r['address'], r['phase'],
          _type_cell(r), ui.pill(r['status'].title(), STATUS_PILLS[r['status']]),
          ui.money(agings[r['id']].owed_cents),
          ui.money(agings[r['id']].credit_cents) if agings[r['id']].credit_cents else '—']
         for r in rows],
        empty=('No homeowners match that search.' if query == {'q': search} else 'No homeowners match these filters.')
        if query else 'No homeowners have been added yet.',
        numeric_cols=(6, 7), sort=sort, keys=[r['id'] for r in rows])
    actions = ui.join([ui.button_link('/accounts/new', 'Add homeowner'),
                       ui.button_link('/accounts/archive', 'Archive', kind='secondary')]) if req.user['role'] in EDIT_ROLES else ''
    filters = ui.join([
        phase_field(phases, phase_id),
        ui.select('Status', 'status', [('all', 'Any status')] + list(STATUS_OPTIONS), value=status),
        ui.select('Type', 'type', [('all', 'Any type'), *CATEGORY_OPTIONS, (WATER_ONLY, 'Water only, no monthly dues'),
                                  (TYPE_TO_CHECK, 'To check')], value=category),
    ])
    body = ui.join([
        ui.heading('Homeowners', actions=actions),
        types_notice(types_to_check, req.user),
        ui.search_form('/accounts', search, label='Find a homeowner', placeholder='Name, account, address', hidden=sort.params,
                       extra=filters, filtered=bool(query)),
        table,
        ui.pagination(page, pages, '/accounts?' + urlencode({**query, **sort.params}), total=total, noun='homeowner'),
    ])
    return req.page('Homeowners', body, active='accounts', live=('accounts', 'ledger_entries', 'meters'))


def _type_cell(row):
    if not row['on_water']:
        return 'Monthly dues only'
    if row['type_check']:
        return ui.pill('Check type', 'warn')
    return row['category'].title() + ('' if row['has_dues'] else ', water only')


def types_notice(count, user):
    """How many homeowners get no water bill because nobody confirmed their type yet, with the way to the list."""
    if not count:
        return ''
    action = ui.button_link('/type-checks', 'Check types', kind='secondary') if user['role'] in EDIT_ROLES else ''
    return ui.notice(f'{count:,} homeowner{"" if count == 1 else "s"} get no water bill until the type (residential or commercial) is checked.',
                     'warn', action=action)


def phase_field(phases, value, waiting=None):
    """Phase filter built from the phases in the database, however many there are (shown even with one).

    It is a filterable drop-down (type part of a phase name, Enter picks it). `waiting` (phase id -> count)
    adds how many homeowners in each phase still need something done.
    """
    def label(name, count):
        return f'{name} ({count:,} to go)' if waiting is not None and count else name
    every = label('All phases', sum(waiting.values()) if waiting else 0)
    options = [('all', every)] + [(p['id'], label(p['name'], (waiting or {}).get(p['id'], 0))) for p in phases]
    return ui.select('Phase', 'phase', options, value=value, attrs='data-search')


def search_clause(search):
    if not search:
        return '', ()
    escaped = search.lower().replace(LIKE_ESCAPE, LIKE_ESCAPE * 2).replace('%', f'{LIKE_ESCAPE}%').replace('_', f'{LIKE_ESCAPE}_')
    pattern = f'%{escaped}%'
    # LOWER(...) LIKE works the same on SQLite and Postgres (Postgres LIKE is case-sensitive).
    clause = f" WHERE (LOWER(a.name) LIKE ? ESCAPE '{LIKE_ESCAPE}' OR LOWER(a.account_no) LIKE ? ESCAPE '{LIKE_ESCAPE}' OR LOWER(a.address) LIKE ? ESCAPE '{LIKE_ESCAPE}')"
    return clause, (pattern, pattern, pattern)


def load_phases(c, *, water=False):
    """Every phase of the village, in the office's order (1A, 1B ... 2, 3); with `water`, only the phases whose water
    comes from the HOA (not Phase 2A, which pays monthly dues only), for the reading and water pages."""
    only = ' WHERE dues_only = 0' if water else ''
    return c.all(f'SELECT id, code, name, dues_only FROM phases{only} ORDER BY code')


# --- add ---------------------------------------------------------------------------------------------------------

ACCOUNT_NO_DIGITS = 4   # 1D-0785: the office's numbers carry four digits


def next_account_numbers(c, phases):
    """{phase id: the account number after the highest one of that phase} (office, 2026-12-10: 1D-0... typed again and
    again). Only numbers written the office's way, phase code + "-" + digits, count; archived homeowners keep theirs."""
    taken = {}
    for row in c.all('SELECT phase_id, account_no FROM accounts'):
        taken.setdefault(row['phase_id'], []).append(row['account_no'])
    numbers = {}
    for phase in phases:
        prefix = f"{phase['code']}-"
        found = [no[len(prefix):] for no in taken.get(phase['id'], []) if no.startswith(prefix) and no[len(prefix):].isdigit()]
        last = max(found, key=int, default='0')
        numbers[phase['id']] = f'{prefix}{int(last) + 1:0{max(ACCOUNT_NO_DIGITS, len(last))}d}'
    return numbers


@route('GET', '/accounts/new', roles=EDIT_ROLES)
def new_account_page(req):
    with db.connect() as c:
        phases = load_phases(c)
        next_numbers = next_account_numbers(c, phases)
    fields = ui.join([
        # Nothing preselected: a new homeowner must never land in the first phase of the list by accident.
        # data-next-numbers: app.js puts the phase's next account number in the box when a phase is chosen.
        ui.select('Phase', 'phase_id', [('', 'Choose the phase'), *((p['id'], p['name']) for p in phases)],
                  attrs=f"data-next-numbers='{json.dumps(next_numbers)}'"),
        ui.field('Account number', 'account_no', hint='Filled with the next number of the phase when you choose it. Change it when the '
                                                      'Excel sheet uses another number.'),
        _shared_fields({}),
        ui.field('Meter number', 'meter_no', required=False),
        ui.field('Starting meter reading', 'start_reading', required=False, hint='Needed only when a meter number is entered.', attrs='inputmode="decimal"'),
        ui.remarks(),
    ])
    body = ui.heading('Add homeowner', crumbs=[('Homeowners', '/accounts'), 'Add homeowner']) + ui.form('/accounts/new', req.user['csrf'], fields, 'Save homeowner',
                                                  secondary=ui.button_link('/accounts', 'Cancel', kind='secondary'))
    return req.page('Add homeowner', body, active='accounts', live=False)


@route('POST', '/accounts/new', roles=EDIT_ROLES)
def create_account(req, c):
    phases = {row['id']: row for row in c.all('SELECT id, dues_only FROM phases')}
    phase_id = req.choice('phase_id', list(phases), 'phase')
    values = _read_account_fields(req)
    if phases[phase_id]['dues_only']:   # Phase 2A: nobody there gets HOA water, whatever was chosen
        values['has_water'] = 0
    meter_no = req.text('meter_no', 'Meter number', limit=40, required=False)
    start_reading = req.reading('start_reading', 'Starting meter reading') if req.form.get('start_reading', '').strip() else None
    if start_reading is not None and not meter_no:
        raise UserError('Enter the meter number too, or clear the starting reading.')
    if meter_no and not values['has_water']:
        raise UserError('A homeowner who pays monthly dues only has no meter. Clear the meter number, or choose Yes for water.')
    if c.scalar('SELECT 1 FROM accounts WHERE phase_id = ? AND account_no = ?', (phase_id, values['account_no'])):
        raise UserError(f"Account number {values['account_no']} is already used in this phase.")
    now = db.now()
    account_id = c.insert('accounts', {
        'phase_id': phase_id, **values, 'status': 'active',
        'created_at': now, 'updated_at': now, 'updated_by': req.user['id'],
    })
    if meter_no:
        c.insert('meters', {'account_id': account_id, 'meter_no': meter_no, 'start_reading': start_reading})
    audit.log(c, req.user, 'account.create', 'account', account_id, None,
              {**values, 'phase_id': phase_id, 'status': 'active', 'meter_no': meter_no, 'start_reading': start_reading})
    return Redirect(f'/accounts/{account_id}', ('success', f"{values['name']} was added."))


# --- edit --------------------------------------------------------------------------------------------------------

@route('GET', '/accounts/{id}/edit', roles=EDIT_ROLES)
def edit_account_page(req):
    with db.connect() as c:
        account = _load_account(c, req.params['id'])
    refuse_archived(account)
    holder = editing.acquire('accounts', account['id'], req.user)
    fields = ui.join([ui.facts([('Phase', account['phase_name'])]), ui.field('Account number', 'account_no', value=account['account_no']),
                      _shared_fields(account), ui.select('Status', 'status', STATUS_OPTIONS, value=account['status'])])
    crumbs = [('Homeowners', '/accounts'), (account['name'], f"/accounts/{account['id']}"), 'Edit details']
    heading = ui.heading(f"Edit {account['name']}", crumbs=crumbs)
    if holder:  # someone else is editing: show the details, read-only, until they are done
        banner = editing.lock_banner(holder, 'accounts', account['id'], can_take_over=req.user['role'] == 'admin',
                                     csrf=req.user['csrf'], back=f"/accounts/{account['id']}/edit")
        body = heading + banner + ui.raw('<fieldset class="locked-fields" disabled>') + fields + ui.raw('</fieldset>')
        return req.page('Edit homeowner', body, active='accounts', live=False)
    form_fields = ui.join([fields, editing.version_fields(account['version'], _edit_text(account)),
                           editing.lock_marker('accounts', account['id']), ui.reason('Why is it being changed?', hint=(
                               'Required. For example: new owner per deed of sale; commercial since November.'))])
    body = heading + ui.form(f"/accounts/{account['id']}/edit", req.user['csrf'], form_fields, 'Save changes',
                             secondary=ui.button_link(f"/accounts/{account['id']}", 'Cancel', kind='secondary'))
    return req.page('Edit homeowner', body, active='accounts', live=False)


def _edit_text(account):
    """The record as the edit form shows it (raw form text), for the merge."""
    return ({name: account[name] or '' for name in EDIT_FIELDS} | {'category': _type_choice(account)[1]}
            | {'has_water': 'yes' if account['has_water'] else 'no'})


@route('POST', '/accounts/{id}/edit', roles=EDIT_ROLES, reason=True)
def update_account(req, c):
    account = _load_account(c, req.params['id'])
    refuse_archived(account)
    other = editing.holder_other_than(c, 'accounts', account['id'], req.user)
    if other:
        raise UserError(f"{other['user_name']} is editing this homeowner now, so your changes were not saved. "
                        'Open it again when they are done.')
    version = editing.posted_version(req)
    if version is None:
        raise UserError('This page is out of date. Open the homeowner again, then make your change.')
    kept, who = [], ''
    if version != account['version']:  # saved by someone else since this form was drawn: merge field by field
        conflicts, kept = editing.merge_form(req, _edit_text(account), EDIT_FIELDS)
        who, when = editing.last_change(c, 'account', account['id'])
        if conflicts:
            raise ShowPage('Edit homeowner', editing.resolver_page(
                req, title=f"Edit {account['name']}: choose what to keep",
                crumbs=[('Homeowners', '/accounts'), (account['name'], f"/accounts/{account['id']}"), 'Choose what to keep'],
                action=f"/accounts/{account['id']}/edit", labels=EDIT_FIELDS, conflicts=conflicts,
                saved_text=_edit_text(account), version=account['version'], who=who, when=when,
                cancel=f"/accounts/{account['id']}"), active='accounts')
    new_values = {**_read_account_fields(req, account), 'status': req.choice('status', [s for s, _ in STATUS_OPTIONS], 'status')}
    if account['phase_dues_only']:
        new_values['has_water'] = 0
    if not new_values['has_water'] and not account['has_dues']:
        raise UserError('This homeowner is set to water only, without monthly dues. Press “Charge monthly dues” on its page first.')
    changes = {name: value for name, value in new_values.items() if account[name] != value}
    target = f"/accounts/{account['id']}"
    editing.release(c, 'accounts', account['id'], req.user)
    if not changes:
        return Redirect(target, ('info', 'Nothing was changed.' + editing.kept_note(kept, EDIT_FIELDS, who)))
    if 'account_no' in changes and c.scalar(
            'SELECT 1 FROM accounts WHERE phase_id = ? AND account_no = ? AND id <> ?',
            (account['phase_id'], changes['account_no'], account['id'])):
        raise UserError(f"Account number {changes['account_no']} is already used in this phase.")
    if not c.update('accounts', account['id'], {**changes, 'updated_at': db.now(), 'updated_by': req.user['id']},
                    expected_version=account['version']):
        raise UserError('Someone saved this homeowner at the same moment. Open it again to see their change.')
    dropped = _drop_water_drafts(c, account['id'], req.text('reason', 'Reason', limit=ui.REASON_MAX)) if changes.get('has_water') == 0 else 0
    if changes.keys() & {'category', 'type_check'}:     # residential and commercial have different rates
        # NOTE: cycle imports this module, so it is imported here, when a type is saved.
        from .cycle import refresh_drafts
        refresh_drafts(c, account_id=account['id'])
    audit.log(c, req.user, 'account.update', 'account', account['id'],
              {name: account[name] for name in changes}, {**changes, **({'drafts_discarded': dropped} if dropped else {})})
    alerts.sync_type_checks(c)
    discarded = ' Its draft water bill was discarded.' if dropped else ''
    return Redirect(target, ('success', 'Changes saved.' + discarded + editing.kept_note(kept, EDIT_FIELDS, who)))


# --- water connection: one press and a reason, without the edit form (office, 2026-12-12) ------------------------

@dataclass(frozen=True)
class Connection:
    button: str
    changes: dict       # the account columns it sets
    what: str           # what happens, before it is saved
    done: str


CONNECTIONS = {
    'disconnected': Connection('Disconnect water', {'status': 'disconnected'},
                               'No more meter reading and no new water bill. What is owed stays owed and can be paid. A draft bill already '
                               'made stays, so the water used before today can still be billed. Monthly dues, if any, go on: they are '
                               'charged when you press Reconnect water.', 'Water disconnected.'),
    'active': Connection('Reconnect water', {'status': 'active'},
                         'The homeowner is active again: back on the reading sheet and the water bills.', 'Water reconnected.'),
    'dues_only': Connection('Switch to monthly dues only', {'has_water': 0, 'status': 'active'},
                            'The homeowner stays active with monthly dues and misc fees only: no meter reading, no notice, no water bill, and '
                            'no dues are charged by a statement. A draft water bill is discarded. What is owed stays owed and can be paid.',
                            'Now monthly dues and misc only.'),
    'water_only': Connection('Switch to water only', {'has_dues': 0},
                             'The homeowner keeps the meter reading and the water bill, but no monthly dues are charged from now on. A draft '
                             'SOA loses its monthly dues at once; an SOA already issued stays as it is.', 'Now water only, no monthly dues.'),
    'with_dues': Connection('Charge monthly dues', {'has_dues': 1},
                            'Monthly dues are charged with the water bill again, starting with the draft SOA if there is one. Months already '
                            'passed are not charged.', 'Monthly dues are charged again.'),
    'water': Connection('Give HOA water', {'has_water': 1, 'status': 'active'},
                        'The homeowner gets HOA water: on the reading sheet and the water bills from now on.', 'Now with HOA water.'),
}


def connection_choices(account):
    """The changes that make sense from where the homeowner is now."""
    if account['phase_dues_only'] or account['status'] == 'closed':
        return ()
    if not account['has_water']:
        return ('water',)
    connect = 'active' if account['status'] == 'disconnected' else 'disconnected'
    return (connect, 'water_only', 'dues_only') if account['has_dues'] else (connect, 'with_dues')


@route('GET', '/accounts/{id}/connection', roles=EDIT_ROLES)
def connection_page(req):
    key = req.query.get('to', '')
    with db.connect() as c:
        account = _load_account(c, req.params['id'])
        dues_off = dues_while_off(c, account['id']) if key == 'active' and account['has_dues'] else None
        dues_owed = cashier.still_owed(c, account['id'], 'dues') if key == 'water_only' else 0
    refuse_archived(account)
    target = f"/accounts/{account['id']}"
    if key not in CONNECTIONS:
        raise NotFound('That change is not known.')
    change = CONNECTIONS[key]
    if key not in connection_choices(account):
        raise UserError('This homeowner is already changed. Open the homeowner again to see it.')
    fields = ui.join([ui.raw(f'<input type="hidden" name="to" value="{ui.esc(key)}">'), editing.version_fields(account['version'], {}),
                      _dues_while_off_fields(dues_off) if dues_off else '',
                      ui.checkbox(f'Take off the monthly dues still owed, {format_pesos(dues_owed)}', 'clear_dues', checked=True,
                                  hint='Untick it if those months must still be paid.') if dues_owed else '',
                      ui.reason('Why?', hint='Required. For example: moved out; unpaid 3 months; club house, no dues.')])
    # data-sum: app.js shows and sends the months only while their box is ticked (data-if).
    body = ui.join([
        ui.heading(f"{change.button}: {account['name']}", f"Account {account['account_no']} · {account['address']}",
                   crumbs=[('Homeowners', '/accounts'), (account['name'], target), change.button]),
        ui.notice(change.what, 'warn'),
        ui.well(ui.form(f'{target}/connection', req.user['csrf'], fields, change.button, attrs='data-sum',
                        secondary=ui.button_link(target, 'Cancel', kind='secondary')))])
    return req.page(change.button, body, active='accounts', live=False)


@route('POST', '/accounts/{id}/connection', roles=EDIT_ROLES, reason=True)
def change_connection(req, c):
    """The version the page was opened with is the once-only guard: a second press, or a page another person has passed,
    changes nothing."""
    account = _load_account(c, req.params['id'])
    refuse_archived(account)
    target = f"/accounts/{account['id']}"
    key = req.choice('to', list(CONNECTIONS), 'change')
    change = CONNECTIONS[key]
    other = editing.holder_other_than(c, 'accounts', account['id'], req.user)
    if other:
        raise UserError(f"{other['user_name']} is editing this homeowner now. Try again when they are done.")
    if key not in connection_choices(account):
        return Redirect(target, ('info', 'Nothing was changed: this homeowner is already like that.'))
    changes = {name: value for name, value in change.changes.items() if account[name] != value}
    if editing.posted_version(req) != account['version'] or not c.update(
            'accounts', account['id'], {**changes, 'updated_at': db.now(), 'updated_by': req.user['id']}, expected_version=account['version']):
        raise UserError('Someone saved this homeowner after you opened this page. Open it again to see their change.')
    reason = req.text('reason', 'Reason', limit=ui.REASON_MAX)
    dropped = _drop_water_drafts(c, account['id'], reason) if changes.get('has_water') == 0 else 0
    cleared = _take_off_open_dues(c, req.user, account, reason) if key == 'water_only' and req.form.get('clear_dues') == 'yes' else {}
    if 'has_dues' in changes:
        # NOTE: cycle imports this module, so it is imported here, when the dues change.
        from .cycle import refresh_drafts
        refresh_drafts(c, account_id=account['id'])
    audit.log(c, req.user, 'account.update', 'account', account['id'], {name: account[name] for name in changes},
              {**changes, **({'drafts_discarded': dropped} if dropped else {}), **cleared})
    if cleared:
        return Redirect(target, ('success', f"{change.done} {format_pesos(cleared['dues_taken_off_cents'])} of unpaid dues was taken off."))
    dues = _charge_dues_while_off(req, c, account, reason) if key == 'active' and account['has_dues'] and req.form.get('with_dues') == 'yes' else ''
    return Redirect(target, ('success', change.done + dues + (' Its draft water bill was discarded.' if dropped else '')))


def _take_off_open_dues(c, user, account, reason):
    """One credit for all the dues still owed, so what was already paid or taken off by hand is not credited twice. Returns
    what the activity entry keeps: undo takes the credit back with it."""
    owed = cashier.still_owed(c, account['id'], 'dues')
    if not owed:
        return {}
    entry_id = ledger.post(c, account['id'], 'adjustment', -owed, period=None, memo=f'No monthly dues, water only: {reason}',
                           user=user, applies_to='dues')
    return {'dues_taken_off_cents': owed, 'ledger_entry': entry_id}


DUES_WHILE_OFF_MEMO = 'Monthly dues while the water was off'


@dataclass(frozen=True)
class DuesWhileOff:
    offered: list           # billing months the person may name, up to this month's dues
    costs: dict             # {dues month: a month's dues, or None when it is already charged, paid or in an Excel balance}
    first: Optional[str]    # the billing month From starts on; None when the records cannot tell


def dues_while_off(c, account_id):
    """The dues a reconnected homeowner may still owe (owner, 2026-12-12: cut in January and reconnected in December, the
    dues of January to December are paid). Dues ride the water bill, so nothing charged them while there was no bill.
    From starts after the last dues a statement, an Excel balance or a payment before the system covered; To is the dues of
    this month. A statement made later leaves these months out (cycle.dues_paid_ahead). None when no dues are charged."""
    rate = cashier.dues_rate(c)
    if rate <= 0:
        return None
    entries, prepaid = cashier.account_entries(c, account_id), cashier.prepaid_through(c, account_id)
    last = statements.add_months(db.today()[:7], 1)     # the statement that would collect this month's dues
    offered = [period for period in cashier.dues_periods_offered(c) if period <= last]
    in_excel = max((charge.period or '' for charge in cashier.excel_dues_balances(entries)), default='')
    charged = cashier.charged_dues_periods(entries, prepaid)
    taken = charged | {period for period in offered if period <= in_excel}
    on_statements = max((entry['period'] for entry in entries if entry['kind'] == 'dues' and entry['bill_id'] and entry['period'] in charged),
                        default='')
    covered_to = max(on_statements, in_excel, prepaid)
    first = next((period for period in offered if period > covered_to and period not in taken), '') if covered_to else None
    return DuesWhileOff(offered, {statements.dues_month(period): None if period in taken else rate for period in offered}, first)


def _dues_while_off_fields(dues_off):
    if dues_off.first == '' or all(cost is None for cost in dues_off.costs.values()):
        return ui.notice('Monthly dues: every month up to this month is already charged or paid. Nothing to add.', 'info')
    unknown = ' The records do not show the last month charged, so choose From.' if dues_off.first is None else ''
    return ui.join([
        ui.checkbox('Charge the monthly dues of the months the water was off', 'with_dues', checked=True,
                    hint='They are added to the balance and paid at the cashier, Monthly Dues tab.'),
        ui.raw(f"<div class=\"pay-parts\" data-if=\"with_dues\" data-dues-range data-dues-skip data-dues-costs='{json.dumps(dues_off.costs)}'>"),
        *dues_month_fields(dues_off.offered, dues_off.first, dues_off.offered[-1],
                           'Both months are counted. A month already charged or paid is left out.' + unknown, one_year=False),
        ui.raw('<p class="pay-total">Dues to charge: <output data-dues-summary>—</output></p></div>')])


def _charge_dues_while_off(req, c, account, reason):
    """Charge the months named, skipping those already charged or paid; returns the words for the saved message."""
    dues_off = dues_while_off(c, account['id'])
    if dues_off is None:
        raise UserError('The monthly dues rate is not set. Set it in Admin first, or untick the monthly dues.')
    named = cashier.dues_range(c, req.form.get('dues_from', '').strip(), req.form.get('dues_to', '').strip(), one_year=False)
    if named[-1] > dues_off.offered[-1]:
        raise UserError(f'Choose months up to {_dues_words(dues_off.offered[-1])}. Later months come with the water bill.')
    periods = [period for period in named if dues_off.costs[statements.dues_month(period)] is not None]
    if not periods:
        raise UserError('Those months of dues are already charged or paid. Choose other months, or untick the monthly dues.')
    rate = cashier.dues_rate(c)
    _post_dues_months(c, req.user, account, periods, rate, DUES_WHILE_OFF_MEMO, reason)
    months = 'month' if len(periods) == 1 else 'months'
    return f' Monthly dues charged: {len(periods)} {months}, {ui.money(rate * len(periods))}.'


def _drop_water_drafts(c, account_id, reason):
    """A homeowner set to monthly dues only keeps no water bill waiting to be issued. Returns how many were discarded."""
    dropped = 0
    for bill in c.all("SELECT id FROM bills WHERE account_id = ? AND status = 'draft'", (account_id,)):
        dropped += c.transition('bills', bill['id'], 'status', 'draft', 'cancelled',
                                {'cancel_reason': f'Draft discarded: monthly dues only: {reason}'})
    return dropped


def _shared_fields(account):
    """Fields shared by the add and edit forms; `account` is {} when adding."""
    type_options, type_value = _type_choice(account)
    return ui.join([
        ui.field('Name', 'name', value=account.get('name', '')),
        ui.field('Address', 'address', value=account.get('address', '')),
        ui.select('Type', 'category', type_options, value=type_value, required=not account.get('type_check')),
        _water_field(account),
        ui.field('Water source', 'water_source', value=account.get('water_source', ''), required=False),
        ui.field('Former owner', 'former_owner', value=account.get('former_owner', ''), required=False),
        ui.field('Notes', 'notes', type='textarea', value=account.get('notes', ''), required=False),
    ])


def _water_field(account):
    """Chosen on purpose when adding: a wrong default would put a homeowner on the reading sheet or off it."""
    if not account:
        options, value = (('', 'Choose ...'), *WATER_OPTIONS), ''
    else:
        options, value = WATER_OPTIONS, 'yes' if account['has_water'] else 'no'
    return ui.select('Water from the HOA', 'has_water', options, value=value,
                     hint='No: the homeowner pays monthly dues and misc fees only. No reading, no water bill, no notice, and no dues are charged. '
                          'Phase 2A is always No.')


def _type_choice(account):
    """(options, chosen value). Nothing is chosen for a new homeowner or one whose type is not certain: the type sets
    the water rate, so it is never a default. Only a homeowner already to be checked may be saved without choosing."""
    if not account:
        return (('', 'Choose the type'), *CATEGORY_OPTIONS), ''
    if account['type_check']:
        return (('', 'Not checked yet'), *CATEGORY_OPTIONS), ''
    return CATEGORY_OPTIONS, account['category']


def _read_account_fields(req, account=None):
    """The form's values. `account` is the record being edited: one to be checked keeps its type when none is chosen."""
    if account and account['type_check'] and not req.form.get('category', ''):
        type_values = {}
    else:
        type_values = {'category': req.choice('category', [value for value, _ in CATEGORY_OPTIONS], 'type'), 'type_check': ''}
    return {
        **type_values,
        'account_no': req.text('account_no', 'Account number', limit=20),
        'name': req.text('name', 'Name', limit=120),
        'address': req.text('address', 'Address', limit=200),
        'has_water': _read_water(req, account),
        'water_source': req.text('water_source', 'Water source', limit=60, required=False),
        'former_owner': req.text('former_owner', 'Former owner', limit=120, required=False),
        'notes': req.text('notes', 'Notes', limit=1000, required=False, multiline=True),
    }


def _read_water(req, account):
    """1 or 0. A homeowner page opened before this choice existed sends none: the homeowner keeps what they had. Adding a
    homeowner always asks."""
    if account and 'has_water' not in req.form:
        return account['has_water']
    return 1 if req.choice('has_water', [value for value, _ in WATER_OPTIONS], 'water from the HOA') == 'yes' else 0


# --- detail --------------------------------------------------------------------------------------------------------

@route('GET', '/accounts/{id}', roles=READ_ROLES)
def account_detail(req):
    account_id = req.params['id']
    with db.connect() as c:
        account = _load_account(c, account_id)
        entries = c.all(
            'SELECT l.posted_on, l.kind, l.amount_cents, l.period, l.memo, p.receipt_type FROM ledger_entries l '
            'LEFT JOIN payments p ON p.id = l.payment_id WHERE l.account_id = ? ORDER BY l.posted_on, l.created_at, l.id', (account_id,))
        meters = c.all('SELECT meter_no, installed_on, removed_on, start_reading FROM meters WHERE account_id = ? ORDER BY meter_no', (account_id,))
        readings = c.all(
            'SELECT period, previous, present, old_meter_used, old_meters, flag FROM readings '
            'WHERE account_id = ? ORDER BY period DESC LIMIT ?',
            (account_id, READING_ROWS_SHOWN))
        newest_month = statements.add_months(billing.current_period(c), -1)
        aging = ledger.aging(c, account_id)
        plan = areas.load_plans(c)[account['phase_id']]
        old_dues = old_dues_months(c, account_id) if req.user['role'] == 'admin' else None
        old_bills = old_bill_months(c) if req.user['role'] == 'admin' else None
        water_boxes = (cashier.statement_period(c), aging) if req.user['role'] == 'admin' else None
        notes = c.all('SELECT note, source, created_at FROM history_notes WHERE account_id = ? ORDER BY created_at DESC', (account_id,))
    rows, balance = running_balance(entries)
    is_archived = bool(account['archived_status'])
    on_water = bool(account['has_water']) and not account['phase_dues_only']
    can_edit = req.user['role'] in EDIT_ROLES and not is_archived
    actions = ui.join([
        '' if is_archived else ui.button_link(f'/payments/cashier?account={account_id}', 'Record payment'),
        '' if is_archived or not on_water else ui.button_link(f'/cycle/bills?account={account_id}', 'Make bill', kind='secondary'),
        ui.button_link(f'/accounts/{account_id}/balance', 'How the balance was reached', kind='secondary'),
        ui.button_link(f'/accounts/{account_id}/edit', 'Edit details', kind='secondary') if can_edit else '',
        *([ui.button_link(f'/accounts/{account_id}/connection?to={key}', CONNECTIONS[key].button, kind='secondary')
           for key in connection_choices(account)] if can_edit else []),
        ui.button_link(f'/activity?record=account:{account_id}', 'History', kind='secondary') if req.user['role'] == 'admin' else '',
    ])
    body = ui.join([
        ui.heading(account['name'], f"Account {account['account_no']} · {account['address']}", actions=actions,
                   crumbs=[('Homeowners', '/accounts'), account['name']]),
        _archived_section(req, account) if is_archived else '',
        office_notes(account),
        _type_warning(account, can_edit),
        ui.facts([
            ('Account no.', ui.copyable(account['account_no'])), ('Phase', account['phase_name']),
            ('Type', ui.pill('To check', 'warn') if account['type_check'] else account['category'].title()), ('Status', account['status'].title()),
            ('Water from the HOA', 'Yes' if on_water else 'No, monthly dues and misc only'),
            ('Monthly dues', 'Yes' if account['has_dues'] else 'No, water bill only'),
            *_area_fact(account, plan, can_edit),
            ('Water source', account['water_source'] or '—'), ('Former owner', account['former_owner'] or '—'),
        ]),
        ui.figures(statements.balance_figures(aging)),
        ui.section('Account ledger', _ledger_table(rows), lead=_ledger_lead(len(rows))
                   + ' To check it against an Excel statement, open How the balance was reached.'),
        ui.section('Water meters', ui.table(
            ['Meter no.', 'Installed', 'Removed', 'Starting reading'],
            [[ui.copyable(m['meter_no']), statements.long_date(m['installed_on']) or '—', statements.long_date(m['removed_on']) or '—', m['start_reading'] or '—'] for m in meters],
            empty='No meter on file.')),
        ui.section('Meter readings', ui.table(
            ['Month', 'Previous', 'Present', 'Used (m³)', 'Flag'], _reading_rows(readings, newest_month),
            empty='No readings entered yet.', numeric_cols=(1, 2, 3))
            + (ui.button_link(f'/accounts/{account_id}/readings', 'Fill in or correct months', kind='secondary') if can_edit else '')),
        ui.section('Notes from the old records', ui.table(
            ['Date', 'Note', 'Source'], [[db.office_day(n['created_at']), n['note'], n['source'] or '—'] for n in notes],
            empty='No notes.')),
        _old_balance_section(req, account, old_dues, old_bills) if req.user['role'] == 'admin' else '',
        _water_boxes_section(req, account, *water_boxes) if req.user['role'] == 'admin' and not is_archived else '',
        _adjust_section(req, account) if req.user['role'] == 'admin' else '',
        _archive_section(req, account, balance) if can_edit else '',
    ])
    return req.page(account['name'], body, active='accounts')


def _area_fact(account, plan, can_edit):
    """The homeowner's area, only where the phase is divided. It is changed on the Areas page, beside the others of the phase."""
    if not plan.areas:
        return []
    area = plan.find(account['area'])
    href = '/accounts/areas?' + urlencode({'phase': account['phase_id'], 'find': account['account_no']})
    change = f' <a href="{ui.esc(href)}">Change</a>' if can_edit else ''
    return [('Area', ui.raw(f"{ui.esc(area['name'] if area else areas.NO_AREA_NAME)}{change}"))]


def _reading_rows(readings, newest_month):
    """The homeowner's months newest first, with a line for every month in between or after that has no reading."""
    by_month = {r['period']: r for r in readings}
    rows, month = [], max([newest_month, *by_month])
    while by_month and month >= min(by_month) and len(rows) < READING_ROWS_SHOWN:
        r = by_month.get(month)
        rows.append([_month_label(month), r['previous'], r['present'], _used(r), _flag_words(r)] if r
                    else [_month_label(month), '', '', '', ui.pill('No reading', 'warn')])
        month = statements.add_months(month, -1)
    return rows


def office_notes(account):
    """The office's own notes on a homeowner, shown at the top wherever the account is opened (site visit item 22)."""
    if not (account.get('notes') or '').strip():
        return ''
    return ui.notice(f"Office notes: {account['notes'].strip()}", 'warn')


def _type_warning(account, can_edit):
    if not account['type_check']:
        return ''
    action = ui.button_link(f"/accounts/{account['id']}/edit", 'Choose the type', kind='secondary') if can_edit else ''
    return ui.notice(f"{account['type_check']}. No water bill is made until the type is checked.", 'warn', action=action)


ADJUST_DIRECTIONS = (('credit', 'Lower the balance (credit)'), ('charge', 'Raise the balance (charge)'))
# The part of the balance a correction changes (office, 2026-12-10: dues raised by a correction landed on the water bill,
# since a line with no part counts as water). value -> words; the value is the ledger purpose (applies_to).
ADJUST_PARTS = {'bill': 'Water bill (water, system loss, penalty)', 'dues': 'Monthly dues'}


def _adjust_section(req, account):
    fields = ui.join([
        ui.select('What to do', 'direction', ADJUST_DIRECTIONS),
        ui.select('Which part of the balance', 'adjust_part', [('', 'Choose the part'), *ADJUST_PARTS.items()],
                  hint='A raised water bill is owed as Current. For a system loss, a penalty or an older month, use '
                       'Add an old balance instead.'),
        ui.field('Amount', 'amount', attrs='inputmode="decimal" autocomplete="off"'),
        ui.reason(hint='Required, kept in the activity log. For example: board approved waiver of Sep penalty.'),
    ])
    form = ui.form(f"/accounts/{account['id']}/adjust", req.user['csrf'], fields, 'Save correction',
                   confirm='Change this homeowner’s balance? It is recorded with your name and the reason.')
    return ui.section('Correct the balance (administrator)', form,
                      lead='For monthly dues, or one amount off the whole balance. Lowering takes from the oldest month first: to put '
                           'one month of the water bill right, use Correct the water bill above. Nothing is erased.')


def _water_boxes_section(req, account, period, aging):
    """The boxes of the water receipt with what is owed now; the administrator types what each should say."""
    owed, months = cashier.water_owed(aging, period), cashier.column_months(period)
    boxes = [ui.field(label, f'right_{part}', value=format_pesos(owed[part]), hint=f'{months[part]}. Now: {format_pesos(owed[part])}',
                      attrs='inputmode="decimal" autocomplete="off"') for part, label in ledger.WATER_PARTS.items()]
    shown = [ui.raw(f'<input type="hidden" name="shown_{part}" value="{int(cents)}">') for part, cents in owed.items()]
    fields = ui.join([*shown, ui.raw('<div class="pay-parts">'), *boxes, ui.raw('</div>'),
                      ui.reason(hint='Required, kept in the activity log. For example: November is 740 on the Excel statement.')])
    form = ui.form(f"/accounts/{account['id']}/correct-water", req.user['csrf'], fields, 'Save correct amounts',
                   confirm='Change what this homeowner owes to the amounts typed? It is recorded with your name and the reason.')
    return ui.section('Correct the water bill (administrator)', form, lead=(
        'The same boxes as the cashier. Type the right amount in the box that is wrong and leave the others as they are. Each box changes '
        'by itself, and the monthly dues are not touched. Not for a payment: use Record payment for money received.'))


@route('POST', '/accounts/{id}/correct-water', roles=('admin',), reason=True)
def correct_water(req, c):
    account = _load_account(c, req.params['id'])
    refuse_archived(account)
    shown = {part: _shown_cents(req.text(f'shown_{part}', 'Amount shown', limit=16)) for part in ledger.WATER_PARTS}
    right = {part: req.pesos(f'right_{part}', label) for part, label in ledger.WATER_PARTS.items()}
    changed = corrections.correct_water(c, req.user, account, shown, right, req.text('reason', 'Reason', limit=ui.REASON_MAX))
    return Redirect(f"/accounts/{account['id']}", ('success', f'Water bill corrected: {corrections.words(changed)}. Monthly dues were not touched.'))


def _shown_cents(text):
    if not text.isascii() or not text.isdigit():
        raise UserError('The form is not complete. Open the homeowner again.')
    return int(text)


# An old balance the Excel statement carried and the records lack (office visit 2026-12-05: a statement whose name and
# typed reading matched no homeowner lost its "bal sys loss" lines at import). key -> (words, cashier tab that pays it).
# The words start the memo, so the statement prints the line as the imported ones ("System loss (previous)").
OLD_BALANCE_KINDS = {'system_loss': ('System loss', 'bill'), 'water': ('Water bill', 'bill'), 'penalty': ('Penalty', 'bill'),
                     'dues': ('Monthly dues', 'dues'), 'other': ('Other', 'bill')}


OLD_DUES_MEMO = 'Monthly dues (old balance from Excel)'


def old_dues_months(c, account_id):
    """(billing months an old dues balance may name, {dues month: a month's dues, or None when it cannot be added}).
    Only months a statement already collected: those before the billing month, and the billing month itself once its
    statements are issued (office, 2026-12-10: November issued, October's dues missing from one statement). A month
    already charged or paid (cashier.charged_dues_periods) is never charged again; a statement made later for one of
    these months leaves its dues out (cycle.dues_paid_ahead)."""
    current = billing.current_period(c)
    issued = c.scalar("SELECT MAX(period) FROM bills WHERE status = 'issued'") or ''
    last = min(current, max(statements.add_months(current, -1), issued))
    offered = [period for period in cashier.dues_periods_offered(c) if period <= last]
    taken = cashier.charged_dues_periods(cashier.account_entries(c, account_id), cashier.prepaid_through(c, account_id))
    rate = cashier.dues_rate(c)
    return offered, {statements.dues_month(period): None if period in taken else rate for period in offered}


OLD_BILL_YEARS = 5  # the office workbooks still carry statements of 2022
CASHIER_COLUMNS = {'current': 'Current', 'previous': 'Previous', 'old': 'Old accounts'}


def old_bill_months(c):
    """[(billing month, label)] an old water, system loss, penalty or other balance may be for, newest first. The label
    names the column of the water receipt that pays it, so the person typing sees where it goes (office, 2026-12-17:
    an October bill typed as free text was read as November and paid as Current)."""
    newest = cashier.statement_period(c)
    months = [statements.add_months(newest, -back) for back in range(OLD_BILL_YEARS * 12)]
    return [(period, f'{statements.month_label(period)} bill: {CASHIER_COLUMNS[ledger.month_part(period, newest)]}')
            for period in months]


def _old_balance_section(req, account, old_dues, old_bills):
    offered, costs = old_dues
    newest = offered[-1]
    fields = ui.join([
        ui.select('What is it', 'old_kind', [('', 'Choose what it is')] + [(key, words) for key, (words, _) in OLD_BALANCE_KINDS.items()]),
        # Dues name their months like a dues receipt does, so paying those months at the cashier pays exactly these.
        ui.raw(f"<div class=\"pay-parts\" data-if=\"old_kind=dues\" data-dues-range data-dues-costs='{json.dumps(costs)}'>"),
        *dues_month_fields(offered, newest, newest, 'The months of dues still owed on the Excel statement, both counted. '
                           'A month already charged or paid here cannot be added.', one_year=False),
        ui.raw('<p class="pay-total">Months owed: <output data-dues-summary>—</output></p></div>'
               '<div data-if="old_kind=system_loss,water,penalty,other">'),
        ui.select('Which bill', 'old_bill', [('', 'Choose the month of the bill')] + old_bills,
                  hint='The month the Excel statement names the bill by. After the colon: the column of the water receipt '
                       'that pays it. System loss and penalty have columns of their own.'),
        ui.field('Amount', 'amount', attrs='inputmode="decimal" autocomplete="off"'),
        ui.raw('</div><div data-if="old_kind=system_loss,water,penalty">'),
        ui.field('Note from the Excel statement', 'old_note', required=False, attrs='autocomplete="off" maxlength="60"',
                 hint='For example: OR # 12359'),
        ui.raw('</div><div data-if="old_kind=other">'),
        ui.field('What it is', 'old_what', attrs='autocomplete="off" maxlength="60"',
                 hint='For example: Contribution for Maynilad (2 of 18 months)'),
        ui.raw('</div>'),
        ui.reason(hint='Required, kept in the activity log. For example: on the November Excel statement, not brought in.'),
    ])
    # data-sum: app.js shows only the boxes of the kind chosen (data-if) and sends only those.
    form = ui.form(f"/accounts/{account['id']}/old-balance", req.user['csrf'], fields, 'Add old balance',
                   confirm='Add this old balance? It is owed from now on and shows on the next statement.', attrs='data-sum')
    return ui.section('Add an old balance (administrator)', form, lead=(
        'For a balance on the office’s Excel statement that is missing here. One line per month, like the Excel statement. '
        'Water bill, system loss and penalty are paid on the Water Bills tab, monthly dues on the Monthly Dues tab.'))


@route('POST', '/accounts/{id}/old-balance', roles=('admin',), reason=True)
def add_old_balance(req, c):
    account = _load_account(c, req.params['id'])
    refuse_archived(account)
    kind = req.choice('old_kind', OLD_BALANCE_KINDS, 'kind of balance')
    if kind == 'dues':
        return _add_old_dues(req, c, account)
    words, purpose = OLD_BALANCE_KINDS[kind]
    if 'old_bill' not in req.form and 'old_month' in req.form:
        # A page opened before the update: its month was free text, which is how October became November.
        raise UserError('This page is from before the update. Open the homeowner again and choose the bill from the list.')
    period = req.choice('old_bill', dict(old_bill_months(c)), 'bill month')
    amount = req.pesos('amount', 'Amount')
    if amount <= 0:
        raise UserError('The amount must be more than zero.')
    note = req.text('old_what', 'What it is', limit=60) if kind == 'other' else req.text('old_note', 'Note', limit=60, required=False)
    reason = req.text('reason', 'Reason', limit=ui.REASON_MAX)
    # The bill's month comes last: ledger.charge_period takes the last month an old balance's words name, so a month in
    # the note can never move it.
    memo = ', '.join(part for part in (words, note, statements.month_label(period)) if part)
    entry_id = ledger.post(c, account['id'], 'opening', amount, period=period, memo=memo, user=req.user, applies_to=purpose)
    audit.log(c, req.user, 'account.adjust', 'account', account['id'], None,
              {'amount_cents': amount, 'reason': reason, 'ledger_entry': entry_id, 'old_balance': memo})
    charge = next((ch for ch in ledger.aging(c, account['id']).open_charges if ch.entry_id == entry_id), None)
    owed = charge.open_cents if charge else 0
    column = f" At the cashier it is paid as {ledger.WATER_PARTS[ledger.water_part(charge, cashier.statement_period(c))]}." if charge else ''
    ahead = f' {ui.money(amount - owed)} of it was paid at once by money this homeowner had paid ahead.' if owed < amount else ''
    return Redirect(f"/accounts/{account['id']}", ('success', f'Old balance added: {memo}, {ui.money(amount)}.{ahead}{column}'))


def _add_old_dues(req, c, account):
    """One dues charge per month named, as a statement charges them (office, 2026-12-10: an old dues balance typed as one
    amount had no months, so a receipt for those months at the cashier charged them again and left the old balance owed)."""
    periods = cashier.dues_range(c, req.form.get('dues_from', '').strip(), req.form.get('dues_to', '').strip(), one_year=False)
    reason = req.text('reason', 'Reason', limit=ui.REASON_MAX)
    offered, costs = old_dues_months(c, account['id'])
    if periods[-1] > offered[-1]:
        raise UserError(f'The dues of {_dues_words(periods[-1])} come with the next statement. Choose months up to {_dues_words(offered[-1])}.')
    taken = [period for period in periods if costs[statements.dues_month(period)] is None]
    if taken:
        raise UserError(f'Already charged or paid here: {", ".join(_dues_words(period) for period in taken)}. '
                        'Choose only the months still owed.')
    rate = cashier.dues_rate(c)
    if rate <= 0:
        raise UserError('The monthly dues rate is not set. Set it in Admin first.')
    _post_dues_months(c, req.user, account, periods, rate, OLD_DUES_MEMO, reason)
    months = _dues_words(periods[0]) if len(periods) == 1 else f'{_dues_words(periods[0])} to {_dues_words(periods[-1])}'
    return Redirect(f"/accounts/{account['id']}", ('success', f'Old dues added: {months}, {ui.money(rate * len(periods))}.'))


def _post_dues_months(c, user, account, periods, rate, memo, reason):
    """One charge and one activity entry per month, so each can be taken back by itself."""
    for period in periods:
        entry_id = ledger.post(c, account['id'], 'dues', rate, period=period, memo=memo, user=user, applies_to='dues')
        audit.log(c, user, 'account.adjust', 'account', account['id'], None,
                  {'amount_cents': rate, 'reason': reason, 'ledger_entry': entry_id, 'old_balance': f'Monthly dues, {_dues_words(period)}'})


def _dues_words(period):
    return statements.month_label(statements.dues_month(period))


def dues_month_fields(offered, first, last, hint='', *, one_year=True):
    """From and To as month calendars (dues months), limited to the months a receipt may name; on a new receipt To stays
    in From's year (cashier.dues_range)."""
    bounds = (f'min="{statements.dues_month(offered[0])}" max="{statements.dues_month(offered[-1])}"')
    same_year = ' data-same-year' if one_year else ''
    return [ui.field('From', 'dues_from', type='month', value=statements.dues_month(first) if first else '', attrs=bounds),
            ui.field('To', 'dues_to', type='month', value=statements.dues_month(last), hint=hint, attrs=bounds + same_year)]


def refuse_archived(account):
    if account['archived_status']:
        raise UserError('This homeowner is in the archive. Press “Bring back” on its page first.')


def _archive_section(req, account, balance):
    owed = f' The balance of {ui.money(balance)} stays in the reports.' if balance else ''
    form = ui.form(f"/accounts/{account['id']}/archive", req.user['csrf'],
                   ui.reason(hint='Required. For example: entered twice; sold and no longer billed.'), 'Archive homeowner',
                   confirm='Archive this homeowner? It leaves the lists, the readings and the bills. You can bring it back.' + owed)
    return ui.section('Archive this homeowner', form, lead='For a homeowner entered by mistake or no longer needed. Nothing is erased. '
                      'An administrator can delete it from the archive.')


def _archived_section(req, account):
    note = ui.notice('This homeowner is in the archive: not listed, not read and not billed.', 'warn')
    if req.user['role'] not in EDIT_ROLES:
        return note
    back = ui.section('Bring back', ui.form(f"/accounts/{account['id']}/unarchive", req.user['csrf'], ui.reason(), 'Bring back'))
    if req.user['role'] != 'admin':
        return ui.join([note, back, ui.notice('Only an administrator can delete a homeowner from the archive.')])
    fields = ui.join([ui.field(f"Type the account number {account['account_no']}", 'account_no', attrs='autocomplete="off"'), ui.reason()])
    delete = ui.form(f"/accounts/{account['id']}/delete", req.user['csrf'], fields, 'Delete homeowner', danger=True,
                     confirm='Delete this homeowner? This cannot be undone.')
    return ui.join([note, back, ui.section('Delete from the archive (administrator)', delete, lead=(
        'Its balance and readings are taken out and its account number is free again. Only a homeowner with no receipt and no issued '
        'bill can be deleted. The activity log keeps who deleted it and why.'))])


@route('POST', '/accounts/{id}/adjust', roles=('admin',), reason=True)
def adjust_balance(req, c):
    """A controlled balance correction (site visit 4.8): admin only, reason required, a new ledger line, audited."""
    account = _load_account(c, req.params['id'])
    direction = req.choice('direction', [value for value, _ in ADJUST_DIRECTIONS], 'correction')
    part = req.choice('adjust_part', ADJUST_PARTS, 'part of the balance')
    amount = req.pesos('amount', 'Amount')
    if amount <= 0:
        raise UserError('The amount must be more than zero.')
    reason = req.text('reason', 'Reason', limit=ui.REASON_MAX)
    signed = amount if direction == 'charge' else -amount
    entry_id = ledger.post(c, account['id'], 'adjustment', signed, period=None, memo=reason, user=req.user, applies_to=part)
    audit.log(c, req.user, 'account.adjust', 'account', account['id'], None,
              {'amount_cents': signed, 'reason': reason, 'ledger_entry': entry_id, 'part': part})
    word = 'raised' if signed > 0 else 'lowered'
    words = 'Monthly dues' if part == 'dues' else 'Water bill balance'
    return Redirect(f"/accounts/{account['id']}", ('success', f'{words} {word} by {ui.money(amount)}. The reason is in the activity log.'))


def running_balance(entries):
    """Ledger rows (oldest first) -> (display rows newest first, final balance), one pass in Python."""
    running, rows = 0, []
    for entry in entries:
        running += entry['amount_cents']
        rows.append({**entry, 'balance_cents': running})
    return rows[::-1], running


def _ledger_table(rows):
    shown = rows[:LEDGER_ROWS_SHOWN]
    return ui.table(
        ['Date', 'Description', 'Charge', 'Credit', 'Balance'],
        [[statements.long_date(r['posted_on']), _describe(r), ui.money(r['amount_cents']) if r['amount_cents'] > 0 else '',
          ui.money(-r['amount_cents']) if r['amount_cents'] < 0 else '', ui.money(r['balance_cents'])] for r in shown],
        empty='Nothing has been billed or paid yet.', numeric_cols=(2, 3, 4))


def _ledger_lead(row_count):
    if row_count > LEDGER_ROWS_SHOWN:
        return f'Newest first. Showing the latest {LEDGER_ROWS_SHOWN} of {row_count} lines.'
    return 'Newest first.'


def _describe(entry):
    parts = [KIND_LABELS[entry['kind']]]
    if entry['period']:
        # A dues charge's period is the statement that collects it; people name the month the dues are for (the
        # November statement collects October's dues), as the receipt line beside it does.
        month = statements.dues_month(entry['period']) if entry['kind'] == 'dues' else entry['period']
        parts.append(f"for {_month_label(month)}")
    text = ' '.join(parts)
    memo = entry['memo']
    # A posted line is never rewritten, but the paper of its payment can be put right afterwards (cashbook.fees_to_ar).
    if entry['kind'] == 'payment' and memo[:3] == 'SI ' and entry['receipt_type'] == 'AR':
        memo = f'AR {memo[3:]}'
    return f'{text} — {memo}' if memo else text


def _flag_words(reading):
    """The month's flag; a replaced meter also names the old meter's readings, which the row's two figures leave out."""
    return '. '.join(words for words in (reading['flag'], billing.old_meters_words(reading)) if words) or '—'


def _used(reading):
    """m³ billed for the month: a meter replaced that month adds the old meter's last m³ (billing.reading_usage)."""
    return f'{billing.reading_usage(reading):f}'


def _month_label(period):
    return datetime.strptime(period, '%Y-%m').strftime('%b %Y')


def _load_account(c, account_id):
    account = c.one(
        'SELECT a.*, p.name AS phase_name, p.dues_only AS phase_dues_only FROM accounts a JOIN phases p ON p.id = a.phase_id '
        "WHERE a.id = ? AND NOT (a.is_hidden = 1 AND a.archived_status <> '')", (account_id,))
    if account is None:
        raise NotFound('That homeowner was not found, or was deleted.')
    return account


def _link(href, text):
    return ui.raw(f'<a href="{ui.esc(href)}">{ui.esc(text)}</a>')


def _int_or(text, default):
    try:
        return int(text)
    except (TypeError, ValueError):
        return default
