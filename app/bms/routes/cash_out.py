"""Cashier > Cash out: cash/check vouchers (office expenses) and refunds of a receipt. The rules live in `bms.cash_out`."""
import re
from datetime import date
from urllib.parse import urlencode

from .. import NeedsConfirm, UserError, cash_out, cashier, db, receipts, statements, ui
from ..funds import FUNDS
from ..http import NotFound, Redirect, ShowPage, route
from .payments import ADMIN_ONLY, CASHIER_CRUMB, CASHIER_ROLES, MAX_RECEIPT_LENGTH, hidden, load_payment

HOME = '/payments/cash-out'
LIST = f'{HOME}/list'
HOME_CRUMB = ('Cash out', HOME)
SHOWN = 500   # a few a day at most; a longer range is narrowed by its dates
FOUND_AT_MOST = 10
DATE = re.compile(r'\d{4}-\d{2}-\d{2}')
VOUCHER_FIELDS = ('voucher_no', 'paid_on', 'source', 'fund', 'paid_to', 'particulars', 'amount')
REFUND_FIELDS = ('payment_id', 'voucher_no', 'paid_on', 'source', 'particulars', 'amount')
QUESTIONS = ('earlier_day', 'refund_owes')   # what cash_out asks before saving (NeedsConfirm codes)


@route('GET', HOME, roles=CASHIER_ROLES)
def cash_out_page(req):
    kind = req.list_filter('kind', cash_out.KINDS, default='voucher')
    tabs = ui.tabs([{'label': label, 'href': f'{HOME}?kind={key}', 'current': key == kind} for key, label in
                    (('voucher', 'Cash/check voucher (expense)'), ('refund', 'Refund a receipt'))])
    body = _voucher_body(req) if kind == 'voucher' else _refund_body(req)
    return req.page('Cash out', ui.join([
        ui.heading('Cash out', 'Money paid out, written on a Cash Voucher (CV): an office expense, or money of a receipt given back.',
                   actions=ui.button_link(LIST, 'Vouchers and refunds', kind='secondary'), crumbs=[CASHIER_CRUMB, 'Cash out']),
        tabs, body]), active='payments', live=False)


def _voucher_body(req, values=None, problem=''):
    values = values or {}
    form = ui.form(f'{HOME}/voucher', req.user['csrf'], ui.join([
        *_common_fields(values),
        ui.select('Paid from which fund', 'fund', [('', 'Choose ...')] + list(cash_out.VOUCHER_FUNDS.items()), value=values.get('fund', ''),
                  hint='The fund whose money pays it, as on the daily collections report.'),
        ui.field('Paid to', 'paid_to', value=values.get('paid_to', ''), hint='The person or store paid, as on the voucher.',
                 attrs=f'maxlength="{cash_out.MAX_TEXT}" autocomplete="off"'),
        ui.field('What for', 'particulars', value=values.get('particulars', ''), hint='As written on the voucher, for example: plumbing repair at the pump house.',
                 attrs=f'maxlength="{cash_out.MAX_TEXT}" autocomplete="off"'),
        ui.field('Amount', 'amount', value=values.get('amount', ''), attrs='inputmode="decimal" autocomplete="off"'),
    ]), 'Save cash/check voucher', confirm='Save this cash/check voucher? The money is recorded as paid out.')
    return ui.join([ui.notice(problem, 'danger') if problem else '',
                    ui.section('Cash/check voucher', ui.well(form), lead='An office expense paid in cash.')])


def _common_fields(values):
    return [
        ui.field('CV number', 'voucher_no', value=values.get('voucher_no', ''), hint='The number printed on the Cash Voucher.',
                 attrs=f'maxlength="{cash_out.MAX_VOUCHER_NO}" autocomplete="off" autofocus'),
        ui.field('Date', 'paid_on', type='date', value=values.get('paid_on', '') or db.today()),
        ui.select('Where does the money come from?', 'source', list(cash_out.CHOSEN_SOURCES.items()), value=values.get('source', 'drawer'),
                  hint='Today’s cash drawer: the drawer should then hold that much less at closing. Petty cash: the drawer is not touched. '
                       'An old voucher: type its own date and keep the first choice.'),
    ]


