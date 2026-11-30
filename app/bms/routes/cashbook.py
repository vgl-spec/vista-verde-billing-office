"""Excel receipts: load payments the cashier already wrote in the collection workbook, after a person checked them."""
import json
import math
from urllib.parse import urlencode

from .. import UserError, audit, cashier, db, ledger, receipts, statements, ui
from ..http import DATE_PATTERN, MAX_BODY_UPLOAD, NotFound, Redirect, Response, route
from ..importer import cashbook
from .accounts import search_clause
from .importer import workbook_problem
from .payments import CASHIER_CRUMB, CASHIER_ROLES, OFFERED_METHODS

HOME = '/payments/excel'
CRUMB = ('Excel receipts', HOME)
PAGE_SIZE = 50
SEARCH_RESULTS = 20
# The November balances brought in from the statements already count the payments up to November 21, 2026.
FIRST_DAY = '2026-11-23'
FUND_LABELS = {'water': 'Water', 'dues': 'Monthly dues', 'misc': 'Miscellaneous'}
_OPEN = f'NOT {cashbook.RECORDED_SQL} AND r.is_left_out = 0'
VIEWS = {
    'ready': ('Ready to record', cashbook.READY_SQL),
    'choose': ('Choose the homeowner', f"{_OPEN} AND r.problem = '' AND r.account_id IS NULL"),
    'by_hand': ('Type at the cashier', f"{_OPEN} AND r.problem <> ''"),
    'recorded': ('Recorded', cashbook.RECORDED_SQL),
    'left_out': ('Left out', f'NOT {cashbook.RECORDED_SQL} AND r.is_left_out = 1'),
}
ORDER = 'r.paid_on, r.receipt_type, LENGTH(r.receipt_no), r.receipt_no'


@route('GET', HOME, roles=CASHIER_ROLES)
def excel_receipts(req):
    return _page(req)


def _page(req, problem='', status=200):
    show = req.list_filter('show', VIEWS, default='ready')
    with db.connect() as c:
        counts = c.one('SELECT ' + ', '.join(f'COALESCE(SUM(CASE WHEN {where} THEN 1 ELSE 0 END), 0) AS {key}' for key, (_, where) in VIEWS.items())
                       + ', COUNT(*) AS n FROM cashbook_rows r')
        pages = max(1, math.ceil(counts[show] / PAGE_SIZE))
        page = min(max(_int(req.query.get('page')), 1), pages)
        rows = c.all(f'SELECT r.*, a.name, a.account_no, a.is_hidden FROM cashbook_rows r LEFT JOIN accounts a ON a.id = r.account_id '
                     f'WHERE {VIEWS[show][1]} ORDER BY {ORDER} LIMIT ? OFFSET ?', (PAGE_SIZE, (page - 1) * PAGE_SIZE))
    upload = ui.form(HOME, req.user['csrf'], ui.join([
        ui.field('Cashier’s collection workbook (.xlsx)', 'workbook', type='file', attrs='accept=".xlsx"',
                 hint='The month’s workbook with the sheets W1, M1, W2, M2 and so on.'),
        ui.field('Read the receipts from', 'from_date', type='date', value=FIRST_DAY,
                 hint='Payments before this day are already counted in the balances brought from the November statements.')]),
        'Upload and check', multipart=True)
    parts = [
        ui.notice(problem, 'danger') if problem else '',
        ui.heading('Excel receipts', 'Payments the office wrote in its Excel workbook, recorded here without typing them again.',
                   crumbs=[CASHIER_CRUMB, 'Excel receipts']),
        ui.notice('Uploading records nothing yet. Names left blank in Excel can be typed in Excel and the workbook uploaded again: '
                  'a receipt is never added twice.'),
        ui.section('Upload the workbook', upload)]
    if counts['n']:
        parts.append(ui.tabs([{'label': f'{label} ({counts[key]:,})', 'href': f'{HOME}?show={key}', 'current': key == show,
                               'dot': key in ('ready', 'choose', 'by_hand') and counts[key] > 0} for key, (label, _) in VIEWS.items()]))
        if show == 'ready' and counts['ready']:
            most = min(counts['ready'], cashbook.LOAD_LIMIT)
            parts.append(ui.form(f'{HOME}/load', req.user['csrf'], ui.remarks(), f'Record these {most:,} payments',
                                 confirm=f'Record {most:,} payments on the homeowners’ accounts? Check the names below first.'))
        if show == 'by_hand' and counts['by_hand']:
            parts.append(ui.notice('These cannot be recorded from Excel. Type each one at the cashier with its receipt number; it then '
                                   'leaves this list by itself.', 'warn'))
        parts += [_table(rows, show), ui.pagination(page, pages, f'{HOME}?show={show}', total=counts[show], noun='receipt')]
    return req.page('Excel receipts', ui.join(parts), active='payments', status=status)


