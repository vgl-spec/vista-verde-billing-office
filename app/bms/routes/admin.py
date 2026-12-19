"""Admin: office settings, users, rate plans, database backup, sync setup; plus the public health
check and the hub's sync API (`/sync/push`, `/sync/pull`, bearer token per office computer)."""
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import zipfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

from .. import UserError, alerts, audit, auth, billing, copies, db, editing, exports, receipts, statements, sync, ui
from ..http import HttpError, NotFound, Redirect, Response, ShowPage, _is_uuid, route
from ..money import format_pesos, format_reading, parse_pesos
from ..statements import SETTING_DEFAULTS
from . import cycle, phase_totals
from .auth_routes import profile_fields
from .payments import receipt_document

ADMIN = ('admin',)
ROLE_OPTIONS = (('staff', 'Office staff'), ('cashier', 'Cashier'), ('admin', 'Administrator'))
YES_NO = (('no', 'Not yet'), ('yes', 'Yes'))
DAY_FIELDS = (('issue_day', 'Day bills are issued'), ('due_day', 'Day bills are due'), ('penalty_day', 'First day of penalty'))
TEXT_SETTINGS = (
    ('association_name', 'Association name', 120, False),
    ('association_address', 'Association address', 200, False),
    ('association_contact', 'Contact number or email', 120, False),
    ('penalty_note', 'Penalty note printed on statements (leave empty for the standard wording)', 400, True),
    ('disconnection_note', 'Disconnection note printed on statements', 400, True),
    ('payment_instructions', 'How to pay (printed on statements)', 400, True),
)
# The rates form: one row per bracket, numbered names so a refused save brings every box back.
BRACKET_FIELDS = ('upto', 'kind', 'residential', 'commercial')
BRACKET_KINDS = {'flat': 'Flat amount', 'per_m3': 'Per m³'}
EMPTY_BRACKET_ROWS = 4    # room to add brackets below the version's own
UPTO_PATTERN = re.compile(r'\d{1,5}')
# What the rates page and the "far from the version it replaces" check work out, in m³.
EXAMPLE_USES = (3, 5, 8, 10, 15, 19, 20, 30, 50, 80)
AFTER_PATTERN = re.compile(r'\d{1,18}')
SYNC_FAILURE_PREFIX = 'sync:'
BACKUP_ACTION = 'POST /admin/backup'
EXCEL_TYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
NODE_ACTION = 'POST /admin/sync/nodes'


def _tabs(current):
    items = [('settings', '/admin', 'Settings'), ('users', '/admin/users', 'Users'), ('rates', '/admin/rates', 'Water rates'),
             ('maynilad', '/admin/maynilad', 'Maynilad bill'),
             ('receipts', '/admin/receipts', 'Receipt printing'),
             ('backup', '/admin/backup', 'Backup'), ('sync', '/admin/sync', 'Sync')]
    return ui.tabs([{'label': label, 'href': href, 'current': key == current} for key, href, label in items])


def _page(req, title, body, tab, lead='', parent=None):
    """Admin tab page. Settings is the Admin home; every other page gets a trail back to it.

    `parent` is a (label, href) between Admin and this page, e.g. Water rates for New water rates.
    """
    trail = () if tab == 'settings' else [('Admin', '/admin'), *([parent] if parent else []), title]
    return req.page(title, ui.join([ui.heading(title, lead, crumbs=trail), _tabs(tab), body]), active='admin')


# --- health ------------------------------------------------------------------------------------------

@route('GET', '/healthz', public=True)
def healthz(req):
    try:
        with db.connect() as c:
            c.scalar('SELECT 1')
    except Exception:  # noqa: BLE001 - a health probe reports, it never explains
        return Response(503, b'unavailable', 'text/plain; charset=utf-8')
    return Response(200, b'ok', 'text/plain; charset=utf-8')


# --- settings ------------------------------------------------------------------------------------------

def _settings(c):
    stored = {row['key']: json.loads(row['value']) for row in c.all('SELECT key, value FROM settings')}
    merged = {**SETTING_DEFAULTS, **stored}
    merged.setdefault('policy_confirmed_by', '')
    merged.setdefault('policy_confirmed_at', '')
    return merged


# The settings the Settings form saves, as its fields show them (raw form text): the merge works on these.
SETTINGS_LOCK = ('settings', 'office')


def _settings_text(values):
    text = {key: str(values[key] or '') for key, _, _, _ in TEXT_SETTINGS}
    text.update({
        'dues': format_pesos(int(values['dues_cents'])), 'penalty_rate_percent': str(values['penalty_rate_percent']),
        'show_penalty_note': 'yes' if values['show_penalty_note'] else '',
        'show_disconnection_note': 'yes' if values['show_disconnection_note'] else '',
        'dues_on_water_bill': 'yes' if values['dues_on_water_bill'] else '',
        'maynilad_rate_per_m3': str(values['maynilad_rate_per_m3']),
        'disconnect_after_months': str(values['disconnect_after_months']),
        'policy_confirmed': 'yes' if values['policy_confirmed'] else 'no',
    })
    text.update({key: str(values[key]) for key, _ in DAY_FIELDS})
    return text


SETTINGS_LABELS = {**{key: label for key, label, _, _ in TEXT_SETTINGS}, **dict(DAY_FIELDS),
                   'dues': 'Monthly dues (per month)', 'penalty_rate_percent': 'Penalty rate',
                   'show_penalty_note': 'Print the penalty note', 'show_disconnection_note': 'Print the disconnection notice',
                   'dues_on_water_bill': 'Add monthly dues to the water bill', 'maynilad_rate_per_m3': 'Maynilad bulk water rate',
                   'disconnect_after_months': 'Months unpaid before disconnection', 'policy_confirmed': 'Billing rules confirmed'}


# How each number on the form is read, so "150" and "₱150.00" are the same setting during a merge.
SETTINGS_CANONICAL = {'dues': parse_pesos, 'maynilad_rate_per_m3': parse_pesos, 'penalty_rate_percent': int,
                      'disconnect_after_months': int, **{key: int for key, _ in DAY_FIELDS}}


def _settings_version(c):
    """One number for the whole Settings form: versions only rise, so any change to any setting raises the sum."""
    return c.scalar('SELECT COALESCE(SUM(version), 0) FROM settings') or 0


@route('GET', '/admin', roles=ADMIN)
def settings_page(req):
    with db.connect() as c:
        values = _settings(c)
        version = _settings_version(c)
        confirmer = c.scalar('SELECT display_name FROM users WHERE id = ?', (values['policy_confirmed_by'],)) if values['policy_confirmed_by'] else ''
    holder = editing.acquire(*SETTINGS_LOCK, req.user)
    confirmed = bool(values['policy_confirmed'])
    status = (ui.notice(f"The office confirmed these billing rules ({confirmer or 'unknown user'}, {db.office_day(values['policy_confirmed_at'])}).", 'success')
              if confirmed else ui.notice('The billing rules below still need the office to confirm them.', 'warn'))
    fields = ui.join([
        *[ui.field(label, key, type='textarea' if multiline else 'text', value=values[key], required=False)
          for key, label, _, multiline in TEXT_SETTINGS[:3]],
        ui.field('Monthly dues (per month)', 'dues', value=format_pesos(int(values['dues_cents'])), attrs='inputmode="decimal"'),
        ui.field('Penalty rate (% per month)', 'penalty_rate_percent', value=values['penalty_rate_percent'], attrs='inputmode="numeric"'),
        ui.checkbox('Print the penalty note on statements', 'show_penalty_note', checked=bool(values['show_penalty_note']),
                    hint='The usual choice for every new bill. Each draft bill can still tick or untick it.'),
        ui.checkbox('Print the disconnection notice on statements', 'show_disconnection_note',
                    checked=bool(values['show_disconnection_note']),
                    hint='The usual choice for every new bill. Each draft bill can still tick or untick it.'),
        ui.checkbox('Add monthly dues to the water bill', 'dues_on_water_bill', checked=bool(values['dues_on_water_bill']),
                    hint='Leave unticked while monthly dues are billed separately with their own BIR invoice. Applies to bills made from now on.'),
        *[ui.field(label, key, value=values[key], hint='A day of the month, 1 to 28.', attrs='inputmode="numeric"') for key, label in DAY_FIELDS],
        ui.field('Maynilad bulk water rate (per m³)', 'maynilad_rate_per_m3', value=values['maynilad_rate_per_m3'], attrs='inputmode="decimal"'),
        ui.field('Months unpaid before disconnection', 'disconnect_after_months', value=values['disconnect_after_months'], attrs='inputmode="numeric"'),
        *[ui.field(label, key, type='textarea', value=values[key], required=False) for key, label, _, multiline in TEXT_SETTINGS[3:]],
        ui.select('Has the office confirmed these billing rules?', 'policy_confirmed', YES_NO, value='yes' if confirmed else 'no',
                  hint='Penalty, dues, due dates and water rates. Bills show a warning until this is Yes.'),
    ])
    if holder:
        banner = editing.lock_banner(holder, *SETTINGS_LOCK, can_take_over=True, csrf=req.user['csrf'], back='/admin')
        body = status + banner + ui.raw('<fieldset class="locked-fields" disabled>') + fields + ui.raw('</fieldset>')
        return _page(req, 'Settings', body, 'settings', 'Office details and billing rules.')
    fields = ui.join([fields, editing.version_fields(version, _settings_text(values)), editing.lock_marker(*SETTINGS_LOCK),
                      ui.reason('Why are the settings being changed?')])
    body = status + ui.form('/admin/settings', req.user['csrf'], fields, 'Save settings',
                            confirm='Save these settings? Every homeowner’s next bills use them.')
    return _page(req, 'Settings', body, 'settings', 'Office details and billing rules.')


