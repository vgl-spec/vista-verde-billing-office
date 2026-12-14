"""Receipts: which paper the cashier gave for a payment, and printing it.

The office's papers (decided 2026-11-24, changed at the setup visit of 2026-11-30):
  OR  Official Receipt         the pre-printed Water Management "RECEIPT" booklet. Always used for water bills. The
                               system prints ONLY the details onto the sheet fed into the printer, with the office's
                               own words (the office used to type them into a blank Word page).
  SI  Service Invoice          the HOA's handwritten booklet for monthly dues and miscellaneous fees: the cashier types
                               its number, nothing is printed.
  AR  Acknowledgement Receipt  for dues and fees, printed like the OR: only the details, with the water receipt's
                               layout (Jorell, 2026-12-04; it was our own A4 page until then). Its own number series and
                               its own printing adjustment, since its pad sits a little differently in the printer.

OR positions are in mm from the top-left of a Letter page, measured from the office's own Word pages (2026-11-30),
which print right on the office's Epson LX-310: that driver knows only Letter, whatever the size of the sheet fed into
it. Printers feed paper slightly differently, so each form has a calibration (paper size, shift, stretch) an
administrator adjusts from a test print (Admin > Receipt printing). The on-screen preview draws the form's own lines in
gray; they never print except on the test page.
"""
import dataclasses
import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from . import ledger, statements, ui
from .money import pesos_in_words

METHOD_LABELS = {'cash': 'Cash', 'check': 'Check', 'gcash': 'GCash', 'bank': 'Bank transfer', 'other': 'Other'}
RECEIPT_TYPES = {'OR': 'Official Receipt', 'AR': 'Acknowledgement Receipt', 'SI': 'Service Invoice'}
PRINTABLE_TYPES = ('OR', 'AR')
# What a payment line paid for, in the words printed on the receipt.
PURPOSE_WORDS = {'bill': 'water bill', 'dues': 'monthly dues', 'misc': 'miscellaneous fees', '': 'account balance'}
# The booklet's own words for a charge, short enough for its narrow particulars column.
SHORT_KIND = {'water': 'Water Bill', 'system_loss': 'Sys Loss', 'penalty': 'Penalty', 'dues': 'Monthly Dues'}


_FEE_ORDER = {kind: index for index, kind in enumerate(ledger.MISC_KINDS)}
_WATER_WORDS = re.compile(r'bill|water', re.I)
LONG_LINE, LONGEST_LINE = 44, 60   # characters that still fit the receipt's lines at the normal and the smaller size
MAX_MONTHS_SPELLED = 3         # more months than this do not fit the receipt's line: written as first to last
# How a payment that is not cash is named on the receipt; cash (and the old "other") prints no note.
METHOD_NOTE_WORDS = {'check': 'CHECK', 'gcash': 'GCASH', 'bank': 'BANK TRANSFER'}


@dataclass(frozen=True)
class Box:
    """Where one detail is printed, in mm from the top-left corner of the receipt paper.

    `indent` and `line` make a wrapping block whose first line starts further right (after a printed label such
    as "the sum of Pesos") and whose next lines fall on the form's next ruled line.
    """
    left: float
    top: float
    width: float
    indent: float = 0
    line: float = 0
    align: str = 'left'


@dataclass(frozen=True)
class Form:
    name: str
    paper: tuple                 # (width, height) in mm
    rows: tuple                  # ((key, printed label or '', top), ...) of the particulars box
    row_height: float
    label_column: tuple          # (left, width) of the particulars column
    amount_column: tuple         # (left, width) of the amount column
    fields: dict                 # detail key -> Box
    sheet_height: float          # mm of the page the paper itself covers; below it the page stays blank
    guides: tuple                # gray preview of the form: ('text', x, y, words) | ('line', x, y, w) | ('rect', x, y, w, h)


# (key, printed label, top) of the particulars box; `top` is where the row's amount is typed.
_OR_ROWS = (('connection', 'Connection Fee', 30.5), ('deposit', 'Refundable Deposit', 37.4), ('water', 'Water Bill', 44.2),
            ('previous', 'Previous Bill', 51.0), ('old', 'Old Accounts', 57.4), ('penalty', 'Penalty', 64.7),
            ('extra', '', 71.6), ('total', 'TOTAL', 78.4))
