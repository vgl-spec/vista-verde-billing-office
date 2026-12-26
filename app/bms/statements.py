"""Statements of account, the billing calendar, office settings with defaults, and account aging.

Shared by the cycle, payments and reports screens. Everything here reads; nothing writes.

Billing calendar: period 'YYYY-MM' is the month the meter is read (on the 11th). It covers the
12th of the month before through the 11th of the period month; bills are issued and fall due in
the period month (issue_day / due_day settings) and penalties start on penalty_day.
"""
import calendar
import json
import re
import zipfile
from collections import defaultdict
from datetime import date
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape as xml_escape

from . import areas, db, ledger, ui
from .config import APP_DIR
from .money import format_reading

DOCX_TEMPLATE = APP_DIR.parent / 'templates' / 'Statement of Account Template.docx'
DOCX_TYPE = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'

# Settings the admin screen may not have saved yet. Seeded keys (0001) are repeated so a missing
# row never crashes a statement; the stored value always wins.
SETTING_DEFAULTS = {
    # As printed on the office's own statement (photo, 2026-11-29); migration 0608 gives an existing office the same.
    'association_name': 'Vista Verde North Executive Village Homeowners Association, Inc.',
    'association_address': 'V. V. Ave. Corner Brasilia St., Llano, Caloocan City',
    'association_contact': 'VVNEVHAI Office: 8-251-76-25 / Email: vvnevhai@gmail.com',
    'dues_cents': 10000,
    'penalty_rate_percent': 3,
    'penalty_day': 28,
    'due_day': 27,
    'issue_day': 22,
    'policy_confirmed': False,
    'maynilad_rate_per_m3': '56.68',
    'disconnect_after_months': 1,
    # The office stopped charging penalties (site visit 2026-11-09); a statement shows the
    # penalty note only when this is on or the bill itself asks for it.
    'show_penalty_note': False,
    # Site visit notes (2026-11-09, statement format): monthly dues are a separate billing with a BIR
    # invoice, and the disconnection notice is not printed. Admin settings can turn either back on.
    'dues_on_water_bill': False,
    'show_disconnection_note': False,
    'penalty_note': '',
    'disconnection_note': ('Only one (1) month delay of water payment is allowed. An account with an unpaid '
                           'balance past that is subject to disconnection without further notice.'),
    'payment_instructions': ('Pay at the HOA office during office hours and bring this statement. '
                             'Always ask for an official receipt (OR).'),
}
KIND_LABELS = {
    'water': 'Water', 'dues': 'Monthly dues', 'penalty': 'Penalty', 'system_loss': 'System loss',
    'other': 'Other charge', 'opening': 'Old balance', 'payment': 'Payment',
    'reversal': 'Correction', 'adjustment': 'Adjustment',
}
AGING_BUCKETS = ('0–30 days', '31–60 days', '61–90 days', 'Over 90 days')
WATER_UNIT = 'Water Management'  # printed under the association's name on every water bill
_CREDIT_LABELS = {'bill': 'Water bill', 'dues': 'Monthly dues', 'misc': 'Miscellaneous'}


def credit_note(aging):
    """Plain words for what an advance credit covers, e.g. 'Monthly dues only · Paid ahead (credit)'."""
    parts = [(purpose, aging.credit_by_purpose[purpose]) for purpose in ledger.PURPOSES if aging.credit_by_purpose.get(purpose)]
    general = aging.credit_cents - sum(cents for _, cents in parts)
    if len(parts) == 1 and not general:
        purpose = parts[0][0]
        scope = 'Monthly dues only' if purpose == 'dues' else _CREDIT_LABELS[purpose]
        return f'{scope} · Paid ahead (credit)'
    if parts:
        bits = [f'{_CREDIT_LABELS[p]} {ui.money(cents)}' for p, cents in parts]
        if general:
            bits.append(f'Other {ui.money(general)}')
        return f"{', '.join(bits)} · Paid ahead (credit)"
    return 'Paid ahead (credit)'


