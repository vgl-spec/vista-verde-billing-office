"""Accounting > Petty cash: pay small expenses out of the fund (PCV), and refill it with a replenishment report and one
check (CV). The rules live in `bms.petty_cash`; the vouchers themselves open on the Cash out pages."""
from .. import UserError, cash_out, db, petty_cash, statements, ui
from ..funds import FUNDS
from ..http import NotFound, Redirect, Response, ShowPage, route
from ..money import format_pesos
from .cash_out import ACCOUNTING_ROLES, PETTY_HOME as HOME, VOUCHER_ROWS, typed_vouchers, voucher_names, voucher_table

VOUCHER = '/payments/cash-out'
CRUMB = ('Petty cash', HOME)
REPLENISH_CRUMB = ('Replenish', f'{HOME}?tab=replenish')
TABS = {'pay': 'Pay out (PCV)', 'replenish': 'Replenish', 'fund': 'Fund amount'}
REPORTS_SHOWN = 50
SIGNED_BY = ('Prepared by', 'Checked by', 'Approved by')


@route('GET', HOME, roles=ACCOUNTING_ROLES)
def petty_cash_page(req):
    return req.page('Petty cash', _page_body(req, req.list_filter('tab', tuple(TABS), default='pay')), active='accounting', live=False)


def _page_body(req, tab, values=None, problem=''):
    with db.connect() as c:
        fund = petty_cash.load(c)
        reports = petty_cash.reports(c, REPORTS_SHOWN) if fund else []
        waiting = petty_cash.not_reported(c, fund) if fund and tab == 'replenish' else []
        next_number = petty_cash.next_number(c)
    problem = ui.notice(problem, 'danger') if problem else ''
    heading = ui.heading('Petty cash', 'Small expenses paid from the cash on hand. Each one is a petty cash voucher (PCV).')
    if fund is None:
        return ui.join([heading, problem, ui.section('Set up the petty cash first', _fund_form(req, None, values),
                                                     lead='One time only. It can be changed later.')])
    tabs = ui.tabs([{'label': label, 'href': f'{HOME}?tab={key}', 'current': key == tab} for key, label in TABS.items()])
    body = {'pay': lambda: _pay_tab(req, next_number, values), 'replenish': lambda: _replenish_tab(req, fund, waiting, reports),
            'fund': lambda: ui.section('Fund amount', _fund_form(req, fund, values))}[tab]()
    figures, notes = _standing(fund, reports, tab)
    return ui.join([heading, figures, tabs, problem, notes, body])


def _standing(fund, reports, tab):
    """(how much should be in the box now, the one thing to do next)."""
    pending = [report for report in reports if report['status'] == 'requested']
    notes = [ui.notice(f"Report {report['report_no']} is waiting for its check of {format_pesos(report['amount_cents'])}.", 'info',
                       action=ui.button_link(f"{HOME}/reports/{report['id']}", 'The check is here')) for report in pending]
    if fund.on_hand_cents < 0:
        notes.append(ui.notice(f'The vouchers are {format_pesos(-fund.on_hand_cents)} more than the fund. Check for a wrong amount, a voucher typed '
                               'twice, or a refill not recorded yet.', 'danger'))
    elif fund.is_low and not pending and tab != 'replenish':
        notes.append(ui.notice('The petty cash is running low.', 'warn', action=ui.button_link(f'{HOME}?tab=replenish', 'Replenish it')))
    return ui.figures([
        ('Cash that should be on hand', str(ui.money(fund.on_hand_cents))), ('Paid out, not yet refilled', str(ui.money(fund.spent_cents))),
        ('Petty cash fund', str(ui.money(fund.amount_cents)))]), ui.join(notes)


def _pay_tab(req, next_number, values):
    form = ui.form(f'{HOME}/voucher', req.user['csrf'], voucher_table(values or {'paid_on_0': db.today()}, petty=True),
                   'Save petty cash vouchers', confirm='Save these petty cash vouchers? The money is recorded as paid out.')
    return ui.section('Pay out of the petty cash', ui.well(ui.join([ui.raw('<div class="wide">'), form, ui.raw('</div>')])),
                      lead=f'Up to {VOUCHER_ROWS} rows in one save. Leave the PCV number empty and the system gives the next one (now PCV {next_number}), '
                           'or type the number on the paper. One voucher with several expenses: leave its number and Paid to empty on '
                           'the next rows. An empty date is the same as the row above.')