# Which printed row each part of a payment lands on. System loss has no printed row: the office writes it on the blank
# one, under Penalty, as "LOSSES:".
_PART_ROWS = {'current': 'water', 'previous': 'previous', 'old': 'old', 'penalty': 'penalty'}
LOSSES_LABEL = 'LOSSES:'
ADVANCE_LABEL = 'ADVANCE:'
FEES_LABEL = 'Misc Fees'

FORMS = {
    'OR': Form(
        name='Water Management receipt (OR)', paper=(215.9, 279.4), rows=_OR_ROWS, row_height=6.8, sheet_height=110,
        label_column=(6.4, 19), amount_column=(19.8, 23),
        fields={
            'date': Box(145.5, 44.8, 30), 'name': Box(81, 54.2, 110), 'address': Box(81, 60.5, 110),
            'words': Box(81, 67.6, 112), 'figure': Box(137, 74.4, 25, align='right'), 'paid_for': Box(80.5, 80.9, 115),
            'signature': Box(146, 90, 42),
            # The blank under "as payment for", left of the signature: how a check, GCash or transfer came in (office,
            # 2026-12-05), as the office writes it on the margin of a cash receipt. Two lines at most.
            'method': Box(55, 88.5, 86, line=4),
        },
        guides=(('rect', 4.6, 20.0, 40.0, 82.0), ('text', 6, 22.0, 'IN PAYMENT OF:'), ('text', 120, 33.0, 'RECEIPT   No. (pre-printed)'),
                ('text', 134, 45.4, 'Date:'), ('line', 144, 49.6, 34), ('text', 55, 55.0, 'Received from'), ('line', 79, 59.2, 112),
                ('line', 55, 65.4, 136), ('text', 55, 68.4, 'the sum of Pesos'), ('line', 79, 72.4, 114), ('text', 133, 75.4, '(₱'),
                ('text', 164, 75.4, ') only'), ('line', 137, 79.2, 26), ('text', 55, 81.8, 'as payment for'), ('line', 79, 85.8, 114),
                ('line', 146, 103.0, 42), ('text', 150, 104.0, 'Authorized Signature')),
    ),
}
FORMS['AR'] = dataclasses.replace(FORMS['OR'], name='Acknowledgement Receipt (AR), dues and fees')

# How much narrower or wider than the page the print window may lay it out before the receipt counts as printed with
# the wrong settings. The office's LX-310 (Windows' "Epson ESC/P 9pin V4 Class Driver", EP0SXG09.GPD) cannot print
# the outer 84/720 in of each side of a Letter sheet, 5.9 mm in all: Margins Default or Minimum, or Scale "Fit to
# printable area", lay the page out about 6 mm narrower or wider and the details land about 3 mm off, which the office
# printed with for weeks. 3 mm refused those too (office video, 2026-12-11); 1" margins, landscape or a custom scale of
# 95% or less are still refused.
WRONG_SETTINGS_SLACK_MM = 8
WRONG_SETTINGS_WORDS = ('WRONG PRINT SETTINGS: the receipt details were not printed. Press Cancel. In the print window '
                        'open More settings and choose Margins: None, Layout: Portrait, Paper size: Letter, '
                        'Scale: Actual size (or Default). Then print again. To try your own settings anyway, press '
                        'Cancel and choose "Print without the settings check" above the receipt.')

# What the layout editor (Admin > Receipt printing) lets an administrator move and resize one by one: every detail of
# Form.fields, and the particulars box (all its labels and amounts) as one piece. Each saved entry is
# {'x': mm right, 'y': mm down, 'size': % of the normal type}, on top of the measured position; nothing saved = measured.
DETAIL_LABELS = {'date': 'Date', 'name': 'Name', 'address': 'Address (phase)', 'words': 'Amount in words',
                 'figure': 'Amount in figures', 'paid_for': 'As payment for', 'method': 'Check, GCash or transfer note',
                 'signature': 'Signature', 'particulars': 'Amounts box (particulars)'}