def balance_figures(aging):
    """Headline figures keeping what is owed ('To pay') separate from advance credit ('Advance payment').

    A monthly dues credit cannot pay a water bill, so netting them into one 'Balance' made a ₱4,240 water bill with a
    ₱100 dues credit read as ₱4,140 owed (1D-0676, 2026-12-26).
    """
    figures = [('To pay', str(ui.money(aging.owed_cents)), 'Amount owed' if aging.owed_cents else 'Nothing owed')]
    if aging.credit_cents:
        figures.append(('Advance payment', str(ui.money(aging.credit_cents)), credit_note(aging), 'good'))
    return figures
# Where an imported balance came from ("(Excel PH1D row 149)"): kept on the ledger for tracing, never printed.
# A sheet name may hold its own brackets ("PH 1F (3)": each month's copy of the 1F sheet).
EXCEL_TRACE = re.compile(r'\s*\(Excel (?:[^()]|\([^()]*\))*\)\s*$')
_TABLE_ROW_START = re.compile(r'<w:tr[ >]')


# --- settings ---------------------------------------------------------------------------------

def office_settings(c):
    """Every known setting (stored value, else default) in one query."""
    stored = {row['key']: json.loads(row['value']) for row in c.all('SELECT key, value FROM settings')}
    return {key: stored.get(key, default) for key, default in SETTING_DEFAULTS.items()}


def penalty_note(settings):
    if settings['penalty_note']:
        return settings['penalty_note']
    return (f"A {settings['penalty_rate_percent']}% penalty per month is added to any unpaid amount "
            f"from the {ordinal(settings['penalty_day'])} day of the month.")


def statement_notes(detail, settings):
    """Which notes this statement prints. A draft's own choice (detail) beats the office default."""
    return {
        'penalty': detail.get('show_penalty', bool(settings['show_penalty_note'])),
        'disconnection': detail.get('show_disconnection', bool(settings['show_disconnection_note'])),
        'note': detail.get('note', ''),
    }


def ordinal(number):
    number = int(number)
    suffix = 'th' if 10 <= number % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(number % 10, 'th')
    return f'{number}{suffix}'


# --- calendar ----------------------------------------------------------------------------------

def add_months(period, months):
    year, month = (int(part) for part in period.split('-'))
    index = year * 12 + month - 1 + months
    return f'{index // 12:04d}-{index % 12 + 1:02d}'


def day_in(period, day):
    """Date for `day` of the period month, clamped to the month's length (due day 31 in February)."""
    year, month = (int(part) for part in period.split('-'))
    return date(year, month, min(int(day), calendar.monthrange(year, month)[1]))


def month_label(period):
    return day_in(period, 1).strftime('%B %Y')


def short_month(period):
    return day_in(period, 1).strftime('%b %Y')


def dues_month(period):
    """The month the office names on dues: the statement of November collects the dues of October ("OCT 2026 MD")."""
    return add_months(period, -1)


def charge_month(charge):
    """The month to print beside a charge."""
    return short_month(dues_month(charge.period) if charge.kind == 'dues' else charge.period)


def long_date(iso_day):
    """'2026-11-05' -> 'November 5, 2026'; '' when there is no date."""
    return db.spoken_date(date.fromisoformat(iso_day)) if iso_day else ''


def weekday_date(iso_day):
    """'2026-11-25' -> 'Wednesday, November 25, 2026' (the cash drawer asks staff to confirm the day by name)."""
    return f"{date.fromisoformat(iso_day):%A}, {long_date(iso_day)}" if iso_day else ''


def period_covered(period):
    start, end = period_days(period)
    return f"{db.spoken_date(start)} to {db.spoken_date(end)}"


# --- aging ---------------------------------------------------------------------------------------

LEDGER_COLUMNS = 'id, account_id, kind, amount_cents, period, posted_on, created_at, memo, reverses_id, bill_id, applies_to, payment_id, part, pays_id'


