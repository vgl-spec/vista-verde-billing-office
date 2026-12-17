"""How a homeowner's balance was reached, and the months a reading shows but nothing charged (Lucille, 2026-12-10).

The office compares the system's balances with its Excel statements; these pages let staff lay every line beside the
paper and find where the two part (balance_trace).
"""
from collections import defaultdict

from .. import balance_trace, billing, db, statements, ui
from ..http import route
from .accounts import LISTED, READ_ROLES, _load_account
from .reports import REPORT_ROLES, REPORTS_CRUMB

PART_ORDER = ('bill', 'dues', 'misc')


@route('GET', '/accounts/{id}/balance', roles=READ_ROLES)
def balance_page(req):
    account_id = req.params['id']
    with db.connect() as c:
        account = _load_account(c, account_id)
        trace = balance_trace.load(c, account_id)
    home = f'/accounts/{account_id}'
    parts = [part for part in PART_ORDER if part != 'misc' or any(line.owed_after.get('misc') for line in trace.lines)]
    body = ui.join([
        ui.heading('How the balance was reached', f"{account['name']} · Account {account['account_no']}",
                   crumbs=[('Homeowners', '/accounts'), (account['name'], home), 'Balance']),
        ui.figures([_balance_figure(trace.balance_cents)] + [(balance_trace.PART_WORDS[part], str(ui.money(trace.by_part.get(part, 0))))
                                                             for part in parts]),
        _checks(trace),
        ui.section('Where the balance started', _start(trace.excel_start)),
        ui.section('Statements made here', _statements_table(trace.statements),
                   lead='Lay each one beside the office’s statement of the same month: Total due here against its TOTAL AMOUNT DUE.'),
        ui.section('Still owed', _owed_table(trace), lead='What makes up the balance now, oldest first, as a statement lists it.'),
        ui.section('Every line, oldest first', _lines_table(trace, parts), lead=(
            'Everything brought in, charged and paid, with what each receipt paid and what paid each charge. '
            'A receipt pays the oldest charge of its part first.')),
    ])
    return req.page('How the balance was reached', body, active='accounts')


@route('GET', '/reports/unbilled-months', roles=REPORT_ROLES)
def unbilled_report(req):
    with db.connect() as c:
        found = unbilled_by_account(c)
    rows = [[ui.raw(f'<a href="/accounts/{ui.esc(account["id"])}/balance">{ui.esc(account["account_no"])}</a>'), account['name'],
             account['phase_name'], statements.month_label(month.period), f'{month.previous} to {month.present}', month.used]
            for account, months in found for month in months]
    lead = ('Homeowners with a meter reading for a month that nothing charged: no statement here, and the balance brought from '
            'Excel stops before it, although a later month was billed. If Excel billed that month, the bill is missing from '
            'the balance. Open the account number to see the whole balance.')
    body = ui.join([
        ui.heading('Months never billed', lead, crumbs=[REPORTS_CRUMB, 'Months never billed']),
        ui.notice(f'{len(found):,} homeowners, {len(rows):,} months.', 'warn') if rows else '',
        ui.table(['Account', 'Name', 'Phase', 'Month', 'Reading', 'Used (m³)'], rows, numeric_cols=(5,),
                 empty='Every month with a meter reading is charged, here or in the balance brought from Excel.'),
    ])
    return req.page('Months never billed', body, active='reports')


def unbilled_by_account(c):
    """[(account row, [Unbilled])] for every listed homeowner with a month nothing charged, by phase and account
    number. Five queries whatever the number of homeowners."""
    accounts = c.all(f'SELECT a.id, a.account_no, a.name, p.name AS phase_name, p.code FROM accounts a '
                     f'JOIN phases p ON p.id = a.phase_id WHERE {LISTED} ORDER BY p.code, a.account_no')
    readings, billed, entries, through = defaultdict(list), defaultdict(set), defaultdict(list), {}   # through: workbook month
    for row in c.all(f'SELECT r.account_id, r.period, r.previous, r.present, r.old_meter_used '
                     f'FROM readings r WHERE {billing.READ} ORDER BY r.period'):
        readings[row['account_id']].append(row)
    for row in c.all("SELECT account_id, period FROM bills WHERE status = 'issued'"):
        billed[row['account_id']].add(row['period'])
    for row in c.all("SELECT id, account_id, kind, amount_cents, period, posted_on, memo, reverses_id, applies_to FROM ledger_entries "
                     "WHERE kind IN ('water', 'opening', 'reversal')"):
        entries[row['account_id']].append(row)
    for row in c.all("SELECT r.account_id, MAX(b.period) AS period FROM import_rows r JOIN import_batches b ON b.id = r.batch_id "
                     "WHERE b.status = 'applied' AND r.account_id IS NOT NULL GROUP BY r.account_id"):
        through[row['account_id']] = row['period']
    found = []
    for account in accounts:
        lines = entries[account['id']]
        months = balance_trace.unbilled_months(readings[account['id']], billed[account['id']], balance_trace.charged_periods(lines),
                                               balance_trace.excel_through(lines, through.get(account['id'], '')))
        if months:
            found.append((account, months))
    return found