def _refund_body(req, values=None, problem=''):
    values = values or {}
    payment_id = values.get('payment_id') or req.query.get('payment', '')
    parts = [ui.notice(problem, 'danger') if problem else '']
    if not payment_id:
        return ui.join(parts + [_find_receipt(req)])
    with db.connect() as c:
        payment = load_payment(c, payment_id)
        refundable = cash_out.refundable_cents(c, payment) if payment['status'] == 'posted' else 0
        earlier = cash_out.of_payment(c, payment['id'])
    label = receipts.receipt_label(payment)
    facts = [('Receipt', ui.raw(f'<a href="/payments/{ui.esc(payment["id"])}">{ui.esc(label)}</a>')),
             ('Paid by', payment['payer_name'] or f"{payment['name']} (account {payment['account_no']})"),
             ('Date paid', statements.long_date(payment['paid_on'])), ('Amount', ui.money(payment['amount_cents'])),
             ('Already given back', ui.money(sum(r['amount_cents'] for r in earlier if r['status'] == 'posted'))),
             ('Can still be given back', ui.money(refundable))]
    parts.append(ui.section(f'Refund of {label}', ui.facts(facts)))
    if refundable <= 0:
        parts.append(ui.notice('Nothing of this receipt can be given back.' if payment['status'] == 'posted' else 'This receipt is voided.', 'warn'))
        return ui.join(parts)
    form = ui.form(f'{HOME}/refund', req.user['csrf'], ui.join([
        hidden('payment_id', payment['id']),
        *_common_fields(values),
        ui.field('Why is it given back?', 'particulars', value=values.get('particulars', ''),
                 hint='For example: court booking of December 20 cancelled.', attrs=f'maxlength="{cash_out.MAX_TEXT}" autocomplete="off"'),
        ui.field('Amount given back', 'amount', value=values.get('amount', ''), hint=f'At most {ui.money(refundable)}.',
                 attrs='inputmode="decimal" autocomplete="off"'),
    ]), 'Save refund', secondary=ui.button_link(f'{HOME}?kind=refund', 'Another receipt', kind='secondary'),
        confirm='Save this refund? The money is recorded as paid out; the receipt stays on its day.')
    parts.append(ui.well(form))
    return ui.join(parts)


def _find_receipt(req):
    receipt_type = req.query.get('receipt_type', 'AR')
    number = cashier.typed_number(req.query.get('receipt_no', '')[:MAX_RECEIPT_LENGTH])
    search = ui.join([
        ui.raw(f'<form class="form filters" method="get" action="{HOME}"><input type="hidden" name="kind" value="refund">'),
        ui.select('Receipt', 'receipt_type', [(k, f'{v} ({k})') for k, v in receipts.RECEIPT_TYPES.items()], value=receipt_type),
        ui.field('Receipt number', 'receipt_no', value=number, attrs='autocomplete="off" autofocus'),
        ui.raw('<div class="form-actions"><button class="btn btn-primary" type="submit">Find the receipt</button></div></form>')])
    parts = [ui.section('Which receipt is refunded?', search, lead='Type the receipt the money was paid with. It can also be opened from the '
                                                                  'receipt’s page: Give money back.')]
    if number and receipt_type in receipts.RECEIPT_TYPES:
        forms = cashier.number_forms(number)
        with db.connect() as c:
            found = c.all('SELECT p.id, p.receipt_type, p.receipt_no, p.paid_on, p.amount_cents, p.status, '
                          "COALESCE(NULLIF(p.payer_name, ''), a.name) AS name FROM payments p JOIN accounts a ON a.id = p.account_id "
                          f"WHERE p.receipt_type = ? AND p.receipt_no IN ({', '.join('?' * len(forms))}) ORDER BY p.paid_on DESC LIMIT ?",
                          (receipt_type, *forms, FOUND_AT_MOST))
        parts.append(ui.table(
            ['Receipt', 'Paid by', 'Date paid', 'Amount', 'Status', ''],
            [[receipts.receipt_label(p), p['name'], statements.long_date(p['paid_on']), ui.money(p['amount_cents']),
              ui.pill('Voided', 'neutral') if p['status'] == 'voided' else ui.pill('Posted', 'success'),
              ui.button_link(f"{HOME}?{urlencode({'kind': 'refund', 'payment': p['id']})}", 'Refund this') if p['status'] == 'posted' else '']
             for p in found],
            empty=f'No {receipt_type} {number} is recorded. Check the number, or the kind of receipt.', numeric_cols=(3,), fixed_order=True))
    return ui.join(parts)


