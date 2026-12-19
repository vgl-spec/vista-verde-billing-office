"""Cashier, payment list, voids (and bringing a voided payment back) and bill cancellation."""
import itertools
import json
import math
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from urllib.parse import urlencode

from .. import NeedsConfirm, UserError, alerts, audit, billing, cash_drawer, cash_out, cashier, db, funds, ledger, payment_details, receipts, spoiled, statements, ui
from ..http import DATE_PATTERN, HttpError, NotFound, Redirect, Response, ShowPage, route
from ..money import format_pesos, format_reading, parse_pesos, parse_reading
from ..receipts import allocate  # noqa: F401 - part of this module's API (tests, reports)
from .accounts import LISTED, dues_month_fields, load_phases, office_notes, phase_field, search_clause
from . import cycle, drawer
from .signatures import signature_url

CASHIER_ROLES = ('admin', 'staff', 'cashier')
ADMIN_ONLY = ('admin',)
METHODS = receipts.METHOD_LABELS
# What the cashier can choose now. "Other" was dropped (office, 2026-11-26); older payments still show it.
OFFERED_METHODS = {key: label for key, label in METHODS.items() if key != 'other'}
SEARCH_RESULTS = 20
_misc_lists = itertools.count(1)
PAGE_SIZE = 50
MAX_RECEIPT_LENGTH = 30
CASHIER_CRUMB = ('Cashier', '/payments/cashier')
PAYMENTS_CRUMB = ('Payments', '/payments')
# Water bills, monthly dues and miscellaneous are separate transactions, each with its own receipt (office request
# 2026-11-24). Keys are ledger purposes: the money pays only that kind of charge. On the homeowner's card each is a tick
# box, so any of them can be paid in one save (Jorell, 2026-12-14).
PAY_PURPOSES = {'bill': 'Water Bills', 'dues': 'Monthly Dues', 'misc': 'Miscellaneous'}
# What a link to the card can have ticked (`tab=`); '' ticks what is owed.
TICKED_BY_TAB = {'bill': ('bill',), 'both': ('bill', 'dues'), 'dues': ('dues',), 'misc': ('misc',)}
# The papers offered for each, the first one chosen. Water bills always get the pre-printed Water Management Official
# Receipt. Dues and fees (Jorell, 2026-12-04): the Acknowledgement Receipt first (his choice on 2026-12-05), the OR or
# the handwritten Service Invoice; the AR is no longer our A4 page but printed with the water receipt's layout, like the OR.
CASHIER_FEES = tuple(kind for kind in ledger.MISC_KINDS if kind != ledger.GATE and kind not in ledger.OLD_MISC_KINDS)
TAB_RECEIPTS = {'bill': ('OR',), 'dues': ('AR', 'OR', 'SI'), 'misc': ('AR', 'OR', 'SI')}
HANDWRITTEN = 'SI'
# What a person can confirm at the window (NeedsConfirm.code) -> the note the office finds on To settle, '' when the
# payment needs nothing more done.
CONFIRMABLE = {
    'over': '', 'years': '', 'excel_days': '', 'twin': 'The same number is also recorded on another kind of receipt. Check that it is not one receipt typed twice.',
    'dues_twin': 'The same dues receipt number is also recorded on another kind of receipt. Check that it is not one receipt typed twice.',
    'number': 'The receipt number was already used, so a letter was added. Check which payment really has the number.',
    'dues_number': 'The dues receipt number was already used, so a letter was added. Check which payment really has the number.',
    'spoiled': 'This receipt was recorded as spoiled, then paid. The spoiled entry was taken back: check the paper receipt.',
    'dues_spoiled': 'This dues receipt was recorded as spoiled, then paid. The spoiled entry was taken back: check the paper receipt.',
    'misc_twin': 'The same miscellaneous receipt number is also recorded on another kind of receipt. Check that it is not one receipt typed twice.',
    'misc_number': 'The miscellaneous receipt number was already used, so a letter was added. Check which payment really has the number.',
    'misc_spoiled': 'This miscellaneous receipt was recorded as spoiled, then paid. The spoiled entry was taken back: check the paper receipt.',
    'late': 'Saved after the drawer of its day was closed. That day’s closing shows the difference.',
    'unopened': 'Saved before the drawer of the day was opened. Its cash must not be in the opening count.',
}
DUPLICATE_MARKS = ('-B', '-C', '-D', '-E', '-F', '-G', '-H')
MAX_TOGETHER = 4   # receipts the done page shows together (one press saves the water receipt and its dues receipt)
MAX_CARRIED_FIELDS = 100   # every box of the three ticked together, with the answers already given
PAID_WORDS = {'bill': 'water', 'dues': 'monthly dues', 'misc': 'miscellaneous'}
PURPOSE_SHORT = {'bill': 'Water bill', 'dues': 'Dues', 'misc': 'Misc', '': 'Balance'}
# Sortable columns of the paged lists: column index -> public key, and key -> SQL (whitelists).
PAYMENT_SORT_COLUMNS = {0: 'date', 1: 'receipt', 2: 'name', 3: 'account', 5: 'method', 6: 'amount', 7: 'status'}
PAYMENT_ORDER = {'date': 'p.paid_on', 'receipt': 'p.receipt_no', 'name': 'LOWER(a.name)', 'account': 'a.account_no',
                 'method': 'p.method', 'amount': 'p.amount_cents', 'status': 'p.status'}
PAYMENT_STATUS = {'all': 'Posted and voided', 'posted': 'Posted', 'voided': 'Voided'}
# The reports link a total to the receipts behind it (Jorell, 2026-12-11: "pag click gusto makita").
PAID_FOR_FUNDS = {'all': 'Anything', **funds.FUNDS}
FEE_KINDS = {'all': 'Any kind of fee', **funds.FEE_KINDS}


# --- cashier ---------------------------------------------------------------------------------------

@route('GET', '/payments/cashier', roles=CASHIER_ROLES)
def cashier_page(req):
    search = req.query.get('q', '').strip()[:80]
    account_id = req.query.get('account', '').strip()
    with db.connect() as c:
        if req.query.get('walkin') == 'yes':
            _, banner = drawer.cashier_banner(c)
            return req.page('Cashier', ui.join([banner, _walk_in_card(req, c)]), active='payments', live=('payments',))
        if req.query.get('walkin') == 'later':
            _, banner = drawer.cashier_banner(c)
            tab = req.list_filter('tab', PAY_PURPOSES, default='bill')
            return req.page('Cashier', ui.join([banner, _name_later_card(req, c, tab)]), active='payments')
        if account_id:
            tab = req.list_filter('tab', ('', *TICKED_BY_TAB), default='')
            account = c.one('SELECT * FROM accounts WHERE id = ? AND is_hidden = 0', (account_id,))
            if account is None:
                raise NotFound('That homeowner was not found.')
            _, banner = drawer.cashier_banner(c)
            return req.page('Cashier', ui.join([banner, _account_card(req, c, account, tab)]), active='payments',
                            live=('ledger_entries', 'payments', 'bills', 'accounts'))
        state, banner = drawer.cashier_banner(c)
        if state == drawer.NOT_OPENED and not search:
            # The day starts here (office, 2026-11-25): confirm the date, count the opening cash, then take payments.
            start = ui.join([ui.heading('Cashier', 'Start the day first: confirm the date and count the opening cash.'),
                             drawer.start_card_for_cashier(c)])
            return req.page('Cashier', start, active='payments')
        results = []
        if search:
            where, params = search_clause(search)
            results = c.all(
                'SELECT a.id, a.account_no, a.name, a.address, a.status, COALESCE(SUM(l.amount_cents), 0) AS balance_cents '
                f'FROM accounts a LEFT JOIN ledger_entries l ON l.account_id = a.id{where} AND {LISTED} '
                'GROUP BY a.id, a.account_no, a.name, a.address, a.status ORDER BY a.name LIMIT ?', params + (SEARCH_RESULTS,))
    search_form = ui.join([
        ui.raw('<form class="form cashier-search" method="get" action="/payments/cashier">'),
        ui.field('Who is paying? Type a name, account number or address', 'q', type='search', value=search,
                 attrs='autofocus autocomplete="off"'),
        ui.raw('<div class="form-actions"><button class="btn btn-primary" type="submit">Find homeowner</button></div></form>'),
    ])
    rows = [[ui.copyable(r['account_no']),
             ui.copyable(r['name'], ui.raw(f'<a href="/payments/cashier?account={ui.esc(r["id"])}">{ui.esc(r["name"])}</a>')), r['address'],
             ui.money(r['balance_cents']), ui.button_link(f'/payments/cashier?account={r["id"]}', 'Take payment')] for r in results]
    parts = [ui.heading('Cashier', 'Find the homeowner, then record the payment and the receipt you gave.',
                        actions=_other_payers()), banner, search_form]
    if search:
        parts.append(ui.table(['Account', 'Name', 'Address', 'Balance', ''], rows, empty='Nobody matches that search. Check the spelling.',
                              numeric_cols=(3,), keys=[r['id'] for r in results]))
        if not results:
            parts.append(ui.notice('Is the payer not in the system yet, or is there no time to look? Take the payment now and name the homeowner '
                                   'later.', action=ui.button_link('/payments/cashier?walkin=later', 'Name to follow')))
    return req.page('Cashier', ui.join(parts), active='payments')


def _other_payers():
    return ui.join([ui.button_link('/payments/cashier?walkin=later', 'Name to follow', kind='secondary'),
                    ui.button_link('/payments/cashier?walkin=yes', 'Payer is not a homeowner', kind='secondary'),
                    ui.button_link('/payments/spoiled', 'Spoiled receipt', kind='secondary')])