DETAIL_MOVE_LIMIT_MM = 40
DETAIL_SIZE_RANGE = (60, 160)

CALIBRATION_FIELDS = (  # key, label, low, high
    ('width', 'Page width (mm)', 50, 330), ('height', 'Page height (mm)', 50, 330),
    ('offset_x', 'Move everything right (mm, negative = left)', -30, 30),
    ('offset_y', 'Move everything down (mm, negative = up)', -30, 30),
    ('scale_x', 'Stretch across (%)', 80, 120), ('scale_y', 'Stretch down (%)', 80, 120),
)


def receipt_label(payment):
    """'OR 01234': the paper and its number, as staff say it."""
    return f"{payment['receipt_type']} {payment['receipt_no']}"


# --- the payment's details ----------------------------------------------------------------------------------

def load_receipt(c, payment_id):
    """Everything a receipt shows, or None. A reprint matches the first print: only ledger lines up to this payment count."""
    payment = c.one("SELECT p.*, COALESCE(NULLIF(p.payer_name, ''), a.name) AS name, a.address, a.account_no, a.is_hidden, "
                    'ph.code AS phase, u.display_name AS cashier, '
                    '(SELECT COUNT(*) FROM signatures s WHERE s.user_id = p.created_by) AS has_signature '
                    'FROM payments p JOIN accounts a ON a.id = p.account_id JOIN phases ph ON ph.id = a.phase_id '
                    'LEFT JOIN users u ON u.id = p.created_by WHERE p.id = ?', (payment_id,))
    if payment is None:
        return None
    entries = c.all(f'SELECT {statements.LEDGER_COLUMNS} FROM ledger_entries WHERE account_id = ? ORDER BY created_at, id',
                    (payment['account_id'],))
    own = [e for e in entries if e['payment_id'] == payment['id'] and e['kind'] != 'reversal']
    before = [e for e in entries if e['created_at'] < payment['created_at'] and e['payment_id'] != payment['id']]
    # Lines saved by one press share their time, so the fees of one receipt are put in the cashier's order of kinds.
    lines = sorted((e for e in own if e['kind'] == 'payment'), key=lambda e: _FEE_ORDER.get(e['part'], 0) if e['applies_to'] == 'misc' else 0)
    # Charges this payment created itself (dues paid ahead, a miscellaneous fee) are open until its own lines pay them.
    open_charges = ledger.fifo_open_charges(before + [e for e in own if e['kind'] != 'payment']).open_charges
    open_after = ledger.fifo_open_charges(before + own).open_charges
    charges_by_id = {e['id']: e for e in entries}
    allocations = []
    for line in lines:
        if line['pays_id'] in charges_by_id:
            charge = charges_by_id[line['pays_id']]
            allocations.append(Allocation(as_open_charge(charge, -line['amount_cents']), -line['amount_cents'], line['part']))
        elif ledger.is_kept_for_month(line):
            allocations.append(Allocation(kept_charge(line), -line['amount_cents'], line['part']))
        elif line['part'] not in ('', ledger.STATEMENT):  # credit for the next bill, under the box it was typed in
            allocations.append(Allocation(None, -line['amount_cents'], line['part']))
        else:  # recorded before 2026-12, without naming its charges
            mine = [ch for ch in open_charges if _line_may_pay(line, ch)]
            allocations += allocations_by_month(spread(mine, -line['amount_cents']))
    paid_for = list(dict.fromkeys(_paid_for_words(line, allocations) for line in lines))
    # The receipt's "Balance" is what is still owed for what this payment was for (water, dues ...), so it agrees
    # with "full / partial payment". Other kinds of charges have their own receipts.
    purposes = {line['applies_to'] for line in lines}
    still_owed = sum(ch.open_cents for ch in open_after if '' in purposes or ch.purpose in purposes)
    particulars = defaultdict(int)  # one line per charge, though a balance of several months is paid by several lines
    for allocation in allocations:
        particulars[_charge_label(allocation.charge)] += allocation.cents
    return {'payment': payment, 'allocations': allocations, 'particulars': list(particulars.items()),
            'paid_for': '; '.join(paid_for).replace('; Miscellaneous: ', '; '), 'is_full': still_owed == 0, 'still_owed_cents': still_owed,
            'is_water': purposes == {'bill'},
            'balance_after_cents': sum(e['amount_cents'] for e in before + own)}


