"""Accounting > Transmittal slip and reports (Lucille and Jorell, 2026-12-11), three tabs: the cash/check vouchers and
refunds, the petty cash, and the transmittal slip that goes to the bank with each deposit (collections only)."""
import re
from datetime import date, time
from urllib.parse import urlencode

from .. import UserError, cash_out, db, exports, statements, transmittal, ui
from ..funds import FUNDS
from ..http import DATE_PATTERN, Redirect, Response, route
from ..money import format_pesos

REPORT_ROLES = ('admin', 'staff')
HOME = '/reports/cash-out'
TITLE = 'Transmittal slip and cash out'
TABS = {'transmittal': 'Transmittal slip', 'vouchers': 'Cash/check vouchers', 'petty': 'Petty cash'}
SOURCES_OF_TAB = {'vouchers': (cash_out.OFFICE,), 'petty': ('petty',)}
SHOWN = 500
CLOCK = re.compile(r'([01][0-9]|2[0-3]):[0-5][0-9]')


@route('GET', HOME, roles=REPORT_ROLES)
def cash_out_report(req):
    tab = req.list_filter('tab', tuple(TABS), default='transmittal')
    tabs = ui.tabs([{'label': label, 'href': f'{HOME}?tab={key}', 'current': key == tab} for key, label in TABS.items()])
    body = _transmittal_tab(req) if tab == 'transmittal' else _vouchers_tab(req, tab)
    return req.page(TITLE, ui.join([ui.heading(TITLE, crumbs=[('Cash out', '/payments/cash-out'), TITLE]), tabs, body]), active='accounting')


def _vouchers_tab(req, tab):
    start, end = exports.date_range(req.query)
    with db.connect() as c:
        rows = cash_out.between(c, start, end, SHOWN + 1, sources=SOURCES_OF_TAB[tab])
    shown = rows[:SHOWN]
    standing = [r for r in shown if r['status'] == 'posted']
    table = ui.table(
        ['Date', 'Voucher', 'Kind', 'Paid to', 'What for', 'Fund', 'Amount', 'Status'],
        [[statements.long_date(r['paid_on']), ui.raw(f'<a href="/payments/cash-out/{ui.esc(r["id"])}">{ui.esc(cash_out.label(r))}</a>'),
          cash_out.kind_words(r), r['paid_to'], r['particulars'],
          FUNDS[r['fund']], ui.money(r['amount_cents']),
          ui.pill('Voided', 'neutral') if r['status'] == 'voided' else ui.pill('Paid out', 'success')] for r in shown],
        empty='Nothing paid out in these dates.', numeric_cols=(6,), keys=[r['id'] for r in shown],
        foot=['Total paid out', '', '', '', '', '', ui.money(cash_out.paid_out_cents(shown)), ''] if standing else None)
    lead = 'Cash/check vouchers and refunds.' if tab == 'vouchers' else 'Vouchers paid out of the petty cash fund.'
    return ui.join([
        ui.raw(f'<form class="form filters" method="get" action="{HOME}"><input type="hidden" name="tab" value="{ui.esc(tab)}">'),
        ui.field('From', 'from', type='date', value=start), ui.field('To', 'to', type='date', value=end),
        ui.raw('<div class="form-actions"><button class="btn btn-secondary" type="submit">Show</button></div></form>'),
        ui.notice(f'Only the latest {SHOWN} are shown. Choose fewer days.', 'warn') if len(rows) > SHOWN else '',
        ui.section(f"{TABS[tab]}: {statements.long_date(start)} to {statements.long_date(end)}", table, lead=lead),
    ])