def _table(rows, show):
    body = []
    for r in rows:
        who = 'Not a homeowner' if r['is_hidden'] else f"{r['name']} ({r['account_no']})" if r['name'] else ''
        remark = r['problem'] or r['note']
        label = f"{r['receipt_type']} {r['receipt_no']}"
        if show == 'recorded':
            cell = ui.raw(f'<a href="/payments?{ui.esc(urlencode({"q": r["receipt_no"], "from": r["paid_on"], "to": r["paid_on"]}))}">{ui.esc(label)}</a>')
        else:
            cell = ui.raw(f'<a href="{HOME}/{ui.esc(r["id"])}">{ui.esc(label)}</a>')
        body.append([statements.long_date(r['paid_on']), cell, r['payer_name'] or '(no name)', r['phase'], who, FUND_LABELS[r['fund']],
                     receipts.METHOD_LABELS[r['method']], ui.money(r['amount_cents']), remark])
    return ui.table(['Date', 'Receipt', 'Name in Excel', 'Phase', 'Homeowner', 'For', 'Paid by', 'Amount', 'Note'], body, numeric_cols=(7,),
                    empty='Nothing here.', fixed_order=True, keys=[r['id'] for r in rows])


@route('POST', HOME, roles=CASHIER_ROLES, raw=True, max_body=MAX_BODY_UPLOAD)
def upload(req):
    """Raw: reading the workbook takes a second or two and must not hold the write lock. Receipt numbers are the key,
    so a second press finds every receipt already there."""
    upload_file = req.files.get('workbook')
    if upload_file is None or not upload_file.data:
        return _page(req, 'Choose the Excel file first.', 400)
    problem = workbook_problem(upload_file)
    if problem:
        return _page(req, problem, 400)
    from_date = req.form.get('from_date', '')
    if not DATE_PATTERN.fullmatch(from_date):
        return _page(req, 'Choose the first day to read.', 400)
    try:
        rows, without_amount = cashbook.parse(upload_file.data, from_date)
        with db.transaction() as c:
            counts = cashbook.stage(c, rows, upload_file.filename or '', req.user)
    except UserError as error:
        return _page(req, str(error), 400)
    except db.IntegrityError:
        return Response.redirect(HOME, ('info', 'The workbook was being uploaded twice at the same moment. Check the list below.'))
    return Response.redirect(HOME, ('success', f"{len(rows):,} receipts read: {counts['new']:,} new, {counts['updated']:,} read again, "
                                               f"{counts['recorded']:,} already recorded. {without_amount:,} cancelled or without an amount."))


@route('POST', f'{HOME}/load', roles=CASHIER_ROLES)
def load(req, c):
    recorded, held = cashbook.load_ready(c, req.user)
    if not recorded and not held:
        return Redirect(HOME, ('info', 'There is nothing left to record.'))
    more = f' {held:,} could not be recorded yet: the reason is in the Note column.' if held else ''
    return Redirect(HOME, ('warn' if held else 'success', f'{recorded:,} payments recorded.{more}'))


