"""Reports > Cash out (Lucille and Jorell, 2026-12-11), three tabs: the cash/check vouchers and refunds paid from the
drawer, the petty cash, and the transmittal slip that goes to the bank with each deposit."""
from datetime import date
from urllib.parse import urlencode

from .. import UserError, cash_out, db, exports, statements, transmittal, ui
from ..funds import FUNDS
from ..http import DATE_PATTERN, Response, route
from ..money import format_pesos

REPORT_ROLES = ('admin', 'staff')
HOME = '/reports/cash-out'
REPORTS_CRUMB = ('Reports', '/reports')
TABS = {'vouchers': 'Cash/check vouchers', 'petty': 'Petty cash', 'transmittal': 'Transmittal slip'}
SOURCE_OF_TAB = {'vouchers': 'drawer', 'petty': 'petty'}
SHOWN = 500


@route('GET', HOME, roles=REPORT_ROLES)
def cash_out_report(req):
    tab = req.list_filter('tab', tuple(TABS), default='vouchers')
    tabs = ui.tabs([{'label': label, 'href': f'{HOME}?tab={key}', 'current': key == tab} for key, label in TABS.items()])
    body = _transmittal_tab(req) if tab == 'transmittal' else _vouchers_tab(req, tab)
    return req.page('Cash out', ui.join([ui.heading('Cash out', crumbs=[REPORTS_CRUMB, 'Cash out']), tabs, body]), active='reports')


def _vouchers_tab(req, tab):
    start, end = exports.date_range(req.query)
    with db.connect() as c:
        rows = cash_out.between(c, start, end, SHOWN + 1, source=SOURCE_OF_TAB[tab])
    shown = rows[:SHOWN]
    standing = [r for r in shown if r['status'] == 'posted']
    table = ui.table(
        ['Date', 'CV', 'Kind', 'Paid to', 'What for', 'Fund', 'Amount', 'Status'],
        [[statements.long_date(r['paid_on']), ui.raw(f'<a href="/payments/cash-out/{ui.esc(r["id"])}">{ui.esc(r["voucher_no"])}</a>'),
          f"Refund of {r['receipt']}" if r['kind'] == 'refund' else cash_out.KINDS[r['kind']], r['paid_to'], r['particulars'],
          FUNDS[r['fund']], ui.money(r['amount_cents']),
          ui.pill('Voided', 'neutral') if r['status'] == 'voided' else ui.pill('Paid out', 'success')] for r in shown],
        empty='Nothing paid out in these dates.', numeric_cols=(6,), keys=[r['id'] for r in shown],
        foot=['Total paid out', '', '', '', '', '', ui.money(sum(r['amount_cents'] for r in standing)), ''] if standing else None)
    lead = ('Cash/check vouchers and refunds paid with the cash drawer’s money.' if tab == 'vouchers'
            else 'Vouchers paid out of the petty cash fund. The cash drawer is not touched.')
    return ui.join([
        ui.raw(f'<form class="form filters" method="get" action="{HOME}"><input type="hidden" name="tab" value="{ui.esc(tab)}">'),
        ui.field('From', 'from', type='date', value=start), ui.field('To', 'to', type='date', value=end),
        ui.raw('<div class="form-actions"><button class="btn btn-secondary" type="submit">Show</button></div></form>'),
        ui.notice(f'Only the latest {SHOWN} are shown. Choose fewer days.', 'warn') if len(rows) > SHOWN else '',
        ui.section(f"{TABS[tab]}: {statements.long_date(start)} to {statements.long_date(end)}", table, lead=lead),
    ])


def _transmittal_tab(req):
    day, batch = _slip_query(req)
    with db.connect() as c:
        slip = transmittal.build(c, day, batch)
        settings = statements.office_settings(c)
    query = urlencode({'date': day, 'batch': batch})
    return ui.join([
        ui.raw(f'<form class="form filters" method="get" action="{HOME}"><input type="hidden" name="tab" value="transmittal">'),
        ui.field('Day', 'date', type='date', value=day),
        ui.select('Batch', 'batch', list(transmittal.BATCHES.items()), value=batch),
        ui.raw('<div class="form-actions"><button class="btn btn-secondary" type="submit">Show</button></div></form>'),
        ui.notice('Morning is every receipt saved before 12 noon, afternoon the rest. The gate collection is on the afternoon '
                  'and whole day slips.', 'info', action=ui.button_link(f'{HOME}/transmittal/print?{query}', 'Print the slip')),
        ui.raw(f'<div class="table-wrap">{slip_html(slip, settings, req.user["display_name"])}</div>'),
    ])