def _transmittal_tab(req):
    day, batch, gate_from = _slip_query(req, not_chosen='')
    with db.connect() as c:
        first_gate_day = gate_from or transmittal.gate_start(c, day)
        slips = transmittal.build_all(c, day, first_gate_day)
        cut = transmittal.morning_cut(c, day)
        settings = statements.office_settings(c)
    days = 'that day' if first_gate_day == day else f'{statements.long_date(first_gate_day)} to {statements.long_date(day)}'
    return ui.join([
        ui.raw(f'<form class="form filters" method="get" action="{HOME}"><input type="hidden" name="tab" value="transmittal">'),
        ui.field('Day', 'date', type='date', value=day),
        # The box stays empty unless a day was chosen, so changing only "Day" never carries an old first gate day along.
        ui.field('Gate collection from', 'gate_from', type='date', value=gate_from or '', required=False),
        ui.raw('<div class="form-actions"><button class="btn btn-secondary" type="submit">Show</button></div></form>'),
        ui.section(f'Which slip? {statements.long_date(day)}', _slip_choices(slips, batch, gate_from),
                   lead='If the morning money is already at the bank, print the Afternoon (PM) slip only: it leaves the morning out. '
                        'Whole day is for one deposit of the whole day.'),
        _cut_section(req, day, cut),
        ui.notice(f'Morning is every receipt saved before {_cut_words(cut)}, afternoon the rest. A receipt voided and saved again under the same '
                  'number stays where it was first saved. The afternoon and whole day slips carry the '
                  f'gate collection of {days}: every day since the last day with receipts, so a weekend goes with Monday. '
                  'Change "Gate collection from" to carry other days.', 'info'),
        ui.raw(f'<div class="table-wrap">{slip_html(slips[batch], settings)}</div>') if batch else '',
    ])


def _cut_words(cut):
    return transmittal.cut_words(cut or transmittal.NOON)


def _cut_section(req, day, cut):
    """When the morning of the day ended. One press closes it now; the box puts any time right, before or after."""
    day_field = ui.raw(f'<input type="hidden" name="date" value="{ui.esc(day)}">')
    close_now = ui.form(f'{HOME}/transmittal/cut', req.user['csrf'], ui.join([day_field, ui.raw('<input type="hidden" name="now" value="yes">')]),
                        'Close the morning now', confirm='Close the morning now? Receipts saved from now on go to the Afternoon (PM) slip.') \
        if day == db.today() and cut is None else ''
    set_time = ui.form(f'{HOME}/transmittal/cut', req.user['csrf'], ui.join([
        day_field, ui.field('Morning ended at', 'cut', type='time', value=(cut or transmittal.NOON).strftime('%H:%M'),
                            hint='Receipts saved from this time on are on the afternoon slip.')]), 'Save the time', quiet=True)
    lead = (f'This day’s morning ended at {_cut_words(cut)}.' if cut else 'Usually 12 noon.') + ' Change it when the morning money left earlier or later.'
    return ui.section('Morning cut-off', ui.join([ui.raw('<div class="cut-off">'), close_now, set_time, ui.raw('</div>')]), lead=lead)


@route('POST', f'{HOME}/transmittal/cut', roles=REPORT_ROLES)
def save_morning_cut(req, c):
    day = _real_day(req.text('date', 'Day', limit=10))
    target = f"{HOME}?{urlencode({'tab': 'transmittal', 'date': day})}"
    if req.checkbox('now'):
        already = transmittal.morning_cut(c, day)
        if already:
            return Redirect(target, ('info', f'The morning was already closed at {_cut_words(already)}.'))
        if day != db.today():
            raise UserError('Only today’s morning can be closed now. For another day, type the time it ended.')
        cut = transmittal.office_now()
    else:
        typed = req.text('cut', 'Morning ended at', limit=5)
        if not CLOCK.fullmatch(typed):
            raise UserError('Type a real time, for example 11:30 AM.')
        cut = time.fromisoformat(typed)
    transmittal.set_morning_cut(c, req.user, day, cut)
    return Redirect(target, ('success', f'The morning of {statements.long_date(day)} ends at {_cut_words(cut)}.'))


def _slip_choices(slips, chosen, gate_from):
    """The day's three slips with their money side by side, so staff can match the morning with the slip the bank already
    has. No slip is chosen for them: opening on the whole day put a morning already deposited on the afternoon's slip."""
    rows = []
    for batch in ('am', 'pm', 'day'):
        slip, methods = slips[batch], slips[batch].methods
        query = urlencode({'date': slip.day, 'batch': batch, **({'gate_from': gate_from} if gate_from else {})})
        first, last = (db.office_clock(moment) for moment in slip.saved)
        saved = f"{slip.receipts} receipt{'' if slip.receipts == 1 else 's'}<br>{first} to {last}" if slip.receipts else 'No receipts'
        rows.append([
            ui.raw(f'<div><strong>{ui.esc(transmittal.BATCHES[batch])}</strong>{" (shown below)" if batch == chosen else ""}<br>{saved}</div>'),
            *(ui.money(methods[group]) for group in ('cash', 'check')), ui.money(methods['transfer'] + methods['other']), ui.money(slip.total),
            ui.join([ui.button_link(f'{HOME}/transmittal/print?{query}', 'Print'), ' ',
                     ui.button_link(f'{HOME}?tab=transmittal&{query}', 'See', kind='secondary')]),
        ])
    return ui.table(['Slip', 'Cash', 'Check', 'Transfer / GCash', 'Total', ''], rows, numeric_cols=(1, 2, 3, 4),
                    keys=['am', 'pm', 'day'], fixed_order=True)


