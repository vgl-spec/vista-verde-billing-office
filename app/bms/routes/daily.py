"""Daily collections: one day's receipts per fund (water, dues, miscellaneous, cash bond) in the office's own columns,
the pieces counted for each bank deposit, and the printed report."""
from urllib.parse import urlencode

from .. import UserError, audit, cash_drawer, cash_out, db, funds, ledger, spoiled, statements, ui
from ..funds import FUNDS
from ..http import DATE_PATTERN, NotFound, Redirect, Response, route
from ..money import format_pesos
from ..receipts import METHOD_LABELS
from .drawer import COUNT_FORM, count_grid, counts_table

DAILY_ROLES = ('admin', 'staff', 'cashier')
HOME = '/payments/daily'
CASHIER_CRUMB = ('Cashier', '/payments/cashier')
DAILY_CRUMB = ('Daily collections', HOME)
SUMMARY_METHODS = ('cash', 'check', 'gcash', 'bank')
CASH_OUT = '/payments/cash-out'


@route('GET', HOME, roles=DAILY_ROLES)
def daily_report(req):
    day = _day(req.query.get('date', ''))
    with db.connect() as c:
        sheets = funds.day_sheets(c, day)
        counts = funds.deposit_counts(c, day)
        voided = c.scalar("SELECT COUNT(*) FROM payments WHERE paid_on = ? AND status = 'voided'", (day,))
        spoiled_today = spoiled.of_day(c, day)
        paid_out = cash_out.of_day(c, day)
    from_drawer = cash_out.drawer_paid_out_by_fund(paid_out)
    query = urlencode({'date': day})
    actions = ui.join([ui.button_link(f'{HOME}/print?{query}', 'Print the report'),
                       ui.button_link(f'/exports/daily?{query}&format=xlsx', 'Download Excel', kind='secondary')])
    body = ui.join([
        ui.heading('Daily collections', statements.weekday_date(day), actions=actions, crumbs=[CASHIER_CRUMB, 'Daily collections']),
        ui.raw(f'<form class="form filters" method="get" action="{HOME}">'),
        ui.field('Day', 'date', type='date', value=day),
        ui.raw('<div class="form-actions"><button class="btn btn-secondary" type="submit">Show</button></div></form>'),
        ui.notice(f"{voided} voided receipt{'s' if voided != 1 else ''} on this day, not counted below.", 'info') if voided else '',
        _spoiled_notice(spoiled_today),
        ui.section('Summary', _summary_table(sheets),
                   lead='Each fund has its own receipts and its own bank account. The funds add up to the day’s collections.'),
        _paid_out_section(paid_out),
        *(_fund_section(fund, sheets[fund], counts.get(fund), day, from_drawer.get(fund, 0)) for fund in FUNDS
          if sheets[fund] or fund != 'cash_bond'),
    ])
    return req.page('Daily collections', body, active='payments', live=('payments', 'ledger_entries'))


def _spoiled_notice(rows):
    if not rows:
        return ''
    listed = ', '.join(f"{r['receipt_type']} {r['receipt_no']} ({r['reason']})" for r in rows)
    return ui.notice(f"Spoiled, no money ({len(rows)}): {listed}.", 'info', action=ui.button_link('/payments/spoiled', 'Spoiled receipts', kind='secondary'))


def _summary_table(sheets):
    rows, foot = [], [0] * (len(SUMMARY_METHODS) + 2)
    for fund, label in FUNDS.items():
        totals = funds.method_totals(sheets[fund])
        shown = [totals.get(method, 0) for method in SUMMARY_METHODS]
        shown += [sum(totals.values()) - sum(shown), sum(totals.values())]
        rows.append([label, str(len(sheets[fund]))] + [ui.money(cents) for cents in shown])
        foot = [a + b for a, b in zip(foot, shown)]
    return ui.table(['Fund', 'Receipts'] + [METHOD_LABELS[m] for m in SUMMARY_METHODS] + ['Other', 'Total'], rows, fixed_order=True,
                    numeric_cols=range(1, 8), foot=['Total', ''] + [ui.money(cents) for cents in foot])