@dataclass(frozen=True)
class Allocation:
    """Money on a receipt: the charge it paid (None = credit for later) and the office's column it belongs to."""
    charge: object
    cents: int
    part: str


def as_open_charge(entry, cents):
    return ledger.OpenCharge(entry['id'], entry['kind'], ledger.charge_period(entry), entry['posted_on'], entry['memo'],
                             entry['amount_cents'], cents, ledger.charge_purpose(entry))


def kept_charge(line):
    """The charge a payment line is kept for, as the receipt names it: that month's bill, not issued when it was paid."""
    kind = 'system_loss' if line['part'] == 'system_loss' else 'water'
    return ledger.OpenCharge(line['id'], kind, line['period'], line['posted_on'], '', -line['amount_cents'], -line['amount_cents'])


def _line_may_pay(line, charge):
    if not line['applies_to']:
        return True
    return charge.purpose == line['applies_to'] or (line['part'] == ledger.STATEMENT and charge.kind == 'dues')


def allocations_by_month(shares):
    """Give [(open charge or None, centavos)] its columns; the newest water month among them counts as current."""
    periods = [ch.period for ch, _ in shares if ch and ch.kind in ('water', 'system_loss')]
    current = max(periods, default=ledger.month_after(max((ch.period for ch, _ in shares if ch), default='0001-01')))
    return [Allocation(ch, cents, ledger.ADVANCE if ch is None else ledger.water_part(ch, current) if ch.purpose == 'bill' else '')
            for ch, cents in shares]


def spread(open_charges, amount_cents):
    """[(open charge, share)] in FIFO order; a remainder is an advance credit, shown as (None, cents)."""
    applied, remaining = [], amount_cents
    for charge in open_charges:
        if remaining <= 0:
            break
        share = min(remaining, charge.open_cents)
        applied.append((charge, share))
        remaining -= share
    if remaining > 0:
        applied.append((None, remaining))
    return applied


def allocate(open_charges, amount_cents):
    """Spread a payment over open charges in FIFO order, labelled for the screen."""
    return [(_charge_label(charge), cents) for charge, cents in spread(open_charges, amount_cents)]


def _charge_label(charge):
    if charge is None:
        return 'Advance payment (credit for future bills)'
    return statements.describe_open_charge(charge)


def short_label(charge):
    """'Water Bill Nov 2026', 'Old Accounts', 'Basketball court Nov 20': a particulars line as the office writes it."""
    if charge is None:
        return 'Advance payment'
    if charge.kind in SHORT_KIND and charge.period:
        return f'{SHORT_KIND[charge.kind]} {statements.charge_month(charge)}'
    if charge.kind == 'opening':
        return 'Old Accounts'  # the unpaid balance carried over from the Excel statements
    memo = statements.EXCEL_TRACE.sub('', charge.memo or '').removeprefix('Miscellaneous:').strip()
    return memo or statements.KIND_LABELS.get(charge.kind, charge.kind)


def _paid_for_words(line, allocations):
    purpose = line['applies_to']
    if purpose in ('dues', 'misc'):
        return line['memo'].split(' · ', 1)[-1]
    if purpose == 'bill':
        periods = water_months(allocations)
        return f"Water bill {', '.join(statements.period_span(p) for p in periods)}" if periods else 'Water bill, old balance'
    return PURPOSE_WORDS[purpose].capitalize()


def water_months(allocations):
    """The water months a receipt pays, oldest first (a system loss or an old fee alone names no water month)."""
    return sorted({a.charge.period for a in allocations if a.charge and a.part in ('current', 'previous', 'old')
                   and (a.charge.kind == 'water' or (a.charge.kind == 'opening' and _WATER_WORDS.search(a.charge.memo or '')))})


# --- what lands in the particulars box ----------------------------------------------------------------------

def several_fees(allocations):
    """The fees of a receipt that paid more than one kind, [] for any other receipt."""
    fees = [a for a in allocations if a.charge is not None and a.charge.purpose == 'misc']
    return fees if len(fees) > 1 else []


