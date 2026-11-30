"""Compare with Excel: each day's collections in the cashier's workbook beside what is recorded here."""
from urllib.parse import urlencode

from .. import compare, db, statements, ui
from ..funds import FUNDS
from ..http import PERIOD_PATTERN, NotFound, route
from .cashbook import CRUMB, HOME
from .payments import CASHIER_CRUMB, CASHIER_ROLES, _query_date

COMPARE = f'{HOME}/compare'


@route('GET', COMPARE, roles=CASHIER_ROLES)
def compare_page(req):
    day = _query_date(req, 'day', '')
    with db.connect() as c:
        latest = c.scalar('SELECT MAX(paid_on) FROM cashbook_rows') or db.today()
        month = day[:7] if day else req.query.get('month', '') or latest[:7]
        if not PERIOD_PATTERN.fullmatch(month):
            raise NotFound('That month is not valid.')
        days = compare.compare_days(c, day or f'{month}-01', day or f'{month}-31')
    body = _day_body(req, day, days) if day else _month_body(month, days)
    return req.page('Compare with Excel', body, active='payments')


def _month_body(month, days):
    rows = []
    for d in days:
        excel, system = sum(d.excel.values()), sum(d.system.values())
        rows.append([ui.raw(f'<a href="{COMPARE}?{urlencode({"day": d.day})}">{ui.esc(statements.long_date(d.day))}</a>'), ui.money(excel), ui.money(system),
                     ui.money(system - excel), f'{len(d.receipts):,}', f'{len(d.different):,}',
                     ui.pill('Same', 'success') if not d.different else ui.pill('Look', 'warn')])
    total = [sum(sum(d.excel.values()) for d in days), sum(sum(d.system.values()) for d in days)]
    return ui.join([
        ui.heading('Compare with Excel', 'The collections of each day in the uploaded workbook beside what is recorded here.',
                   crumbs=[CASHIER_CRUMB, CRUMB, 'Compare']),
        ui.raw(f'<form class="form filters" method="get" action="{COMPARE}">'), ui.field('Month', 'month', type='month', value=month),
        ui.raw('<div class="form-actions"><button class="btn btn-secondary" type="submit">Show</button></div></form>'),
        ui.notice('Upload the workbook again first, so both sides are as of the same moment. Uploading records nothing.'),
        ui.table(['Day', 'Excel', 'This system', 'Difference', 'Receipts', 'To look at', ''], rows, fixed_order=True, numeric_cols=(1, 2, 3, 4, 5),
                 empty='No workbook receipts of this month. Upload the workbook on Excel receipts.',
                 foot=['Total', ui.money(total[0]), ui.money(total[1]), ui.money(total[1] - total[0]), '', '', ''] if days else None)])


def _day_body(req, day, days):
    crumbs = [CASHIER_CRUMB, CRUMB, ('Compare', f'{COMPARE}?{urlencode({"month": day[:7]})}'), statements.long_date(day)]
    if not days:
        return ui.join([ui.heading('Compare with Excel', statements.weekday_date(day), crumbs=crumbs),
                        ui.empty('The uploaded workbook has no receipts on this day.')])
    [found] = days
    show = req.list_filter('show', ('different', 'all'), default='different')
    shown = found.different if show == 'different' else found.receipts
    return ui.join([
        ui.heading('Compare with Excel', statements.weekday_date(day), crumbs=crumbs),
        ui.table(['Fund', 'Excel', 'This system', 'Difference'],
                 [[FUNDS[fund] + (' and cash bond' if fund == 'misc' else ''), ui.money(found.excel[fund]), ui.money(found.system[fund]), ui.money(found.system[fund] - found.excel[fund])]
                  for fund in compare.WORKBOOK_FUNDS], numeric_cols=(1, 2, 3), fixed_order=True),
        ui.tabs([{'label': f'To look at ({len(found.different):,})', 'href': f'{COMPARE}?{urlencode({"day": day})}', 'current': show == 'different',
                  'dot': bool(found.different)},
                 {'label': f'All receipts ({len(found.receipts):,})', 'href': f'{COMPARE}?{urlencode({"day": day, "show": "all"})}', 'current': show == 'all'}]),
        ui.table(['Receipt', 'Name', 'Excel', 'This system', 'What to look at'],
                 [[_link(r), r.name or ('(no name)'), '' if r.excel_cents is None else ui.money(r.excel_cents),
                   '' if r.system_cents is None else ui.money(r.system_cents),
                   '; '.join(r.differences + (['Name to follow'] if r.is_unnamed else [])) or 'Same'] for r in shown],
                 numeric_cols=(2, 3), fixed_order=True, empty='Everything on this day is the same on both sides.')])


def _link(receipt):
    href = f'/payments/{receipt.payment_id}' if receipt.payment_id else f'{HOME}/{receipt.row_id}'
    return ui.raw(f'<a href="{ui.esc(href)}">{ui.esc(receipt.label)}</a>')
