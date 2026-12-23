"""Reports, disconnection notices, the alerts page and CSV/XLSX exports."""
import json
import math
import re
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlencode

from .. import UserError, alerts, audit, billing, cash_out, cashier, db, exports, funds, ledger, payment_details, receipt_numbers, receipts, statements, ui, year_sheets
from ..http import HttpError, NotFound, Redirect, Response, route
from ..money import format_reading
from .accounts import load_phases, phase_field, search_clause

REPORT_ROLES = ('admin', 'staff')
ALL_ROLES = ('admin', 'staff', 'cashier')
RESOLVE_ROLES = ('admin', 'staff')
PAGE_SIZE = 50
# Sortable columns of the paged reports: column index -> public key. The keys map to Python sort keys
# (rows computed in memory) or SQL (usage) in each report's own whitelist below.
AGING_SORT_COLUMNS = {0: 'account', 1: 'name', 2: 'b0', 3: 'b1', 4: 'b2', 5: 'b3', 6: 'total'}
AGING_KEYS = {'account': lambda r: r['account_no'], 'name': lambda r: r['name'].lower(), 'total': lambda r: r['total'],
              **{f'b{i}': (lambda r, i=i: r['buckets'][i]) for i in range(4)}}
DISCONNECT_SORT_COLUMNS = {0: 'account', 1: 'name', 2: 'address', 3: 'since', 4: 'total'}
DISCONNECT_KEYS = {'account': lambda r: r['account_no'], 'name': lambda r: r['name'].lower(),
                   'address': lambda r: r['address'].lower(), 'since': lambda r: r['oldest_period'], 'total': lambda r: r['total']}
