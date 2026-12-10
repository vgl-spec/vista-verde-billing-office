"""To settle: what the window took without stopping the payer, and the office still has to put right. Payments without a
homeowner, money kept for a bill not issued yet, and the notes the cashier left."""
import math
from urllib.parse import urlencode

from .. import UserError, cashier, db, ledger, receipts, statements, ui
from ..http import NotFound, Redirect, Response, route
from .payments import CASHIER_CRUMB, CASHIER_ROLES, find_homeowners, hidden, load_payment, owing_exactly

HOME = '/payments/to-settle'
CRUMB = ('To settle', HOME)
PAGE_SIZE = 50
VIEWS = {'names': 'Name to follow', 'kept': 'Paid before the bill', 'notes': 'Notes'}
_UNNAMED_SQL = "FROM payments p WHERE p.account_id = ? AND p.status = 'posted'"
_UNNAMED = (cashier.NAME_LATER_ID,)
_UNNAMED_ORDER = 'ORDER BY p.paid_on, p.receipt_type, LENGTH(p.receipt_no), p.receipt_no, p.id'
# Money kept for a month whose bill is still not issued (a partial index holds exactly these lines).
_KEPT_SQL = ("FROM ledger_entries l JOIN payments p ON p.id = l.payment_id AND p.account_id = l.account_id AND p.status = 'posted' "
             'JOIN accounts a ON a.id = l.account_id '
             "WHERE l.kind = 'payment' AND l.period IS NOT NULL AND l.pays_id IS NULL AND NOT EXISTS (SELECT 1 FROM bills b "
             "WHERE b.account_id = l.account_id AND b.period = l.period AND b.status = 'issued')")
_NOTE_SQL = "FROM cashier_notes n WHERE n.status = 'open'"


@route('GET', HOME, roles=CASHIER_ROLES)
def to_settle(req):
    show = req.list_filter('show', VIEWS, default='names')
    with db.connect() as c:
        counts = {'names': c.scalar(f'SELECT COUNT(*) {_UNNAMED_SQL}', _UNNAMED), 'kept': c.scalar(f'SELECT COUNT(DISTINCT p.id) {_KEPT_SQL}'),
                  'notes': c.scalar(f'SELECT COUNT(*) {_NOTE_SQL}')}
        pages = max(1, math.ceil(counts[show] / PAGE_SIZE))
        page = min(max(_int(req.query.get('page')), 1), pages)
        limit = (PAGE_SIZE, (page - 1) * PAGE_SIZE)
        table = {'names': _names_table, 'kept': _kept_table, 'notes': _notes_table}[show](req, c, limit)
    leads = {'names': 'These payments count in the collections of their days. Choose the homeowner of each, so it is taken off the balance.',
             'kept': 'Nothing has to be done here except issuing the bill. The money is kept for that month and pays the bill the moment it is issued.',
             'notes': 'Left by the cashier or by the system. Put it right, then mark it done.'}
    body = ui.join([
        ui.heading('To settle', 'Nobody is sent away at the window. What has to be put right afterwards is here.',
                   crumbs=[CASHIER_CRUMB, 'To settle'], actions=ui.button_link('/type-checks', 'Check types', kind='secondary')
                   if req.user['role'] in ('admin', 'staff') else ''),
        ui.tabs([{'label': f'{label} ({counts[key]:,})', 'href': f'{HOME}?show={key}', 'current': key == show,
                  'dot': key != 'kept' and counts[key] > 0} for key, label in VIEWS.items()]),
        ui.raw(f'<p class="lead">{ui.esc(leads[show])}</p>'), table,
        ui.pagination(page, pages, f'{HOME}?show={show}', total=counts[show], noun='note' if show == 'notes' else 'payment')])
    return req.page('To settle', body, active='payments')