def _account_card(req, c, account, tab):
    entries = cashier.account_entries(c, account['id'])
    aging = ledger.fifo_open_charges(entries)
    balance = sum(e['amount_cents'] for e in entries)
    current = cashier.statement_period(c)
    rate = int(statements.office_settings(c)['dues_cents'])
    last = c.one("SELECT period, total_cents, prior_balance_cents, due_on FROM bills "
                 "WHERE account_id = ? AND status = 'issued' ORDER BY period DESC, issued_on DESC LIMIT 1", (account['id'],))
    last_text = '—'
    if last:
        last_text = (f"{statements.month_label(last['period'])} · "
                     f"{ui.money(last['prior_balance_cents'] + last['total_cents'])} due {statements.long_date(last['due_on'])}")
    balance_note = 'Amount owed' if balance > 0 else 'Paid ahead (credit)' if balance < 0 else 'Nothing owed'
    prepaid = cashier.prepaid_through(c, account['id'])  # dues paid before the system, in the Excel days
    paid_through = max(dues_paid_through(entries, aging), prepaid)
    owed = {purpose: sum(ch.open_cents for ch in aging.open_charges if ch.purpose == purpose) for purpose in PAY_PURPOSES}
    water = cashier.water_owed(aging, current)
    takes_water = cashier.takes_water_payment(c, account['id'], owed['bill'])
    takes_dues = cashier.takes_dues_payment(c, account['id'], owed['dues'])
    ticked = TICKED_BY_TAB[tab or ('both' if owed['dues'] > 0 else 'bill')]
    if not takes_water and 'bill' in ticked:
        ticked = ('dues',)
    if not takes_dues and 'dues' in ticked:
        ticked = ('bill',)
    start = cashier.dues_start(c, account['id'])
    # The dues receipt taken with a water bill is the handwritten one, dues alone start on the AR (Jorell, 2026-12-05).
    dues_paper = HANDWRITTEN if 'bill' in ticked else TAB_RECEIPTS['dues'][0]
    sections = {
        'bill': lambda: [_water_fields(water, current), _receipt_fields(c, 'bill')],
        'dues': lambda: [_dues_range_fields(c, entries, aging, rate, start, paid_through, prepaid), _dues_amount_field(),
                         _receipt_fields(c, 'dues', name='dues_', paper=dues_paper)],
        'misc': lambda: [_misc_fields(), _receipt_fields(c, 'misc', name='misc_')]}
    offered = [purpose for purpose in PAY_PURPOSES if {'bill': takes_water, 'dues': takes_dues}.get(purpose, True)]
    prefill = _check_prefill(req)
    fields = [hidden('account_id', account['id']), _pay_ticks(offered, ticked, owed),
              *(_pay_section(purpose, sections[purpose]()) for purpose in offered),
              _check_left_notice(c, prefill), _paid_fields(prefill), _total_line()]
    open_charges = aging.open_charges
    open_rows = [[ledger.WATER_PARTS[ledger.water_part(ch, current)] if ch.purpose == 'bill' else PAY_PURPOSES[ch.purpose],
                  statements.describe_open_charge(ch), ui.money(ch.open_cents)] for ch in open_charges]
    facts = [*([('Last statement', last_text)] if takes_water else [('Water from the HOA', 'No: monthly dues and misc only')]),
             ('Status', account['status'].title()),
             ('Monthly dues paid through', statements.month_label(statements.dues_month(paid_through)) if paid_through else 'No dues paid yet')
             if takes_dues else ('Monthly dues', 'No: water bill only')]
    return ui.join([
        ui.heading(account['name'], f"Account {account['account_no']} · {account['address']}",
                   actions=ui.button_link('/payments/cashier', 'Different homeowner', kind='secondary'), crumbs=[CASHIER_CRUMB, account['name']]),
        office_notes(account), _unissued_notice(c, account),
        ui.figures([('Balance', str(ui.money(abs(balance))), balance_note)]
                   + [(label, str(ui.money(water[part]))) for part, label in ledger.WATER_PARTS.items()
                      if takes_water and (water[part] or part in ('current', 'previous', 'old'))]
                   + [('Monthly dues', str(ui.money(owed['dues'])))]),
        ui.facts(facts),
        ui.well(ui.form('/payments/cashier', req.user['csrf'], ui.join(fields), 'Save payment', attrs='data-sum')),
        ui.section('Still unpaid (oldest first)',
                   ui.table(['Column', 'Charge', 'Unpaid'], open_rows, empty='Nothing is unpaid here.', numeric_cols=(2,),
                            keys=[ch.entry_id for ch in open_charges]),
                   lead='Each box pays only the charges of its own column, oldest first.'),
        ui.section('Leave a note for the office', note_form(req, account_id=account['id']),
                   lead='Something to put right later. It stays on Cashier > To settle until it is done.'),
    ])


def _pay_ticks(offered, ticked, owed):
    """What is being paid: one tick box each (Jorell, 2026-12-14: "check box na lang na pipiliin ano babayaran sa tatlo")."""
    boxes = [ui.checkbox(PAY_PURPOSES[purpose] + (f', {format_pesos(owed[purpose])} owed' if owed[purpose] > 0 else ''), f'pay_{purpose}',
                         checked=purpose in ticked) for purpose in offered]
    return ui.join([ui.raw('<fieldset class="pay-ticks" data-tick-one><legend>What is being paid? Tick each one.</legend>'), *boxes, ui.raw('</fieldset>')])


def _pay_section(purpose, fields):
    """The boxes of one of the three, open while its box is ticked (app.js setupPaySum switches the hidden ones off)."""
    return ui.join([ui.raw(f'<section class="pay-section" data-if="pay_{purpose}"><h2 class="grid-title">{ui.esc(PAY_PURPOSES[purpose])}</h2>'),
                    *fields, ui.raw('</section>')])


def note_form(req, *, account_id='', payment_id=''):
    return ui.form('/payments/to-settle/notes', req.user['csrf'],
                   ui.join([hidden('account_id', account_id), hidden('payment_id', payment_id), ui.field('Note', 'words', attrs=f'maxlength="{cashier.MAX_NOTE}" autocomplete="off"')]), 'Leave the note')


def _unissued_notice(c, account):
    """The bill is not issued yet, but the payer is here: say what it will be and that the money is kept for it."""
    period = cashier.statement_period(c)
    if not cashier.is_bill_waiting(c, account['id'], period):
        return ''
    month = statements.month_label(period)
    why = ('its type (residential or commercial) is not checked yet' if account['type_check']
           else 'it is waiting in Reading & SOA > Bills and statements')
    return ui.notice(f'The {month} bill of this homeowner is not issued yet: {why}. Take the payment anyway: what is typed under Current bill '
                     f'and System loss is kept for the {month} bill and pays it the moment it is issued. {_estimate(c, account, period)}', 'warn')


def _estimate(c, account, period):
    """What the month's bill will be, worked out from the reading: for each rate while the type is not checked."""
    reading = c.one('SELECT previous, present, old_meter_used FROM readings WHERE account_id = ? AND period = ?', (account['id'], period))
    try:
        rates = billing.plan_config(cycle.plan_for(c, period))
        kinds = billing.CATEGORIES if account['type_check'] else (account['category'],)
        bills = [(kind, billing.calculate_reading(reading, rates, kind)) for kind in kinds]
    except UserError:  # no rate for the month, or a reading that cannot be worked out: the payment is taken without a guide
        return ''
    loss = cycle.system_loss_line(bills[0][1].usage, billing.period_bulk_rates(c, period))
    words = ' or '.join(f'{format_pesos(bill.water_cents)} if {kind}' if len(bills) > 1 else format_pesos(bill.water_cents) for kind, bill in bills)
    return f'By its reading the water will be {words}' + (f", plus system loss {format_pesos(loss['amount_cents'])}." if loss else '.')


def _water_fields(owed, current, *, with_owed=True):
    """One box per column of the office's receipt. Amounts shown are a guide: the server works out every peso again."""
    previous = statements.add_months(current, -1)
    hints = {'current': statements.month_label(current), 'previous': statements.month_label(previous),
             'old': f'before {statements.month_label(previous)}', 'system_loss': 'any month', 'penalty': 'any month'}
    boxes = [ui.field(label, f'amount_{part}', value=format_pesos(owed[part]) if owed[part] > 0 else '', required=False,
                      hint=hints[part] + (f': {format_pesos(owed[part])} owed' if with_owed else ''), attrs='inputmode="decimal" autocomplete="off" data-sum-pesos')
             for part, label in ledger.WATER_PARTS.items()]
    return ui.join([ui.raw('<div class="pay-parts">'), *boxes, ui.raw('</div>')])


def _dues_range_fields(c, entries, aging, rate, start, paid_through, prepaid=''):
    """From and To: the months the dues receipt names, both counted (Jorell, 2026-12-04), in one year (2026-12-05). They
    are month calendars of dues months, as the office names them (the statement of November collects October's dues). The
    summary follows the choice in the browser; the server works the months and the amount out again on save."""
    offered = cashier.dues_periods_offered(c)
    first, last = (min(max(period, offered[0]), offered[-1]) for period in cashier.default_dues_range(entries, start, prepaid))
    costs = cashier.dues_month_costs(entries, offered, rate, prepaid) if rate > 0 else dict.fromkeys(offered)
    costs_by_month = {statements.dues_month(period): cost for period, cost in costs.items()}
    with_months = sum(ch.open_cents for ch in aging.open_charges if ch.purpose == 'dues' and ch.kind == 'dues' and ch.period)
    without_months = cashier.dues_owed(aging) - with_months
    hint = (f"{format_pesos(rate)} a month · "
            + (f"paid through {statements.month_label(statements.dues_month(paid_through))}" if paid_through else 'none paid yet')
            + '. From starts at the oldest month not paid. From and To are in the same year: the next year is another receipt.')
    if without_months > 0:
        hint += (f' {format_pesos(without_months)} of dues brought from the Excel statements has no months: pay it with '
                 '"Or another dues amount".')
    return ui.join([
        ui.raw(f"<div class=\"pay-parts\" data-dues-range data-dues-costs='{json.dumps(costs_by_month)}'>"),
        *dues_month_fields(offered, first, last, hint),
        ui.raw('<p class="pay-total">Months paid: <output data-dues-summary>—</output></p></div>')])


def _dues_amount_field():
    return ui.field('Or another dues amount', 'dues_amount', required=False, attrs='inputmode="decimal" autocomplete="off" data-sum-dues',
                    hint='Only when it is not whole months: part of a month, or the amount on the receipt. It starts at the month in From.')


def _total_line():
    return ui.raw('<p class="pay-total">Total to receive: <output data-sum-total>—</output></p>')


def _paid_fields(prefill=None):
    """`prefill` is the check the cashier is recording the rest of (`_check_prefill`); empty for a new payment."""
    prefill = prefill or {}
    return ui.join([ui.field('Date paid', 'paid_on', type='date', value=db.today()),
                    ui.select('How was it paid?', 'method', list(OFFERED_METHODS.items()), value=prefill.get('method', 'cash')),
                    _method_detail_fields(prefill), ui.remarks()])


def _method_detail_fields(prefill):
    """Shown only for the methods that need them (app.js `data-if="method=..."`); the server checks them again."""
    text = f'maxlength="{payment_details.MAX_TEXT}" autocomplete="off"'
    return ui.join([
        ui.raw('<div data-if="method=check,bank">'),
        ui.field('Bank', 'bank', value=prefill.get('bank', ''), hint='The bank of the check, or the bank the money was sent to.',
                 attrs=text + ' placeholder="e.g. BDO, BPI"'),
        ui.raw('</div><div data-if="method=check">'),
        ui.field('Account number on the check', 'bank_account_no', value=prefill.get('bank_account_no', ''), attrs=text),
        ui.raw('</div><div data-if="method=check,bank,gcash">'),
        ui.field('Check number or reference number', 'reference_no', value=prefill.get('reference_no', ''), attrs=text,
                 hint='Check: the number printed on the check. GCash or bank transfer: the reference number of the transfer.'),
        ui.raw('</div><div data-if="method=check">'),
        ui.field('Date on the check', 'check_date', type='date', required=False, value=prefill.get('check_date', ''),
                 hint='Only when it is not the date paid, for example a post-dated check.'),
        ui.field('Amount of the check', 'check_amount', required=False, value=prefill.get('check_amount', ''),
                 attrs='inputmode="decimal" autocomplete="off"',
                 hint='Leave empty when the check pays only this receipt. Type the whole check when it also pays another receipt '
                      '(for example water and dues).'),
        ui.raw('</div>')])


CHECK_PREFILL_FIELDS = ('bank', 'bank_account_no', 'reference_no', 'check_date', 'check_amount')


def _check_prefill(req):
    """The check of "Record the rest of this check", read from the query (method=check plus CHECK_PREFILL_FIELDS). Only
    fills the boxes: every value is shown in the form, and the save checks it all again. Anything that does not read
    as a value of its box is left out."""
    if req.query.get('method') != 'check':
        return {}
    prefill = {'method': 'check'}
    for name in CHECK_PREFILL_FIELDS:
        value = ' '.join(req.query.get(name, '').split())
        if not value:
            continue
        if name == 'check_date' and not (DATE_PATTERN.fullmatch(value) and _is_real_date(value)):
            continue
        if name == 'check_amount':
            try:
                cents = parse_pesos(value)
            except UserError:
                continue
            value = f'{cents // 100}.{cents % 100:02d}'
        if len(value) <= payment_details.MAX_TEXT:
            prefill[name] = value
    return prefill