def fee_words(fees):
    """'STICKER 300.00, RENTALS, FUNCTION HALL 800.00': the "as payment for" line of a receipt for several fees. The line is
    cut off past LONGEST_LINE, so the details go first, then the amounts, and what still does not fit is counted."""
    if not fees:
        return ''
    kinds = [ledger.MISC_KINDS.get(fee.part, 'Others') for fee in fees]
    for words in ([f'{short_label(fee.charge)} {_figure(fee.cents)}' for fee in fees],
                  [f'{kind} {_figure(fee.cents)}' for kind, fee in zip(kinds, fees)], kinds):
        line = ', '.join(words)
        if len(line) <= LONGEST_LINE:
            return line.upper()
    shown = kinds
    while len(line) > LONGEST_LINE:
        shown = shown[:-1]
        line = f"{', '.join(shown)} AND {len(kinds) - len(shown)} MORE"
    return line.upper()


def particular_rows(allocations):
    """[(row key, label to print or '', cents)] for the Official Receipt's particulars box, plus the total row."""
    fixed, extras = defaultdict(int), defaultdict(int)
    dues_months = {a.charge.period for a in allocations if a.charge is not None and a.charge.kind == 'dues'}
    has_several_fees = bool(several_fees(allocations))
    for allocation in allocations:
        charge = allocation.charge
        is_water = charge is None or (charge.kind != 'dues' and charge.purpose == 'bill')
        if is_water and allocation.part in _PART_ROWS:
            fixed[_PART_ROWS[allocation.part]] += allocation.cents
        elif allocation.part == 'system_loss':
            extras[LOSSES_LABEL] += allocation.cents
        elif charge is None:
            extras[ADVANCE_LABEL] += allocation.cents
        elif charge.kind == 'dues' and len(dues_months) > 1:
            # A year of dues does not fit the one blank row month by month; the months are on the "as payment for" line.
            extras[SHORT_KIND['dues']] += allocation.cents
        elif has_several_fees:   # each fee is named on the "as payment for" line too
            extras[FEES_LABEL] += allocation.cents
        else:
            extras[short_label(charge)] += allocation.cents
    rows = [(key, '', fixed[key]) for key, _, _ in _OR_ROWS if fixed.get(key)]
    if extras:  # one blank row on the form: several extras share it
        rows.append(('extra', ' + '.join(extras), sum(extras.values())))
    return rows + [('total', '', sum(a.cents for a in allocations))]


def office_period_words(allocations):
    """The months on the receipt's "as payment for" line, as the office types them: 'OCTOBER 12 - NOVEMBER 11, 2026' for
    one month, 'SEP 12 - OCT 11/ OCT 12 - NOV 11, 2026' for a few, and first to last for many."""
    months = water_months(allocations)
    if not months:
        return ''
    if len(months) == 1:
        start, end = statements.period_days(months[0])
        return f'{start:%B} {start.day} - {end:%B} {end.day}, {end.year}'.upper()
    days = [statements.period_days(month) for month in months]
    if len(days) > MAX_MONTHS_SPELLED:
        return f'{days[0][0]:%b} {days[0][0].day}, {days[0][0].year} - {days[-1][1]:%b} {days[-1][1].day}, {days[-1][1].year}'.upper()
    spans = [f'{start:%b} {start.day} - {end:%b} {end.day}' for start, end in days]
    # The year is written once, at the end, unless the months are of different years.
    years = [end.year for _, end in days]
    words = [span + (f', {year}' if index == len(spans) - 1 or year != years[index + 1] else '')
             for index, (span, year) in enumerate(zip(spans, years))]
    return '/ '.join(words).upper()


# --- printing ---------------------------------------------------------------------------------------------

def calibration(c, form_key):
    """The form's calibration: stored values over the measured defaults. Until the AR has its own, it prints where the
    office set the OR, which already fits the office's printer."""
    form = FORMS[form_key]
    stored = c.scalar('SELECT value FROM settings WHERE key = ?', (f'receipt_form_{form_key}',))
    if stored is None and form_key != 'OR':
        stored = c.scalar("SELECT value FROM settings WHERE key = 'receipt_form_OR'")
    values = measured_calibration(form_key)
    values.update(json.loads(stored) if stored else {})
    if lies_on_its_side(values):  # saved by an older version, or typed the wrong way round
        values['width'], values['height'] = form.paper
    return values