@route('POST', '/admin/settings', roles=ADMIN, reason=True)
def save_settings(req, c):
    current = _settings(c)
    other = editing.holder_other_than(c, *SETTINGS_LOCK, req.user)
    if other:
        raise UserError(f"{other['user_name']} is changing the settings now, so yours were not saved. Open Settings again when they are done.")
    version = editing.posted_version(req)
    if version is None:
        raise UserError('This page is out of date. Open Settings again, then make your change.')
    kept, who = [], ''
    if version != _settings_version(c):  # someone saved settings since this page was drawn
        conflicts, kept = editing.merge_form(req, _settings_text(current), SETTINGS_LABELS, SETTINGS_CANONICAL)
        who, when = editing.last_change(c, 'settings', 'office')
        if conflicts:
            raise ShowPage('Settings', editing.resolver_page(
                req, title='Settings: choose what to keep', crumbs=[('Admin', '/admin'), 'Choose what to keep'],
                action='/admin/settings', labels=SETTINGS_LABELS, conflicts=conflicts, saved_text=_settings_text(current),
                version=_settings_version(c), who=who, when=when, cancel='/admin'), active='admin')
    editing.release(c, *SETTINGS_LOCK, req.user)
    new = {key: req.text(key, label, limit=limit, required=False, multiline=multiline) for key, label, limit, multiline in TEXT_SETTINGS}
    new['dues_cents'] = req.pesos('dues', 'Monthly dues')
    new['penalty_rate_percent'] = _whole(req, 'penalty_rate_percent', 'Penalty rate', 0, 100)
    for key in ('show_penalty_note', 'show_disconnection_note', 'dues_on_water_bill'):
        new[key] = req.checkbox(key)
    for key, label in DAY_FIELDS:
        new[key] = _whole(req, key, label, 1, 28)
    new['maynilad_rate_per_m3'] = _rate_text(req.text('maynilad_rate_per_m3', 'Maynilad rate', limit=16))
    new['disconnect_after_months'] = _whole(req, 'disconnect_after_months', 'Months before disconnection', 1, 12)
    confirmed = req.choice('policy_confirmed', [value for value, _ in YES_NO], 'answer') == 'yes'
    new['policy_confirmed'] = confirmed
    changes = {key: value for key, value in new.items() if current.get(key) != value}
    if confirmed and not current['policy_confirmed']:
        changes.update(policy_confirmed_by=req.user['id'], policy_confirmed_at=db.now())
    if not changes:
        return Redirect('/admin', ('info', 'Nothing was changed.' + editing.kept_note(kept, SETTINGS_LABELS, who)))
    for key, value in changes.items():
        billing.set_setting(c, key, value, req.user)
    if 'dues_cents' in changes:
        cycle.refresh_drafts(c)
    audit.log(c, req.user, 'settings.update', 'settings', 'office', {key: current.get(key) for key in changes}, changes)
    if confirmed:
        alerts.resolve_alert(c, 'policy_unconfirmed', 'billing-policy', req.user)
    else:
        alerts.raise_alert(c, 'policy_unconfirmed', 'billing-policy',
                           'Billing rules still need the office to confirm them (penalty, dues, rates).', '/admin', 'warn')
    return Redirect('/admin', ('success', 'Settings saved.' + editing.kept_note(kept, SETTINGS_LABELS, who)))


def _whole(req, name, label, low, high):
    text = req.text(name, label, limit=4)
    if not text.isdigit() or not low <= int(text) <= high:
        raise UserError(f'{label} must be a whole number from {low} to {high}.')
    return int(text)


def _rate_text(text):
    try:
        cents = parse_pesos(text)
    except UserError:
        raise UserError('Enter the Maynilad rate like 56.68.') from None
    return f'{Decimal(cents) / 100:.2f}'


# --- receipt printing ------------------------------------------------------------------------------------

NUMBER_PATTERN = re.compile(r'-?\d{1,3}(\.\d{1,2})?')


PAPERS = (('215.9x279.4', 'Letter, 8.5 x 11 in (the office\'s LX-310)'), ('210x297', 'A4'))
NUDGE_STEPS = (('0.5', '0.5 mm'), ('1', '1 mm'), ('5', '5 mm'))


@route('GET', '/admin/receipts', roles=ADMIN)
def receipt_printing_page(req):
    """The receipt layout editor: the receipt drawn full size with the sample details, which the administrator drags
    or nudges onto the form's lines. Every value also has its number box under "Exact numbers"."""
    form_key = req.query.get('form', 'OR')
    if form_key not in receipts.FORMS:
        raise NotFound('No such receipt form.')
    with db.connect() as c:
        values = receipts.calibration(c, form_key)
    form = receipts.FORMS[form_key]
    measured = receipts.measured_calibration(form_key)
    choose = ui.tabs([{'label': receipts.FORMS[key].name, 'href': f'/admin/receipts?form={key}', 'current': key == form_key}
                      for key in receipts.FORMS])
    numbers = [_number_box(label, name, values[name], measured[name]) for name, label, _, _ in receipts.CALIBRATION_FIELDS]
    for key, label in receipts.DETAIL_LABELS.items():
        x, y, size = receipts.detail_adjustment(values, key)
        numbers += [_number_box(f'{label}: right (mm, negative = left)', f'fx_{key}', x, 0),
                    _number_box(f'{label}: down (mm, negative = up)', f'fy_{key}', y, 0),
                    _number_box(f'{label}: letter size (%)', f'fs_{key}', size, 100)]
    paper = f"{values['width']:g}x{values['height']:g}"
    papers = PAPERS if paper in dict(PAPERS) else PAPERS + ((paper, f"Saved before: {values['width']:g} x {values['height']:g} mm"),)
    picks = [('all', 'Everything together')] + list(receipts.DETAIL_LABELS.items())
    tools = ui.raw(
        '<div class="rp-tools">'
        f'<label class="rp-tool">What to move {_plain_select("data-rp-pick", picks)}</label>'
        f'<label class="rp-tool">Each press moves {_plain_select("data-rp-step", NUDGE_STEPS)}</label>'
        '<div class="rp-arrows" role="group" aria-label="Move">'
        '<button class="btn btn-secondary" type="button" data-rp-nudge="0,-1">Up</button>'
        '<button class="btn btn-secondary" type="button" data-rp-nudge="-1,0">Left</button>'
        '<button class="btn btn-secondary" type="button" data-rp-nudge="1,0">Right</button>'
        '<button class="btn btn-secondary" type="button" data-rp-nudge="0,1">Down</button></div>'
        '<div class="rp-arrows" role="group" aria-label="Letter size">'
        '<button class="btn btn-secondary" type="button" data-rp-size="-5">Smaller letters</button>'
        '<button class="btn btn-secondary" type="button" data-rp-size="5">Bigger letters</button></div>'
        f'<label class="rp-tool">Paper in the printer {_plain_select("data-rp-paper", papers, paper)}</label>'
        '<label class="rp-tool rp-check"><input type="checkbox" data-rp-grid> Show a 5 mm grid</label>'
        '<p class="rp-readout" data-rp-readout aria-live="polite"></p>'
        '<button class="btn btn-secondary" type="button" data-rp-reset>Put back the measured positions</button>'
        '</div>')
    sheet = receipts.render_official(receipts.sample_model(), form_key=form_key, signature_spot=True)
    exact = (ui.raw('<details class="rp-exact"><summary>Exact numbers</summary><div class="rp-exact-grid">') + ui.join(numbers)
             + ui.raw('</div></details>'))
    body = ui.join([ui.raw('<div class="rp-editor" data-rp-editor>'), tools, sheet, ui.raw('</div>'), exact,
                    ui.reason('Why is it being adjusted?')])
    test = ui.join([ui.button_link(f'/admin/receipts/{form_key}/test', 'Print a test page', kind='secondary'),
                    ui.button_link(f'/admin/receipts/{form_key}/test?on=receipt', 'Test on a real receipt', kind='secondary')])
    lead = ('Where the details print on the pre-printed receipts, set once per printer. 1. Print a test page on plain '
            'paper and hold it over a real receipt against the light. 2. On the receipt below, drag what is off onto its '
            'gray line, or choose it and press the arrows. 3. Save and test again. "Put back the measured positions" '
            f'returns to the layout the office printed with. Saved changes print on every {form.name} after this.')
    editor = ui.form(f'/admin/receipts/{form_key}', req.user['csrf'], body, 'Save', secondary=test)
    href = f'/receipts/{form_key}/layout.css?v={receipts.layout_version(values)}'
    page = ui.join([ui.heading('Receipt printing', lead, crumbs=[('Admin', '/admin'), 'Receipt printing']),
                    _tabs('receipts'), choose, ui.raw(f'<section class="section wide" id="{form_key}">'), editor,
                    ui.raw('</section>')])
    return req.page('Receipt printing', page, active='admin', live=False, layout_href=href)


def _number_box(label, name, value, default):
    return ui.field(label, name, value=f'{value:g}', attrs=f'inputmode="decimal" data-rp-input data-default="{default:g}"')


def _plain_select(hook, options, value=''):
    """A choice that only drives the editor in the browser: no name, so it is never sent with the form."""
    items = ''.join(f'<option value="{ui.esc(key)}"{" selected" if key == value else ""}>{ui.esc(label)}</option>'
                    for key, label in options)
    return f'<select {hook}>{items}</select>'


@route('POST', '/admin/receipts/{type}', roles=ADMIN, reason=True)
def save_receipt_printing(req, c):
    form_key = req.params['type']
    if form_key not in receipts.FORMS:
        raise NotFound('No such receipt form.')
    before = receipts.calibration(c, form_key)
    new = {name: _calibration_number(req, name, label, low, high) for name, label, low, high in receipts.CALIBRATION_FIELDS}
    if receipts.lies_on_its_side(new):
        raise UserError('The page must be taller than it is wide, or the printer types sideways across the receipt. '
                        'Leave it at 215.9 wide and 279.4 tall (Letter), also for the small receipt paper.')
    unknown = sorted(name for name in req.form if name[:3] in ('fx_', 'fy_', 'fs_') and name[3:] not in receipts.DETAIL_LABELS)
    if unknown:
        raise UserError(f'Unknown detail on the receipt: {unknown[0][3:]}.')
    limit, (smallest, biggest) = receipts.DETAIL_MOVE_LIMIT_MM, receipts.DETAIL_SIZE_RANGE
    fields = {}
    for key, label in receipts.DETAIL_LABELS.items():
        # A form without a detail's boxes (saved before the editor) leaves that detail where it was measured.
        x = _calibration_number(req, f'fx_{key}', f'{label}: right', -limit, limit, missing=0)
        y = _calibration_number(req, f'fy_{key}', f'{label}: down', -limit, limit, missing=0)
        size = _calibration_number(req, f'fs_{key}', f'{label}: letter size', smallest, biggest, missing=100)
        if (x, y, size) != (0, 0, 100):
            fields[key] = {'x': x, 'y': y, 'size': size}
    new['fields'] = fields
    if new == before:   # a repeat press stores nothing new
        return Redirect(f'/admin/receipts?form={form_key}', ('info', 'Nothing was changed.'))
    billing.set_setting(c, f'receipt_form_{form_key}', new, req.user)
    audit.log(c, req.user, 'settings.receipt_form', 'setting', f'receipt_form_{form_key}', before, new)
    return Redirect(f'/admin/receipts?form={form_key}', ('success', 'Saved. Print a test page to check.'))


