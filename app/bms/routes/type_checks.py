"""Check types: homeowners whose type (residential or commercial) is not certain. No water bill is made for one of
them until somebody confirms the type here or on Edit details."""
import math
import re
from urllib.parse import urlencode

from .. import UserError, alerts, audit, billing, db, ui
from ..http import Redirect, route
from .accounts import CATEGORY_OPTIONS, EDIT_ROLES, LISTED, STATUS_OPTIONS, load_phases, phase_field, search_clause
from .cycle import refresh_drafts

PAGE_SIZE = 40
CHOICES = (('', 'Not checked yet'),) + CATEGORY_OPTIONS
# The list the form came from: its own parameters only, so a form can never send anyone to another site.
LIST_QUERY = re.compile(r'[A-Za-z0-9=&_.+%-]{0,400}')


@route('GET', '/type-checks', roles=EDIT_ROLES)
def type_checks_page(req):
    search = req.query.get('q', '').strip()[:80]
    where, params = search_clause(search)
    where = (where + ' AND' if where else ' WHERE') + f" a.type_check <> '' AND {LISTED}"
    with db.connect() as c:
        phases = load_phases(c)
        phase_id = req.list_filter('phase', ('all',) + tuple(p['id'] for p in phases))
        waiting = {row['phase_id']: row['n'] for row in c.all(
            "SELECT phase_id, COUNT(*) AS n FROM accounts WHERE type_check <> '' AND archived_status = '' GROUP BY phase_id")}
        active = c.scalar("SELECT COUNT(*) FROM accounts WHERE type_check <> '' AND status = 'active'")
        if phase_id != 'all':
            where, params = where + ' AND a.phase_id = ?', params + (phase_id,)
        total = c.scalar(f'SELECT COUNT(*) FROM accounts a{where}', params)
        pages = max(1, math.ceil(total / PAGE_SIZE))
        page_text = req.query.get('page', '')
        page = min(max(int(page_text) if page_text.isascii() and page_text.isdigit() else 1, 1), pages)
        rows = c.all(f'SELECT a.id, a.account_no, a.name, a.address, a.status, a.type_check FROM accounts a{where} '
                     "ORDER BY CASE WHEN a.status = 'active' THEN 0 ELSE 1 END, a.account_no, a.id LIMIT ? OFFSET ?", params + (PAGE_SIZE, (page - 1) * PAGE_SIZE))
    query = {k: v for k, v in (('q', search), ('phase', phase_id)) if v and v != 'all'}
    parts = [
        ui.heading('Check types', f'{active:,} of them are active homeowners and come first; the rest are disconnected or closed and can wait.'
                   if waiting else '', crumbs=[('Homeowners', '/accounts'), 'Check types']),
        ui.notice('No water bill is made for these homeowners until their type is chosen here, because residential and '
                  'commercial have different rates. Choose only the ones you have verified.', 'warn') if waiting else '',
        ui.search_form('/type-checks', search, label='Find a homeowner', placeholder='Name, account, address',
                       extra=phase_field(phases, phase_id, waiting), filtered=bool(query)),
    ]
    if rows:
        statuses = dict(STATUS_OPTIONS)
        table = ui.table(
            ['Account no.', 'Name', 'Address', 'Status', 'Why it needs checking', 'Type'],
            [[ui.copyable(r['account_no']), ui.raw(f'<a href="/accounts/{ui.esc(r["id"])}">{ui.esc(r["name"])}</a>'), r['address'],
              statuses[r['status']], r['type_check'],
              ui.select(f"Type of {r['name']}", f"type_{r['id']}", CHOICES, required=False, compact=True)] for r in rows],
            keys=[r['id'] for r in rows])
        back = ui.esc(urlencode({**query, 'page': page}))
        parts.append(ui.join([ui.raw('<div class="wide">'), ui.form('/type-checks', req.user['csrf'], ui.join([
            table, ui.raw(f'<input type="hidden" name="back" value="{back}">'), ui.remarks()]), 'Save the chosen types',
            confirm='Save the chosen types? Their water bills use the rates of these types.'), ui.raw('</div>')]))
        parts.append(ui.pagination(page, pages, '/type-checks?' + urlencode(query), total=total, noun='homeowner'))
    else:
        parts.append(ui.empty('No homeowner matches these filters.' if query else 'Every homeowner has a confirmed type.'))
    return req.page('Check types', ui.join(parts), active='accounts', live=False)


@route('POST', '/type-checks', roles=EDIT_ROLES)
def save_types(req, c):
    chosen = {name[len('type_'):]: value for name, value in req.form.items() if name.startswith('type_') and value}
    if len(chosen) > PAGE_SIZE or not set(chosen.values()) <= set(billing.CATEGORIES):
        raise UserError('Choose residential or commercial from the list.')
    back = req.form.get('back', '')
    target = '/type-checks?' + back if back and LIST_QUERY.fullmatch(back) else '/type-checks'
    if not chosen:
        return Redirect(target, ('info', 'No type was chosen, so nothing was saved.'))
    marks = ', '.join('?' for _ in chosen)
    saved = 0
    for account in c.all(f"SELECT id, category, type_check FROM accounts WHERE id IN ({marks}) AND type_check <> ''", tuple(chosen)):
        before = {'category': account['category'], 'type_check': account['type_check']}
        after = {'category': chosen[account['id']], 'type_check': ''}
        # Conditional: the second of two people saving the same homeowner matches nothing and changes nothing.
        if c.update('accounts', account['id'], {**after, 'updated_at': db.now(), 'updated_by': req.user['id']},
                    only_if={'type_check': account['type_check']}):
            refresh_drafts(c, account_id=account['id'])
            audit.log(c, req.user, 'account.type_check', 'account', account['id'], before, after)
            saved += 1
    alerts.sync_type_checks(c)
    message = f'Saved the type of {saved} homeowner{"" if saved == 1 else "s"}.'
    if saved < len(chosen):
        return Redirect(target, ('warn', f'{message} {len(chosen) - saved} had already been checked by someone else and were left alone.'))
    return Redirect(target, ('success', message))
