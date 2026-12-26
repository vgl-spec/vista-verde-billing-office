"""Monthly cycle: route sheets, readings grid, draft bills, issuing, statements and penalties."""
import json
import math
import uuid
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from .. import UserError, alerts, areas, audit, billing, cashier, db, early_receipts, editing, ledger, september_dues, statements, ui
from ..http import HttpError, NotFound, Redirect, Response, ShowPage, route
from ..importer.batches import PREVIOUS_ONLY_FLAG
from ..money import format_reading, parse_reading, round_half_up
from . import accounts as account_routes, home

READ_ROLES = ('admin', 'staff')
EDIT_ROLES = ('admin', 'staff')
PRINT_ROLES = ('admin', 'staff', 'cashier')
# Breadcrumb parents shared by every page under Reading & SOA.
CYCLE_CRUMB = ('Reading & SOA', '/cycle')
BILLS_CRUMB = ('Bills', '/cycle/bills')
GRID_PAGE_SIZE = 40
# Sortable columns of the paged lists: column index -> public key, and key -> SQL (whitelists).
GRID_SORT_COLUMNS = {0: 'account', 1: 'name', 2: 'previous', 3: 'present', 4: 'used', 5: 'status'}
# Readings grid status filter: value -> (label, extra WHERE on the month's reading row `r`).
GRID_STATUS = {
    'all': ('Any status', ''), 'missing': ('Not entered', ' AND r.id IS NULL'),
    'flagged': ('To double-check', " AND r.flag <> ''"), 'saved': ('Saved', ' AND r.id IS NOT NULL'),
}
# A reading taken back from the activity log. Synced rows are never deleted, so the row stays with this flag and every
# list, count and bill treats the homeowner as not read yet (READ in a WHERE, or in the JOIN that looks for a reading).
TAKEN_BACK, READ = billing.TAKEN_BACK, billing.READ
# Bills status filter: value -> (label, extra WHERE).
BILL_STATUS = {
    'all': ('Drafts and issued', ''), 'draft': ('Drafts', " AND b.status = 'draft'"),
    'issued': ('Issued', " AND b.status = 'issued'"), 'flagged': ('Flagged readings', " AND COALESCE(r.flag, '') <> ''"),
}
BILL_SORT_COLUMNS = {1: 'account', 2: 'name', 3: 'flag', 4: 'water', 5: 'other', 6: 'previous', 7: 'due', 8: 'status'}
BILL_ORDER = {
    'account': 'a.account_no', 'name': 'LOWER(a.name)', 'flag': "COALESCE(r.flag, '')", 'water': 'b.water_cents',
    # NOTE: a draft is sorted by the balance stored when it was made; the list shows today's (statement_priors).
    'other': 'b.dues_cents + b.other_cents', 'previous': 'b.prior_balance_cents',
    'due': 'b.prior_balance_cents + b.total_cents', 'status': 'b.status',
}
BILL_PAGE_SIZE = 50
# Drafts first and, among them, flagged readings first: the order the office checks them in.
BILL_DEFAULT_ORDER = ("CASE b.status WHEN 'draft' THEN 0 ELSE 1 END, CASE WHEN COALESCE(r.flag, '') <> '' THEN 0 ELSE 1 END, "
                      'a.account_no, b.id')
MAX_ROWS_PER_SAVE = 100
MAX_BILLS_PER_ISSUE = 200
# What the Issue button issues: the bills ticked on this page, or every draft of the list on all its pages.
ISSUE_SCOPES = {'ticked': '', 'all': '', 'not_flagged': " AND COALESCE(r.flag, '') = ''"}
MAX_PRINT_IDS = 500
MAX_DUES_MONTHS = 12
MAX_NOTE_LENGTH = 300
# The review window lists every saved reading for the current filter; past this it says how many were left out.
MAX_REVIEW_ROWS = 3000
MAX_CLASHES_SHOWN = 50   # rows that two people typed differently, shown on one choice page
# Per-statement choices stored in bills.detail (see statements.statement_notes).
DRAFT_AMOUNTS = ('water_cents', 'dues_cents', 'other_cents', 'total_cents', 'rate_plan_id')     # what refresh_drafts reports as changed
STATEMENT_NOTE_KEYS = ('show_penalty', 'show_disconnection', 'note')
# A reading whose meter was not read and whose usage the office billed as the average of earlier months.
AVERAGE_FLAG = 'average'
MAX_AVERAGE_M3 = Decimal(500)
MAX_AVERAGE_BASIS = 200
AVERAGE_MONTHS = 3
SPIKE_HIGH, SPIKE_LOW = Decimal(2), Decimal('0.5')
# (label shown on the bill, ledger kind it posts as)
OTHER_KINDS = {
    'system_loss': ('System loss share', 'system_loss'),
    'maynilad_debt': ('Contribution for Maynilad debt', 'other'),
    'reconnection': ('Reconnection fee', 'other'),
    'custom': ('Other charge', 'other'),
}
# Fixed namespace: a penalty's ledger id is derived from (account, period), so the primary key
# itself makes "one penalty per account per month" impossible to break, on every node.
PENALTY_NAMESPACE = uuid.UUID('6f1d0000-0000-4000-8000-00000000be11')


# --- landing -----------------------------------------------------------------------------------

@route('GET', '/cycle', roles=PRINT_ROLES)
def cycle_home(req):
    from . import missing  # it builds on this module
    with db.connect() as c:
        period = billing.current_period(c)
        counts = _cycle_counts(c, period)
        gaps = missing.count_to_look_at(c) if req.user['role'] in READ_ROLES else 0
    current = home.current_step(counts)
    to_go = counts['accounts'] - counts['readings']
    items = [
        ('Print reading sheets', f"{counts['accounts']:,} homeowners, one sheet per phase", '/cycle/routes'),
        ('Enter readings', f"{counts['readings']:,} of {counts['accounts']:,} entered" + (f', {to_go:,} to go' if to_go > 0 else '')
         + (f", {counts['flagged']:,} to double-check" if counts['flagged'] else ''), '/cycle/readings'),
        ('Make, check and issue bills', f"{counts['bills']:,} made, {counts['drafts']:,} still drafts, {counts['issued']:,} issued", '/cycle/bills'),
        ('Record payments', 'Open the cashier screen', '/payments/cashier'),
    ]
    steps = [{'title': t, 'status': s, 'href': h, 'dot': n == current,
              'state': 'done' if n < current else 'current' if n == current else 'todo'}
             for n, (t, s, h) in enumerate(items, start=1)]
    others = ui.join([
        ui.button_link('/cycle/missing-readings', f'Missing readings ({gaps:,})', kind='secondary') if req.user['role'] in READ_ROLES else '',
        ui.button_link('/cycle/bills/print?' + urlencode({'period': period}), 'Print issued statements', kind='secondary'),
        ui.button_link('/cycle/penalties', 'Add late-payment penalties', kind='secondary'),
    ])
    body = [ui.heading('Reading & SOA', f'Billing month: {statements.month_label(period)} · covers {statements.period_covered(period)}'),
            ui.section('The four monthly steps', ui.steps(steps)),
            ui.section('Other jobs', ui.raw(f'<div class="page-actions">{others}</div>'))]
    if req.user['role'] == 'admin':
        body.append(ui.section('Change billing month', _period_form(req, period),
                               lead='Move to the next month once this month’s bills are issued.'))
    return req.page('Reading & SOA', ui.join(body), active='cycle', dots={'cycle'} if current < 4 else {'payments'})


def _cycle_counts(c, period):
    return c.one(
        f'SELECT (SELECT COUNT(*) FROM accounts a WHERE {billing.ON_WATER}) AS accounts, '
        f'(SELECT COUNT(*) FROM readings r WHERE r.period = ? AND {READ}) AS readings, '
        f"(SELECT COUNT(*) FROM readings r WHERE r.period = ? AND r.flag <> '' AND {READ}) AS flagged, "
        "(SELECT COUNT(*) FROM bills WHERE period = ? AND status <> 'cancelled') AS bills, "
        "(SELECT COUNT(*) FROM bills WHERE period = ? AND status = 'draft') AS drafts, "
        "(SELECT COUNT(*) FROM bills WHERE period = ? AND status = 'issued') AS issued, "
        f'{home.HELD_COUNT} AS held',
        (period,) * 7)


def _period_form(req, period):
    options = [(statements.add_months(period, 1), f'{statements.month_label(statements.add_months(period, 1))} (next month)'),
               (statements.add_months(period, -1), f'{statements.month_label(statements.add_months(period, -1))} (go back one month)')]
    return ui.form('/cycle/period', req.user['csrf'], ui.select('New billing month', 'period', options)
                   + ui.reason(hint='Required. For example: all October bills issued; moved by mistake.'),
                   'Change billing month', confirm='Change the billing month for everyone in the office?')


@route('POST', '/cycle/period', roles=('admin',), reason=True)
def change_period(req, c):
    current = billing.current_period(c)
    target = req.period('period')
    if target not in (statements.add_months(current, 1), statements.add_months(current, -1)):
        raise UserError('You can only move the billing month one month at a time.')
    move_period(c, req.user, current, target)
    return Redirect('/cycle', ('success', f'The billing month is now {statements.month_label(target)}.'))


def move_period(c, user, current, target, *, reason='', reverts_id=None):
    billing.set_setting(c, 'current_period', target, user)
    audit.log(c, user, 'period.change', 'setting', 'current_period', {'value': current}, {'value': target}, reason=reason,
              reverts_id=reverts_id)
    sync_readings_alert(c, target)


# --- shared reading context ---------------------------------------------------------------------

def load_phases(c):
    return account_routes.load_phases(c, water=True)  # every page here is water work


def _phase_clause(phase_id, phases):
    if phase_id in ('', 'all'):
        return '', ()
    if phase_id not in {p['id'] for p in phases}:
        raise NotFound('That phase does not exist.')
    return ' AND a.phase_id = ?', (phase_id,)


def _search_and(search):
    """accounts.search_clause starts with WHERE; here it joins an existing WHERE."""
    clause, params = account_routes.search_clause(search)
    return clause.replace(' WHERE ', ' AND ', 1), params


def _grid_order(period):
    """Readings grid sort keys -> SQL over `a` (account) and `r` (this month's reading, may be missing)."""
    return {
        'account': 'a.account_no', 'name': 'LOWER(a.name)',
        'meter': "(SELECT m.meter_no FROM meters m WHERE m.account_id = a.id AND m.removed_on IS NULL "
                 "ORDER BY COALESCE(m.installed_on, '') DESC, m.id DESC LIMIT 1)",
        # Not read yet: last month's present reading is the "previous" the page shows.
        'previous': ('COALESCE(CAST(r.previous AS NUMERIC), (SELECT CAST(p.present AS NUMERIC) FROM readings p '
                     "WHERE p.account_id = a.id AND p.period < ? AND p.flag <> 'taken back' ORDER BY p.period DESC LIMIT 1))", (period,)),
        'present': 'CAST(r.present AS NUMERIC)',
        'used': billing.usage_sql('r'),
        'status': "CASE WHEN r.id IS NULL THEN 0 WHEN r.flag <> '' THEN 1 ELSE 2 END",
    }


def _status_select(label, name, choices, value):
    return ui.select(label, name, [(key, text) for key, (text, _) in choices.items()], value=value)


def _filter_form(action, phases, *, phase, search, hidden, waiting=None, extra='', filtered=False):
    """GET filter bar: phase (always shown, searchable), any page-specific filters, and a name / account / address search."""
    fields = ui.join([account_routes.phase_field(phases, phase or 'all', waiting), extra])
    return ui.search_form(action, search, label='Find a homeowner', placeholder='Name, account, address', hidden=hidden,
                          extra=fields, filtered=filtered or (phase not in ('', 'all')))


def load_reading_context(c, account_ids, period):
    """Everything needed to show or save readings for these accounts: five queries, any count."""
    ctx = {'current': {}, 'taken_back': {}, 'last': {}, 'meters': {}, 'history': defaultdict(list), 'bills': {}}
    if not account_ids:
        return ctx
    ids = tuple(account_ids)
    marks = ', '.join('?' for _ in ids)
    for row in c.all(f'SELECT * FROM readings WHERE period = ? AND account_id IN ({marks})', (period,) + ids):
        ctx['taken_back' if row['flag'] == TAKEN_BACK else 'current'][row['account_id']] = row
    ctx['last'] = {r['account_id']: r for r in c.all(
        'SELECT r.account_id, r.present, r.meter_id, r.period, r.flag FROM readings r JOIN ('
        f'SELECT r.account_id, MAX(r.period) AS period FROM readings r WHERE r.period < ? AND {READ} AND r.account_id IN ({marks}) '
        'GROUP BY r.account_id'
        ') m ON m.account_id = r.account_id AND m.period = r.period', (period,) + ids)}
    for meter in c.all('SELECT id, account_id, meter_no, start_reading, installed_on FROM meters '
                       f"WHERE removed_on IS NULL AND account_id IN ({marks}) ORDER BY COALESCE(installed_on, ''), id", ids):
        ctx['meters'][meter['account_id']] = meter  # newest installed meter wins
    for row in c.all('SELECT r.account_id, r.previous, r.present, r.old_meter_used FROM readings r '
                     f'WHERE r.period < ? AND r.period >= ? AND {READ} AND r.flag <> ? AND r.account_id IN ({marks})',
                     (period, statements.add_months(period, -3), PREVIOUS_ONLY_FLAG) + ids):
        if not billing.never_ran(row):
            ctx['history'][row['account_id']].append(billing.reading_usage(row))
    ctx['bills'] = {r['account_id']: r for r in c.all(
        f"SELECT id, account_id, status FROM bills WHERE period = ? AND status <> 'cancelled' AND account_id IN ({marks})",
        (period,) + ids)}
    return ctx


def previous_reading(ctx, account_id):
    """Last month's present reading, or the current meter's start reading after a replacement."""
    current = ctx['current'].get(account_id)
    if current:
        return current['previous']
    meter, last = ctx['meters'].get(account_id), ctx['last'].get(account_id)
    replaced = meter is not None and last is not None and last['meter_id'] not in (None, meter['id'])
    if last and not replaced:
        return last['present']
    if meter and meter['start_reading']:
        return meter['start_reading']
    return last['present'] if last else None


def reading_flag(usage, history):
    """Plain-words flag for odd usage; '' when nothing looks unusual."""
    if usage == 0:
        return 'zero use'
    usable = [value for value in history if value >= 0]
    if usable:
        average = sum(usable) / len(usable)
        if average > 0 and usage > SPIKE_HIGH * average:
            return 'high use'
        if average > 0 and usage < SPIKE_LOW * average:
            return 'low use'
    return ''


def sync_readings_alert(c, period):
    missing = c.scalar(
        f'SELECT COUNT(*) FROM accounts a WHERE {billing.ON_WATER} AND NOT EXISTS '
        f'(SELECT 1 FROM readings r WHERE r.account_id = a.id AND r.period = ? AND {READ})', (period,))
    if missing and period < billing.current_period(c):
        return  # an older month (a reading of it was taken back): the Missing readings page lists those
    if missing:
        alerts.raise_alert(c, 'readings_missing', period,
                           f'{missing:,} homeowners still need a meter reading for {statements.month_label(period)}.',
                           '/cycle/readings', 'warn')
    else:
        alerts.resolve_alert(c, 'readings_missing', period, None)


def sync_drafts_alert(c, period):
    drafts = c.scalar("SELECT COUNT(*) FROM bills WHERE period = ? AND status = 'draft'", (period,))
    if drafts:
        alerts.raise_alert(c, 'bills_draft', period,
                           f'{drafts:,} draft bills for {statements.month_label(period)} are waiting to be checked and issued.',
                           '/cycle/bills', 'info')
    else:
        alerts.resolve_alert(c, 'bills_draft', period, None)


# --- route sheets ---------------------------------------------------------------------------------

# How the homeowners are listed on a reading sheet (office, 2026-12-10: by name, A to Z). key -> (words, ORDER BY).
# Ñ counts as N, as the office files it: SQLite alone puts PEÑA after PEREZ.
_BY_NAME = "LOWER(REPLACE(REPLACE(a.name, 'Ñ', 'N'), 'ñ', 'n')), a.account_no"
# By area: the office's own division of the phase (areas.py), so each maintenance person's pile comes out by itself.
SHEET_ORDERS = {'account': 'Account number', 'name': 'Name, A to Z', 'area': 'Area, then account number'}
# The same choice for printed SOAs (owner, 2026-12-22). All phases together stay one pile per phase: each is delivered by itself.
STATEMENT_COPIES = {'both': 'Members copy and HOA copy', 'hoa': 'HOA copy only, 2 homeowners per sheet'}


def _sheet_order_sql(order, plans):
    """(ORDER BY, params) of a reading sheet or of the notices."""
    if order == 'area':
        by_area, params = areas.order_sql(plans)
        return f'(SELECT code FROM phases WHERE id = a.phase_id), {by_area}, a.account_no', params
    return (_BY_NAME if order == 'name' else 'a.account_no'), ()


def _statement_order_sql(order, plans):
    """(ORDER BY, params) of printed SOAs; the bill's id last, so numbered parts never repeat or skip one."""
    if order == 'area':
        by_area, params = areas.order_sql(plans)
        return f'p.code, {by_area}, a.account_no, b.id', params
    return (f'p.code, {_BY_NAME}, b.id' if order == 'name' else 'a.account_no, b.id'), ()


def _sheet_order_form(action, order, hidden=(), label='List the homeowners by', more=()):
    """The order of the sheet, chosen before printing; a choice reloads the page (app.js, form.filters). `more`: further
    choices of the same form."""
    inputs = ''.join(f'<input type="hidden" name="{ui.esc(name)}" value="{ui.esc(value)}">' for name, value in hidden)
    return ui.join([ui.raw(f'<form class="form filters no-print" method="get" action="{ui.esc(action)}">{inputs}'),
                    ui.select(label, 'order', list(SHEET_ORDERS.items()), value=order),
                    *more,
                    ui.raw('<noscript><button class="btn btn-secondary" type="submit">Show</button></noscript></form>')])