def _replenish_tab(req, fund, waiting, reports):
    vouchers = _by_voucher(waiting)
    if vouchers:
        rows = [[ui.raw(f'<input class="tick" type="checkbox" name="pick[]" value="{ui.esc(lines[0]["id"])}" checked '
                        f'aria-label="{ui.esc(cash_out.label(lines[0]))}">'),
                 ui.raw(f'<a href="{VOUCHER}/{ui.esc(lines[0]["id"])}">{ui.esc(cash_out.label(lines[0]))}</a>'),
                 statements.long_date(lines[0]['paid_on']), lines[0]['paid_to'], '; '.join(line['particulars'] for line in lines),
                 ui.money(sum(line['amount_cents'] for line in lines))] for lines in vouchers]
        total = sum(line['amount_cents'] for line in waiting)
        choose = ui.form(f'{HOME}/reports', req.user['csrf'], ui.table(
            ['', 'PCV', 'Date', 'Paid to', 'What for', 'Amount'], rows, numeric_cols=(5,), fixed_order=True,
            foot=['', 'Total', '', '', '', ui.money(total)]), 'Make the replenishment report')
        lead = 'These vouchers are not refilled yet. All are ticked: untick one to leave it for the next report.'
    else:
        choose = ui.empty('No petty cash voucher is waiting for a report.')
        lead = ''
    more = ui.notice(f'Only the oldest {petty_cash.LISTED} lines are listed. Make this report first, then the next.', 'info') \
        if len(waiting) == petty_cash.LISTED else ''
    past = ui.table(
        ['Report', 'Made on', 'Amount', 'CV', 'Check no.', 'Status'],
        [[ui.raw(f'<a href="{HOME}/reports/{ui.esc(r["id"])}">Report {r["report_no"]}</a>'), statements.long_date(r['made_on']),
          ui.money(r['amount_cents']), r['voucher_no'], r['check_no'], _status_pill(r['status'])] for r in reports],
        numeric_cols=(2,), keys=[r['id'] for r in reports], empty='No replenishment report yet.')
    return ui.join([ui.section('1. Choose what to refill', ui.join([more, choose]), lead=lead),
                    ui.section('2. Reports', past, lead='Print the report and make the check. When the check is here, open the report and type its CV '
                                                        'and check number: the fund is then whole again.')])


def _fund_form(req, fund, values):
    values = values or ({'amount': format_pesos(fund.amount_cents), 'fund': fund.fund, 'start': fund.start} if fund else
                        {'amount': format_pesos(petty_cash.USUAL_FUND_CENTS), 'start': db.today()})
    return ui.well(ui.form(f'{HOME}/fund', req.user['csrf'], ui.join([
        ui.field('How much is the petty cash fund?', 'amount', value=values.get('amount', ''), attrs='inputmode="decimal" autocomplete="off"',
                 hint='The full amount when nothing is spent yet, for example 20,000.'),
        ui.select('Which money fills it?', 'fund', [('', 'Choose ...'), *FUNDS.items()], value=values.get('fund', ''),
                  hint='The account the replenishment check is drawn on.'),
        ui.field('Count vouchers from this day', 'start', type='date', value=values.get('start', ''),
                 hint='Vouchers dated before it are taken as already refilled. Choose an earlier day if some are still waiting.'),
    ]), 'Save the fund', confirm='Save this fund? The cash that should be on hand is worked out from it.'))


@route('POST', f'{HOME}/fund', roles=ACCOUNTING_ROLES)
def save_fund(req, c):
    try:
        petty_cash.set_up(c, req.user, amount_cents=req.pesos('amount', 'Petty cash fund'),
                          fund=req.choice('fund', FUNDS, 'fund that fills it'), start=req.date('start', 'First day'))
    except UserError as error:
        raise _again(req, 'fund', {name: req.form.get(name, '') for name in ('amount', 'fund', 'start')}, error) from None
    return Redirect(HOME, ('success', f"The petty cash fund is {format_pesos(petty_cash.load(c).amount_cents)}."))


@route('POST', f'{HOME}/voucher', roles=ACCOUNTING_ROLES)
def save_vouchers(req, c):
    values = {name: req.form.get(name, '') for name in voucher_names()}
    fund = petty_cash.load(c)
    try:
        if fund is None:
            raise UserError('Set the petty cash fund first.')
        vouchers = typed_vouchers(req, word='PCV', fund=fund.fund, next_number=lambda typed: petty_cash.next_number(c, typed))
        cash_out.record_vouchers(c, req.user, vouchers, 'petty')
    except UserError as error:
        raise _again(req, 'pay', values, error) from None
    total = sum(voucher.amount_cents for voucher in vouchers)
    words = f"PCV {', '.join(voucher.voucher_no for voucher in vouchers)} saved, {format_pesos(total)}."
    if any(voucher.paid_on < fund.start for voucher in vouchers):
        words += f' Dated before {statements.long_date(fund.start)} is taken as already refilled, so the cash on hand does not change for it.'
    return Redirect(HOME, ('success', words))


