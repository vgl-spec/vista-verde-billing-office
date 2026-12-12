"""The office's two yearly sheets, "Total consumption per phase" and "Total amount to collect by phase": reading them from
the office's workbook, keeping their figures, and holding them against what the system works out.

The system's own figure always wins: the workbook fills only what the system does not hold (the months before it was
used), and a figure both have that differs is a clash, shown to the office and never "corrected" here (office,
2026-12-12). Nothing read from these sheets bills anybody: the figures live in settings 'office_sheet:YYYY-MM', apart
from the Maynilad figures the bills use ('bulk_water:YYYY-MM').
"""
import io
import json
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from . import UserError, audit, billing

KEY_PREFIX = 'office_sheet:'
# The office's own column order, so the page and the printout lie beside the paper column for column. A phase not named
# here follows, in code order.
PHASE_ORDER = ('1A', '1B', '1C', '3', '1D', '1G', '1E', '2', '1F')
MEASURES = ('m3', 'cents')
METERS = tuple(key for key, _ in billing.MOTHER_METERS)
EXCEL = 'Excel'
TYPED = 'Maynilad bill form'

_TITLES = {'m3': re.compile(r'TOTAL\s+CONSUMPTION\s+PER\s+PHASE\s+(20\d\d)'),
           'cents': re.compile(r'TOTAL\s+AMOUNT\s+TO\s+COLLECT\s+BY\s+PHASE\s+(20\d\d)')}
_PHASE_HEAD = re.compile(r'^(?:PH\s*)?(\d[A-Z]?)\b')     # "PH 1A (193)", "1F (31)", "PH 3"
_MONTH_STARTS = ('JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC')
_HEADER_ROWS = 20        # title and headings sit in the first rows of a sheet
_ROWS_SCANNED = 60
_COLUMNS_SCANNED = 26


# --- reading the workbook --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class OfficeMonth:
    """One row of one sheet. figures: {phase code, 'hoa', 'bulk', 'loss' or a mother meter: Decimal m³ or centavos}."""
    period: str
    measure: str
    figures: dict
    sheet: str
    row: int


def read_workbook(data, known):
    """(months, notes) of the yearly sheets in an .xlsx. `known` is {period: stored figures} (load), used to see a row
    copied from the year before. Refused when no sheet has one of the two titles."""
    import openpyxl    # optional on a server that never reads Excel (docs/ARCHITECTURE.md)
    book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheets = {}
        for sheet in book.worksheets:
            for measure, year, months in _read_sheet(sheet):
                # A workbook may carry a working copy of a sheet with fewer months: the fullest one is the office's.
                if len(months) > len(sheets.get((measure, year), ())):
                    sheets[(measure, year)] = months
    finally:
        book.close()
    if not sheets:
        raise UserError('No sheet titled "TOTAL CONSUMPTION PER PHASE 2026" or "TOTAL AMOUNT TO COLLECT BY PHASE 2026" '
                        'was found in this workbook. Nothing was saved.')
    found = {(month.measure, month.period): month for months in sheets.values() for month in months}
    kept, notes = [], []
    for (measure, period), month in sorted(found.items(), key=lambda item: (item[0][1], item[0][0])):
        before = _year_before(period)
        earlier = found.get((measure, before))
        last_year = earlier.figures if earlier else known.get(before, {}).get(measure, {}).get('figures', {})
        if _same_phases(month.figures, last_year):
            # The office starts the new year's sheet from the old one: an unfilled month still shows last year's figures.
            notes.append(f'Row {month.row} of "{month.sheet}" was left out: it still has the figures of the year before.')
        else:
            kept.append(month)
    return kept, notes


def _read_sheet(sheet):
    """[(measure, year, months)] of one worksheet; [] when it is not a yearly sheet."""
    rows = list(sheet.iter_rows(max_row=_ROWS_SCANNED, max_col=_COLUMNS_SCANNED, values_only=True))
    for measure, pattern in _TITLES.items():
        for index, row in enumerate(rows[:_HEADER_ROWS]):
            title = next((match for cell in row if isinstance(cell, str) and (match := pattern.search(_upper(cell)))), None)
            if title:
                return [(measure, title[1], _read_rows(sheet.title, rows, index + 1, measure, title[1]))]
    return []