@route('GET', '/cycle/routes', roles=READ_ROLES)
def route_sheets(req):
    order = req.list_filter('order', SHEET_ORDERS, 'account')
    with db.connect() as c:
        period = billing.current_period(c)
        phases = load_phases(c)
        counts = {row['phase_id']: row['n'] for row in c.all(
            f'SELECT a.phase_id, COUNT(*) AS n FROM accounts a WHERE {billing.ON_WATER} GROUP BY a.phase_id')}
    # One sheet per phase (Phase 1D first), so each reader's pile stays within one phase.
    def printouts(phase_id, kind='secondary'):
        query = urlencode({'phase': phase_id, 'order': order})
        return ui.raw(f'<span class="btn-row">{ui.button_link("/cycle/routes/print?" + query, "Open printable sheet", kind=kind)}'
                      f'{ui.button_link("/cycle/routes/notices?" + query, "Notices for homeowners", kind="secondary")}</span>')

    rows = [[phase['name'], f"{counts[phase['id']]:,}", printouts(phase['id'])] for phase in phases if counts.get(phase['id'])]
    every = [ui.raw('<strong>All phases</strong>'), f'{sum(counts.values()):,}', printouts('all', 'primary')] if len(rows) > 1 else None
    body = ui.join([
        ui.heading('Print reading sheets', f'For the meter reader · {statements.month_label(period)}', crumbs=[CYCLE_CRUMB, 'Reading sheets']),
        _sheet_order_form('/cycle/routes', order),
        ui.table(['Phase', 'Homeowners', ''], rows, numeric_cols=(1,), foot=every, empty='No active homeowners yet.'),
        ui.raw(f'<p class="hint">Notices for homeowners: the meter reader\'s slip for each homeowner, '
               f'{NOTICES_PER_SHEET} to a long bond paper (8.5 x 13), cut apart and handed over.</p>'),
    ])
    return req.page('Reading sheets', body, active='cycle')


def _homeowners_to_read(req):
    """The homeowners of the phase and order chosen on the reading sheets page, with what a reader needs of each."""
    with db.connect() as c:
        period = billing.current_period(c)
        settings = statements.office_settings(c)
        phases = load_phases(c)
        phase_id = req.query.get('phase', 'all')
        phase_sql, phase_params = _phase_clause(phase_id, phases)
        order = req.list_filter('order', SHEET_ORDERS, 'account')
        plans = areas.load_plans(c)
        order_sql, order_params = _sheet_order_sql(order, plans)
        homeowners = c.all(f'SELECT a.id, a.account_no, a.name, a.address, a.category, a.phase_id, a.area FROM accounts a '
                           f'WHERE {billing.ON_WATER}{phase_sql} ORDER BY {order_sql}', phase_params + order_params)
        ctx = load_reading_context(c, [a['id'] for a in homeowners], period)
    phase_name = next((p['name'] for p in phases if p['id'] == phase_id), 'All phases')
    return period, settings, phase_id, phase_name, order, homeowners, ctx, plans


@route('GET', '/cycle/routes/print', roles=READ_ROLES)
def route_sheet_print(req):
    period, settings, phase_id, phase_name, order, homeowners, ctx, plans = _homeowners_to_read(req)
    e = ui.esc
    # Only where the office divided the phase; the other sheets keep the room for the reading.
    has_areas = any(_sheet_area(plans, a) for a in homeowners)

    def row(n, a):
        area = f'<td>{_area_words(_sheet_area(plans, a))}</td>' if has_areas else ''
        return (f"<tr><td class=\"num\">{n}</td><td>{e(a['account_no'])}</td><td>{e(a['name'])}</td><td>{e(a['address'])}</td>{area}"
                f"<td>{e(_meter_no(ctx, a['id']))}</td><td class=\"num\">{e(previous_reading(ctx, a['id']) or '')}</td>"
                '<td class="rs-blank"></td><td class="rs-blank"></td></tr>')

    head = (f"""<thead><tr><th class="num">#</th><th>Account no.</th><th>Name</th><th>Address</th>{'<th>Area</th>' if has_areas else ''}<th>Meter no.</th>
<th class="num">Previous reading</th><th>Present reading</th><th>Date read</th></tr></thead>""")
    tables = ''
    for words, group in _sheet_piles(homeowners, plans, order):
        caption = f'<p class="rs-area">{e(words)}: {len(group):,} homeowner{"" if len(group) == 1 else "s"}</p>' if words else ''
        rows = ''.join(row(n, a) for n, a in enumerate(group, start=1))
        tables += f'<section class="rs-pile">{caption}<table class="soa-table rs-table">{head}<tbody>{rows}</tbody></table></section>'
    title = f"Meter reading sheet – {phase_name} – {statements.month_label(period)}"
    crumbs = ui.crumbs([CYCLE_CRUMB, ('Reading sheets', '/cycle/routes'), phase_name])
    page = ui.raw(f"""<div class="doc-toolbar no-print">{crumbs}<button class="btn btn-primary" type="button" data-print>Print this sheet</button>
<a class="btn btn-secondary" href="/cycle/routes?{e(urlencode({'order': order}))}">Back</a>
{_sheet_order_form('/cycle/routes/print', order, [('phase', phase_id)])}</div>
<article class="doc route-sheet">
<header class="soa-head"><div class="soa-org"><img class="soa-logo" src="/assets/vistaverde-logo.png" alt="" width="56" height="56">
<div><p class="soa-org-name">{e(settings['association_name'])}</p><p class="soa-org-line">{e(title)}</p></div></div>
<dl class="soa-meta"><div><dt>Reading day</dt><dd>{e(statements.long_date(statements.day_in(period, 11).isoformat()))}</dd></div>
<div><dt>Reader</dt><dd class="rs-line"></dd></div></dl></header>
{tables}
<p class="rs-foot">{len(homeowners):,} homeowners. Write clearly; cross out and rewrite mistakes.</p>
</article>""")
    return Response(200, ui.document(title, page).encode('utf-8'))


def _sheet_area(plans, account):
    """The homeowner's area as the reading sheet shows it, or None: the phase is not divided or its sheet is not marked."""
    plan = plans[account['phase_id']]
    return plan.find(account['area']) if 'sheet' in plan.papers else None


def _area_words(area):
    if not area:
        return ''
    chip = areas.colour_block({**area, 'code': ''}, 'area-chip') if area['colour'] else ''
    return f"{chip}{ui.esc(area['name'])}"


def _sheet_piles(homeowners, plans, order):
    """[(words, homeowners)]: one pile per area when listed by area, each on paper of its own; otherwise one pile without words."""
    if order != 'area' or not any(plans[a['phase_id']].areas for a in homeowners):
        return [('', homeowners)]
    piles = {}
    for account in homeowners:  # already in the order of the phases and their areas
        area = plans[account['phase_id']].find(account['area'])
        piles.setdefault((account['phase_id'], area['id'] if area else ''), []).append(account)
    names = {(phase_id, area['id']): area['name'] for phase_id, plan in plans.items() for area in plan.areas}
    return [(names.get(key, areas.NO_AREA_NAME), group) for key, group in piles.items()]


# Notice of meter reading (office's "reading" sheet in each phase workbook, 2026-12-10): one slip per homeowner,
# 2 across and 3 down on a long bond paper, cut apart so the homeowner keeps their own copy of the reading.
NOTICES_PER_SHEET = 6


@route('GET', '/cycle/routes/notices', roles=READ_ROLES)
def reading_notices(req):
    period, settings, phase_id, phase_name, order, homeowners, ctx, plans = _homeowners_to_read(req)
    reading_day = statements.long_date(statements.day_in(period, 11).isoformat())
    piles = [[_notice_slip(a, ctx, settings, reading_day, areas.mark(plans, a, 'notice')) for a in group]
             for _, group in _sheet_piles(homeowners, plans, order)]  # each area starts on a sheet of its own
    pages = [slips[start:start + NOTICES_PER_SHEET] for slips in piles for start in range(0, len(slips), NOTICES_PER_SHEET)]
    sheets = ''.join(f'<div class="doc-page mrn-sheet">{"".join(slips)}</div>' for slips in pages)
    e = ui.esc
    title = f"Notices of meter reading – {phase_name} – {statements.month_label(period)}"
    crumbs = ui.crumbs([CYCLE_CRUMB, ('Reading sheets', '/cycle/routes'), phase_name])
    count = len(pages)
    page = ui.raw(f"""<div class="doc-toolbar no-print">{crumbs}<button class="btn btn-primary" type="button" data-print>Print the notices</button>
<a class="btn btn-secondary" href="/cycle/routes?{e(urlencode({'order': order}))}">Back</a>
{_sheet_order_form('/cycle/routes/notices', order, [('phase', phase_id)])}
<p class="mrn-hint">{len(homeowners):,} homeowners on {count:,} long bond {'sheet' if count == 1 else 'sheets'} (8.5 x 13).
In the print window choose paper size Legal 8.5 x 13 (Long) or 8.5 x 13 in, Portrait, Margins Default, Scale 100.</p></div>
<div class="doc mrn-doc">{sheets or '<p>No active homeowners in this phase.</p>'}</div>""")
    return Response(200, ui.document(title, page, stylesheet='print-long-portrait.css').encode('utf-8'))


def _notice_slip(account, ctx, settings, reading_day, area_mark):
    """One homeowner's slip. A reading already saved for the month is printed; otherwise the reader writes it in."""
    e = ui.esc
    account_id = account['id']
    current = ctx['current'].get(account_id)
    previous = previous_reading(ctx, account_id)
    present = used = ''
    read_on = reading_day
    if current:
        present = current['present']
        used = format_reading(billing.reading_usage(current))
        read_on = statements.long_date(current['read_on']) if current['read_on'] else reading_day

    def kind(category, words):
        mark = ' is-on' if account['category'] == category else ''
        return f'<span class="mrn-kind{mark}"><span class="mrn-box" aria-hidden="true"></span>{words}</span>'

    def line(label, value, unit=''):
        unit_html = f'<span class="mrn-unit">{unit}</span>' if unit else ''
        return (f'<div class="mrn-row"><span class="mrn-label">{label}</span><span class="mrn-colon">:</span>'
                f'<span class="mrn-value">{e(value)}</span>{unit_html}</div>')

    old_meter = ''
    if current and billing.old_meters(current):
        # The homeowner's copy must add up: the two readings below are the new meter's, the consumption is both.
        taken_off = ', '.join(f"{m['previous']} to {m['present']}" for m in billing.old_meters(current))
        old_meter = line('Old meter', f"{taken_off} = {format_reading(billing.old_meter_usage(current))} cu.m.")

    return f"""<section class="mrn-slip">
<header class="mrn-head"><img class="mrn-logo" src="/assets/vistaverde-logo.png" alt="" width="48" height="48">
<div><p class="mrn-org">{e(settings['association_name'])}</p><p class="mrn-dept">Water Management</p>
<p class="mrn-small">{e(settings['association_address'])}</p><p class="mrn-small">{e(settings['association_contact'])}</p></div></header>
<p class="mrn-title">Notice of meter reading</p>
<p class="mrn-kinds">{kind('residential', 'Residential')}{kind('commercial', 'Commercial')}{area_mark}</p>
<div class="mrn-who">{line('Name', account['name'])}{line('Address', account['address'])}{line('Account no.', account['account_no'])}
{line('Meter no.', _meter_no(ctx, account_id))}{line('Date read', read_on)}{old_meter}</div>
<div class="mrn-figures">{line('Present reading', present, 'cu.m.')}{line('Previous reading', previous or '', 'cu.m.')}{line('Consumption', used, 'cu.m.')}</div>
<p class="mrn-sign"><span class="mrn-sign-line"></span>Meter reader</p>
</section>"""


def _meter_no(ctx, account_id):
    meter = ctx['meters'].get(account_id)
    return meter['meter_no'] if meter else ''


# --- readings grid ---------------------------------------------------------------------------------

@route('GET', '/cycle/readings', roles=READ_ROLES)
def readings_grid(req):
    phase_id = req.query.get('phase', 'all')
    status = req.list_filter('status', GRID_STATUS)
    search = req.query.get('q', '').strip()[:80]
    with db.connect() as c:
        period = billing.current_period(c)
        phases = load_phases(c)
        phase_sql, phase_params = _phase_clause(phase_id, phases)
        search_sql, search_params = _search_and(search)
        clause, params = phase_sql + search_sql + GRID_STATUS[status][1], phase_params + search_params
        # Carried by the sort links, the pager and the save redirect.
        keep = {k: v for k, v in (('phase', phase_id), ('status', status), ('q', search)) if v and v != 'all'}
        sort = ui.Sort.from_query(req.query, '/cycle/readings' + ('?' + urlencode(keep) if keep else ''), GRID_SORT_COLUMNS)
        from_sql = f"FROM accounts a LEFT JOIN readings r ON r.account_id = a.id AND r.period = ? AND {READ} WHERE {billing.ON_WATER}"
        total = c.scalar(f'SELECT COUNT(*) {from_sql}{clause}', (period,) + params)
        pages = max(1, math.ceil(total / GRID_PAGE_SIZE))
        page = min(max(_int_or(req.query.get('page'), 1), 1), pages)
        order_sql, order_params = sort.order(_grid_order(period), 'a.account_no, a.id', 'a.account_no, a.id')
        accounts = c.all(f'SELECT a.id, a.account_no, a.name, a.address {from_sql}{clause} ORDER BY {order_sql} LIMIT ? OFFSET ?',
                         (period,) + params + order_params + (GRID_PAGE_SIZE, (page - 1) * GRID_PAGE_SIZE))
        ctx = load_reading_context(c, [a['id'] for a in accounts], period)
        review = _review_panel(c, period, phase_sql + search_sql, phase_params + search_params)
        missing = {row['phase_id']: row['n'] for row in c.all(
            f'SELECT a.phase_id, COUNT(*) AS n FROM accounts a WHERE {billing.ON_WATER} AND NOT EXISTS '
            f'(SELECT 1 FROM readings r WHERE r.account_id = a.id AND r.period = ? AND {READ}) GROUP BY a.phase_id', (period,))}
    keep.update(sort.params)
    back = '/cycle/readings?' + urlencode({**keep, 'page': page})
    rows = [_grid_row(a, ctx, back, period) for a in accounts]
    # The meter number sits under the account number: one column fewer keeps the grid and its actions on a laptop screen.
    grid = ui.table(['Account / meter', 'Name', 'Previous', 'Present reading', 'Used (m³)', 'Status', 'Actions'], rows,
                    empty='No homeowner matches these filters.' if keep else 'No active homeowners yet.',
                    numeric_cols=(2, 4), sort=sort, keys=[a['id'] for a in accounts])
    e = ui.esc
    fields = ui.join([
        ui.raw(f'<input type="hidden" name="period" value="{e(period)}"><input type="hidden" name="page" value="{page}">'
               + ''.join(f'<input type="hidden" name="{e(k)}" value="{e(v)}">' for k, v in keep.items())),
        ui.field('Date read', 'read_on', type='date', value=db.today(), hint='Used for every reading saved from this page.'),
        ui.remarks(),
        ui.raw(f'<div class="grid-wrap">{grid}</div>'),
    ])
    saved_here = sum(1 for a in accounts if a['id'] in ctx['current'])
    body = ui.join([
        ui.heading('Enter readings', f'{statements.month_label(period)} · page {page} of {pages} · {saved_here} of {len(accounts)} on this page saved',
                   actions=ui.join([
                       ui.raw('<button class="btn btn-primary js-only" type="button" data-dialog-open="review-readings">Review readings</button>'),
                       ui.button_link('/accounts/new', 'Add homeowner', kind='secondary')]),
                   crumbs=[CYCLE_CRUMB, 'Enter readings']),
        _filter_form('/cycle/readings', phases, phase=phase_id, search=search, hidden=sort.params, waiting=missing,
                     extra=_status_select('Status', 'status', GRID_STATUS, status), filtered=status != 'all'),
        ui.notice('Type each present reading and press Enter to move down. Blank rows are skipped. '
                  'A reading lower than last month is not saved — use “Meter replaced” for that homeowner.', 'info'),
        ui.raw('<div class="wide" id="readings-grid">') + ui.form('/cycle/readings', req.user['csrf'], fields, 'Save these readings')
        + ui.raw('</div>'),
        ui.pagination(page, pages, '/cycle/readings?' + urlencode(keep), total=total, noun='homeowner'),
        review,
    ])
    return req.page('Enter readings', body, active='cycle', dots={'cycle'} if sum(missing.values()) else None,
                    live=('readings', 'bills', 'meters', 'accounts'))


def _grid_row(account, ctx, back, period):
    account_id = account['id']
    previous = previous_reading(ctx, account_id)
    current = ctx['current'].get(account_id)
    bill = ctx['bills'].get(account_id)
    e = ui.esc
    name_attr = e(f"for {account['name']}")
    locked = bill is not None and bill['status'] == 'issued'
    lock_attr = ' disabled' if locked else ''
    present_value = e(current['present']) if current else ''
    if previous is None:
        previous_cell = ui.raw(f'<input class="grid-input" name="previous_{e(account_id)}" inputmode="decimal" autocomplete="off" '
                               f'aria-label="Previous reading {name_attr}" data-prev-input{lock_attr}>')
    else:
        previous_cell = previous
        last = ctx['last'].get(account_id)
        if not current and last and last['period'] < statements.add_months(period, -1):
            # Its last reading is older than last month: this reading would charge every month since then.
            previous_cell = ui.raw(f'{e(previous)}<span class="grid-sub">of {e(statements.short_month(last["period"]))}<br>'
                                   f'<a href="/accounts/{e(account_id)}/readings">Fill in</a></span>')
        elif current:
            previous_cell = _with_old_meter(previous, current)
    old_used = billing.old_meter_usage(current) if current else Decimal(0)
    old_attr = f' data-old-use="{e(format_reading(old_used))}"' if old_used else ''
    # The saved reading's version and value travel with the row: saving over a reading someone else changed
    # meanwhile becomes a choice (save_readings), never a silent overwrite.
    present_cell = ui.raw(
        f'<input class="grid-input" name="present_{e(account_id)}" value="{present_value}" inputmode="decimal" autocomplete="off" '
        f'data-grid="present" data-prev="{e(previous or "")}"{old_attr} aria-label="Present reading {name_attr}"{lock_attr}>'
        f'<input type="hidden" name="v_{e(account_id)}" value="{current["version"] if current else 0}">'
        f'<input type="hidden" name="base_present_{e(account_id)}" value="{present_value}">')
    used = format_reading(billing.reading_usage(current)) if current else ''
    used_cell = ui.raw(f'<output class="grid-use" data-use>{e(used)}</output>{_old_meter_share(old_used)}')
    if locked:
        status = ui.pill('Bill issued', 'neutral')
    elif current and current['flag']:
        status = ui.join([ui.pill(current['flag'].capitalize(), 'warn'), ui.dot('Double-check this reading')])
    elif current:
        status = ui.pill('Saved', 'success')
    else:
        status = ui.join([ui.pill('Not entered', 'info'), ui.dot('Reading still needed')])
    status = ui.raw('<span class="grid-status">') + status + ui.raw('</span>')  # pill and its dot stay on one line
    # The name opens the homeowner's page (ledger, bills, past readings); the grid warns first if readings are unsaved.
    name_cell = ui.raw(f'<a class="grid-name" href="/accounts/{e(account_id)}">{e(account["name"])}</a>'
                       f'<span class="grid-sub">{e(account["address"])}</span>')
    meter_no = _meter_no(ctx, account_id)
    account_cell = ui.copyable(account['account_no']) + (
        ui.raw('<span class="grid-sub">Meter ') + ui.copyable(meter_no) + ui.raw('</span>') if meter_no else '')
    return [account_cell, name_cell, previous_cell, present_cell, used_cell, status, _grid_actions(account_id, current, bill, back)]


