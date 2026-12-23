"""Accounting > Cash out: cash/check vouchers (office expenses) and refunds of a receipt. The rules live in `bms.cash_out`."""
import re
from datetime import date
from urllib.parse import urlencode

from .. import NeedsConfirm, UserError, cash_out, cashier, db, receipts, statements, ui
from ..funds import FUNDS
from ..http import NotFound, Redirect, ShowPage, route
from ..money import format_pesos
from .payments import ADMIN_ONLY, MAX_RECEIPT_LENGTH, hidden, load_payment

HOME = '/payments/cash-out'
LIST = f'{HOME}/list'
HOME_CRUMB = ('Cash out', HOME)
PETTY_HOME = '/payments/petty-cash'
ACCOUNTING_ROLES = ('admin', 'staff')   # not the cashier's work (Jorell, 2026-12-14)
SHOWN = 500   # a few a day at most; a longer range is narrowed by its dates
FOUND_AT_MOST = 10
DATE = re.compile(r'\d{4}-\d{2}-\d{2}')
ROW_FIELDS = ('voucher_no', 'paid_on', 'paid_to', 'particulars', 'fund', 'check_no', 'amount')
VOUCHER_ROWS = 10
REFUND_FIELDS = ('payment_id', 'fund', 'voucher_no', 'paid_on', 'source', 'particulars', 'amount')
FUND_CHOICES = {**FUNDS, 'cash_bond': 'Cash bond'}   # 'Cash bond and deposits' is cut off in the row's narrow box


@route('GET', HOME, roles=ACCOUNTING_ROLES)
def cash_out_page(req):
    kind = req.list_filter('kind', cash_out.KINDS, default='voucher')
    tabs = ui.tabs([{'label': label, 'href': f'{HOME}?kind={key}', 'current': key == kind} for key, label in
                    (('voucher', 'Cash or check (CV)'), ('refund', 'Refund a receipt'))]
                   + [{'label': 'Petty cash (PCV)', 'href': PETTY_HOME, 'current': False}])
    body = _voucher_body(req) if kind == 'voucher' else _refund_body(req)
    return req.page('Cash out', ui.join([
        ui.heading('Cash out', 'Money paid out: an office expense, or money of a receipt given back. For the reports only: '
                               'the cashier’s drawer does not change.',
                   actions=ui.button_link(LIST, 'Vouchers and refunds', kind='secondary')),
        tabs, body]), active='accounting', live=False)


def row_name(field, index):
    """Numbered names, not a repeated field: a refused save and the question page bring every box back."""
    return f'{field}_{index}'


def voucher_names():
    return ['source'] + [row_name(field, index) for index in range(VOUCHER_ROWS) for field in ROW_FIELDS]


def _voucher_body(req, values=None, problem=''):
    values = values or {row_name('paid_on', 0): db.today()}
    form = ui.form(f'{HOME}/voucher', req.user['csrf'], ui.join([
        # Petty cash has its own page; a page opened before it did still says where its money came from.
        hidden('source', values.get('source') if values.get('source') in cash_out.SOURCES else cash_out.OFFICE),
        voucher_table(values)]),
        'Save cash/check vouchers', confirm='Save these cash/check vouchers? The money is recorded as paid out.')
    return ui.join([
        ui.notice(problem, 'danger') if problem else '',
        ui.section('Cash/check vouchers', ui.well(ui.join([ui.raw('<div class="wide">'), form, ui.raw('</div>')])),
                   lead=f'Up to {VOUCHER_ROWS} rows in one save: one row for each voucher. When one voucher has several lines, leave the CV '
                        'number empty on its next rows. An empty date or fund is the same as the row above. Unused rows stay empty. '
                        'The check number can wait: add it later on the voucher’s page.')])


def voucher_table(values, *, petty=False):
    """The rows to type vouchers in. Petty cash asks less: its number may be left to the system, and its fund is known."""
    word = cash_out.NUMBER_WORDS['petty' if petty else cash_out.OFFICE]
    headers = ['Row', f'{word} number', 'Date', 'Paid to', 'What for', *([] if petty else ['Fund, check no.']), 'Amount']
    return ui.table(headers, [_voucher_row(index, values, word, petty) for index in range(VOUCHER_ROWS)],
                    numeric_cols=(len(headers) - 1,), fixed_order=True)