@route('POST', f'{HOME}/voucher', roles=CASHIER_ROLES)
def save_voucher(req, c):
    values = {name: req.form.get(name, '') for name in VOUCHER_FIELDS}
    try:
        cash_out_id = cash_out.record_voucher(
            c, req.user, voucher_no=req.text('voucher_no', 'CV number', limit=cash_out.MAX_VOUCHER_NO), paid_on=req.date('paid_on', 'Date'),
            source=req.choice('source', cash_out.CHOSEN_SOURCES, 'source of the money'), fund=req.choice('fund', cash_out.VOUCHER_FUNDS, 'fund'),
            paid_to=req.text('paid_to', 'Paid to', limit=cash_out.MAX_TEXT), particulars=req.text('particulars', 'What for', limit=cash_out.MAX_TEXT),
            amount_cents=req.pesos('amount', 'Amount'), confirmed=_confirmed(req))
    except NeedsConfirm as question:
        raise ShowPage('Check this first', _confirm_body(req, question, 'voucher', VOUCHER_FIELDS), active='payments', status=200) from None
    except UserError as error:
        # Never a dead end: the voucher comes back with what was typed (rolled back, key unused).
        raise ShowPage('Cash out', _again(req, 'voucher', _voucher_body(req, values, str(error))), active='payments', status=400) from None
    return Redirect(f'{HOME}/{cash_out_id}', ('success', f"Cash/check voucher CV {values['voucher_no'].strip()} is saved."))


@route('POST', f'{HOME}/refund', roles=CASHIER_ROLES)
def save_refund(req, c):
    values = {name: req.form.get(name, '') for name in REFUND_FIELDS}
    payment = load_payment(c, req.text('payment_id', 'Receipt', limit=64))
    try:
        cash_out_id = cash_out.record_refund(
            c, req.user, payment, voucher_no=req.text('voucher_no', 'CV number', limit=cash_out.MAX_VOUCHER_NO), paid_on=req.date('paid_on', 'Date'),
            source=req.choice('source', cash_out.CHOSEN_SOURCES, 'source of the money'),
            particulars=req.text('particulars', 'Why is it given back', limit=cash_out.MAX_TEXT), amount_cents=req.pesos('amount', 'Amount given back'),
            confirmed=_confirmed(req))
    except NeedsConfirm as question:
        raise ShowPage('Check this first', _confirm_body(req, question, 'refund', REFUND_FIELDS), active='payments', status=200) from None
    except UserError as error:
        raise ShowPage('Cash out', _again(req, 'refund', _refund_body(req, values, str(error))), active='payments', status=400) from None
    return Redirect(f'{HOME}/{cash_out_id}', ('success', f"Refund CV {values['voucher_no'].strip()} of {receipts.receipt_label(payment)} is saved."))


def _again(req, kind, body):
    return ui.join([ui.heading('Cash out', crumbs=[CASHIER_CRUMB, HOME_CRUMB, cash_out.KINDS[kind]]), body])


def _confirmed(req):
    return tuple(code for code in QUESTIONS if req.form.get(f'ok_{code}') == 'yes')


def _confirm_body(req, question, kind, fields):
    """Nothing is saved yet; the same entry comes back with this answer and the ones given before it."""
    carried = [(name, req.form.get(name, '')) for name in fields] + [(f'ok_{code}', 'yes') for code in (*_confirmed(req), question.code)]
    back = {'kind': kind, **({'payment': req.form.get('payment_id', '')} if kind == 'refund' else {})}
    return ui.join([
        ui.heading('Check this first', 'Nothing is saved yet.', crumbs=[CASHIER_CRUMB, HOME_CRUMB, 'Check this first']),
        ui.notice(str(question), 'warn'),
        ui.well(ui.form(f'{HOME}/{kind}', req.user['csrf'], ui.join(hidden(name, value) for name, value in carried), 'It is right, save it',
                        secondary=ui.button_link(f'{HOME}?{urlencode(back)}', 'Go back and change it', kind='secondary')))])