@route('GET', f'{HOME}/{{id}}', roles=CASHIER_ROLES)
def receipt_page(req):
    search = req.query.get('q', '').strip()[:80]
    with db.connect() as c:
        row = _load(c, req.params['id'])
        account = c.one('SELECT id, name, account_no, is_hidden FROM accounts WHERE id = ?', (row['account_id'],)) if row['account_id'] else None
        is_recorded = _is_recorded(c, row)
        results = _search(c, search) if search else _suggestions(c, row)
    labels = {**ledger.WATER_PARTS, **ledger.MISC_KINDS}
    split = ', '.join(f'{labels.get(part, part)} {ui.money(cents)}' for part, cents in json.loads(row['amounts']).items())
    label = f"{row['receipt_type']} {row['receipt_no']}"
    facts = [('Date paid', statements.long_date(row['paid_on'])), ('Name in Excel', row['payer_name'] or '(no name)'), ('Phase in Excel', row['phase'] or '(blank)'),
             ('For', f"{FUND_LABELS[row['fund']]}: {split}"), ('Amount', ui.money(row['amount_cents'])),
             ('Paid by', receipts.METHOD_LABELS[row['method']]), ('Particulars', row['particulars'] or '(blank)'), ('Where in Excel', row['source'])]
    if account:
        facts.append(('Homeowner', account['name'] if account['is_hidden'] else f"{account['name']} ({account['account_no']})"))
    parts = [ui.heading(f'Receipt {label}', crumbs=[CASHIER_CRUMB, CRUMB, label]), ui.facts(facts)]
    if is_recorded:
        parts.append(ui.notice('This receipt is recorded. To correct it, open it in Payments.', 'success'))
        return req.page(f'Receipt {label}', ui.join(parts), active='payments')
    if row['problem']:
        parts.append(ui.notice(f"{row['problem']} Type it at the cashier with its receipt number.", 'warn',
                               action=ui.button_link('/payments/cashier', 'Open the cashier')))
    elif not row['is_left_out']:
        parts += [ui.notice(row['note'], 'warn') if row['note'] else '', _choose_section(req, row, search, results)]
    parts.append(_leave_out_section(req, row))
    return req.page(f'Receipt {label}', ui.join(parts), active='payments')


def _choose_section(req, row, search, results):
    action = f"{HOME}/{row['id']}"
    find = ui.join([
        ui.raw(f'<form class="form cashier-search" method="get" action="{ui.esc(action)}">'),
        ui.field('Find the homeowner: name, account number or address', 'q', type='search', value=search, attrs='autofocus autocomplete="off"'),
        ui.raw('<div class="form-actions"><button class="btn btn-secondary" type="submit">Find</button></div></form>')])
    methods = ui.select('How was it paid?', 'method', list(OFFERED_METHODS.items()), value=row['method'])
    parts = [find]
    if results:
        choices = [(a['id'], f"{a['name']} · {a['account_no']} · {a['address']} · {ui.money(a['balance_cents'])}") for a in results]
        fields = ui.join([ui.select('Homeowner', 'account_id', [('', 'Choose ...')] + choices), methods])
        parts.append(ui.form(action, req.user['csrf'], ui.join([_hidden('action', 'pick'), fields]), 'This is the homeowner'))
    else:
        parts.append(ui.notice('Nobody matches that search. Check the spelling.' if search else 'No homeowner fits by name or amount. Search above.'))
    if row['fund'] == 'misc':
        fields = ui.join([_hidden('action', 'walkin'), ui.field('Name of the payer', 'payer_name', value=row['payer_name'],
                                                                attrs=f'maxlength="{cashier.MAX_PAYER_NAME}" autocomplete="off"'), methods])
        parts.append(ui.form(action, req.user['csrf'], fields, 'The payer is not a homeowner'))
    return ui.section('Whose payment is it?', ui.join(parts),
                      lead='Look at the office copy of the receipt. The list shows homeowners with a similar name, or who owe exactly this amount.')


def _leave_out_section(req, row):
    left_out = row['is_left_out']
    return ui.section('Bring it back' if left_out else 'Leave it out', ui.form(
        f"{HOME}/{row['id']}", req.user['csrf'], ui.join([_hidden('action', 'bring_back' if left_out else 'leave_out'), ui.remarks()]),
        'Bring this receipt back' if left_out else 'Leave this receipt out'),
        lead='' if left_out else 'For a receipt that should not be recorded here. It can be brought back.')