def _with_old_meter(previous, reading):
    """The previous reading, with the meter(s) taken off that month under it."""
    words = billing.old_meters_words(reading)
    return ui.raw(f'{ui.esc(previous)}<span class="grid-sub grid-old">{ui.esc(words)}</span>') if words else previous


def _old_meter_share(old_used):
    """Under a month's total m³: how much of it the old meter ran."""
    return ui.raw(f'<span class="grid-sub grid-old">{ui.esc(format_reading(old_used))} from the old meter</span>') if old_used else ''


def _grid_actions(account_id, current, bill, back):
    """Edit a saved reading (with a reason, logged); an issued bill locks it, so link to the bill instead."""
    e = ui.esc
    links = []
    if bill is not None and bill['status'] == 'issued':
        links.append(f'<a class="btn btn-secondary btn-small" href="/cycle/bills/{e(bill["id"])}">View bill</a>')
    else:
        if current:
            query = urlencode({'account': account_id, 'back': back})
            links.append(f'<a class="btn btn-secondary btn-small" href="/cycle/readings/edit?{e(query)}">Edit</a>')
        links.append(f'<a class="grid-link" href="/cycle/readings/meter?account={e(account_id)}">Meter replaced</a>')
    return ui.raw(f'<span class="grid-actions">{"".join(links)}</span>')


def _review_panel(c, period, clause, params):
    """A scrollable window with every reading saved this month for the current phase and search (all pages),
    so the office can read them through once for typing mistakes. Each row links to its edit page."""
    rows = c.all(
        'SELECT a.id AS account_id, a.account_no, a.name, r.previous, r.present, r.old_meter_used, r.old_meters, r.flag, r.read_on, '
        "u.display_name AS entered_by, b.id AS bill_id, b.status AS bill_status "
        'FROM readings r JOIN accounts a ON a.id = r.account_id LEFT JOIN users u ON u.id = r.entered_by '
        "LEFT JOIN bills b ON b.account_id = a.id AND b.period = r.period AND b.status <> 'cancelled' "
        f"WHERE r.period = ? AND {billing.ON_WATER} AND {READ}{clause} ORDER BY a.account_no, a.id LIMIT ?",
        (period,) + params + (MAX_REVIEW_ROWS + 1,))
    cut = len(rows) > MAX_REVIEW_ROWS
    rows = rows[:MAX_REVIEW_ROWS]
    e = ui.esc
    table_rows, total, flagged = [], Decimal(0), 0
    back = '/cycle/readings'
    for r in rows:
        used = billing.reading_usage(r)
        total += used
        flagged += 1 if r['flag'] else 0
        if r['bill_status'] == 'issued':
            action = ui.raw(f'<a class="btn btn-secondary btn-small" href="/cycle/bills/{e(r["bill_id"])}">View bill</a>')
        else:
            query = urlencode({'account': r['account_id'], 'back': back})
            action = ui.raw(f'<a class="btn btn-secondary btn-small" href="/cycle/readings/edit?{e(query)}">Edit</a>')
        table_rows.append([
            ui.copyable(r['account_no']), ui.copyable(r['name'], ui.raw(f'<a href="/accounts/{e(r["account_id"])}">{e(r["name"])}</a>')),
            _with_old_meter(r['previous'], r), r['present'],
            ui.raw(ui.esc(format_reading(used)) + _old_meter_share(billing.old_meter_usage(r))),
            ui.pill(r['flag'].capitalize(), 'warn') if r['flag'] else '—', statements.long_date(r['read_on']) or '—', r['entered_by'] or '—', action])
    summary = (f'{len(rows):,} saved · {flagged:,} to double-check · {format_reading(total)} m³ in all'
               + (f' · showing the first {MAX_REVIEW_ROWS:,}; narrow the phase or search to see the rest' if cut else ''))
    table = ui.table(['Account', 'Name', 'Previous', 'Present', 'Used (m³)', 'Flag', 'Date read', 'Typed by', ''], table_rows,
                     numeric_cols=(2, 3, 4), empty='No readings saved yet for this phase and search.')
    return ui.raw(
        '<dialog class="review-panel" id="review-readings" aria-labelledby="review-title">'
        '<header class="review-head"><div>'
        f'<h2 id="review-title">Review readings · {e(statements.month_label(period))}</h2>'
        f'<p class="lead">{e(summary)}. Read each row against the reading sheet; use Edit to correct a typing mistake.</p></div>'
        '<button class="btn btn-secondary" type="button" data-dialog-close>Close</button></header>'
        '<section class="review-unsaved" data-review-unsaved hidden aria-labelledby="review-unsaved-title">'
        '<h3 id="review-unsaved-title">Typed on this page, not saved yet</h3><div data-review-unsaved-list></div>'
        '<button class="btn btn-primary" type="button" data-review-save>Save these readings</button></section>'
        f'<div class="review-body">{table}</div></dialog>')


@route('POST', '/cycle/readings', roles=EDIT_ROLES)
def save_readings(req, c):
    period = billing.current_period(c)
    if req.form.get('period') != period:
        raise UserError('The billing month was changed while this page was open. Reload the page and type the readings again.')
    page = _int_or(req.form.get('page'), 1)
    # Only known list choices go back into the redirect; the readings page re-validates each of them.
    keep = {name: req.form.get(name, '')[:80] for name in ('phase', 'status', 'q', 'sort', 'dir') if req.form.get(name)}
    back = '/cycle/readings?' + urlencode({**keep, 'page': page})
    read_on = req.date('read_on', 'Date read')
    typed = {name[len('present_'):]: value.strip() for name, value in req.form.items()
             if name.startswith('present_') and value.strip()}
    if len(typed) > MAX_ROWS_PER_SAVE:
        raise UserError(f'Save at most {MAX_ROWS_PER_SAVE} readings at a time.')
    if not typed:
        return Redirect(back, ('info', 'No readings were typed, so nothing was saved.'))
    marks = ', '.join('?' for _ in typed)
    accounts = c.all(f'SELECT a.id, a.account_no, a.name FROM accounts a WHERE {billing.ON_WATER} AND a.id IN ({marks}) ORDER BY a.account_no',
                     tuple(typed))
    if len(accounts) != len(typed):
        raise UserError('Some rows belong to homeowners that are no longer active. Reload the page and try again.')
    ctx = load_reading_context(c, list(typed), period)
    plan, settings = None, None
    saved, unchanged, problems, clashes = 0, 0, [], []
    for account in accounts:
        clash = _grid_clash(req, ctx, account['id'], typed[account['id']])
        if clash == 'theirs':      # untouched row whose reading someone saved meanwhile: keep theirs
            unchanged += 1
            continue
        if clash == 'conflict':    # both typed different numbers: the person chooses (readings_resolve_page)
            clashes.append(account['id'])
            continue
        try:
            outcome = _save_reading(c, req, account, ctx, typed[account['id']], period, read_on,
                                    expected_version=(ctx['current'][account['id']]['version']
                                                      if account['id'] in ctx['current'] else None))
        except UserError as error:
            problems.append(f"{account['account_no']} {error}")
            continue
        if outcome is None:
            unchanged += 1
            continue
        saved += 1
        bill = ctx['bills'].get(account['id'])
        if bill:  # a draft: its water charge must follow the corrected reading
            plan = plan or plan_for(c, period)
            settings = settings or statements.office_settings(c)
            refresh_draft(c, bill['id'], plan, settings)
    sync_readings_alert(c, period)
    message = f'Saved {saved} reading{"s" if saved != 1 else ""}.'
    if unchanged:
        message += f' {unchanged} unchanged.'
    if clashes:
        query = [('back', back), ('read_on', read_on)] + [('a', account_id) for account_id in clashes[:MAX_CLASHES_SHOWN]]
        query += [(f'm_{account_id}', typed[account_id]) for account_id in clashes[:MAX_CLASHES_SHOWN]]
        return Redirect('/cycle/readings/resolve?' + urlencode(query),
                        ('warn', f'{message} {len(clashes)} reading{"s" if len(clashes) != 1 else ""} were saved by someone else '
                                 'while you typed: choose which number to keep.'))
    if problems:
        shown = '; '.join(problems[:8]) + ('; …' if len(problems) > 8 else '')
        return Redirect(back, ('warn', f'{message} Not saved ({len(problems)}): {shown}'))
    return Redirect(back, ('success', message))


def _grid_clash(req, ctx, account_id, typed_text):
    """'' (save normally), 'theirs' (someone saved this row meanwhile and this person did not change it) or
    'conflict' (both changed it to different numbers). Compared as numbers, so '599' and '599.0' agree."""
    existing = ctx['current'].get(account_id)
    if existing is None:
        return ''

    def number(text):  # Decimal equality ignores trailing zeros; text that is not a reading compares as text
        try:
            return parse_reading(text)
        except UserError:
            return (text or '').strip()
    mine, theirs = number(typed_text), number(existing['present'])
    if mine == theirs:  # same number as saved: nothing to write (date corrections use the edit page)
        return 'theirs'
    if req.form.get(f'v_{account_id}', '') == str(existing['version']):
        return ''
    if mine == number(req.form.get(f'base_present_{account_id}', '')):
        return 'theirs'
    return 'conflict'


@route('GET', '/cycle/readings/resolve', roles=EDIT_ROLES)
def readings_resolve_page(req):
    """Readings two people typed differently: show both numbers, the person ticks which to keep and saves again."""
    back = _readings_back(req.query.get('back'))
    ids = req.query_lists.get('a', [])[:MAX_CLASHES_SHOWN]
    with db.connect() as c:
        period = billing.current_period(c)
        found = {a['id']: a for a in c.all(f"SELECT id, account_no, name FROM accounts WHERE id IN ({', '.join('?' for _ in ids)})",
                                            tuple(ids))} if ids else {}
        ctx = load_reading_context(c, list(found), period)
        typists = {row['id']: row['display_name'] for row in c.all('SELECT id, display_name FROM users')}
    e = ui.esc
    rows, hidden = [], [f'<input type="hidden" name="period" value="{e(period)}">',
                        f'<input type="hidden" name="read_on" value="{e(req.query.get("read_on", db.today())[:10])}">']
    for account_id in ids:
        account, current = found.get(account_id), ctx['current'].get(account_id)
        mine = (req.query.get(f'm_{account_id}') or '').strip()[:20]
        if account is None or current is None or not mine:
            continue
        who = typists.get(current['entered_by'], 'Someone else')
        field = f'present_{e(account_id)}'
        rows.append(f'<tr><th scope="row">{e(account["account_no"])}<span class="grid-sub">{e(account["name"])}</span></th>'
                    f'<td><label class="pick"><input type="radio" name="{field}" value="{e(current["present"])}"> '
                    f'<span>{e(current["present"])}<span class="grid-sub">{e(who)}, {e(db.office_clock(current["entered_at"]))}</span></span></label></td>'
                    f'<td><label class="pick"><input type="radio" name="{field}" value="{e(mine)}" checked> <span>{e(mine)}</span></label></td></tr>')
        hidden.append(f'<input type="hidden" name="v_{e(account_id)}" value="{current["version"]}">'
                      f'<input type="hidden" name="base_present_{e(account_id)}" value="{e(current["present"])}">')
    crumbs = [CYCLE_CRUMB, ('Enter readings', back), 'Choose which reading to keep']
    if not rows:
        return req.page('Readings', ui.join([ui.heading('Nothing to choose', crumbs=crumbs),
                                             ui.empty('These readings were already settled.', ui.button_link(back, 'Back to readings'))]),
                        active='cycle', live=False)
    table = ui.raw('<div class="table-wrap"><table class="ledger resolver"><thead><tr><th scope="col">Homeowner</th>'
                   '<th scope="col">Saved by someone else</th><th scope="col">What you typed</th></tr></thead>'
                   f'<tbody>{"".join(rows)}</tbody></table></div>')
    form = ui.form('/cycle/readings', req.user['csrf'], ui.join([ui.raw(''.join(hidden)), table]), 'Save my choices',
                   secondary=ui.button_link(back, 'Cancel', kind='secondary'))
    body = ui.join([ui.heading('Choose which reading to keep', 'Another computer saved these readings while you were typing. '
                               'Nothing of yours was saved for them yet.', crumbs=crumbs), form])
    return req.page('Choose readings', body, active='cycle', live=False)


def _save_reading(c, req, account, ctx, text, period, read_on, *, previous=None, expected_version=None, old_meters=None):
    """Validate then write one reading. Returns the reading id, or None if nothing changed.
    Raises UserError before any write, so a bad row never leaves half a change behind.

    `previous` corrects a hand-typed first reading, `old_meters` ({column: value}) the meters taken off (edit page only)."""
    account_id = account['id']
    try:
        present = format_reading(parse_reading(text))
    except UserError:
        raise UserError('has a reading that is not a number.') from None
    previous = previous if previous is not None else previous_reading(ctx, account_id)
    if previous is None:
        typed_previous = req.form.get(f'previous_{account_id}', '').strip()
        if not typed_previous:
            raise UserError('needs the previous reading too (no earlier reading on file).')
        try:
            previous = format_reading(parse_reading(typed_previous))
        except UserError:
            raise UserError('has a previous reading that is not a number.') from None
    bill = ctx['bills'].get(account_id)
    if bill and bill['status'] == 'issued':
        raise UserError('already has an issued bill; cancel that bill first to change the reading.')
    usage = Decimal(present) - Decimal(previous)
    if usage < 0:
        raise UserError(_lower_than_last_month(ctx, account_id, previous))
    existing = ctx['current'].get(account_id)
    if existing and all(existing[k] == v for k, v in {'present': present, 'previous': previous, 'read_on': read_on, **(old_meters or {})}.items()):
        return None
    flag = reading_flag(usage, ctx['history'][account_id])
    taken_back = ctx['taken_back'].get(account_id)
    if existing and existing['flag'] == 'meter replaced':
        flag = 'meter replaced'
    if existing and existing['flag'] == AVERAGE_FLAG and (existing['previous'], existing['present']) == (previous, present):
        flag = AVERAGE_FLAG  # only the date was corrected: the reading is still the billed average
    meter = ctx['meters'].get(account_id)
    values = {'previous': previous, 'present': present, 'read_on': read_on, 'flag': flag,
              'entered_by': req.user['id'], 'entered_at': db.now(), **(old_meters or {})}
    if existing:
        changes = {k: v for k, v in values.items() if existing[k] != v}
        if not c.update('readings', existing['id'], changes, expected_version=expected_version):
            raise UserError('was changed on another computer at the same moment; reload the page and check it.')
        reading_id = existing['id']
        # The office asked to see who corrected a saved reading (e.g. 600 typed, meant 599).
        audit.log(c, req.user, 'reading.edit', 'reading', reading_id, {k: existing[k] for k in changes}, changes)
    else:
        meter_id = meter['id'] if meter else None
        if taken_back:  # the row of a reading taken back earlier is used again
            reading_id = taken_back['id']
            c.update('readings', reading_id, {**values, 'meter_id': meter_id})
        else:
            reading_id = c.insert('readings', {'account_id': account_id, 'period': period, 'meter_id': meter_id, **values})
        audit.log(c, req.user, 'reading.save', 'reading', reading_id, None,
                  {'previous': previous, 'present': present, 'read_on': read_on, 'flag': flag})
    _sync_flag_alert(c, account, period, flag, usage)
    return reading_id


def _lower_than_last_month(ctx, account_id, previous):
    """Why a present reading below the previous one is refused, worded to follow the account number.

    After a month billed by average the previous reading is an estimate, so a lower number on the meter is normal and
    "Meter replaced" would be wrong advice."""
    last = ctx['last'].get(account_id)
    if last and last['flag'] == AVERAGE_FLAG and last['present'] == previous:
        return (f"is lower than {previous}, where {statements.month_label(last['period'])} ended when it was billed by average. "
                f'Type {previous} to bill 0 m³ this month, or correct the average of {statements.month_label(last["period"])} first.')
    return f'is lower than last month ({previous}); if the meter was replaced use “Meter replaced”.'


def _sync_flag_alert(c, account, period, flag, usage):
    key = f"{account['id']}:{period}"
    if flag in ('zero use', 'high use', 'low use'):
        alerts.raise_alert(c, 'reading_flag', key,
                           f"{account['name']} ({account['account_no']}): {flag}, {format_reading(usage)} m³ in {statements.month_label(period)}.",
                           f"/accounts/{account['id']}", 'warn')
    else:
        alerts.resolve_alert(c, 'reading_flag', key, None)


# --- correct a saved reading ------------------------------------------------------------------------------

def _readings_back(value):
    """Only a readings page may be the return address (never another site, never another screen)."""
    value = (value or '').strip()
    if value.startswith('/cycle/readings') and '//' not in value and '\\' not in value and len(value) <= 400:
        return value
    return '/cycle/readings'


def _first_reading_on_file(ctx, account_id):
    """No earlier reading and no meter start: the previous reading was typed by hand, so it may be corrected too."""
    meter = ctx['meters'].get(account_id)
    return ctx['last'].get(account_id) is None and not (meter and meter['start_reading'])