def _calibration_number(req, name, label, low, high, *, missing=None):
    text = req.form.get(name, '').strip()
    if not text and missing is not None:
        return missing
    if not NUMBER_PATTERN.fullmatch(text) or not low <= float(text) <= high:
        raise UserError(f'{label} must be a number from {low} to {high}.')
    return round(float(text), 1)


@route('GET', '/admin/receipts/{type}/test', roles=ADMIN)
def receipt_test_page(req):
    form_key = req.params['type']
    if form_key not in receipts.FORMS:
        raise NotFound('No such receipt form.')
    with db.connect() as c:
        values = receipts.calibration(c, form_key)
    on_receipt = req.query.get('on') == 'receipt'
    crumbs = [('Admin', '/admin'), ('Receipt printing', '/admin/receipts'), 'Test on a real receipt' if on_receipt else 'Test page']
    page = receipt_document(req, 'Receipt test page', crumbs, receipts.sample_model(), values, '', form_key=form_key, test=True,
                            test_on_receipt=on_receipt)
    return Response(200, page.encode('utf-8'))


# --- users -----------------------------------------------------------------------------------------------

@route('GET', '/admin/users', roles=ADMIN)
def users_page(req):
    with db.connect() as c:
        users = c.all('SELECT id, username, display_name, role, active, must_change_password FROM users ORDER BY active DESC, username')
    rows = [[_link(f"/admin/users/{u['id']}", u['username']), u['display_name'], dict(ROLE_OPTIONS)[u['role']],
             ui.pill('Active', 'success') if u['active'] else ui.pill('Turned off', 'neutral'),
             'Must choose a new password' if u['must_change_password'] else '—'] for u in users]
    fields = ui.join([
        ui.field('Username', 'username', hint='Letters and numbers, for example: maria', attrs='autocomplete="off" autocapitalize="none"'),
        ui.field('Full name', 'display_name', required=False),
        ui.select('Role', 'role', ROLE_OPTIONS, value='staff'),
        ui.field('Temporary password', 'password', type='password', hint=f'At least {auth.PASSWORD_MIN_LENGTH} characters. They must change it when they first sign in.',
                 attrs='autocomplete="new-password"'),
        ui.reason('Why is this person being added?'),
    ])
    body = ui.join([
        ui.section('People who can sign in', ui.table(['Username', 'Name', 'Role', 'Status', 'Password'], rows)),
        ui.section('Add a person', ui.form('/admin/users/new', req.user['csrf'], fields, 'Add person')),
    ])
    return _page(req, 'Users', body, 'users')


@route('POST', '/admin/users/new', roles=ADMIN, reason=True)
def create_user(req, c):
    role = req.choice('role', [value for value, _ in ROLE_OPTIONS], 'role')
    user_id = auth.create_user(c, req.form.get('username', ''), req.text('display_name', 'Full name', limit=80, required=False),
                               req.form.get('password', ''), role, actor=req.user, must_change_password=True)
    return Redirect(f'/admin/users/{user_id}', ('success', 'Person added. Give them the temporary password in person.'))


@route('GET', '/admin/users/{id}', roles=ADMIN)
def user_page(req):
    with db.connect() as c:
        user = load_user(c, req.params['id'])
    base = f"/admin/users/{user['id']}"
    toggle_label = 'Turn off this account' if user['active'] else 'Turn this account back on'
    body = ui.join([
        ui.facts([('Username', user['username']), ('Name', user['display_name']), ('Role', dict(ROLE_OPTIONS)[user['role']]),
                  ('Status', 'Active' if user['active'] else 'Turned off')]),
        ui.section('Name and username', ui.form(f'{base}/profile', req.user['csrf'], ui.join([
            profile_fields(user), ui.reason('Why are they being changed?')]), 'Save name and username')),
        ui.section('Change role', ui.form(f'{base}/role', req.user['csrf'], ui.join([
            ui.select('Role', 'role', ROLE_OPTIONS, value=user['role']), ui.reason('Why is the role being changed?')]), 'Save role',
            confirm='Change this person’s role? It changes what they can see and do.')),
        ui.section('Reset password', ui.form(f'{base}/reset', req.user['csrf'], ui.join([ui.field(
            'New temporary password', 'password', type='password', hint=f'At least {auth.PASSWORD_MIN_LENGTH} characters. They must change it at their next sign in.',
            attrs='autocomplete="new-password"'), ui.reason('Why is it being reset?')]), 'Reset password',
            confirm='Reset this person’s password? Their old password stops working.')),
        ui.section(toggle_label, ui.form(f'{base}/active', req.user['csrf'], ui.reason(), toggle_label, danger=bool(user['active']),
                                        confirm='Yes, turn it off' if user['active'] else '')),
    ])
    name = user['display_name'] or user['username']
    crumbs = [('Admin', '/admin'), ('Users', '/admin/users'), name]
    heading = ui.heading(name, crumbs=crumbs, actions=ui.join([
        ui.button_link(f"/activity?person={user['id']}", 'What they did', kind='secondary'),
        ui.button_link(f"/activity?record=user:{user['id']}", 'Account history', kind='secondary'),
        ui.button_link('/admin/users', 'All users', kind='secondary')]))
    return req.page(user['username'], ui.join([heading, body]), active='admin')


@route('POST', '/admin/users/{id}/profile', roles=ADMIN, reason=True)
def change_profile(req, c):
    user = load_user(c, req.params['id'])
    changed = auth.update_profile(c, req.user, user, req.form.get('username', ''), req.text('display_name', 'Full name', limit=80, required=False),
                                  reason=req.text('reason', 'Reason', limit=ui.REASON_MAX))
    return Redirect(f"/admin/users/{user['id']}", ('success', 'Name and username saved.') if changed else ('info', 'Nothing was changed.'))


@route('POST', '/admin/users/{id}/role', roles=ADMIN, reason=True)
def change_role(req, c):
    user = load_user(c, req.params['id'])
    role = req.choice('role', [value for value, _ in ROLE_OPTIONS], 'role')
    target = f"/admin/users/{user['id']}"
    if role == user['role']:
        return Redirect(target, ('info', 'Nothing was changed.'))
    set_role(c, req.user, user, role)
    return Redirect(target, ('success', 'Role changed.'))


@route('POST', '/admin/users/{id}/active', roles=ADMIN, reason=True)
def toggle_active(req, c):
    user = load_user(c, req.params['id'])
    target = f"/admin/users/{user['id']}"
    set_active(c, req.user, user, not user['active'])
    return Redirect(target, ('success', 'Account turned off. That person is signed out everywhere.' if user['active']
                             else 'Account turned back on.'))


def set_role(c, actor, user, role, *, reason='', reverts_id=None):
    if user['role'] == 'admin':
        _require_another_admin(c, user['id'])
    c.execute('UPDATE users SET role = ? WHERE id = ?', (role, user['id']))
    audit.log(c, actor, 'user.role', 'user', user['id'], {'role': user['role']}, {'role': role}, reason=reason, reverts_id=reverts_id)


def set_active(c, actor, user, active, *, reason='', reverts_id=None):
    if not active and user['role'] == 'admin':
        _require_another_admin(c, user['id'])
    c.execute('UPDATE users SET active = ? WHERE id = ?', (int(active), user['id']))
    if not active:
        auth.destroy_user_sessions(c, user['id'])
    audit.log(c, actor, 'user.activate' if active else 'user.deactivate', 'user', user['id'], {'active': not active}, {'active': active},
              reason=reason, reverts_id=reverts_id)


@route('POST', '/admin/users/{id}/reset', roles=ADMIN, reason=True)
def reset_password(req, c):
    user = load_user(c, req.params['id'])
    auth.set_password(c, user['id'], req.form.get('password', ''), actor=req.user)
    auth.require_password_change(c, user['id'], req.user)
    return Redirect(f"/admin/users/{user['id']}", ('success', 'Password reset. They must choose a new one when they sign in.'))


def _require_another_admin(c, user_id):
    # Postgres runs READ COMMITTED: lock the admin rows so two admins demoting each other at the
    # same moment cannot both pass the count. SQLite's write lock already serializes this.
    lock = ' FOR UPDATE' if c.dialect == 'postgres' else ''
    admins = c.all(f"SELECT id FROM users WHERE role = 'admin' AND active = 1{lock}")
    if not any(row['id'] != user_id for row in admins):
        raise UserError('This is the last administrator. Make someone else an administrator first.')


def load_user(c, user_id):
    user = c.one('SELECT id, username, display_name, role, active, must_change_password FROM users WHERE id = ?', (user_id,))
    if user is None:
        raise NotFound('That user was not found.')
    return user


# --- rate plans ----------------------------------------------------------------------------------------------