def _names_table(req, c, limit):
    rows = c.all(f'SELECT p.id, p.receipt_type, p.receipt_no, p.paid_on, p.payer_name, p.method, p.amount_cents {_UNNAMED_SQL} '
                 f'{_UNNAMED_ORDER} LIMIT ? OFFSET ?', (*_UNNAMED, *limit))
    marks = _notes_of(c, [r['id'] for r in rows])
    return ui.table(['Date', 'Receipt', 'Name typed', 'Other marks', 'Paid by', 'Amount', ''],
                    [[statements.long_date(r['paid_on']), receipts.receipt_label(r), r['payer_name'] or '(no name)', marks.get(r['id'], ''),
                      receipts.METHOD_LABELS[r['method']], ui.money(r['amount_cents']),
                      ui.button_link(f"{HOME}/{r['id']}", 'Choose the homeowner', kind='secondary')] for r in rows],
                    empty='Every payment has its homeowner.', numeric_cols=(5,), fixed_order=True, keys=[r['id'] for r in rows])


def _notes_of(c, payment_ids):
    if not payment_ids:
        return {}
    marks = ', '.join('?' for _ in payment_ids)
    found = {}
    for note in c.all(f"SELECT payment_id, words FROM cashier_notes WHERE status = 'open' AND payment_id IN ({marks}) ORDER BY created_at",
                      tuple(payment_ids)):
        found[note['payment_id']] = '; '.join(filter(None, [found.get(note['payment_id']), note['words']]))
    return found


def _kept_table(req, c, limit):
    rows = c.all('SELECT p.id, p.receipt_type, p.receipt_no, p.paid_on, l.period, a.id AS account_id, a.account_no, a.name, a.type_check, '
                 f'-SUM(l.amount_cents) AS cents {_KEPT_SQL} GROUP BY p.id, p.receipt_type, p.receipt_no, p.paid_on, l.period, a.id, a.account_no, '
                 'a.name, a.type_check ORDER BY p.paid_on, p.receipt_no, p.id LIMIT ? OFFSET ?', limit)
    return ui.table(['Date', 'Receipt', 'Homeowner', 'Kept for', 'Amount', 'What is missing'],
                    [[statements.long_date(r['paid_on']), ui.raw(f'<a href="/payments/{ui.esc(r["id"])}">{ui.esc(receipts.receipt_label(r))}</a>'),
                      f"{r['name']} ({r['account_no']})", statements.month_label(r['period']), ui.money(r['cents']),
                      f"Type: {r['type_check']}" if r['type_check'] else 'The bill is not issued yet'] for r in rows],
                    empty='No payment waits for a bill.', numeric_cols=(4,), fixed_order=True, keys=[r['id'] for r in rows])


def _notes_table(req, c, limit):
    rows = c.all("SELECT n.id, n.words, n.created_at, n.payment_id, n.account_id, COALESCE(u.display_name, '') AS by_name, p.receipt_type, "
                 f"p.receipt_no, a.name, a.account_no {_NOTE_SQL.replace('FROM cashier_notes n', 'FROM cashier_notes n LEFT JOIN users u ON u.id = n.created_by LEFT JOIN payments p ON p.id = n.payment_id LEFT JOIN accounts a ON a.id = n.account_id')} "
                 'ORDER BY n.created_at, n.id LIMIT ? OFFSET ?', limit)
    return ui.table(['Left', 'By', 'About', 'Note', ''],
                    [[db.office_minute(r['created_at']), r['by_name'], _about(r), r['words'],
                      ui.form(f"{HOME}/notes/{r['id']}/done", req.user['csrf'], ui.remarks(), 'Mark as done',
                              confirm='Mark this note as done? It leaves the list for everyone.')] for r in rows],
                    empty='No notes are waiting.', fixed_order=True, keys=[r['id'] for r in rows])


def _about(note):
    if note['payment_id']:
        return ui.raw(f'<a href="/payments/{ui.esc(note["payment_id"])}">{ui.esc(receipts.receipt_label(note))}</a>')
    if note['account_id']:
        return ui.raw(f'<a href="/accounts/{ui.esc(note["account_id"])}">{ui.esc(note["name"])} ({ui.esc(note["account_no"])})</a>')
    return ''


