"""The archive of homeowners: put one away, bring it back, delete it for good.

A deleted homeowner's rows stay in the database, hidden and worth nothing: the ledger is append-only and synced rows are never
removed, so its balance is reversed and its readings are taken back instead.
"""
import math
from urllib.parse import urlencode

from .. import UserError, alerts, audit, billing, db, editing, ledger, ui
from ..http import Redirect, route
from . import cycle
from .accounts import EDIT_ROLES, PAGE_SIZE, STATUS_OPTIONS, _link, _load_account, load_phases, phase_field, search_clause

ARCHIVE = '/accounts/archive'
CHANGED = 'Someone saved this homeowner at the same moment. Open it again to see their change.'


@route('GET', ARCHIVE, roles=EDIT_ROLES)
def archive_list(req):
    search = req.query.get('q', '').strip()[:80]
    where, params = search_clause(search)
    where += (' AND' if where else ' WHERE') + " a.archived_status <> '' AND a.is_hidden = 0"
    with db.connect() as c:
        phases = load_phases(c)
        phase_id = req.list_filter('phase', ('all',) + tuple(p['id'] for p in phases))
        if phase_id != 'all':
            where, params = where + ' AND a.phase_id = ?', params + (phase_id,)
        total = c.scalar(f'SELECT COUNT(*) FROM accounts a{where}', params)
        pages = max(1, math.ceil(total / PAGE_SIZE))
        page_text = req.query.get('page', '')
        page = min(max(int(page_text) if page_text.isascii() and page_text.isdigit() else 1, 1), pages)
        rows = c.all(
            'SELECT a.id, a.account_no, a.name, a.address, a.archived_status, p.code AS phase, '
            '(SELECT COALESCE(SUM(l.amount_cents), 0) FROM ledger_entries l WHERE l.account_id = a.id) AS balance_cents '
            f'FROM accounts a JOIN phases p ON p.id = a.phase_id{where} ORDER BY LOWER(a.name), a.id LIMIT ? OFFSET ?',
            params + (PAGE_SIZE, (page - 1) * PAGE_SIZE))
    query = {k: v for k, v in (('q', search), ('phase', phase_id)) if v and v != 'all'}
    labels = dict(STATUS_OPTIONS)
    body = ui.join([
        ui.heading('Archive', 'Homeowners taken out of the lists. Open one to bring it back or, as an administrator, to delete it.',
                   crumbs=[('Homeowners', '/accounts'), 'Archive']),
        ui.search_form(ARCHIVE, search, label='Find a homeowner', placeholder='Name, account, address',
                       extra=phase_field(phases, phase_id), filtered=bool(query)),
        ui.table(['Account no.', 'Name', 'Address', 'Phase', 'Status before', 'Balance'],
                 [[r['account_no'], _link(f"/accounts/{r['id']}", r['name']), r['address'], r['phase'], labels[r['archived_status']],
                   ui.money(r['balance_cents'])] for r in rows],
                 empty='No homeowners match that search.' if query else 'The archive is empty. Open a homeowner and press Archive homeowner.',
                 numeric_cols=(5,), keys=[r['id'] for r in rows]),
        ui.pagination(page, pages, ARCHIVE + '?' + urlencode(query), total=total, noun='homeowner'),
    ])
    return req.page('Archive', body, active='accounts', live=('accounts', 'ledger_entries'))


@route('POST', '/accounts/{id}/archive', roles=EDIT_ROLES, reason=True)
def archive_account(req, c):
    account = _load_account(c, req.params['id'])
    target = f"/accounts/{account['id']}"
    other = editing.holder_other_than(c, 'accounts', account['id'], req.user)
    if other:
        raise UserError(f"{other['user_name']} is editing this homeowner now. Try again when they are done.")
    if account['is_hidden']:
        raise UserError('This is the system’s own account. It cannot be archived.')
    if account['archived_status']:
        return Redirect(target, ('info', 'This homeowner is already in the archive.'))
    reason = req.text('reason', 'Reason', limit=ui.REASON_MAX)
    _change(c, req.user, account, {'status': 'closed', 'archived_status': account['status']})
    _discard_drafts(c, req.user, account, reason)
    _forget_waiting_receipts(c, account)
    audit.log(c, req.user, 'account.archive', 'account', account['id'], {'status': account['status']}, {'status': 'closed'}, reason=reason)
    _refresh_alerts(c)
    return Redirect(ARCHIVE, ('success', f"{account['name']} is in the archive."))