def measured_calibration(form_key):
    """The positions measured from the office's own receipt pages, which the office printed with until the editor:
    what "Put back the measured positions" returns to."""
    form = FORMS[form_key]
    return {'width': form.paper[0], 'height': form.paper[1], 'offset_x': 0, 'offset_y': 0, 'scale_x': 100,
            'scale_y': 100, 'fields': {}}


def detail_adjustment(values, key):
    """(mm right, mm down, size %) the editor saved for one detail; (0, 0, 100) when it was never moved."""
    saved = values.get('fields', {}).get(key, {})
    return saved.get('x', 0), saved.get('y', 0), saved.get('size', 100)


def lies_on_its_side(values):
    """A page wider than it is tall: the browser prints it as landscape, and a printer that knows only upright paper (the
    office's LX-310) then types everything sideways across the receipt. That happened at the visit of 2026-11-30."""
    return values['width'] > values['height']


def layout_version(values):
    """Short hash of a calibration, so a browser never prints with yesterday's cached positions."""
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:12]


def layout_css(form_key, values):
    """The positions of every detail (and gray guide) of one form, generated from FORMS and the calibration.

    Served as a stylesheet because the security policy allows no inline styles.
    """
    form = FORMS[form_key]
    width, height = f"{values['width']:g}", f"{values['height']:g}"
    # Only the part the receipt paper covers is drawn (where the calibration moved it, when printing). Drawn as tall as
    # the page, anything a browser adds below it, an extension's for one, was printed on a second, empty sheet.
    covered = form.sheet_height * values['scale_y'] / 100 + max(values['offset_y'], 0)
    out = [f'@page {{ size: {width}mm {height}mm; margin: 0; }}',
           f'.rp-page {{ width: {width}mm; height: {min(values["height"], covered):g}mm; }}',
           f'@media screen {{ .rp-page {{ height: {min(values["height"], form.sheet_height):g}mm; }} }}',
           f".rp-content {{ transform: translate({values['offset_x']:g}mm, {values['offset_y']:g}mm) "
           f"scale({values['scale_x'] / 100:g}, {values['scale_y'] / 100:g}); }}",
           # The print window's own margins and layout win over this page's. Custom 1" side margins (left by another
           # print job, 2026-12-11) shrank every receipt to 77% toward the top left; Landscape lays the page out
           # sideways. A Scale below 100% (custom, or "Fit to printable area") lays the page out WIDER than it asked
           # for and shrinks it onto the paper (OR 17404, same afternoon, after the margins check was in): the page is
           # then narrower, wider, or on its side, and the instructions are printed instead of details that would land
           # off the lines of a real receipt. Only on a page marked `rp-checked`: the person can turn the check off for
           # one print and try their own settings (office, same afternoon: the warning left them nothing to try).
           f'@media print and (max-width: {values["width"] - WRONG_SETTINGS_SLACK_MM:g}mm), '
           f'print and (min-width: {values["width"] + WRONG_SETTINGS_SLACK_MM:g}mm), print and (orientation: landscape) '
           '{ .rp-checked .rp-page { display: none; } .rp-checked .rp-wrong { display: block; } }']
    for key, box in form.fields.items():
        dx, dy, size = detail_adjustment(values, key)
        rule = f'left: {box.left + dx:.1f}mm; top: {box.top + dy:.1f}mm; width: {box.width}mm; text-align: {box.align};'
        if box.line:
            rule += f' text-indent: {box.indent}mm; line-height: {box.line}mm; white-space: normal;'
        out.append(f'.rp-{key} {{ {rule}{_size_rule(size)} }}')
    label_left, label_width = form.label_column
    amount_left, amount_width = form.amount_column
    dx, dy, size = detail_adjustment(values, 'particulars')
    for key, _, top in form.rows:
        # Labels fill the row's height and wrap to a second, smaller line instead of being cut off.
        out.append(f'.rp-row-{key} {{ left: {label_left + dx:.1f}mm; top: {top - 0.8 + dy:.1f}mm; width: {label_width}mm; '
                   f'height: {form.row_height - 0.8:.1f}mm;{_size_rule(size)} }}')
        out.append(f'.rp-amt-{key} {{ left: {amount_left + dx:.1f}mm; top: {top + dy:.1f}mm; width: {amount_width}mm; '
                   f'text-align: right;{_size_rule(size)} }}')
    for index, guide in enumerate(form.guides):
        kind, x, y, *rest = guide
        if kind == 'text':
            out.append(f'.rp-g{index} {{ left: {x}mm; top: {y}mm; }}')
        elif kind == 'line':
            out.append(f'.rp-g{index} {{ left: {x}mm; top: {y}mm; width: {rest[0]}mm; }}')
        else:
            out.append(f'.rp-g{index} {{ left: {x}mm; top: {y}mm; width: {rest[0]}mm; height: {rest[1]}mm; }}')
    for key, label, top in form.rows:  # the printed row labels and row rules, for the preview
        out.append(f'.rp-gl-{key} {{ left: {label_left - 0.6:.1f}mm; top: {top + 0.6:.1f}mm; }}')
        out.append(f'.rp-gr-{key} {{ left: {label_left - 1.8:.1f}mm; top: {top - 1.6:.1f}mm; width: {amount_left + amount_width - label_left + 3.6:.1f}mm; }}')
    return '\n'.join(out) + '\n'