def entries_by_account(c, account_filter_sql, params=()):
    """Ledger entries grouped per account in one query. `account_filter_sql` is trusted SQL
    selecting account ids (e.g. a subquery), never user text."""
    grouped = defaultdict(list)
    for entry in c.all(f'SELECT {LEDGER_COLUMNS} FROM ledger_entries WHERE account_id IN ({account_filter_sql})', params):
        grouped[entry['account_id']].append(entry)
    return grouped


def bucket_open_charges(open_charges, today):
    """Sum open amounts into the four aging buckets by days since the charge was posted."""
    totals = [0, 0, 0, 0]
    for charge in open_charges:
        age = (today - date.fromisoformat(charge.posted_on)).days
        index = 0 if age <= 30 else 1 if age <= 60 else 2 if age <= 90 else 3
        totals[index] += charge.open_cents
    return totals


def describe_open_charge(charge):
    label = KIND_LABELS.get(charge.kind, charge.kind)
    memo = EXCEL_TRACE.sub('', charge.memo or '')
    if memo and charge.kind in ('other', 'opening', 'adjustment', 'system_loss'):
        # A memo that already names the charge ("System loss: 15 m³ × ₱20.27") replaces the label instead of repeating it.
        label = memo if memo.lower().startswith(label.lower()) else f'{label} ({memo})'
    return f'{label} – {charge_month(charge)}'


# Old balances carry the words of their workbook ("PREV. BILL SEPT. 12 ... OCT. 11"). A statement says one short line per
# kind (office, 2026-11-25: the long lines confused homeowners). First match wins; anything else prints as typed.
_OLD_BALANCE_WORDS = ((re.compile('dues', re.I), 'Monthly dues (previous months)'), (re.compile('penalt', re.I), 'Penalty (previous)'),
                      (re.compile('loss', re.I), 'System loss (previous)'), (re.compile('bill|water', re.I), 'Previous water bill'))
PRIOR_ORDER = ('water bill', 'system loss', 'penalty')  # by the words of the line; then the rest, dues last
_PRIOR_KIND_WORDS = {'water': 'Water bill', 'dues': 'Monthly dues', 'penalty': 'Penalty', 'system_loss': 'System loss'}


def prior_line(charge):
    """One unpaid charge as a line of the statement's previous balance."""
    if charge.kind in _PRIOR_KIND_WORDS:
        return f'{_PRIOR_KIND_WORDS[charge.kind]}, {charge_month(charge)}'
    memo = EXCEL_TRACE.sub('', charge.memo or '')
    if charge.kind == 'opening':
        kind = ledger.old_balance_kind(memo)
        return next((words for pattern, words in _OLD_BALANCE_WORDS if pattern.search(kind)), memo or KIND_LABELS['opening'])
    return describe_open_charge(charge)


# --- statements ---------------------------------------------------------------------------------

def load_statements(c, bill_ids):
    """View models for the given bills, ordered by account number. Six queries total, however many bills."""
    if not bill_ids:
        return []
    marks = ', '.join('?' for _ in bill_ids)
    bills = c.all(
        'SELECT b.*, a.account_no, a.name, a.address, a.phase_id, a.area, a.category, p.name AS phase_name '
        'FROM bills b JOIN accounts a ON a.id = b.account_id JOIN phases p ON p.id = a.phase_id '
        f"WHERE b.id IN ({marks}) AND b.status <> 'cancelled' ORDER BY a.account_no, b.period",
        tuple(bill_ids))
    if not bills:
        return []
    account_sql = f'SELECT account_id FROM bills WHERE id IN ({marks})'
    entries = entries_by_account(c, account_sql, tuple(bill_ids))
    issued = defaultdict(list)
    for row in c.all(f"SELECT account_id, period, issued_on FROM bills WHERE status = 'issued' AND account_id IN ({account_sql})",
                     tuple(bill_ids)):
        issued[row['account_id']].append(row)
    payments = defaultdict(list)
    for row in c.all('SELECT account_id, receipt_type, receipt_no, paid_on, amount_cents, created_at FROM payments '
                     f"WHERE status = 'posted' AND account_id IN ({account_sql}) ORDER BY paid_on, created_at",
                     tuple(bill_ids)):
        payments[row['account_id']].append(row)
    plans = areas.load_plans(c)
    return [{**_statement_model(bill, entries[bill['account_id']], issued[bill['account_id']], payments[bill['account_id']]),
             'area_mark': areas.mark(plans, bill, 'soa')} for bill in bills]