def _balance_figure(balance):
    if balance < 0:
        return ('Balance', str(ui.money(-balance)), 'Paid ahead (credit)')
    return ('Balance', str(ui.money(balance)), 'Amount owed' if balance else 'Nothing owed')


def _checks(trace):
    if not trace.unbilled:
        return ui.notice('Every month with a meter reading is charged, here or in the balance brought from Excel.', 'success')
    through = statements.month_label(trace.excel_start.through) if trace.excel_start else ''
    notes = []
    for month in trace.unbilled:
        label = statements.month_label(month.period)
        stops = f' and the balance brought from Excel stops at {through}' if through else ''
        notes.append(ui.notice(
            f'{label} has a meter reading ({month.previous} to {month.present}, {month.used} m³) but no water bill: no statement '
            f'here charged it{stops}. If the office billed {label} in Excel, that bill and its monthly dues are missing from this '
            'balance. An administrator adds them on the homeowner page with Add an old balance.', 'warn'))
    return ui.join(notes)


def _start(excel):
    if excel is None:
        return ui.notice('This balance did not come from an Excel statement: everything below was charged and paid here.')
    return ui.facts([
        ('Excel workbook', excel.filename or 'Not known'),
        ('Statements of', statements.month_label(excel.month)),
        ('Previous balance brought in', ui.money(excel.total_cents)),
        ('Bills inside it', f'Up to {statements.month_label(excel.through)}. The {statements.month_label(excel.month)} '
                            'bill itself was not brought in: a statement here charges it.'),
    ])


def _statements_table(rows):
    return ui.table(
        ['Month', 'Statement no.', 'Issued', 'Previous balance', 'This month', 'Total due'],
        [[s.month, ui.copyable(s.statement_no), statements.long_date(s.issued_on), ui.money(s.prior_cents),
          ui.money(s.this_month_cents), ui.money(s.due_cents)] for s in rows],
        empty='No statement was issued here yet.', numeric_cols=(3, 4, 5), fixed_order=True)


def _owed_table(trace):
    rows = [[o.month, o.words, balance_trace.PART_WORDS[o.part], ui.money(o.charged_cents), o.paid_by or '—', ui.money(o.open_cents)]
            for o in trace.owed]
    rows += [['—', f'Paid ahead: {credit.words}', balance_trace.PART_WORDS[credit.part], '', '—', ui.money(-credit.cents)]
             for credit in trace.credits]
    foot = ['', 'Balance', '', '', '', ui.money(trace.balance_cents)] if rows else None
    return ui.table(['Month', 'What', 'Part', 'Charged', 'Paid so far by', 'Still owed'], rows, foot=foot,
                    empty='Nothing is owed and nothing is paid ahead.', numeric_cols=(3, 5), fixed_order=True)


def _lines_table(trace, parts):
    rows = []
    for line in trace.lines:
        what = ui.raw(f'{ui.esc(line.words)}<span class="hint">{ui.esc(line.source)}</span>') if line.source else line.words
        rows.append([statements.long_date(line.posted_on), what, ui.money(line.charged_cents) if line.charged_cents else '',
                     ui.money(line.paid_cents) if line.paid_cents else '', line.settled or '—',
                     *[ui.money(line.owed_after.get(part, 0)) for part in parts], ui.money(line.balance_after)])
    headers = ['Date', 'What', 'Charged', 'Paid', 'Paid by / paid for', *[f'{balance_trace.PART_WORDS[part]} owed' for part in parts], 'Balance']
    numeric = (2, 3, *range(5, 6 + len(parts)))
    return ui.table(headers, rows, empty='Nothing has been billed or paid yet.', numeric_cols=numeric, fixed_order=True)