def _voucher_row(index, values, word, petty):
    def box(field, label, attrs, css='grid-text', kind='text'):
        name = row_name(field, index)
        return ui.raw(f'<input class="{css}" type="{kind}" name="{name}" value="{ui.esc(values.get(name, ""))}" {attrs} '
                      f'aria-label="Row {index + 1} {label}">')
    text = f'maxlength="{cash_out.MAX_TEXT}" autocomplete="off"'
    fund_name = row_name('fund', index)
    funds = [('', 'Same' if index else 'Choose ...'), *FUND_CHOICES.items()]
    options = ''.join(f'<option value="{key}"{" selected" if key == values.get(fund_name, "") else ""}>{ui.esc(label)}</option>' for key, label in funds)
    number = f'maxlength="{cash_out.MAX_VOUCHER_NO}" autocomplete="off"' + (' placeholder="auto"' if petty else ' autofocus' if index == 0 else '')
    return [str(index + 1), box('voucher_no', f'{word} number', number, 'grid-text grid-short'),
            box('paid_on', 'date', '', kind='date'), box('paid_to', 'paid to', text), box('particulars', 'what for', text, 'grid-text grid-long'),
            # One under the other: a column of its own pushed Amount off a 1366 px screen.
            *([] if petty else [ui.join([
                ui.raw(f'<div class="grid-stack"><select name="{fund_name}" aria-label="Row {index + 1} fund">{options}</select>'),
                box('check_no', 'check number', f'maxlength="{cash_out.MAX_CHECK_NO}" autocomplete="off" placeholder="Check no."'), ui.raw('</div>')])]),
            box('amount', 'amount', 'inputmode="decimal" maxlength="14" autocomplete="off"', 'grid-input')]


def typed_vouchers(req, *, word='CV', fund='', next_number=None):
    """The rows of the voucher form as vouchers; UserError names the row. An empty number is another line of the voucher
    above it; an empty date, fund or check number is the row above's. With `next_number` (petty cash: numbers typed so far
    -> the next one) a row that names who is paid is a voucher of its own and may leave its number to the system."""
    typed, day = [], ''
    for index in range(VOUCHER_ROWS):
        row = {field: req.form.get(row_name(field, index), '').strip() for field in ROW_FIELDS}
        if not any(row[field] for field in ROW_FIELDS if field not in ('paid_on', 'fund')):
            continue   # the first row's date is filled in by the page, so a date or fund alone is an empty row
        try:
            number = req.text(row_name('voucher_no', index), f'{word} number', limit=cash_out.MAX_VOUCHER_NO,
                              required=not typed and next_number is None)
            if not number and next_number and (row['paid_to'] or not typed):
                number = next_number([voucher['voucher_no'] for voucher in typed])
            paid_to = req.text(row_name('paid_to', index), 'Paid to', limit=cash_out.MAX_TEXT, required=bool(number))
            if row['paid_on'] or not day:
                row_day = req.date(row_name('paid_on', index), 'Date')
            else:
                row_day = day
            if not number and ((paid_to and paid_to != typed[-1]['paid_to']) or row_day != day):
                raise UserError('this row is paid to somebody else or on another date than the row above, so it needs its own '
                                f"{'name under Paid to' if next_number else f'{word} number'}.")
            if number in [voucher['voucher_no'] for voucher in typed]:
                raise UserError(f'{word} {number} is already on a row above. Leave the number '
                                f"{'and Paid to ' if next_number else ''}empty for another line of that voucher.")
            fund = req.choice(row_name('fund', index), FUNDS, 'fund') if row['fund'] or not fund else fund
            line = cash_out.Line(fund, req.text(row_name('particulars', index), 'What for', limit=cash_out.MAX_TEXT),
                                 req.pesos(row_name('amount', index), 'Amount'))
            check_no = req.text(row_name('check_no', index), 'Check number', limit=cash_out.MAX_CHECK_NO, required=False)
            if check_no and not number and check_no != typed[-1]['check_no']:
                raise UserError('one voucher is paid with one check: type the check number on the first row of the voucher only.')
        except UserError as error:
            raise UserError(f'Row {index + 1}: {error}') from None
        day = row_day
        if number:
            typed.append({'voucher_no': number, 'paid_on': day, 'paid_to': paid_to, 'lines': [], 'check_no': check_no})
        typed[-1]['lines'].append(line)
    if not typed:
        raise UserError('Type at least one voucher.')
    return [cash_out.Voucher(**{**voucher, 'lines': tuple(voucher['lines'])}) for voucher in typed]


def _common_fields(values):
    return [
        ui.field('Voucher number', 'voucher_no', value=values.get('voucher_no', ''), hint='The CV number, or the PCV number when it is paid from the petty cash.',
                 attrs=f'maxlength="{cash_out.MAX_VOUCHER_NO}" autocomplete="off" autofocus'),
        ui.field('Date', 'paid_on', type='date', value=values.get('paid_on', '') or db.today()),
        _source_field(values),
    ]