@route('GET', '/admin/rates', roles=ADMIN)
def rates_page(req):
    with db.connect() as c:
        plans = c.all('SELECT id, label, config, effective_from, created_at, note FROM rate_plans '
                      'ORDER BY effective_from DESC, created_at DESC')
        current = billing.current_plan(c)
    current_id = current['id'] if current else ''
    today = db.today()

    def state(plan):
        if plan['id'] == current_id:
            return ui.pill('In use today', 'success')
        return ui.pill('Starts later', 'info') if plan['effective_from'] > today else ui.pill('Past', 'neutral')

    # One version at a time, picked from a drop-down (the office did not want one long Excel-like list).
    chosen_id = req.list_filter('version', tuple(p['id'] for p in plans) + ('',), default=current_id or (plans[0]['id'] if plans else ''))
    chosen = next((p for p in plans if p['id'] == chosen_id), None)
    shown = ''
    if chosen:
        picker = ui.raw('<form class="form filters" method="get" action="/admin/rates">') + ui.select(
            'Rate version', 'version', [(p['id'], f"{p['label']} · starts {statements.long_date(p['effective_from'])}") for p in plans], value=chosen_id
        ) + ui.raw('</form>')
        shown = ui.join([picker, ui.section(chosen['label'], _brackets_table(billing.plan_config(chosen)),
                                            lead=f"Starts {statements.long_date(chosen['effective_from'])}" + (f" · {chosen['note']}" if chosen['note'] else '')),
                         ui.section('What the water costs', _examples_table(billing.plan_config(chosen)),
                                    lead='Water only, worked out with these rates. Dues and system loss are added on the statement.')])
    history = ui.table(['Version', 'Starts on', 'Why it changed', ''],
                       [[ui.raw(f'<a href="/admin/rates?version={ui.esc(p["id"])}">{ui.esc(p["label"])}</a>'), statements.long_date(p['effective_from']),
                         p['note'] or '—', state(p)] for p in plans], empty='No rate versions yet.')
    actions = ui.button_link('/admin/rates/new', 'New rate version')
    body = ui.join([ui.notice('Rates are never edited. A change is a new version with its own start date; old bills keep the rates they were made with.'),
                    actions, shown, ui.section('All versions', history)])
    return _page(req, 'Water rates', body, 'rates')


def _brackets_table(config):
    """Every bracket of a version, both types side by side: all the rows are added up on a bill."""
    rows = []
    for index, (bracket, *amounts) in enumerate(billing.shared_brackets(config)):
        label = billing.bracket_label(bracket) + (' (minimum)' if index == 0 and bracket.flat else '')
        rows.append([label, 'Flat amount' if bracket.flat else 'Per m³',
                     *[ui.money(cents) + ('' if bracket.flat else ' per m³') for cents in amounts]])
    return ui.table(['Water used', 'Charged as', 'Residential', 'Commercial'], rows, numeric_cols=(2, 3), fixed_order=True)


def _examples_table(config):
    rows = [[f'{use} m³', *[ui.money(_water_cents(config, category, use)) for category in billing.CATEGORIES]] for use in EXAMPLE_USES]
    return ui.table(['Water used', 'Residential', 'Commercial'], rows, numeric_cols=(1, 2), fixed_order=True)


def _water_cents(config, category, use):
    return billing.calculate('0', str(use), config, category).water_cents


RATE_START_HINT = (f'A month\'s bills use the rates in force on the {cycle.RATE_DAY}th of that month. To change December\'s bills, '
                   f'start on December 1 to {cycle.RATE_DAY}; a later day changes January\'s. To fix a typo, save the version '
                   'again with the same start date: the newest one counts, and draft bills follow it.')
# Jorell, 2026-12-15: the office sets the brackets themselves ("tayo na maglagay ng braket"); all rows are added up.
BRACKETS_LEAD = ('Each row is one bracket. It starts just above the row before it and ends at its "Up to". A flat amount is '
                 'charged once when the water used reaches that bracket; an amount per m³ is charged for each m³ inside it. '
                 'A bill adds up every bracket the water reaches. Leave "Up to" empty on the last bracket: it covers '
                 'everything above. To add a bracket, fill an empty row (rows are put in order of "Up to"); to take one '
                 'out, empty its boxes.')
# A water charge this many times higher or lower than with the version it replaces is asked about before saving.
RATE_JUMP = 2


@route('GET', '/admin/rates/new', roles=ADMIN)
def new_rates_page(req):
    with db.connect() as c:
        config = billing.plan_config(billing.current_plan(c) or billing.get_plan(c, '6f1d0000-0000-4000-8000-0000000000a1'))
    typed = {}
    for index, (bracket, *amounts) in enumerate(billing.shared_brackets(config)):
        typed[_bracket_name('upto', index)] = '' if bracket.upper is None else format_reading(bracket.upper)
        typed[_bracket_name('kind', index)] = 'flat' if bracket.flat else 'per_m3'
        for category, cents in zip(billing.CATEGORIES, amounts):
            typed[_bracket_name(category, index)] = billing.cents_text(cents)
    return _page(req, 'New water rates', _rates_form(req, typed), 'rates', parent=('Water rates', '/admin/rates'))


def _bracket_name(field, index):
    return f'{field}_{index}'


def _bracket_row_count(typed):
    used = [index for index in range(billing.MAX_BRACKETS)
            if any(typed.get(_bracket_name(field, index)) for field in ('upto', 'residential', 'commercial'))]
    return min(billing.MAX_BRACKETS, (max(used) + 1 if used else 0) + EMPTY_BRACKET_ROWS)


def _bracket_row(index, typed):
    def box(field, label, attrs):
        name = _bracket_name(field, index)
        return ui.raw(f'<input class="grid-input" type="text" name="{name}" value="{ui.esc(typed.get(name, ""))}" {attrs} '
                      f'aria-label="Row {index + 1} {label}">')
    kind_name = _bracket_name('kind', index)
    options = ''.join(f'<option value="{key}"{" selected" if key == typed.get(kind_name, "per_m3") else ""}>{ui.esc(label)}</option>'
                      for key, label in BRACKET_KINDS.items())
    money = 'inputmode="decimal" maxlength="14" autocomplete="off"'
    return [str(index + 1), box('upto', 'up to m³', 'inputmode="numeric" maxlength="5" autocomplete="off"'),
            ui.raw(f'<select name="{kind_name}" aria-label="Row {index + 1} charged as">{options}</select>'),
            box('residential', 'residential amount', money), box('commercial', 'commercial amount', money)]


def _rates_form(req, typed, problem=''):
    brackets = ui.table(['Row', 'Up to (m³)', 'Charged as', 'Residential ₱', 'Commercial ₱'],
                        [_bracket_row(index, typed) for index in range(_bracket_row_count(typed))], numeric_cols=(3, 4), fixed_order=True)
    fields = ui.join([
        problem,
        ui.field('Name of this version', 'label', value=typed.get('label', ''), hint='For example: November 2026 brackets'),
        ui.field('Starts on', 'effective_from', type='date', value=typed.get('effective_from', ''), hint=RATE_START_HINT),
        ui.field('Why are the rates changing?', 'note', type='textarea', value=typed.get('note', ''), attrs='maxlength="300"',
                 hint='For example: board resolution of Nov 2026; temporary until March. Shown in the rates history.'),
        ui.section('Brackets', brackets, lead=BRACKETS_LEAD),
    ])
    form = ui.form('/admin/rates/new', req.user['csrf'], fields, 'Save new rates', secondary=ui.button_link('/admin/rates', 'Cancel', kind='secondary'),
                   confirm='Save these water rates? Every bill from their start month on uses them, and draft bills are worked out again.')
    return ui.join([ui.raw('<div class="wide">'), form, ui.raw('</div>')])


@route('POST', '/admin/rates/new', roles=ADMIN)
def create_rates(req, c):
    # Any refusal shows the form again with everything typed: a whole table of amounts is too much to type twice.
    try:
        return _save_rates(req, c)
    except UserError as error:
        problem = ui.notice(str(error), 'danger')
    except _BigChange as change:
        problem = ui.join([ui.notice(str(change), 'warn'),
                           ui.checkbox('Yes, these amounts are right', 'confirm_jump', hint='Tick this, then press Save new rates again.')])
    typed = {key: req.form.get(key, '') for key in ('label', 'effective_from', 'note', *(
        _bracket_name(field, index) for index in range(billing.MAX_BRACKETS) for field in BRACKET_FIELDS))}
    body = ui.join([ui.heading('New water rates', crumbs=[('Admin', '/admin'), ('Water rates', '/admin/rates'), 'New water rates']),
                    _tabs('rates'), _rates_form(req, typed, problem)])
    raise ShowPage('New water rates', body, active='admin', status=400)


class _BigChange(Exception):
    """Amounts far from the version they replace: saved only once the person ticks that they are right."""


def _save_rates(req, c):
    label = req.text('label', 'Name of this version', limit=120)
    effective_from = req.date('effective_from', 'Start date')
    note = req.text('note', 'Why the rates are changing', limit=300, multiline=True)
    if c.scalar('SELECT 1 FROM rate_plans WHERE label = ? AND effective_from = ?', (label, effective_from)):
        raise UserError('A rate version with this name and start date already exists. To fix a typo, give it another name, '
                        'for example "' + label + ' (fixed)".')
    config = billing.brackets_config(_typed_brackets(req))
    billing.validate_plan_config(config)
    replaced = billing.current_plan(c, effective_from)
    if replaced and req.form.get('confirm_jump') != 'yes':
        jumps = _rate_jumps(billing.plan_config(replaced), config)
        if jumps:
            raise _BigChange(f'With these rates the water costs more than {RATE_JUMP} times more or less than with "{replaced["label"]}": '
                             + '; '.join(jumps) + '. Check them for a typo.')
    plan_id = c.insert('rate_plans', {'label': label, 'config': json.dumps(config, sort_keys=True), 'effective_from': effective_from,
                                      'note': note, 'created_at': db.now(), 'created_by': req.user['id']})
    audit.log(c, req.user, 'rate_plan.create', 'rate_plan', plan_id, None,
              {'label': label, 'effective_from': effective_from, 'config': config}, reason=note)
    drafts = len(cycle.refresh_drafts(c))
    first = effective_from[:7] if int(effective_from[8:]) <= cycle.RATE_DAY else statements.add_months(effective_from[:7], 1)
    worked = f' {drafts} draft bill{"s" if drafts != 1 else ""} worked out again.' if drafts else ''
    return Redirect('/admin/rates', ('success', f'New rates saved. They apply from {statements.long_date(effective_from)}: '
                                                f'bills of {statements.month_label(first)} onward.{worked}'))