@route('GET', '/cycle/readings/edit', roles=EDIT_ROLES)
def edit_reading_page(req):
    back = _readings_back(req.query.get('back'))
    with db.connect() as c:
        account = _load_account(c, req.query.get('account', ''))
        period = billing.current_period(c)
        ctx = load_reading_context(c, [account['id']], period)
        current = ctx['current'].get(account['id'])
        if current is None:
            raise NotFound('No reading is saved for this homeowner this month yet. Type it in the readings grid.')
        typed_by = c.scalar('SELECT display_name FROM users WHERE id = ?', (current['entered_by'],)) if current['entered_by'] else None
    bill = ctx['bills'].get(account['id'])
    facts = ui.facts([
        ('Homeowner', ui.raw(f'<a href="/accounts/{ui.esc(account["id"])}">{ui.esc(account["name"])}</a>')),
        ('Account no.', ui.copyable(account['account_no'])), ('Meter no.', _meter_no(ctx, account['id']) or '—'),
        *_meters_taken_off(current),
        ('Previous reading', current['previous']), ('Saved present reading', current['present']),
        ('Used', _usage_words(current)), ('Flag', current['flag'].capitalize() or '—'),
        ('Typed by', f"{typed_by or '—'} · {db.office_minute(current['entered_at'])}"),
    ])
    crumbs = [CYCLE_CRUMB, ('Enter readings', back), f"Edit reading · {account['name']}"]
    heading = ui.heading('Correct a saved reading', f"{account['name']} · {statements.month_label(period)}", crumbs=crumbs)
    if bill is not None and bill['status'] == 'issued':
        locked = ui.notice('This month’s bill is already issued, so the reading is locked. Cancel the bill first, then correct the reading.',
                           'warn', action=ui.button_link(f"/cycle/bills/{bill['id']}", 'Open the bill', kind='secondary'))
        return req.page('Edit reading', ui.join([heading, facts, locked]), active='cycle', live=False)
    e = ui.esc
    holder = editing.acquire('readings', current['id'], req.user)
    fields = [
        ui.raw(f'<input type="hidden" name="account_id" value="{e(account["id"])}"><input type="hidden" name="period" value="{e(period)}">'
               f'<input type="hidden" name="back" value="{e(back)}">'),
        facts,
        editing.version_fields(current['version'], _reading_text(current, account['id'], ctx)),
        editing.lock_marker('readings', current['id']),
    ]
    if _first_reading_on_file(ctx, account['id']):
        fields.append(ui.field('Previous reading', f"previous_{account['id']}", value=current['previous'], attrs='inputmode="decimal"',
                               hint='No earlier reading is on file, so this one was typed by hand and can be corrected too.'))
    fields += _old_final_fields(current)
    fields += [
        ui.field('Correct present reading', 'present', value=current['present'], attrs='inputmode="decimal" autocomplete="off" autofocus',
                 hint='Type the number exactly as written on the reading sheet.'),
        ui.field('Date read', 'read_on', type='date', value=current['read_on'] or db.today()),
        ui.reason('Why is it being changed?', hint='For example “typed 600, sheet says 599”. Kept in the activity log.'),
    ]
    if holder:
        banner = editing.lock_banner(holder, 'readings', current['id'], can_take_over=req.user['role'] == 'admin',
                                     csrf=req.user['csrf'], back=f"/cycle/readings/edit?{urlencode({'account': account['id'], 'back': back})}")
        return req.page('Edit reading', ui.join([heading, banner, facts]), active='cycle', live=False)
    form = ui.form('/cycle/readings/edit', req.user['csrf'], ui.join(fields), 'Save correction',
                   secondary=ui.button_link(back, 'Cancel', kind='secondary'))
    note = ui.notice('A draft bill for this month is recalculated from the corrected reading.', 'info') if bill else ''
    return req.page('Edit reading', ui.join([heading, note, form]), active='cycle', live=False)


def _meters_taken_off(reading):
    """Facts: each meter taken off in the reading's month, with its last m³."""
    return [(f"Meter taken off, {m['meter_no'] or 'no number'}",
             f"{m['previous']} to {m['present']} ({format_reading(Decimal(m['present']) - Decimal(m['previous']))} m³, billed with this month)")
            for m in billing.old_meters(reading)]


def _old_final_name(index):
    return f'old_final_{index}'


def _old_final_fields(reading):
    """One box per meter taken off in the reading's month, so water added by mistake can be taken out again: the old meter of
    1D-0219 was typed as ending 4 m³ higher, though November had already billed those 4 as an average (Gemma, 2026-12-19)."""
    return [ui.field(f"Final reading of the old meter {m['meter_no']}".rstrip(), _old_final_name(index), value=m['present'],
                     attrs='inputmode="decimal" autocomplete="off"',
                     hint=f"It started this month at {m['previous']}. Type {m['previous']} if its water is already billed, for example "
                          'when last month was billed by average: then only the new meter is billed.')
            for index, m in enumerate(billing.old_meters(reading))]


def _corrected_old_meters(req, reading):
    """readings.old_meter_used / old_meters from the boxes of `_old_final_fields`. A meter that ends where it started has no
    water to bill and leaves the list; a page opened before these boxes existed sends none and keeps what is saved."""
    kept = []
    for index, meter in enumerate(billing.old_meters(reading)):
        typed = req.form.get(_old_final_name(index))
        final = meter['present'] if typed is None else req.reading(_old_final_name(index), 'Final reading of the old meter')
        if Decimal(final) < Decimal(meter['previous']):
            raise UserError(f"The final reading of the old meter cannot be lower than where it started this month ({meter['previous']}).")
        if Decimal(final) > Decimal(meter['previous']):
            kept.append({**meter, 'present': final})
    return billing.old_meter_columns(kept)


def _usage_words(reading):
    """'25 m³', or '22 m³ old meter + 25 m³ new meter = 47 m³' for a month a meter was replaced in."""
    total, old_used = billing.reading_usage(reading), billing.old_meter_usage(reading)
    if not old_used:
        return f'{format_reading(total)} m³'
    return (f'{format_reading(old_used)} m³ old meter + {format_reading(total - old_used)} m³ new meter '
            f'= {format_reading(total)} m³')


READING_LABELS = {'present': 'Present reading', 'read_on': 'Date read'}


def _reading_text(current, account_id, ctx):
    """The saved reading as the correction form shows it (raw text), for the merge."""
    text = {'present': current['present'], 'read_on': current['read_on'] or '',
            **{_old_final_name(index): m['present'] for index, m in enumerate(billing.old_meters(current))}}
    if _first_reading_on_file(ctx, account_id):
        text[f'previous_{account_id}'] = current['previous']
    return text


@route('POST', '/cycle/readings/edit', roles=EDIT_ROLES, reason=True)
def edit_reading(req, c):
    period = billing.current_period(c)
    if req.form.get('period') != period:
        raise UserError('The billing month was changed while this page was open. Go back to the readings and open the reading again.')
    back = _readings_back(req.form.get('back'))
    account = _load_account(c, req.form.get('account_id', ''))
    ctx = load_reading_context(c, [account['id']], period)
    current = ctx['current'].get(account['id'])
    if current is None:
        raise UserError('No reading is saved for this homeowner this month yet. Type it in the readings grid.')
    other = editing.holder_other_than(c, 'readings', current['id'], req.user)
    if other:
        raise UserError(f"{other['user_name']} is correcting this reading now, so your change was not saved. Open it again when they are done.")
    version = editing.posted_version(req)
    if version is None:
        raise UserError('This page is out of date. Open the reading again, then make your correction.')
    saved_text = _reading_text(current, account['id'], ctx)
    labels = {**READING_LABELS, f"previous_{account['id']}": 'Previous reading',
              **{_old_final_name(index): 'Final reading of the old meter' for index in range(len(billing.old_meters(current)))}}
    kept, who = [], ''
    if version != current['version']:  # someone saved this reading since the page was drawn
        conflicts, kept = editing.merge_form(req, saved_text, saved_text.keys(),
                                             {field: parse_reading for field in saved_text if field != 'read_on'})
        who, when = editing.last_change(c, 'reading', current['id'])
        if conflicts:
            raise ShowPage('Edit reading', editing.resolver_page(
                req, title=f"Reading for {account['name']}: choose what to keep",
                crumbs=[CYCLE_CRUMB, ('Enter readings', back), 'Choose what to keep'], action='/cycle/readings/edit',
                labels=labels, conflicts=conflicts, saved_text=saved_text, version=current['version'], who=who, when=when,
                cancel=back), active='cycle')
    read_on = req.date('read_on', 'Date read')
    old_meters = _corrected_old_meters(req, current)
    previous = None
    if _first_reading_on_file(ctx, account['id']):
        typed_previous = req.form.get(f"previous_{account['id']}", '').strip()
        try:
            previous = format_reading(parse_reading(typed_previous))
        except UserError:
            raise UserError('The previous reading must be a number.') from None
    try:
        reading_id = _save_reading(c, req, account, ctx, req.form.get('present', '').strip(), period, read_on,
                                   previous=previous, expected_version=current['version'], old_meters=old_meters)
    except UserError as error:
        raise UserError(f'This reading {error}') from None
    editing.release(c, 'readings', current['id'], req.user)
    if reading_id is None:  # same numbers again (or a double press): one change, never two
        return Redirect(back, ('info', f"Nothing changed for {account['name']}; the saved reading already matches."
                               + editing.kept_note(kept, labels, who)))
    bill = ctx['bills'].get(account['id'])
    if bill:
        refresh_draft(c, bill['id'], plan_for(c, period), statements.office_settings(c))
    sync_readings_alert(c, period)
    saved = c.one('SELECT previous, present, old_meter_used FROM readings WHERE id = ?', (reading_id,))
    return Redirect(back, ('success', f"Reading for {account['name']} corrected: {_usage_words(saved)} to be billed. The change and its reason are in the activity log."
                           + editing.kept_note(kept, labels, who)))


# --- meter replacement ---------------------------------------------------------------------------------

@route('GET', '/cycle/readings/meter', roles=EDIT_ROLES)
def meter_page(req):
    with db.connect() as c:
        account = _load_account(c, req.query.get('account', ''))
        period = billing.current_period(c)
        ctx = load_reading_context(c, [account['id']], period)
    old_final = _old_meter_field(ctx, account['id'])
    second = _is_second_this_month(ctx, account['id'])
    current = ctx['current'].get(account['id'])
    fields = ui.join([
        ui.raw(f'<input type="hidden" name="account_id" value="{ui.esc(account["id"])}">'),
        ui.notice(f"{statements.month_label(period)} already has a replaced meter. It is saved and will be billed: "
                  f'{_usage_words(current)}. Use this form again only if the new meter’s details are wrong or it was replaced too.',
                  'info') if second else '',
        ui.facts([('Homeowner', f"{account['name']} ({account['account_no']})"),
                  *(_meters_taken_off(current) if second else ()),
                  ('Meter on the house now' if second else 'Old meter', _meter_no(ctx, account['id']) or '—'),
                  ('Its starting reading' if second else 'Old meter’s last reading', previous_reading(ctx, account['id']) or '—')]),
        old_final,
        ui.field('New meter number', 'meter_no'),
        ui.field('New meter’s starting reading', 'start_reading', value='0', attrs='inputmode="decimal"',
                 hint='The number on the new meter when it was installed (often 0).'),
        ui.field('Date installed', 'installed_on', type='date', value=db.today()),
        ui.field('Present reading on the new meter', 'present', required=False, attrs='inputmode="decimal"',
                 hint=f'For {statements.month_label(period)}. Leave blank to enter it later in the grid.'),
        ui.reason('Why was it replaced?', hint='Required. For example: meter stopped, replaced by the plumber.'),
    ])
    crumbs = [CYCLE_CRUMB, ('Enter readings', '/cycle/readings'), 'Meter replaced']
    body = ui.heading('Meter replaced', 'Record the new meter so this month’s usage starts from its first reading.', crumbs=crumbs) + ui.form(
        '/cycle/readings/meter', req.user['csrf'], fields, 'Save new meter', attrs='data-sum',
        secondary=ui.button_link('/cycle/readings', 'Cancel', kind='secondary'))
    return req.page('Meter replaced', body, active='cycle', live=False)


@route('POST', '/cycle/readings/meter', roles=EDIT_ROLES, reason=True)
def replace_meter(req, c):
    account = _load_account(c, req.form.get('account_id', ''))
    period = billing.current_period(c)
    meter_no = req.text('meter_no', 'New meter number', limit=40)
    start = req.reading('start_reading', 'Starting reading')
    installed_on = req.date('installed_on', 'Date installed')
    present = req.reading('present', 'Present reading') if req.form.get('present', '').strip() else None
    ctx = load_reading_context(c, [account['id']], period)
    bill = ctx['bills'].get(account['id'])
    if bill and bill['status'] == 'issued':
        raise UserError('This homeowner already has an issued bill for this month. Cancel it first.')
    if present is not None and Decimal(present) < Decimal(start):
        raise UserError('The present reading cannot be lower than the new meter’s starting reading.')
    old_meter = _old_meter_reading(req, ctx, account['id'], present)
    old = ctx['meters'].get(account['id'])
    if old:
        c.update('meters', old['id'], {'removed_on': installed_on})
    meter_id = c.insert('meters', {'account_id': account['id'], 'meter_no': meter_no, 'installed_on': installed_on,
                                   'start_reading': start})
    reading_id, reading_before = None, None
    if present is not None:
        values = {'meter_id': meter_id, 'previous': start, 'present': present, 'read_on': installed_on,
                  'flag': 'meter replaced', 'entered_by': req.user['id'], 'entered_at': db.now(), **old_meter}
        existing = ctx['current'].get(account['id']) or ctx['taken_back'].get(account['id'])
        if existing:
            reading_id = existing['id']
            reading_before = {k: existing[k] for k in ('meter_id', 'previous', 'present', 'read_on', 'flag',
                                                       'old_meter_used', 'old_meters')}
            c.update('readings', existing['id'], values)
        else:
            reading_id = c.insert('readings', {'account_id': account['id'], 'period': period, **values})
        if bill:
            refresh_draft(c, bill['id'], plan_for(c, period), statements.office_settings(c))
        sync_readings_alert(c, period)
    audit.log(c, req.user, 'meter.replace', 'account', account['id'],
              {'meter_no': old['meter_no'] if old else '', 'old_meter_id': old['id'] if old else None, 'reading_row': reading_before},
              {'meter_no': meter_no, 'start_reading': start, 'installed_on': installed_on, 'present': present,
               'new_meter_id': meter_id, 'reading_id': reading_id, **old_meter})
    month = ''
    if reading_id:
        saved = c.one('SELECT previous, present, old_meter_used FROM readings WHERE id = ?', (reading_id,))
        month = f' To be billed for {statements.month_label(period)}: {_usage_words(saved)}.'
    return Redirect('/cycle/readings', ('success', f"New meter {meter_no} saved for {account['name']}.{month}"))


# Asked, never guessed: an average billed last month was typed as the old meter's last water and charged twice (2026-12-19).
OLD_METER_WATER = {'yes': 'Yes, add the old meter’s last water',
                   'no': 'No, bill the new meter only (already billed, or it did not move)'}


def _is_second_this_month(ctx, account_id):
    """This month's reading already comes from a replacement: the meter now on the house was put in this month."""
    current = ctx['current'].get(account_id)
    return current is not None and current['flag'] == 'meter replaced'


def _old_meter_field(ctx, account_id):
    """The box for the final reading of the meter coming off. The first replacement of a month needs it; a second one in the
    same month leaves it optional, since saving again is also how a mistyped new meter is put right."""
    old_from, old_no = previous_reading(ctx, account_id), _meter_no(ctx, account_id) or 'the old meter'
    if old_from is None:
        return ''
    if _is_second_this_month(ctx, account_id):
        return ui.field(f'Final reading of meter {old_no} (only if it is being taken off too)', 'old_meter_final', required=False,
                        attrs='inputmode="decimal"',
                        hint=f'Meter {old_no} was put in this month. If it is now replaced again, type the number it shows: its water '
                             f'from {old_from} is billed too. Leave blank if you are only correcting the new meter’s details. To correct '
                             'the meter taken off before it, use Edit on the readings page.')
    current = ctx['current'].get(account_id)
    return ui.join([
        _already_billed_notice(ctx['last'].get(account_id)),
        ui.select('Does the old meter have water that is not billed yet?', 'old_meter_water', (('', 'Choose'),) + tuple(OLD_METER_WATER.items()),
                  hint=f'The old meter is billed up to {old_from}.'),
        ui.raw('<div data-if="old_meter_water=yes">'),
        ui.field('Old meter’s final reading', 'old_meter_final', value=current['present'] if current else '', attrs='inputmode="decimal"',
                 hint=f'The number on the old meter when it was taken off. Its water from {old_from} is billed with the new meter’s '
                      '(the office’s “old meter + new meter”).'),
        ui.raw('</div>'),
    ])


def _already_billed_notice(last):
    """A meter that stood still last month was often billed by average, and that water must not be added again."""
    if last is None or last['flag'] not in (AVERAGE_FLAG, 'zero use'):
        return ''
    month = statements.month_label(last['period'])
    if last['flag'] == AVERAGE_FLAG:
        return ui.notice(f"{month} was billed by average, up to {last['present']}. That water is already billed: choose No, unless the old "
                         f"meter itself went past {last['present']}.", 'warn')
    return ui.notice(f"The old meter did not move in {month} (it stayed at {last['present']}). If {month} was billed by average, also in "
                     'Excel, that water is already billed: choose No.', 'warn')


def _old_meter_reading(req, ctx, account_id, present):
    """readings.old_meter_used / old_meters for the replacement: the last m³ of the meter coming off are billed with the
    new meter's (Jorell, 2026-12-17: Excel bills "OLD METER 22 CUM + NEW METER 25 CUM = 47"). {} keeps what is saved."""
    old_from = previous_reading(ctx, account_id)
    if old_from is None:
        return {}
    second = _is_second_this_month(ctx, account_id)
    if second and not req.form.get('old_meter_final', '').strip():
        return {}
    if not second and req.choice('old_meter_water', OLD_METER_WATER, 'answer about the old meter’s water') == 'no':
        return billing.old_meter_columns([])
    final = req.reading('old_meter_final', 'Old meter’s final reading')
    if Decimal(final) < Decimal(old_from):
        raise UserError(f'The final reading of the meter taken off cannot be lower than where it started this month ({old_from}).')
    earlier = billing.old_meters(ctx['current'][account_id]) if second else []
    if Decimal(final) == Decimal(old_from):
        return {} if second else billing.old_meter_columns([])
    if present is None:
        raise UserError('Type the present reading on the new meter too: the water of the meter taken off is billed with it.')
    taken_off = {'meter_no': _meter_no(ctx, account_id) or '', 'previous': old_from, 'present': final}
    return billing.old_meter_columns(earlier + [taken_off])