# --- naming a payment ----------------------------------------------------------------------------------------

@route('GET', f'{HOME}/{{id}}', roles=CASHIER_ROLES)
def name_page(req):
    search = req.query.get('q', '').strip()[:80]
    with db.connect() as c:
        payment = load_payment(c, req.params['id'])
        if not _is_unnamed(payment):
            return Response.redirect(f"/payments/{payment['id']}", ('info', 'This payment already has its homeowner.'))
        model = receipts.load_receipt(c, payment['id'])
        purpose = _purpose(model)
        results = find_homeowners(c, search) if search else _suggestions(c, payment, model, purpose)
        marks = _notes_of(c, [payment['id']]).get(payment['id'], '')
        following = _following(c, payment)
    label = receipts.receipt_label(payment)
    split = ', '.join(f'{ledger.WATER_PARTS[a.part]} {ui.money(a.cents)}' for a in model['allocations'] if a.part in ledger.WATER_PARTS)
    facts = [('Receipt', label), ('Date paid', statements.long_date(payment['paid_on'])), ('Amount', ui.money(payment['amount_cents'])),
             ('For', split if purpose == 'bill' and split else model['paid_for']), ('Paid by', receipts.METHOD_LABELS[payment['method']]),
             ('Name typed', payment['payer_name'] or '(no name)'), ('Other marks', marks or '(none)')]
    action = f"{HOME}/{payment['id']}"
    parts = [ui.heading(f'Whose payment is {label}?', crumbs=[CASHIER_CRUMB, CRUMB, label],
                        actions=ui.button_link(f"{HOME}/{following}", 'Skip to the next', kind='secondary') if following else ''),
             ui.facts(facts),
             ui.raw(f'<form class="form cashier-search" method="get" action="{ui.esc(action)}">'),
             ui.field('Find the homeowner: name, account number or address', 'q', type='search', value=search, attrs='autofocus autocomplete="off"'),
             ui.raw('<div class="form-actions"><button class="btn btn-secondary" type="submit">Find</button></div></form>')]
    if results:
        choices = [(a['id'], f"{a['name']} · {a['account_no']} · {a['address']} · {_owes(a['balance_cents'])}") for a in results]
        # The office read the balance as the bill this receipt paid and found most of them "not matching" (2026-12-10).
        parts.append(ui.form(action, req.user['csrf'], ui.join([
            ui.select('Homeowner', 'account_id', [('', 'Choose ...')] + choices,
                      hint='The amount after each name is all that homeowner owes today, not the bill of this receipt. '
                           'Choose by the name, account number and address.'), ui.remarks()]), 'This is the homeowner'))
    else:
        parts.append(ui.notice('Nobody matches that search. Check the spelling.' if search else
                               'No homeowner fits by name or amount. Search above. If the homeowner is not in the system yet, leave this payment '
                               'here; it keeps its place.'))
    if purpose == 'misc':
        parts.append(ui.form(action, req.user['csrf'], ui.join([
            hidden('not_homeowner', 'yes'),
            ui.field('Name of the payer', 'payer_name', value=payment['payer_name'], attrs=f'maxlength="{cashier.MAX_PAYER_NAME}" autocomplete="off"'),
            ui.remarks()]), 'The payer is not a homeowner'))
    return req.page(f'Receipt {label}', ui.join(parts), active='payments')