@route('GET', f'{HOME}/transmittal/print', roles=REPORT_ROLES)
def print_transmittal(req):
    day, batch, gate_from = _slip_query(req)
    with db.connect() as c:
        slip = transmittal.build(c, day, batch, gate_from)
        settings = statements.office_settings(c)
    back = f"{HOME}?{urlencode({'tab': 'transmittal', 'date': day, 'batch': batch, **({'gate_from': gate_from} if gate_from else {})})}"
    toolbar = (f'<div class="doc-toolbar no-print">{ui.crumbs([(TITLE, back), "Print"])}'
               '<button class="btn btn-primary" type="button" data-print>Print</button>'
               f'<a class="btn btn-secondary" href="{ui.esc(back)}">Back</a></div>')
    return Response(200, ui.document('Transmittal slip', ui.raw(toolbar + slip_html(slip, settings)))
                    .encode('utf-8'))


def _slip_query(req, not_chosen='day'):
    """(day, batch, first gate day or None for the default). `not_chosen` is the batch of a link that names none."""
    day = _real_day(req.query.get('date', '') or db.today())
    gate_from = req.query.get('gate_from', '').strip()
    if gate_from:
        gate_from = _real_day(gate_from)
        if gate_from > day:
            raise UserError('"Gate collection from" is after the day of the slip. Choose a day on or before it.')
        if (date.fromisoformat(day) - date.fromisoformat(gate_from)).days >= transmittal.MAX_GATE_DAYS:
            raise UserError(f'One slip carries the gate collection of at most {transmittal.MAX_GATE_DAYS} days.')
    return day, req.list_filter('batch', (*transmittal.BATCHES, not_chosen), default=not_chosen), gate_from or None


def _real_day(text):
    try:
        if not DATE_PATTERN.fullmatch(text):
            raise ValueError
        date.fromisoformat(text)
    except ValueError:
        raise UserError('Choose a real day.') from None
    return text


# The office's own slip (Lucille, 2026-12-12: "the half of the paper in size", same layout): its printed words.
FORM_WORDS = {
    'Sticker': 'STICKER', 'Basketball court 1A': 'BB COURT - 1A', 'Basketball court 1D': 'BB COURT - 1D', 'Swimming pool': 'S. POOL',
    'Advance': 'advance', 'Current': 'current', 'Previous': 'prev', 'Previous sys. loss': 'prev sys loss', 'Old account': 'old acct',
    'Old sys. loss': 'old sys loss', 'Current sys. loss': 'current sys loss', 'Penalty': 'penalty',
}
METHOD_WORDS = {'cash': 'CASH', 'check': 'CHECK', 'transfer': 'Bank Transfer/GCash', 'other': 'Other'}