def _source_field(values):
    return ui.select('Where does the money come from?', 'source', list(cash_out.SOURCES.items()), value=values.get('source', cash_out.OFFICE))


def _refund_body(req, values=None, problem=''):
    values = values or {}
    payment_id = values.get('payment_id') or req.query.get('payment', '')
    parts = [ui.notice(problem, 'danger') if problem else '']
    if not payment_id:
        return ui.join(parts + [_find_receipt(req)])
    with db.connect() as c:
        payment = load_payment(c, payment_id)
        by_fund = cash_out.refundable_by_fund(c, payment) if payment['status'] == 'posted' else {}
        earlier = cash_out.of_payment(c, payment['id'])
    refundable = sum(by_fund.values())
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
        _refund_fund_field(by_fund, values),
        ui.field('Why is it given back?', 'particulars', value=values.get('particulars', ''),
                 hint='For example: court booking of December 20 cancelled.', attrs=f'maxlength="{cash_out.MAX_TEXT}" autocomplete="off"'),
        ui.field('Amount given back', 'amount', value=values.get('amount', ''), hint=f'At most {ui.money(refundable)}.',
                 attrs='inputmode="decimal" autocomplete="off"'),
    ]), 'Save refund', secondary=ui.button_link(f'{HOME}?kind=refund', 'Another receipt', kind='secondary'),
        confirm='Save this refund? The money is recorded as paid out; the receipt stays on its day.')
    parts.append(ui.well(form))
    return ui.join(parts)


def _refund_fund_field(by_fund, values):
    """Asked only of a receipt that paid several funds, such as a sticker and a cash bond on one AR."""
    if len(by_fund) == 1:
        return ''
    options = [(fund, f'{FUNDS[fund]}, at most {format_pesos(cents)}') for fund, cents in by_fund.items() if cents > 0]
    return ui.select('Which money is given back?', 'fund', [('', 'Choose ...')] + options, value=values.get('fund', ''))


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


@route('POST', f'{HOME}/voucher', roles=ACCOUNTING_ROLES)
def save_vouchers(req, c):
    if 'voucher_no' in req.form:   # a page opened before the rows (2026-12-14) sends one voucher: it is the first row
        req.form.update({row_name(field, 0): req.form.get(field, '') for field in ROW_FIELDS})
    values = {name: req.form.get(name, '') for name in voucher_names()}
    try:
        source = req.choice('source', cash_out.SOURCES, 'source of the money')
        vouchers = typed_vouchers(req, word=cash_out.NUMBER_WORDS[source])
        first_ids = cash_out.record_vouchers(c, req.user, vouchers, source)
    except UserError as error:
        # Never a dead end: the vouchers come back with what was typed (rolled back, key unused).
        raise ShowPage('Cash out', _again(req, 'voucher', _voucher_body(req, values, str(error))), active='accounting', status=400) from None
    if len(vouchers) == 1:
        return Redirect(f'{HOME}/{first_ids[0]}', ('success', f'{cash_out.NUMBER_WORDS[source]} {vouchers[0].voucher_no} is saved.'))
    days = [voucher.paid_on for voucher in vouchers]
    total = sum(voucher.amount_cents for voucher in vouchers)
    return Redirect(f"{LIST}?{urlencode({'from': min(days), 'to': max(days)})}",
                    ('success', f"{len(vouchers)} cash/check vouchers are saved, {ui.money(total)}: {cash_out.NUMBER_WORDS[source]} {', '.join(voucher.voucher_no for voucher in vouchers)}."))


@route('POST', f'{HOME}/refund', roles=ACCOUNTING_ROLES)
def save_refund(req, c):
    values = {name: req.form.get(name, '') for name in REFUND_FIELDS}
    payment = load_payment(c, req.text('payment_id', 'Receipt', limit=64))
    try:
        cash_out_id = cash_out.record_refund(
            c, req.user, payment, voucher_no=req.text('voucher_no', 'Voucher number', limit=cash_out.MAX_VOUCHER_NO), paid_on=req.date('paid_on', 'Date'),
            source=req.choice('source', cash_out.SOURCES, 'source of the money'),
            particulars=req.text('particulars', 'Why is it given back', limit=cash_out.MAX_TEXT), amount_cents=req.pesos('amount', 'Amount given back'),
            fund=req.choice('fund', FUNDS, 'fund') if req.form.get('fund') else '',
            confirmed=('refund_owes',) if req.form.get('ok_refund_owes') == 'yes' else ())
    except NeedsConfirm as question:
        raise ShowPage('Check this first', _confirm_refund_body(req, question, payment), active='accounting', status=200) from None
    except UserError as error:
        raise ShowPage('Cash out', _again(req, 'refund', _refund_body(req, values, str(error))), active='accounting', status=400) from None
    return Redirect(f'{HOME}/{cash_out_id}', ('success', f"Refund {cash_out.NUMBER_WORDS[req.form['source'].strip()]} {values['voucher_no'].strip()} of {receipts.receipt_label(payment)} is saved."))