def _statement_model(bill, entries, issued_bills, payments):
    own = [e for e in entries if e['bill_id'] == bill['id']]
    # The statement is a snapshot at issue: anything recorded after this bill's own ledger lines
    # (later payments, later corrections) belongs on the next statement.
    cutoff = min((e['created_at'] for e in own), default=None)
    before = [e for e in entries if e['bill_id'] != bill['id'] and (cutoff is None or e['created_at'] < cutoff)]
    aging = ledger.fifo_open_charges(before)
    merged = defaultdict(int)  # lines with the same words are one line on paper
    for charge in aging.open_charges:
        merged[prior_line(charge)] += charge.open_cents
    # Always in the same order on paper: water bill, system loss, penalty, the rest as posted, then dues.
    prior_items = sorted(merged.items(), key=lambda item: (is_dues_line(item[0]), next(
        (rank for rank, word in enumerate(PRIOR_ORDER) if word in item[0].lower()), len(PRIOR_ORDER))))
    dues_ahead = ledger.dues_not_on_statement(aging.credit_by_purpose.get('dues', 0), bill['dues_cents'])
    if aging.credit_cents - dues_ahead:
        prior_items.append(('Advance payment (credit)', dues_ahead - aging.credit_cents))
    prior_cents = sum(amount for _, amount in prior_items)
    last_issued = max((b['issued_on'] for b in issued_bills if b['period'] < bill['period'] and b['issued_on']), default='')
    received = [p for p in payments if p['paid_on'] > last_issued and (cutoff is None or p['created_at'] < cutoff)]
    return {
        'bill': bill,
        'detail': json.loads(bill['detail']),
        'is_draft': bill['status'] == 'draft',
        'prior_items': prior_items,
        'prior_cents': prior_cents,
        'payments': received,
        'dues_ahead_cents': dues_ahead,
        'amount_due_cents': prior_cents + bill['total_cents'],
    }


# A statement always fits one sheet: the more lines it has, the smaller its type (app.css .soa-tight ...).
NOTE_CHARACTERS_PER_LINE = 100
SHEET_SIZES = ((15, 'soa-roomy'), (20, 'soa-tight'), (27, 'soa-tighter'))
SMALLEST_SHEET = 'soa-tightest'
DUES_ROW = ' class="soa-dues"'   # monthly dues are highlighted whenever they are on the statement (office, 2026-11-30)


def is_dues_line(label):
    return label.startswith('Monthly dues')


OFFICE_COPY_LABEL = 'HOA copy'
COPY_LABELS = ('Members copy', OFFICE_COPY_LABEL)  # the office's own wording (Jema)


def render_statement(model, settings):
    """One A4 sheet (`.doc-page`, landscape) holding the same statement twice: the member keeps one
    half, the office files the other. The office asked for this to halve paper for ~1,800 bills."""
    copies = ''.join(_statement_copy(model, settings, label) for label in COPY_LABELS)
    return ui.raw(f'<article class="doc doc-page soa-sheet">{copies}</article>')


def render_office_sheets(models, settings):
    """The HOA copy only, two different homeowners on each A4 sheet, in the order given. Members already hold their copy
    from Excel; the office lays these beside it to compare (office, 2026-12-22)."""
    halves = [_statement_copy(model, settings, OFFICE_COPY_LABEL) for model in models]
    if len(halves) % 2:
        halves.append('<div class="soa-copy"></div>')  # keeps the last statement on its half of the sheet
    return ui.join(ui.raw(f'<article class="doc doc-page soa-sheet">{left}{right}</article>')
                   for left, right in zip(halves[::2], halves[1::2]))