def _is_real_date(text):
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _check_left_notice(c, prefill):
    """Above the form of "Record the rest of this check": how much of the check is still to record."""
    if not prefill.get('reference_no') or not prefill.get('check_amount'):
        return ''
    recorded = sum(p['amount_cents'] for p in cashier.same_check_payments(c, prefill.get('bank_account_no', ''), prefill['reference_no']))
    left = parse_pesos(prefill['check_amount']) - recorded
    if left <= 0:
        return ui.notice(f"Check no. {prefill['reference_no']} is fully recorded.", 'warn')
    return ui.notice(f"Check no. {prefill['reference_no']}: {format_pesos(left)} of {format_pesos(parse_pesos(prefill['check_amount']))} "
                     'is still to record. The check details are filled in.')


def _typed_payment_details(req, method):
    typed_day = req.form.get('check_date', '').strip()
    check_date = req.date('check_date', 'Date on the check') if method == 'check' and typed_day else ''
    return payment_details.clean(method, bank=req.form.get('bank', ''), bank_account_no=req.form.get('bank_account_no', ''),
                                 reference_no=req.form.get('reference_no', ''), check_date=check_date,
                                 remarks=req.form.get('reason', ''), check_amount_cents=_typed_check_amount(req, method))


def _typed_check_amount(req, method):
    """The amount written on the check, 0 when not typed (the payment's own amount is then used on save)."""
    typed = req.form.get('check_amount', '').strip()
    if method != 'check' or not typed:
        return 0
    try:
        cents = parse_pesos(typed)
    except UserError as problem:
        raise UserError(f'Amount of the check: {problem}') from None
    if cents <= 0:
        raise UserError('Amount of the check: type an amount above zero, or leave the box empty.')
    return cents


def _last_used(c, receipt_type, purpose):
    last = cashier.last_receipt_no(c, receipt_type, purpose)
    return f'Last one recorded: {last}.' if last else ''


def _receipt_fields(c, tab, *, name='', paper=''):
    """Water bills always use the pre-printed Official Receipt; dues and fees a pre-printed receipt (OR or AR, both printed
    with the water receipt's layout) or a handwritten Service Invoice."""
    allowed = TAB_RECEIPTS[tab]
    number_attrs = f'maxlength="{MAX_RECEIPT_LENGTH}" autocomplete="off"'
    paper = paper or allowed[0]
    last = _last_used(c, paper, tab)
    if len(allowed) == 1:
        return ui.field(f'{receipts.RECEIPT_TYPES[allowed[0]]} number', 'receipt_no', attrs=number_attrs,
                        hint=f'The number printed on the Water Management receipt. {last}'.strip())
    words = {'OR': 'Official Receipt (OR), printed on the pre-printed receipt',
             'AR': 'Acknowledgement Receipt (AR), printed on the pre-printed receipt', 'SI': 'Service Invoice (SI), handwritten'}
    return ui.join([ui.select('Receipt given', f'{name}receipt_type', [(key, words[key]) for key in allowed], value=paper),
                    ui.field('Receipt number', f'{name}receipt_no', hint=f'The number on the receipt you give. {last}'.strip(),
                             attrs=number_attrs)])


def _misc_fields():
    """Every kind of fee with an amount box of its own (Jorell, 2026-12-14: "tig box para alam kung ano need bayaran"), so one
    receipt can pay several. app.js asks for the details of a kind that needs them once its amount is typed."""
    lists = f'misc{next(_misc_lists)}'   # the cashier page can hold this block twice (homeowner tab, walk-in card)
    datalists = ''.join(f'<datalist id="{lists}-{kind}">' + ''.join(f'<option value="{ui.esc(word)}"></option>' for word in words)
                        + '</datalist>' for kind, words in cashier.MISC_SUGGESTIONS.items())
    return ui.join([
        ui.raw('<p><strong>What is paid? Type each amount in its own box.</strong></p>'),
        ui.table(['For', 'Which one', 'Amount paid'], [_misc_row(kind, lists) for kind in CASHIER_FEES], numeric_cols=(2,), fixed_order=True),
        ui.raw(f'<p class="hint">Leave the rest empty. The gate collection is entered under Accounting &gt; Gate collection, not here.</p>{datalists}')])


def _misc_row(kind, lists):
    label = ui.esc(ledger.MISC_KINDS[kind])
    suggestions = cashier.MISC_SUGGESTIONS.get(kind)
    details = ''.join([f' list="{lists}-{kind}" placeholder="e.g. {ui.esc(suggestions[0])}"' if suggestions else '',
                       ' data-fee-needs-details' if kind in cashier.MISC_NEEDS_DETAILS else ''])
    return [ledger.MISC_KINDS[kind],
            ui.raw(f'<input class="grid-text" type="text" name="misc_details_{kind}" maxlength="{cashier.MAX_MISC_DETAILS}" autocomplete="off" '
                   f'aria-label="{label}, which one"{details}>'),
            ui.raw(f'<input class="grid-input" type="text" name="misc_amount_{kind}" inputmode="decimal" autocomplete="off" maxlength="14" '
                   f'aria-label="{label}, amount paid" data-sum-pesos data-fee="{kind}">')]


def _walk_in_card(req, c):
    """Taking money from somebody who is not a homeowner: miscellaneous only, under the name typed."""
    fields = ui.join([
        ui.raw('<input type="hidden" name="walkin" value="yes"><input type="hidden" name="purpose" value="misc">'),
        ui.field('Name of the payer', 'payer_name', attrs=f'maxlength="{cashier.MAX_PAYER_NAME}" autocomplete="off" autofocus'),
        _misc_fields(), _total_line(), _receipt_fields(c, 'misc'), _paid_fields()])
    return ui.join([
        ui.heading('Payer is not a homeowner', 'Court, pool and hall rentals and other fees. Nothing is added to any homeowner’s account.',
                   actions=ui.button_link('/payments/cashier', 'Payer is a homeowner', kind='secondary'),
                   crumbs=[CASHIER_CRUMB, 'Not a homeowner']),
        ui.well(ui.form('/payments/cashier', req.user['csrf'], fields, 'Save miscellaneous payment', attrs='data-sum'))])


def _name_later_card(req, c, tab):
    """Amounts first, names later (peak hours): the receipt counts today and waits on To settle for its homeowner."""
    tabs = ui.tabs([{'label': label, 'href': '/payments/cashier?' + urlencode({'walkin': 'later', 'tab': key}), 'current': key == tab}
                    for key, label in PAY_PURPOSES.items()])
    if tab == 'bill':
        what = _water_fields(dict.fromkeys(ledger.WATER_PARTS, 0), cashier.statement_period(c), with_owed=False)
    elif tab == 'dues':
        what = ui.field('Dues paid', 'dues_amount', attrs='inputmode="decimal" autocomplete="off"')
    else:
        what = _misc_fields()
    fields = ui.join([
        ui.raw(f'<input type="hidden" name="walkin" value="later"><input type="hidden" name="purpose" value="{ui.esc(tab)}">'),
        _receipt_fields(c, tab), what, _total_line() if tab != 'dues' else '',
        ui.field('Name on the receipt', 'payer_name', required=False, attrs=f'maxlength="{cashier.MAX_PAYER_NAME}" autocomplete="off"'),
        ui.field('Phase, address or any other mark', 'later_note', required=False, hint='Whatever helps to find the homeowner afterwards.',
                 attrs=f'maxlength="{cashier.MAX_PAYER_NAME}" autocomplete="off"'),
        _paid_fields()])
    return ui.join([
        ui.heading('Name to follow', 'For peak hours, a receipt without a name, or a homeowner who is not in the system yet. The payment counts '
                                     'in today’s collections; choose its homeowner afterwards.',
                   actions=ui.join([ui.button_link('/payments/to-settle', 'Name them now', kind='secondary'),
                                    ui.button_link('/payments/cashier', 'Find a homeowner', kind='secondary')]),
                   crumbs=[CASHIER_CRUMB, 'Name to follow']),
        tabs, ui.well(ui.form('/payments/cashier', req.user['csrf'], fields, 'Save and take the next', attrs='data-sum'))])


def dues_paid_through(entries, aging):
    """The latest billing month whose dues are fully paid ('' when none)."""
    reversed_ids = {e['reverses_id'] for e in entries if e['reverses_id']}
    open_ids = {ch.entry_id for ch in aging.open_charges}
    paid = [e['period'] for e in entries if e['kind'] == 'dues' and e['period'] and e['id'] not in reversed_ids
            and e['id'] not in open_ids]
    paid += [e['period'] for e in entries if cashier.is_excel_dues_month(e) and e['id'] not in reversed_ids]
    return max(paid, default='')


@route('POST', '/payments/cashier', roles=CASHIER_ROLES)
def record_payment(req, c):
    try:
        return _record_payment(req, c)
    except NeedsConfirm as question:
        raise _ask(req, question) from None


def _ask(req, question):
    """Nothing is saved yet. The same entry comes back with the answer, so nothing has to be typed again."""
    carried = [(name, value) for name, value in req.form.items() if name not in ('csrf', 'key', f'ok_{question.code}')]
    if question.code not in CONFIRMABLE or len(carried) > MAX_CARRIED_FIELDS:
        return UserError(str(question))
    fields = ui.join(hidden(name, value) for name, value in carried + [(f'ok_{question.code}', 'yes')])
    account_id = req.form.get('account_id', '')
    back = '/payments/cashier?' + urlencode({'account': account_id} if account_id else {'walkin': req.form.get('walkin', '')})
    body = ui.join([
        ui.heading('Check this first', 'Nothing is saved yet.', crumbs=[CASHIER_CRUMB, 'Check this first']),
        ui.notice(str(question), 'warn'),
        ui.well(ui.form('/payments/cashier', req.user['csrf'], fields, 'It is right, save it',
                        secondary=ui.button_link(back, 'Go back and change it', kind='secondary')))])
    return ShowPage('Check this first', body, active='payments', status=200)


def method_detail_facts(payment):
    """(label, value) of the bank, check or reference number and remarks the payment has."""
    def shown(name):
        if name == 'check_date':
            return statements.long_date(payment[name])
        return ui.money(payment[name]) if name == 'check_amount_cents' else payment[name]
    return [(payment_details.label(payment['method'], name), shown(name)) for name in payment_details.COLUMNS if payment[name]]


def check_facts(c, payment):
    """Facts about the other receipts the same check paid, and what of it is not recorded yet (checks only)."""
    status = cashier.check_status(c, payment)
    if status is None:
        return []
    _, others, unrecorded = status
    facts = []
    if others:
        links = '; '.join(f'<a href="/payments/{ui.esc(p["id"])}">{ui.esc(receipts.receipt_label(p))}</a>, {ui.esc(str(ui.money(p["amount_cents"])))}'
                          for p in others)
        facts.append(('Also paid by this check', ui.raw(links)))
    if unrecorded:
        facts.append(('Not yet recorded from this check', ui.money(unrecorded)))
    return facts