def _size_rule(size):
    """The type size the editor chose, as a factor app.css multiplies every receipt type size by."""
    return '' if size == 100 else f' --rp-size: {size / 100:g};'


def render_official(model, *, form_key='OR', signature_url='', signature_spot=False):
    """The details of one payment placed for a pre-printed receipt (OR or AR). Gray guides are for the screen only.

    Every detail carries `data-detail` (its key in DETAIL_LABELS) for the layout editor; `signature_spot` draws where
    the signature goes when there is no picture of one (the editor's sample).
    """
    e = ui.esc
    payment = model['payment']
    form = FORMS[form_key]
    amount = payment['amount_cents']
    details = {
        # Every detail is worded as the office types it on this receipt: short date, the phase instead of the address.
        'date': date.fromisoformat(payment['paid_on']).strftime('%m-%d-%y'),
        'name': payment['name'].upper(),
        'address': '' if payment['is_hidden'] else f"PHASE {payment['phase']}".upper(),
        'words': pesos_in_words(amount).upper() + ' ONLY.',
        'figure': _figure(amount),
        'paid_for': (office_period_words(model['allocations']) or fee_words(several_fees(model['allocations']))
                     or ('' if model['is_water'] else model['paid_for'].upper())),
    }
    texts = ''.join(f'<span class="rp-f rp-{key}{_squeeze(value)}" data-detail="{key}">{e(value)}</span>'
                    for key, value in details.items() if value)
    note = method_note(payment)
    if note:  # its own small type (app.css), so it never takes the squeeze sizes of the lines above
        texts += f'<span class="rp-f rp-method" data-detail="method">{e(note)}</span>'
    if signature_url:
        texts += f'<img class="rp-f rp-signature rp-sign-img" src="{e(signature_url)}" alt="Signature" data-detail="signature">'
    elif signature_spot:
        texts += '<span class="rp-f rp-signature rp-sign-spot" data-detail="signature">Signature</span>'
    for key, label, cents in particular_rows(model['allocations']):
        if label:
            texts += f'<span class="rp-f rp-label rp-row-{key}" data-detail="particulars">{e(label)}</span>'
        texts += f'<span class="rp-f rp-amt-{key}" data-detail="particulars">{e(_figure(cents))}</span>'
    guides = ''.join(_guide(index, guide) for index, guide in enumerate(form.guides))
    guides += ''.join(f'<span class="rp-g rp-gr rp-gr-{key}"></span>' + (f'<span class="rp-g rp-gl-{key}">{e(label)}</span>' if label else '')
                      for key, label, _ in form.rows)
    voided = '<p class="rp-void no-print">VOIDED: do not hand this receipt over.</p>' if payment['status'] == 'voided' else ''
    return ui.raw(f'{voided}<div class="rp-sheet"><p class="rp-wrong">{e(WRONG_SETTINGS_WORDS)}</p>'
                  f'<div class="rp-page" aria-label="{e(form.name)}">'
                  f'<div class="rp-content">{guides}{texts}</div></div></div>')