# --- bills: building -------------------------------------------------------------------------------------

# A month's bills use the rate version in force on this day of the month (Admin > New water rates says so).
RATE_DAY = 11


def plan_for(c, period):
    plan = billing.current_plan(c, statements.day_in(period, RATE_DAY).isoformat())
    if plan is None:
        raise UserError('No water rate is in effect for this billing month. Ask the administrator to add one.')
    return plan


def refresh_drafts(c, *, account_id=None, ids=None):
    """Work drafts out again from what the records say now (reading, type, water rates, system loss, dues paid); returns the
    ids of those whose amounts changed. All drafts, or one homeowner's, or `ids`.

    A draft keeps the amounts it was made with, and the draft SOA and issuing use them as they are. So whatever changes one
    of those must call this at once: the draft of somebody who paid the dues a day later still asked for them
    (Faye, 2026-12-19: 2-0129). Starting the server and issuing call it too, for a change that came another way (sync)."""
    only, params = '', ()
    if account_id is not None:
        only, params = ' AND b.account_id = ?', (account_id,)
    elif ids is not None:
        if not ids:
            return set()
        only, params = f" AND b.id IN ({', '.join('?' for _ in ids)})", tuple(ids)
    drafts = c.all("SELECT b.id, b.account_id, b.period, b.detail, a.has_dues FROM bills b JOIN accounts a ON a.id = b.account_id "
                   f"WHERE b.status = 'draft' AND a.type_check = ''{only}", params)
    settings, months, changed = statements.office_settings(c), {}, set()
    for bill in drafts:
        if bill['period'] not in months:
            months[bill['period']] = plan_for(c, bill['period']), dues_paid_ahead(c, bill['period'], account_id)
        plan, paid_ahead = months[bill['period']]
        dues_months, is_paid_ahead = dues_now(json.loads(bill['detail']), bill['account_id'] in paid_ahead, settings, bill['has_dues'])
        if refresh_draft(c, bill['id'], plan, settings, dues_months=dues_months, dues_paid_ahead=is_paid_ahead):
            changed.add(bill['id'])
    return changed


def dues_now(detail, is_paid_ahead, settings, has_dues):
    """(months of dues, whether they are left out because they are paid or not due at all) a draft should carry now. A draft
    of several months, or one somebody typed 0 on, is the office's own choice and stays, except that a homeowner without
    monthly dues (accounts.has_dues) never has any. Pure."""
    if not has_dues:
        return 0, True
    if is_paid_ahead and detail['dues_months'] <= 1:
        return 0, True
    if detail.get('dues_paid_ahead') and not is_paid_ahead and settings['dues_on_water_bill']:
        return 1, False     # that payment was voided: the month is owed again
    return detail['dues_months'], False


def system_loss_line(usage, bulk):
    """Consumption × the month's charged system loss rate, or None (no figures saved, or no use)."""
    if bulk is None or usage <= 0 or bulk.charged_loss_rate <= 0:
        return None
    return {'m3': format_reading(usage), 'rate_cents': int(bulk.charged_loss_rate * 100),
            'full_rate_cents': int(bulk.loss_rate * 100), 'subsidy_percent': bulk.subsidy_percent,
            'amount_cents': round_half_up(usage * bulk.charged_loss_rate * 100)}


def bill_values(account, reading, plan, settings, *, dues_months, other_lines, prior_cents, meter_no, bulk=None, average=None,
                dues_credit_cents=0, dues_paid_ahead=False):
    """All money columns + detail for a draft. The server's numbers are the only numbers. `prior_cents` is the ledger
    balance; of the dues paid ahead in it (`dues_credit_cents`) only this bill's dues come off (ledger.dues_not_on_statement).

    `average` ({'m3', 'basis'}) marks a reading the office billed as an average; the statement prints it.
    `dues_paid_ahead` marks a bill without dues because they are paid already or the homeowner has none (accounts.has_dues), so
    they come back when that payment is voided or the homeowner gets dues again."""
    calc = billing.calculate_reading(reading, billing.plan_config(plan), account['category'])
    dues_rate = int(settings['dues_cents'])
    dues = dues_rate * dues_months
    loss = system_loss_line(calc.usage, bulk)
    # System loss is billed with the "other" charges (bills has no column of its own); detail keeps it apart.
    other = sum(line['amount_cents'] for line in other_lines) + (loss['amount_cents'] if loss else 0)
    detail = {
        'previous': reading['previous'], 'present': reading['present'], 'usage': format_reading(calc.usage),
        'category': account['category'], 'meter_no': meter_no, 'flag': reading['flag'],
        'lines': [line.to_dict() for line in calc.lines],
        'dues_months': dues_months, 'dues_rate_cents': dues_rate, 'other_lines': other_lines,
        'system_loss': loss,
    }
    if reading['old_meter_used'] != '':
        detail['old_meters'] = [{**m, 'usage': format_reading(Decimal(m['present']) - Decimal(m['previous']))}
                                for m in billing.old_meters(reading)]
    if average:
        detail['average'] = {'m3': average['m3'], 'basis': average['basis']}
    if dues_paid_ahead:
        detail['dues_paid_ahead'] = True
    return {
        'reading_id': reading['id'], 'rate_plan_id': plan['id'], 'water_cents': calc.water_cents, 'dues_cents': dues,
        'other_cents': other, 'total_cents': calc.water_cents + dues + other,
        'prior_balance_cents': prior_cents + ledger.dues_not_on_statement(dues_credit_cents, dues),
        'detail': json.dumps(detail, sort_keys=True),
    }


def carried_average(detail, reading):
    """The average line of an earlier bill detail, kept only while the reading is still that average: a normal
    correction of the reading (flag and numbers change) must make the line disappear."""
    average = detail.get('average')
    if not average or reading['flag'] != AVERAGE_FLAG:
        return None
    if billing.reading_usage(reading) != Decimal(average['m3']):
        return None
    return average


def refresh_draft(c, bill_id, plan, settings, *, dues_months=None, other_lines=None, average=None, dues_paid_ahead=False):
    """Recalculate a draft from its reading (and optionally new dues/other lines). Draft-only. True when an amount or the
    rate version changed. `dues_paid_ahead` goes with `dues_months` (bill_values)."""
    bill = c.one("SELECT * FROM bills WHERE id = ? AND status = 'draft'", (bill_id,))
    if bill is None:
        raise UserError('This bill is no longer a draft, so it cannot be changed. Reload the page.')
    account = c.one('SELECT id, category FROM accounts WHERE id = ?', (bill['account_id'],))
    reading = c.one('SELECT * FROM readings WHERE account_id = ? AND period = ?', (bill['account_id'], bill['period']))
    detail = json.loads(bill['detail'])
    if reading is None:
        raise UserError('A draft bill has no reading any more. Discard that draft on Bills, then try again.')
    if dues_months is None:
        dues_months, dues_paid_ahead = detail['dues_months'], detail.get('dues_paid_ahead', False)
    values = bill_values(
        account, reading, plan, settings,
        dues_months=dues_months,
        other_lines=detail['other_lines'] if other_lines is None else other_lines,
        prior_cents=ledger.balance(c, bill['account_id']), dues_credit_cents=ledger.dues_credit(c, bill['account_id']),
        meter_no=detail.get('meter_no', ''),
        bulk=billing.period_bulk_rates(c, bill['period']), average=average or carried_average(detail, reading), dues_paid_ahead=dues_paid_ahead)
    # bill_values rebuilds detail from scratch; the office's per-statement note choices must survive it.
    kept = {k: detail[k] for k in STATEMENT_NOTE_KEYS if k in detail}
    if kept:
        values['detail'] = json.dumps({**json.loads(values['detail']), **kept}, sort_keys=True)
    changes = {k: v for k, v in values.items() if bill[k] != v}
    if changes and not c.update('bills', bill_id, changes, only_if={'status': 'draft'}):
        raise UserError('This bill is no longer a draft, so it cannot be changed. Reload the page.')
    return not changes.keys().isdisjoint(DRAFT_AMOUNTS)


def dues_paid_ahead(c, period, account_id=None):
    """Accounts whose dues of this month are already charged outside a statement: by a receipt (dues paid ahead) or as an
    old balance typed by month (accounts.old_dues_months), or paid before the system in the Excel days
    (accounts.dues_prepaid_through, prepaid.py). Their statement must not charge the same month again. With `account_id`,
    only that homeowner is looked at."""
    one_line, one_account, params = (' AND l.account_id = ?', ' AND id = ?', (period, account_id)) if account_id else ('', '', (period,))
    charged = {row['account_id'] for row in c.all(
        f"SELECT l.account_id FROM ledger_entries l WHERE l.kind = 'dues' AND l.period = ?{one_line} "
        'AND (l.payment_id IS NOT NULL OR l.bill_id IS NULL) '
        'AND NOT EXISTS (SELECT 1 FROM ledger_entries r WHERE r.reverses_id = l.id)', params)}
    before_the_system = {row['id'] for row in c.all(
        f"SELECT id FROM accounts WHERE dues_prepaid_through <> '' AND dues_prepaid_through >= ?{one_account}", params)}
    return charged | before_the_system


@route('POST', '/cycle/bills/make', roles=EDIT_ROLES)
def make_drafts(req, c):
    period = req.period('period')
    account_id = req.form.get('account_id', '').strip()
    if not account_id and period < billing.current_period(c):
        # One homeowner's bill of an old month can be made again after it was cancelled; everybody's never is.
        return Redirect('/cycle/bills?' + urlencode({'period': period}), ('warn', f'No draft bill was made. {_old_month_words(c, period)}'))
    only_account = ' AND r.account_id = ?' if account_id else ''
    params = (period, account_id) if account_id else (period,)
    to_bill = c.all(
        'SELECT r.*, a.category, a.type_check, a.has_dues, a.name FROM readings r JOIN accounts a ON a.id = r.account_id '
        f"WHERE r.period = ?{only_account} AND {READ} AND a.status <> 'closed' AND {billing.HAS_WATER} AND NOT EXISTS "
        "(SELECT 1 FROM bills b WHERE b.account_id = r.account_id AND b.period = r.period AND b.status <> 'cancelled')",
        params)
    target = '/cycle/bills?' + urlencode({'period': period, **({'account': account_id} if account_id else {})})
    # Residential and commercial have different rates: no amount is worked out while the type is not certain.
    readings = [r for r in to_bill if not r['type_check']]
    held = len(to_bill) - len(readings)
    left_out = (f' {held:,} homeowner{"" if held == 1 else "s"} {"was" if held == 1 else "were"} left out because their type '
                'is not checked yet.') if held else ''
    if not readings and held:
        return Redirect(target, ('warn', 'No draft bill was made.' + left_out))
    if not readings:
        message = ('This homeowner has no reading for this month yet, or already has a bill.' if account_id
                   else 'Every homeowner with a reading already has a bill for this month.')
        return Redirect(target, ('info', message))
    plan = plan_for(c, period)
    settings = statements.office_settings(c)
    bulk = billing.period_bulk_rates(c, period)
    # Monthly dues are a separate billing with their own BIR invoice unless the office turns them back on.
    dues_months = 1 if settings['dues_on_water_bill'] else 0
    ledgers = statements.entries_by_account(c, 'SELECT account_id FROM readings WHERE period = ?', (period,))
    balances = {account_id: sum(e['amount_cents'] for e in entries) for account_id, entries in ledgers.items()}
    dues_credits = {account_id: ledger.fifo_open_charges(entries).credit_by_purpose.get('dues', 0)
                    for account_id, entries in ledgers.items()}
    meters = load_reading_context(c, [r['account_id'] for r in readings], period)['meters']
    due_on = statements.day_in(period, settings['due_day']).isoformat()
    now = db.now()
    paid_ahead = dues_paid_ahead(c, period) if dues_months else set()
    for reading in readings:
        meter = meters.get(reading['account_id'])
        is_without_dues = reading['account_id'] in paid_ahead or not reading['has_dues']
        values = bill_values({'category': reading['category']}, reading, plan, settings,
                             dues_months=0 if is_without_dues else dues_months, other_lines=[],
                             prior_cents=balances.get(reading['account_id'], 0), dues_credit_cents=dues_credits.get(reading['account_id'], 0),
                             meter_no=meter['meter_no'] if meter else '',
                             bulk=bulk, dues_paid_ahead=is_without_dues)
        bill_id = db.new_id()
        # statement_no is NOT NULL UNIQUE; the real number is given only when the bill is issued.
        c.insert('bills', {'id': bill_id, 'statement_no': f'DRAFT-{bill_id}', 'account_id': reading['account_id'],
                           'period': period, 'due_on': due_on, 'status': 'draft', 'created_by': req.user['id'],
                           'created_at': now, **values})
    audit.log(c, req.user, 'bill.make_drafts', 'period', period, None,
              {'count': len(readings), 'made_at': now, **({'for': readings[0]['name']} if account_id else {})})
    sync_drafts_alert(c, period)
    made = f'Made {len(readings)} draft bill{"s" if len(readings) != 1 else ""}.{left_out} Check the flagged ones, then issue.'
    return Redirect(target, ('warn' if held else 'success', made))


# --- bills: review and issue -------------------------------------------------------------------------------

def _old_month_words(c, period):
    month, current = statements.month_label(period), statements.month_label(billing.current_period(c))
    return (f'{month} is an old month: what was owed for it is already in the balances, so its bills are not made for everyone. '
            f'The billing month is {current}.')