def record_rest_link(c, payment):
    """The button that opens the cashier for the same homeowner with this check filled in, or None when all of the check is
    recorded (or it is not a check)."""
    status = cashier.check_status(c, payment)
    if status is None or not status[2] or payment['is_hidden']:
        return None
    query = {'account': payment['account_id'], 'method': 'check', 'bank': payment['bank'], 'bank_account_no': payment['bank_account_no'],
             'reference_no': payment['reference_no'], 'check_date': payment['check_date'],
             'check_amount': f'{status[0] // 100}.{status[0] % 100:02d}'}
    return ui.button_link('/payments/cashier?' + urlencode({k: v for k, v in query.items() if v}),
                          f'Record the rest of this check ({format_pesos(status[2])})')


def hidden(name, value):
    return ui.raw(f'<input type="hidden" name="{ui.esc(name)}" value="{ui.esc(value)}">')


@dataclass(frozen=True)
class _Paper:
    """One receipt of the press: what it pays, and how its boxes and its questions are named ('', 'dues_' or 'misc_')."""
    purpose: str
    type: str
    number: str
    prefix: str = ''


def _papers(req):
    """The receipts this press saves: one for each ticked box, or the one `purpose` of the pages without tick boxes (payer
    is not a homeowner, name to follow, and cashier pages opened before December 14, 2026)."""
    ticked = [purpose for purpose in PAY_PURPOSES if req.checkbox(f'pay_{purpose}')]
    if ticked and (req.form.get('walkin') or 'purpose' in req.form):
        raise UserError('This cashier page is out of date. Reload it and enter the payment again.')
    if ticked:
        return [_typed_paper(req, purpose, '' if purpose == 'bill' else f'{purpose}_') for purpose in ticked]
    if 'purpose' in req.form:
        purpose = req.choice('purpose', PAY_PURPOSES, 'payment type')
        papers = [_typed_paper(req, purpose, '')]
        if purpose == 'bill' and not req.form.get('walkin') and req.checkbox('with_dues'):
            papers.append(_Paper('dues', HANDWRITTEN, _typed_receipt_no(req, 'dues_receipt_no', 'Dues receipt number'), 'dues_'))
        return papers
    if 'pay_form' not in req.form and 'amount' in req.form:
        # A cashier page opened before the update had one amount box and an "OR number": it paid water bills with an OR.
        return [_Paper('bill', 'OR', _typed_receipt_no(req, 'receipt_no', 'Receipt number'))]
    raise UserError('Tick what is being paid: Water Bills, Monthly Dues or Miscellaneous.')


def _typed_paper(req, purpose, prefix):
    allowed = TAB_RECEIPTS[purpose]
    # A one-paper section sends no choice; any other paper (e.g. an AR for water) is refused.
    is_only_paper = len(allowed) == 1 and f'{prefix}receipt_type' not in req.form
    receipt_type = allowed[0] if is_only_paper else req.choice(f'{prefix}receipt_type', allowed, 'receipt')
    label = f'{PAY_PURPOSES[purpose]}: receipt number' if prefix else 'Receipt number'
    return _Paper(purpose, receipt_type, _typed_receipt_no(req, f'{prefix}receipt_no', label), prefix)


def _typed_receipt_no(req, field, label):
    return cashier.typed_number(req.text(field, label, limit=MAX_RECEIPT_LENGTH))


def _record_payment(req, c):
    papers = _papers(req)
    paid_on = req.date('paid_on', 'Date paid')
    method = req.choice('method', OFFERED_METHODS, 'payment method')
    details = _typed_payment_details(req, method)
    who = req.form.get('walkin', '')
    if who not in ('', 'yes', 'later'):
        raise UserError('That kind of payer is not known. Reload the page and try again.')
    payer_name = req.text('payer_name', 'Name of the payer', limit=cashier.MAX_PAYER_NAME, required=who == 'yes') if who else ''
    if who == 'yes' and papers[0].purpose != 'misc':
        raise UserError('A payer who is not a homeowner can only make a miscellaneous payment.')
    confirmed = {code for code in CONFIRMABLE if req.checkbox(f'ok_{code}')}

    if who == 'yes':
        account = cashier.walk_in_account(c, req.user)
    elif who == 'later':
        account = cashier.name_later_account(c, req.user)
    else:
        account = c.one('SELECT id, name, account_no FROM accounts WHERE id = ? AND is_hidden = 0', (req.form.get('account_id', ''),))
        if account is None:
            raise UserError('Choose the homeowner again; that account was not found.')
        if papers[0].purpose == 'bill' and not cashier.takes_water_payment(c, account['id'], cashier.still_owed(c, account['id'], 'bill')):
            raise UserError(f"{account['name']} has no water from the HOA: take the payment on Monthly Dues or Miscellaneous. If they do "
                            'have water, set "Water from the HOA" to Yes on their page first.')
        if any(paper.purpose == 'dues' for paper in papers) and not cashier.takes_dues_payment(c, account['id'], cashier.still_owed(c, account['id'], 'dues')):
            raise UserError(f"{account['name']} has no monthly dues: take the payment on Water Bills or Miscellaneous. If they do pay dues, "
                            'the office presses “Charge monthly dues” on their page first.')
    first = papers[0]
    recorded = _recorded_already(c, first.type, first.number, account, payer_name)
    if recorded:
        # A second payment would only hide the first one; show the recorded receipt instead.
        return Redirect(f'/payments/{recorded}', ('warn', f'{first.type} {first.number} is already recorded, shown below. '
                                                          'Nothing new was saved.'))
    _check_two_papers(papers)
    numbers = {paper: _number_to_use(c, req.user, paper.type, paper.number, f'{paper.prefix}number', confirmed) for paper in papers}
    for paper in papers:
        if paper.purpose != 'bill':
            _check_twin(c, paper.type, paper.number, f'{paper.prefix}twin', confirmed)

    is_settled = bool(confirmed & {'late', 'unopened'})
    # One press, one check: with no amount of the check typed, the check is what all its receipts took together.
    is_shared_check = len(papers) > 1 and method == 'check' and details.reference_no and not details.check_amount_cents
    saved = []   # [(paper, payment id)]
    for paper in papers:
        receipt = cashier.Receipt(paper.type, numbers[paper], paid_on, method, payer_name, is_settled, details,
                                  shares_check_with=saved[0][1] if is_shared_check and saved else '')
        saved.append((paper, _record_paper(req, c, who, account, paper, receipt, confirmed)))
    payment_ids = [payment_id for _, payment_id in saved]
    if is_shared_check:
        cashier.join_check(c, payment_ids, details)
    own_codes = {f'{paper.prefix}{word}' for paper in papers[1:] for word in ('number', 'twin', 'spoiled')}
    _leave_notes(req, c, payment_ids[0], confirmed - own_codes)
    for paper, payment_id in saved[1:]:
        _leave_notes(req, c, payment_id, confirmed & {f'{paper.prefix}{word}' for word in ('number', 'twin', 'spoiled')})

    amounts = {paper: ui.money(c.scalar('SELECT amount_cents FROM payments WHERE id = ?', (payment_id,))) for paper, payment_id in saved}
    if who == 'later':
        return Redirect('/payments/cashier?' + urlencode({'walkin': 'later', 'tab': first.purpose}),
                        ('success', f'{first.type} {numbers[first]}, {amounts[first]}, saved. Choose its homeowner later on Cashier > To settle.'))
    target = f'/payments/{payment_ids[0]}/done' + (f"?with={','.join(payment_ids[1:])}" if len(saved) > 1 else '')
    if len(saved) == 1:
        return Redirect(target, ('success', f"Payment of {amounts[first]} saved for {payer_name or account['name']}."))
    each = ' and '.join(f'{amounts[paper]} for {PAID_WORDS[paper.purpose]}' for paper in papers)
    return Redirect(target, ('success', f"{each} saved for {account['name']}."))


def _check_two_papers(papers):
    """Two receipts of one press with the same paper and number are one receipt typed twice."""
    seen = set()
    for paper in papers:
        written = (paper.type, paper.number.lstrip('0'))   # the pads print zeros in front that staff leave out
        if written in seen:
            raise UserError(f'{paper.type} {paper.number} is typed twice on this page. Water, monthly dues and miscellaneous each have their own receipt number.')
        seen.add(written)


def _record_paper(req, c, who, account, paper, receipt, confirmed):
    """Save one receipt of the press; returns the payment's id."""
    if who == 'later':
        return _record_name_later(req, c, paper.purpose, receipt)
    if paper.purpose == 'bill':
        return cashier.record_water(c, req.user, account, _typed_water_amounts(req, c, account), receipt, allow_over='over' in confirmed,
                                    settle_excel_days='excel_days' in confirmed)
    if paper.purpose == 'dues':
        return _record_dues_tab(req, c, account, receipt, confirmed)
    return cashier.record_misc(c, req.user, account, _typed_fees(req), receipt)


_NUMBER_SQL = ('SELECT p.id, p.account_id, p.status, p.receipt_no, p.amount_cents, p.paid_on, p.payer_name, '
               "COALESCE(NULLIF(p.payer_name, ''), a.name) AS name FROM payments p JOIN accounts a ON a.id = p.account_id "
               'WHERE p.receipt_type = ? AND p.receipt_no = ?')


def _recorded_already(c, receipt_type, number, account, payer_name):
    """The payment this very receipt already is (same payer), or None. Looks behind the marks too, so a confirmed entry
    that is sent again finds the payment it made."""
    for mark in ('', *DUPLICATE_MARKS):
        found = c.one(_NUMBER_SQL, (receipt_type, number + mark))
        if found is None:
            return None
        if found['status'] == 'posted' and found['account_id'] == account['id'] and found['payer_name'] == payer_name:
            return found['id']
    return None


def _number_to_use(c, user, receipt_type, number, code, confirmed):
    """The number as typed, or with a letter behind it when another payment has it and the cashier confirmed. A number
    recorded as spoiled is asked about first; when the cashier confirms, the spoiled entry is taken back."""
    spoiled_code = code.replace('number', 'spoiled')
    spoiled_entry = spoiled.find(c, receipt_type, number)
    if spoiled_entry and spoiled_code not in confirmed:
        raise NeedsConfirm(f"{receipt_type} {number} was recorded as spoiled on {statements.long_date(spoiled_entry['spoiled_on'])} "
                           f"({spoiled_entry['reason']}). If the number was typed wrong, go back and correct it. If this receipt was "
                           'really paid, save it: it is no longer counted as spoiled.', spoiled_code)
    if spoiled_entry:
        spoiled.withdraw(c, user, spoiled_entry, 'Paid after all: recorded as a payment at the cashier')
    other = c.one(_NUMBER_SQL, (receipt_type, number)) or cashier.find_written_otherwise(c, receipt_type, number)
    if other is None:
        return number
    if code not in confirmed:
        status = ', voided' if other['status'] == 'voided' else ''
        raise NeedsConfirm(f"{receipt_type} {other['receipt_no']} is already recorded for {other['name']}: {format_pesos(other['amount_cents'])} on "
                           f"{statements.long_date(other['paid_on'])}{status}. If the number was typed wrong, go back and correct it. If the "
                           f'receipt in your hand really has this number, save it: it is recorded as {number}{DUPLICATE_MARKS[0]} and the office '
                           'is told to correct it.', code)
    unused = cashier.unused_number(c, receipt_type, number, DUPLICATE_MARKS)
    if unused is None:
        raise UserError(f'{receipt_type} {number} was used too many times. Type the number with a word behind it, for example {number}-X.')
    return unused


def _check_twin(c, receipt_type, number, code, confirmed):
    twin = None if code in confirmed else cashier.find_twin(c, receipt_type, number)
    if twin:
        raise NeedsConfirm(f"The number {number} is already recorded as {twin['receipt_type']} {twin['receipt_no']} for {twin['name']}: "
                           f"{format_pesos(twin['amount_cents'])} on {statements.long_date(twin['paid_on'])}. If it is the same receipt, do not "
                           'save it again. If it is another receipt, save it.', code)