@route('POST', f'{HOME}/reports', roles=ACCOUNTING_ROLES)
def make_report(req, c):
    try:
        report_id = petty_cash.request(c, req.user, set(req.form_lists.get('pick[]', [])))
    except UserError as error:
        raise _again(req, 'replenish', None, error) from None
    return Redirect(f'{HOME}/reports/{report_id}', ('success', 'The replenishment report is ready. Print it and make the check.'))


@route('GET', f'{HOME}/reports/{{id}}', roles=ACCOUNTING_ROLES)
def report_page(req):
    return req.page('Replenishment report', _report_body(req, _load(req)), active='accounting', live=False)


def _report_body(req, found, values=None, problem=''):
    report, lines, refill = found
    values = values or {'paid_on': db.today(), 'paid_to': 'Petty cash'}
    facts = [('Status', _status_pill(report['status'])), ('Total to refill', ui.money(report['amount_cents'])),
             ('Made by', f"{report['made_by'] or 'Unknown'}, {db.office_minute(report['created_at'])}")]
    if refill:
        facts += [('Refilled on', statements.long_date(report['refilled_on'])),
                  ('Check', ui.raw(f'<a href="{VOUCHER}/{ui.esc(refill["id"])}">{ui.esc(cash_out.label(refill))}</a>, '
                                   f'check {ui.esc(refill["check_no"] or "number not typed")}'))]
    if report['status'] == 'cancelled':
        facts.append(('Why cancelled', report['cancel_reason']))
    title = f"Replenishment report {report['report_no']}"
    parts = [ui.heading(title, crumbs=[CRUMB, REPLENISH_CRUMB, f"Report {report['report_no']}"],
                        actions=ui.button_link(f"{HOME}/reports/{report['id']}/print", 'Print the report') if lines else ''),
             ui.notice(problem, 'danger') if problem else '', ui.facts(facts)]
    if report['status'] == 'requested':
        parts.append(ui.section('The check is here', ui.well(ui.form(f"{HOME}/reports/{report['id']}/refill", req.user['csrf'], ui.join([
            ui.field('CV number', 'voucher_no', value=values.get('voucher_no', ''), hint='The Cash Voucher of the check.',
                     attrs=f'maxlength="{cash_out.MAX_VOUCHER_NO}" autocomplete="off"'),
            ui.field('Check number', 'check_no', value=values.get('check_no', ''), required=False,
                     hint='Leave it empty when it is refilled in cash. It can be added later on the voucher.',
                     attrs=f'maxlength="{cash_out.MAX_CHECK_NO}" autocomplete="off"'),
            ui.field('Date', 'paid_on', type='date', value=values.get('paid_on', '')),
            ui.field('Paid to', 'paid_to', value=values.get('paid_to', ''), hint='Who holds the petty cash.',
                     attrs=f'maxlength="{cash_out.MAX_TEXT}" autocomplete="off"')]),
            'Refill the fund', confirm=f"Refill the petty cash with {format_pesos(report['amount_cents'])}?"))))
    if lines:
        parts.append(ui.section('Vouchers on this report', ui.table(
            ['PCV', 'Date', 'Paid to', 'What for', 'Amount'],
            [[ui.raw(f'<a href="{VOUCHER}/{ui.esc(line["id"])}">{ui.esc(cash_out.label(line))}</a>'), statements.long_date(line['paid_on']),
              line['paid_to'], line['particulars'], ui.money(line['amount_cents'])] for line in lines],
            numeric_cols=(4,), foot=['Total', '', '', '', ui.money(report['amount_cents'])])))
    if report['status'] == 'requested' or (report['status'] == 'filled' and req.user['role'] == 'admin'):
        parts.append(ui.section('Something is wrong?', ui.form(
            f"{HOME}/reports/{report['id']}/cancel", req.user['csrf'],
            ui.reason('Why is it cancelled?', hint='Required. For example: a voucher was left out.'), 'Cancel this report', danger=True,
            confirm='Cancel this report? Its vouchers wait for another report' + (', and the CV of its refill is voided.' if refill else '.'))))
    return ui.join(parts)


@route('POST', f'{HOME}/reports/{{id}}/refill', roles=ACCOUNTING_ROLES)
def refill_fund(req, c):
    found = _load(req, c)
    report = found[0]
    target = f"{HOME}/reports/{report['id']}"
    if report['status'] != 'requested':
        return Redirect(target, ('info', f"This report is already {petty_cash.STATUS_WORDS[report['status']].lower()}."))
    try:
        done = petty_cash.refill(c, req.user, report, voucher_no=req.text('voucher_no', 'CV number', limit=cash_out.MAX_VOUCHER_NO),
                                 check_no=req.text('check_no', 'Check number', limit=cash_out.MAX_CHECK_NO, required=False),
                                 paid_on=req.date('paid_on', 'Date'), paid_to=req.text('paid_to', 'Paid to', limit=cash_out.MAX_TEXT))
    except UserError as error:
        values = {name: req.form.get(name, '') for name in ('voucher_no', 'check_no', 'paid_on', 'paid_to')}
        raise ShowPage('Replenishment report', _report_body(req, found, values, str(error)), active='accounting', status=400) from None
    if not done:
        return Redirect(target, ('info', 'This report was already refilled or cancelled.'))
    return Redirect(HOME, ('success', f"The petty cash was refilled with {format_pesos(report['amount_cents'])}."))