@route('POST', '/accounts/{id}/unarchive', roles=EDIT_ROLES, reason=True)
def unarchive_account(req, c):
    bring_back(c, req.user, req.params['id'], req.text('reason', 'Reason', limit=ui.REASON_MAX))
    return Redirect(f"/accounts/{req.params['id']}", ('success', 'The homeowner is back in the lists.'))


def bring_back(c, user, account_id, reason, *, reverts_id=None):
    account = _load_account(c, account_id)
    if not account['archived_status']:
        raise UserError('This homeowner is not in the archive.')
    _change(c, user, account, {'status': account['archived_status'], 'archived_status': ''})
    audit.log(c, user, 'account.unarchive', 'account', account['id'], {'status': 'closed'}, {'status': account['archived_status']},
              reason=reason, reverts_id=reverts_id)
    _refresh_alerts(c)


@route('POST', '/accounts/{id}/delete', roles=('admin',), reason=True)
def delete_account(req, c):
    account = _load_account(c, req.params['id'])
    if not account['archived_status']:
        raise UserError('Archive this homeowner first. Only a homeowner in the archive can be deleted.')
    reason = req.text('reason', 'Reason', limit=ui.REASON_MAX)
    if req.text('account_no', 'Account number', limit=20).strip() != account['account_no']:
        raise UserError(f"The account number typed is not {account['account_no']}. Nothing was deleted.")
    if c.scalar("SELECT 1 FROM payments WHERE account_id = ? AND status = 'posted'", (account['id'],)):
        raise UserError('This homeowner has a recorded receipt, so it cannot be deleted. Void the receipt first if it was a test; '
                        'a real one stays, and the homeowner stays in the archive.')
    if c.scalar("SELECT 1 FROM bills WHERE account_id = ? AND status = 'issued'", (account['id'],)):
        raise UserError('This homeowner has an issued bill, so it cannot be deleted. Cancel the bill first if it was a mistake; '
                        'otherwise the homeowner stays in the archive.')
    # The number is freed for a new homeowner; the first 16 characters of the id keep the old row's number unique.
    _change(c, req.user, account, {'is_hidden': 1, 'account_no': f"DEL-{account['id'].replace('-', '')[:16]}", 'type_check': ''})
    _discard_drafts(c, req.user, account, reason)
    _forget_waiting_receipts(c, account)
    balance = ledger.balance(c, account['id'])
    for entry in c.all("SELECT id FROM ledger_entries l WHERE account_id = ? AND kind <> 'reversal' "
                       'AND NOT EXISTS (SELECT 1 FROM ledger_entries r WHERE r.reverses_id = l.id)', (account['id'],)):
        ledger.reverse(c, entry['id'], f'Homeowner deleted: {reason}', req.user)
    readings = c.all(f'SELECT r.id, r.previous, r.period FROM readings r WHERE r.account_id = ? AND {billing.READ}', (account['id'],))
    for reading in readings:
        c.update('readings', reading['id'], {'present': reading['previous'], 'flag': billing.TAKEN_BACK})
        alerts.resolve_alert(c, 'reading_flag', f"{account['id']}:{reading['period']}", req.user)
    audit.log(c, req.user, 'account.delete', 'account', account['id'],
              {'account_no': account['account_no'], 'name': account['name'], 'address': account['address']},
              {'balance_cents': balance, 'readings': len(readings)}, reason=reason)
    _refresh_alerts(c)
    return Redirect(ARCHIVE, ('success', f"{account['name']} (account {account['account_no']}) was deleted."))


def _change(c, user, account, changes):
    """The conditional update is the once-only guard: whoever lost a race changes nothing."""
    if not c.update('accounts', account['id'], {**changes, 'updated_at': db.now(), 'updated_by': user['id']},
                    expected_version=account['version']):
        raise UserError(CHANGED)
    editing.release(c, 'accounts', account['id'], user)


def _discard_drafts(c, user, account, reason):
    for bill in c.all("SELECT * FROM bills WHERE account_id = ? AND status = 'draft'", (account['id'],)):
        cycle.discard_one(c, user, bill, reason)
        cycle.sync_drafts_alert(c, bill['period'])


def _forget_waiting_receipts(c, account):
    """Receipts of the cashier's workbook not recorded yet must be given another homeowner."""
    c.execute("UPDATE cashbook_rows SET account_id = NULL, is_picked = 0 WHERE account_id = ? AND payment_id = ''", (account['id'],))


def _refresh_alerts(c):
    alerts.sync_type_checks(c)
    cycle.sync_readings_alert(c, billing.current_period(c))