def _typed_fees(req):
    """[cashier.Fee] of the kinds with an amount typed. record_misc asks for the details a kind needs."""
    if 'misc_amount' in req.form:
        # A page opened before each kind had its own box (2026-12-14) sends one kind and one amount; before 2026-12 it had
        # no list of kinds either, and what was typed is then the whole description. record_misc refuses the gate collection.
        kind = req.choice('misc_kind', ledger.MISC_KINDS, 'kind of miscellaneous payment') if 'misc_kind' in req.form else 'others'
        details = req.text('misc_details', 'What the miscellaneous payment is for', limit=cashier.MAX_MISC_DETAILS, required=False)
        return [cashier.Fee(kind, details, req.pesos('misc_amount', 'Amount paid'))]
    fees = []
    for kind in CASHIER_FEES:
        label = ledger.MISC_KINDS[kind]
        amount = req.text(f'misc_amount_{kind}', label, limit=32, required=False)
        details = req.text(f'misc_details_{kind}', label, limit=cashier.MAX_MISC_DETAILS, required=False)
        if amount:
            fees.append(cashier.Fee(kind, details, req.pesos(f'misc_amount_{kind}', label)))
        elif details:
            raise UserError(f'{label}: "{details}" has no amount. Type the amount paid beside it, or clear the box.')
    return fees


def _record_dues_tab(req, c, account, receipt, confirmed):
    """The dues tab's receipt: the months From and To name, in one year (Jorell, 2026-12-04 and 05). An amount typed
    instead, or a page of before From/To (a number of months), works as before."""
    if 'dues_to' not in req.form or req.form.get('dues_amount', '').strip():
        return _record_dues(req, c, account, receipt, confirmed)
    periods = cashier.dues_range(c, req.form.get('dues_from', '').strip(), req.form.get('dues_to', '').strip())
    return cashier.record_dues_months(c, req.user, account, periods, receipt)


def _record_dues(req, c, account, receipt, confirmed):
    text = req.text('dues_amount', 'Dues amount', limit=32, required=False)
    month = req.form.get('dues_from', '').strip()
    # From names a dues month; its billing month is the one after. cashier._first_period refuses anything not offered.
    first = statements.add_months(month, 1) if cashier.is_dues_month(month) else month
    if text:
        return cashier.record_dues_amount(c, req.user, account, parse_pesos(text), receipt, first_period=first,
                                          allow_years='years' in confirmed, settle_excel_days='excel_days' in confirmed)
    return cashier.record_dues(c, req.user, account, _int_or(req.form.get('dues_months'), 0), receipt, first_period=first)


def _record_name_later(req, c, purpose, receipt):
    if purpose == 'misc':
        payment_id = cashier.record_misc_name_later(c, req.user, _typed_fees(req), receipt)
    else:
        parts = _boxes(req) if purpose == 'bill' else {'current': req.pesos('dues_amount', 'Dues paid')}
        payment_id = cashier.record_name_later(c, req.user, purpose, parts, receipt)
    note = req.text('later_note', 'Phase, address or any other mark', limit=cashier.MAX_PAYER_NAME, required=False)
    if note:
        cashier.leave_note(c, req.user, note, payment_id=payment_id)
    return payment_id


def _leave_notes(req, c, payment_id, confirmed):
    for code in CONFIRMABLE:
        if code in confirmed and CONFIRMABLE[code]:
            cashier.leave_note(c, req.user, CONFIRMABLE[code], payment_id=payment_id)


def _typed_water_amounts(req, c, account):
    """{part: centavos} from the five boxes; a page opened before the update has one amount, spread oldest first."""
    if 'amount' in req.form:
        amount = req.pesos('amount', 'Amount paid')
        if amount <= 0:
            raise UserError('The amount paid must be more than zero.')
        aging = ledger.fifo_open_charges(cashier.account_entries(c, account['id']))
        return cashier.split_oldest_first(aging, cashier.statement_period(c), amount)
    return _boxes(req)


def _boxes(req):
    amounts = {}
    for part, label in ledger.WATER_PARTS.items():
        text = req.text(f'amount_{part}', label, limit=32, required=False)
        amounts[part] = parse_pesos(text) if text else 0
    if not any(amounts.values()):
        raise UserError('Type how much was paid for water. For dues alone, use Monthly Dues only.')
    return amounts


@route('GET', '/payments/{id}/done', roles=CASHIER_ROLES)
def payment_done(req):
    with db.connect() as c:
        model = receipts.load_receipt(c, req.params['id'])
        if model is None:
            raise NotFound('That payment was not found.')
        # The other receipts saved with it: the handwritten dues receipt of a water payment, or the dues of later years.
        others = [receipts.load_receipt(c, other_id) for other_id in req.query.get('with', '').split(',')[:MAX_TOGETHER] if other_id]
        payment = model['payment']
        if any(other is None or other['payment']['account_id'] != payment['account_id'] for other in others):
            raise NotFound('That payment was not found.')
        rest = record_rest_link(c, [model, *others][-1]['payment'])
        also = check_facts(c, payment)
    actions = [ui.button_link('/payments/cashier', 'Next payer')]
    if rest:
        actions.insert(0, rest)
    for saved in [model, *others]:
        if saved['payment']['receipt_type'] in receipts.PRINTABLE_TYPES:
            words = 'Print on the receipt' + (f" {receipts.receipt_label(saved['payment'])}" if others else '')
            actions.insert(len(actions) - 1, ui.button_link(f"/payments/{saved['payment']['id']}/receipt", words))
    if not payment['is_hidden']:
        actions.append(ui.button_link(f"/payments/cashier?account={payment['account_id']}", 'Another payment for this homeowner',
                                      kind='secondary'))
    receipt_type = payment['receipt_type']
    guide = ui.join([_print_or_write(saved) for saved in [model, *others]])
    facts = [('Received from', payment['name'] if payment['is_hidden'] else f"{payment['name']} (account {payment['account_no']})"), ('Amount', ui.money(payment['amount_cents'])),
             ('Receipt', f"{receipts.RECEIPT_TYPES[receipt_type]} no. {payment['receipt_no']}"),
             ('Date paid', statements.long_date(payment['paid_on'])), ('Paid by', METHODS[payment['method']]),
             *method_detail_facts(payment), *also, ('For', model['paid_for']), ('Still owed for this', ui.money(model['still_owed_cents'])),
             ('Whole account balance now', ui.money(model['balance_after_cents']))]
    body = ui.join([
        ui.heading('Payment saved', actions=ui.join(actions), crumbs=[CASHIER_CRUMB, 'Payment saved']),
        guide,
        ui.facts(facts),
        ui.section('How this payment was applied', ui.table(['Paid towards', 'Amount'],
                                                            [[label, ui.money(cents)] for label, cents in model['particulars']],
                                                            numeric_cols=(1,))),
    ])
    return req.page('Payment saved', body, active='payments')


def _print_or_write(model):
    payment = model['payment']
    paper = f"{receipts.RECEIPT_TYPES[payment['receipt_type']]} no. {payment['receipt_no']}"
    if payment['receipt_type'] in receipts.PRINTABLE_TYPES:
        return ui.notice(f'Put {paper} in the printer, then press “Print on the receipt”. Only the details print, into the '
                         f"blanks of the receipt: {format_pesos(payment['amount_cents'])}, {model['paid_for']}.", 'info')
    return ui.notice(f"Write {paper} by hand: {format_pesos(payment['amount_cents'])} from {payment['name']}, {model['paid_for']}.", 'info')


@route('GET', '/payments/{id}/receipt', roles=CASHIER_ROLES)
def print_receipt(req):
    """An Official or Acknowledgement Receipt: only the details, placed for the pre-printed sheet fed into the printer,
    each paper with its own printing adjustment."""
    with db.connect() as c:
        model = receipts.load_receipt(c, req.params['id'])
        if model is None or model['payment']['receipt_type'] not in receipts.PRINTABLE_TYPES:
            raise NotFound('Only Official and Acknowledgement Receipts are printed. A Service Invoice is written by hand.')
        form_key = model['payment']['receipt_type']
        values = receipts.calibration(c, form_key)
        image = signature_url(c, model['payment']['created_by'])
    payment = model['payment']
    label = receipts.receipt_label(payment)
    crumbs = [CASHIER_CRUMB, PAYMENTS_CRUMB, (label, f"/payments/{payment['id']}"), 'Print']
    return Response(200, receipt_document(req, f'Receipt {label}', crumbs, model, values, image, form_key=form_key).encode('utf-8'))


def receipt_document(req, title, crumbs, model, values, image, *, form_key='OR', test=False, test_on_receipt=False):
    """A pre-printed receipt's page: instructions on screen, then the details on a page the size of the form. A test
    page prints the gray form too (plain paper, held over a real receipt); `test_on_receipt` prints only the sample's
    details, as a real payment prints, for a spare receipt in the printer."""
    if test and test_on_receipt:
        what = ('Test on a real receipt: put a spare receipt in the printer. Only the black details print, exactly as for a '
                'payment; the gray form is on screen only.')
    elif test:
        what = ('Test page: the gray guides print too. Print it on plain paper and hold it over a real receipt against '
                'the light to see how far off the details are.')
    else:
        what = (f"Put {receipts.RECEIPT_TYPES[form_key]} no. {model['payment']['receipt_no']} in the printer. "
                'Only the black details print; the gray form below is a guide on screen.')
    adjust = ('<a href="/admin/receipts">Adjust where it prints</a>' if req.user['role'] == 'admin'
              else 'If the details land off the lines, ask the administrator to adjust the receipt printing.')
    # The settings check is on unless the person turned it off for this page; the link keeps the rest of the query
    # (a test page's ?on=receipt).
    is_checked = req.list_filter('check', ('on', 'off'), default='on') == 'on'
    other = urlencode({**req.query, 'check': 'off' if is_checked else 'on'})
    if is_checked:
        check = ('If the preview shows "WRONG PRINT SETTINGS", one of these is not set. '
                 f'<a href="{ui.esc(req.path)}?{ui.esc(other)}">Print without the settings check</a> '
                 '(to try other settings yourself: the details then print whatever the print window says).')
    else:
        check = ('<strong>The settings check is off:</strong> the details print with whatever the print window says, '
                 'so look at the preview before pressing Print. '
                 f'<a href="{ui.esc(req.path)}?{ui.esc(other)}">Turn the settings check back on</a>.')
    toolbar = ui.raw(f'<div class="doc-toolbar no-print">{ui.crumbs(crumbs)}'
                     '<button class="btn btn-primary" type="button" data-print>Print</button>'
                     f'<p class="muted">{ui.esc(what)} In the print window choose paper size Letter '
                     f'({values["width"]:g} × {values["height"]:g} mm), Layout: Portrait, Margins: None, Scale: Actual size (Default when there is no such choice). '
                     f'{check} The picture there must stand upright; if it lies on its side, press Cancel. {adjust}</p></div>')
    sheet = receipts.render_official(model, form_key=form_key, signature_url=image)
    href = f'/receipts/{form_key}/layout.css?v={receipts.layout_version(values)}'
    guides_print = test and not test_on_receipt
    body_class = 'doc-body rp-body' + (' rp-test' if guides_print else '') + (' rp-checked' if is_checked else '')
    return ui.document(title, toolbar + sheet, body_class=body_class, layout_href=href)