USAGE_SORT_COLUMNS = {0: 'account', 1: 'name', 2: 'm0', 3: 'm1', 4: 'm2', 5: 'avg', 6: 'flag'}
USAGE_FLAGS = {'all': 'Everyone', 'flagged': 'Flagged this month', 'zero use': 'Zero use', 'high use': 'High use', 'low use': 'Low use'}
# Aging filter: how overdue the oldest unpaid charge is -> first bucket index that must be owing.
AGING_AGES = {'all': ('Any age', 0), '30': ('Over 30 days', 1), '60': ('Over 60 days', 2), '90': ('Over 90 days', 3)}
MAX_LETTERS = 300
MAX_LISTED_PAID_OUT = 200
ALERTS_PAGE_SIZE = 10     # per section: each kind of alert has its own pages
# Where Done goes back to: the Alerts page only, with its filter, page numbers and section.
ALERTS_ADDRESS = re.compile(r'/alerts(\?[\w=&]*)?(#alerts-[a-z_]+)?')
REPORTS_CRUMB = ('Reports', '/reports')
# Every kind of alert: its section title and what the person reading it has to do. Sections show in this order.
ALERT_GROUPS = {
    'readings_missing': ('Readings still needed', 'Open the list and type the readings. This closes by itself when everybody is read.'),
    'reading_flag': ('Readings to double-check', 'The water used is zero, or much lower or higher than usual. Compare it with the reading '
                     'sheet. Right: press “Mark as done”. Wrong: correct it in Reading & SOA > Enter readings, and it closes by itself '
                     'when the use is normal.'),
    'bills_draft': ('Bills waiting', 'Open the list, check the draft bills and issue them. This closes by itself when no draft is left.'),
    'overdue': ('Overdue balances', 'For information: open the list to see who still owes. Nothing is charged by this alert.'),
    'disconnect_candidate': ('Possible disconnections', 'Open the list, confirm each homeowner with the office and print the notice letters. '
                             'The system never disconnects anybody: after the water is cut, a person presses “Disconnect water” on the '
                             'homeowner’s page.'),
    'import_issue': ('Import problems', 'Open the import and settle each item. It cannot be applied before that.'),
    'sync_conflict': ('Sync conflicts', 'An administrator opens it and chooses which record is right.'),
    'sync_error': ('Sync problems', 'An administrator opens it, or calls for support.'),
    'policy_unconfirmed': ('Rules to confirm', 'An administrator opens it and confirms the billing rules.'),
    'type_check': ('Types to check', 'Open the list and choose residential or commercial. These homeowners get no water bill until then.'),
    'to_settle': ('Cashier: to settle', 'Open the list, give each payment its homeowner and answer the notes of the cashier.'),
    'copy_failed': ('Backups and Excel copies', 'An administrator opens it, checks the free disk space and presses “Save copies now”.'),
}
EXPORT_TYPES = {'csv': 'text/csv; charset=utf-8',
                'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}


# --- menu ------------------------------------------------------------------------------------------------

@route('GET', '/reports', roles=REPORT_ROLES)
def reports_home(req):
    items = [
        ('/payments/daily', 'Daily collections', 'One day’s receipts per fund, in the office’s columns, and the cash counted for the bank.'),
        ('/reports/collections', 'Collections', 'Money received in a date range, by payment method and by cashier, and the cash paid out.'),
        ('/reports/payment-methods', 'Payments by method', 'Cash, checks, GCash and bank transfers of a date range, each payment with its '
                                                          'bank, account and check or reference number, adding up to the total received.'),
        ('/reports/cash-out', 'Cash out', 'Cash/check vouchers and refunds, petty cash, and the transmittal '
                                          'slip to the bank (morning and afternoon).'),
        ('/reports/penalties', 'Penalties paid', 'Penalties taken at the cashier (water tampering and the rest), sorted by '
                                                 'penalty, and the late payment penalties of water bills.'),
        ('/reports/receipt-numbers', 'Receipt numbers', 'Every OR, AR or SI number in order, paid, voided and spoiled, and the '
                                                        'numbers missing between them.'),
        ('/reports/aging', 'Unpaid balances', 'Who owes, and for how long: 0–30, 31–60, 61–90 and over 90 days.'),
        ('/reports/unbilled-months', 'Months never billed', 'Homeowners with a meter reading for a month that no statement '
                                                            'charged and the balance brought from Excel does not hold.'),
        ('/reports/disconnections', 'Disconnection list', 'Homeowners past the allowed delay, with printable notice letters.'),
        ('/reports/phase-totals', 'Totals per phase', 'Each month’s water use and amount to collect per phase, like the office’s '
                                                      'yearly sheets, with every homeowner behind each total.'),
        ('/reports/phase-totals/compare', 'Compare with an Excel workbook', 'Upload an office SOA workbook: every homeowner '
                                                                          'whose water charge differs, why, and what to do.'),
        ('/reports/maynilad', 'Maynilad bill by month', 'January to December: Maynilad cubic metres, the bill and the system '
                                                        'loss of each billing month, as charts and a table.'),
        ('/reports/consumption', 'Water use and system loss', 'Water used per phase compared with the Maynilad bulk rate.'),
        ('/reports/usage', '3-month comparison', 'Each homeowner’s last three months of water use, odd ones flagged.'),
        ('/alerts', 'Alerts', 'Everything that needs someone’s attention.'),
    ]
    rows = [[ui.raw(f'<a href="{href}">{ui.esc(title)}</a>'), text] for href, title, text in items]
    exports_rows = [[d.title, ui.join([ui.button_link(f'/exports/{name}?format=xlsx', 'Excel', kind='secondary'),
                                       ui.button_link(f'/exports/{name}?format=csv', 'CSV', kind='secondary')])]
                    for name, d in exports.DATASETS.items()]
    body = ui.join([ui.heading('Reports'), ui.table(['Report', 'What it shows'], rows),
                    ui.section('Download lists', ui.table(['List', 'Download'], exports_rows),
                               lead='Excel files open directly; CSV files keep the peso sign when opened in Excel.')])
    return req.page('Reports', body, active='reports')


def _export_buttons(name, query):
    return ui.join([ui.button_link(f'/exports/{name}?' + urlencode({**query, 'format': fmt}), label, kind='secondary')
                    for fmt, label in (('xlsx', 'Download Excel'), ('csv', 'Download CSV'))])


def _range_form(action, start, end):
    return ui.join([
        ui.raw(f'<form class="form filters" method="get" action="{ui.esc(action)}">'),
        ui.field('From', 'from', type='date', value=start), ui.field('To', 'to', type='date', value=end),
        ui.raw('<div class="form-actions"><button class="btn btn-primary" type="submit">Show</button></div></form>'),
    ])


# --- collections ----------------------------------------------------------------------------------------

@route('GET', '/reports/collections', roles=REPORT_ROLES)
def collections_report(req):
    start, end = exports.date_range(req.query)
    with db.connect() as c:
        by_method, by_cashier, voided = exports.collection_summary(c, start, end)
        by_fund, by_phase = exports.collection_split(c, start, end)
        by_kind = exports.misc_by_kind(c, start, end)
        paid_out = cash_out.totals_between(c, start, end)
        paid_out_rows = cash_out.standing_between(c, start, end, MAX_LISTED_PAID_OUT + 1)
    total = sum(r['total'] for r in by_method)
    paid_out_total = sum(r['total'] for r in paid_out)
    split = {r['fund']: r['total'] for r in by_fund}
    body = ui.join([
        ui.heading('Collections', f'{statements.long_date(start)} to {statements.long_date(end)}',
                   actions=_export_buttons('collections', {'from': start, 'to': end}), crumbs=[REPORTS_CRUMB, 'Collections']),
        _range_form('/reports/collections', start, end),
        ui.figures([('Total received', str(ui.money(total))), *((label, str(ui.money(split.get(fund, 0)))) for fund, label in funds.FUNDS.items()),
                    ('Payments', f"{sum(r['n'] for r in by_method):,}"),
                    ('Voided (not counted)', f"{voided['n']:,}", str(ui.money(voided['total']))),
                    ('Total cash out (vouchers, refunds)', str(ui.money(paid_out_total))),
                    ('Received less cash out', str(ui.money(total - paid_out_total)))]),
        ui.section('What was paid for', ui.table(
            ['Paid for', 'Payments', 'Total'],
            [[_receipts_link(start, end, funds.FUNDS[r['fund']], fund=r['fund']), f"{r['n']:,}", ui.money(r['total'])] for r in by_fund],
            empty='No payments in this range.', numeric_cols=(1, 2)),
            lead='One receipt can pay several parts, so it is counted once in each part it paid. Press a part to see its receipts.'),
        ui.section('Miscellaneous by kind', ui.table(
            ['Kind of fee', 'Receipts', 'Total'],
            [[_receipts_link(start, end, ledger.MISC_KINDS.get(kind, kind or 'Not named'), kind=kind) if kind in funds.FEE_KINDS else
              ledger.MISC_KINDS.get(kind, kind or 'Not named'), f'{n:,}', ui.money(total)] for kind, n, total in by_kind],
            empty='No miscellaneous payments in this range.', numeric_cols=(1, 2), fixed_order=True),
            lead='Cash bonds and other deposits are listed here too. Press a kind to see its receipts and what was typed in Details.'),
        ui.section('By phase', ui.join([
            ui.bar_chart('Money received from each phase', [(r['phase'], r['total'], ui.money(r['total'])) for r in by_phase]),
            ui.table(['Phase', 'Payments', 'Total'], [[r['phase'], f"{r['n']:,}", ui.money(r['total'])] for r in by_phase],
                     empty='No payments in this range.', numeric_cols=(1, 2))])),
        ui.section('By payment method', ui.table(['Method', 'Payments', 'Total'],
                                                 [[_receipts_link(start, end, r['method'].title(), method=r['method']),
                                                   f"{r['n']:,}", ui.money(r['total'])] for r in by_method],
                                                 empty='No payments in this range.', numeric_cols=(1, 2))),
        ui.section('By cashier', ui.table(['Cashier', 'Payments', 'Total'],
                                          [[r['cashier'] or 'Other office', f"{r['n']:,}", ui.money(r['total'])] for r in by_cashier],
                                          empty='No payments in this range.', numeric_cols=(1, 2))),
        _cash_out_section(paid_out, paid_out_rows, paid_out_total),
    ])
    return req.page('Collections', body, active='reports')


def _receipts_link(start, end, text, **filters):
    """A report line's words as a link to the posted receipts behind it on the Payments list (Jorell, 2026-12-11)."""
    query = urlencode({'from': start, 'to': end, 'status': 'posted', **filters})
    return ui.raw(f'<a href="/payments?{ui.esc(query)}">{ui.esc(text)}</a>')


def _cash_out_section(totals, rows, total):
    """Money paid out in the range (Jorell, 2026-12-10: "kailangan may report yun"): what each kind and source came to,
    then the vouchers and refunds one by one. Total received above stays what came in."""
    summary = ui.table(['Paid out', 'From', 'Vouchers', 'Total'],
                       [[cash_out.KINDS[r['kind']], cash_out.SOURCES[r['source']], f"{r['n']:,}", ui.money(r['total'])] for r in totals],
                       foot=['Total cash out', '', f"{sum(r['n'] for r in totals):,}", ui.money(total)], numeric_cols=(2, 3),
                       fixed_order=True, empty='No cash/check vouchers or refunds in this range.')
    listed = rows[:MAX_LISTED_PAID_OUT]
    lines = ui.table(['Date', 'Voucher', 'Kind', 'Paid to', 'What for', 'From', 'Fund', 'Amount'],
                     [[statements.long_date(r['paid_on']), ui.raw(f'<a href="/payments/cash-out/{ui.esc(r["id"])}">{ui.esc(cash_out.label(r))}</a>'),
                       cash_out.kind_words(r), r['paid_to'], r['particulars'],
                       cash_out.SOURCES[r['source']], funds.FUNDS[r['fund']], ui.money(r['amount_cents'])] for r in listed],
                     numeric_cols=(7,), fixed_order=True) if listed else ''
    more = ui.notice(f'Only the first {MAX_LISTED_PAID_OUT:,} are listed. Choose fewer days to see the rest.', 'info') \
        if len(rows) > MAX_LISTED_PAID_OUT else ''
    return ui.section(f'Cash out: {ui.money(total)}', ui.join([summary, lines, more]),
                      lead='Cash/check vouchers and refunds recorded by the accounting. Not taken off Total received. '
                           'A check that refills the petty cash is not listed: the petty cash vouchers it pays back are.')


# --- Maynilad bill by month -------------------------------------------------------------------------------------

@route('GET', '/reports/maynilad', roles=REPORT_ROLES)
def maynilad_report(req):
    """The Maynilad figures typed on Admin > Maynilad bill, January to December of one year (Jorell, 2026-12-11). Three
    charts, one per measure, never two scales on one chart. A figure nobody typed shows the office's yearly Excel sheet,
    slanted, when that sheet was brought in (Reports > Totals per phase), and is blank otherwise."""
    this_year = int(db.today()[:4])
    year = req.query.get('year', '') or str(this_year)
    if not year.isdigit() or not 2000 <= int(year) <= this_year + 1:
        raise NotFound('That year is not valid.')
    with db.connect() as c:
        saved = {row['key'][len(billing.BULK_KEY_PREFIX):]: json.loads(row['value']) for row in c.all(
            'SELECT key, value FROM settings WHERE key >= ? AND key <= ?',
            (f'{billing.BULK_KEY_PREFIX}{year}-01', f'{billing.BULK_KEY_PREFIX}{year}-12'))}
        excel = {period: year_sheets.maynilad_figures(month) for period, month in year_sheets.load(c, f'{year}-01', f'{year}-12').items()}
    months = [(period, _with_excel(saved.get(period), excel.get(period))) for period in (f'{year}-{month:02d}' for month in range(1, 13))]
    entered = [(period, figures) for period, figures in months if figures]
    short = statements.short_month
    charts = ui.join([
        ui.bar_chart('Maynilad cubic metres', [(short(p), Decimal(f['maynilad_m3']), f"{Decimal(f['maynilad_m3']):,} m³") for p, f in entered if 'maynilad_m3' in f]),
        ui.bar_chart('Maynilad bill', [(short(p), f['maynilad_bill_cents'], str(ui.money(f['maynilad_bill_cents']))) for p, f in entered if 'maynilad_bill_cents' in f]),
        ui.bar_chart('System loss', [(short(p), f['loss_cents'], str(ui.money(f['loss_cents']))) for p, f in entered if 'loss_cents' in f]),
    ])
    # The two mother meters have columns only in a year where someone typed them.
    meters = billing.MOTHER_METERS if any('meters' in figures for _, figures in entered) else ()
    rows = []
    for period, figures in months:
        if not figures:
            rows.append([statements.month_label(period)] + [''] * (6 + len(meters)))
            continue
        read = figures.get('meters', {})
        typed = saved.get(period) or {}
        bill, loss = ('maynilad_m3', 'maynilad_bill_cents'), ('loss_m3', 'loss_cents')
        rows.append([statements.month_label(period),
                     *(_typed_or_excel(f'{Decimal(read[key]):,}' if key in read else '', 'meters' in typed) for key, _ in meters),
                     *(cell for m3, cents in (bill, loss) for cell in (
                         _typed_or_excel(f'{Decimal(figures[m3]):,}' if m3 in figures else '', m3 in typed),
                         _typed_or_excel(ui.money(figures[cents]) if cents in figures else '', cents in typed),
                         _typed_or_excel(_peso_rate(figures.get(cents), figures.get(m3)), m3 in typed and cents in typed)))])
    foot = ['Total', *(f"{sum(Decimal(f.get('meters', {}).get(key, 0)) for _, f in entered):,}" for key, _ in meters),
            f"{sum(Decimal(f.get('maynilad_m3', 0)) for _, f in entered):,}", ui.money(sum(f.get('maynilad_bill_cents', 0) for _, f in entered)), '',
            f"{sum(Decimal(f.get('loss_m3', 0)) for _, f in entered):,}", ui.money(sum(f.get('loss_cents', 0) for _, f in entered)), ''] if entered else None
    from_excel = any(key not in (saved.get(period) or {}) for period, figures in entered for key in figures)
    missing = [statements.month_label(period) for period, figures in entered if billing.bulk_missing(figures)]
    years = ui.join([ui.raw('<form class="form filters" method="get" action="/reports/maynilad">'),
                     ui.select('Year', 'year', [str(y) for y in range(this_year + 1, this_year - 6, -1)], value=year),
                     ui.big_view_field(req.is_big_view),
                     ui.raw('<div class="form-actions"><button class="btn btn-secondary" type="submit">Show</button></div></form>')])
    body = ui.join([
        ui.heading('Maynilad bill by month', f'January to December {year}', crumbs=[REPORTS_CRUMB, 'Maynilad bill by month'],
                   actions=ui.big_view_link('/reports/maynilad', {'year': year}, req.is_big_view)),
        years,
        ui.notice(f'Not complete yet: {", ".join(missing)}. The totals count only what is filled in.', 'warn') if missing else '',
        ui.notice('Months with nothing entered are blank. The figures are typed each month on Admin > Maynilad bill. Slanted figures '
                  'come from the office’s yearly Excel sheet.' if from_excel else
                  'Months with nothing entered are blank. The figures are typed each month on Admin > Maynilad bill.', 'info')
        if len(saved) < 12 else '',
        ui.section('Charts', ui.raw(f'<div class="chart-pair">{charts}</div>') if charts else
                   ui.raw('<p class="muted">Two or more months are needed for a chart.</p>')),
        ui.section('Each month', ui.join([
            ui.raw('<div class="dense-table">'),
            ui.table(['Billing month', *(f'{label} m³' for _, label in meters), 'Maynilad m³', 'Maynilad bill', 'Rate per m³',
                      'System loss m³', 'System loss', 'Loss per m³'], rows, foot=foot, numeric_cols=range(1, 7 + len(meters)), fixed_order=True),
            ui.raw('</div>')])),
    ])
    return req.page('Maynilad bill by month', body, active='reports', big_view=req.is_big_view)


def _with_excel(typed, excel):
    """The month as typed; the yearly sheet stands in for each figure nobody typed, and for mother meters left out of the form
    when they add up to the month's total."""
    if not typed or not excel:
        return typed or excel
    month = {**{key: excel[key] for key in billing.BULK_FIGURES}, **typed}
    meters = excel.get('meters', {})
    if 'meters' not in typed and meters and sum(map(Decimal, meters.values())) == Decimal(month['maynilad_m3']):
        month['meters'] = meters
    return month


def _peso_rate(cents, m3):
    rate = billing.rate_per_m3(cents, m3)
    return '' if rate is None else f'₱{rate}'


def _typed_or_excel(text, is_typed):
    return text if is_typed or not text else ui.raw(f'<span class="from-excel">{ui.esc(text)}</span>')


# --- penalties -------------------------------------------------------------------------------------------------

MAX_LISTED_PENALTIES = 2000


@route('GET', '/reports/penalties', roles=REPORT_ROLES)
def penalties_report(req):
    """Penalties paid in a date range, sorted by penalty (Jorell, 2026-12-11): what was typed under Miscellaneous >
    Penalty, and the water bills' late payment penalties."""
    start, end = exports.date_range(req.query)
    with db.connect() as c:
        penalties = funds.penalties_between(c, start, end)
    totals = funds.penalty_totals(penalties)
    total = sum(item.cents for item in penalties)
    # Pressing a penalty lists only its receipts, grouped exactly as the totals are (same words, any capitals).
    chosen = ' '.join(req.query.get('penalty', '').split())[:120]
    shown = [item for item in penalties if item.penalty.casefold() == chosen.casefold()] if chosen else penalties
    listed = shown[:MAX_LISTED_PENALTIES]
    receipts_table = ui.table(
        ['Date', 'Receipt', 'Paid by', 'Account no.', 'Penalty', 'Amount'],
        [[statements.long_date(item.paid_on), ui.raw(f'<a href="/payments/{ui.esc(item.payment_id)}">{ui.esc(item.receipt)}</a>'),
          item.name, item.account_no, item.penalty, ui.money(item.cents)] for item in listed],
        empty='No penalties were paid in this range.', numeric_cols=(5,))
    more = ui.notice(f'Only the first {MAX_LISTED_PENALTIES:,} are listed. Choose fewer days to see the rest.', 'info') \
        if len(shown) > MAX_LISTED_PENALTIES else ''
    every = ui.raw(f'<p><a href="/reports/penalties?{ui.esc(urlencode({"from": start, "to": end}))}">Show every penalty</a></p>') \
        if chosen else ''
    body = ui.join([
        ui.heading('Penalties paid', f'{statements.long_date(start)} to {statements.long_date(end)}',
                   crumbs=[REPORTS_CRUMB, 'Penalties paid']),
        _range_form('/reports/penalties', start, end),
        ui.figures([('Total penalties', str(ui.money(total))), ('Receipts', f'{len(penalties):,}')]),
        ui.section('By penalty', ui.table(
            ['Penalty', 'Receipts', 'Total'],
            [[ui.raw(f'<a href="/reports/penalties?{ui.esc(urlencode({"from": start, "to": end, "penalty": name}))}">{ui.esc(name)}</a>'),
              f'{count:,}', ui.money(cents)] for name, count, cents in totals],
            foot=['Total', f'{len(penalties):,}', ui.money(total)] if totals else None, numeric_cols=(1, 2), fixed_order=True,
            empty='No penalties were paid in this range.'),
            lead='The same words typed in other capitals count as one penalty. Words typed differently ("tampering" and '
                 '"water tampering") are two lines: type them the same way at the cashier. Press a penalty to see only its receipts.'),
        ui.section(f'Receipts of {chosen}' if chosen else 'Each receipt', ui.join([every, receipts_table, more])),
    ])
    return req.page('Penalties paid', body, active='reports')


# --- payments by method ---------------------------------------------------------------------------------

# A range with more payments shows the totals only; the Excel file always holds every payment.
MAX_LISTED_PAYMENTS = 2000


@route('GET', '/reports/payment-methods', roles=REPORT_ROLES)
def payment_methods_report(req):
    """Office, 2026-12-05: each method's payments with what the bank needs to match them (a check's bank, account and
    number), the method totals adding up to the total received of the range."""
    start, end = exports.date_range(req.query)
    with db.connect() as c:
        groups = exports.payments_by_method(c, start, end)
    totals = [(method, len(rows), sum(r['amount_cents'] for r in rows)) for method, rows in groups]
    count, total = sum(n for _, n, _ in totals), sum(cents for *_, cents in totals)
    is_long = count > MAX_LISTED_PAYMENTS
    summary = ui.table(['Method', 'Payments', 'Total'],
                       [[receipts.METHOD_LABELS[method], f'{n:,}', ui.money(cents)] for method, n, cents in totals],
                       foot=['Total received', f'{count:,}', ui.money(total)], numeric_cols=(1, 2), fixed_order=True,
                       empty='No payments in this range.')
    sections = [] if is_long else [method_section(method, rows) for method, rows in groups]
    body = ui.join([
        ui.heading('Payments by method', f'{statements.long_date(start)} to {statements.long_date(end)}',
                   actions=_export_buttons('payment_methods', {'from': start, 'to': end}), crumbs=[REPORTS_CRUMB, 'Payments by method']),
        _range_form('/reports/payment-methods', start, end),
        ui.figures([('Total received', str(ui.money(total)), _payments(count)),
                    *((receipts.METHOD_LABELS[method], str(ui.money(cents)), _payments(n)) for method, n, cents in totals)]),
        ui.section('Totals', summary, lead='Voided receipts are not counted. The same total as Reports > Collections for these dates.'),
        ui.notice(f'{count:,} payments are too many to list here. Download Excel for every payment, or choose fewer days.', 'info')
        if is_long else '',
        *sections,
    ])
    return req.page('Payments by method', body, active='reports')


def method_section(method, rows):
    """One method's payments with the details the bank needs and their total (also on the cash drawer's day)."""
    # Only the details someone typed get a column: a range without post-dated checks has no "Check date" column.
    names = [name for name in payment_details.SHOWN[method] if any(r[name] for r in rows)]
    headers = ['Date', 'Receipt', 'Paid by', 'For', 'Amount', *(payment_details.short_label(method, name) for name in names)]
    lines = [[statements.long_date(r['paid_on']), ui.raw(f'<a href="/payments/{ui.esc(r["id"])}">{ui.esc(receipts.receipt_label(r))}</a>'),
              f"{r['name']} ({r['account_no']})" if r['account_no'] else r['name'], exports.paid_for_words(r), ui.money(r['amount_cents']),
              *(statements.long_date(r[name]) if name == 'check_date' else r[name] for name in names)] for r in rows]
    cents = sum(r['amount_cents'] for r in rows)
    foot = ['Total', _payments(len(rows)), '', '', ui.money(cents), *([''] * len(names))]
    label = receipts.METHOD_LABELS[method]
    section = ui.section(f'{label}: {ui.money(cents)}', ui.table(headers, lines, numeric_cols=(4,), foot=foot, fixed_order=True))
    return ui.join([section, _checks_section(rows)]) if method == 'check' else section


def group_checks(rows):
    """One entry per check of a method's payment rows: a check can pay several receipts, and the bank deposit is per
    check. Rows with no account or check number (old receipts, Excel receipts) cannot be told apart, so each is its own."""
    grouped = {}
    for row in rows:
        key = payment_details.check_key(row['bank_account_no'], row['reference_no'])
        grouped.setdefault(key if any(key) else ('', row['id']), []).append(row)
    checks = []
    for found in grouped.values():
        recorded = sum(r['amount_cents'] for r in found)
        # 0 = the amount of the check was never given (every check saved before 2026-12-07): it is what its receipts paid.
        written = max(max(r['check_amount_cents'] for r in found), recorded)
        checks.append({'check_no': next((r['reference_no'] for r in found if r['reference_no']), ''),
                       'bank': next((r['bank'] for r in found if r['bank']), ''),
                       'account_no': next((r['bank_account_no'] for r in found if r['bank_account_no']), ''),
                       'amount_cents': written, 'recorded_cents': recorded, 'unrecorded_cents': written - recorded,
                       'receipts': ', '.join(receipts.receipt_label(r) for r in found)})
    return checks


def _checks_section(rows):
    """The checks as the bank sees them (office, 2026-12-07): the receipts table above lists receipts, and one check
    that paid two receipts is one deposit. Seven columns at most, or 1366px cuts the table off."""
    checks = group_checks(rows)
    has_unrecorded = any(check['unrecorded_cents'] for check in checks)
    headers = ['Check no.', 'Bank', 'Account no.', 'Amount of the check', 'Receipts it pays', 'Recorded',
               *(['Not yet recorded'] if has_unrecorded else [])]
    lines = [[check['check_no'], check['bank'], check['account_no'], ui.money(check['amount_cents']), check['receipts'],
              ui.money(check['recorded_cents']),
              *([ui.money(check['unrecorded_cents']) if check['unrecorded_cents'] else ''] if has_unrecorded else [])]
             for check in checks]
    total = sum(check['amount_cents'] for check in checks)
    foot = ['Total', f"{len(checks):,} check{'' if len(checks) == 1 else 's'}", '', ui.money(total), '',
            ui.money(sum(check['recorded_cents'] for check in checks)),
            *([ui.money(sum(check['unrecorded_cents'] for check in checks))] if has_unrecorded else [])]
    return ui.section(f'Checks to deposit: {ui.money(total)}',
                      ui.table(headers, lines, numeric_cols=(3, 5, *((6,) if has_unrecorded else ())), foot=foot, fixed_order=True),
                      lead='One line per check, however many receipts it paid. Deposit the amount of the check.')


def _payments(count):
    return f'{count:,} payment' + ('' if count == 1 else 's')


# --- receipt numbers ---------------------------------------------------------------------------------------

RECEIPT_STATES = {'posted': ('Paid', 'success'), 'voided': ('Voided', 'neutral'), 'spoiled': ('Spoiled', 'warn'), 'missing': ('Missing', 'danger')}
RECEIPT_PAGE_SIZE = 200


@route('GET', '/reports/receipt-numbers', roles=REPORT_ROLES)
def receipt_numbers_report(req):
    start, end = exports.date_range(req.query)
    paper = req.list_filter('paper', tuple(receipt_numbers.PAPERS), default='OR')
    with db.connect() as c:
        entries = receipt_numbers.load(c, paper, start, end)
    counts = defaultdict(int)
    for entry in entries:
        counts[entry.state] += entry.count
    pages = max(1, math.ceil(len(entries) / RECEIPT_PAGE_SIZE))
    page = min(max(_int_or(req.query.get('page'), 1), 1), pages)
    shown = entries[(page - 1) * RECEIPT_PAGE_SIZE:page * RECEIPT_PAGE_SIZE]
    rows = [[entry.number, ui.pill(*RECEIPT_STATES[entry.state]), receipt_numbers.describe_day(entry),
             entry.who, ui.money(entry.amount_cents) if entry.amount_cents is not None else '', entry.note] for entry in shown]
    query = {'paper': paper, 'from': start, 'to': end}
    filters = ui.join([
        ui.raw('<form class="form filters" method="get" action="/reports/receipt-numbers">'),
        ui.select('Paper', 'paper', list(receipt_numbers.PAPERS.items()), value=paper),
        ui.field('From', 'from', type='date', value=start), ui.field('To', 'to', type='date', value=end),
        ui.raw('<div class="form-actions"><button class="btn btn-primary" type="submit">Show</button></div></form>')])
    body = ui.join([
        ui.heading('Receipt numbers', f'{receipt_numbers.PAPERS[paper]}, {statements.long_date(start)} to {statements.long_date(end)}: '
                                      'every number in order, the paid, voided and spoiled alike, and the numbers missing between them.',
                   crumbs=[REPORTS_CRUMB, 'Receipt numbers']),
        filters,
        ui.figures([('Paid', f"{counts['posted']:,}"), ('Voided', f"{counts['voided']:,}"), ('Spoiled', f"{counts['spoiled']:,}"),
                    ('Missing numbers', f"{counts['missing']:,}")]),
        ui.notice('A number counts as missing only when no payment or spoiled receipt of this paper has it on any day. Record a '
                  'spoiled receipt on Cashier > Payments > Spoiled receipts, never as a ₱0.01 payment.')
        if counts['missing'] else '',
        ui.table(['Receipt no.', 'Status', 'Date', 'Paid by', 'Amount', 'Note'], rows, numeric_cols=(4,), fixed_order=True,
                 empty='No receipts of this paper in these dates.'),
        ui.pagination(page, pages, '/reports/receipt-numbers?' + urlencode(query), total=len(entries), noun='row'),
    ])
    return req.page('Receipt numbers', body, active='reports')


# --- aging and disconnections ----------------------------------------------------------------------------

def _list_filters(req, phases):
    """Phase and search chosen above a report list; an unknown phase is a 404, never ignored."""
    phase_id = req.query.get('phase', 'all')
    if phase_id != 'all' and phase_id not in {p['id'] for p in phases}:
        raise NotFound('That phase does not exist.')
    return phase_id, req.query.get('q', '').strip()[:80]


def _filter_rows(rows, phase_id, search):
    terms = search.lower().split()
    def keep(row):
        text = f"{row['account_no']} {row['name']} {row['address']}".lower()
        return (phase_id == 'all' or row['phase_id'] == phase_id) and all(term in text for term in terms)
    return [row for row in rows if keep(row)]


def _report_search(action, phases, phase_id, search, sort, extra='', filtered=False):
    return ui.search_form(action, search, label='Find a homeowner', placeholder='Name, account, address', hidden=sort.params,
                          extra=ui.join([phase_field(phases, phase_id), extra]), filtered=filtered or phase_id != 'all')


def _filter_query(phase_id, search, **more):
    return {k: v for k, v in (('phase', phase_id), ('q', search), *more.items()) if v and v != 'all'}


def _usage_order(months):
    read = billing.READ.replace('r.', 'u.')
    used = f"(SELECT {billing.usage_sql('u')} FROM readings u WHERE u.account_id = a.id AND u.period = ? AND {read})"
    return {'account': 'a.account_no', 'name': 'LOWER(a.name)',
            **{f'm{i}': (used, (month,)) for i, month in enumerate(months)},
            'avg': (f"(SELECT AVG({billing.usage_sql('u')}) FROM readings u "
                    f'WHERE u.account_id = a.id AND u.period >= ? AND u.period <= ? AND {read})', (months[0], months[-1])),
            'flag': (f"(SELECT NULLIF(u.flag, '') FROM readings u WHERE u.account_id = a.id AND u.period = ? AND {read})", (months[-1],))}


@route('GET', '/reports/aging', roles=REPORT_ROLES)
def aging_report(req):
    with db.connect() as c:  # alerts are not synced, so their upsert needs no write transaction
        all_rows = exports.aging_rows(c)
        _sync_overdue_alert(c, all_rows, billing.current_period(c))
        phases = load_phases(c)
    phase_id, search = _list_filters(req, phases)
    age = req.list_filter('age', AGING_AGES)
    query = _filter_query(phase_id, search, age=age)
    sort = ui.Sort.from_query(req.query, '/reports/aging' + ('?' + urlencode(query) if query else ''), AGING_SORT_COLUMNS)
    first_bucket = AGING_AGES[age][1]
    rows = sort.apply([r for r in _filter_rows(all_rows, phase_id, search) if any(r['buckets'][first_bucket:])], AGING_KEYS)
    pages = max(1, math.ceil(len(rows) / PAGE_SIZE))
    page = min(max(_int_or(req.query.get('page'), 1), 1), pages)
    shown = rows[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    totals = [sum(r['buckets'][i] for r in rows) for i in range(4)]
    table = ui.table(['Account', 'Name'] + list(statements.AGING_BUCKETS) + ['Total owed'],
                     [[ui.copyable(r['account_no']), _account_link(r)] + [ui.money(b) for b in r['buckets']] + [ui.money(r['total'])]
                      for r in shown],
                     empty='Nobody matches this search.' if query else 'Nobody owes anything.', numeric_cols=(2, 3, 4, 5, 6), sort=sort)
    body = ui.join([
        ui.heading('Unpaid balances', 'Biggest balances first. Age counts from the day each charge was posted.',
                   actions=_export_buttons('aging', {}), crumbs=[REPORTS_CRUMB, 'Unpaid balances']),
        ui.figures([(label, str(ui.money(amount))) for label, amount in zip(statements.AGING_BUCKETS, totals)]),
        _report_search('/reports/aging', phases, phase_id, search, sort, filtered=age != 'all',
                       extra=ui.select('Owing for', 'age', [(k, label) for k, (label, _) in AGING_AGES.items()], value=age)),
        table,
        ui.pagination(page, pages, '/reports/aging?' + urlencode({**query, **sort.params}), total=len(rows), noun='homeowner'),
    ])
    return req.page('Unpaid balances', body, active='reports')


def _account_link(row):
    return ui.copyable(row['name'], ui.raw(f'<a href="/accounts/{ui.esc(row["id"])}">{ui.esc(row["name"])}</a>'))


def _sync_overdue_alert(c, rows, period):
    # Alerts are a non-synced cache of what the reports show, refreshed whenever they are viewed.
    overdue = sum(1 for r in rows if any(r['buckets'][1:]))
    if overdue:
        alerts.raise_alert(c, 'overdue', period, f'{overdue:,} homeowners have balances unpaid for more than 30 days.', '/reports/aging', 'warn')
    else:
        alerts.resolve_alert(c, 'overdue', period, None)
    alerts.resolve_older_months(c, 'overdue', period)


def disconnection_candidates(rows, period, settings):
    """Owing for a month at least `disconnect_after_months` before the billing month."""
    months = int(settings['disconnect_after_months'])
    cutoff = statements.add_months(period, -months)
    return [r for r in rows if r['oldest_period'] and r['oldest_period'] <= cutoff and r['status'] == 'active']


@route('GET', '/reports/disconnections', roles=REPORT_ROLES)
def disconnections_report(req):
    with db.connect() as c:
        period = billing.current_period(c)
        settings = statements.office_settings(c)
        candidates = disconnection_candidates(exports.aging_rows(c), period, settings)
        phases = load_phases(c)
        if candidates:
            alerts.raise_alert(c, 'disconnect_candidate', period,
                               f'{len(candidates):,} homeowners are past the allowed payment delay and may be disconnected.',
                               '/reports/disconnections', 'urgent')
        else:
            alerts.resolve_alert(c, 'disconnect_candidate', period, None)
        alerts.resolve_older_months(c, 'disconnect_candidate', period)
    phase_id, search = _list_filters(req, phases)
    query = _filter_query(phase_id, search)
    sort = ui.Sort.from_query(req.query, '/reports/disconnections' + ('?' + urlencode(query) if query else ''), DISCONNECT_SORT_COLUMNS)
    rows = sort.apply(_filter_rows(candidates, phase_id, search), DISCONNECT_KEYS)
    pages = max(1, math.ceil(len(rows) / PAGE_SIZE))
    page = min(max(_int_or(req.query.get('page'), 1), 1), pages)
    shown = rows[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    table = ui.table(['Account', 'Name', 'Address', 'Unpaid since', 'Total owed', ''],
                     [[ui.copyable(r['account_no']), _account_link(r), r['address'],
                       statements.month_label(r['oldest_period']), ui.money(r['total']),
                       ui.button_link(f'/reports/disconnections/letters?ids={r["id"]}', 'Notice letter', kind='secondary')]
                      for r in shown], empty='Nobody matches this search.' if query else 'Nobody is past the allowed delay.',
                     numeric_cols=(4,), sort=sort)
    actions = ui.join([ui.button_link('/reports/disconnections/letters', 'Print all notice letters'),
                       ui.button_link('/reports/disconnections/summary', 'Print the summary list', kind='secondary')]) if candidates else ''
    months = int(settings['disconnect_after_months'])
    body = ui.join([
        ui.heading('Disconnection list', f'Unpaid for {months} month{"s" if months != 1 else ""} or more before {statements.month_label(period)}.',
                   actions=actions, crumbs=[REPORTS_CRUMB, 'Disconnection list']),
        ui.notice('Confirm each case with the office before disconnecting. The rule is a setting the administrator can change.', 'warn')
        if not settings['policy_confirmed'] else '',
        _report_search('/reports/disconnections', phases, phase_id, search, sort) if candidates else '',
        table,
        ui.pagination(page, pages, '/reports/disconnections?' + urlencode({**query, **sort.params}), total=len(rows), noun='homeowner'),
    ])
    return req.page('Disconnection list', body, active='reports', dots={'reports'} if candidates else None)


@route('GET', '/reports/disconnections/letters', roles=REPORT_ROLES)
def disconnection_letters(req):
    wanted = {part for part in req.query.get('ids', '').split(',') if part}
    with db.connect() as c:
        period = billing.current_period(c)
        settings = statements.office_settings(c)
        candidates = disconnection_candidates(exports.aging_rows(c), period, settings)
    if wanted:
        candidates = [r for r in candidates if r['id'] in wanted]
    candidates = candidates[:MAX_LETTERS]
    e = ui.esc
    today = statements.long_date(db.today())
    letters = ''.join(f"""<article class="doc doc-page letter">
<header class="soa-head"><div class="soa-org"><img class="soa-logo" src="/assets/vistaverde-logo.png" alt="" width="64" height="64">
<div><p class="soa-org-name">{e(settings['association_name'])}</p><p class="soa-org-line">{e(settings['association_address'])}</p></div></div></header>
<p>{e(today)}</p>
<p><strong>{e(r['name'])}</strong><br>{e(r['address'])}<br>Account no. {e(r['account_no'])}</p>
<h1 class="letter-title">Notice of disconnection</h1>
<p>Our records show an unpaid balance of <strong>{ui.money(r['total'])}</strong> on your water account, unpaid since
{e(statements.month_label(r['oldest_period']))}:</p>
{_unpaid_table(r['open_charges'])}
<p>{e(settings['disconnection_note'])}</p>
<p>Please settle the full amount at the association office within three (3) days from receipt of this notice to avoid
disconnection. If you have already paid, please bring your official receipt to the office so we can correct our records.</p>
<p>{e(settings['payment_instructions'])}</p>
<p class="letter-sign">For the Board of Directors<br><br>______________________________<br>{e(settings['association_name'])}</p>
<p class="letter-ack">Received by: ______________________ Date: ____________</p>
</article>""" for r in candidates)
    crumbs = ui.crumbs([REPORTS_CRUMB, ('Disconnection list', '/reports/disconnections'), 'Notices'])
    toolbar = (f'<div class="doc-toolbar no-print">{crumbs}<button class="btn btn-primary" type="button" data-print>Print</button>'
               f'<span class="muted">{len(candidates)} letter{"s" if len(candidates) != 1 else ""}, one per page.</span></div>')
    body = ui.raw(toolbar + (letters or '<p class="doc">Nobody is past the allowed delay.</p>'))
    return Response(200, ui.document('Disconnection notices', body).encode('utf-8'))


def _unpaid_table(open_charges):
    """Each unpaid month by itself, as on the office's own notice."""
    lines = defaultdict(int)
    for charge in sorted(open_charges, key=lambda ch: (ch.period, _NOTICE_ORDER.get(ch.kind, 1))):
        words = statements.prior_line(charge)
        lines[f'{words}, {statements.charge_month(charge)}' if charge.kind == 'opening' else words] += charge.open_cents
    rows = ''.join(f'<tr><td>{ui.esc(words)}</td><td class="num">{ui.money(cents)}</td></tr>' for words, cents in lines.items())
    return (f'<table class="letter-lines"><thead><tr><th>Unpaid</th><th class="num">Amount</th></tr></thead><tbody>{rows}</tbody>'
            f'<tfoot><tr><th>Total</th><th class="num">{ui.money(sum(lines.values()))}</th></tr></tfoot></table>')


_NOTICE_ORDER = {'water': 0, 'system_loss': 2, 'penalty': 3, 'dues': 4}
_SUMMARY_PARTS = {'old': 'Old', 'previous': 'Previous', 'current': 'Current', 'system_loss': 'Sys. loss', 'penalty': 'Penalty', 'dues': 'Dues'}


@route('GET', '/reports/disconnections/summary', roles=REPORT_ROLES)
def disconnection_summary(req):
    """The list that goes with the notices: what each owes, and room to write who received the notice and when."""
    with db.connect() as c:
        settings = statements.office_settings(c)
        current = cashier.statement_period(c)
        candidates = disconnection_candidates(exports.aging_rows(c), billing.current_period(c), settings)
        phases = {phase['id']: phase['code'] for phase in load_phases(c)}
    e = ui.esc
    rows, totals = '', defaultdict(int)
    for r in sorted(candidates, key=lambda r: (phases.get(r['phase_id'], ''), r['name'])):
        split = defaultdict(int)
        for charge in r['open_charges']:
            split['dues' if charge.purpose == 'dues' else ledger.water_part(charge, current)] += charge.open_cents
        for part in (*_SUMMARY_PARTS, 'total'):
            totals[part] += r['total'] if part == 'total' else split[part]
        rows += (f"<tr><td class=\"keep\">{e(r['account_no'])}</td><td>{e(r['name'])}</td><td>{e(phases.get(r['phase_id'], ''))}</td>"
                 + ''.join(f'<td class="num">{ui.money(split[part]) if split[part] else ""}</td>' for part in _SUMMARY_PARTS)
                 + f'<td class="num">{ui.money(r["total"])}</td><td class="blank"></td><td class="blank"></td><td class="blank"></td></tr>')
    head = ''.join(f'<th class="num">{label}</th>' for label in (*_SUMMARY_PARTS.values(), 'Total'))
    foot = ''.join(f'<th class="num">{ui.money(totals[part])}</th>' for part in (*_SUMMARY_PARTS, 'total'))
    crumbs = ui.crumbs([REPORTS_CRUMB, ('Disconnection list', '/reports/disconnections'), 'Summary'])
    toolbar = (f'<div class="doc-toolbar no-print">{crumbs}<button class="btn btn-primary" type="button" data-print>Print</button>'
               f'<span class="muted">{len(candidates)} homeowners. A4, landscape.</span></div>')
    page = (f'<section class="doc dc-sheet"><header class="dc-head"><p class="soa-org-name">{e(settings["association_name"])}</p>'
            f'<h1>Notice of disconnection: summary</h1><p>{e(statements.long_date(db.today()))}</p></header>'
            f'<div class="dc-scroll"><table class="dc-table"><thead><tr><th>Account</th><th>Name</th><th>Phase</th>{head}<th>Received by</th><th>Date</th><th>Remarks</th></tr></thead>'
            f'<tbody>{rows}</tbody><tfoot><tr><th colspan="3">Total</th>{foot}<th colspan="3"></th></tr></tfoot></table></div></section>')
    body = ui.raw(toolbar + (page if candidates else '<p class="doc">Nobody is past the allowed delay.</p>'))
    return Response(200, ui.document('Disconnection summary', body, stylesheet='print-landscape.css').encode('utf-8'))


# --- consumption and usage -------------------------------------------------------------------------------

@route('GET', '/reports/consumption', roles=REPORT_ROLES)
def consumption_report(req):
    with db.connect() as c:
        period = req.query.get('period') or billing.current_period(c)
        if not billing.PERIOD_PATTERN.fullmatch(period):
            raise NotFound('That billing month is not valid.')
        settings = statements.office_settings(c)
        rows = c.all(
            'SELECT a.phase_id, r.previous, r.present, r.old_meter_used '
            'FROM readings r JOIN accounts a ON a.id = r.account_id '
            f'WHERE r.period = ? AND {billing.READ}',
            (period,))
        phases = load_phases(c, water=True)
        month_rates = billing.period_bulk_rates(c, period)
        loss_billed = c.scalar("SELECT COALESCE(SUM(l.amount_cents), 0) FROM ledger_entries l JOIN bills b ON b.id = l.bill_id "
                               "WHERE b.period = ? AND b.status = 'issued' AND l.kind = 'system_loss'", (period,))
        billed = {row['phase_id']: row['water'] for row in c.all(
            "SELECT a.phase_id, SUM(b.water_cents) AS water FROM bills b JOIN accounts a ON a.id = b.account_id "
            "WHERE b.period = ? AND b.status = 'issued' GROUP BY a.phase_id", (period,))}
    # The month's own rate from Admin > Maynilad bill (bill ÷ m³); the fixed setting only when none is saved.
    rate = month_rates.maynilad_rate if month_rates else Decimal(str(settings['maynilad_rate_per_m3']))
    per_phase = defaultdict(lambda: [0, Decimal(0)])
    for row in rows:
        per_phase[row['phase_id']][0] += 1
        per_phase[row['phase_id']][1] += billing.reading_usage(row)
    table_rows, bars, total_m3, total_cost, total_billed = [], [], Decimal(0), 0, 0
    for phase in phases:  # every phase in the database, in the office's order; phases with no readings are skipped
        if phase['id'] not in per_phase:
            continue
        count, used = per_phase[phase['id']]
        cost = int((used * rate * 100).to_integral_value())
        water = billed.get(phase['id']) or 0
        total_m3, total_cost, total_billed = total_m3 + used, total_cost + cost, total_billed + water
        table_rows.append([phase['name'], f'{count:,}', f'{used:,}', ui.money(cost), ui.money(water)])
        bars.append((phase['name'], used, f'{used:,} m³'))
    bulk_text = req.query.get('bulk', '').strip()
    loss_section = ''
    if bulk_text:
        try:
            bulk = Decimal(bulk_text.replace(',', ''))
            if bulk < 0 or bulk > 10 ** 9:
                raise ValueError
        except (ArithmeticError, ValueError):
            raise UserError('Type the Maynilad mother-meter use as a number of cubic metres.') from None
        loss = bulk - total_m3
        loss_cost = int((loss * rate * 100).to_integral_value())
        loss_section = ui.section('System loss estimate', ui.facts([
            ('Maynilad mother meter', f'{bulk:,} m³'), ('Sum of homeowner meters', f'{total_m3:,} m³'),
            ('Water lost', f'{loss:,} m³'), ('Cost of lost water at the bulk rate', ui.money(loss_cost)),
            ('Per active homeowner (if shared equally)', ui.money(loss_cost // max(1, sum(v[0] for v in per_phase.values()))))]))
    form = ui.join([
        ui.raw('<form class="form filters" method="get" action="/reports/consumption">'),
        ui.field('Billing month', 'period', type='month', value=period),
        ui.field('Maynilad mother-meter use (m³)', 'bulk', value=bulk_text, required=False, attrs='inputmode="decimal"',
                 hint='From the Maynilad bill, to estimate system loss.'),
        ui.raw('<div class="form-actions"><button class="btn btn-primary" type="submit">Show</button></div></form>'),
    ])
    total_row = ['Total', f'{len(rows):,}', f'{total_m3:,}', ui.money(total_cost), ui.money(total_billed)] if len(table_rows) > 1 else None
    body = ui.join([
        ui.heading('Water use and system loss', f"{statements.month_label(period)} · Maynilad bulk rate ₱{rate} per m³",
                   crumbs=[REPORTS_CRUMB, 'Water use']),
        form,
        ui.bar_chart(f'Water used by each phase, {statements.month_label(period)}', bars),
        ui.table(['Phase', 'Meters read', 'Used (m³)', 'Cost at bulk rate', 'Water billed (issued)'], table_rows,
                 empty='No readings for this month.', numeric_cols=(1, 2, 3, 4), foot=total_row),
        loss_section,
        _maynilad_section(month_rates, loss_billed, period),
    ])
    return req.page('Water use', body, active='reports')


def _maynilad_section(bulk, loss_billed, period):
    if bulk is None:
        return ui.notice("The Maynilad bill of this month is not saved or not complete yet. Fill it in on Admin > Maynilad bill to get the month's rates.")
    return ui.section('Maynilad bill and system loss', ui.facts([
        ('Maynilad rate this month', f'₱{bulk.maynilad_rate} per m³'),
        ('System loss rate', f'₱{bulk.loss_rate} per m³'),
        *([('HOA subsidy', f'{bulk.subsidy_percent}%')] if bulk.subsidy_percent else []),
        ('Charged to homeowners', f'₱{bulk.charged_loss_rate} per m³' if bulk.is_charged else 'No'),
        ('System loss billed on issued statements', ui.money(loss_billed)),
    ]), lead=f'From Admin > Maynilad bill for {statements.month_label(period)}.')


@route('GET', '/reports/usage', roles=REPORT_ROLES)
def usage_report(req):
    with db.connect() as c:
        period = billing.current_period(c)
        months = [statements.add_months(period, -2), statements.add_months(period, -1), period]
        phases = load_phases(c, water=True)
        phase_id, search = _list_filters(req, phases)
        flag = req.list_filter('flag', USAGE_FLAGS)
        query = _filter_query(phase_id, search, flag=flag)
        sort = ui.Sort.from_query(req.query, '/reports/usage' + ('?' + urlencode(query) if query else ''), USAGE_SORT_COLUMNS)
        where, params = search_clause(search)
        where = where.replace(' WHERE ', f' WHERE {billing.ON_WATER} AND ', 1) if where else f' WHERE {billing.ON_WATER}'
        if phase_id != 'all':
            where, params = where + ' AND a.phase_id = ?', params + (phase_id,)
        if flag != 'all':
            flag_sql = "u.flag <> ''" if flag == 'flagged' else 'u.flag = ?'
            where += f' AND EXISTS (SELECT 1 FROM readings u WHERE u.account_id = a.id AND u.period = ? AND {flag_sql} '
            where += f"AND u.flag <> '{billing.TAKEN_BACK}')"
            params += (period,) + (() if flag == 'flagged' else (flag,))
        total = c.scalar(f'SELECT COUNT(*) FROM accounts a{where}', params)
        pages = max(1, math.ceil(total / PAGE_SIZE))
        page = min(max(_int_or(req.query.get('page'), 1), 1), pages)
        order_sql, order_params = sort.order(_usage_order(months), 'a.account_no, a.id', 'a.account_no, a.id')
        accounts = c.all(f'SELECT a.id, a.account_no, a.name FROM accounts a{where} ORDER BY {order_sql} LIMIT ? OFFSET ?',
                         params + order_params + (PAGE_SIZE, (page - 1) * PAGE_SIZE))
        used = {}
        if accounts:
            marks = ', '.join('?' for _ in accounts)
            for r in c.all('SELECT r.account_id, r.period, r.previous, r.present, r.old_meter_used, r.flag '
                           'FROM readings r '
                           f'WHERE r.period >= ? AND r.period <= ? AND {billing.READ} AND r.account_id IN ({marks})', (months[0], period) + tuple(a['id'] for a in accounts)):
                used[(r['account_id'], r['period'])] = (billing.reading_usage(r), r['flag'])
    rows = []
    for a in accounts:
        cells = [used.get((a['id'], m)) for m in months]
        flag = cells[2][1] if cells[2] else ''
        read = [cell[0] for cell in cells if cell]
        # Average of the months that have a reading (a new homeowner may have only one or two).
        average = format_reading((sum(read) / len(read)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)) if read else '—'
        rows.append([ui.copyable(a['account_no']), ui.copyable(a['name'])] + [f'{cell[0]:,}' if cell else '—' for cell in cells]
                    + [average, ui.join([ui.pill(flag.capitalize(), 'warn'), ui.dot('Check this reading')]) if flag else ''])
    body = ui.join([
        ui.heading('3-month comparison', 'Water used (m³) and the 3-month average. Readings flagged as zero, high or low use '
                   'need a second look.',
                   crumbs=[REPORTS_CRUMB, '3-month comparison']),
        _report_search('/reports/usage', phases, phase_id, search, sort, filtered=flag != 'all',
                       extra=ui.select('Flag', 'flag', list(USAGE_FLAGS.items()), value=flag)),
        ui.table(['Account', 'Name'] + [statements.short_month(m) for m in months] + ['3-month average', 'Flag'], rows,
                 empty='Nobody matches these filters.' if query else 'No active homeowners.', numeric_cols=(2, 3, 4, 5), sort=sort),
        ui.pagination(page, pages, '/reports/usage?' + urlencode({**query, **sort.params}), total=total, noun='homeowner'),
    ])
    return req.page('3-month comparison', body, active='reports')


# --- alerts -----------------------------------------------------------------------------------------------

@route('GET', '/alerts', roles=ALL_ROLES)
def alerts_page(req):
    state = req.list_filter('show', tuple(alerts.STATES))
    with db.connect() as c:
        by_kind = alerts.counts_by_kind(c)
        totals = {name: sum(counts[name] for counts in by_kind.values()) for name in alerts.STATES}
        shown = [kind for kind in ALERT_GROUPS if by_kind.get(kind, {}).get(state)]
        pages = {kind: max(1, math.ceil(by_kind[kind][state] / ALERTS_PAGE_SIZE)) for kind in shown}
        at = {kind: min(max(_int_or(req.query.get(kind), 1), 1), pages[kind]) for kind in shown}
        # One small query per section: at most as many as there are kinds of alert.
        rows = {kind: alerts.listed(c, state, kind, ALERTS_PAGE_SIZE, (at[kind] - 1) * ALERTS_PAGE_SIZE) for kind in shown}
    here = {**({} if state == 'all' else {'show': state}), **{kind: at[kind] for kind in shown if at[kind] > 1}}
    sections = [_alert_section(req, kind, rows[kind], at[kind], pages[kind], by_kind[kind], state, here) for kind in shown]
    jump = ui.raw('<nav class="jump" aria-label="Go to a section">' + ''.join(
        f'<a href="#alerts-{kind}">{ui.esc(ALERT_GROUPS[kind][0])} ({by_kind[kind][state]:,})</a>' for kind in shown) + '</nav>')
    tabs = ui.tabs([{'label': f'{label} ({totals[key]:,})', 'href': '/alerts' if key == 'all' else f'/alerts?show={key}', 'current': key == state}
                    for key, label in (('all', 'All'), ('open', 'Open'), ('done', 'Done'))])
    nothing = ui.empty('No alert was marked as done yet.' if state == 'done' else 'Nothing needs attention right now.')
    body = ui.join([
        ui.heading('Alerts', f'{totals["open"]:,} open. Each section says what to do. Done alerts stay in the list.',
                   crumbs=[('Home', '/'), 'Alerts']),
        tabs, jump if len(shown) > 1 else '', *(sections or [nothing]),
    ])
    return req.page('Alerts', body)


def _alert_section(req, kind, rows, page, pages, counts, state, here):
    """One kind of alert with its own pages: turning them leaves the other sections where they are."""
    label, what_to_do = ALERT_GROUPS[kind]
    anchor = f'alerts-{kind}'
    can_resolve = req.user['role'] in RESOLVE_ROLES
    back = '/alerts' + (f'?{urlencode(here)}' if here else '') + f'#{anchor}'
    others = urlencode({name: value for name, value in here.items() if name != kind})
    body = ui.join([
        # On more than one page, the browser's own search and sorting would cover only the rows shown.
        ui.table(['', 'What', 'Since', '', ''], [_alert_row(req, alert, can_resolve, back) for alert in rows], fixed_order=pages > 1),
        ui.pagination(page, pages, '/alerts' + (f'?{others}' if others else ''), total=counts[state], noun='alert', param=kind, anchor=anchor,
                      label=f'Pages of {label}')])
    return ui.raw(f'<div class="jump-target" id="{anchor}">{ui.section(label, body, lead=what_to_do)}</div>')


def _back_to_alerts(req):
    """The Alerts page as the person left it; anything else in the form is ignored."""
    back = req.form.get('back', '')
    return back if ALERTS_ADDRESS.fullmatch(back) else '/alerts'


def _alert_row(req, alert, can_resolve, back):
    back_field = ui.raw(f'<input type="hidden" name="back" value="{ui.esc(back)}">')
    link = ui.button_link(alert['link'], 'Open', kind='secondary') if alert['link'] else ''
    since = db.office_day(alert['created_at'])
    if alert['resolved_at']:
        # What ended by itself (all readings entered, for example) is done without a name.
        who = f"by {alert['resolved_by_name']}, " if alert['resolved_by_name'] else ''
        what = ui.raw(f'{ui.esc(alert["title"])}<span class="grid-sub">Done {ui.esc(who)}{ui.esc(db.office_day(alert["resolved_at"]))}</span>')
        action = ui.form(f"/alerts/{alert['id']}/reopen", req.user['csrf'], back_field, 'Not done yet', quiet=True) if can_resolve else ''
        return [ui.pill('Done', 'neutral'), what, since, link, action]
    severity = {'urgent': ui.pill('Urgent', 'danger'), 'warn': ui.pill('Check', 'warn'), 'info': ui.pill('Note', 'info')}[alert['severity']]
    action = ui.form(f"/alerts/{alert['id']}/resolve", req.user['csrf'], ui.join([back_field, ui.remarks()]), 'Mark as done',
                     confirm=f'Mark “{alert["title"]}” as done for everyone? It leaves the bell on every computer. '
                             'You can open it again from Alerts, Done.') if can_resolve else ''
    return [severity, alert['title'], since, link, action]


@route('POST', '/alerts/{id}/reopen', roles=RESOLVE_ROLES)
def reopen_alert(req, c):
    if c.scalar('SELECT 1 FROM alerts WHERE id = ?', (req.params['id'],)) is None:
        raise NotFound('That alert was not found.')
    if not alerts.reopen(c, req.params['id']):
        return Redirect(_back_to_alerts(req), ('info', 'That alert is already open.'))
    audit.log(c, req.user, 'alert.reopen', 'alert', req.params['id'], {'alert_state': 'done'}, {'alert_state': 'open'})
    return Redirect(_back_to_alerts(req), ('success', 'The alert is open again.'))


@route('POST', '/alerts/{id}/resolve', roles=RESOLVE_ROLES)
def resolve_alert(req, c):
    alert = c.one('SELECT kind, key, title FROM alerts WHERE id = ?', (req.params['id'],))
    if alert is None:
        raise NotFound('That alert was not found.')
    if not alerts.resolve_alert(c, alert['kind'], alert['key'], req.user):
        return Redirect(_back_to_alerts(req), ('info', 'That alert was already marked as done.'))
    audit.log(c, req.user, 'alert.resolve', 'alert', req.params['id'], {'alert_state': 'open'}, {'alert_state': 'done'})
    return Redirect(_back_to_alerts(req), ('success', 'Alert marked as done. It stays in the list.'))


# --- exports -------------------------------------------------------------------------------------------------

@route('GET', '/exports/{name}', roles=ALL_ROLES)
def export(req):
    dataset = exports.DATASETS.get(req.params['name'])
    if dataset is None:
        raise NotFound('That list cannot be downloaded.')
    if req.user['role'] not in dataset.roles:
        raise HttpError(403, 'Your account is not allowed to download this list.')
    fmt = req.query.get('format', 'xlsx')
    if fmt not in EXPORT_TYPES:
        raise NotFound('Choose Excel or CSV.')
    with db.connect() as c:
        stem, headers, rows = dataset.loader(c, req.query)
    with db.transaction() as c:  # short write: the heavy read above must not hold the write lock
        audit.log(c, req.user, 'export', 'export', req.params['name'], None,
                  {'format': fmt, 'rows': len(rows), **{k: v for k, v in req.query.items() if k in ('period', 'phase', 'from', 'to', 'date', 'batch')}})
    data = exports.to_csv(headers, rows) if fmt == 'csv' else exports.to_xlsx(dataset.title, headers, rows)
    return Response.download(data, EXPORT_TYPES[fmt], f'{stem}-{db.today()}.{fmt}')


def _int_or(text, default):
    try:
        return int(text)
    except (TypeError, ValueError):
        return default