def slip_html(slip, settings):
    """The slip as printed (half a sheet, the office's form: particulars on the left, the breakdowns on the right), also
    shown on the report page. The figures are transmittal.build's; only the words and boxes follow the paper."""
    e = ui.esc
    water = ''.join(_line(f'WATER - {label}' if key == 'cash' else f'- {label}', cents, receipt=True)
                    for key, label, cents in _methods(slip.water))
    misc_methods = ''.join(_line(f'- {label}', cents, receipt=True, indent=True) for _, label, cents in _methods(slip.misc))
    right = ''.join([
        _box('Water coll. Breakdown:', 'ts-yellow', ''.join(_line(FORM_WORDS.get(label, label), cents) for label, cents in slip.water.rows)),
        # Office, 2026-12-12: two days or more of gate money can go in one deposit, one row per day; the boxes below move down.
        _box('Gate Collection:', 'ts-blue', (''.join(_line(statements.long_date(day), cents, receipt=True) for day, cents in slip.gate)
                                             or _line('Gate collection', 0, receipt=True))
             + _total('Total gate', slip.gate_cents, when=len(slip.gate) > 1)),
        _box('CASH BOND:', 'ts-orange', ''.join(_line(label, cents, receipt=True) for _, label, cents in _methods(slip.cash_bond, shown_empty=1))
             + _total('Total cash bond', slip.cash_bond.total, when=len(_methods(slip.cash_bond, shown_empty=1)) > 1)),
        # Lucille (2026-12-11): "After Cash Bond pls add Others (for deposits not income related)", on every slip.
        _box('OTHERS (deposits, not income):', 'ts-grey', (''.join(_line(label, cents, receipt=True) for label, cents in slip.deposits.rows)
                                                           or _line('', 0)) + _total('Total others', slip.deposits.total, when=len(slip.deposits.rows) > 1)),
        # Lucille (2026-12-12): "like sa water collection": current, previous, old acct; cash, check, BT/GCash; total MD.
        _box('MONTHLY DUES', 'ts-green', ''.join(_line(FORM_WORDS.get(label, label), cents) for label, cents in slip.dues.rows)
             + ''.join(_line(label, cents, receipt=True, split=index == 0) for index, (_, label, cents) in enumerate(_methods(slip.dues)))
             + _total('Total MD', slip.dues.total)),
    ])
    methods = slip.methods
    funds_line = ' · '.join(f'{METHOD_WORDS[key]} {_figure(methods[key])}' for key in transmittal.METHOD_GROUPS if key != 'other' or methods[key])
    funds_line += f' · All funds {_figure(sum(methods.values()))}'
    return f"""<section class="doc ts-slip">
<header class="ts-head"><div><p>TO : <strong>{e(transmittal.BANK)}</strong></p><p>FR : {e(settings['association_name'])}</p></div>
<h1>TRANSMITTAL SLIP</h1><div class="ts-date"><p>Date: <strong>{e(statements.long_date(slip.day))}</strong></p>{_batch_marks(slip.batch)}</div></header>
<div class="ts-cols"><div>
<table class="ts-box"><thead><tr><th>PARTICULARS:</th><th></th><th class="ts-rcv">Recvd by:</th></tr></thead><tbody>{water}
{_total('Total Water', slip.water.total)}</tbody></table>
<table class="ts-box"><tbody>{''.join(_line(FORM_WORDS.get(label, label), cents) for label, cents in slip.misc.rows)}
{_total('Total Miscellaneous', slip.misc.total)}{misc_methods}</tbody></table>
<div class="ts-foot"><p>{funds_line}</p><p>Checked by: <span class="ts-blank"></span></p></div>
</div><div>{right}</div></div>
</section>"""


def _batch_marks(batch):
    """AM and PM printed large (office, 2026-12-12: "lakihan, bibilugan lang nila"): the batch chosen is circled; a whole
    day slip circles neither, so staff circle by hand."""
    return ('<p class="ts-batch">' + ''.join(f'<span class="ts-mark{" is-circled" if batch == key else ""}">{word}</span>'
                                             for key, word in (('am', 'AM'), ('pm', 'PM'))) + '</p>')


def _box(title, tone, rows):
    return f'<table class="ts-box"><thead><tr><th class="{tone}" colspan="2">{ui.esc(title)}</th><th class="ts-rcv"></th></tr></thead><tbody>{rows}</tbody></table>'


def _line(label, cents, *, receipt=False, indent=False, split=False):
    """One row of a box. `split` draws a line above it: how the money came in, below what it paid (the dues box)."""
    css = ' class="ts-indent"' if indent else ''
    row = ' class="ts-split"' if split else ''
    return (f'<tr{row}><td{css}>{ui.esc(label)}</td><td class="num">{_figure(cents)}</td>'
            f'<td class="ts-rcv{" ts-sign" if receipt else ""}"></td></tr>')


def _methods(fund, shown_empty=3):
    """[(key, words, cents)] for cash, check and bank transfer or GCash. Fees, water and dues list all three, as the paper
    does; a box with room for fewer lines (`shown_empty`) lists only what came in, or its first line when nothing did."""
    rows = [(key, METHOD_WORDS[key], fund.methods.get(key, 0)) for key in transmittal.METHOD_GROUPS
            if key != 'other' or fund.methods.get(key)]
    if shown_empty >= 3:
        return rows
    paid = [row for row in rows if row[2]]
    return paid or rows[:shown_empty]


def _total(label, cents, *, when=True):
    return f'<tr class="ts-total"><td>{ui.esc(label)}</td><td class="num">{_figure(cents)}</td><td class="ts-rcv"></td></tr>' if when else ''


def _figure(cents):
    return format_pesos(cents).lstrip('₱') if cents else '-'