@route('GET', '/receipts/{type}/layout.css', roles=CASHIER_ROLES)
def receipt_layout(req):
    form_key = req.params['type']
    if form_key not in receipts.FORMS:
        raise NotFound('No such receipt form.')
    with db.connect() as c:
        values = receipts.calibration(c, form_key)
    return Response(200, receipts.layout_css(form_key, values).encode('utf-8'), 'text/css; charset=utf-8')


# --- payment list and detail ------------------------------------------------------------------------

@route('GET', '/payments', roles=CASHIER_ROLES)
def payment_list(req):
    today = date.fromisoformat(db.today())
    start = _query_date(req, 'from', today.replace(day=1).isoformat())
    end = _query_date(req, 'to', today.isoformat())
    if start > end:
        raise UserError('The “From” date must be on or before the “To” date.')
    search = req.query.get('q', '').strip()[:80]
    method = req.list_filter('method', ('all',) + tuple(METHODS))
    receipt_type = req.list_filter('receipt', ('all',) + tuple(receipts.RECEIPT_TYPES))
    status = req.list_filter('status', PAYMENT_STATUS)
    fund = req.list_filter('fund', PAID_FOR_FUNDS)
    kind = req.list_filter('kind', FEE_KINDS)
    where = ' WHERE p.paid_on >= ? AND p.paid_on <= ?'
    params = (start, end)
    if search:
        pattern = '%' + search.lower().replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
        # The details of a miscellaneous payment ("basketball court") are searchable too.
        where += (" AND (LOWER(p.receipt_no) LIKE ? ESCAPE '!' OR LOWER(a.name) LIKE ? ESCAPE '!' OR LOWER(a.account_no) LIKE ? ESCAPE '!'"
                  " OR LOWER(p.payer_name) LIKE ? ESCAPE '!'"
                  " OR EXISTS (SELECT 1 FROM ledger_entries m WHERE m.payment_id = p.id"
                  " AND (LOWER(m.memo) LIKE ? ESCAPE '!' OR LOWER(m.detail) LIKE ? ESCAPE '!')))")
        params += (pattern,) * 6
    for column, value in (('p.method', method), ('p.receipt_type', receipt_type), ('p.status', status)):
        if value != 'all':
            where, params = where + f' AND {column} = ?', params + (value,)
    lines_sql, lines_params = _paid_for_lines(fund, kind)
    if lines_sql:
        where += (" AND EXISTS (SELECT 1 FROM ledger_entries l WHERE l.payment_id = p.id AND l.account_id = p.account_id"
                  f" AND l.kind = 'payment' AND {lines_sql})")
        params += lines_params
    with db.connect() as c:
        phases = load_phases(c)
        phase_id = req.list_filter('phase', ('all',) + tuple(p['id'] for p in phases))
        if phase_id != 'all':
            where, params = where + ' AND a.phase_id = ? AND a.is_hidden = 0', params + (phase_id,)
        base_sql = f'FROM payments p JOIN accounts a ON a.id = p.account_id{where}'
        chosen = {k: v for k, v in (('q', search), ('phase', phase_id), ('method', method), ('receipt', receipt_type), ('status', status),
                                    ('fund', fund), ('kind', kind))
                  if v and v != 'all'}
        query = {'from': start, 'to': end, **chosen}
        sort = ui.Sort.from_query(req.query, '/payments?' + urlencode(query), PAYMENT_SORT_COLUMNS)
        totals = c.one(f"SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN p.status = 'posted' THEN p.amount_cents ELSE 0 END), 0) AS posted {base_sql}",
                       params)
        pages = max(1, math.ceil(totals['n'] / PAGE_SIZE))
        page = min(max(_int_or(req.query.get('page'), 1), 1), pages)
        order_sql, order_params = sort.order(PAYMENT_ORDER, 'p.paid_on DESC, p.created_at DESC', 'p.created_at DESC, p.id')
        # A receipt can pay several funds, so its whole amount is more than the part the person asked about.
        part_total = c.one("SELECT COALESCE(-SUM(l.amount_cents), 0) AS cents FROM ledger_entries l "
                           f"JOIN payments p ON p.id = l.payment_id AND p.account_id = l.account_id JOIN accounts a ON a.id = p.account_id{where}"
                           f" AND p.status = 'posted' AND l.kind = 'payment' AND {lines_sql}",
                           params + lines_params)['cents'] if lines_sql else None
        rows = c.all("SELECT p.id, p.account_id, p.receipt_type, p.receipt_no, p.amount_cents, p.paid_on, p.method, p.status, "
                     "COALESCE(NULLIF(p.payer_name, ''), a.name) AS name, CASE WHEN a.is_hidden = 1 THEN '' ELSE a.account_no END AS account_no "
                     f'{base_sql} '
                     f'ORDER BY {order_sql} LIMIT ? OFFSET ?', params + order_params + (PAGE_SIZE, (page - 1) * PAGE_SIZE))
        paid_for = _paid_for(c, [r['id'] for r in rows])
    filters = ui.search_form('/payments', search, label='Find a payment', placeholder='Receipt no., name, account', hidden=sort.params,
                             filtered=bool(chosen), extra=ui.join([
        ui.field('From', 'from', type='date', value=start), ui.field('To', 'to', type='date', value=end),
        phase_field(phases, phase_id),
        ui.select('Method', 'method', [('all', 'Any method')] + list(METHODS.items()), value=method),
        ui.select('Receipt', 'receipt', [('all', 'Any receipt')] + [(k, f'{v} ({k})') for k, v in receipts.RECEIPT_TYPES.items()],
                  value=receipt_type),
        ui.select('Status', 'status', list(PAYMENT_STATUS.items()), value=status),
        ui.select('Paid for', 'fund', list(PAID_FOR_FUNDS.items()), value=fund),
        ui.select('Kind of fee', 'kind', list(FEE_KINDS.items()), value=kind),
    ]))
    table = ui.table(
        ['Date', 'Receipt', 'Name', 'Account', 'For', 'Method', 'Amount', 'Status'],
        [[statements.long_date(r['paid_on']), ui.copyable(r['receipt_no'], ui.raw(f'<a href="/payments/{ui.esc(r["id"])}">{ui.esc(receipts.receipt_label(r))}</a>')),
          ui.copyable(r['name']), ui.copyable(r['account_no']) if r['account_no'] else cashier.NAME_LATER_NAME if r['account_id'] == cashier.NAME_LATER_ID else 'Not a homeowner', paid_for.get(r['id'], ''), METHODS[r['method']], ui.money(r['amount_cents']),
          ui.pill('Voided', 'neutral') if r['status'] == 'voided' else ui.pill('Posted', 'success')] for r in rows],
        empty='No payments match these filters.', numeric_cols=(6,), sort=sort, keys=[r['id'] for r in rows])
    exports = ui.join([ui.button_link('/exports/payments?' + urlencode({**query, 'format': fmt}), label, kind='secondary')
                       for fmt, label in (('xlsx', 'Download Excel'), ('csv', 'Download CSV'))])
    actions = ui.join([ui.button_link('/payments/cashier', 'Record a payment'), exports,
                       ui.button_link('/payments/spoiled', 'Spoiled receipts', kind='secondary')]
                      + ([ui.button_link('/activity?group=payments', 'Activity log', kind='secondary')] if req.user['role'] == 'admin' else []))
    body = ui.join([
        ui.heading('Payments', f"{statements.long_date(start)} to {statements.long_date(end)}", actions=actions,
                   crumbs=[CASHIER_CRUMB, 'Payments']),
        filters,
        ui.figures([('Payments', f"{totals['n']:,}"), ('Total received (not counting voided)', str(ui.money(totals['posted']))),
                    *([(f'Of which {_paid_for_words(fund, kind)}', str(ui.money(part_total)), 'What these receipts paid for it')]
                      if part_total is not None else [])]),
        table,
        ui.pagination(page, pages, '/payments?' + urlencode({**query, **sort.params}), total=totals['n'], noun='payment'),
    ])
    return req.page('Payments', body, active='payments', live=('payments', 'ledger_entries'))


def _paid_for_lines(fund, kind):
    """(SQL over payment line `l`, params) for the Paid for and Kind of fee filters, ('', ()) when neither is chosen."""
    conditions, params = [], ()
    if fund != 'all':
        conditions.append(f'{funds.FUND_SQL} = ?')
        params += (fund,)
    if kind != 'all':
        parts = (kind,) + tuple(old for old, now in ledger.OLD_MISC_KINDS.items() if now == kind)
        conditions.append(f"l.applies_to = 'misc' AND l.part IN ({', '.join('?' for _ in parts)})")
        params += parts
    return ' AND '.join(conditions), params


def _paid_for_words(fund, kind):
    """'water', 'rentals': the part a filtered list totals, in the words of its filters."""
    return (FEE_KINDS[kind] if kind != 'all' else PAID_FOR_FUNDS[fund]).lower()


def _paid_for(c, payment_ids):
    """payment id -> "Water bill, Dues" for one page of payments, in one query."""
    if not payment_ids:
        return {}
    marks = ', '.join('?' for _ in payment_ids)
    found = {}
    for row in c.all(f"SELECT DISTINCT payment_id, applies_to FROM ledger_entries WHERE kind = 'payment' AND payment_id IN ({marks})",
                     tuple(payment_ids)):
        found.setdefault(row['payment_id'], set()).add(row['applies_to'])
    order = ['bill', 'dues', 'misc', '']
    return {pid: ', '.join(PURPOSE_SHORT[p] for p in order if p in purposes) for pid, purposes in found.items()}


@route('GET', '/payments/{id}', roles=CASHIER_ROLES)
def payment_detail(req):
    return req.page('Payment', _payment_body(req), active='payments')