def _typed_brackets(req):
    """[(up to m³ or None, flat, residential cents, commercial cents)] in order; UserError names the row."""
    closed, open_rows = [], []
    for index in range(billing.MAX_BRACKETS):
        if not any(req.form.get(_bracket_name(field, index), '').strip() for field in ('upto', 'residential', 'commercial')):
            continue   # the kind alone is the drop-down's own value: an empty row
        try:
            upto = req.form.get(_bracket_name('upto', index), '').strip()
            if upto and not UPTO_PATTERN.fullmatch(upto):
                raise UserError(f'"Up to" must be a whole number of m³, like 10 (not "{upto}").')
            flat = req.choice(_bracket_name('kind', index), BRACKET_KINDS, 'charged as') == 'flat'
            amounts = []
            for category in billing.CATEGORIES:
                cents = req.pesos(_bracket_name(category, index), f'{category.title()} amount')
                if cents <= 0:
                    raise UserError(f'the {category} amount must be more than ₱0.')
                amounts.append(cents)
        except UserError as error:
            raise UserError(f'Row {index + 1}: {error}') from None
        row = (Decimal(upto) if upto else None, flat, *amounts)
        (closed if upto else open_rows).append(row)
    if len(open_rows) != 1:
        raise UserError('Leave "Up to" empty on exactly one bracket, the last one: it covers everything above the others.'
                        if open_rows else 'The last bracket needs an empty "Up to": it covers everything above the others.')
    rows = sorted(closed) + open_rows
    tops = [row[0] for row in closed]
    if len(set(tops)) != len(tops):
        raise UserError('Two brackets end at the same "Up to". Each bracket needs its own.')
    if rows[0][0] is not None and rows[0][0] <= 0:
        raise UserError('"Up to" must be more than 0 m³.')
    for position, category in enumerate(billing.CATEGORIES):
        per_m3 = [row[2 + position] for row in rows if not row[1]]
        if per_m3 != sorted(per_m3):
            raise UserError(f'The {category} amounts per m³ go down somewhere: each bracket must cost the same or more per m³ than the one before it.')
    return rows


def _rate_jumps(old_config, new_config):
    jumps = []
    for category in billing.CATEGORIES:
        for use in EXAMPLE_USES:
            old, new = _water_cents(old_config, category, use), _water_cents(new_config, category, use)
            if old > 0 and not old / RATE_JUMP <= new <= old * RATE_JUMP:
                jumps.append(f'{category} {use} m³ {format_pesos(old)} to {format_pesos(new)}')
    return jumps


# --- Maynilad bill and system loss ------------------------------------------------------------------------------

# The form's boxes by name: two people may fill in one month, so a save from a page opened before the other's is merged
# box by box (editing.merge_form) and never wipes what they added. The system loss has no box: it is worked out from the
# readings (Jorell, 2026-12-18: "hindi inii-input, kino-compute ng system").
MAYNILAD_LABELS = {'maynilad_bill': 'Total Maynilad bill', **{f'{key}_m3': f'{label} mother meter' for key, label in billing.MOTHER_METERS},
                   'maynilad_m3': 'Total Maynilad cubic metres',
                   'charge_loss': 'Charge the system loss to the homeowners', 'has_subsidy': 'The HOA pays part of the system loss', 'subsidy_percent': 'HOA subsidy'}
MAYNILAD_CANONICAL = {'maynilad_bill': parse_pesos, 'subsidy_percent': int,
                      **{name: lambda text: billing.parse_cubic_meters(text, 'Cubic metres')
                         for name in ('maynilad_m3', *(f'{key}_m3' for key, _ in billing.MOTHER_METERS))}}
LATER = 'can be added later'


def _maynilad_text(figures):
    """A month's saved figures as the form shows them."""
    meters, subsidy = figures.get('meters') or {}, int(figures.get('subsidy_percent', 0))
    return {'maynilad_bill': _money_text(figures.get('maynilad_bill_cents')),
            **{f'{key}_m3': _cubic_text(meters.get(key)) for key, _ in billing.MOTHER_METERS},
            'maynilad_m3': _cubic_text(figures.get('maynilad_m3')), 'charge_loss': 'yes' if billing.charges_loss(figures) else '', 'has_subsidy': 'yes' if subsidy else '',
            'subsidy_percent': str(subsidy) if subsidy else ''}


def _maynilad_version(c, period):
    return c.scalar('SELECT version FROM settings WHERE key = ?', (billing.bulk_key(period),)) or 0


@route('GET', '/admin/maynilad', roles=ADMIN)
def maynilad_page(req):
    with db.connect() as c:
        period = req.query.get('period') or billing.current_period(c)
        if not billing.PERIOD_PATTERN.fullmatch(period):
            raise NotFound('That billing month is not valid.')
        figures = billing.get_bulk_water(c, period) or {}
        version = _maynilad_version(c, period)
        use = phase_totals.month_use(c, period)
        saved = c.all('SELECT key, value FROM settings WHERE key LIKE ? ORDER BY key DESC LIMIT 24',
                      (billing.BULK_KEY_PREFIX + '%',))
    month = statements.month_label(period)
    rates = billing.bulk_rates(figures)
    text = _maynilad_text(figures)
    result = ''
    worked = phase_totals.worked_out_loss(figures, use)
    if figures and worked is not None and worked != phase_totals.saved_loss(figures):
        saved_loss = phase_totals.saved_loss(figures)
        result = ui.notice((f'The system loss saved for {month} ({saved_loss[0]:,} m³, {format_pesos(saved_loss[1])}) is not what the '
                            f'readings give now ({worked[0]:,} m³, {format_pesos(worked[1])}). Press Save below to work it out again'
                            if saved_loss else f'Every phase of {month} is read. Press Save below to work out the system loss')
                           + (' and put it on the draft bills, before they are issued.' if billing.charges_loss(figures) else '.'), 'warn')
    elif figures and not rates and (typed_missing := [label for label in billing.bulk_missing(figures) if 'system loss' not in label]):
        # The loss itself is never typed: what keeps it out is in the breakdown below.
        result = ui.notice(f'{month} is saved but not complete. Still missing: {", ".join(typed_missing)}. '
                           'No system loss is worked out until these are filled in.', 'warn')
    if rates:
        result = ui.join([result, ui.section(f'Rates for {month}', ui.facts([
            ('Maynilad rate', f"{format_pesos(figures['maynilad_bill_cents'])} ÷ {figures['maynilad_m3']} m³ = ₱{rates.maynilad_rate} per m³"),
            ('System loss', f"{format_pesos(figures['loss_cents'])} ÷ {figures['loss_m3']} m³ = ₱{rates.loss_rate} per m³"),
            *([('HOA subsidy', f'{rates.subsidy_percent}%')] if rates.subsidy_percent else []),
            *([('Mother meters', ' + '.join(f"{label} {Decimal(figures['meters'][key]):,} m³" for key, label in billing.MOTHER_METERS
                                             if key in figures['meters']))]
              if figures.get('meters') else []),
            ('Charged to homeowners', f'₱{rates.charged_loss_rate} per m³ of water used, as a separate "System loss" line' if rates.is_charged
             else 'No. The bills of this month have no system loss. What is still owed from older months stays on the statement'),
        ]))])
    fields = ui.join([
        ui.raw(f'<input type="hidden" name="period" value="{ui.esc(period)}">'),
        editing.version_fields(version, text),
        ui.field('Total Maynilad bill (₱)', 'maynilad_bill', value=text['maynilad_bill'], required=False, optional_tag=LATER,
                 attrs='inputmode="decimal"', hint='Both mother meters together, for example 3,215,356.84'),
        # Office, 2026-12-12: the village has two mother meters, Gen. Luis and Llano; the bill's m³ is both together.
        *[ui.field(f'{label} mother meter cubic metres', f'{key}_m3', value=text[f'{key}_m3'],
                   attrs='inputmode="decimal"', required=False) for key, label in billing.MOTHER_METERS],
        ui.field('Total Maynilad cubic metres', 'maynilad_m3', value=text['maynilad_m3'], attrs='inputmode="decimal"',
                 required=False, optional_tag=LATER, hint='Leave empty to add the two mother meters. For example 55,619'),
        ui.checkbox(MAYNILAD_LABELS['charge_loss'], 'charge_loss', checked=bool(text['charge_loss']),
                    hint='Leave it unticked when the homeowners do not pay system loss this month. Unpaid system loss of older months '
                         'stays on their statements either way.'),
        ui.raw('<div data-if="charge_loss">'),
        # Office, 2026-12-12: a subsidy is decided now and then; unticked, the box is hidden (and not sent) and it is 0.
        ui.checkbox('The HOA pays part of the system loss (subsidy)', 'has_subsidy', checked=bool(text['has_subsidy'])),
        ui.raw('<div data-if="has_subsidy">'),
        ui.field('HOA subsidy (% of system loss the HOA pays)', 'subsidy_percent', value=text['subsidy_percent'] or '0',
                 attrs='inputmode="numeric"', hint='June 2026 was 50.'),
        ui.raw('</div></div>'),
        ui.reason('Where are these figures from?', required=False, hint='For example: Maynilad bill received November 20.'),
    ])
    pick = ui.join([ui.raw('<form class="form filters" method="get" action="/admin/maynilad">'),
                    ui.field('Billing month', 'period', type='month', value=period),
                    ui.raw('<div class="form-actions"><button class="btn btn-secondary" type="submit">Show</button></div></form>')])
    saved_months = [(row['key'][len(billing.BULK_KEY_PREFIX):], json.loads(row['value'])) for row in saved if json.loads(row['value'])]
    # The subsidy column only while some month has one (office: "para wala na sa reporting" when there is none).
    with_subsidy = any(int(kept.get('subsidy_percent', 0)) for _, kept in saved_months)
    with_missing = any(billing.bulk_missing(kept) for _, kept in saved_months)
    history = [[_link(f'/admin/maynilad?period={saved_period}', statements.month_label(saved_period)), *_rate_cells(kept, with_subsidy),
                *([', '.join(billing.bulk_missing(kept)) or '—'] if with_missing else [])]
               for saved_period, kept in saved_months]
    body = ui.join([
        ui.notice('Type the Maynilad bill each month. The system works out the system loss itself: the Maynilad bill less '
                  'what every phase used and is charged, once every phase is read. Then the rate per m³ the way the office does: '
                  'total bill ÷ cubic metres, and system loss amount ÷ its cubic metres. Homeowners are charged only in a month where '
                  'you tick it.'),
        pick, result, _loss_breakdown(month, figures, use),
        ui.section(f'Figures for {month}', ui.form('/admin/maynilad', req.user['csrf'], fields, 'Save and update draft bills',
                                                           confirm='Save the Maynilad bill? Every draft bill of this month is worked out again.', attrs='data-sum'),
                   lead="Save what you have now and add the rest later. Saving also recalculates this month's draft bills. "
                        'Issued bills never change.'),
        ui.section('Saved months', ui.table(['Billing month', 'Maynilad rate', 'System loss', *(['Subsidy'] if with_subsidy else []),
                                             'Charged per m³', *(['Still missing'] if with_missing else [])], history,
                                            empty='Nothing saved yet.', numeric_cols=range(1, 5 if with_subsidy else 4))),
    ])
    return _page(req, 'Maynilad bill and system loss', body, 'maynilad')