@route('GET', '/cycle/bills', roles=READ_ROLES)
def bills_page(req):
    with db.connect() as c:
        period = req.query.get('period') or billing.current_period(c)
        if not billing.PERIOD_PATTERN.fullmatch(period):
            raise NotFound('That billing month is not valid.')
        account_id = req.query.get('account', '').strip()
        account = _load_account(c, account_id) if account_id else None
        only = ' AND b.account_id = ?' if account else ''
        params = (period, account_id) if account else (period,)
        unbilled = (f"(SELECT COUNT(*) FROM readings r JOIN accounts a ON a.id = r.account_id WHERE r.period = ? AND {READ} "
                    f"AND a.status <> 'closed' AND {billing.HAS_WATER} AND NOT EXISTS (SELECT 1 FROM bills b WHERE b.account_id = r.account_id "
                    "AND b.period = r.period AND b.status <> 'cancelled')" + (' AND r.account_id = ?' if account else ''))
        summary = c.one(
            f"SELECT {unbilled} AND a.type_check = '') AS to_make, {unbilled} AND a.type_check <> '') AS held, "
            f"(SELECT COUNT(*) FROM bills b WHERE b.period = ? AND b.status = 'draft'{only}) AS drafts, "
            f"(SELECT COUNT(*) FROM bills b WHERE b.period = ? AND b.status = 'issued'{only}) AS issued",
            params * 4)
        search = req.query.get('q', '').strip()[:80]
        phases = load_phases(c)
        phase_id = req.query.get('phase', 'all')
        status = req.list_filter('status', BILL_STATUS)
        phase_sql, phase_params = _phase_clause(phase_id, phases)
        search_sql, search_params = _search_and(search)
        search_sql, search_params = phase_sql + search_sql + BILL_STATUS[status][1], phase_params + search_params
        query = {'period': period, **({'account': account_id} if account else {}), **({'q': search} if search else {}),
                 **({'phase': phase_id} if phase_id != 'all' else {}), **({'status': status} if status != 'all' else {})}
        sort = ui.Sort.from_query(req.query, '/cycle/bills?' + urlencode(query), BILL_SORT_COLUMNS)
        total = c.scalar('SELECT COUNT(*) FROM bills b JOIN accounts a ON a.id = b.account_id LEFT JOIN readings r ON r.id = b.reading_id '
                         f"WHERE b.period = ? AND b.status <> 'cancelled'{only}{search_sql}", params + search_params)
        order_sql, order_params = sort.order(BILL_ORDER, BILL_DEFAULT_ORDER, 'a.account_no, b.id')
        pages = max(1, math.ceil(total / BILL_PAGE_SIZE))
        page = min(max(_int_or(req.query.get('page'), 1), 1), pages)
        bills = c.all(
            'SELECT b.id, b.account_id, b.status, b.statement_no, b.water_cents, b.dues_cents, b.other_cents, b.total_cents, '
            "b.prior_balance_cents, a.account_no, a.name, COALESCE(r.flag, '') AS flag "
            'FROM bills b JOIN accounts a ON a.id = b.account_id LEFT JOIN readings r ON r.id = b.reading_id '
            f"WHERE b.period = ? AND b.status <> 'cancelled'{only}{search_sql} "
            f'ORDER BY {order_sql} LIMIT ? OFFSET ?', params + search_params + order_params + (BILL_PAGE_SIZE, (page - 1) * BILL_PAGE_SIZE))
        priors = statement_priors(c, bills)
        scopes = {scope: c.scalar(f'SELECT COUNT(*) {_DRAFTS_FROM} AND b.period = ?{only}{search_sql}{extra}',
                                  params + search_params) for scope, extra in ISSUE_SCOPES.items() if scope != 'ticked'}
        unnamed = c.scalar("SELECT COUNT(*) FROM payments WHERE account_id = ? AND status = 'posted'", (cashier.NAME_LATER_ID,))
        misused = len({row.account_id for find in (september_dues.find, early_receipts.find) for row in find(c)}) if req.user['role'] == 'admin' else 0
        maynilad = billing.get_bulk_water(c, period)
        loss_notice = _system_loss_notice(c, maynilad, period, req.user) if summary['drafts'] else ''
        progress = None if account else phase_progress(c, period)
        old_month = _old_month_words(c, period) if period < billing.current_period(c) else ''
    month = statements.month_label(period)
    if not account:
        make_confirm = f'Make the draft bills of {month} for everyone with a reading? Nothing is charged until they are issued.'
    elif old_month:
        make_confirm = (f'{month} is an old month. A bill charges its water and monthly dues, also when no water was used. '
                        'Make it only if this month was never billed.')
    else:
        make_confirm = ''
    make_form = ui.form('/cycle/bills/make', req.user['csrf'], ui.raw(
        f'<input type="hidden" name="period" value="{ui.esc(period)}">'
        + (f'<input type="hidden" name="account_id" value="{ui.esc(account_id)}">' if account else '')) + ui.remarks(),
        ui.join(['Make draft bill for this homeowner' if account else 'Make draft bills for everyone with a reading',
                 ui.dot('Do this next')]),
        confirm=make_confirm)
    query.update(sort.params)
    chosen_phase = next((p for p in phases if p['id'] == phase_id), None)
    print_link = ui.button_link('/cycle/bills/print?' + urlencode({'period': period, **({'phase': phase_id} if chosen_phase else {})}),
                                f"Print issued statements of {chosen_phase['name']}" if chosen_phase else 'Print issued statements',
                                kind='secondary')
    waiting = summary['drafts'] if account or not chosen_phase else next(p['drafts'] for p in progress if p['id'] == phase_id)
    drafts_link = ui.button_link(_drafts_url(period, chosen_phase['id'] if chosen_phase else ''),
                                 f"See draft SOAs of {chosen_phase['name'] if chosen_phase else 'all phases'} ({waiting:,})",
                                 kind='secondary') if waiting and not account else ''
    lead = f"{statements.month_label(period)}" + (f" · {account['name']} ({account['account_no']})" if account else '')
    # Opened from a homeowner's "Make bill" button: lead back to that homeowner.
    crumbs = [('Homeowners', '/accounts'), (account['name'], f"/accounts/{account_id}"), 'Bills'] if account else [CYCLE_CRUMB, 'Bills']
    parts = [ui.heading('Bills', lead, actions=ui.join([drafts_link, print_link if summary['issued'] else '']), crumbs=crumbs),
             ui.figures([('Readings without a bill', f"{summary['to_make']:,}"), ('Drafts to check', f"{summary['drafts']:,}"),
                         ('Issued', f"{summary['issued']:,}")])]
    parts.append(account_routes.types_notice(summary['held'], req.user))
    if unnamed:
        # Office, 2026-12-10: "wala tayong masisingil na nagbayad na". Such a payment counts in its day's collections but is
        # on nobody's balance, so the homeowner who paid it is billed for it again.
        parts.append(ui.notice(f'{unnamed:,} payment{"" if unnamed == 1 else "s"} still {"has" if unnamed == 1 else "have"} no homeowner '
                               '(Name to follow). The homeowner who paid is still shown owing that money on the statement. '
                               'Choose the homeowners before issuing.', 'warn',
                               action=ui.button_link('/payments/to-settle', 'Choose the homeowners', kind='secondary')))
    if misused:
        parts.append(ui.notice(f'{misused:,} homeowner{" has a receipt" if misused == 1 else "s have receipts"} of November 1 to 20 that the system used for '
                               'the wrong month or balance. The next statement would be wrong. Check them before issuing.', 'warn',
                               action=ui.button_link('/accounts/november-receipts', 'Check them', kind='secondary')))
    parts.append(loss_notice)
    if progress and len(progress) > 1:
        parts.append(_phase_progress_section(progress, period, phase_id))
    can_make = summary['to_make'] and (account or not old_month)
    if can_make:
        parts.append(ui.section('Step 1 · Make draft bills', make_form))
    elif summary['to_make']:
        parts.append(ui.notice(old_month, 'info'))
    if not account:
        bill_filters = ui.join([ui.field('Billing month', 'period', type='month', value=period),
                                _status_select('Status', 'status', BILL_STATUS, status)])
        parts.append(_filter_form('/cycle/bills', phases, phase=phase_id, search=search, hidden=sort.params,
                                  extra=bill_filters, filtered=status != 'all'))
    parts.append(ui.section('Step 2 · Check and issue', _issue_form(req, bills, priors, period, sort, scopes, query) if bills else ui.empty(
        'No bill matches these filters.' if search or len(query) > 1 else 'No bills yet for this month. Enter readings, then make draft bills.'),
        lead='Flagged readings are listed first and are not ticked: open them before issuing.'))
    parts.append(ui.pagination(page, pages, '/cycle/bills?' + urlencode(query), total=total, noun='bill'))
    return req.page('Bills', ui.join(parts), active='cycle', dots={'cycle'} if can_make or summary['drafts'] else None,
                    live=('bills', 'readings', 'ledger_entries', 'accounts'))


def _system_loss_notice(c, maynilad, period, user):
    """Issuing is final, and a bill issued without its system loss (or with a loss worked out before a reading changed)
    keeps it. '' when the month charges no system loss, or when it is in and still agrees with the readings."""
    if not billing.charges_loss(maynilad):
        return ''
    # NOTE: phase_totals imports this module, so it is imported here, when the page is drawn.
    from . import phase_totals
    month = statements.month_label(period)
    use = phase_totals.month_use(c, period)
    worked = phase_totals.worked_out_loss(maynilad, use)
    if not billing.bulk_missing(maynilad):
        if worked is None or worked == phase_totals.saved_loss(maynilad):
            return ''
        why = (f'The system loss saved for {month} is not what the readings give now (a reading changed after it was worked out). '
               'An administrator opens the Maynilad bill and presses Save to work it out again.')
    elif worked is not None:
        why = (f'Every phase of {month} is read. An administrator opens the Maynilad bill and presses Save to work out the '
               'system loss.')
    elif worked is None and use.waiting and maynilad.get('maynilad_bill_cents') is not None and maynilad.get('maynilad_m3') is not None:
        why = (f'The system loss of {month} is worked out once every phase is read. Waiting for: {"; ".join(use.waiting)}.')
    else:
        why = f'The Maynilad figures of {month} are not complete. Still missing: {", ".join(billing.bulk_missing(maynilad))}.'
    stale = not billing.bulk_missing(maynilad)
    after = ('A bill issued before that keeps the old system loss.' if stale
             else 'These drafts have no system loss yet, and a bill issued now never gets it.')
    return ui.notice(f'{why} {after}', 'warn',
                     action=ui.button_link(f'/admin/maynilad?period={period}', 'Open the Maynilad bill', kind='secondary')
                     if user['role'] == 'admin' else '')


def phase_progress(c, period):
    """Where each water phase stands in the month's billing, so whoever does a phase can print its statements as soon
    as they are issued instead of waiting for the whole village. One grouped query per count, never one per phase."""
    def per_phase(sql, params=()):
        return {row['phase_id']: row['n'] for row in c.all(sql, params)}
    homeowners = per_phase(f'SELECT a.phase_id, COUNT(*) AS n FROM accounts a WHERE {billing.ON_WATER} GROUP BY a.phase_id')
    not_read = per_phase(
        f'SELECT a.phase_id, COUNT(*) AS n FROM accounts a WHERE {billing.ON_WATER} AND NOT EXISTS '
        f'(SELECT 1 FROM readings r WHERE r.account_id = a.id AND r.period = ? AND {READ}) GROUP BY a.phase_id', (period,))
    no_bill = per_phase(
        f"SELECT a.phase_id, COUNT(*) AS n FROM readings r JOIN accounts a ON a.id = r.account_id WHERE r.period = ? AND {READ} "
        f"AND a.status <> 'closed' AND {billing.HAS_WATER} AND NOT EXISTS (SELECT 1 FROM bills b WHERE b.account_id = r.account_id "
        "AND b.period = r.period AND b.status <> 'cancelled') GROUP BY a.phase_id", (period,))
    bills = {}
    for row in c.all("SELECT a.phase_id, b.status, COUNT(*) AS n FROM bills b JOIN accounts a ON a.id = b.account_id "
                     "WHERE b.period = ? AND b.status IN ('draft', 'issued') GROUP BY a.phase_id, b.status", (period,)):
        bills[(row['phase_id'], row['status'])] = row['n']
    rows = []
    for phase in load_phases(c):
        pid = phase['id']
        row = {'id': pid, 'name': phase['name'], 'not_read': not_read.get(pid, 0), 'no_bill': no_bill.get(pid, 0),
               'drafts': bills.get((pid, 'draft'), 0), 'issued': bills.get((pid, 'issued'), 0)}
        if homeowners.get(pid) or row['drafts'] or row['issued']:
            rows.append(row)
    return rows


def _drafts_url(period, phase_id=''):
    return '/cycle/bills/print?' + urlencode({'period': period, 'status': 'draft', **({'phase': phase_id} if phase_id else {})})


def _phase_progress_section(progress, period, chosen):
    rows = []
    for p in progress:
        done = p['issued'] and not (p['not_read'] or p['no_bill'] or p['drafts'])
        state = ui.pill('All issued', 'success') if done else ui.pill('Not done yet', 'neutral')
        show = ui.button_link('/cycle/bills?' + urlencode({'period': period, 'phase': p['id']}),
                              'Showing' if p['id'] == chosen else 'Show bills', kind='secondary')
        drafts = ui.button_link(_drafts_url(period, p['id']), 'See draft SOAs', kind='secondary') if p['drafts'] else ''
        printed = ui.button_link('/cycle/bills/print?' + urlencode({'period': period, 'phase': p['id']}),
                                 f"Print {p['issued']:,} issued", kind='primary' if done else 'secondary') if p['issued'] else ''
        rows.append([p['name'], f"{p['not_read']:,}", f"{p['no_bill']:,}", f"{p['drafts']:,}", f"{p['issued']:,}", state,
                     ui.raw(f'<span class="btn-row">{show}{drafts}{printed}</span>')])
    table = ui.table(['Phase', 'Not read yet', 'Read, no bill yet', 'Drafts to check', 'Issued', 'Status', ''], rows,
                     numeric_cols=(1, 2, 3, 4), keys=[p['id'] for p in progress], fixed_order=True)
    return ui.section('Each phase', ui.raw(f'<div class="wide">{table}</div>'),
                      lead='Check a phase’s draft SOAs before issuing: nothing is charged by looking. Print its statements once they are '
                           'issued. The other phases do not have to be finished first. At the top of the page that opens, choose the '
                           'order (by name, A to Z) and what to print (both copies, or the HOA copy only).')


def _issue_form(req, bills, priors, period, sort, scopes, query):
    e = ui.esc
    rows, has_draft = [], False
    for b in bills:
        if b['status'] == 'draft':
            has_draft = True
            checked = '' if b['flag'] else ' checked'
            tick = ui.raw(f'<input class="tick" type="checkbox" name="bill[]" value="{e(b["id"])}"{checked}'
                          f'{" data-flagged" if b["flag"] else ""} aria-label="Issue the bill for {e(b["name"])}">')
            state = ui.join([ui.pill('Draft', 'info'), ui.dot('Check this bill') if b['flag'] else ''])
        else:
            tick, state = '', ui.pill('Issued', 'success')
        flag = ui.pill(b['flag'].capitalize(), 'warn') if b['flag'] else ''
        prior = priors.get(b['id'], b['prior_balance_cents'])   # a draft shows today's balance; an issued bill its own
        rows.append([tick, ui.copyable(b['account_no']),
                     ui.copyable(b['name'], ui.raw(f'<a href="/cycle/bills/{e(b["id"])}">{e(b["name"])}</a>')), flag,
                     ui.money(b['water_cents']), ui.money(b['dues_cents'] + b['other_cents']), ui.money(prior),
                     ui.money(prior + b['total_cents']), state])
    table = ui.table(['Issue', 'Account', 'Name', 'Flag', 'Water', 'Dues & other', 'Previous balance', 'Amount due', 'Status'],
                     rows, numeric_cols=(4, 5, 6, 7), sort=sort, keys=[b['id'] for b in bills])
    if not has_draft:
        return table
    # Every page of the list is selected, not only the rows on screen; the count goes back with the form, so nothing is
    # issued that was not in the number the person agreed to.
    select_all = ui.raw(
        '<div class="form-actions js-only">'
        f'<button class="btn btn-secondary" type="button" data-select="all" data-count="{scopes["all"]}">Select all ({scopes["all"]:,})</button>'
        f'<button class="btn btn-secondary" type="button" data-select="not_flagged" data-count="{scopes["not_flagged"]}">'
        f'Select all not flagged ({scopes["not_flagged"]:,})</button>'
        '<button class="btn btn-secondary" type="button" data-select="page">Select this page only</button>'
        '<button class="btn btn-secondary" type="button" data-select="none">Unselect all</button></div>'
        '<p class="lead js-only" data-select-status role="status"></p>')
    hidden = {'period': period, 'scope': 'ticked', 'scope_count': '', 'account': query.get('account', ''), 'q': query.get('q', ''),
              'phase': query.get('phase', 'all'), 'status': query.get('status', 'all')}
    body = ui.join([ui.raw(''.join(f'<input type="hidden" name="{name}" value="{e(value)}">' for name, value in hidden.items())),
                    ui.remarks(), select_all,
                    ui.raw(f'<div class="grid-wrap">{table}</div>')])
    return ui.raw('<div class="wide">') + ui.form('/cycle/bills/issue', req.user['csrf'], body, 'Issue the selected drafts',
                                                  confirm='Issue the selected bills? Their charges go onto each homeowner’s account.') + ui.raw('</div>')


_DRAFTS_FROM = ("FROM bills b JOIN accounts a ON a.id = b.account_id LEFT JOIN readings r ON r.id = b.reading_id WHERE b.status = 'draft'")


def _drafts_of_scope(req, c, period, scope):
    """The ids of every draft of the list the form was drawn for (its filters, all pages). Refused when the list is no
    longer the size the person saw."""
    status = req.choice('status', BILL_STATUS, 'status')
    phase_sql, phase_params = _phase_clause(req.form.get('phase', 'all'), load_phases(c))
    search_sql, search_params = _search_and(req.form.get('q', '').strip()[:80])
    account_id = req.form.get('account', '').strip()
    only, only_params = (' AND b.account_id = ?', (account_id,)) if account_id else ('', ())
    ids = [row['id'] for row in c.all(
        f'SELECT b.id {_DRAFTS_FROM} AND b.period = ?{only}{phase_sql}{search_sql}{BILL_STATUS[status][1]}{ISSUE_SCOPES[scope]} '
        'ORDER BY a.account_no, b.id', (period,) + only_params + phase_params + search_params)]
    if str(len(ids)) != req.form.get('scope_count', ''):
        raise UserError(f'The list changed meanwhile: {len(ids):,} drafts would be issued now. Open Bills again, look at the list, then issue.')
    return ids


@route('POST', '/cycle/bills/issue', roles=EDIT_ROLES)
def issue_bills(req, c):
    period = req.period('period')
    scope = req.form.get('scope', 'ticked')
    if scope not in ISSUE_SCOPES:
        raise UserError('Choose which bills to issue again.')
    ids = req.form_lists.get('bill[]', []) if scope == 'ticked' else _drafts_of_scope(req, c, period, scope)
    # Whoever issues one phase stays on that phase's list, ready to print it.
    phase_id = req.form.get('phase', 'all')
    is_one_phase = phase_id in {p['id'] for p in load_phases(c)}
    back = '/cycle/bills?' + urlencode({'period': period, **({'phase': phase_id} if is_one_phase else {})})
    if not ids:
        return Redirect(back, ('info', 'No bills were selected, so nothing was issued.'))
    if scope == 'ticked' and len(ids) > MAX_BILLS_PER_ISSUE or len(set(ids)) != len(ids):
        raise UserError(f'Issue at most {MAX_BILLS_PER_ISSUE} bills at a time.')
    marks = ', '.join('?' for _ in ids)
    drafts = c.all(f"SELECT * FROM bills WHERE id IN ({marks}) AND period = ? AND status = 'draft'", tuple(ids) + (period,))
    found = len(drafts)
    to_check = {row['id'] for row in c.all(
        f"SELECT id FROM accounts WHERE type_check <> '' AND id IN (SELECT account_id FROM bills WHERE id IN ({marks}))", tuple(ids))}
    unchecked = {b['id'] for b in drafts if b['account_id'] in to_check}
    # Issuing is final and posts a draft's amounts as they are, so each one is worked out again first. One that comes out
    # different is not issued: somebody looks at the new amounts, then issues it.
    changed = refresh_drafts(c, ids=[b['id'] for b in drafts if b['id'] not in unchecked])
    drafts = [b for b in c.all(f"SELECT * FROM bills WHERE id IN ({marks}) AND period = ? AND status = 'draft'", tuple(ids) + (period,))
              if b['id'] not in unchecked | changed]
    today = db.today()
    settings = statements.office_settings(c)
    for bill in drafts:
        issue_one(c, req.user, bill, today, settings)
    sync_drafts_alert(c, period)
    skipped = len(ids) - found
    message = f'Issued {len(drafts)} bill{"s" if len(drafts) != 1 else ""}.'
    if skipped:
        message += f' {skipped} were already issued or cancelled and were left alone.'
    if unchecked:
        message += f' {len(unchecked)} not issued: the type of the homeowner is not checked yet.'
    if changed:
        message += (f' {len(changed)} not issued: the type, the reading, the rates or the dues paid changed after the draft was made, so the '
                    'amounts were worked out again. Check them, then issue.')
    if unchecked or changed:
        return Redirect(back, ('warn', message))
    return Redirect(back, ('success', message))


def statement_prior(c, bill):
    """The previous balance of this bill's statement if it were issued now."""
    return ledger.balance(c, bill['account_id']) + ledger.dues_not_on_statement(ledger.dues_credit(c, bill['account_id']), bill['dues_cents'])


def statement_priors(c, bills):
    """statement_prior of every draft in `bills` ({bill id: cents}), in one query for the whole page.

    A draft stores the previous balance of the day it was made, but issuing takes the balance of the day it is issued.
    The list showed the stored one, so a homeowner who paid after the draft was made still read as owing on the
    printed list (Lucille, 2026-12-18: 1F-0018 paid ₱2,880 and the list still said ₱2,880 previous)."""
    drafts = [bill for bill in bills if bill['status'] == 'draft']
    if not drafts:
        return {}
    account_ids = tuple({bill['account_id'] for bill in drafts})
    entries = defaultdict(list)
    for entry in c.all('SELECT account_id, id, kind, amount_cents, period, posted_on, created_at, memo, reverses_id, bill_id, applies_to, '
                       f"part, pays_id FROM ledger_entries WHERE account_id IN ({', '.join('?' for _ in account_ids)})", account_ids):
        entries[entry['account_id']].append(entry)
    balance = {account_id: sum(entry['amount_cents'] for entry in rows) for account_id, rows in entries.items()}
    credit = {account_id: ledger.fifo_open_charges(rows).credit_by_purpose.get('dues', 0) for account_id, rows in entries.items()}
    return {bill['id']: balance.get(bill['account_id'], 0)
            + ledger.dues_not_on_statement(credit.get(bill['account_id'], 0), bill['dues_cents']) for bill in drafts}