@route('GET', LIST, roles=CASHIER_ROLES)
def cash_out_list(req):
    today = db.today()
    first = _query_date(req, 'from', today[:8] + '01')
    last = _query_date(req, 'to', today)
    with db.connect() as c:
        rows = cash_out.between(c, first, last, SHOWN + 1)
    shown = rows[:SHOWN]
    standing = [r for r in shown if r['status'] == 'posted']
    table = ui.table(
        ['Date', 'CV', 'Kind', 'Paid to', 'What for', 'Money from', 'Amount', 'Status'],
        [[statements.long_date(r['paid_on']), ui.raw(f'<a href="{HOME}/{ui.esc(r["id"])}">{ui.esc(r["voucher_no"])}</a>'),
          f"Refund of {r['receipt']}" if r['kind'] == 'refund' else 'Cash/check voucher', r['paid_to'], r['particulars'],
          f"{cash_out.SOURCES[r['source']]}, {FUNDS[r['fund']]} fund", ui.money(r['amount_cents']),
          ui.pill('Voided', 'neutral') if r['status'] == 'voided' else ui.pill('Paid out', 'success')] for r in shown],
        empty='No cash/check vouchers or refunds in these dates.', numeric_cols=(6,), keys=[r['id'] for r in shown],
        foot=['Total paid out', '', '', '', '', '', ui.money(sum(r['amount_cents'] for r in standing)), ''] if standing else None)
    filters = ui.join([
        ui.raw(f'<form class="form filters" method="get" action="{LIST}">'),
        ui.field('From', 'from', type='date', value=first), ui.field('To', 'to', type='date', value=last),
        ui.raw('<div class="form-actions"><button class="btn btn-secondary" type="submit">Show</button></div></form>')])
    return req.page('Vouchers and refunds', ui.join([
        ui.heading('Vouchers and refunds', f'{statements.long_date(first)} to {statements.long_date(last)}.',
                   actions=ui.button_link(HOME, 'New cash/check voucher or refund'), crumbs=[CASHIER_CRUMB, HOME_CRUMB, 'Vouchers and refunds']),
        filters,
        ui.notice(f'Only the latest {SHOWN} are shown. Choose fewer days.', 'warn') if len(rows) > SHOWN else '',
        table]), active='payments', live=False)


@route('GET', f'{HOME}/{{id}}', roles=CASHIER_ROLES)
def cash_out_detail(req):
    with db.connect() as c:
        row = cash_out.load(c, req.params['id'])
        if row is None:
            raise NotFound('That cash/check voucher was not found.')
        payment = load_payment(c, row['payment_id']) if row['payment_id'] else None
    facts = [('CV number', row['voucher_no']), ('Kind', cash_out.KINDS[row['kind']]), ('Date', statements.long_date(row['paid_on'])),
             ('Paid to', row['paid_to']), ('What for' if row['kind'] == 'voucher' else 'Why given back', row['particulars']),
             ('Amount', ui.money(row['amount_cents'])), ('Money from', cash_out.SOURCES[row['source']]), ('Fund', FUNDS[row['fund']]),
             ('Saved by', f"{row['made_by'] or 'Unknown'}, {db.office_minute(row['created_at'])}"),
             ('Status', ui.pill('Voided', 'neutral') if row['status'] == 'voided' else ui.pill('Paid out', 'success'))]
    if payment:
        facts.insert(2, ('Receipt refunded', ui.raw(f'<a href="/payments/{ui.esc(payment["id"])}">{ui.esc(receipts.receipt_label(payment))}</a>')))
    if row['ledger_entry_id']:
        facts.append(('Homeowner’s balance', 'The amount was put back on the balance' + (' and taken off again by the void.' if row['status'] == 'voided' else '.')))
    if row['status'] == 'voided':
        facts += [('Void reason', row['void_reason']), ('Voided on', db.office_day(row['voided_at']))]
    parts = [ui.heading(f"CV {row['voucher_no']}", crumbs=[CASHIER_CRUMB, HOME_CRUMB, f"CV {row['voucher_no']}"],
                        actions=ui.button_link(f"/activity?record=cash_out:{row['id']}", 'History', kind='secondary') if req.user['role'] == 'admin' else ''),
             ui.facts(facts)]
    if row['status'] == 'posted' and req.user['role'] == 'admin':
        parts.append(ui.section('Void this', ui.form(
            f"{HOME}/{row['id']}/void", req.user['csrf'],
            ui.reason('Why is it being voided?', hint='Required. For example: typed twice, or the money was not paid out after all.'),
            'Void', danger=True, confirm='Void this? It no longer counts as paid out, and its CV number can be used again.')))
    return req.page(f"CV {row['voucher_no']}", ui.join(parts), active='payments', live=False)


@route('POST', f'{HOME}/{{id}}/void', roles=ADMIN_ONLY, reason=True)
def void_cash_out(req, c):
    row = cash_out.load(c, req.params['id'])
    if row is None:
        raise NotFound('That cash/check voucher was not found.')
    target = f"{HOME}/{row['id']}"
    if not cash_out.void(c, req.user, row, req.text('reason', 'Reason', limit=ui.REASON_MAX)):
        return Redirect(target, ('info', 'This was already voided.'))
    return Redirect(target, ('success', f"CV {row['voucher_no']} was voided."))


def _query_date(req, name, default):
    value = req.query.get(name, '') or default
    try:
        if not DATE.fullmatch(value):
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise UserError('Use real dates.') from None