@route('POST', '/admin/maynilad', roles=ADMIN)
def save_maynilad(req, c):
    """Saves what is typed; a figure left empty can be added later (Jorell, 2026-12-14). What is typed must still be right."""
    period = req.period('period')
    before = billing.get_bulk_water(c, period)
    kept, who = _merge_maynilad(req, c, period, before or {})
    figures = _typed_maynilad(req)
    month = statements.month_label(period)
    target = f'/admin/maynilad?period={period}'
    if not figures and not before:
        raise UserError('Nothing is typed yet. Type at least one figure of the Maynilad bill, then save.')
    figures, why_no_loss = _with_worked_out_loss(c, period, figures)
    drafts = set_bulk_water(c, req.user, period, before, figures or None)
    note = editing.kept_note(kept, MAYNILAD_LABELS, who)
    updated = f'{drafts} draft bill{"s" if drafts != 1 else ""} updated.{note}'
    if not figures:
        return Redirect(target, ('warn', f'The Maynilad figures of {month} were taken out: every box was empty. {updated}'))
    rates = billing.bulk_rates(figures)
    if rates is None:
        return Redirect(target, ('warn', f'Saved. {why_no_loss or "Still missing for " + month + ": " + ", ".join(billing.bulk_missing(figures)) + "."} '
                                         f'{"No system loss is charged until it is worked out. " if billing.charges_loss(figures) else ""}{updated}'))
    return Redirect(target, ('success', (
        f'Saved. Maynilad rate ₱{rates.maynilad_rate}, system loss ₱{rates.loss_rate}, '
        + (f'charged ₱{rates.charged_loss_rate} per m³' if rates.is_charged else 'not charged to the homeowners') + f'. {updated}')))


def _merge_maynilad(req, c, period, saved):
    """(boxes kept from another person's save, their name). Both changed the same box: the page that asks which to keep."""
    version = editing.posted_version(req)
    if version is None or version == _maynilad_version(c, period):
        return [], ''
    text = _maynilad_text(saved)
    conflicts, kept = editing.merge_form(req, text, MAYNILAD_LABELS, MAYNILAD_CANONICAL)
    who, when = editing.last_change(c, 'settings', billing.bulk_key(period))
    if conflicts:
        raise ShowPage('Maynilad bill', editing.resolver_page(
            req, title='Maynilad bill: choose what to keep', crumbs=[('Admin', '/admin'), ('Maynilad bill', '/admin/maynilad'), 'Choose what to keep'],
            action='/admin/maynilad', labels=MAYNILAD_LABELS, conflicts=conflicts, saved_text=text,
            version=_maynilad_version(c, period), who=who, when=when, cancel=f'/admin/maynilad?period={period}'), active='admin')
    return kept, who


def _typed_maynilad(req):
    """The month's figures as typed, without those left empty; {} when no figure is typed."""
    meters = _mother_meters(req)
    total = req.text('maynilad_m3', 'Maynilad cubic metres', limit=20, required=False)
    both_meters = len(meters) == len(billing.MOTHER_METERS)
    total_m3 = billing.parse_cubic_meters(total, 'Maynilad cubic metres') if total else sum(meters.values()) if both_meters else None
    if both_meters and sum(meters.values()) != total_m3:
        both = ' + '.join(f'{label} {meters[key]:,}' for key, label in billing.MOTHER_METERS)
        raise UserError(f'{both} = {sum(meters.values()):,} m³, but the total Maynilad cubic metres is {total_m3:,}. '
                        'Correct one of them, or leave the total empty to add the two meters.')
    if total_m3 is not None and sum(meters.values()) > total_m3:
        raise UserError(f'One mother meter alone has {sum(meters.values()):,} m³, more than the total Maynilad cubic metres ({total_m3:,}). Correct one of them.')
    figures = {}
    if req.form.get('maynilad_bill', '').strip():
        figures['maynilad_bill_cents'] = req.pesos('maynilad_bill', 'Total Maynilad bill')
        if figures['maynilad_bill_cents'] <= 0:
            raise UserError('The Maynilad bill must be more than zero.')
    if total_m3 is not None:
        figures['maynilad_m3'] = format_reading(total_m3)
    if meters:
        figures['meters'] = {key: format_reading(m3) for key, m3 in meters.items()}
    if not figures:
        return {}
    if not req.checkbox('charge_loss'):
        return {**figures, 'subsidy_percent': 0, 'charge_loss': False}     # nothing is charged, so there is nothing to subsidize
    # The subsidy box is sent only while it is ticked (a hidden box is not sent): no box, no subsidy. Ticked and empty is
    # refused: it would charge the homeowners the whole loss.
    subsidy = _whole(req, 'subsidy_percent', 'HOA subsidy', 0, 100) if req.checkbox('has_subsidy') or req.form.get('subsidy_percent', '').strip() else 0
    return {**figures, 'subsidy_percent': subsidy, 'charge_loss': True}


def _with_worked_out_loss(c, period, figures):
    """(the typed figures with the system loss worked out from the readings, why it is not there in words or ''). The loss
    is the Maynilad bill less what every phase used and is charged (phase_totals.month_use); a loss of zero or less means a
    figure is wrong somewhere, and charging it would be wrong too, so the month is saved without one."""
    if not figures or figures.get('maynilad_bill_cents') is None or figures.get('maynilad_m3') is None:
        return figures, ''
    use = phase_totals.month_use(c, period)
    worked = phase_totals.worked_out_loss(figures, use)
    if worked is None:
        return figures, 'The system loss is worked out once every phase is read. Waiting for: ' + '; '.join(use.waiting) + '.'
    loss_m3, loss_cents = worked
    if loss_m3 <= 0 or loss_cents <= 0:
        return figures, (f"The homeowners' meters add up to {use.m3:,} m³ and {format_pesos(use.cents)} of water, but Maynilad billed "
                         f"{Decimal(figures['maynilad_m3']):,} m³ and {format_pesos(figures['maynilad_bill_cents'])}: no system loss is left. "
                         'Check the Maynilad figures and the readings.')
    return {**figures, 'loss_m3': format_reading(loss_m3), 'loss_cents': loss_cents}, ''


def _loss_breakdown(month, figures, use):
    """Where the system loss comes from, per phase, so anybody can check it against the office's own sheets."""
    rows = [[cell['name'], f"{cell['readings']:,}", f"{cell['not_read']:,}" if cell['not_read'] else '—', f"{cell['m3']:,}",
             format_pesos(cell['cents'])] for cell in use.phases]
    rows.append([ui.raw('<strong>All homeowners</strong>'), '', '', f'{use.m3:,}', format_pesos(use.cents)])
    worked = phase_totals.worked_out_loss(figures, use)
    if figures.get('maynilad_m3') is not None and figures.get('maynilad_bill_cents') is not None:
        rows.append(['Maynilad bill', '', '', f"{Decimal(figures['maynilad_m3']):,}", format_pesos(figures['maynilad_bill_cents'])])
    if worked is not None:
        rows.append([ui.raw('<strong>System loss = Maynilad less all homeowners</strong>'), '', '', f'{worked[0]:,}', format_pesos(worked[1])])
    lead = ('Water charge only: no dues, old balances or penalties. A phase’s total counts its issued and draft bills, and works '
            'out the readings that have no bill yet with the month’s water rates, as Reports > Totals per phase does.')
    waiting = ui.notice('Not final yet, so no system loss is worked out: ' + '; '.join(use.waiting) + '.', 'warn') if use.waiting else ''
    table = ui.table(['Phase', 'Readings', 'Not read yet', 'Cubic metres', 'Water charge'], rows, numeric_cols=(1, 2, 3, 4),
                     fixed_order=True)
    return ui.section(f'Where the system loss of {month} comes from', ui.join([waiting, ui.raw(f'<div class="wide">{table}</div>')]),
                      lead=lead)


def _mother_meters(req):
    """{meter key: m³} of the mother meters typed; one may come before the other."""
    typed = {key: req.text(f'{key}_m3', f'{label} cubic metres', limit=20, required=False) for key, label in billing.MOTHER_METERS}
    labels = dict(billing.MOTHER_METERS)
    return {key: billing.parse_cubic_meters(text, f'{labels[key]} cubic metres') for key, text in typed.items() if text}


def set_bulk_water(c, user, period, before, figures, *, reason='', reverts_id=None):
    """Save (or, with None, take away) a month's Maynilad figures and recalculate its drafts; how many drafts there are."""
    billing.set_setting(c, billing.bulk_key(period), figures, user)
    audit.log(c, user, 'maynilad.save', 'settings', billing.bulk_key(period), before, figures, reason=reason, reverts_id=reverts_id)
    # Drafts follow the new rate; refresh_draft is draft-only, so issued bills are never touched.
    drafts = [row['id'] for row in c.all("SELECT id FROM bills WHERE period = ? AND status = 'draft'", (period,))]
    if drafts:
        plan, settings = cycle.plan_for(c, period), statements.office_settings(c)
        for bill_id in drafts:
            cycle.refresh_draft(c, bill_id, plan, settings)
    return len(drafts)


def _money_text(cents):
    return '' if cents is None else f'{Decimal(cents) / 100:,.2f}'


def _cubic_text(m3):
    return f'{Decimal(m3):,}' if m3 else ''


def _rate_cells(figures, with_subsidy):
    """A saved month's rates; the rate whose figures are not both in yet is a dash."""
    rates = billing.bulk_rates(figures)
    shown = [billing.rate_per_m3(figures.get('maynilad_bill_cents'), figures.get('maynilad_m3')),
             billing.rate_per_m3(figures.get('loss_cents'), figures.get('loss_m3'))]
    return [*(f'₱{rate}' if rate is not None else '—' for rate in shown),
            *([f"{int(figures.get('subsidy_percent', 0))}%"] if with_subsidy else []), '—' if rates is None else f'₱{rates.charged_loss_rate}' if rates.is_charged else 'Not charged']