def _paid_out_section(rows):
    """The day's cash/check vouchers and refunds: money that left, so the cash for the bank is that much less."""
    if not rows:
        return ''
    table = ui.table(['CV', 'Kind', 'Paid to', 'What for', 'From', 'Fund', 'Amount'],
                     [[ui.raw(f'<a href="{CASH_OUT}/{ui.esc(r["id"])}">{ui.esc(r["voucher_no"])}</a>'), _paid_out_kind(r), r['paid_to'],
                       r['particulars'], cash_out.SOURCES[r['source']], FUNDS[r['fund']], ui.money(r['amount_cents'])] for r in rows],
                     numeric_cols=(6,), fixed_order=True, foot=['Total', '', '', '', '', '', ui.money(sum(r['amount_cents'] for r in rows))])
    return ui.section('Paid out: cash/check vouchers and refunds', table,
                      lead='Not taken off the collections above. What came out of the drawer is taken off the cash each fund has for the bank.')


def _paid_out_kind(row):
    return f"Refund of {row['receipt']}" if row['kind'] == 'refund' else 'Cash/check voucher'


def _fund_section(fund, lines, count, day, paid_out=0):
    """`paid_out`: cash of this fund paid out of the drawer by vouchers and refunds, not in the cash for the bank."""
    cash = funds.method_totals(lines).get('cash', 0) - paid_out
    parts = [_sheet_table(fund, lines)]
    if fund == 'misc' and lines:
        parts.append(ui.table(['For', 'Receipts', 'Total'], [[label, str(n), ui.money(cents)] for label, n, cents in funds.kind_totals(lines)],
                              numeric_cols=(1, 2), fixed_order=True))
    if count:
        difference = count['total_cents'] - cash
        words = 'the same as the cash for the bank' if not difference else f"{format_pesos(abs(difference))} {'more' if difference > 0 else 'less'} than the cash for the bank"
        parts.append(ui.notice(f"Counted for the bank by {count['counted_name'] or 'another office'}, {db.office_minute(count['counted_at'])}: "
                               f"{format_pesos(count['total_cents'])}, {words}.", 'success' if not difference else 'warn'))
        parts.append(counts_table(cash_drawer.load_counts(count['counts'])))
    if lines or count:
        parts += [ui.raw('<div class="form-actions">'),
                  ui.button_link(f'{HOME}/count?{urlencode({"date": day, "fund": fund})}',
                                 'Count the cash again' if count else 'Count the cash for the bank', kind='secondary'),
                  ui.raw('</div>')]
    received = f"{format_pesos(cash + paid_out)} of it cash" + (f', {format_pesos(paid_out)} paid out of the drawer, {format_pesos(cash)} for the bank'
                                                              if paid_out else '')
    return ui.section(FUNDS[fund], ui.join(parts), lead=f'{format_pesos(sum(line.cents for line in lines))} from {len(lines)} '
                                                        f"receipt{'s' if len(lines) != 1 else ''}, {received}.")


def _sheet_table(fund, lines):
    columns = funds.used_columns(fund, lines)
    headers, first = _headers(fund, columns)
    rows = [[ui.raw(f'<a href="/payments/{ui.esc(line.payment_id)}">{ui.esc(line.receipt)}</a>'), line.name, line.phase or 'Not a homeowner',
             *_particulars(fund, line), METHOD_LABELS[line.method], ui.money(line.cents),
             *(ui.money(line.columns[part]) if line.columns.get(part) else '' for part, _ in columns)] for line in lines]
    foot = ['Total'] + [''] * (first - 2) + [ui.money(sum(line.cents for line in lines))]
    foot += [ui.money(sum(line.columns.get(part, 0) for line in lines)) for part, _ in columns]
    return ui.table(headers, rows, empty='No receipts on this day.', numeric_cols=range(first - 1, len(headers)), fixed_order=len(lines) < 2,
                    foot=foot if lines else None, keys=[line.payment_id for line in lines])


def _headers(fund, columns):
    """(column headings, how many come before the split columns)."""
    headers = ['Receipt', 'Name', 'Phase', *(('Kind', 'Details') if fund == 'misc' else ('Particulars',)), 'Paid by', 'Amount']
    return headers + [label for _, label in columns], len(headers)


def _particulars(fund, line):
    if fund != 'misc':
        return (line.particulars,)
    kind = ledger.MISC_KINDS.get(line.kind, line.kind)
    details = line.particulars.removeprefix(kind).removeprefix(', ') if line.kind != 'others' else line.particulars
    return kind, details


# --- the printed report ------------------------------------------------------------------------------------------