@route('POST', f'{HOME}/{{id}}', roles=CASHIER_ROLES)
def change_receipt(req, c):
    row = _load(c, req.params['id'])
    action = req.choice('action', ('pick', 'walkin', 'leave_out', 'bring_back'), 'action')
    if _is_recorded(c, row):
        return Redirect(f"{HOME}/{row['id']}", ('info', 'This receipt is already recorded.'))
    if action in ('leave_out', 'bring_back'):
        if c.update('cashbook_rows', row['id'], {'is_left_out': int(action == 'leave_out')},
                    only_if={'is_left_out': int(action == 'bring_back'), 'payment_id': ''}):
            audit.log(c, req.user, f'cashbook.{action}', 'cashbook', row['id'])
        return Redirect(HOME, ('success', 'Left out.' if action == 'leave_out' else 'Brought back.'))
    if row['problem']:
        raise UserError('This receipt cannot be recorded from Excel. Type it at the cashier.')
    changes = {'method': req.choice('method', OFFERED_METHODS, 'payment method'), 'note': '', 'is_picked': 1}
    if action == 'walkin':
        if row['fund'] != 'misc':
            raise UserError('A payer who is not a homeowner can only make a miscellaneous payment.')
        changes['payer_name'] = req.text('payer_name', 'Name of the payer', limit=cashier.MAX_PAYER_NAME)
        account = cashier.walk_in_account(c, req.user)
    else:
        account = c.one('SELECT id, name, account_no FROM accounts WHERE id = ? AND is_hidden = 0', (req.form.get('account_id', ''),))
        if account is None:
            raise UserError('Choose the homeowner from the list.')
    if c.update('cashbook_rows', row['id'], {**changes, 'account_id': account['id']}, only_if={'payment_id': ''}):
        audit.log(c, req.user, 'cashbook.pick', 'cashbook', row['id'], {'account_id': row['account_id']},
                  {'account_id': account['id'], 'method': changes['method']})
    # Straight on to the next receipt that needs a homeowner: there can be hundreds of them.
    following = c.one(f"SELECT r.id FROM cashbook_rows r WHERE {VIEWS['choose'][1]} ORDER BY {ORDER} LIMIT 1")
    target = f"{HOME}/{following['id']}" if following else HOME
    return Redirect(target, ('success', f"{row['receipt_type']} {row['receipt_no']}: {account['name']}."
                                        + (' Next receipt below.' if following else '')))


# --- helpers ---------------------------------------------------------------------------------------------

_BALANCE_SQL = ('SELECT a.id, a.account_no, a.name, a.address, COALESCE((SELECT SUM(l.amount_cents) FROM ledger_entries l '
                'WHERE l.account_id = a.id), 0) AS balance_cents FROM accounts a')


def _search(c, search):
    where, params = search_clause(search)
    return c.all(f'{_BALANCE_SQL}{where} AND a.is_hidden = 0 ORDER BY a.name, a.account_no LIMIT ?', params + (SEARCH_RESULTS,))


def _suggestions(c, row):
    """Homeowners sharing the first word of the name; with no name on a water receipt, those whose bill is this amount."""
    words = row['payer_name'].replace(',', ' ').split()
    if words:
        return _search(c, words[0])
    if row['fund'] != 'water':
        return []
    current = json.loads(row['amounts']).get('current', 0)
    return c.all(f"{_BALANCE_SQL} JOIN bills b ON b.account_id = a.id WHERE b.period = ? AND b.status = 'issued' "
                 'AND b.total_cents - b.dues_cents = ? AND a.is_hidden = 0 ORDER BY a.name, a.account_no LIMIT ?',
                 (cashier.statement_period(c), current, SEARCH_RESULTS)) if current else []


def _load(c, row_id):
    row = c.one('SELECT * FROM cashbook_rows WHERE id = ?', (row_id,))
    if row is None:
        raise NotFound('That receipt was not found.')
    return row


def _is_recorded(c, row):
    return bool(row['payment_id'] or cashier.find_receipt(c, row['receipt_type'], row['receipt_no']))


def _hidden(name, value):
    return ui.raw(f'<input type="hidden" name="{ui.esc(name)}" value="{ui.esc(value)}">')


def _int(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return 1