# --- backup ----------------------------------------------------------------------------------------------------

@route('GET', '/admin/backup', roles=ADMIN)
def backup_page(req):
    if req.app.config.uses_postgres:
        body = ui.notice('This server keeps its records in the online database, which makes its own daily backups. '
                         'Download a copy from the database provider\'s dashboard.')
        return _page(req, 'Backup', body, 'backup')
    folder = req.app.config.db_path.parent
    with db.connect() as c:
        last = c.one("SELECT at FROM audit_log WHERE action = 'backup.download' ORDER BY at DESC LIMIT 1")
    lead = f"Last backup downloaded on {db.office_day(last['at'])}." if last else 'No backup has been downloaded yet.'
    body = ui.join([
        ui.notice('These files hold every homeowner\'s records. Keep them on the main computer or a USB drive locked in the office, never in email or chat.', 'warn'),
        _copies_section(req, folder),
        _excel_section(folder),
        _backups_section(folder),
        ui.section('Full backup (to restore the system)', ui.form('/admin/backup', req.user['csrf'], '', 'Download backup'),
                   lead='One file with everything, saved on the computer you are using now.'),
        ui.section('All lists as Excel files', ui.form('/admin/backup/lists', req.user['csrf'], '', 'Download all lists'),
                   lead='A zip with homeowners, readings and bills of every month, payments, unpaid balances and collections, '
                        'to open in Excel or hand over to the next board.'),
    ])
    return _page(req, 'Backup', body, 'backup', lead)


def _copies_section(req, folder):
    saved_at, second = copies.last_saved(folder), copies.second_folder(folder)
    facts = ui.facts([
        ('Last saved', db.office_minute(saved_at) or 'Not yet'),
        ('Saved by itself', 'Every day at 5 PM while the server is on (a day that was missed is saved at the next start)'),
        ('Excel folder on the main computer', ui.copyable(str(folder / copies.EXCEL))),
        ('Backup folder on the main computer', ui.copyable(str(folder / copies.BACKUPS))),
        ('Second copy', str(second) if second else 'None. Ask the developer to add a USB drive or another folder.'),
    ])
    return ui.section('Copies on the main computer', ui.join([
        facts, ui.form('/admin/backup/copies', req.user['csrf'], '', 'Save copies now')]),
        lead='The whole database and one Excel workbook per phase, in the same layout as the office workbooks.')


def _excel_section(folder):
    rows = [[statements.month_label(month[:7]), _link(f'/admin/backup/excel/{quote(month)}/{quote(name)}', name), f'{size / 1024:,.0f} KB', db.office_minute(saved)]
            for month, name, size, saved in copies.excel_files(folder)]
    return ui.section('Excel workbooks saved there', ui.table(['Month', 'Workbook', 'Size', 'Saved'], rows, empty='None yet. Press "Save copies now".'),
                      lead='Press a name to download it. Each can be opened in Excel and read back with Import Excel.')


def _backups_section(folder):
    rows = [[name, f'{size / 1024 / 1024:,.1f} MB', db.office_minute(saved)] for name, size, saved in copies.backup_files(folder)]
    return ui.section('Backups saved there', ui.table(['Backup', 'Size', 'Saved'], rows, empty='None yet.'),
                      lead='The last copy of each of the newest 30 days is kept. To go back to one, double-click RESTORE BACKUP.bat on the main computer.')


@route('POST', '/admin/backup/copies', roles=ADMIN, raw=True)
def save_copies(req):
    """Same as the daily run. A repeated press finds its key used and changes nothing."""
    _only_on_the_main_computer(req)
    key = _form_key(req)
    with db.transaction() as c:
        if not _claim_key(c, key, req.user, 'POST /admin/backup/copies'):
            return Response.redirect('/admin/backup', ('info', 'The copies were already saved.'))
    try:
        saved, blocked = copies.run_daily(req.app.config.db_path)
    except (OSError, sqlite3.Error) as problem:
        print(f'ERROR copies {type(problem).__name__}', file=sys.stderr, flush=True)
        return Response.redirect('/admin/backup', ('danger', "The copies could not be saved. Check this computer's free disk space, "
                                                   'then press the button again. The records themselves are fine.'))
    with db.transaction() as c:
        audit.log(c, req.user, 'backup.copies', 'database', 'copies', None, {'files': len(saved)})
        alerts.resolve_alert(c, 'copy_failed', copies.ALERT_KEY, req.user)
    if blocked:
        return Response.redirect('/admin/backup', ('warn', f"Excel workbooks saved: {len(saved)}. Not saved (open in Excel, or the drive is missing): "
                                                  f"{', '.join(blocked)}. Close them and press the button again."))
    return Response.redirect('/admin/backup', ('success', f'The backup and the Excel workbooks ({len(saved)}) are saved on the main computer.'))


@route('GET', '/admin/backup/excel/{month}/{name}', roles=ADMIN)
def download_excel_copy(req):
    _only_on_the_main_computer(req)
    path = copies.find_excel(req.app.config.db_path.parent, req.params['month'], req.params['name'])
    if path is None:
        raise NotFound()
    with db.transaction() as c:
        audit.log(c, req.user, 'backup.excel', 'database', 'copies', None, {'filename': path.name})
    return Response.download(path.read_bytes(), EXCEL_TYPE, path.name)


def _only_on_the_main_computer(req):
    if req.app.config.uses_postgres or req.app.config.mode != 'lan':
        raise HttpError(400, 'The online server keeps no copies of its own. Use the office\'s main computer.')


@route('POST', '/admin/backup/lists', roles=ADMIN, raw=True)
def download_all_lists(req):
    """Every list in one zip of Excel files (site visit: manual "download all data" for turnover between boards)."""
    key = _form_key(req)
    with db.connect() as c:
        everything = {'from': '2000-01-01', 'to': db.today()}
        files = []
        for name in ('homeowners', 'aging'):
            files.append(exports.DATASETS[name].loader(c, everything))
        for table, name in (('readings', 'readings'), ('bills', 'bills')):
            for row in c.all(f'SELECT DISTINCT period FROM {table} ORDER BY period'):  # table names are literals above
                files.append(exports.DATASETS[name].loader(c, {'period': row['period']}))
        for name in ('payments', 'collections'):
            files.append(exports.DATASETS[name].loader(c, everything))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for file_name, headers, rows in files:
            archive.writestr(f'{file_name}.xlsx', exports.to_xlsx(file_name[:31], headers, rows))
    data = buffer.getvalue()
    with db.transaction() as c:
        if _claim_key(c, key, req.user, 'POST /admin/backup/lists'):
            audit.log(c, req.user, 'backup.lists', 'database', 'lists', None, {'files': len(files), 'bytes': len(data)})
    return Response.download(data, 'application/zip', f'vistaverde-all-lists-{db.today()}.zip')


@route('POST', '/admin/backup', roles=ADMIN, raw=True)
def download_backup(req):
    if req.app.config.uses_postgres:
        raise HttpError(400, 'Backups of the online database are made by the database provider.')
    key = _form_key(req)
    data = _sqlite_backup(req.app.config.db_path)
    with db.transaction() as c:
        # The key makes a double click download twice but audit once.
        if _claim_key(c, key, req.user, BACKUP_ACTION):
            audit.log(c, req.user, 'backup.download', 'database', 'backup', None, {'bytes': len(data)})
    return Response.download(data, 'application/vnd.sqlite3', f'vistaverde-backup-{db.today()}.sqlite3')


def _sqlite_backup(path):
    """Consistent copy while the office keeps working (SQLite online backup API)."""
    handle, temp_name = tempfile.mkstemp(suffix='.sqlite3')
    os.close(handle)
    try:
        source = sqlite3.connect(str(path))
        target = sqlite3.connect(temp_name)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        return Path(temp_name).read_bytes()
    finally:
        os.unlink(temp_name)


def _form_key(req):
    key = req.form.get('key', '')
    if not _is_uuid(key):
        raise HttpError(400, 'The form is missing its request key. Reload the page and try again.')
    return key


def _claim_key(c, key, user, action):
    """True the first time a form key is used for `action`; a raw route's own idempotency."""
    claimed = c.execute(
        "INSERT INTO requests (key, user_id, action, target, created_at) VALUES (?, ?, ?, '/admin', ?) ON CONFLICT (key) DO NOTHING",
        (key, user['id'], action, db.now())).rowcount
    return claimed == 1


# --- sync: admin screens -------------------------------------------------------------------------------------------

@route('GET', '/admin/sync', roles=ADMIN)
def sync_page(req):
    config = req.app.config
    with db.connect() as c:
        state = sync.status(c, config)
        problems = sync.consent_problems(c)
        nodes = c.all('SELECT node_id, name, created_at, last_seen, revoked_at FROM sync_nodes ORDER BY created_at')
        consent_name = c.scalar('SELECT display_name FROM users WHERE id = ?', (state['consent_by'],)) if state['consent_by'] else ''
    parts = [_sync_status(state, consent_name)]
    if state['conflicts']:
        parts.append(ui.notice(f"{state['conflicts']} records from another office need a decision.", 'danger',
                               action=ui.button_link('/admin/sync/conflicts', 'Decide now', dot=True)))
    parts.append(_consent_section(req, state, problems))
    if config.mode == 'lan':
        parts.append(_hub_section(req, state))
    if not state['hub_url']:
        parts.append(_nodes_section(req, nodes))
    return _page(req, 'Sync', ui.join(parts), 'sync', 'Keep the office computer and the online server in step.')


def _sync_status(state, consent_name):
    facts = [('Sync', 'On' if state['enabled'] else 'Off')]
    if state['enabled']:
        facts.append(('Switched on by', f"{consent_name or 'unknown'} on {db.office_day(state['consent_at'])}"))
    if state['hub_url']:
        facts += [('Online server', state['hub_url']), ('Changes waiting to send', f"{state['unpushed']:,}"),
                  ('Last received', db.office_minute(state['last_pull_at']) or 'never')]
    if state['dead']:
        facts.append(('Changes refused by the server', f"{state['dead']:,}"))
    if state['waiting']:
        facts.append(('Changes waiting for related records', f"{state['waiting']:,}"))
    return ui.facts(facts)


