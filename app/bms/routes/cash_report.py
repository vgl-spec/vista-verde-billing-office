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


def slip_html(slip, settings, prepared_by):
    """The slip as printed, also shown on the report page."""
    e = ui.esc
    left = ''.join([
        _group('Water', _methods(slip.water) + _total('Total water', slip.water.total)),
        _group('Miscellaneous', _rows(slip.misc.rows) + _methods(slip.misc, indent=True) + _total('Total miscellaneous', slip.misc.total)),
    ])
    right = ''.join([
        _group('Water collection breakdown', _rows(slip.water.rows) + _total('Total water', sum(c for _, c in slip.water.rows))),
        _group('Gate collection', _rows([('Gate collection', slip.gate_cents)])),
        _group('Cash bond', _methods(slip.cash_bond) + _total('Total cash bond', slip.cash_bond.total)),
        # Lucille (2026-12-11): "After Cash Bond pls add Others (for deposits not income related)", on every slip.
        _group('Others (deposits, not income)', _rows(slip.deposits.rows or [('None', 0)]) + _total('Total others', slip.deposits.total)),
        _group('Monthly dues', _rows(slip.dues.rows) + _methods(slip.dues, indent=True) + _total('Total monthly dues', slip.dues.total)),
    ])
    methods = slip.methods
    grand = ''.join(f'<tr><td>{e(label)}</td><td class="num">{_figure(methods[key])}</td></tr>'
                    for key, label in transmittal.METHOD_GROUPS.items() if key != 'other' or methods[key])
    grand += f'<tr class="dc-total"><td>Total</td><td class="num">{_figure(sum(methods.values()))}</td></tr>'
    if slip.paid_out:
        listed = ', '.join(f"CV {row['voucher_no']}" for row in slip.paid_out)
        grand += (f'<tr><td>Less cash paid out from the drawer ({e(listed)})</td><td class="num">{_figure(slip.paid_out_cents)}</td></tr>'
                  f'<tr class="dc-total"><td>Cash to deposit</td><td class="num">{_figure(methods["cash"] - slip.paid_out_cents)}</td></tr>')
    return f"""<section class="doc doc-page ts-slip">
<header class="dc-head"><p class="soa-org-name">{e(settings['association_name'])}</p><h1>Transmittal slip</h1>
<p>To: <strong>{e(transmittal.BANK)}</strong> · From: {e(settings['association_name'])}</p>
<p>{e(statements.weekday_date(slip.day))} · {e(transmittal.BATCHES[slip.batch])}</p></header>
<div class="ts-grid"><table class="rs-table dc-table ts-table"><thead><tr><th>Particulars</th><th class="num">Amount</th><th>Recvd by</th></tr></thead>
<tbody>{left}</tbody></table>
<table class="rs-table dc-table ts-table"><thead><tr><th>Breakdown</th><th class="num">Amount</th><th>Recvd by</th></tr></thead>
<tbody>{right}</tbody></table></div>
<table class="rs-table dc-table ts-total"><thead><tr><th>All funds</th><th class="num">Amount</th></tr></thead><tbody>{grand}</tbody></table>
<div class="dc-foot"><div class="dc-sign"><p>Prepared by</p><p class="dc-line">{e(prepared_by)}</p></div>
<div class="dc-sign"><p>Checked by</p><p class="dc-line">&nbsp;</p></div><div class="dc-sign"><p>Received by (bank)</p><p class="dc-line">&nbsp;</p></div></div>
</section>"""


def _group(title, rows):
    return f'<tr class="ts-group"><td colspan="3">{ui.esc(title)}</td></tr>{rows}'


def _rows(rows, indent=False):
    css = ' class="ts-indent"' if indent else ''
    return ''.join(f'<tr><td{css}>{ui.esc(label)}</td><td class="num">{_figure(cents)}</td><td></td></tr>' for label, cents in rows)


def _methods(fund, indent=False):
    """Cash, check and bank transfer or GCash of a fund. Under a list of kinds (indent) they get a "Paid by" line, so they
    are not read as more kinds."""
    shown = [(label, fund.methods.get(key, 0)) for key, label in transmittal.METHOD_GROUPS.items() if key != 'other' or fund.methods.get(key)]
    return ('<tr class="ts-sub"><td colspan="3">Paid by</td></tr>' if indent else '') + _rows(shown, indent)


def _total(label, cents):
    return f'<tr class="dc-total"><td>{ui.esc(label)}</td><td class="num">{_figure(cents)}</td><td></td></tr>'


def _figure(cents):
    return format_pesos(cents).lstrip('₱') if cents else '-'