def issue_one(c, user, bill, today, settings):
    """draft -> issued; posts the charges only for the single winner of the transition."""
    prior = statement_prior(c, bill)
    statement_no = billing.next_statement_no(c, bill['period'])
    # A statement issued late must still give the homeowner the usual days to pay, never arrive overdue.
    grace = timedelta(days=max(1, int(settings['due_day']) - int(settings['issue_day'])))
    due_on = max(bill['due_on'], (date.fromisoformat(today) + grace).isoformat())
    if not c.transition('bills', bill['id'], 'status', 'draft', 'issued',
                        {'statement_no': statement_no, 'issued_on': today, 'prior_balance_cents': prior, 'due_on': due_on}):
        return False
    detail = json.loads(bill['detail'])
    post = dict(period=bill['period'], user=user, bill_id=bill['id'], posted_on=today)
    ledger.post(c, bill['account_id'], 'water', bill['water_cents'],
                memo=f"{detail['usage']} m³" + (' (average)' if detail.get('average') else ''), **post)
    if bill['dues_cents']:
        ledger.post(c, bill['account_id'], 'dues', bill['dues_cents'], memo=f"{detail['dues_months']} month(s)", **post)
    for line in detail['other_lines']:
        ledger.post(c, bill['account_id'], OTHER_KINDS[line['kind']][1], line['amount_cents'],
                    memo=statements.other_line_label(line), **post)
    loss = detail.get('system_loss')
    if loss:
        ledger.post(c, bill['account_id'], 'system_loss', loss['amount_cents'], memo=statements.system_loss_label(loss), **post)
    audit.log(c, user, 'bill.issue', 'bill', bill['id'], {'status': 'draft'},
              {'status': 'issued', 'statement_no': statement_no, 'total_cents': bill['total_cents'], 'prior_balance_cents': prior, 'due_on': due_on})
    return True


# --- bills: one bill ---------------------------------------------------------------------------------------

@route('GET', '/cycle/bills/{id}', roles=READ_ROLES)
def bill_page(req):
    with db.connect() as c:
        bill = load_bill(c, req.params['id'])
        live_prior = statement_prior(c, bill) if bill['status'] == 'draft' else bill['prior_balance_cents']
        settings = statements.office_settings(c)
        # Cancelling an issued bill is the administrator's, so only an administrator may average an issued one.
        can_average = bill['status'] == 'draft' or (bill['status'] == 'issued' and req.user['role'] == 'admin')
        suggestion = average_suggestion(c, bill) if can_average else ('', '')
        can_redo = bill['status'] == 'cancelled' and req.user['role'] in EDIT_ROLES and not c.scalar(
            "SELECT 1 FROM bills WHERE account_id = ? AND period = ? AND status <> 'cancelled'", (bill['account_id'], bill['period']))
    detail = json.loads(bill['detail'])
    is_draft = bill['status'] == 'draft'
    rows = [[line['label'], line['qty'] or '', ui.money(line['rate_cents']) if line['rate_cents'] is not None else 'flat',
             ui.money(line['amount_cents'])] for line in detail['lines']]
    rows.append([ui.raw('<strong>Water subtotal</strong>'), detail['usage'] + ' m³', '', ui.money(bill['water_cents'])])
    if detail['dues_months']:
        rows.append([f"Monthly dues ({detail['dues_months']} month(s) × {ui.money(detail['dues_rate_cents'])})", '', '', ui.money(bill['dues_cents'])])
    if detail.get('system_loss'):
        loss = detail['system_loss']
        rows.append(['System loss', loss['m3'], ui.money(loss['rate_cents']), ui.money(loss['amount_cents'])])
    for line in detail['other_lines']:
        rows.append([statements.other_line_label(line), '', '', ui.money(line['amount_cents'])])
    rows.append([ui.raw('<strong>Current charges</strong>'), '', '', ui.money(bill['total_cents'])])
    rows.append(['Previous balance from the account ledger' + (' (as of today)' if is_draft else ''), '', '', ui.money(live_prior)])
    rows.append([ui.raw('<strong>Total amount due</strong>'), '', '', ui.raw(f'<strong>{ui.money(live_prior + bill["total_cents"])}</strong>')])
    status_pill = {'draft': ui.pill('Draft', 'info'), 'issued': ui.pill('Issued', 'success'), 'cancelled': ui.pill('Cancelled', 'neutral')}[bill['status']]
    actions = ui.join([
        ui.button_link(f"/cycle/bills/{bill['id']}/statement", 'Print statement', kind='secondary'),
        ui.button_link(f"/cycle/bills/{bill['id']}/word", 'Download Word copy', kind='secondary'),
    ] if bill['status'] != 'cancelled' else [])
    if req.user['role'] == 'admin':
        actions += ui.button_link(f"/activity?record=bill:{bill['id']}", 'History', kind='secondary')
    parts = [
        ui.heading(f"Bill for {bill['name']}", f"Account {bill['account_no']} · {statements.month_label(bill['period'])}", actions=actions,
                   crumbs=[CYCLE_CRUMB, BILLS_CRUMB, bill['name']]),
        ui.facts([('Status', status_pill), ('Statement no.', bill['statement_no'] if not is_draft else 'Given when issued'),
                  ('Readings', f"{detail['previous']} → {detail['present']} ({detail['usage']} m³)"),
                  ('Flag', detail.get('flag') or '—'), ('Due date', statements.long_date(bill['due_on']))]),
        ui.section('How the amount adds up', ui.table(['Item', 'm³', 'Rate', 'Amount'], rows, numeric_cols=(1, 2, 3))),
    ]
    if detail.get('average'):
        parts.insert(1, ui.notice(f"Billed as an average of {detail['average']['m3']} m³ (meter not read): {detail['average']['basis']}", 'info'))
    elif detail.get('flag') and is_draft:
        parts.insert(1, ui.notice(f"This reading was flagged: {detail['flag']}. Check the meter reading before issuing.", 'warn'))
    if bill['status'] == 'cancelled':
        # The next two steps after cancelling a bill whose reading was typed wrong.
        redo = ui.join([
            ui.button_link(f"/accounts/{bill['account_id']}/readings", '1. Correct the reading', kind='secondary'),
            ui.button_link('/cycle/bills?' + urlencode({'period': bill['period'], 'account': bill['account_id']}), '2. Make the bill again',
                           kind='secondary')]) if can_redo else ''
        parts.insert(1, ui.notice(f"This bill was cancelled: {bill['cancel_reason']}", 'warn', action=redo))
    if can_average:
        parts.append(_average_section(req, bill, detail, suggestion))
    if is_draft:
        parts.append(_draft_tools(req, bill, detail, settings))
    elif bill['status'] == 'issued' and req.user['role'] == 'admin':
        parts.append(ui.section('Cancel this bill', ui.form(
            f"/cycle/bills/{bill['id']}/cancel", req.user['csrf'],
            ui.reason('Why is it being cancelled?', hint='Required. The charges are reversed on the account; the bill stays on record. '
                                                          'The activity log can make it a draft again.'),
            'Cancel bill', danger=True, confirm='Cancel this issued bill and reverse its charges?'),
            lead='For a meter that was read but typed wrong: cancel the bill here, correct the reading, then make the bill again.'))
    return req.page('Bill', ui.join(parts), active='cycle')


def average_suggestion(c, bill):
    """(m3, basis) worked out from the homeowner's own last readings before this bill's month; ('', '') when there are none.

    The office's Excel may have averaged more months, so the form says the typed number is what counts."""
    rows = c.all(
        f'SELECT r.period, r.previous, r.present, r.old_meter_used FROM readings r '
        f'WHERE r.account_id = ? AND r.period < ? AND {READ} AND r.flag NOT IN (?, ?) ORDER BY r.period DESC LIMIT ?',
        (bill['account_id'], bill['period'], AVERAGE_FLAG, PREVIOUS_ONLY_FLAG, AVERAGE_MONTHS))
    used = [(r['period'], billing.reading_usage(r)) for r in reversed(rows) if not billing.never_ran(r)]
    used = [(period, m3) for period, m3 in used if m3 >= 0]
    if not used:
        return '', ''
    total = sum(m3 for _, m3 in used)
    mean = total / len(used)
    billed = round_half_up(mean)

    def plain(value):
        return f'{value.normalize():f}'
    months = ', '.join(f'{statements.day_in(period, 1).strftime("%b").upper()} {plain(m3)}' for period, m3 in used)
    shown = f'{plain(mean)}' if mean == billed else f'{plain(mean)}, rounded {billed}'
    return str(billed), f'{months}: {plain(total)} / {len(used)} = {shown}'


def _average_section(req, bill, detail, suggestion):
    """Form that bills a meter that was not read as an average of earlier months."""
    average = detail.get('average')
    m3, basis = (average['m3'], average['basis']) if average else suggestion
    body = ui.join([
        ui.field('Average m³ to bill', 'average_m3', value=m3, attrs='inputmode="decimal"',
                 hint='The office’s Excel may have used more months; type the number the office billed.'),
        ui.field('How it was worked out', 'average_basis', value=basis, attrs=f'maxlength="{MAX_AVERAGE_BASIS}" autocomplete="off"',
                 hint='Printed on the statement, for example “SEP 18, OCT 13: 31 / 2 = 15.5, rounded 16”.'),
        ui.reason('Why is the average billed?')])
    issued = bill['status'] == 'issued'
    lead = ('The meter was not read, so the usage is billed as an average of earlier months. The reading of this month is set to the '
            'previous reading plus the average, so next month starts from it.')
    if issued:
        lead += ' The issued statement is cancelled and a new one with a new number is issued.'
    return ui.section('Bill by average (meter not read)', ui.form(
        f"/cycle/bills/{bill['id']}/average", req.user['csrf'], body, 'Bill this average',
        confirm='Cancel the issued statement and issue a new one with this average?' if issued else ''), lead=lead)


def _draft_tools(req, bill, detail, settings):
    bill_id = bill['id']
    charge_form = ui.form(f'/cycle/bills/{bill_id}/charges', req.user['csrf'], ui.join([
        ui.select('Kind of charge', 'kind', [(k, label) for k, (label, _) in OTHER_KINDS.items()]),
        ui.field('Note on the statement', 'memo', required=False, hint='For example “1 of 18” or “from OR 14413”.'),
        ui.field('Amount', 'amount', attrs='inputmode="decimal"', hint='For example 200 or 1,050.00'),
    ]), 'Add charge')
    version = bill['version']
    # Charges are removed by their place in the list, so the form carries the bill's version: if anyone changed
    # the list meanwhile, the remove is refused instead of taking off the wrong charge.
    remove_rows = [[statements.other_line_label(line), ui.money(line['amount_cents']), ui.form(
        f'/cycle/bills/{bill_id}/charges/remove', req.user['csrf'],
        ui.join([ui.raw(f'<input type="hidden" name="index" value="{index}">'), editing.version_fields(version, {}),
                 ui.reason('Why remove it?')]), 'Remove', danger=True,
        confirm=f'Remove “{statements.other_line_label(line)}” from this draft bill?')]
        for index, line in enumerate(detail['other_lines'])]
    dues_form = ui.form(f'/cycle/bills/{bill_id}/dues', req.user['csrf'], ui.join([ui.field(
        'Months of dues on this bill', 'months', type='number', value=detail['dues_months'],
        attrs=f'min="0" max="{MAX_DUES_MONTHS}" inputmode="numeric"', hint='Usually 1. Use 2 or more to catch up missed months.'),
        editing.version_fields(version, _dues_text(detail)), ui.reason('Why is it being changed?')]), 'Save dues months')
    discard = ui.form(f'/cycle/bills/{bill_id}/discard', req.user['csrf'], ui.reason('Why is it being discarded?'), 'Discard this draft', danger=True,
                      confirm='Discard this draft bill? You can make it again from the Bills page.')
    notes = statements.statement_notes(detail, settings)
    notes_form = ui.form(f'/cycle/bills/{bill_id}/notes', req.user['csrf'], ui.join([
        ui.checkbox('Print the penalty note', 'show_penalty', checked=notes['penalty']),
        ui.checkbox('Print the disconnection notice', 'show_disconnection', checked=notes['disconnection']),
        ui.field('Note for this homeowner', 'note', type='textarea', value=notes['note'], required=False,
                 hint=f'Printed on both copies of this statement. Up to {MAX_NOTE_LENGTH} characters.'),
        editing.version_fields(version, _notes_text(notes)),
    ]), 'Save statement notes')
    return ui.join([
        ui.section('Notes on the statement', notes_form),
        ui.section('Add another charge', charge_form, lead='System loss share, Maynilad debt contribution, reconnection fee, or anything else.'),
        ui.section('Other charges on this bill', ui.table(['Charge', 'Amount', ''], remove_rows, empty='None.', numeric_cols=(1,))),
        ui.section('Monthly dues', dues_form),
        ui.section('Discard', discard),
    ])


@route('POST', '/cycle/bills/{id}/charges', roles=EDIT_ROLES)
def add_charge(req, c):
    bill = load_bill(c, req.params['id'])
    kind = req.choice('kind', OTHER_KINDS, 'kind of charge')
    memo = req.text('memo', 'Note', limit=80, required=False)
    amount = req.pesos('amount')
    if amount <= 0:
        raise UserError('The amount must be more than zero.')
    before = json.loads(bill['detail'])['other_lines']
    lines = before + [{'kind': kind, 'label': OTHER_KINDS[kind][0], 'memo': memo, 'amount_cents': amount}]
    refresh_draft(c, bill['id'], plan_for(c, bill['period']), statements.office_settings(c), other_lines=lines)
    audit.log(c, req.user, 'bill.charges', 'bill', bill['id'], {'other_lines': before}, {'other_lines': lines})
    return Redirect(f"/cycle/bills/{bill['id']}", ('success', f'{OTHER_KINDS[kind][0]} of {ui.money(amount)} added.'))


BILL_LABELS = {'months': 'Months of dues', 'show_penalty': 'Print the penalty note',
               'show_disconnection': 'Print the disconnection notice', 'note': 'Note for this homeowner'}


def _dues_text(detail):
    return {'months': str(detail['dues_months'])}


def _notes_text(notes):
    return {'show_penalty': 'yes' if notes['penalty'] else '', 'show_disconnection': 'yes' if notes['disconnection'] else '',
            'note': notes['note'] or ''}


def _merge_bill_form(req, c, bill, saved_text):
    """Three-way merge for a draft bill form saved after someone else changed the bill; resolver on a real clash."""
    version = editing.posted_version(req)
    if version is None:
        raise UserError('This page is out of date. Open the bill again, then make your change.')
    if version == bill['version']:
        return [], ''
    conflicts, kept = editing.merge_form(req, saved_text, saved_text.keys(), {'months': int})
    who, when = editing.last_change(c, 'bill', bill['id'])
    if conflicts:
        raise ShowPage('Bill', editing.resolver_page(
            req, title=f"Bill for {bill['name']}: choose what to keep",
            crumbs=[CYCLE_CRUMB, BILLS_CRUMB, (bill['name'], f"/cycle/bills/{bill['id']}"), 'Choose what to keep'],
            action=req.path, labels=BILL_LABELS, conflicts=conflicts, saved_text=saved_text, version=bill['version'],
            who=who, when=when, cancel=f"/cycle/bills/{bill['id']}"), active='cycle')
    return kept, who


@route('POST', '/cycle/bills/{id}/charges/remove', roles=EDIT_ROLES, reason=True)
def remove_charge(req, c):
    bill = load_bill(c, req.params['id'])
    if editing.posted_version(req) != bill['version']:
        raise UserError('This bill changed on another computer since you opened it, so nothing was removed. '
                        'Check the list of charges again, then remove the one you meant.')
    lines = json.loads(bill['detail'])['other_lines']
    index = _int_or(req.form.get('index'), -1)
    if not 0 <= index < len(lines):
        raise UserError('That charge is no longer on this bill. Reload the page.')
    kept = lines[:index] + lines[index + 1:]
    refresh_draft(c, bill['id'], plan_for(c, bill['period']), statements.office_settings(c), other_lines=kept)
    audit.log(c, req.user, 'bill.charges', 'bill', bill['id'], {'other_lines': lines}, {'other_lines': kept})
    return Redirect(f"/cycle/bills/{bill['id']}", ('success', 'Charge removed.'))


@route('POST', '/cycle/bills/{id}/dues', roles=EDIT_ROLES, reason=True)
def set_dues_months(req, c):
    bill = load_bill(c, req.params['id'])
    kept, who = _merge_bill_form(req, c, bill, _dues_text(json.loads(bill['detail'])))
    months = _int_or(req.form.get('months'), -1)
    if not 0 <= months <= MAX_DUES_MONTHS:
        raise UserError(f'Months of dues must be a whole number from 0 to {MAX_DUES_MONTHS}.')
    if months and not c.scalar('SELECT has_dues FROM accounts WHERE id = ?', (bill['account_id'],)):
        raise UserError('This homeowner is set to water only, without monthly dues. Press “Charge monthly dues” on the homeowner’s page first.')
    refresh_draft(c, bill['id'], plan_for(c, bill['period']), statements.office_settings(c), dues_months=months)
    audit.log(c, req.user, 'bill.dues_months', 'bill', bill['id'], {'months': json.loads(bill['detail'])['dues_months']}, {'months': months})
    return Redirect(f"/cycle/bills/{bill['id']}", ('success', 'Dues updated.' + editing.kept_note(kept, BILL_LABELS, who)))