def _consent_section(req, state, problems):
    if state['enabled']:
        return ui.section('Switch sync off', ui.form('/admin/sync/disable', req.user['csrf'], ui.reason(), 'Switch sync off', danger=True,
                                                     confirm='Yes, switch sync off'))
    notes = ui.join([ui.notice(problem, 'warn') for problem in problems])
    fields = ui.select('Has the HOA board agreed, in writing, to keep homeowners\' records on the online server (Data Privacy Act)?',
                       'consent', YES_NO, value='no') + ui.reason()
    return ui.section('Switch sync on', notes + ui.form('/admin/sync/enable', req.user['csrf'], fields, 'Switch sync on'),
                      lead='Sync copies resident records to the online server. It stays off until the HOA agrees.')


def _hub_section(req, state):
    if state['from_env']:
        return ui.section('Online server', ui.notice('The online server address is set on this computer\'s start-up settings.'))
    fields = ui.join([
        ui.field('Online server address', 'hub_url', value=state['hub_url'], hint='Starts with https://', attrs='autocomplete="off"'),
        ui.field('Sync key', 'hub_token', type='password', required=not state['has_token'],
                 hint='Shown once on the online server when this office was added.' + (' A key is saved; leave empty to keep it.' if state['has_token'] else ''),
                 attrs='autocomplete="off"'),
        ui.reason(),
    ])
    return ui.section('Connect to the online server', ui.form('/admin/sync/hub', req.user['csrf'], fields, 'Save connection'))


def _nodes_section(req, nodes):
    rows = []
    for node in nodes:
        action = ui.pill('Removed', 'neutral') if node['revoked_at'] else ui.form(
            f"/admin/sync/nodes/{node['node_id']}/revoke", req.user['csrf'], ui.reason(), 'Remove', danger=True, confirm='Yes, remove')
        rows.append([node['name'], db.office_day(node['created_at']), db.office_minute(node['last_seen']) or 'never', action])
    form = ui.form('/admin/sync/nodes', req.user['csrf'], ui.field('Office computer name', 'name', hint='For example: Phase 1D office'), 'Add office computer')
    return ui.section('Office computers that sync here', ui.table(['Name', 'Added', 'Last contact', ''], rows, empty='No office computers yet.') + form)


@route('POST', '/admin/sync/enable', roles=ADMIN, reason=True)
def enable_sync(req, c):
    consent = req.choice('consent', [value for value, _ in YES_NO], 'answer') == 'yes'
    changed = sync.enable(c, req.user, consent)
    return Redirect('/admin/sync', ('success', 'Sync is on.') if changed else ('info', 'Sync was already on.'))


@route('POST', '/admin/sync/disable', roles=ADMIN, reason=True)
def disable_sync(req, c):
    changed = sync.disable(c, req.user)
    return Redirect('/admin/sync', ('success', 'Sync is off.') if changed else ('info', 'Sync was already off.'))


@route('POST', '/admin/sync/hub', roles=ADMIN, reason=True)
def save_hub(req, c):
    if req.app.config.sync_url:
        raise UserError('The online server is set in this computer\'s start-up settings.')
    url = req.text('hub_url', 'Online server address', limit=200)
    token = req.form.get('hub_token', '').strip()
    if not token and not sync.get_state(c, 'hub_token'):
        raise UserError('Paste the sync key from the online server.')
    sync.save_hub(c, url, token, req.user)
    return Redirect('/admin/sync', ('success', 'Connection saved. Sync runs every 15 seconds while switched on.'))


@route('POST', '/admin/sync/nodes', roles=ADMIN, raw=True)
def add_node(req):
    """Raw: the new key is shown in this response only (never stored, never in a redirect)."""
    key = _form_key(req)
    name = req.text('name', 'Office computer name', limit=sync.NODE_NAME_LIMIT)
    with db.transaction() as c:
        if not _claim_key(c, key, req.user, NODE_ACTION):
            token = None
        else:
            _, token = sync.create_node(c, name, req.user)
    if token is None:
        body = ui.notice('This form was already used, so its key was shown once already. If it was lost, remove that office computer and add it again.', 'warn')
    else:
        body = ui.join([
            ui.notice('Copy this sync key now. It is shown only once and cannot be seen again.', 'warn'),
            ui.raw(f'<p><code>{ui.esc(token)}</code></p>'),
            ui.notice('On the office computer: Admin → Sync → paste this server\'s address and this key.'),
        ])
    crumbs = [('Admin', '/admin'), ('Sync', '/admin/sync'), 'Office computer added']
    return req.page('Office computer added', ui.join([ui.heading('Office computer added', crumbs=crumbs), body,
                                                     ui.button_link('/admin/sync', 'Back to Sync')]), active='admin')


@route('POST', '/admin/sync/nodes/{id}/revoke', roles=ADMIN, reason=True)
def revoke_node(req, c):
    changed = sync.revoke_node(c, req.params['id'], req.user)
    return Redirect('/admin/sync', ('success', 'Office computer removed. Its key no longer works.') if changed else ('info', 'Already removed.'))


@route('GET', '/admin/sync/conflicts', roles=ADMIN)
def conflicts_page(req):
    with db.connect() as c:
        items = [(item, _summary(c, item['tbl'], c.one(f"SELECT * FROM {item['tbl']} WHERE {db.PRIMARY_KEY.get(item['tbl'], 'id')} = ?", (item['local_id'],))),
                  _summary(c, item['tbl'], json.loads(item['payload']))) for item in sync.open_conflicts(c)]
    if not items:
        body = ui.empty('Nothing needs a decision.', ui.button_link('/admin/sync', 'Back to Sync', kind='secondary'))
        return _page(req, 'Sync conflicts', body, 'sync', parent=('Sync', '/admin/sync'))
    sections = []
    for item, mine, theirs in items:
        base = f"/admin/sync/conflicts/{item['id']}"
        forms = [ui.form(base, req.user['csrf'], ui.raw('<input type="hidden" name="choice" value="keep_mine">') + ui.reason(), 'Keep this office\'s record', secondary=''),
                 ui.form(base, req.user['csrf'], ui.raw('<input type="hidden" name="choice" value="keep_theirs">') + ui.reason(), 'Keep the other office\'s record')]
        if item['tbl'] == 'payments':
            forms.append(ui.form(base, req.user['csrf'], ui.raw('<input type="hidden" name="choice" value="keep_both">')
                                 + ui.field('New receipt number for the other office\'s payment', 'new_receipt') + ui.reason(), 'Keep both'))
        table = ui.table(['', 'This office', 'Other office'], [[label, mine.get(label, '—'), theirs.get(label, '—')] for label in theirs])
        sections.append(ui.section(sync.CONFLICT_LABELS.get(item['reason'], 'Two offices disagree.'), table + ui.join(forms)))
    return _page(req, 'Sync conflicts', ui.join(sections), 'sync', 'Choose which record is right. The other offices follow your choice.',
                 parent=('Sync', '/admin/sync'))


@route('POST', '/admin/sync/conflicts/{id}', roles=ADMIN, reason=True)
def resolve_conflict(req, c):
    choice = req.choice('choice', sync.RESOLUTIONS, 'decision')
    sync.resolve(c, req.params['id'], choice, req.user, req.form.get('new_receipt', ''))
    return Redirect('/admin/sync/conflicts', ('success', 'Decision saved.'))


def _summary(c, table, row):
    if not row:
        return {}
    labels = {'receipt_no': 'Receipt', 'amount_cents': 'Amount', 'paid_on': 'Paid on', 'method': 'Method', 'status': 'Status',
              'account_no': 'Account no.', 'name': 'Name', 'address': 'Address', 'period': 'Month', 'previous': 'Previous reading',
              'present': 'Present reading', 'total_cents': 'Total', 'statement_no': 'Statement no.', 'memo': 'Description'}
    summary = {}
    account_id = row.get('account_id')
    if account_id:
        summary['Homeowner'] = c.scalar('SELECT name FROM accounts WHERE id = ?', (sync._local_id(c, 'accounts', account_id),)) or 'not on this computer'
    for column, label in labels.items():
        if column in row and row[column] is not None:
            value = row[column]
            if column.endswith('_cents') and isinstance(value, int):
                summary[label] = format_pesos(value)
            elif column == 'paid_on':
                summary[label] = statements.long_date(value)
            elif column == 'period':
                summary[label] = statements.month_label(value)
            else:
                summary[label] = str(value)
    return summary


def _link(href, text):
    return ui.raw(f'<a href="{ui.esc(href)}">{ui.esc(text)}</a>')


# --- sync: hub API (public routes, bearer token) ------------------------------------------------------------------------

def _json(status, data):
    return Response(status, json.dumps(data).encode('utf-8'), 'application/json')


def _authorize_node(req):
    """(node, None) or (None, error Response). One generic answer for every auth failure."""
    bucket = SYNC_FAILURE_PREFIX + req.peer
    with db.transaction() as c:
        if auth.is_rate_limited(c, bucket):
            return None, _json(429, {'error': 'too many attempts'})
        node = sync.authenticate_node(c, req.headers.get('Authorization', ''))
        if node is None:
            auth.record_failure(c, bucket)
            return None, _json(401, {'error': 'unauthorized'})
        if not sync.is_enabled(c):
            return None, _json(403, {'error': 'sync is not enabled on this server'})
    return node, None


@route('GET', '/sync/pull', public=True)
def sync_pull(req):
    node, error = _authorize_node(req)
    if error:
        return error
    after = req.query.get('after', '0')
    if not AFTER_PATTERN.fullmatch(after):
        return _json(400, {'error': 'bad cursor'})
    with db.transaction() as c:
        page = sync.serve_pull(c, node, int(after))
    return _json(200, page)


@route('POST', '/sync/push', public=True, max_body=sync.MAX_PUSH_BODY)
def sync_push(req):
    node, error = _authorize_node(req)
    if error:
        return error
    try:
        batch = json.loads(req.form.get('batch', ''))
        with db.transaction() as c:
            accepted = sync.receive_push(c, node, batch)
    except (ValueError, InvalidOperation):
        return _json(400, {'error': 'invalid batch'})
    except db.IntegrityError:
        return _json(409, {'error': 'batch clashes with stored records'})
    return _json(200, {'accepted': accepted})