def method_note(payment):
    """'CHECK NO. 000123, BDO, ACCT. 0012-3456-78, DATED 12-20-26': how a payment that is not cash came in, as printed
    on its receipt. The number comes first, so a long bank name is what the two lines cut off. A check saved before the
    details were asked for (or brought from an Excel receipt) still says CHECK."""
    words = METHOD_NOTE_WORDS.get(payment['method'])
    if words is None:
        return ''
    number = 'NO.' if payment['method'] == 'check' else 'REF. NO.'
    # One check can pay several receipts: say what the whole check was for, so the receipt is not read as a short check.
    check_cents = payment.get('check_amount_cents') or 0
    reference = f"{number} {payment['reference_no']}" if payment['reference_no'] else ''
    if check_cents > payment.get('amount_cents', 0):
        reference = f"{reference} (P{_figure(check_cents)})".strip()
    parts = [reference, payment['bank'],
             f"ACCT. {payment['bank_account_no']}" if payment['bank_account_no'] else '',
             f"DATED {date.fromisoformat(payment['check_date']):%m-%d-%y}" if payment['check_date'] else '']
    details = ', '.join(part for part in parts if part)
    return f'{words} {details}'.upper() if details else words


def _squeeze(text):
    """Long text prints smaller, so the end of a long amount in words or a list of months is never cut off."""
    return ' rp-longest' if len(text) > LONGEST_LINE else ' rp-long' if len(text) > LONG_LINE else ''


def _guide(index, guide):
    kind = guide[0]
    if kind == 'text':
        return f'<span class="rp-g rp-g{index}">{ui.esc(guide[3])}</span>'
    return f'<span class="rp-g rp-g{"line" if kind == "line" else "rect"} rp-g{index}"></span>'


def sample_model():
    """Invented details for the calibration test print: long enough to fill every blank."""
    payment = {'receipt_type': 'OR', 'receipt_no': 'TEST', 'name': 'Sample, Juan D.', 'address': 'Lot 1 Block 2 Sample Street',
               'phase': '1D', 'is_hidden': 0, 'paid_on': '2026-11-24', 'amount_cents': 123456, 'status': 'posted',
               'created_by': None, 'has_signature': 0, 'method': 'check', 'bank': 'Sample Savings Bank',
               'bank_account_no': '0012-3456-7890', 'reference_no': '0001234567', 'check_date': '2026-11-30', 'remarks': ''}
    water = ledger.OpenCharge('w', 'water', '2026-11', '2026-11-22', '', 81072, 81072)
    loss = ledger.OpenCharge('l', 'system_loss', '2026-11', '2026-11-22', 'System loss', 21232, 21232)
    old = ledger.OpenCharge('o', 'opening', '2026-10', '2026-10-01', 'PREV. BILL', 11152, 11152)
    older = ledger.OpenCharge('r', 'opening', '2026-09', '2026-10-01', 'PREV. BILL', 5000, 5000)
    late = ledger.OpenCharge('p', 'penalty', '2026-10', '2026-10-28', '', 5000, 5000)
    allocations = [Allocation(water, 81072, 'current'), Allocation(old, 11152, 'previous'), Allocation(older, 5000, 'old'),
                   Allocation(late, 5000, 'penalty'), Allocation(loss, 21232, 'system_loss')]
    return {'payment': payment, 'allocations': allocations, 'paid_for': f"Water bill {statements.period_span('2026-11')}",
            'is_full': True, 'still_owed_cents': 0, 'balance_after_cents': 0, 'is_water': True}


def _figure(cents):
    """Amounts as typed on the office's receipts: figures only, the ₱ is printed on the form."""
    whole, fraction = divmod(cents, 100)
    return f'{whole:,}.{fraction:02d}'
