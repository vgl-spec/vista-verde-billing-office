"""Excel receipts: load payments the cashier already wrote in the collection workbook, after a person checked them."""
import json
import math
from urllib.parse import urlencode

from .. import UserError, audit, cashier, db, ledger, receipts, statements, ui
from ..http import DATE_PATTERN, MAX_BODY_UPLOAD, NotFound, Redirect, Response, route
from ..importer import cashbook, likely
from .importer import workbook_problem
from .payments import CASHIER_CRUMB, CASHIER_ROLES, OFFERED_METHODS, hidden, find_homeowners, owing_exactly

HOME = '/payments/excel'
CRUMB = ('Excel receipts', HOME)
LIKELY = f'{HOME}/likely'
LIKELY_TITLE = 'Likely homeowners'
PAGE_SIZE = 50
# The balances brought in from the November statements count the payments up to November 20, 2026. Checked on the records:
# homeowners who paid their October bill up to the 20th owe no October here; those who paid it on the 21st still do.
FIRST_DAY = cashier.BALANCES_FROM
FUND_LABELS = {'water': 'Water', 'dues': 'Monthly dues', 'misc': 'Miscellaneous'}
_OPEN = f'NOT {cashbook.RECORDED_SQL} AND r.is_left_out = 0'
VIEWS = {
    'ready': ('Ready to record', cashbook.READY_SQL),
    'choose': ('No homeowner yet', cashbook.UNNAMED_SQL),
    'same': ('Maybe recorded already', f"{_OPEN} AND r.problem = '' AND {cashbook.TWIN_SQL}"),
    'by_hand': ('Type at the cashier', f"{_OPEN} AND r.problem <> ''"),
    'named': ('Name now known', cashbook.NAMED_SQL),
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
        waiting = c.scalar(f'SELECT 1 FROM cashbook_rows r WHERE {cashbook.WAITING_SQL} LIMIT 1')
    upload = ui.form(HOME, req.user['csrf'], ui.join([
        ui.field('Cashier’s collection workbook (.xlsx)', 'workbook', type='file', attrs='accept=".xlsx"',
                 hint='The month’s workbook with the sheets W1, M1, W2, M2 and so on.'),
        ui.field('Read the receipts from', 'from_date', type='date', value=FIRST_DAY,
                 hint='Payments before this day are already counted in the balances brought from the November statements.')]),
        'Upload and check', multipart=True)
    parts = [
        ui.notice(problem, 'danger') if problem else '',
        ui.heading('Excel receipts', 'Payments the office wrote in its Excel workbook, recorded here without typing them again.',
                   actions=ui.button_link('/payments/excel/compare', 'Compare with Excel', kind='secondary') if counts['n'] else '',
                   crumbs=[CASHIER_CRUMB, 'Excel receipts']),
        ui.notice('Uploading records nothing yet. Names left blank in Excel can be typed in Excel and the workbook uploaded again: '
                  'a receipt is never added twice.'),
        ui.section('Upload the workbook', upload)]
    if counts['n']:
        parts.append(ui.tabs([{'label': f'{label} ({counts[key]:,})', 'href': f'{HOME}?show={key}', 'current': key == show,
                               'dot': key in ('ready', 'choose', 'same', 'by_hand', 'named') and counts[key] > 0} for key, (label, _) in VIEWS.items()]))
        if show == 'ready' and counts['ready']:
            most = min(counts['ready'], cashbook.LOAD_LIMIT)
            parts.append(ui.form(f'{HOME}/load', req.user['csrf'], ui.remarks(), f'Record these {most:,} payments',
                                 confirm=f'Record {most:,} payments on the homeowners’ accounts? Check the names below first.'))
        if show in ('choose', 'named') and waiting:
            parts.append(ui.notice('Many names are only written differently in Excel. The system can look for them by the name and the amount; '
                                   'you check each one.', action=ui.button_link(LIKELY, 'Find the likely homeowners')))
        if show == 'choose' and counts['choose']:
            most = min(counts['choose'], cashbook.LOAD_LIMIT)
            parts += [ui.notice('These can be recorded now under Name to follow, so each day’s collections are complete. Choose their homeowners '
                                'afterwards, one by one on Cashier > To settle, or type the names in Excel and upload the workbook again.'),
                      ui.form(f'{HOME}/load-unnamed', req.user['csrf'], ui.remarks(), f'Record these {most:,} under Name to follow',
                              confirm=f'Record {most:,} payments without a homeowner? They count in the collections of their days and wait on '
                                      'Cashier > To settle.')]
        if show == 'named' and counts['named']:
            most = min(counts['named'], cashbook.LOAD_LIMIT)
            parts.append(ui.form(f'{HOME}/name', req.user['csrf'], ui.remarks(), f'Give these {most:,} payments to their homeowners',
                                 confirm=f'Give {most:,} recorded payments to the homeowners below? Check the names first.'))
        if show == 'same' and counts['same']:
            parts.append(ui.notice('These may be payments already typed at the cashier: the same number on another kind of paper, or the same '
                                   'homeowner, day and amount under another number. Open each one and say whether it is the same receipt.', 'warn'))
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
    more = f' {held:,} not recorded yet: see the Note column, and the tab Maybe recorded already.' if held else ''
    return Redirect(HOME, ('warn' if held else 'success', f'{recorded:,} payments recorded.{more}'))


@route('POST', f'{HOME}/load-unnamed', roles=CASHIER_ROLES)
def load_unnamed(req, c):
    recorded, held = cashbook.load_unnamed(c, req.user)
    if not recorded and not held:
        return Redirect(f'{HOME}?show=choose', ('info', 'There is nothing left to record.'))
    more = f' {held:,} could not be recorded: the reason is in the Note column.' if held else ''
    return Redirect(f'{HOME}?show=choose', ('warn' if held else 'success', f'{recorded:,} payments recorded under Name to follow.{more}'))


@route('POST', f'{HOME}/name', roles=CASHIER_ROLES)
def name_recorded(req, c):
    named = cashbook.name_recorded(c, req.user)
    return Redirect(f'{HOME}?show=named', ('success', f'{named:,} payments given to their homeowners.') if named
                    else ('info', 'There is nothing left to name.'))


@route('GET', LIKELY, roles=CASHIER_ROLES)
def likely_homeowners(req):
    with db.connect() as c:
        found = likely.suggestions(c)
    shown = found[:cashbook.LOAD_LIMIT]
    sure = sum(suggestion.is_sure for suggestion in shown)
    heading = ui.heading(LIKELY_TITLE, 'Receipts whose name is written differently in Excel, with the homeowner they fit by name and amount.',
                         crumbs=[CASHIER_CRUMB, CRUMB, LIKELY_TITLE])
    if not shown:
        return req.page(LIKELY_TITLE, ui.join([heading, ui.notice('No more receipts fit a homeowner by themselves. Choose the rest one by one.',
                                                                  action=ui.button_link(f'{HOME}?show=choose', 'Back to No homeowner yet'))]),
                        active='payments')
    table = ui.table(['Correct', 'Date', 'Receipt', 'Name in Excel', 'Homeowner in the system', 'For', 'Amount'],
                     [_likely_row(suggestion) for suggestion in shown], numeric_cols=(6,), keys=[suggestion.row['id'] for suggestion in shown])
    body = ui.join([
        heading,
        ui.notice(f'Compare the two names on each line. {sure:,} very close ones are ticked; tick or untick as you see fit. '
                  'Saving only names the homeowner: the payments are recorded on the next page.', 'warn'),
        ui.raw('<div class="wide">'),
        ui.form(LIKELY, req.user['csrf'], ui.join([ui.raw('<div class="dense-table">'), table, ui.raw('</div>'), ui.remarks()]),
                'Save the ticked homeowners', confirm='Save the ticked homeowners? Check that both names on each line are the same person.'),
        ui.raw('</div>')])
    return req.page(LIKELY_TITLE, body, active='payments', live=False)   # a live update would undo the ticks


def _likely_row(suggestion):
    row, account = suggestion.row, suggestion.account
    label = f"{row['receipt_type']} {row['receipt_no']}"
    tick = (f'<input class="tick" type="checkbox" name="pick[]" value="{ui.esc(row["id"])}:{ui.esc(account["id"])}"'
            f'{" checked" if suggestion.is_sure else ""} aria-label="{ui.esc(label)} is of {ui.esc(account["name"])}">')
    return [ui.raw(tick), statements.long_date(row['paid_on']), ui.raw(f'<a href="{HOME}/{ui.esc(row["id"])}">{ui.esc(label)}</a>'),
            _two_lines(row['payer_name'], f"Phase {row['phase']}" if row['phase'] else ''),
            _two_lines(account['name'], f"{account['account_no']}, {account['address']}"), FUND_LABELS[row['fund']], ui.money(row['amount_cents'])]


def _two_lines(first, second):
    return ui.raw(f'{ui.esc(first)}<span class="trace-step">{ui.esc(second)}</span>')


@route('POST', LIKELY, roles=CASHIER_ROLES)
def save_likely(req, c):
    picks = req.form_lists.get('pick[]', [])
    if not picks:
        return Redirect(LIKELY, ('info', 'No line was ticked.'))
    if len(picks) > cashbook.LOAD_LIMIT:
        raise UserError(f'At most {cashbook.LOAD_LIMIT:,} receipts can be saved at once.')
    saved = sum(cashbook.name_row(c, req.user, *pick.partition(':')[::2]) for pick in picks)
    waiting = c.scalar(f"SELECT 1 FROM cashbook_rows r WHERE {VIEWS['ready'][1]} LIMIT 1")
    return Redirect(HOME if waiting else f'{HOME}?show=named',
                    ('success', f'{saved:,} homeowners saved. Now record the payments below.') if saved
                    else ('info', 'Those receipts already have a homeowner.'))


@route('GET', f'{HOME}/{{id}}', roles=CASHIER_ROLES)
def receipt_page(req):
    search = req.query.get('q', '').strip()[:80]
    with db.connect() as c:
        row = _load(c, req.params['id'])
        account = c.one('SELECT id, name, account_no, is_hidden FROM accounts WHERE id = ?', (row['account_id'],)) if row['account_id'] else None
        is_recorded = _is_recorded(c, row)
        is_unnamed = bool(row['payment_id'] and c.scalar("SELECT 1 FROM payments WHERE id = ? AND account_id = ? AND status = 'posted'",
                                                        (row['payment_id'], cashier.NAME_LATER_ID)))
        results = find_homeowners(c, search) if search else _suggestions(c, row)
        twin = c.one("SELECT p.*, COALESCE(NULLIF(p.payer_name, ''), a.name) AS name FROM payments p JOIN accounts a ON a.id = p.account_id "
                     'WHERE p.id = ?', (row['twin_id'],)) if row['twin_id'] and not row['is_not_twin'] else None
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
        unnamed = is_unnamed and ui.button_link(f"/payments/to-settle/{row['payment_id']}", 'Choose the homeowner')
        parts.append(ui.notice('This receipt is recorded under Name to follow.' if unnamed else
                               'This receipt is recorded. To correct it, open it in Payments.', 'warn' if unnamed else 'success', action=unnamed or ''))
        return req.page(f'Receipt {label}', ui.join(parts), active='payments')
    if row['problem']:
        parts.append(ui.notice(f"{row['problem']} Type it at the cashier with its receipt number.", 'warn',
                               action=ui.button_link('/payments/cashier', 'Open the cashier')))
    elif twin and not row['is_left_out']:
        parts.append(_twin_section(req, row, twin))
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
        parts.append(ui.form(action, req.user['csrf'], ui.join([hidden('action', 'pick'), fields]), 'This is the homeowner'))
    else:
        parts.append(ui.notice('Nobody matches that search. Check the spelling.' if search else 'No homeowner fits by name or amount. Search above.'))
    if row['fund'] == 'misc':
        fields = ui.join([hidden('action', 'walkin'), ui.field('Name of the payer', 'payer_name', value=row['payer_name'],
                                                                attrs=f'maxlength="{cashier.MAX_PAYER_NAME}" autocomplete="off"'), methods])
        parts.append(ui.form(action, req.user['csrf'], fields, 'The payer is not a homeowner'))
    return ui.section('Whose payment is it?', ui.join(parts),
                      lead='Look at the office copy of the receipt. The list shows homeowners with a similar name, or who owe exactly this amount.')


def _twin_section(req, row, twin):
    action = f"{HOME}/{row['id']}"
    return ui.section('Is it the same receipt?', ui.join([
        ui.notice(f"{receipts.receipt_label(twin)} is already recorded for {twin['name']}: {statements.long_date(twin['paid_on'])}, "
                  f"{str(ui.money(twin['amount_cents']))}. In Excel it is {row['receipt_type']} {row['receipt_no']}, {statements.long_date(row['paid_on'])}, "
                  f"{str(ui.money(row['amount_cents']))}.", 'warn', action=ui.button_link(f"/payments/{twin['id']}", 'Open it', kind='secondary')),
        ui.form(action, req.user['csrf'], ui.join([hidden('action', 'same'), ui.remarks()]), 'Same receipt, do not record it again'),
        ui.form(action, req.user['csrf'], ui.join([hidden('action', 'not_same'), ui.remarks()]), 'Another receipt, record it too')]))


def _leave_out_section(req, row):
    left_out = row['is_left_out']
    return ui.section('Bring it back' if left_out else 'Leave it out', ui.form(
        f"{HOME}/{row['id']}", req.user['csrf'], ui.join([hidden('action', 'bring_back' if left_out else 'leave_out'), ui.remarks()]),
        'Bring this receipt back' if left_out else 'Leave this receipt out'),
        lead='' if left_out else 'For a receipt that should not be recorded here. It can be brought back.')


@route('POST', f'{HOME}/{{id}}', roles=CASHIER_ROLES)
def change_receipt(req, c):
    row = _load(c, req.params['id'])
    action = req.choice('action', ('pick', 'walkin', 'leave_out', 'bring_back', 'same', 'not_same'), 'action')
    if _is_recorded(c, row):
        return Redirect(f"{HOME}/{row['id']}", ('info', 'This receipt is already recorded.'))
    if action in ('leave_out', 'bring_back'):
        if c.update('cashbook_rows', row['id'], {'is_left_out': int(action == 'leave_out')},
                    only_if={'is_left_out': int(action == 'bring_back'), 'payment_id': ''}):
            audit.log(c, req.user, f'cashbook.{action}', 'cashbook', row['id'])
        return Redirect(HOME, ('success', 'Left out.' if action == 'leave_out' else 'Brought back.'))
    if action in ('same', 'not_same'):
        changes = {'payment_id': row['twin_id']} if action == 'same' else {'is_not_twin': 1}
        # Conditional: only while it is still open and the question still stands.
        if row['twin_id'] and c.update('cashbook_rows', row['id'], changes, only_if={'payment_id': '', 'is_not_twin': 0}):
            audit.log(c, req.user, f'cashbook.{action}', 'cashbook', row['id'], None, {'payment_id': row['twin_id']})
        return Redirect(f'{HOME}?show=same', ('success', 'Not recorded again: it is the payment already there.' if action == 'same'
                                              else 'It can be recorded as a payment of its own.'))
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

def _suggestions(c, row):
    """Homeowners sharing the first word of the name; with no name on a water receipt, those whose bill is this amount."""
    words = row['payer_name'].replace(',', ' ').split()
    if words:
        return find_homeowners(c, words[0])
    return owing_exactly(c, json.loads(row['amounts']).get('current', 0)) if row['fund'] == 'water' else []


def _load(c, row_id):
    row = c.one('SELECT * FROM cashbook_rows WHERE id = ?', (row_id,))
    if row is None:
        raise NotFound('That receipt was not found.')
    return row


def _is_recorded(c, row):
    return bool(row['payment_id'] or cashier.find_receipt(c, row['receipt_type'], row['receipt_no'])
                or c.scalar(f'SELECT 1 FROM cashbook_rows r WHERE r.id = ? AND {cashbook.PARTS_SQL}', (row['id'],)))


def _int(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return 1