def _again(req, kind, body):
    return ui.join([ui.heading('Cash out', crumbs=[HOME_CRUMB, cash_out.KINDS[kind]]), body])


def _confirm_refund_body(req, question, payment):
    """Nothing is saved yet; the same refund comes back with the answer."""
    carried = [(name, req.form.get(name, '')) for name in REFUND_FIELDS] + [(f'ok_{question.code}', 'yes')]
    return ui.join([
        ui.heading('Check this first', 'Nothing is saved yet.', crumbs=[HOME_CRUMB, 'Check this first']),
        ui.notice(str(question), 'warn'),
        ui.well(ui.form(f'{HOME}/refund', req.user['csrf'], ui.join(hidden(name, value) for name, value in carried), 'It is right, save it',
                        secondary=ui.button_link(f"{HOME}?{urlencode({'kind': 'refund', 'payment': payment['id']})}", 'Go back and change it',
                                                 kind='secondary')))])


@route('GET', LIST, roles=ACCOUNTING_ROLES)
def cash_out_list(req):
    today = db.today()
    first = _query_date(req, 'from', today[:8] + '01')
    last = _query_date(req, 'to', today)
    with db.connect() as c:
        rows = cash_out.between(c, first, last, SHOWN + 1)
    shown = rows[:SHOWN]
    standing = [r for r in shown if r['status'] == 'posted']
    table = ui.table(
        ['Date', 'Voucher', 'Kind', 'Paid to', 'What for', 'Money from', 'Amount', 'Status'],
        [[statements.long_date(r['paid_on']), ui.raw(f'<a href="{HOME}/{ui.esc(r["id"])}">{ui.esc(cash_out.label(r))}</a>'),
          cash_out.kind_words(r), r['paid_to'], r['particulars'],
          f"{cash_out.SOURCES[r['source']]}, {FUNDS[r['fund']]} fund", ui.money(r['amount_cents']),
          ui.pill('Voided', 'neutral') if r['status'] == 'voided' else ui.pill('Paid out', 'success')] for r in shown],
        empty='No vouchers or refunds in these dates.', numeric_cols=(6,), keys=[r['id'] for r in shown],
        foot=['Total paid out', '', '', '', '', '', ui.money(cash_out.paid_out_cents(shown)), ''] if standing else None)
    filters = ui.join([
        ui.raw(f'<form class="form filters" method="get" action="{LIST}">'),
        ui.field('From', 'from', type='date', value=first), ui.field('To', 'to', type='date', value=last),
        ui.raw('<div class="form-actions"><button class="btn btn-secondary" type="submit">Show</button></div></form>')])
    return req.page('Vouchers and refunds', ui.join([
        ui.heading('Vouchers and refunds', f'{statements.long_date(first)} to {statements.long_date(last)}.',
                   actions=ui.button_link(HOME, 'New cash/check voucher or refund'), crumbs=[HOME_CRUMB, 'Vouchers and refunds']),
        filters,
        ui.notice(f'Only the latest {SHOWN} are shown. Choose fewer days.', 'warn') if len(rows) > SHOWN else '',
        table]), active='accounting', live=False)