def _read_rows(sheet_name, rows, start, measure, year):
    head = next((index for index in range(start, min(start + _HEADER_ROWS, len(rows)))
                 if any(isinstance(cell, str) and _upper(cell).startswith('MONTH') for cell in rows[index])), None)
    if head is None:
        raise UserError(f'"{sheet_name}" has no MONTH heading, so its months cannot be read. Nothing was saved.')
    month_column = next(index for index, cell in enumerate(rows[head]) if isinstance(cell, str) and _upper(cell).startswith('MONTH'))
    columns = _columns(rows[head], rows[head - 1], month_column)
    if 'hoa' not in columns:
        raise UserError(f'"{sheet_name}" has no HOA TOTAL column, so its figures cannot be checked. Nothing was saved.')
    months = []
    for index in range(head + 1, len(rows)):
        label = rows[index][month_column]
        number = _month_number(label)
        if number is None:
            if months:
                break           # the signatures under the table
            continue
        figures = {}
        for key, column in columns.items():
            value = rows[index][column]
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value:
                figures[key] = _whole_centavos(value) if measure == 'cents' else Decimal(str(value))
        if not any(_is_phase(key) for key in figures):
            continue            # a month not filled in yet (its Maynilad figures are still last year's)
        months.append(OfficeMonth(f'{year}-{number:02d}', measure, figures, sheet_name, index + 1))
    return months


def _columns(head, above, month_column):
    """{figure: column}. The mother meters are sometimes headed one row above the rest."""
    columns = {}
    for index in range(month_column + 1, len(head)):
        text = _upper(head[index])
        phase = _PHASE_HEAD.match(text)
        if phase:
            columns.setdefault(phase[1], index)
        elif text.startswith('HOA TOTAL'):
            columns.setdefault('hoa', index)
        elif text == 'MAYNILAD':
            columns.setdefault('bulk', index)
        elif text == 'LOSSES' or text.startswith('VARIANCE'):
            columns.setdefault('loss', index)
        for name in (text, _upper(above[index])):
            for key, label in billing.MOTHER_METERS:
                if name == label.upper():
                    columns.setdefault(key, index)
    return columns


def _month_number(label):
    """11 for 'OCT. 12 - NOV. 11, 2026': the month the period ends in. Its year is not used: the office's own sheets
    carry slips there ("DEC. 11, 2024" on the 2025 sheet, "MAR. 11, 205"); the title's year is the sheet's."""
    if not isinstance(label, str):
        return None
    names = [name for name in re.findall(r'[A-Z]{3,}', label.upper()) if name[:3] in _MONTH_STARTS]
    return _MONTH_STARTS.index(names[-1][:3]) + 1 if len(names) == 2 else None


def _whole_centavos(value):
    return int((Decimal(str(value)) * 100).quantize(Decimal(1), ROUND_HALF_UP))


def _upper(cell):
    return ' '.join(str(cell).upper().split()) if cell is not None else ''


def _is_phase(key):
    return key not in ('hoa', 'bulk', 'loss', *METERS)


def _same_phases(figures, other):
    phases = {key: value for key, value in figures.items() if _is_phase(key)}
    return bool(phases) and phases == {key: value for key, value in other.items() if _is_phase(key)}


def _year_before(period):
    return f'{int(period[:4]) - 1}{period[4:]}'


# --- keeping the figures ---------------------------------------------------------------------------------------

def save(c, user, months, filename):
    """Keep the figures of every month read, each in its own setting. Reading the same sheet again changes nothing."""
    codes = {row['code'] for row in c.all('SELECT code FROM phases')}
    unknown = sorted({key for month in months for key in month.figures if _is_phase(key)} - codes)
    if unknown:
        raise UserError(f'The sheet has a column for phase {", ".join(unknown)}, which the system does not have. Nothing was saved.')
    stored = {row['key']: json.loads(row['value']) for row in _stored_rows(c, '0000-00', '9999-99')}
    changed = 0
    by_period = {}
    for month in months:
        by_period.setdefault(month.period, []).append(month)
    for period, found in by_period.items():
        before = stored.get(KEY_PREFIX + period, {})
        value = dict(before)
        for month in found:
            value[month.measure] = {'figures': {key: str(figure) for key, figure in month.figures.items()},
                                    'file': filename, 'sheet': month.sheet, 'row': month.row}
        if value != before:
            billing.set_setting(c, KEY_PREFIX + period, value, user)
            changed += 1
    if changed:
        audit.log(c, user, 'year_sheet.save', 'settings', KEY_PREFIX + min(by_period), None,
                  {'filename': filename, 'rows': changed, 'from': min(by_period), 'to': max(by_period)})
    return changed