@route('GET', f'{HOME}/print', roles=DAILY_ROLES)
def print_daily(req):
    day = _day(req.query.get('date', ''))
    with db.connect() as c:
        sheets = funds.day_sheets(c, day)
        counts = funds.deposit_counts(c, day)
        settings = statements.office_settings(c)
        paid_out = cash_out.of_day(c, day)
    e = ui.esc
    pages = []
    for fund, label in FUNDS.items():
        if not sheets[fund]:
            continue
        pages.append(f"""<section class="doc doc-page dc-sheet">
<header class="dc-head"><p class="soa-org-name">{e(settings['association_name'])}</p>
<h1>Daily collection report: {e(label)}</h1><p>{e(statements.weekday_date(day))}</p></header>
{_print_table(fund, sheets[fund])}
<div class="dc-foot">{_print_methods(sheets[fund])}{_print_counts(counts.get(fund))}
<div class="dc-sign"><p>Prepared by</p><p class="dc-line">{e(req.user['display_name'])}</p><p>Received by</p><p class="dc-line">&nbsp;</p></div></div>
</section>""")
    if paid_out:
        pages.append(f"""<section class="doc doc-page dc-sheet">
<header class="dc-head"><p class="soa-org-name">{e(settings['association_name'])}</p>
<h1>Cash paid out: vouchers and refunds</h1><p>{e(statements.weekday_date(day))}</p></header>
{_print_paid_out(paid_out)}
<div class="dc-foot"><div class="dc-sign"><p>Prepared by</p><p class="dc-line">{e(req.user['display_name'])}</p><p>Approved by</p><p class="dc-line">&nbsp;</p></div></div>
</section>""")
    toolbar = (f'<div class="doc-toolbar no-print">{ui.crumbs([CASHIER_CRUMB, DAILY_CRUMB, "Print"])}'
               '<button class="btn btn-primary" type="button" data-print>Print</button>'
               f'<a class="btn btn-secondary" href="{HOME}?{urlencode({"date": day})}">Back</a>'
               '<p class="muted">One report for each fund, on its own page. A4, landscape.</p></div>')
    body = ''.join(pages) or '<section class="doc"><p>No payments were received on this day.</p></section>'
    return Response(200, ui.document('Daily collection report', ui.raw(toolbar + body), stylesheet='print-landscape.css').encode('utf-8'))


def _print_table(fund, lines):
    e = ui.esc
    columns = funds.used_columns(fund, lines)
    headers, first = _headers(fund, columns)
    head = ''.join(f'<th{" class=num" if i >= first - 1 else ""}>{e(h)}</th>' for i, h in enumerate(headers))
    rows = ''
    for line in lines:
        words = [line.receipt, line.name, line.phase, *_particulars(fund, line), METHOD_LABELS[line.method]]
        money = [line.cents] + [line.columns.get(part, 0) for part, _ in columns]
        rows += ('<tr>' + ''.join(f'<td>{e(w)}</td>' for w in words)
                 + ''.join(f'<td class="num">{_figure(cents) if cents else ""}</td>' for cents in money) + '</tr>')
    totals = [sum(line.cents for line in lines)] + [sum(line.columns.get(part, 0) for line in lines) for part, _ in columns]
    foot = (f'<tr class="dc-total"><td colspan="{first - 1}">Total, {len(lines)} receipt{"s" if len(lines) != 1 else ""}</td>'
            + ''.join(f'<td class="num">{_figure(cents)}</td>' for cents in totals) + '</tr>')
    return f'<table class="rs-table dc-table"><thead><tr>{head}</tr></thead><tbody>{rows}{foot}</tbody></table>'


def _print_paid_out(rows):
    e = ui.esc
    body = ''.join(f"<tr><td>{e(r['voucher_no'])}</td><td>{e(_paid_out_kind(r))}</td><td>{e(r['paid_to'])}</td><td>{e(r['particulars'])}</td>"
                   f"<td>{e(cash_out.SOURCES[r['source']])}</td><td>{e(FUNDS[r['fund']])}</td><td class=\"num\">{_figure(r['amount_cents'])}</td></tr>"
                   for r in rows)
    total = sum(r['amount_cents'] for r in rows)
    return ('<table class="rs-table dc-table"><thead><tr><th>CV</th><th>Kind</th><th>Paid to</th><th>What for</th><th>From</th><th>Fund</th>'
            f'<th class="num">Amount</th></tr></thead><tbody>{body}<tr class="dc-total"><td colspan="6">Total, {len(rows)} paid out</td>'
            f'<td class="num">{_figure(total)}</td></tr></tbody></table>')


def _print_methods(lines):
    totals = funds.method_totals(lines)
    rows = ''.join(f'<tr><td>{ui.esc(label)}</td><td class="num">{_figure(totals[method])}</td></tr>'
                   for method, label in METHOD_LABELS.items() if totals.get(method))
    return f'<table class="dc-table"><thead><tr><th>Paid by</th><th class="num">Amount</th></tr></thead><tbody>{rows}</tbody></table>'


