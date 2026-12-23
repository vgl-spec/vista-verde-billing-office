"""CSV and XLSX downloads of the office lists. Stdlib only (no openpyxl on the LAN path).

Each dataset is (title, roles, loader). A loader takes (c, query dict) and returns
(filename stem, headers, rows); cells are str, int or Decimal so Excel keeps numbers numeric.
"""
import csv
import io
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from . import UserError, billing, cash_out, cashier, db, funds, ledger, payment_details, receipts, statements, transmittal, xlsx
from .http import DATE_PATTERN, PERIOD_PATTERN

ALL_ROLES = ('admin', 'staff', 'cashier')
OFFICE_ROLES = ('admin', 'staff')
NOT_HOMEOWNERS = 'Not homeowners'
FORMULA_START = ('=', '+', '-', '@', '\t', '\r')


@dataclass(frozen=True)
class Dataset:
    title: str
    roles: tuple
    loader: object


# --- file writers -----------------------------------------------------------------------------------

def to_csv(headers, rows):
    """UTF-8 with BOM: without it Excel on Windows reads ₱ and ñ as mojibake."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator='\r\n')
    writer.writerow([_safe_text(h) for h in headers])
    for row in rows:
        writer.writerow([_safe_text(cell) if isinstance(cell, str) else cell for cell in row])
    return ('﻿' + buffer.getvalue()).encode('utf-8')


def to_xlsx(sheet_name, headers, rows):
    """One-sheet workbook with a bold header row that stays in view."""
    return xlsx.workbook([xlsx.Sheet(sheet_name, [[xlsx.Cell(header, 'head') for header in headers], *rows], frozen_rows=1)])


def _safe_text(value):
    """Neutralise spreadsheet formulas in text cells (a homeowner named '=HYPERLINK(...)')."""
    text = str(value)
    return "'" + text if text.startswith(FORMULA_START) else text


# --- datasets ---------------------------------------------------------------------------------------

def _pesos(cents):
    return statements.money_decimal(cents)


def _period(query, c):
    period = query.get('period') or billing.current_period(c)
    if not PERIOD_PATTERN.fullmatch(period):
        raise UserError('Use a billing month in YYYY-MM format.')
    return period


def date_range(query):
    today = date.fromisoformat(db.today())
    start = _date(query.get('from'), today.replace(day=1).isoformat())
    end = _date(query.get('to'), today.isoformat())
    if start > end:
        raise UserError('The start date is after the end date.')
    return start, end


def _date(value, default):
    if not value:
        return default
    if not DATE_PATTERN.fullmatch(value):
        raise UserError('Dates must look like 2026-10-31.')
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise UserError('Dates must be real dates.') from None


def load_homeowners(c, query):
    rows = c.all(
        'SELECT a.account_no, a.name, a.address, a.category, a.type_check, a.status, a.water_source, p.code AS phase, '
        'COALESCE(b.balance, 0) AS balance FROM accounts a JOIN phases p ON p.id = a.phase_id LEFT JOIN '
        '(SELECT account_id, SUM(amount_cents) AS balance FROM ledger_entries GROUP BY account_id) b ON b.account_id = a.id '
        'WHERE a.is_hidden = 0 ORDER BY p.code, a.account_no')
    return ('homeowners', ['Account no.', 'Name', 'Address', 'Phase', 'Type', 'Status', 'Water source', 'Balance (PHP)'],
            [[r['account_no'], r['name'], r['address'], r['phase'], 'to check' if r['type_check'] else r['category'], r['status'], r['water_source'],
              _pesos(r['balance'])] for r in rows])


def load_readings(c, query):
    period = _period(query, c)
    phase = query.get('phase', 'all')
    clause, params = ('', ())
    if phase != 'all':
        if not c.scalar('SELECT 1 FROM phases WHERE code = ?', (phase,)):
            raise UserError('Choose a phase code from the list, or all.')
        clause, params = ' AND p.code = ?', (phase,)
    rows = c.all('SELECT a.account_no, a.name, p.code AS phase, r.previous, r.present, r.old_meter_used, '
                 'r.read_on, r.flag FROM readings r '
                 'JOIN accounts a ON a.id = r.account_id JOIN phases p ON p.id = a.phase_id '
                 f'WHERE r.period = ? AND {billing.READ}{clause} ORDER BY p.code, a.account_no', (period,) + params)
    return (f'readings-{period}', ['Account no.', 'Name', 'Phase', 'Previous', 'Present', 'Used (m3)', 'Date read', 'Flag'],
            [[r['account_no'], r['name'], r['phase'], Decimal(r['previous']), Decimal(r['present']),
              billing.reading_usage(r), r['read_on'] or '', r['flag']] for r in rows])


def load_bills(c, query):
    period = _period(query, c)
    rows = c.all('SELECT b.statement_no, b.status, b.water_cents, b.dues_cents, b.other_cents, b.total_cents, b.prior_balance_cents, '
                 'b.due_on, b.issued_on, a.account_no, a.name FROM bills b JOIN accounts a ON a.id = b.account_id '
                 "WHERE b.period = ? AND b.status <> 'cancelled' ORDER BY a.account_no", (period,))
    return (f'bills-{period}', ['Statement no.', 'Status', 'Account no.', 'Name', 'Water', 'Dues', 'Other', 'Current charges',
                                'Previous balance', 'Amount due', 'Issued', 'Due'],
            [[r['statement_no'] if r['status'] == 'issued' else '', r['status'], r['account_no'], r['name'], _pesos(r['water_cents']),
              _pesos(r['dues_cents']), _pesos(r['other_cents']), _pesos(r['total_cents']), _pesos(r['prior_balance_cents']),
              _pesos(r['prior_balance_cents'] + r['total_cents']), r['issued_on'] or '', r['due_on']] for r in rows])


def load_payments(c, query):
    start, end = date_range(query)
    # What each receipt paid for, one column per cashier tab (older payments count as water bill).
    rows = c.all('SELECT p.id, p.paid_on, p.receipt_type, p.receipt_no, p.amount_cents, p.method, p.status, p.void_reason, '
                 "CASE WHEN a.is_hidden = 1 THEN '' ELSE a.account_no END AS account_no, COALESCE(NULLIF(p.payer_name, ''), a.name) AS name, "
                 'u.display_name, COALESCE(s.bill, 0) AS bill, COALESCE(s.dues, 0) AS dues, COALESCE(s.misc, 0) AS misc, COALESCE(s.bond, 0) AS bond '
                 'FROM payments p JOIN accounts a ON a.id = p.account_id LEFT JOIN users u ON u.id = p.created_by '
                 "LEFT JOIN (SELECT payment_id, account_id, SUM(CASE WHEN applies_to IN ('', 'bill') THEN -amount_cents ELSE 0 END) AS bill, "
                 "SUM(CASE WHEN applies_to = 'dues' THEN -amount_cents ELSE 0 END) AS dues, "
                 f"SUM(CASE WHEN applies_to = 'misc' AND part NOT IN {funds.DEPOSIT_PARTS} THEN -amount_cents ELSE 0 END) AS misc, "
                 f"SUM(CASE WHEN applies_to = 'misc' AND part IN {funds.DEPOSIT_PARTS} THEN -amount_cents ELSE 0 END) AS bond "
                 "FROM ledger_entries WHERE kind = 'payment' GROUP BY payment_id, account_id) s ON s.payment_id = p.id AND s.account_id = p.account_id "
                 'WHERE p.paid_on >= ? AND p.paid_on <= ? ORDER BY p.paid_on, p.receipt_no', (start, end))
    fees = _fee_words(c, start, end)
    return (f'payments-{start}-to-{end}', ['Date paid', 'Receipt', 'Receipt no.', 'Account no.', 'Name', 'Amount (PHP)', 'Water bill (PHP)',
                                           'Monthly dues (PHP)', 'Miscellaneous (PHP)', 'Cash bond and deposits (PHP)', 'Miscellaneous details', 'Method', 'Status',
                                           'Void reason', 'Recorded by'],
            [[r['paid_on'], r['receipt_type'], r['receipt_no'], r['account_no'], r['name'], _pesos(r['amount_cents']), _pesos(r['bill']),
              _pesos(r['dues']), _pesos(r['misc']), _pesos(r['bond']), '; '.join(fees.get(r['id'], ())), r['method'],
              r['status'], r['void_reason'], r['display_name'] or ''] for r in rows])


def _fee_words(c, start, end):
    """{payment id: ['Miscellaneous: Sticker', ...]}: every fee of the miscellaneous receipts of a range."""
    found = defaultdict(list)
    for row in c.all("SELECT l.payment_id, l.memo FROM ledger_entries l JOIN payments p ON p.id = l.payment_id AND p.account_id = l.account_id "
                     "WHERE l.kind = 'payment' AND l.applies_to = 'misc' AND p.paid_on >= ? AND p.paid_on <= ? ORDER BY l.memo", (start, end)):
        words = row['memo'].split(' · ', 1)[-1]
        if words not in found[row['payment_id']]:
            found[row['payment_id']].append(words)
    return found


def aging_rows(c):
    """Every account that owes something: buckets by age of the unpaid charge. One ledger query."""
    today = date.fromisoformat(db.today())
    # Archived homeowners are out of the lists, their balances too (office, 2026-12-05); the archive page still shows them.
    grouped = statements.entries_by_account(
        c, 'SELECT l.account_id FROM ledger_entries l JOIN accounts a ON a.id = l.account_id '
           "WHERE a.archived_status = '' GROUP BY l.account_id HAVING SUM(l.amount_cents) > 0")
    if not grouped:
        return []
    marks = ', '.join('?' for _ in grouped)
    accounts = {a['id']: a for a in c.all(f'SELECT id, account_no, name, address, status, phase_id FROM accounts WHERE id IN ({marks})',
                                         tuple(grouped))}
    result = []
    for account_id, entries in grouped.items():
        aging = ledger.fifo_open_charges(entries)
        buckets = statements.bucket_open_charges(aging.open_charges, today)
        oldest = min((ch.period for ch in aging.open_charges), default='')
        result.append({**accounts[account_id], 'buckets': buckets, 'total': sum(buckets), 'oldest_period': oldest,
                       'open_charges': aging.open_charges})
    result.sort(key=lambda r: (-r['total'], r['account_no']))
    return result


def load_aging(c, query):
    return ('aging', ['Account no.', 'Name', 'Address', 'Status'] + list(statements.AGING_BUCKETS) + ['Total owed', 'Oldest unpaid month'],
            [[r['account_no'], r['name'], r['address'], r['status']] + [_pesos(b) for b in r['buckets']]
             + [_pesos(r['total']), r['oldest_period']] for r in aging_rows(c)])


def collection_summary(c, start, end):
    by_method = c.all("SELECT method, COUNT(*) AS n, SUM(amount_cents) AS total FROM payments WHERE status = 'posted' "
                      'AND paid_on >= ? AND paid_on <= ? GROUP BY method ORDER BY method', (start, end))
    by_cashier = c.all("SELECT COALESCE(u.display_name, '') AS cashier, COUNT(*) AS n, SUM(p.amount_cents) AS total FROM payments p "
                       "LEFT JOIN users u ON u.id = p.created_by WHERE p.status = 'posted' AND p.paid_on >= ? AND p.paid_on <= ? "
                       "GROUP BY COALESCE(u.display_name, '') ORDER BY cashier", (start, end))
    voided = c.one("SELECT COUNT(*) AS n, COALESCE(SUM(amount_cents), 0) AS total FROM payments WHERE status = 'voided' "
                   'AND paid_on >= ? AND paid_on <= ?', (start, end))
    return by_method, by_cashier, voided


def collection_split(c, start, end):
    """Posted collections by fund and by phase (water, dues, miscellaneous and cash bonds are banked separately)."""
    found = {r['fund']: r for r in c.all(
        f"SELECT {funds.FUND_SQL} AS fund, COUNT(DISTINCT p.id) AS n, -SUM(l.amount_cents) AS total "
        "FROM ledger_entries l JOIN payments p ON p.id = l.payment_id AND p.account_id = l.account_id "
        "WHERE l.kind = 'payment' AND p.status = 'posted' AND p.paid_on >= ? AND p.paid_on <= ? "
        f'GROUP BY {funds.FUND_SQL}', (start, end))}
    by_fund = [found[fund] for fund in funds.FUNDS if fund in found]
    by_phase = c.all(
        f"SELECT CASE WHEN a.id = '{cashier.NAME_LATER_ID}' THEN '{cashier.NAME_LATER_NAME}' WHEN a.is_hidden = 1 THEN '{NOT_HOMEOWNERS}' ELSE ph.name END AS phase, COUNT(*) AS n, SUM(p.amount_cents) AS total "
        "FROM payments p JOIN accounts a ON a.id = p.account_id JOIN phases ph ON ph.id = a.phase_id "
        "WHERE p.status = 'posted' AND p.paid_on >= ? AND p.paid_on <= ? GROUP BY 1, a.is_hidden ORDER BY a.is_hidden, 1",
        (start, end))
    return by_fund, by_phase


def misc_by_kind(c, start, end):
    """[(kind, receipts, centavos)] of the posted miscellaneous payments of a range, in the cashier's order of kinds. An
    old kind counts under the kind that replaced it (`ledger.OLD_MISC_KINDS`); a receipt is counted once per kind."""
    rows = c.all("SELECT l.part, l.payment_id, -SUM(l.amount_cents) AS total "
                 "FROM ledger_entries l JOIN payments p ON p.id = l.payment_id AND p.account_id = l.account_id "
                 "WHERE l.kind = 'payment' AND l.applies_to = 'misc' AND p.status = 'posted' AND p.paid_on >= ? AND p.paid_on <= ? "
                 'GROUP BY l.part, l.payment_id', (start, end))
    receipts_of, totals = defaultdict(set), defaultdict(int)
    for row in rows:
        kind = ledger.OLD_MISC_KINDS.get(row['part'], row['part'])
        receipts_of[kind].add(row['payment_id'])
        totals[kind] += row['total']
    order = list(ledger.MISC_KINDS)
    return [(kind, len(receipts_of[kind]), totals[kind])
            for kind in sorted(totals, key=lambda k: order.index(k) if k in order else len(order))]


def payments_by_method(c, start, end):
    """[(method, [payment rows])] of the posted payments of a date range, in the order of `receipts.METHOD_LABELS`, each
    method's in date and receipt order. A row carries the bank, check or reference number, remarks and what it paid for.
    Its amounts add up to the same total as `collection_summary` (office, 2026-12-05: the check total must match the bank)."""
    flags = ', '.join(f"MAX(CASE WHEN {funds.FUND_SQL} = '{fund}' THEN 1 ELSE 0 END) AS {fund}" for fund in funds.FUNDS)
    rows = c.all(
        'SELECT p.id, p.paid_on, p.receipt_type, p.receipt_no, p.amount_cents, p.method, p.bank, p.bank_account_no, p.reference_no, '
        "p.check_date, p.check_amount_cents, p.remarks, CASE WHEN a.is_hidden = 1 THEN '' ELSE a.account_no END AS account_no, "
        "COALESCE(NULLIF(p.payer_name, ''), a.name) AS name, "
        + ', '.join(f'COALESCE(s.{fund}, 0) AS {fund}' for fund in funds.FUNDS) +
        ' FROM payments p JOIN accounts a ON a.id = p.account_id '
        f'LEFT JOIN (SELECT l.payment_id, l.account_id, {flags} FROM ledger_entries l JOIN payments q ON q.id = l.payment_id '
        "WHERE l.kind = 'payment' AND q.paid_on >= ? AND q.paid_on <= ? GROUP BY l.payment_id, l.account_id) s "
        'ON s.payment_id = p.id AND s.account_id = p.account_id '
        "WHERE p.status = 'posted' AND p.paid_on >= ? AND p.paid_on <= ? ORDER BY p.paid_on, p.receipt_type, p.receipt_no",
        (start, end, start, end))
    grouped = {method: [] for method in receipts.METHOD_LABELS}
    for row in rows:
        grouped[row['method']].append(row)
    return [(method, found) for method, found in grouped.items() if found]


def paid_for_words(row):
    """'Water, Monthly dues': the funds one receipt paid (a row of `payments_by_method`)."""
    return ', '.join(label for fund, label in funds.FUNDS.items() if row[fund])


def load_payment_methods(c, query):
    """Every posted payment of the range under its method, a total line per method and the total received."""
    start, end = date_range(query)
    headers = ['Method', 'Date paid', 'Receipt', 'Account no.', 'Name', 'For', 'Amount (PHP)', 'Bank', 'Account no. on the check',
               'Check or reference no.', 'Date on the check', 'Amount of the check (PHP)', 'Remarks']
    blank = [''] * 6
    rows, count, total = [], 0, 0
    for method, found in payments_by_method(c, start, end):
        label = receipts.METHOD_LABELS[method]
        rows += [[label, r['paid_on'], receipts.receipt_label(r), r['account_no'], r['name'], paid_for_words(r), _pesos(r['amount_cents']),
                  r['bank'], r['bank_account_no'], r['reference_no'], r['check_date'],
                  _pesos(r['check_amount_cents']) if r['check_amount_cents'] else '', r['remarks']] for r in found]
        cents = sum(r['amount_cents'] for r in found)
        rows.append([f'Total {label}', '', f'{len(found)} payments', '', '', '', _pesos(cents), *blank])
        count, total = count + len(found), total + cents
    rows.append(['Total received', '', f'{count} payments', '', '', '', _pesos(total), *blank])
    return f'payments-by-method-{start}-to-{end}', headers, rows


def load_daily(c, query):
    """One day's receipts, every fund, in the columns of the office's daily sheets."""
    day, batch = _date(query.get('date'), db.today()), query.get('batch', 'day')
    if batch not in transmittal.BATCHES:
        raise UserError('Choose the whole day, the morning or the afternoon.')
    sheets, _ = transmittal.batch_sheets(c, day)
    columns = {**ledger.WATER_PARTS, ledger.ADVANCE: 'Advance', funds.NOT_SPLIT: 'Not split'}
    rows = [[funds.FUNDS[fund], line.receipt, line.name, line.phase, ledger.MISC_KINDS.get(line.kind, ''), line.particulars,
             receipts.METHOD_LABELS[line.method], _pesos(line.cents), *(_pesos(line.columns.get(part, 0)) for part in columns)]
            for fund, lines in sheets[batch].items() for line in lines]
    return (f'daily-collections-{day}' + ('' if batch == 'day' else f'-{batch}'), ['Fund', 'Receipt', 'Name', 'Phase', 'Kind', 'Particulars', 'Paid by', 'Amount (PHP)',
                                         *columns.values()], rows)


def load_collections(c, query):
    start, end = date_range(query)
    by_method, by_cashier, voided = collection_summary(c, start, end)
    by_fund, by_phase = collection_split(c, start, end)
    rows = [['For', funds.FUNDS[r['fund']], r['n'], _pesos(r['total'])] for r in by_fund]
    rows += [['By phase', r['phase'], r['n'], _pesos(r['total'])] for r in by_phase]
    rows += [['By method', r['method'], r['n'], _pesos(r['total'])] for r in by_method]
    rows += [['By cashier', r['cashier'] or 'Other office', r['n'], _pesos(r['total'])] for r in by_cashier]
    rows.append(['Voided (not counted)', '', voided['n'], _pesos(voided['total'])])
    paid_out = cash_out.totals_between(c, start, end)
    rows += [['Paid out', f"{cash_out.KINDS[r['kind']]}, {cash_out.SOURCES[r['source']]}", r['n'], _pesos(r['total'])] for r in paid_out]
    rows.append(['Received less paid out', '', '', _pesos(sum(r['total'] for r in by_method) - sum(r['total'] for r in paid_out))])
    return (f'collections-{start}-to-{end}', ['Group', 'Name', 'Payments', 'Total (PHP)'], rows)


DATASETS = {
    'homeowners': Dataset('Homeowners', OFFICE_ROLES, load_homeowners),
    'readings': Dataset('Readings', OFFICE_ROLES, load_readings),
    'bills': Dataset('Bills', OFFICE_ROLES, load_bills),
    'payments': Dataset('Payments', ALL_ROLES, load_payments),
    'daily': Dataset('Daily collections', ALL_ROLES, load_daily),
    'aging': Dataset('Unpaid balances', OFFICE_ROLES, load_aging),
    'collections': Dataset('Collections', OFFICE_ROLES, load_collections),
    'payment_methods': Dataset('Payments by method', OFFICE_ROLES, load_payment_methods),
}