def load(c, first='0000-00', last='9999-99'):
    """{period: {measure: {'figures': {key: Decimal m³ or int centavos}, 'file', 'sheet', 'row'}}} of the months kept."""
    found = {}
    for row in _stored_rows(c, first, last):
        found[row['key'][len(KEY_PREFIX):]] = {
            measure: {**kept, 'figures': {key: int(text) if measure == 'cents' else Decimal(text) for key, text in kept['figures'].items()}}
            for measure, kept in json.loads(row['value']).items()}
    return found


def maynilad_figures(month):
    """A stored month in the shape of the figures typed on Admin > Maynilad bill, for the Maynilad report; None unless the
    sheets have the bill and the loss of both measures. Only shown: bills always use what was typed there."""
    m3, cents = (month.get(measure, {}).get('figures', {}) for measure in MEASURES)
    if not all(figures.get(column, 0) > 0 for figures in (m3, cents) for column in ('bulk', 'loss')):
        return None
    figures = {'maynilad_m3': str(m3['bulk']), 'maynilad_bill_cents': cents['bulk'], 'loss_m3': str(m3['loss']), 'loss_cents': cents['loss']}
    if all(key in m3 for key in METERS):
        figures['meters'] = {key: str(m3[key]) for key in METERS}
    return figures


def _stored_rows(c, first, last):
    return c.all('SELECT key, value FROM settings WHERE key >= ? AND key <= ?', (KEY_PREFIX + first, KEY_PREFIX + last))


# --- system against Excel --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Figure:
    """One cell of a yearly sheet. `is_system` is False when only the workbook has it. clashes: ((where, its figure), ...)
    for every other place that says something else."""
    value: object
    is_system: bool
    clashes: tuple = ()


def reconcile(codes, system, office, *, typed_loss=None):
    """{column: Figure} of one month and one measure. `system` and `office` are {phase code, 'bulk', mother meter: figure};
    `office` also has the sheet's own 'hoa' and 'loss'. Totals are added up from the figures shown, so a sheet whose own
    total does not add up is a clash too."""
    cells = {}
    for key in (*codes, 'bulk', *METERS):
        ours, theirs = system.get(key), office.get(key)
        if ours is None and theirs is None:
            continue
        differs = ours is not None and theirs is not None and ours != theirs
        cells[key] = Figure(theirs if ours is None else ours, ours is not None, ((EXCEL, theirs),) if differs else ())
    phases = [cells[code] for code in codes if code in cells]
    if phases:
        total = sum(cell.value for cell in phases)
        cells['hoa'] = Figure(total, any(cell.is_system for cell in phases), _differing(total, (EXCEL, office.get('hoa'))))
    meters = [cells[key] for key in METERS if key in cells]
    if len(meters) == len(METERS):
        total = sum(cell.value for cell in meters)
        bulk = cells.get('bulk')
        cells['meters'] = Figure(total, any(cell.is_system for cell in meters), _differing(total, ('Maynilad', bulk.value if bulk else None)))
    if 'hoa' in cells and 'bulk' in cells:
        loss = cells['bulk'].value - cells['hoa'].value
        cells['loss'] = Figure(loss, cells['hoa'].is_system or cells['bulk'].is_system,
                               _differing(loss, (EXCEL, office.get('loss')), (TYPED, typed_loss)))
    return cells


def _differing(value, *others):
    return tuple((where, other) for where, other in others if other is not None and other != value)


def in_office_order(phases):
    """The phases in the columns of the office's sheet (PHASE_ORDER), any other after them."""
    place = {code: index for index, code in enumerate(PHASE_ORDER)}
    return sorted(phases, key=lambda phase: (place.get(phase['code'], len(place)), phase['code']))