def _statement_copy(model, settings, copy_label):
    e = ui.esc
    bill, detail = model['bill'], model['detail']
    period = bill['period']
    draft_banner = '<p class="soa-draft">DRAFT – not yet issued. Do not deliver.</p>' if model['is_draft'] else ''
    # A long contact line breaks only at its slashes, never inside a phone number.
    org_lines = ''.join('<p class="soa-org-line">' + ' / '.join(f'<span>{e(part)}</span>' for part in line.split(' / ')) + '</p>'
                        for line in (settings['association_address'], settings['association_contact']) if line)

    bracket_rows = ''.join(
        f"<tr><td>{e(line['label'])}</td><td class=\"num\">{e(line['qty'] or '')}</td>"
        f"<td class=\"num\">{e(ui.money(line['rate_cents'])) if line['rate_cents'] is not None else 'flat'}</td>"
        f"<td class=\"num\">{ui.money(line['amount_cents'])}</td></tr>"
        for line in detail['lines'])
    other_rows = ''.join(
        f"<tr><td colspan=\"3\">{e(other_line_label(line))}</td><td class=\"num\">{ui.money(line['amount_cents'])}</td></tr>"
        for line in detail.get('other_lines', []))
    prior_rows = ''.join(
        f'<tr{DUES_ROW if is_dues_line(label) else ""}><td>{e(label)}</td><td class="num">{ui.money(amount)}</td></tr>'
        for label, amount in model['prior_items']
    ) or '<tr><td>No unpaid balance from earlier statements.</td><td class="num">₱0.00</td></tr>'
    payment_rows = ''.join(
        f"<tr><td>{e(long_date(p['paid_on']))}</td><td>{e(p['receipt_type'])} {e(p['receipt_no'])}</td><td class=\"num\">{ui.money(p['amount_cents'])}</td></tr>"
        for p in model['payments']
    )
    payments_table = ('<p class="soa-cap">Payments received since the last statement (already deducted above)</p>'
                      f'<table class="soa-table"><tbody>{payment_rows}</tbody></table>' if payment_rows
                      else '<p class="soa-cap soa-none">No payments received since the last statement.</p>')
    dues_label = (f"Monthly dues, {month_label(dues_month(period))}" if detail['dues_months'] == 1
                  else f"Monthly dues ({detail['dues_months']} months)")
    dues_row = (f'<tr{DUES_ROW}><td colspan="3">{e(dues_label)}</td><td class="num">{ui.money(bill["dues_cents"])}</td></tr>'
                if detail['dues_months'] else '')
    loss = detail.get('system_loss')
    # Same line as the office's statement: "System Loss  16 cu.m. × 13.27".
    loss_row = (f'<tr><td>System loss</td><td class="num">{e(loss["m3"])}</td><td class="num">{ui.money(loss["rate_cents"])}</td>'
                f'<td class="num">{ui.money(loss["amount_cents"])}</td></tr>' if loss else '')
    issued_on = long_date(bill['issued_on']) if bill['issued_on'] else '—'
    notes = statement_notes(detail, settings)
    shown_notes = [(title, text) for title, text, shown in (
        ('Monthly dues paid ahead.', dues_ahead_note(model['dues_ahead_cents']), bool(model['dues_ahead_cents'])),
        ('Note.', notes['note'], bool(notes['note'])),
        ('System loss.', subsidy_note(loss, period), bool(loss and loss['subsidy_percent'])),
        ('Penalty.', penalty_note(settings), notes['penalty']),
        ('Disconnection notice.', settings['disconnection_note'], notes['disconnection']),
        ('How to pay.', settings['payment_instructions'], True),
    ) if shown]
    note_texts = [f'{title} {text}' for title, text in shown_notes]
    note_rows = ''.join(f'<p><strong>{e(title)}</strong> {e(text)}</p>' for title, text in shown_notes)

    average = detail.get('average')
    average_text = average_note(average) if average else ''
    average_line = f'<p class="soa-average">{e(average_text)}</p>' if average else ''
    usage_label = f"{detail['usage']} m³ (average)" if average else f"{detail['usage']} m³"
    old = detail.get('old_meters', [])
    if old:
        new_usage = format_reading(Decimal(detail['present']) - Decimal(detail['previous']))
        old_rows = ''.join(f'<tr><td>{e(_old_meter_label(index, len(old)))}</td><td class="num">{e(m["previous"])}</td>'
                           f'<td class="num">{e(m["present"])}</td><td class="num">{e(m["usage"])} m³</td></tr>' for index, m in enumerate(old))
        reading_table = f"""<table class="soa-table soa-reading">
  <thead><tr><th>Meter</th><th class="num">Previous reading</th><th class="num">Present reading</th><th class="num">Consumption</th></tr></thead>
  <tbody>{old_rows}
  <tr><td>New meter</td><td class="num">{e(detail['previous'])}</td><td class="num">{e(detail['present'])}</td><td class="num">{e(new_usage)} m³</td></tr>
  <tr class="soa-sub"><td colspan="3">Total consumption</td><td class="num">{e(usage_label)}</td></tr></tbody>
</table>"""
    else:
        reading_table = f"""<table class="soa-table soa-reading">
  <thead><tr><th class="num">Previous reading</th><th class="num">Present reading</th><th class="num">Consumption</th></tr></thead>
  <tbody><tr><td class="num">{e(detail['previous'])}</td><td class="num">{e(detail['present'])}</td><td class="num">{e(usage_label)}</td></tr></tbody>
</table>"""

    lines = (len(detail['lines']) + bool(loss) + bool(detail['dues_months']) + len(detail.get('other_lines', []))
             + max(1, len(model['prior_items'])) + len(model['payments']) + 2 * model['is_draft']
             + sum(1 + len(text) // NOTE_CHARACTERS_PER_LINE for text in note_texts)
             + (1 + len(average_text) // NOTE_CHARACTERS_PER_LINE if average else 0) + (len(old) + 1 if old else 0)
             + bool(model['area_mark']))
    size = next((css for most, css in SHEET_SIZES if lines <= most), SMALLEST_SHEET)
    return f"""<section class="soa soa-copy {size}" aria-label="{e(copy_label)}">
<p class="soa-copy-label">{e(copy_label)}</p>
{draft_banner}
<header class="soa-head soa-head-bill">
  <img class="soa-logo" src="/assets/vistaverde-logo.png" alt="" width="72" height="72">
  <div class="soa-org"><p class="soa-org-name">{e(settings['association_name'])}</p><p class="soa-org-unit">{e(WATER_UNIT)}</p>{org_lines}
  <h1>Statement of Account</h1>
  <p class="soa-month">Billing for the month of {e(month_label(period))}</p></div>
</header>
<section class="soa-parties">
  <dl class="soa-meta"><div><dt>Name</dt><dd>{e(bill['name'])}</dd></div>
  <div><dt>Address</dt><dd>{e(bill['address'])}</dd></div>
  <div><dt>Meter no.</dt><dd>{e(detail.get('meter_no') or '—')}</dd></div></dl>
  <dl class="soa-meta"><div><dt>Date issued</dt><dd>{e(issued_on)}</dd></div>
  <div><dt>Due date</dt><dd>{e(long_date(bill['due_on']))}</dd></div>
  <div><dt>Period covered</dt><dd>{e(period_span(period))}</dd></div></dl>
</section>
{reading_table}
{average_line}
<p class="soa-cap">Current charges</p>
<table class="soa-table">
  <thead><tr><th>Water ({e(detail['category'])} rate)</th><th class="num">m³</th><th class="num">Rate per m³</th><th class="num">Amount</th></tr></thead>
  <tbody>{bracket_rows}
  <tr class="soa-sub"><td colspan="3">Water subtotal</td><td class="num">{ui.money(bill['water_cents'])}</td></tr>
  {loss_row}
  {dues_row}
  {other_rows}
  <tr class="soa-sub"><td colspan="3">Total current charges</td><td class="num">{ui.money(bill['total_cents'])}</td></tr></tbody>
</table>
<p class="soa-cap">Previous balance (unpaid amounts from earlier statements)</p>
<table class="soa-table">
  <tbody>{prior_rows}
  <tr class="soa-sub"><td>Total previous balance</td><td class="num">{ui.money(model['prior_cents'])}</td></tr></tbody>
</table>
{payments_table}
<p class="soa-total"><span>Total amount due</span><strong>{ui.money(model['amount_due_cents'])}</strong></p>
<section class="soa-notes">{model['area_mark']}{note_rows}</section>
</section>"""


def period_days(period):
    """(first day, last day) of the reading period a water bill covers: the 12th of the month before to the 11th."""
    return day_in(add_months(period, -1), 12), day_in(period, 11)


def period_span(period):
    """'Oct 12 – Nov 11, 2026': the reading period a water bill covers, as the office writes it on receipts and statements."""
    start, end = period_days(period)
    first = start.strftime('%b %d') if start.year == end.year else start.strftime('%b %d, %Y')
    return f"{first} – {end.strftime('%b %d, %Y')}"


def system_loss_label(loss):
    return f"System loss: {loss['m3']} m³ × {ui.money(loss['rate_cents'])}"


def subsidy_note(loss, period):
    """The office's red line on the statement, e.g. 'HOA subsidized 13.27 pesos (50%) out of ...'."""
    if not loss or not loss['subsidy_percent']:
        return ''
    paid_by_hoa = loss['full_rate_cents'] - loss['rate_cents']
    return (f"The HOA subsidized {ui.money(paid_by_hoa)} per m³ ({loss['subsidy_percent']}%) out of the total system loss "
            f"of {ui.money(loss['full_rate_cents'])} per m³ for {month_label(period)}.")


def average_note(average):
    """The line under the reading table when the meter was not read and the month is billed by average."""
    return f"Average use, meter not read: {average['m3']} m³. {average['basis']}"


def old_meter_note(detail):
    """Every meter of a month the meter was replaced in, as the office's statement adds them ("OLD METER 22 CUM, NEW METER
    25 CUM, TOTAL 47 CUM"); '' for any other month."""
    old = detail.get('old_meters', [])
    if not old:
        return ''
    new_usage = format_reading(Decimal(detail['present']) - Decimal(detail['previous']))
    parts = [f"{_old_meter_label(index, len(old)).lower()} {m['previous']} to {m['present']} ({m['usage']} m³)" for index, m in enumerate(old)]
    return (f"Meter replaced: {' plus '.join(parts)} plus new meter {detail['previous']} to {detail['present']} ({new_usage} m³) "
            f"= {detail['usage']} m³.")


def _old_meter_label(index, count):
    """'Old meter', or 'Old meter 1', 'Old meter 2' when more than one came off in the month."""
    return 'Old meter' if count == 1 else f'Old meter {index + 1}'


def dues_ahead_note(cents):
    """Dues paid for later months are kept for those months' statements, so they are not taken off this total."""
    return f'{ui.money(cents)} is kept for the dues of the next months and is not taken off this statement.'


def other_line_label(line):
    return f"{line['label']} – {line['memo']}" if line.get('memo') else line['label']


def render_docx(model, settings):
    """Fill the office's Word template; returns bytes, or None when the template is missing."""
    if not DOCX_TEMPLATE.is_file():
        return None
    with zipfile.ZipFile(DOCX_TEMPLATE) as template:
        parts = {info: template.read(info.filename) for info in template.infolist()}
    bill, detail = model['bill'], model['detail']
    notes = statement_notes(detail, settings)
    charges = [(line['label'], _line_basis(line), ui.money(line['amount_cents'])) for line in detail['lines']]
    loss = detail.get('system_loss')
    if loss:
        charges.append(('System loss', f"{loss['m3']} m³ × {ui.money(loss['rate_cents'])}", ui.money(loss['amount_cents'])))
    if detail['dues_months']:
        charges.append(('Monthly dues', f"{detail['dues_months']} month(s)", ui.money(bill['dues_cents'])))
    charges += [(other_line_label(line), '', ui.money(line['amount_cents'])) for line in detail.get('other_lines', [])]
    values = {
        'association_name': settings['association_name'],
        'water_unit': WATER_UNIT,
        'billing_month': month_label(bill['period']).upper(),
        'association_address': settings['association_address'],
        'association_contact': settings['association_contact'],
        'account_name': f"{bill['name']} (account {bill['account_no']})",
        'statement_number': '(given when issued)' if model['is_draft'] else bill['statement_no'],
        'property_address': bill['address'],
        'billing_period': f"{month_label(bill['period'])} ({period_covered(bill['period'])})",
        'area_phase': bill['phase_name'],
        'due_date': long_date(bill['due_on']),
        'meter_service': f"Water, meter {detail.get('meter_no') or '—'}",
        'previous_reading': detail['previous'],
        'current_reading': detail['present'],
        'usage_and_unit': (f"{detail['usage']} m³ (average: {detail['average']['basis']})"
                           if detail.get('average') else f"{detail['usage']} m³"),
        'previous_balance': ui.money(model['prior_cents']),
        'payments_and_credits': ui.money(sum(p['amount_cents'] for p in model['payments'])) + ' (already deducted)',
        'current_charges': ui.money(bill['total_cents']),
        'total_amount_due': ui.money(model['amount_due_cents']),
        'payment_instructions': settings['payment_instructions'],
        'billing_notes': '\n'.join(text for text, shown in (
            (old_meter_note(detail), True),
            (f"Monthly dues paid ahead: {dues_ahead_note(model['dues_ahead_cents'])}", bool(model['dues_ahead_cents'])),
            (notes['note'], True), (penalty_note(settings), notes['penalty']),
            (settings['disconnection_note'], notes['disconnection'])) if shown and text),
    }
    output = BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as target:
        for info, data in parts.items():
            if info.filename == 'word/document.xml':
                data = _fill_document(data.decode('utf-8'), values, charges, model['is_draft']).encode('utf-8')
            target.writestr(info, data)
    return output.getvalue()


def _line_basis(line):
    if line['rate_cents'] is None:
        return 'Minimum charge'
    return f"{line['qty']} m³ × {ui.money(line['rate_cents'])}"


def _fill_document(xml, values, charges, is_draft):
    anchor = xml.index('{charge_description}')
    start = [m.start() for m in _TABLE_ROW_START.finditer(xml, 0, anchor)][-1]
    end = xml.index('</w:tr>', anchor) + len('</w:tr>')
    row = xml[start:end]
    rows = ''.join(row.replace('{charge_description}', _docx_text(a)).replace('{charge_basis}', _docx_text(b))
                   .replace('{charge_amount}', _docx_text(c)) for a, b, c in charges)
    xml = xml[:start] + rows + xml[end:]
    xml = xml.replace('DRAFT FOR VALIDATION', 'DRAFT – NOT YET ISSUED' if is_draft else '')
    for name, value in values.items():
        xml = xml.replace('{' + name + '}', _docx_text(value))
    return xml


def _docx_text(value):
    """Escape for <w:t>; newlines become Word line breaks inside the same run."""
    lines = [xml_escape(str(part)) for part in str(value).split('\n')]
    return '</w:t><w:br/><w:t xml:space="preserve">'.join(lines)


def money_decimal(cents):
    """Centavos as a Decimal peso amount (exports keep numbers numeric for Excel)."""
    return Decimal(cents) / 100