def _print_counts(count):
    """The pieces counted for the bank, or empty lines to write them on."""
    counts = cash_drawer.load_counts(count['counts']) if count else {}
    rows = ''
    for denomination in cash_drawer.DENOMINATIONS:
        pieces = counts.get(str(denomination), 0)
        rows += (f'<tr><td>{cash_drawer.denomination_label(denomination)}</td><td class="num">{pieces or ""}</td>'
                 f'<td class="num">{_figure(pieces * denomination) if pieces else ""}</td></tr>')
    coins = counts.get(cash_drawer.LOOSE_COINS, 0)
    rows += f'<tr><td>Coins below ₱1</td><td></td><td class="num">{_figure(coins) if coins else ""}</td></tr>'
    total = _figure(count['total_cents']) if count else ''
    return ('<table class="dc-table"><thead><tr><th>Cash for the bank</th><th class="num">Pieces</th><th class="num">Amount</th></tr></thead>'
            f'<tbody>{rows}<tr class="dc-total"><td colspan="2">Total cash</td><td class="num">{total}</td></tr></tbody></table>')


def _figure(cents):
    return format_pesos(cents).lstrip('₱')


# --- the pieces of a bank deposit ----------------------------------------------------------------------------------

@route('GET', f'{HOME}/count', roles=DAILY_ROLES)
def count_form(req):
    day, fund = _day(req.query.get('date', '')), _fund(req.query.get('fund', ''))
    with db.connect() as c:
        cash = funds.method_totals(funds.day_sheets(c, day)[fund]).get('cash', 0)
        count = funds.deposit_counts(c, day).get(fund)
    values = cash_drawer.count_form_values(cash_drawer.load_counts(count['counts'])) if count else {}
    form = ui.form(f'{HOME}/count', req.user['csrf'], ui.join([
        # The count this page was drawn from: one saved meanwhile on another computer is never overwritten unseen.
        ui.raw(f'<input type="hidden" name="date" value="{ui.esc(day)}"><input type="hidden" name="fund" value="{ui.esc(fund)}">'
               f'<input type="hidden" name="drawn" value="{ui.esc(count["counted_at"] if count else "")}">'),
        count_grid(values), ui.remarks(),
    ]), 'Save the count', secondary=ui.button_link(_href(day), 'Cancel', kind='secondary'), attrs=COUNT_FORM)
    body = ui.join([
        ui.heading(f'{FUNDS[fund]}: cash for the bank', f'{statements.weekday_date(day)}. Cash received: {format_pesos(cash)}.',
                   crumbs=[CASHIER_CRUMB, (DAILY_CRUMB[0], _href(day)), 'Count']),
        ui.well(form)])
    return req.page('Cash for the bank', body, active='payments', live=False)


@route('POST', f'{HOME}/count', roles=DAILY_ROLES)
def save_count(req, c):
    day, fund = req.date('date', 'Day'), _fund(req.form.get('fund', ''))
    counts = cash_drawer.parse_counts(req.form)
    values = {'counts': cash_drawer.dump_counts(counts), 'total_cents': cash_drawer.count_total(counts),
              'counted_by': req.user['id'], 'counted_at': db.now()}
    old = c.one('SELECT * FROM deposit_counts WHERE business_date = ? AND fund = ?', (day, fund))
    changed = UserError('Somebody else saved this count since this page was opened. Open it again and check.')
    if (old['counted_at'] if old else '') != req.form.get('drawn', ''):
        raise changed
    if old:
        if not c.update('deposit_counts', old['id'], values, only_if={'counted_at': old['counted_at']}):
            raise changed
        count_id = old['id']
    else:
        try:
            count_id = c.insert('deposit_counts', {'business_date': day, 'fund': fund, **values})
        except db.IntegrityError:
            raise changed from None
    audit.log(c, req.user, 'deposit.count', 'deposit', count_id, {'counts': old['counts']} if old else None,
              {'business_date': day, 'fund': fund, 'counts': values['counts'], 'total_cents': values['total_cents']})
    return Redirect(_href(day), ('success', f'{FUNDS[fund]}: {format_pesos(values["total_cents"])} counted for the bank.'))


def _href(day):
    return f'{HOME}?{urlencode({"date": day})}'


def _day(text):
    if not text:
        return db.today()
    if not DATE_PATTERN.fullmatch(text):
        raise NotFound('That is not a date.')
    try:
        statements.long_date(text)
    except ValueError:
        raise NotFound('That is not a date.') from None
    return text


def _fund(text):
    if text not in FUNDS:
        raise NotFound('That fund was not found.')
    return text