@route('POST', '/cycle/bills/{id}/notes', roles=EDIT_ROLES)
def set_statement_notes(req, c):
    bill = load_bill(c, req.params['id'])
    saved_notes = statements.statement_notes(json.loads(bill['detail']), statements.office_settings(c))
    kept, who = _merge_bill_form(req, c, bill, _notes_text(saved_notes))
    chosen = {
        'show_penalty': req.checkbox('show_penalty'),
        'show_disconnection': req.checkbox('show_disconnection'),
        'note': req.text('note', 'Note', limit=MAX_NOTE_LENGTH, required=False, multiline=True),
    }
    detail = json.loads(bill['detail'])
    before = {k: detail.get(k) for k in STATEMENT_NOTE_KEYS}
    detail.update(chosen)
    # Same values twice is the same result, so a double submit is harmless; only_if keeps issued bills frozen.
    if not c.update('bills', bill['id'], {'detail': json.dumps(detail, sort_keys=True)}, only_if={'status': 'draft'},
                    expected_version=bill['version']):
        raise UserError('This bill is no longer a draft, or it was changed at the same moment. Reload the page.')
    audit.log(c, req.user, 'bill.notes', 'bill', bill['id'], before, chosen)
    return Redirect(f"/cycle/bills/{bill['id']}", ('success', 'Statement notes saved.' + editing.kept_note(kept, BILL_LABELS, who)))


@route('POST', '/cycle/bills/{id}/discard', roles=EDIT_ROLES, reason=True)
def discard_draft(req, c):
    bill = load_bill(c, req.params['id'])
    if not discard_one(c, req.user, bill, req.text('reason', 'Reason', limit=ui.REASON_MAX)):
        raise UserError('Only a draft can be discarded. An issued bill must be cancelled by an administrator.')
    sync_drafts_alert(c, bill['period'])
    return Redirect('/cycle/bills?' + urlencode({'period': bill['period']}), ('success', f"Draft for {bill['name']} discarded."))


def discard_one(c, user, bill, reason, *, reverts_id=None):
    """Take one draft away; False when it is no longer a draft."""
    if not c.transition('bills', bill['id'], 'status', 'draft', 'cancelled', {'cancel_reason': f'Draft discarded: {reason}'}):
        return False
    audit.log(c, user, 'bill.discard', 'bill', bill['id'], {'status': 'draft'},
              {'status': 'cancelled', 'total_cents': bill['total_cents']}, reason=reason, reverts_id=reverts_id)
    return True


def remake_draft(c, user, cancelled_id, reason, *, reverts_id=None, average=None):
    """A cancelled or discarded bill stays cancelled on record; this makes the same bill again as a new draft, with the
    same dues months, other charges and statement notes. Returns the new draft's id."""
    old = load_bill(c, cancelled_id)
    if old['status'] != 'cancelled':
        raise UserError('This bill is not cancelled, so there is nothing to bring back.')
    if c.scalar("SELECT 1 FROM bills WHERE account_id = ? AND period = ? AND status <> 'cancelled'", (old['account_id'], old['period'])):
        raise UserError(f"{old['name']} already has another bill for {statements.month_label(old['period'])}.")
    reading = c.one(f'SELECT r.* FROM readings r WHERE r.account_id = ? AND r.period = ? AND {READ}', (old['account_id'], old['period']))
    if reading is None:
        raise UserError('The reading of this bill was taken back. Enter the reading again, then make the draft bill.')
    detail, settings = json.loads(old['detail']), statements.office_settings(c)
    account = c.one('SELECT id, category, type_check, has_dues, archived_status FROM accounts WHERE id = ?', (old['account_id'],))
    if account['archived_status']:
        raise UserError(f"{old['name']} is in the archive. Bring the homeowner back first.")
    if account['type_check']:
        raise UserError(f"The type of {old['name']} is not checked yet. Choose it in Homeowners > Check types, then make the draft bill.")
    # The dues may have been paid since the old bill was made.
    dues_months, is_paid_ahead = dues_now(detail, old['account_id'] in dues_paid_ahead(c, old['period'], old['account_id']), settings,
                                          account['has_dues'])
    values = bill_values(account, reading, plan_for(c, old['period']), settings,
                         dues_months=dues_months, dues_paid_ahead=is_paid_ahead,
                         other_lines=detail['other_lines'], prior_cents=ledger.balance(c, old['account_id']),
                         dues_credit_cents=ledger.dues_credit(c, old['account_id']),
                         meter_no=detail.get('meter_no', ''), bulk=billing.period_bulk_rates(c, old['period']),
                         average=average or carried_average(detail, reading))
    notes = {k: detail[k] for k in STATEMENT_NOTE_KEYS if k in detail}
    values['detail'] = json.dumps({**json.loads(values['detail']), **notes}, sort_keys=True)
    bill_id = db.new_id()
    c.insert('bills', {'id': bill_id, 'statement_no': f'DRAFT-{bill_id}', 'account_id': old['account_id'], 'period': old['period'],
                       'due_on': statements.day_in(old['period'], settings['due_day']).isoformat(), 'status': 'draft',
                       'created_by': user['id'], 'created_at': db.now(), **values})
    audit.log(c, user, 'bill.restore', 'bill', bill_id, {'status': 'cancelled'},
              {'status': 'draft', 'total_cents': values['total_cents'], 'restored_from': cancelled_id}, reason=reason, reverts_id=reverts_id)
    sync_drafts_alert(c, old['period'])
    return bill_id


# --- statements -------------------------------------------------------------------------------------------

@route('GET', '/cycle/bills/print', roles=PRINT_ROLES)
def print_statements(req):
    raw_ids = req.query.get('ids', '').strip()
    with db.connect() as c:
        if raw_ids:
            ids = [part for part in raw_ids.split(',') if part]
            if len(ids) > MAX_PRINT_IDS or not all(_is_uuid(i) for i in ids):
                raise NotFound('That list of bills is not valid.')
        part_note, title, order_form = '', 'Statements of account', ''
        status = req.list_filter('status', ('issued', 'draft'), default='issued')
        order = req.list_filter('order', SHEET_ORDERS, 'account')
        copies = req.list_filter('copies', STATEMENT_COPIES, 'both')
        if not raw_ids:
            # A whole month can exceed one printable page (Phase 1D alone is ~1,800 statements): print it in
            # numbered parts of MAX_PRINT_IDS, each telling the office which part it is and linking the next.
            period = req.query.get('period') or billing.current_period(c)
            if not billing.PERIOD_PATTERN.fullmatch(period):
                raise NotFound('That billing month is not valid.')
            phase_id = req.query.get('phase', 'all')
            ids, total, part, parts = print_part(c, period, phase_id, _int_or(req.query.get('part'), 1), status=status, order=order)
            order_form = _sheet_order_form('/cycle/bills/print', order, [('period', period), ('phase', phase_id), ('status', status)],
                                           label='Arrange the SOAs by',
                                           more=[ui.select('What to print', 'copies', list(STATEMENT_COPIES.items()), value=copies)])
            phase_name = next((p['name'] for p in load_phases(c) if p['id'] == phase_id), '')
            if status == 'draft':
                title = 'Draft statements of account'
            if phase_name:
                title += f' – {phase_name}'
            if parts > 1:
                first = (part - 1) * MAX_PRINT_IDS + 1
                part_note = ui.raw(f'<strong class="print-part">Part {part} of {parts}: statements {first:,} to {first + len(ids) - 1:,} '
                                   f'of {total:,}.</strong>')
                if part < parts:
                    query = urlencode({'period': period, 'phase': phase_id, 'order': order, 'copies': copies, 'part': part + 1,
                                       **({'status': status} if status == 'draft' else {})})
                    words = 'Open' if status == 'draft' else 'After printing, open'
                    part_note += ui.raw(f' <a class="btn btn-secondary" href="/cycle/bills/print?{ui.esc(query)}">{words} part {part + 1}</a>')
        # load_statements lists by account number; the pages follow the order chosen here.
        place = {bill_id: n for n, bill_id in enumerate(ids)}
        models = sorted(statements.load_statements(c, ids), key=lambda model: place[model['bill']['id']])
        settings = statements.office_settings(c)
    if status == 'draft':
        part_note = ui.raw('<strong class="print-part">Drafts to check, not yet issued: do not deliver.</strong> ') + part_note
    return _statement_document(title, models, settings,
                               [CYCLE_CRUMB, BILLS_CRUMB, 'Draft SOAs' if status == 'draft' else 'Print statements'], part_note, status, order_form,
                               office_only=copies == 'hoa')


@route('GET', '/cycle/bills/{id}/statement', roles=PRINT_ROLES)
def print_one_statement(req):
    with db.connect() as c:
        models = statements.load_statements(c, [req.params['id']])
        settings = statements.office_settings(c)
    if not models:
        raise NotFound('That bill was not found or was cancelled.')
    bill = models[0]['bill']
    crumbs = [CYCLE_CRUMB, BILLS_CRUMB, (bill['name'], f"/cycle/bills/{req.params['id']}"), 'Statement']
    return _statement_document(f"Statement – {bill['name']}", models, settings, crumbs)


@route('GET', '/cycle/bills/{id}/word', roles=PRINT_ROLES)
def word_statement(req):
    with db.connect() as c:
        models = statements.load_statements(c, [req.params['id']])
        settings = statements.office_settings(c)
    if not models:
        raise NotFound('That bill was not found or was cancelled.')
    data = statements.render_docx(models[0], settings)
    if data is None:
        raise HttpError(404, 'The Word template is not installed on this computer. Use “Print statement” instead.')
    bill = models[0]['bill']
    return Response.download(data, statements.DOCX_TYPE, f"statement-{bill['account_no']}-{bill['period']}.docx")


def print_part(c, period, phase_id, part, size=None, status='issued', order='account'):
    """Issued (or draft) bills of one month (and phase) for one printable part: (ids, total, part, parts). Every bill is on
    exactly one part, in the order chosen (SHEET_ORDERS)."""
    size = size or MAX_PRINT_IDS
    clause, params = _phase_clause(phase_id, load_phases(c))
    base_sql = ('FROM bills b JOIN accounts a ON a.id = b.account_id JOIN phases p ON p.id = a.phase_id '
                f'WHERE b.period = ? AND b.status = ?{clause}')
    params = (period, status) + params
    total = c.scalar(f'SELECT COUNT(*) {base_sql}', params)
    parts = max(1, math.ceil(total / size))
    part = min(max(part, 1), parts)
    order_sql, order_params = _statement_order_sql(order, areas.load_plans(c) if order == 'area' else {})
    ids = [row['id'] for row in c.all(f'SELECT b.id {base_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?',
                                      params + order_params + (size, (part - 1) * size))]
    return ids, total, part, parts


def _statement_document(title, models, settings, crumbs, part_note='', status='issued', order_form='', office_only=False):
    if office_only:
        sheets = math.ceil(len(models) / 2)
        layout = (f'the HOA copy only, two homeowners on each A4 sheet ({sheets:,} sheet{"s" if sheets != 1 else ""}), printed landscape. '
                  'For checking in the office.')
    else:
        layout = 'one A4 sheet each, printed landscape, with the member’s copy and the HOA copy side by side. Cut down the middle.'
    toolbar = ui.raw(f'<div class="doc-toolbar no-print">{ui.crumbs(crumbs)}<button class="btn btn-primary" type="button" data-print>Print</button>'
                     f'{part_note}<span class="muted">{len(models)} statement{"s" if len(models) != 1 else ""}: {layout}</span>{order_form}</div>')
    if not models:
        pages = ui.empty(f'There are no {status} statements for this choice.', ui.button_link('/cycle/bills', 'Back to bills'))
    elif office_only:
        pages = statements.render_office_sheets(models, settings)
    else:
        pages = ui.join(statements.render_statement(model, settings) for model in models)
    return Response(200, ui.document(title, toolbar + pages, stylesheet='print-landscape.css').encode('utf-8'))


# --- penalties ------------------------------------------------------------------------------------------------

def penalty_candidates(c, period, settings):
    """Accounts owing charges from `period` or earlier, not yet penalised for `period` (a penalty taken back from the
    activity log does not count). `round` is how many were taken back: part of the new penalty's once-only id.
    Base = open non-penalty charges (no compounding); amount = base × rate, rounded once."""
    rate = Decimal(str(settings['penalty_rate_percent']))
    posted, taken_back = Counter(), Counter()
    for row in c.all('SELECT l.account_id, r.id AS reversal_id FROM ledger_entries l LEFT JOIN ledger_entries r ON r.reverses_id = l.id '
                     "WHERE l.kind = 'penalty' AND l.period = ?", (period,)):
        (taken_back if row['reversal_id'] else posted)[row['account_id']] += 1
    # Only charges past their statement's due date are late. A bill issued after the penalty day (e.g. issued
    # Nov 1, due Nov 6) was being penalised at once. Charges without a bill (Excel opening balances) are already late.
    today = db.today()
    due_by_entry = {row['id']: row['due_on'] for row in c.all(
        'SELECT l.id, b.due_on FROM ledger_entries l JOIN bills b ON b.id = l.bill_id WHERE l.amount_cents > 0')}
    grouped = statements.entries_by_account(
        c, "SELECT DISTINCT account_id FROM ledger_entries WHERE amount_cents > 0 AND kind <> 'payment'")
    owing = {}
    for account_id, entries in grouped.items():
        if account_id in posted:
            continue
        base = sum(ch.open_cents for ch in ledger.fifo_open_charges(entries).open_charges
                   if ch.kind != 'penalty' and ch.period <= period and due_by_entry.get(ch.entry_id, '') < today)
        amount = round_half_up(Decimal(base) * rate / 100) if base > 0 else 0
        if amount > 0:
            owing[account_id] = (base, amount)
    if not owing:
        return []
    marks = ', '.join('?' for _ in owing)
    names = c.all(f'SELECT id, account_no, name FROM accounts WHERE id IN ({marks}) ORDER BY account_no', tuple(owing))
    return [{'account_id': a['id'], 'account_no': a['account_no'], 'name': a['name'],
             'base_cents': owing[a['id']][0], 'penalty_cents': owing[a['id']][1], 'round': taken_back[a['id']]} for a in names]


def _penalty_id(account_id, period, taken_back):
    """The same on every node, so one penalty per homeowner per month (and per time it was taken back) holds across offices."""
    return str(uuid.uuid5(PENALTY_NAMESPACE, f'{account_id}:{period}' + (f':{taken_back}' if taken_back else '')))


@route('GET', '/cycle/penalties', roles=READ_ROLES)
def penalties_page(req):
    with db.connect() as c:
        period = billing.current_period(c)
        settings = statements.office_settings(c)
        starts = statements.day_in(period, settings['penalty_day'])
        candidates = penalty_candidates(c, period, settings) if date.fromisoformat(db.today()) >= starts else []
    parts = [ui.heading('Late-payment penalties', f"{statements.month_label(period)} · {settings['penalty_rate_percent']}% "
                        f"on unpaid charges from {statements.long_date(starts.isoformat())}", crumbs=[CYCLE_CRUMB, 'Penalties'])]
    if not settings['policy_confirmed']:
        parts.append(ui.notice('The penalty rule has not been confirmed by the office yet. Confirm it with the office before adding penalties.', 'warn'))
    if date.fromisoformat(db.today()) < starts:
        parts.append(ui.empty(f'Penalties for this month can be added from {statements.long_date(starts.isoformat())}.'))
        return req.page('Penalties', ui.join(parts), active='cycle')
    rows = [[ui.copyable(r['account_no']), ui.copyable(r['name']), ui.money(r['base_cents']), ui.money(r['penalty_cents'])]
            for r in candidates]
    total = sum(r['penalty_cents'] for r in candidates)
    parts.append(ui.table(['Account', 'Name', 'Unpaid charges', 'Penalty'], rows,
                          empty='No overdue balances to penalise for this month.', numeric_cols=(2, 3)))
    if candidates:
        parts.append(ui.form('/cycle/penalties', req.user['csrf'], ui.raw(f'<input type="hidden" name="period" value="{ui.esc(period)}">') + ui.remarks(),
                             f'Add {len(candidates)} penalties ({ui.money(total)})',
                             confirm='Add these penalties to the homeowners’ accounts? Each account gets at most one penalty per month.'))
    return req.page('Penalties', ui.join(parts), active='cycle')


@route('POST', '/cycle/penalties', roles=EDIT_ROLES)
def post_penalties(req, c):
    period = billing.current_period(c)
    if req.form.get('period') != period:
        raise UserError('The billing month changed while this page was open. Reload it and check the list again.')
    settings = statements.office_settings(c)
    starts = statements.day_in(period, settings['penalty_day'])
    if date.fromisoformat(db.today()) < starts:
        raise UserError(f'Penalties for this month can only be added from {statements.long_date(starts.isoformat())}.')
    candidates = penalty_candidates(c, period, settings)
    today, started_at = db.today(), db.now()
    for row in candidates:
        ledger.post(c, row['account_id'], 'penalty', row['penalty_cents'], period=period, user=req.user, posted_on=today,
                    memo=f"{settings['penalty_rate_percent']}% of {ui.money(row['base_cents'])} unpaid",
                    entry_id=_penalty_id(row['account_id'], period, row['round']))
    total = sum(r['penalty_cents'] for r in candidates)
    audit.log(c, req.user, 'penalty.post', 'period', period, None, {'count': len(candidates), 'total_cents': total, 'started_at': started_at, 'finished_at': db.now()})
    if candidates:
        alerts.raise_alert(c, 'overdue', period, f'{len(candidates):,} homeowners have overdue balances for {statements.month_label(period)}.',
                           '/reports/aging', 'warn')
    return Redirect('/cycle/penalties', ('success', f'Added {len(candidates)} penalties totalling {ui.money(total)}.'))


# --- helpers ---------------------------------------------------------------------------------------------------

def _load_account(c, account_id):
    account = c.one('SELECT * FROM accounts WHERE id = ?', (account_id,)) if account_id else None
    if account is None:
        raise NotFound('That homeowner was not found.')
    if account['archived_status']:
        raise UserError('This homeowner is in the archive. Press “Bring back” on its page first.')
    return account


def load_bill(c, bill_id):
    bill = c.one('SELECT b.*, a.account_no, a.name FROM bills b JOIN accounts a ON a.id = b.account_id WHERE b.id = ?', (bill_id,))
    if bill is None:
        raise NotFound('That bill was not found.')
    return bill


def _is_uuid(text):
    try:
        return str(uuid.UUID(text)) == text
    except ValueError:
        return False


def _int_or(text, default):
    try:
        return int(text)
    except (TypeError, ValueError):
        return default