@route('POST', f'{HOME}/reports/{{id}}/cancel', roles=ACCOUNTING_ROLES, reason=True)
def cancel_report(req, c):
    report = _load(req, c)[0]
    target = f"{HOME}/reports/{report['id']}"
    if report['status'] == 'filled' and req.user['role'] != 'admin':
        raise UserError('This report is already refilled. Only an administrator can cancel it.')
    if not petty_cash.cancel(c, req.user, report, req.text('reason', 'Reason', limit=ui.REASON_MAX)):
        return Redirect(target, ('info', 'This report was already cancelled.'))
    return Redirect(REPLENISH_CRUMB[1], ('success', f"Report {report['report_no']} was cancelled. Its vouchers are waiting for another report."))


@route('GET', f'{HOME}/reports/{{id}}/print', roles=ACCOUNTING_ROLES)
def print_report(req):
    report, lines, refill = _load(req)
    if not lines:
        raise NotFound('A cancelled report has nothing to print.')
    with db.connect() as c:
        settings = statements.office_settings(c)
    e, back = ui.esc, f"{HOME}/reports/{report['id']}"
    title = f"Report {report['report_no']}"
    rows = ''.join(f'<tr><td class="keep">{e(statements.long_date(line["paid_on"]))}</td><td class="keep">{e(line["voucher_no"])}</td>'
                   f'<td>{e(line["paid_to"])}</td><td>{e(line["particulars"])}</td><td class="num">{_figure(line["amount_cents"])}</td></tr>' for line in lines)
    summary = [('Petty cash fund', _figure(report['fund_cents'])), ('Total to replenish', _figure(report['amount_cents'])),
               ('CV number', refill['voucher_no'] if refill else ''), ('Check number', refill['check_no'] if refill else '')]
    signatures = ''.join(f'<div><p>{words}</p><p class="dc-line">&nbsp;</p></div>' for words in SIGNED_BY)
    toolbar = (f'<div class="doc-toolbar no-print">{ui.crumbs([CRUMB, REPLENISH_CRUMB, (title, back), "Print"])}'
               '<button class="btn btn-primary" type="button" data-print>Print</button>'
               f'<a class="btn btn-secondary" href="{e(back)}">Back</a></div>')
    sheet = f"""<section class="doc pc-sheet"><header class="dc-head"><p class="soa-org-name">{e(settings['association_name'])}</p>
<h1>Petty cash replenishment report</h1><p>{title}, {e(statements.long_date(report['made_on']))}</p></header>
<table class="rs-table dc-table"><thead><tr><th>Date</th><th>PCV no.</th><th>Paid to</th><th>What for</th><th class="num">Amount</th></tr></thead>
<tbody>{rows}<tr class="dc-total"><td colspan="4">Total</td><td class="num">{_figure(report['amount_cents'])}</td></tr></tbody></table>
<table class="dc-table pc-summary"><tbody>{''.join(f'<tr><td>{e(words)}</td><td class="num">{e(value)}</td></tr>' for words, value in summary)}</tbody></table>
<div class="dc-foot">{signatures}</div></section>"""
    return Response(200, ui.document('Petty cash replenishment report', ui.raw(toolbar + sheet)).encode('utf-8'))


def _figure(cents):
    return format_pesos(cents).lstrip('₱')


def _load(req, c=None):
    """(report, its petty cash lines, the CV that refilled it or None); 404 for an unknown one."""
    if c is None:
        with db.connect() as c:
            return _load(req, c)
    report = petty_cash.report_of(c, req.params['id'])
    if report is None:
        raise NotFound('That replenishment report was not found.')
    return report, petty_cash.lines_of(c, report), petty_cash.refill_of(c, report)


def _again(req, tab, values, error):
    """The same page with what was typed and what is wrong: never a dead end (rolled back, form key unused)."""
    return ShowPage('Petty cash', _page_body(req, tab, values, str(error)), active='accounting', status=400)


def _by_voucher(rows):
    """The lines grouped into the vouchers they were saved as, in the order given."""
    vouchers = {}
    for row in rows:
        vouchers.setdefault((row['voucher_no'], row['created_at']), []).append(row)
    return list(vouchers.values())


def _status_pill(status):
    return ui.pill(petty_cash.STATUS_WORDS[status], {'requested': 'warn', 'filled': 'success', 'cancelled': 'neutral'}[status])