@route('GET', f'{HOME}/transmittal/print', roles=REPORT_ROLES)
def print_transmittal(req):
    day, batch = _slip_query(req)
    with db.connect() as c:
        slip = transmittal.build(c, day, batch)
        settings = statements.office_settings(c)
    back = f"{HOME}?{urlencode({'tab': 'transmittal', 'date': day, 'batch': batch})}"
    toolbar = (f'<div class="doc-toolbar no-print">{ui.crumbs([REPORTS_CRUMB, ("Cash out", back), "Print"])}'
               '<button class="btn btn-primary" type="button" data-print>Print</button>'
               f'<a class="btn btn-secondary" href="{ui.esc(back)}">Back</a></div>')
    return Response(200, ui.document('Transmittal slip', ui.raw(toolbar + slip_html(slip, settings, req.user['display_name'])))
                    .encode('utf-8'))


def _slip_query(req):
    day = req.query.get('date', '') or db.today()
    try:
        if not DATE_PATTERN.fullmatch(day):
            raise ValueError
        date.fromisoformat(day)
    except ValueError:
        raise UserError('Choose a real day.') from None
    return day, req.list_filter('batch', tuple(transmittal.BATCHES), default='day')


# The office's own slip (Lucille, 2026-12-12: "the half of the paper in size", same layout): its printed words.
FORM_WORDS = {
    'Sticker': 'STICKER', 'Basketball court 1A': 'BB COURT - 1A', 'Basketball court 1D': 'BB COURT - 1D', 'Swimming pool': 'S. POOL',
    'Advance': 'advance', 'Current': 'current', 'Previous': 'prev', 'Previous sys. loss': 'prev sys loss', 'Old account': 'old acct',
    'Old sys. loss': 'old sys loss', 'Current sys. loss': 'current sys loss', 'Penalty': 'penalty',
}
METHOD_WORDS = {'cash': 'CASH', 'check': 'CHECK', 'transfer': 'Bank Transfer/GCash', 'other': 'Other'}


def slip_html(slip, settings, prepared_by):
    """The slip as printed (half a sheet, the office's form: particulars on the left, the breakdowns on the right), also
    shown on the report page. The figures are transmittal.build's; only the words and boxes follow the paper."""
    e = ui.esc
    water = ''.join(_line(f'WATER - {label}' if key == 'cash' else f'- {label}', cents, receipt=True)
                    for key, label, cents in _methods(slip.water))
    misc_methods = ''.join(_line(f'- {label}', cents, receipt=True, indent=True) for _, label, cents in _methods(slip.misc))
    right = ''.join([
        _box('Water coll. Breakdown:', 'ts-yellow', ''.join(_line(FORM_WORDS.get(label, label), cents) for label, cents in slip.water.rows)),
        _box('Gate Collection:', 'ts-blue', _line('Gate collection', slip.gate_cents, receipt=True)),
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
    paid_out = ''
    if slip.paid_out:
        listed = ', '.join(f"CV {row['voucher_no']}" for row in slip.paid_out)
        paid_out = (f'<p>Less cash paid out from the drawer ({e(listed)}): {_figure(slip.paid_out_cents)} · '
                    f'<strong>Cash to deposit {_figure(methods["cash"] - slip.paid_out_cents)}</strong></p>')
    return f"""<section class="doc ts-slip">
<header class="ts-head"><div><p>TO : <strong>{e(transmittal.BANK)}</strong></p><p>FR : {e(settings['association_name'])}</p></div>
<h1>TRANSMITTAL SLIP</h1><p class="ts-date">Date: <strong>{e(statements.long_date(slip.day))} · {e(BATCH_WORDS[slip.batch])}</strong></p></header>
<div class="ts-cols"><div>
<table class="ts-box"><thead><tr><th>PARTICULARS:</th><th></th><th class="ts-rcv">Recvd by:</th></tr></thead><tbody>{water}
{_total('Total Water', slip.water.total)}</tbody></table>
<table class="ts-box"><tbody>{''.join(_line(FORM_WORDS.get(label, label), cents) for label, cents in slip.misc.rows)}
{_total('Total Miscellaneous', slip.misc.total)}{misc_methods}</tbody></table>
<div class="ts-foot"><p>{funds_line}</p>{paid_out}<p>Prepared by: <strong>{e(prepared_by)}</strong></p></div>
</div><div>{right}</div></div>
</section>"""


BATCH_WORDS = {'day': 'AM & PM', 'am': 'AM', 'pm': 'PM'}   # as the office writes it beside the date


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