@route('GET', f'{HOME}/{{id}}', roles=ACCOUNTING_ROLES)
def cash_out_detail(req):
    with db.connect() as c:
        row = cash_out.load(c, req.params['id'])
        if row is None:
            raise NotFound('That cash/check voucher was not found.')
        payment = load_payment(c, row['payment_id']) if row['payment_id'] else None
        lines = cash_out.lines_of(c, row)
    label, is_office = cash_out.label(row), row['source'] == cash_out.OFFICE
    facts = [('Voucher', label), ('Kind', 'Petty cash refill' if cash_out.is_refill(row) else 'Refund' if row['kind'] == 'refund' else 'Expense'), ('Date', statements.long_date(row['paid_on'])),
             ('Paid to', row['paid_to']),
             *([('What for' if row['kind'] == 'voucher' else 'Why given back', row['particulars'])] if len(lines) == 1 else []),
             ('Amount', ui.money(sum(line['amount_cents'] for line in lines))), ('Money from', cash_out.SOURCES[row['source']]),
             *([('Check number', row['check_no'] or 'None typed')] if is_office else []),
             *([('Fund', FUNDS[row['fund']])] if len(lines) == 1 else []),
             *([('Petty cash report', ui.raw(f'<a href="{PETTY_HOME}/reports/{ui.esc(row["replenishment_id"])}">Open the replenishment report</a>'))]
               if row['replenishment_id'] else []),
             ('Saved by', f"{row['made_by'] or 'Unknown'}, {db.office_minute(row['created_at'])}"),
             ('Status', ui.pill('Voided', 'neutral') if row['status'] == 'voided' else ui.pill('Paid out', 'success'))]
    if payment:
        facts.insert(2, ('Receipt refunded', ui.raw(f'<a href="/payments/{ui.esc(payment["id"])}">{ui.esc(receipts.receipt_label(payment))}</a>')))
    if row['ledger_entry_id']:
        facts.append(('Homeowner’s balance', 'The amount was put back on the balance' + (' and taken off again by the void.' if row['status'] == 'voided' else '.')))
    if row['status'] == 'voided':
        facts += [('Void reason', row['void_reason']), ('Voided on', db.office_day(row['voided_at']))]
    parts = [ui.heading(label, crumbs=[HOME_CRUMB if is_office else ('Petty cash', PETTY_HOME), label],
                        actions=ui.button_link(f"/activity?record=cash_out:{row['id']}", 'History', kind='secondary') if req.user['role'] == 'admin' else ''),
             ui.facts(facts)]
    if len(lines) > 1:
        parts.append(ui.section('Lines of this voucher', ui.table(
            ['What for', 'Fund', 'Amount'], [[line['particulars'], FUNDS[line['fund']], ui.money(line['amount_cents'])] for line in lines],
            numeric_cols=(2,), fixed_order=True, foot=['Total', '', ui.money(sum(line['amount_cents'] for line in lines))])))
    if row['status'] == 'posted' and is_office:
        parts.append(ui.section('Check number', ui.form(
            f"{HOME}/{row['id']}/check", req.user['csrf'],
            ui.field('Check number', 'check_no', value=row['check_no'], hint='The check this voucher was paid with.',
                     attrs=f'maxlength="{cash_out.MAX_CHECK_NO}" autocomplete="off"'), 'Save the check number', quiet=True)))
    if row['status'] == 'posted' and row['replenishment_id']:
        parts.append(ui.notice('This is on a petty cash replenishment report. To void it, cancel the report first.', 'info'))
    elif row['status'] == 'posted' and req.user['role'] == 'admin':
        parts.append(ui.section('Void this', ui.form(
            f"{HOME}/{row['id']}/void", req.user['csrf'],
            ui.reason('Why is it being voided?', hint='Required. For example: typed twice, or the money was not paid out after all.'),
            'Void', danger=True, confirm='Void this? It no longer counts as paid out, and its number can be used again.')))
    return req.page(label, ui.join(parts), active='accounting', live=False)


@route('POST', f'{HOME}/{{id}}/check', roles=ACCOUNTING_ROLES)
def save_check_no(req, c):
    row = cash_out.load(c, req.params['id'])
    if row is None:
        raise NotFound('That cash/check voucher was not found.')
    check_no = req.text('check_no', 'Check number', limit=cash_out.MAX_CHECK_NO)
    if check_no != row['check_no']:
        cash_out.set_check_no(c, req.user, row, check_no)
    return Redirect(f"{HOME}/{row['id']}", ('success', f'Check {check_no} is saved on {cash_out.label(row)}.'))


@route('POST', f'{HOME}/{{id}}/void', roles=ADMIN_ONLY, reason=True)
def void_cash_out(req, c):
    row = cash_out.load(c, req.params['id'])
    if row is None:
        raise NotFound('That cash/check voucher was not found.')
    target = f"{HOME}/{row['id']}"
    if not cash_out.void(c, req.user, row, req.text('reason', 'Reason', limit=ui.REASON_MAX)):
        return Redirect(target, ('info', 'This was already voided.'))
    return Redirect(target, ('success', f'{cash_out.label(row)} was voided.'))


def _query_date(req, name, default):
    value = req.query.get(name, '') or default
    try:
        if not DATE.fullmatch(value):
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise UserError('Use real dates.') from None