def _payment_body(req, months_refused=None):
    """The receipt page. `months_refused` is (the problem, the form sent) when a change of dues months was refused: the
    section shows the problem and keeps what was typed. Read on its own connection, so a refused change rolled back in
    the POST's transaction is never shown."""
    with db.connect() as c:
        payment = load_payment(c, req.params['id'])
        check_lines = check_facts(c, payment)
        refunds = cash_out.of_payment(c, payment['id'])
        refundable = cash_out.refundable_cents(c, payment) if payment['status'] == 'posted' else 0
        dues_months = cashier.dues_months_of(c, payment) if payment['status'] == 'posted' and req.user['role'] == 'admin' else []
        offered = cashier.dues_periods_offered(c) if dues_months else []
        typed_months = None
        if months_refused:
            try:
                typed_months = cashier.dues_range(c, months_refused[1].get('dues_from', ''), months_refused[1].get('dues_to', ''),
                                                  one_year=False)
            except UserError:
                pass  # months that cannot be read start again from the receipt's own
    status = ui.pill('Voided', 'neutral') if payment['status'] == 'voided' else ui.pill('Posted', 'success')
    is_unnamed = payment['account_id'] == cashier.NAME_LATER_ID
    facts = [('Name to follow', payment['payer_name'] or '(no name yet)') if is_unnamed
             else ('Payer, not a homeowner', payment['payer_name']) if payment['is_hidden']
             else ('Homeowner', f"{payment['name']} (account {payment['account_no']})"), ('Amount', ui.money(payment['amount_cents'])),
             ('Receipt', f"{receipts.RECEIPT_TYPES[payment['receipt_type']]} no. {payment['receipt_no']}"),
             ('Date paid', statements.long_date(payment['paid_on'])),
             ('Method', METHODS[payment['method']]), *method_detail_facts(payment), *check_lines, ('Status', status)]
    if payment['status'] == 'voided':
        facts += [('Void reason', payment['void_reason']), ('Voided on', db.office_day(payment['voided_at']))]
    label = receipts.receipt_label(payment)
    actions = [] if payment['is_hidden'] else [ui.button_link(f"/accounts/{payment['account_id']}", 'Open homeowner', kind='secondary')]
    if payment['receipt_type'] in receipts.PRINTABLE_TYPES:
        actions.insert(0, ui.button_link(f"/payments/{payment['id']}/receipt", 'Print on the receipt', kind='secondary'))
    if req.user['role'] == 'admin':
        actions.append(ui.button_link(f"/activity?record=payment:{payment['id']}", 'History', kind='secondary'))
    parts = [ui.heading(f'Receipt {label}', actions=ui.join(actions), crumbs=[CASHIER_CRUMB, PAYMENTS_CRUMB, f'Receipt {label}']),
             ui.notice('This payment has no homeowner yet.', 'warn', action=ui.button_link(f"/payments/to-settle/{payment['id']}", 'Choose the homeowner'))
             if is_unnamed and payment['status'] == 'posted' else '',
             ui.facts(facts),
             _refunds_section(payment, refunds, refundable, is_unnamed, req.user['role'] != 'cashier'),
             ui.section('Leave a note for the office', note_form(req, payment_id=payment['id']),
                        lead='Something wrong with this receipt? It stays on Cashier > To settle until it is done.')]
    if dues_months:
        parts.append(_dues_months_section(req, payment, [row['period'] for row in dues_months], offered, months_refused, typed_months))
    if payment['status'] == 'posted' and req.user['role'] == 'admin' and not is_unnamed and not payment['is_hidden']:
        parts.append(ui.section('Paid bills already off the Excel statement', ui.form(
            f"/payments/{payment['id']}/off-statement", req.user['csrf'],
            ui.reason(hint='Required. For example: the receipt paid July to September; the November statement printed that day '
                           'still asks for all of its lines.'),
            'Put on bills already settled in Excel', confirm='Put this receipt on bills Excel had already taken off? The lines of '
                                                              'the statement it paid are owed again. The receipt and its cash stay the same.'),
            lead='Only when this receipt paid older bills that the office’s Excel statement no longer lists. Its money then stays on '
                 'those bills, and the homeowner owes the statement as printed.'))
    if payment['status'] == 'posted' and req.user['role'] == 'admin':
        parts.append(ui.section('Void this payment', ui.form(
            f"/payments/{payment['id']}/void", req.user['csrf'],
            ui.reason('Why is it being voided?', hint='Required. The receipt number stays used so it cannot be typed again by mistake. '
                                                       'A void can be taken back from the activity log.'),
            'Void payment', danger=True, confirm='Void this payment? The amount goes back onto the homeowner’s balance, and dues '
                                                 'months or miscellaneous charges made with this receipt are removed.')))
    if payment['status'] == 'voided' and req.user['role'] == 'admin' and not _is_freed(payment):
        parts.append(ui.section('Use this receipt number again', ui.form(
            f"/payments/{payment['id']}/free-number", req.user['csrf'],
            ui.reason('Why can the number be used again?', hint='Required. Only when the paper receipt with this number was never given to '
                                                                'anyone: a test, or a number typed by mistake.'),
            'Let the number be used again', confirm='The voided payment stays on record under a marked number, and the cashier can record a '
                                                    'real payment with this receipt number. Continue?')))
    return ui.join(parts)


def _refunds_section(payment, refunds, refundable, is_unnamed, is_accounting):
    """Money of this receipt given back, and the button to give some back (a court booking cancelled, say). The refund's
    own page and the button are Accounting's; a cashier only reads what was given back."""
    def voucher(refund):
        number = f"CV {refund['voucher_no']}"
        return ui.raw(f'<a href="/payments/cash-out/{ui.esc(refund["id"])}">{ui.esc(number)}</a>') if is_accounting else number
    rows = [[voucher(r), statements.long_date(r['paid_on']),
             r['particulars'], ui.money(r['amount_cents']),
             ui.pill('Voided', 'neutral') if r['status'] == 'voided' else ui.pill('Paid out', 'success')] for r in refunds]
    button = (ui.button_link(f"/payments/cash-out?kind=refund&payment={payment['id']}", 'Give money back (refund)', kind='secondary')
              if is_accounting and refundable > 0 and not is_unnamed else '')
    if not rows and not button:
        return ''
    table = ui.table(['Voucher', 'Date', 'Why', 'Amount', 'Status'], rows, numeric_cols=(3,), fixed_order=True) if rows else ''
    return ui.section('Refunds', ui.join([table, button]),
                      lead=f'{ui.money(refundable)} of this receipt can still be given back.' if rows and refundable > 0 else '')


def _dues_months_section(req, payment, months, offered, refused=None, typed_months=None):
    def words(period):
        return statements.month_label(statements.dues_month(period))
    shown = typed_months or months
    first, last = (min(max(period, offered[0]), offered[-1]) for period in (shown[0], shown[-1]))
    count = len(months)
    # data-dues-count: the page counts the months while they are picked and holds the save until they match.
    fields = ui.join([
        ui.notice(refused[0], 'danger') if refused else '',
        ui.raw(f'<div class="pay-parts" data-dues-range data-dues-count="{count}">'),
        *dues_month_fields(offered, first, last, f'{count} month{"s" if count != 1 else ""}: choose as many, '
                           'as written on the receipt.', one_year=False),
        ui.raw('<p class="pay-total">Months chosen: <output data-dues-summary>—</output></p></div>'),
        ui.reason('Why are the months changed?', hint='Required. For example: the receipt says January to December 2026.',
                  value=refused[1].get('reason', '') if refused else '')])
    span = words(months[0]) if count == 1 else f'{words(months[0])} to {words(months[-1])}'
    return ui.section('Change the months of these dues (administrator)', ui.form(
        f"/payments/{payment['id']}/dues-months", req.user['csrf'], fields, 'Change the months',
        confirm='Move the dues months of this receipt? The amount, the receipt and the cash stay the same.'),
        lead=f'This receipt paid the dues of {span}. When those are not the months written on the receipt, choose the right ones. '
             'Nothing else changes: same receipt, same amount, same day of cash.')


@route('POST', '/payments/{id}/dues-months', roles=ADMIN_ONLY, reason=True)
def change_dues_months(req, c):
    payment = load_payment(c, req.params['id'])
    target = f"/payments/{payment['id']}"
    try:
        periods = cashier.dues_range(c, req.form.get('dues_from', ''), req.form.get('dues_to', ''), one_year=False)
        changed = cashier.change_dues_months(c, req.user, payment, periods, req.text('reason', 'Reason', limit=ui.REASON_MAX))
    except UserError as refused:
        # Back on the receipt with the problem and what was typed, never a dead end; nothing is saved (rolled back).
        raise ShowPage('Payment', _payment_body(req, (str(refused), req.form)), active='payments', status=400) from None
    if not changed:
        return Redirect(target, ('info', 'The receipt already pays these months. Nothing was changed.'))
    return Redirect(target, ('success', f'The dues months of receipt {receipts.receipt_label(payment)} were changed.'))


@route('POST', '/payments/{id}/off-statement', roles=ADMIN_ONLY, reason=True)
def settle_off_statement(req, c):
    payment = load_payment(c, req.params['id'])
    cashier.settle_off_statement(c, req.user, payment, req.text('reason', 'Reason', limit=ui.REASON_MAX))
    return Redirect(f"/payments/{payment['id']}", ('success', f'Receipt {receipts.receipt_label(payment)} now pays bills already settled '
                                                              'in Excel. The statement lines it had paid are owed again.'))


FREED_MARK = '-VOID'


def _is_freed(payment):
    return FREED_MARK in payment['receipt_no']


@route('POST', '/payments/{id}/free-number', roles=ADMIN_ONLY, reason=True)
def free_receipt_number(req, c):
    """A voided test payment keeps its receipt number taken, and the real receipt with that number could never be
    recorded. This renames the voided one, on record and with a reason."""
    payment = load_payment(c, req.params['id'])
    target = f"/payments/{payment['id']}"
    if payment['status'] != 'voided':
        raise UserError('Only a voided payment can give its receipt number back. Void it first.')
    if _is_freed(payment):
        return Redirect(target, ('info', 'This receipt number can already be used again.'))
    marked = _unused_number(c, payment, FREED_MARK)
    # Conditional: the second of two presses finds another number there and changes nothing.
    if not c.update('payments', payment['id'], {'receipt_no': marked}, only_if={'receipt_no': payment['receipt_no'], 'status': 'voided'}):
        return Redirect(target, ('info', 'This receipt number can already be used again.'))
    audit.log(c, req.user, 'payment.free_number', 'payment', payment['id'], {'receipt_no': payment['receipt_no']}, {'receipt_no': marked})
    return Redirect(target, ('success', f"{payment['receipt_type']} {payment['receipt_no']} can be used again."))


@route('POST', '/payments/{id}/void', roles=ADMIN_ONLY, reason=True)
def void_payment(req, c):
    payment = load_payment(c, req.params['id'])
    target = f"/payments/{payment['id']}"
    if not void_posted(c, req.user, payment, req.text('reason', 'Reason', limit=ui.REASON_MAX)):
        return Redirect(target, ('info', 'This payment was already voided.'))
    return Redirect(target, ('success', f"Receipt {receipts.receipt_label(payment)} was voided."))


def void_posted(c, user, payment, reason, *, reverts_id=None):
    """Void one payment; False when it already was. Every line it posted goes back with it."""
    if cash_out.standing_refunds(c, payment['id']):
        # Voiding would take the money off its day while the refund already gave it back.
        raise UserError(f'{receipts.receipt_label(payment)} was refunded. Void the refund first (Accounting > Cash out), then this receipt.')
    if not c.transition('payments', payment['id'], 'status', 'posted', 'voided',
                        {'void_reason': reason, 'voided_by': user['id'] if user else None, 'voided_at': db.now()}):
        return False
    # The receipt's payment lines and the dues months / miscellaneous charge it created go back together.
    reverse_lines(c, 'payment_id', payment['id'], f"Void {receipts.receipt_label(payment)}: {reason}", user)
    alerts.sync_to_settle(c)
    audit.log(c, user, 'payment.void', 'payment', payment['id'], {'status': 'posted'},
              {'status': 'voided', 'amount_cents': payment['amount_cents'], 'reason': reason}, reason=reason, reverts_id=reverts_id)
    return True


def reverse_lines(c, column, record_id, memo, user):
    """Reverse every ledger line a payment or bill posted that still stands (a reversal is never reversed)."""
    if column not in ('payment_id', 'bill_id'):
        raise ValueError(f'Cannot reverse ledger lines by {column!r}.')
    for entry in c.all(f"SELECT id FROM ledger_entries WHERE {column} = ? AND kind <> 'reversal' "
                       'AND id NOT IN (SELECT reverses_id FROM ledger_entries WHERE reverses_id IS NOT NULL)', (record_id,)):
        ledger.reverse(c, entry['id'], memo, user)