@route('POST', f'{HOME}/{{id}}', roles=CASHIER_ROLES)
def name_payment(req, c):
    payment = load_payment(c, req.params['id'])
    if not _is_unnamed(payment):
        return Redirect(f"/payments/{payment['id']}", ('info', 'This payment already has its homeowner.'))
    payer_name = ''
    if req.checkbox('not_homeowner'):
        payer_name = req.text('payer_name', 'Name of the payer', limit=cashier.MAX_PAYER_NAME)
        account = cashier.walk_in_account(c, req.user)
    else:
        account = c.one('SELECT id, name, account_no FROM accounts WHERE id = ? AND is_hidden = 0', (req.form.get('account_id', ''),))
        if account is None:
            raise UserError('Choose the homeowner from the list.')
    following = _following(c, payment)
    if not cashier.assign(c, req.user, payment, account, payer_name=payer_name):
        return Redirect(f"/payments/{payment['id']}", ('info', 'This payment already has its homeowner.'))
    # Straight on to the next one: after a busy day there are many.
    return Redirect(f'{HOME}/{following}' if following else HOME,
                    ('success', f"{receipts.receipt_label(payment)}: {payer_name or account['name']}." + (' Next payment below.' if following else '')))


def _is_unnamed(payment):
    return payment['account_id'] == cashier.NAME_LATER_ID and payment['status'] == 'posted'


def _purpose(model):
    charges = {a.charge.purpose for a in model['allocations'] if a.charge}
    return 'misc' if 'misc' in charges else 'bill' if model['is_water'] else 'dues'


def _suggestions(c, payment, model, purpose):
    words = payment['payer_name'].replace(',', ' ').split()
    if words:
        return find_homeowners(c, words[0])
    current = sum(a.cents for a in model['allocations'] if a.part == 'current')
    return owing_exactly(c, current) if purpose == 'bill' else []


def _following(c, payment):
    """The unnamed payment after this one on the list, or the first of the others; '' when it is the last."""
    key = (payment['paid_on'], payment['receipt_type'], payment['receipt_no'])
    return (c.scalar(f'SELECT p.id {_UNNAMED_SQL} AND p.id <> ? AND (p.paid_on > ? OR (p.paid_on = ? AND (p.receipt_type > ? OR '
                     '(p.receipt_type = ? AND (LENGTH(p.receipt_no) > ? OR (LENGTH(p.receipt_no) = ? AND p.receipt_no > ?)))))) '
                     f'{_UNNAMED_ORDER} LIMIT 1',
                     (*_UNNAMED, payment['id'], key[0], key[0], key[1], key[1], len(key[2]), len(key[2]), key[2]))
            or c.scalar(f'SELECT p.id {_UNNAMED_SQL} AND p.id <> ? {_UNNAMED_ORDER} LIMIT 1', (*_UNNAMED, payment['id'])) or '')


# --- notes -----------------------------------------------------------------------------------------------------

@route('POST', f'{HOME}/notes', roles=CASHIER_ROLES)
def leave_note(req, c):
    words = req.text('words', 'Note', limit=cashier.MAX_NOTE)
    payment_id, account_id = req.form.get('payment_id', ''), req.form.get('account_id', '')
    if payment_id:
        back = f"/payments/{load_payment(c, payment_id)['id']}"
    elif account_id and c.scalar('SELECT 1 FROM accounts WHERE id = ? AND is_hidden = 0', (account_id,)):
        back = '/payments/cashier?' + urlencode({'account': account_id})
    else:
        raise NotFound('That homeowner was not found.')
    cashier.leave_note(c, req.user, words, payment_id=payment_id or None, account_id=account_id or None)
    return Redirect(back, ('success', 'The note is on Cashier > To settle.'))


@route('POST', f'{HOME}/notes/{{id}}/done', roles=CASHIER_ROLES)
def note_done(req, c):
    if not c.scalar('SELECT 1 FROM cashier_notes WHERE id = ?', (req.params['id'],)):
        raise NotFound('That note was not found.')
    done = cashier.settle_note(c, req.user, req.params['id'])
    return Redirect(f'{HOME}?show=notes', ('success', 'Marked as done.') if done else ('info', 'This note was already marked as done.'))


def _owes(cents):
    if cents > 0:
        return f'owes {ui.money(cents)}'
    return 'owes nothing' if cents == 0 else f'{ui.money(-cents)} credit'


def _int(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return 1