def restore_voided(c, user, payment_id, reason, *, reverts_id=None):
    """Take a void back. A voided payment stays voided on record; the same payment is posted again under its receipt
    number plus "-R", with the same lines. Returns the new payment's id."""
    payment = load_payment(c, payment_id)
    if payment['status'] != 'voided':
        raise UserError('This payment is not voided, so there is nothing to bring back.')
    lines = c.all("SELECT id, kind, amount_cents, period, memo, applies_to, part, pays_id, detail FROM ledger_entries WHERE payment_id = ? "
                  "AND account_id = ? AND kind <> 'reversal' ORDER BY created_at, id", (payment_id, payment['account_id']))
    if payment['method'] == 'cash':
        try:
            cash_drawer.check_cash_payment(c, payment['paid_on'])
        except NeedsConfirm:
            raise UserError('The cash drawer of that day is closed or not open, and this payment changes its cash. Void its closing (or open the '
                            'day) first, then bring the payment back.') from None
    taken = cashier.charged_dues_periods(cashier.account_entries(c, payment['account_id']))
    for line in lines:
        # Dues months this receipt paid ahead may have been charged by another receipt since.
        if cashier.is_excel_dues_month(line) and line['period'] in taken:
            raise UserError(f"The dues of {statements.month_label(statements.dues_month(line['period']))} were paid by another receipt "
                            'after the void, so this payment cannot be brought back as it was. Record it again at the cashier instead.')
        if line['kind'] == 'dues' and c.scalar(
                "SELECT 1 FROM ledger_entries l WHERE l.account_id = ? AND l.kind = 'dues' AND l.period = ? AND NOT EXISTS "
                '(SELECT 1 FROM ledger_entries r WHERE r.reverses_id = l.id)', (payment['account_id'], line['period'])):
            raise UserError(f"The dues of {statements.month_label(statements.dues_month(line['period']))} were charged again after the void, so this payment cannot "
                            'be brought back as it was. Record it again at the cashier instead.')
    receipt_no = _unused_number(c, payment, '-R')
    new_id = c.insert('payments', {
        'account_id': payment['account_id'], 'receipt_type': payment['receipt_type'], 'receipt_no': receipt_no,
        'amount_cents': payment['amount_cents'], 'paid_on': payment['paid_on'], 'method': payment['method'], 'status': 'posted',
        'payer_name': payment['payer_name'], **{name: payment[name] for name in payment_details.COLUMNS},
        'created_by': user['id'], 'created_at': db.now()})
    new_ids = {}  # the dues months and fees this receipt made are made again, and its money pays the new ones
    for line in sorted(lines, key=lambda line: line['kind'] == 'payment'):
        new_ids[line['id']] = ledger.post(
            c, payment['account_id'], line['kind'], line['amount_cents'], period=line['period'], memo=line['memo'], user=user,
            payment_id=new_id, posted_on=payment['paid_on'], applies_to=line['applies_to'], part=line['part'],
            pays_id=new_ids.get(line['pays_id'], line['pays_id']), detail=line['detail'])
    alerts.sync_to_settle(c)
    audit.log(c, user, 'payment.restore', 'payment', new_id, {'receipt_no': payment['receipt_no'], 'status': 'voided'},
              {'receipt_no': receipt_no, 'status': 'posted', 'amount_cents': payment['amount_cents'], 'paid_on': payment['paid_on'],
               'method': payment['method'], 'restored_from': payment_id}, reason=reason, reverts_id=reverts_id)
    return new_id


def _unused_number(c, payment, mark):
    """The payment's receipt number with a mark behind it that no other payment carries: 1501-R, 1501-R2, ..."""
    base = payment['receipt_no']
    unused = cashier.unused_number(c, payment['receipt_type'], base, (mark, *(f'{mark}{n}' for n in range(2, 20))))
    if unused:
        return unused
    raise UserError(f'Receipt {base} was voided too many times. Record the payment again with a new receipt.')


# --- bill cancellation -----------------------------------------------------------------------------------

@route('POST', '/cycle/bills/{id}/cancel', roles=ADMIN_ONLY, reason=True)
def cancel_bill(req, c):
    bill = load_cancellable_bill(c, req.params['id'])
    target = f"/cycle/bills/{bill['id']}"
    if bill['status'] == 'draft':
        raise UserError('This bill is still a draft. Use “Discard this draft” instead.')
    if not cancel_issued(c, req.user, bill, req.text('reason', 'Reason', limit=ui.REASON_MAX)):
        return Redirect(target, ('info', 'This bill was already cancelled.'))
    return Redirect(target, ('success', f"Bill {bill['statement_no']} was cancelled and its charges reversed."))


def load_cancellable_bill(c, bill_id):
    bill = c.one('SELECT id, status, period, statement_no, total_cents FROM bills WHERE id = ?', (bill_id,))
    if bill is None:
        raise NotFound('That bill was not found.')
    return bill


def cancel_issued(c, user, bill, reason, *, reverts_id=None):
    """Cancel one issued bill and reverse its charges; False when it was not (or no longer) issued."""
    if not c.transition('bills', bill['id'], 'status', 'issued', 'cancelled', {'cancel_reason': reason}):
        return False
    reverse_lines(c, 'bill_id', bill['id'], f"Bill {bill['statement_no']} cancelled: {reason}", user)
    audit.log(c, user, 'bill.cancel', 'bill', bill['id'], {'status': 'issued'},
              {'status': 'cancelled', 'total_cents': bill['total_cents'], 'reason': reason}, reason=reason, reverts_id=reverts_id)
    return True


def _average_m3(text):
    """The typed average, fail closed: a plain number above 0 and at most MAX_AVERAGE_M3."""
    try:
        value = parse_reading(text)
    except UserError:
        raise UserError('Average m³ must be a number such as 15 or 15.5.') from None
    if not 0 < value <= cycle.MAX_AVERAGE_M3:
        raise UserError(f'Average m³ must be more than 0 and at most {cycle.MAX_AVERAGE_M3:f}.')
    return value


@route('POST', '/cycle/bills/{id}/average', roles=cycle.EDIT_ROLES, reason=True)
def bill_by_average(req, c):
    """Bill a meter that was not read as the average of earlier months.

    The month's reading becomes previous + average (flag 'average'), so next month starts from it. A draft is worked out
    again; an issued bill (administrator only) is cancelled and its replacement is issued in the same transaction."""
    bill = cycle.load_bill(c, req.params['id'])
    if bill['status'] == 'cancelled':
        raise UserError('This bill was cancelled, so it cannot be changed. Open the homeowner’s bills again.')
    if bill['status'] == 'issued' and req.user['role'] != 'admin':
        raise HttpError(403, 'Only an administrator can change an issued bill.')
    m3 = _average_m3(req.form.get('average_m3', ''))
    basis = req.text('average_basis', 'How it was worked out', limit=cycle.MAX_AVERAGE_BASIS)
    reason = req.text('reason', 'Reason', limit=ui.REASON_MAX)
    later = c.scalar(f'SELECT MIN(r.period) FROM readings r WHERE r.account_id = ? AND r.period > ? AND {billing.READ}',
                     (bill['account_id'], bill['period']))
    if later:
        raise UserError(f'Correct the months in order: the {statements.month_label(later)} reading is already typed.')
    reading = c.one(f'SELECT r.* FROM readings r WHERE r.account_id = ? AND r.period = ? AND {billing.READ}',
                    (bill['account_id'], bill['period']))
    if reading is None:
        raise UserError('The reading of this bill was taken back. Enter the reading again first.')
    if reading['old_meter_used'] != '':
        raise UserError('The meter was replaced this month and both meters were read, so this bill is not an average.')
    average = {'m3': format_reading(m3), 'basis': basis}
    present = format_reading(Decimal(reading['previous']) + m3)
    target = f"/cycle/bills/{bill['id']}"
    if reading['flag'] == cycle.AVERAGE_FLAG and reading['present'] == present and json.loads(bill['detail']).get('average') == average:
        return Redirect(target, ('info', 'This bill is already billed by that average.'))
    settings, today = statements.office_settings(c), db.today()
    if bill['status'] == 'issued' and not cancel_issued(c, req.user, bill, f'Billed by average ({average["m3"]} m³): {reason}'):
        raise UserError('This bill was already changed by someone else. Open it again to see what it is now.')
    changes = {'present': present, 'flag': cycle.AVERAGE_FLAG, 'entered_by': req.user['id'], 'entered_at': db.now()}
    if not c.update('readings', reading['id'], changes, expected_version=reading['version']):
        raise UserError('The reading was changed on another computer at the same moment. Reload the page and check it.')
    audit.log(c, req.user, 'reading.average', 'reading', reading['id'],
              {k: reading[k] for k in ('present', 'flag')}, {'present': present, 'flag': cycle.AVERAGE_FLAG, **average})
    account = c.one('SELECT id, name, account_no FROM accounts WHERE id = ?', (bill['account_id'],))
    cycle._sync_flag_alert(c, account, bill['period'], cycle.AVERAGE_FLAG, m3)
    if bill['status'] == 'draft':
        cycle.refresh_draft(c, bill['id'], cycle.plan_for(c, bill['period']), settings, average=average)
        new_bill = cycle.load_bill(c, bill['id'])
        owed = ledger.balance(c, bill['account_id']) + new_bill['total_cents']
        message = f"Billed as an average of {average['m3']} m³. Total amount due {ui.money(owed)}."
    else:
        new_id = cycle.remake_draft(c, req.user, bill['id'], reason, average=average)
        if not cycle.issue_one(c, req.user, cycle.load_bill(c, new_id), today, settings):
            raise UserError('The new statement could not be issued. Nothing was changed.')
        new_bill = cycle.load_bill(c, new_id)
        owed = new_bill['prior_balance_cents'] + new_bill['total_cents']
        message = (f"Statement {bill['statement_no']} was cancelled. Statement {new_bill['statement_no']} bills an average of "
                   f"{average['m3']} m³. Total amount due {ui.money(owed)}.")
    cycle.sync_drafts_alert(c, bill['period'])
    return Redirect(f"/cycle/bills/{new_bill['id']}", ('success', message))


# --- finding the homeowner of a payment ----------------------------------------------------------------

_BALANCE_SQL = ('SELECT a.id, a.account_no, a.name, a.address, COALESCE((SELECT SUM(l.amount_cents) FROM ledger_entries l '
                'WHERE l.account_id = a.id), 0) AS balance_cents FROM accounts a')


def find_homeowners(c, search):
    where, params = search_clause(search)
    return c.all(f'{_BALANCE_SQL}{where} AND {LISTED} ORDER BY a.name, a.account_no LIMIT ?', params + (SEARCH_RESULTS,))


def owing_exactly(c, cents):
    """Homeowners whose newest statement (without its dues) is exactly this amount: for a water receipt without a name."""
    return c.all(f"{_BALANCE_SQL} JOIN bills b ON b.account_id = a.id WHERE b.period = ? AND b.status = 'issued' "
                 f'AND b.total_cents - b.dues_cents = ? AND {LISTED} ORDER BY a.name, a.account_no LIMIT ?',
                 (cashier.statement_period(c), cents, SEARCH_RESULTS)) if cents else []


# --- helpers -------------------------------------------------------------------------------------------------

def load_payment(c, payment_id):
    payment = c.one('SELECT p.*, a.name, a.account_no, a.is_hidden FROM payments p JOIN accounts a ON a.id = p.account_id WHERE p.id = ?',
                    (payment_id,))
    if payment is None:
        raise NotFound('That payment was not found.')
    return payment


def _query_date(req, name, default):
    value = req.query.get(name, '').strip()
    if not value:
        return default
    try:
        if not DATE_PATTERN.fullmatch(value):
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return default


def _int_or(text, default):
    try:
        return int(text)
    except (TypeError, ValueError):
        return default
