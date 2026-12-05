"""Read the office's monthly SOA workbooks (one LAYOUTS entry per phase) into plain Python records.

Nothing here touches the database. The file is read from memory (never saved), with openpyxl in
read-only mode and every scan bounded by an explicit max_row: the SOA sheets report about a
million rows while their data ends near row 11,400. A workbook whose sheets match no layout is
refused, never guessed at. Layout of each phase: docs/excel-workflow.md.
"""
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from itertools import combinations

from .. import UserError
from ..money import format_reading, parse_reading

MAX_SHEETS_LISTED = 12  # sheet names shown when a workbook's layout is unknown
MRPH_MAX_ROW = 2000
SOA_MAX_ROW = 12000
SOA_MAX_COL = 24
HEADER_ROWS = 8
BLOCK_SPAN = 30
NOTE_COLUMN_OFFSET = 10
MONTHS = {'JAN': 1, 'FEB': 2, 'MAR': 3, 'APR': 4, 'MAY': 5, 'JUN': 6, 'JUL': 7, 'AUG': 8, 'SEP': 9, 'OCT': 10, 'NOV': 11, 'DEC': 12}
MONTH_YEAR = re.compile(r'\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?\s*(?:\d{1,2}\s*,?\s*)?(\d{4})\b')
MONTH_DAY_YEAR = re.compile(r'\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?\s*(\d{1,2})\s*,?\s*(\d{4})\b')
# '0 CUM - 10 CUM', '0cum - 5cum', '0 cu.m -5 cu.m', '51 CUM UP': one water bracket of this month's bill
BRACKET_LABEL = re.compile(r'^\d+\s*(?:CUM|CU\.?\s*M)\.?(?:\s*(?:-|TO)\s*\d*\s*(?:(?:CUM|CU\.?\s*M)\.?)?|\s*&?\s*(?:UP|ABOVE|OVER)\.?)?$')
BRACKET_MARK = re.compile(r'^cu\.?\s*m?\.?\s*m?\.?\s*x$', re.IGNORECASE)  # '10 cu.m. X 70': a bracket whose label was mistyped
EXTRA_DUES = 'Monthly dues - extra months'
DUES_LABEL = re.compile(r'^(?:MONTH?L?Y|ASSOCIATION|HOA)\s+DUES\b')  # 'Monthy Dues' is how two phases spell it
DISCONNECT_NOTE = re.compile(r'TEMPORAR\w* DISCONNECT|REQUEST(ED)? TD|\bTD\b')
RECONNECT_NOTE = re.compile(r'RECONNECT')
FORMER_NOTE = re.compile(r'FORMER\s*(?:OWNER)?\s*[:\-]?\s*(.+)', re.IGNORECASE)
CATEGORY_CODES = {'R': 'residential', 'COMM': 'commercial', 'C': 'commercial', 'RESIDENTIAL': 'residential', 'COMMERCIAL': 'commercial'}
STATUS_CODES = ('TD', 'NC', 'SB', 'RC')  # may sit in the type column too, when the status column has none
HEADER_LABELS = ('DATE ISSUED', 'ISSUED DATE', 'DUE DATE', 'WATER BILL BRACKETING', 'CONSUMPTION', 'PERIOD COVERED')


@dataclass(frozen=True)
class Layout:
    """Where one phase keeps its columns. Column numbers are 1-based; 0 = the sheet has no such column."""
    phase: str
    meter_sheet: str
    first_row: int
    serial: int
    name: int
    address: int
    type: int
    meter_no: int
    present: int
    present_on: int
    previous: int
    previous_on: int
    soa_sheets: tuple
    name_columns: tuple         # columns where a statement block's 'NAME' label can start
    new_meter_no: int = 0       # replaces meter_no when it holds one
    route: int = 0
    status_code: int = 0        # NC / SB / RC / TD in a column of their own
    has_copies: bool = False    # each month's statements are a copy of the sheet: 'PH 1F', 'PH 1F (2)', 'PH 1F (3)'

    @property
    def link_columns(self):
        """A statement formula naming one of these columns (present, previous, consumption) names that homeowner's row."""
        return {_letter(self.present), _letter(self.previous), _letter(self.previous_on + 1)}


def _letter(column):
    return chr(ord('A') + column - 1)


def _reading_sheet(phase, sheet, first_row, soa, name_columns):
    """The office's common 'R-..' reading sheet: B serial, C name ... J previous date."""
    return Layout(phase, sheet, first_row, serial=2, name=3, address=4, type=5, meter_no=6, present=7, present_on=8,
                  previous=9, previous_on=10, soa_sheets=soa, name_columns=name_columns)


LAYOUTS = (
    _reading_sheet('1A', 'R-1A', 3, ('PH 1A',), (3,)),
    Layout('1B', 'R-1B', 5, serial=2, name=3, address=4, type=5, meter_no=6, new_meter_no=7, present=8, present_on=9,
           previous=10, previous_on=11, soa_sheets=('1B SOA GEM',), name_columns=(1,)),
    _reading_sheet('1C', 'R-1C', 4, ('PH 1C',), (1,)),
    Layout('1D', 'MRPH 1D', 9, serial=2, name=3, address=4, type=5, route=6, meter_no=7, present=8, present_on=9,
           previous=10, previous_on=11, soa_sheets=('PH1D', 'PH1DCONT', '1D SOUTH SOA'), name_columns=(1, 2)),
    _reading_sheet('1E', 'R-1E', 4, ('PH 1E',), (1,)),
    Layout('1F', 'R-1F', 7, serial=1, name=2, address=3, type=4, meter_no=5, present=6, present_on=7, previous=8, previous_on=9,
           soa_sheets=('PH 1F',), name_columns=(1,), has_copies=True),
    Layout('1G', 'MRPH1G', 14, serial=1, name=2, address=3, type=13, status_code=6, meter_no=7, present=8, present_on=9,
           previous=10, previous_on=11, soa_sheets=('PH1G',), name_columns=(1,)),
    # Data starts on row 11 or 12 depending on the month; heading rows have no whole-number serial.
    Layout('2', 'MRPH 2', 9, serial=1, name=2, address=3, type=11, status_code=4, meter_no=5, present=6, present_on=7,
           previous=8, previous_on=9, soa_sheets=('PH 2',), name_columns=(1,)),
    _reading_sheet('3', 'R-PH3', 3, ('PH 3',), (1,)),
)


@dataclass
class MeterRow:
    sheet_row: int
    serial: int
    account_no: str
    name: str
    address: str
    type_code: str
    category: str
    route: str
    meter_no: str
    present: str          # '' when the cell is not a number
    present_on: str
    previous: str
    previous_on: str


@dataclass
class SoaBlock:
    sheet: str
    sheet_row: int
    name: str
    meter_no: str
    link_row: int = 0          # MRPH sheet row named by the present-reading formula
    is_current: bool = True    # the sheet was issued for the workbook's billing month
    total_cents: int = None
    water_cents: int = 0       # this month's water as the office charged it: shows which rate was used
    dues_cents: int = 0        # every dues line added up (several months on some statements)
    issued_on: str = ''        # the DATE ISSUED typed on this block ('' when it has none of its own)
    category_hint: str = ''    # 'RESIDENTIAL' / 'C' written beside the homeowner's name
    opening: list = field(default_factory=list)   # [{'memo', 'cents', 'row'}]
    notes: list = field(default_factory=list)     # free text, in sheet order
    status_hint: str = ''
    former_owner: str = ''
    covers: str = ''           # YYYY-MM of the PERIOD COVERED's last month: an old statement left in the sheet covers an older one


@dataclass
class Workbook:
    phase: str
    period: str
    rows: list
    blocks: list
    dues_cents_seen: int = 0
    skipped_rows: int = 0


def parse(data, dues_cents):
    """Parse workbook bytes into a list: one Workbook per phase in the file (the 1C file also holds
    Phase 3). `dues_cents` (one month of dues) splits extra dues months into the opening balance.
    Raises UserError with a plain message for anything unreadable."""
    formulas = _open(data, data_only=False)
    values = _open(data, data_only=True)
    try:
        names = _visible_sheets(formulas)
        return [_parse_phase(*found, names, formulas, values, dues_cents) for found in _meter_sheets(values, names)]
    finally:
        formulas.close()
        values.close()


def parse_readings(data):
    """Only the meter readings of the workbook: [(phase, period, rows)]. Skips the statements, which take most of the time."""
    values = _open(data, data_only=True)
    try:
        return [(layout.phase, period, rows) for layout, rows, _, period in _meter_sheets(values, _visible_sheets(values))]
    finally:
        values.close()


def _open(data, *, data_only):
    try:
        import openpyxl
    except ImportError:
        raise UserError('Reading Excel files needs the openpyxl package: pip install -r requirements-lan.txt') from None
    try:
        return openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=data_only)
    except Exception:  # noqa: BLE001 - openpyxl raises many types for a bad file; all mean the same to staff
        raise UserError('That file could not be opened as an Excel workbook (.xlsx).') from None


def _visible_sheets(book):
    """A hidden sheet is an old copy (the 1A file hides old 1E sheets, and the reverse): never read it."""
    return {name.strip().upper(): name for name in book.sheetnames if book[name].sheet_state == 'visible'}


def _meter_sheets(values, names):
    """(layout, rows, skipped, period) of each phase whose meter reading sheet is of the file's month."""
    layouts = [layout for layout in LAYOUTS if layout.meter_sheet in names]
    if not layouts:
        raise UserError(_unknown_layout(values.sheetnames))
    readings = [found for layout in layouts if (found := _read_meters(layout, values[names[layout.meter_sheet]]))]
    if not readings:
        raise UserError('No numbered homeowner rows were found in the meter reading sheet '
                        + ' or '.join(f'"{layout.meter_sheet}"' for layout in layouts) + '.')
    # A file made from another phase's file keeps that phase's old sheets (the 1F file holds an old 1C and Phase 3).
    newest = max(period for _, _, _, period in readings)
    return [found for found in readings if found[3] == newest]


def _unknown_layout(sheetnames):
    known = ', '.join(f'"{layout.meter_sheet}" (Phase {layout.phase})' for layout in LAYOUTS)
    found = ', '.join(f'"{name}"' for name in sheetnames[:MAX_SHEETS_LISTED])
    more = ' and more' if len(sheetnames) > MAX_SHEETS_LISTED else ''
    return (f'Nothing was imported. This workbook is not in a layout the system knows yet: it has none of the meter '
            f'reading sheets {known}. Sheets in this file: {found}{more}. '
            'Give this file to the developer (on a USB drive, not by email) so its layout can be added.')


def _read_meters(layout, sheet):
    """(layout, rows, skipped, period) of one meter reading sheet, or None when it holds no homeowner."""
    grid = _grid(sheet, MRPH_MAX_ROW, 16)
    rows, skipped = _meter_rows(grid, layout)
    if not rows:
        return None
    period = _period_of_readings(rows) or _find_period(grid[:HEADER_ROWS])
    if period is None:
        raise UserError(f'Could not find the billing month of Phase {layout.phase}: the meter reading sheet '
                        f'"{layout.meter_sheet}" has no reading dates and no month in its title.')
    return layout, rows, skipped, period


def _parse_phase(layout, rows, skipped, period, names, formulas, values, dues_cents):
    def blocks_of(sheet):
        return _soa_blocks(sheet, _grid(formulas[names[sheet]], SOA_MAX_ROW, SOA_MAX_COL),
                           _grid(values[names[sheet]], SOA_MAX_ROW, SOA_MAX_COL), period, dues_cents, layout)
    if layout.has_copies:
        blocks = _blocks_of_the_month(layout, names, blocks_of, period)
    else:
        blocks = [block for sheet in layout.soa_sheets if sheet in names for block in blocks_of(sheet)]
    return Workbook(layout.phase, period, rows, blocks, dues_cents, skipped)


def _blocks_of_the_month(layout, names, blocks_of, period):
    """The statements of this month among the copies of the statement sheet. The office puts the one it works on
    first; an older copy of the same month beside it has fewer of the old balances."""
    pattern = re.compile('|'.join(rf'{re.escape(sheet)}(?: ?\(\d+\))?' for sheet in layout.soa_sheets))
    sheets = [sheet for sheet in names if pattern.fullmatch(sheet)]
    for sheet in sheets:
        blocks = blocks_of(sheet)
        issued = Counter(block.issued_on[:7] for block in blocks if block.issued_on).most_common(1)
        # A single sheet without any date is this month's, as in the other phases (the system's own Excel copy).
        if issued and issued[0][0] == period or not issued and len(sheets) == 1:
            return blocks
    raise UserError(f'Nothing was imported. The meter readings of Phase {layout.phase} are of {period_words(period)}, but no statement sheet '
                    f'({", ".join(layout.soa_sheets)}) in this file has statements issued in that month, so the old balances are not in it.')


def period_words(period):
    return f"{date(int(period[:4]), int(period[5:]), 1):%B %Y}"


def _period_of_readings(rows):
    """The month most meters were read in. Sheet titles are not trusted: the office copies last month's
    file and some titles still name an old month."""
    months = Counter(row.present_on[:7] for row in rows if row.present_on)
    return months.most_common(1)[0][0] if months else None


def _grid(sheet, max_row, max_col):
    """Rows as lists, trailing empty rows dropped; reading stops at max_row whatever the sheet claims."""
    grid = [list(row) for row in sheet.iter_rows(min_row=1, max_row=max_row, max_col=max_col, values_only=True)]
    while grid and not any(cell is not None for cell in grid[-1]):
        grid.pop()
    return grid


def _cell(grid, row, col):
    """1-based row/col access that tolerates ragged rows."""
    if row < 1 or row > len(grid) or col < 1:
        return None
    line = grid[row - 1]
    return line[col - 1] if col <= len(line) else None


def _text(value):
    return re.sub(r'\s+', ' ', str(value)).strip() if value is not None else ''


def normalize_name(value):
    # Spaces are squeezed after the punctuation goes: "SANTOS , A." on a statement is "SANTOS, A." on the reading sheet.
    return ' '.join(re.sub(r'[^A-Z0-9Ñ ]', '', _text(value).upper()).split())


def normalize_meter(value):
    return re.sub(r'[^A-Z0-9]', '', _text(value).upper())


def _find_period(header_rows):
    for line in header_rows:
        for value in line:
            match = MONTH_YEAR.search(_text(value).upper())
            if match:
                return f'{int(match[2]):04d}-{MONTHS[match[1]]:02d}'
    return None


def parse_day(value):
    """'OCT. 11, 2026' / datetime -> '2026-10-11'; '' when not a date."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    match = MONTH_DAY_YEAR.search(_text(value).upper())
    if not match:
        return ''
    try:
        return date(int(match[3]), MONTHS[match[1]], int(match[2])).isoformat()
    except ValueError:
        return ''


def _reading(value):
    if isinstance(value, str):  # Excel can hold a number as text: one such cell had cost a homeowner two months
        try:
            return format_reading(parse_reading(value.strip().replace(',', '')))
        except UserError:
            return ''
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return ''
    return f'{Decimal(str(value)).normalize():f}'


def to_cents(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return int((Decimal(str(value)) * 100).quantize(Decimal('1')))
    except InvalidOperation:
        return None


def _meter_rows(grid, layout):
    rows, skipped, seen = [], 0, set()
    for index in range(layout.first_row, len(grid) + 1):
        serial = _cell(grid, index, layout.serial)
        name = _text(_cell(grid, index, layout.name))
        if rows and 'TOTAL CONSUMPTION' in name.upper():
            break  # below the total 1G keeps an old side list with its own numbering
        if isinstance(serial, bool) or not isinstance(serial, int) or not name:
            skipped += 1 if name else 0
            continue
        if serial in seen:
            raise UserError(f'Phase {layout.phase}: number {serial} is used twice in "{layout.meter_sheet}" '
                            f'(again on row {index}). Give each homeowner their own number, then upload again.')
        seen.add(serial)
        written = _text(_cell(grid, index, layout.type)).upper()
        status = _text(_cell(grid, index, layout.status_code)).upper()
        category = CATEGORY_CODES.get(written, '')
        if layout.status_code:  # there the type column also holds free remarks, which mean nothing to the billing
            type_code = status or (written if category or written in STATUS_CODES else '')
        else:
            type_code = written
        route = _text(_cell(grid, index, layout.route)).upper()
        rows.append(MeterRow(
            sheet_row=index, serial=serial, account_no=f'{layout.phase}-{serial:04d}', name=name,
            address=_text(_cell(grid, index, layout.address)), type_code=type_code, category=category,
            route=route if route in ('S', 'N') else '',
            meter_no=_text(_cell(grid, index, layout.new_meter_no)) or _text(_cell(grid, index, layout.meter_no)),
            present=_reading(_cell(grid, index, layout.present)), present_on=parse_day(_cell(grid, index, layout.present_on)),
            previous=_reading(_cell(grid, index, layout.previous)), previous_on=parse_day(_cell(grid, index, layout.previous_on))))
    return rows, skipped


# --- statement blocks ---------------------------------------------------------------------------

def _soa_blocks(sheet, formulas, values, period, dues_cents, layout):
    starts = [(row, col) for row in range(1, len(formulas) + 1) for col in layout.name_columns
              if _text(_cell(formulas, row, col)).upper().startswith('NAME')]
    # Only Phase 1D keeps an old month's statements in a visible sheet of their own. Elsewhere the one SOA
    # sheet is this month's even when nobody updated the date typed at its top.
    is_current = len(layout.soa_sheets) == 1 or _sheet_period(formulas, values) == period
    blocks = []
    for position, (row, base) in enumerate(starts):
        next_start = starts[position + 1][0] if position + 1 < len(starts) else row + BLOCK_SPAN
        last = min(next_start - 1, row + BLOCK_SPAN)
        blocks.append(_block(sheet, formulas, values, row, base, last, is_current, dues_cents, layout))
    return blocks


def _sheet_period(formulas, values):
    for row in range(1, HEADER_ROWS + 1):
        for col in (1, 2):
            if 'DATE ISSUED' in _text(_cell(formulas, row, col)).upper():
                for value_col in range(col + 1, col + 8):
                    found = _find_period([[_cell(values, row, value_col)]])
                    if found:
                        return found
    return None


def _block(sheet, formulas, values, start, base, last, is_current, dues_cents, layout):
    # 1G has one more line between NAME and METER NO. than the other phases.
    meter_row = next((row for row in range(start + 1, start + 5)
                      if _text(_cell(values, row, base)).upper().startswith('METER')), start + 2)
    block = SoaBlock(sheet, start, _text(_cell(values, start, base + 1)), _text(_cell(values, meter_row, base + 1)), is_current=is_current)
    texts = []
    lines = []  # (row, label, cells F..J) of the charges column, down to the total
    for row in range(start, last + 1):
        label_formula = _cell(formulas, row, base)
        if _text(label_formula).upper().startswith('PRESENT READING'):
            block.link_row = _link_row(_cell(formulas, row, base + 3), layout)
        if block.total_cents is None:
            label, cells = _text(_cell(values, row, base + 5)), [_cell(values, row, base + offset) for offset in range(6, 10)]
            lines.append((row, label, cells))
            if 'TOTAL AMOUNT DUE' in label.upper():
                block.total_cents = to_cents(cells[-1]) or 0
        waiting_for_former = False
        for col in range(base + NOTE_COLUMN_OFFSET, SOA_MAX_COL + 1):
            raw = _cell(formulas, row, col)
            if isinstance(raw, str) and raw.strip() and not raw.lstrip().startswith('='):
                text = _text(raw)
                # The former owner goes to accounts.former_owner, so neither the bare 'FORMER:' label nor
                # the name it introduces is kept as a note too. A different second name still is.
                if waiting_for_former:  # 'FORMER:' in one cell, the name in the next
                    waiting_for_former = False
                    block.former_owner = block.former_owner or text
                    if text == block.former_owner:
                        continue
                former = FORMER_NOTE.search(text)
                if former:
                    name = former[1].strip(' :')
                    waiting_for_former = not name
                    block.former_owner = block.former_owner or name
                    if not name or name == block.former_owner:
                        continue
                texts.append(text)
    _classify_lines(block, lines, dues_cents, texts)
    block.issued_on = next((day for row in range(start, start + 4) for offset in range(5, 9)
                            if 'ISSUED' in _text(_cell(values, row, base + offset)).upper()
                            if (day := parse_day(_cell(values, row, base + offset + 1)))), '')
    block.category_hint = next((CATEGORY_CODES[word] for row in (start, start + 1) for offset in range(5, 10)
                                if (word := _text(_cell(values, row, base + offset)).upper()) in CATEGORY_CODES), '')
    block.notes = texts
    block.status_hint = status_from_notes(texts)
    block.covers = _covered_month(values, start, last, base)
    return block


def _covered_month(values, start, last, base):
    """'YYYY-MM' of the TO month under PERIOD COVERED ('' when unreadable). The heading row reads MONTH DAY MONTH DAY
    YEAR from the block's first column; the row below holds the months and the year."""
    for row in range(start, last + 1):
        if _text(_cell(values, row, base + 4)).upper() == 'YEAR':
            month = MONTHS.get(_text(_cell(values, row + 1, base + 2)).upper()[:3])
            year = _cell(values, row + 1, base + 4)
            year = _text(int(year) if isinstance(year, float) and year.is_integer() else year)
            return f'{int(year):04d}-{month:02d}' if month and year.isdigit() else ''
    return ''


def _link_row(formula, layout):
    match = re.search(r"'?" + re.escape(layout.meter_sheet) + r"\s*'?!\$?([A-Z]{1,2})\$?(\d+)", _text(formula), re.IGNORECASE)
    if match and match[1].upper() in layout.link_columns:
        return int(match[2])
    return 0


def _classify_lines(block, lines, dues_cents, texts):
    """Sort a statement's lines into this month's water (recalculated by the system), carried (opening)
    amounts, and notes. Everything from the first bracket down to 'Total cu m' is this month's water, however
    its label is spelled; a 'Water Bill' below that total is an earlier month still unpaid."""
    water_end = next((index for index, (_, label, _) in enumerate(lines) if label.upper().startswith('TOTAL CU')), -1)
    water_start = next((index for index, (_, label, _) in enumerate(lines) if BRACKET_LABEL.match(label.upper())), 0)
    dues_lines = []
    for index, (row, label, cells) in enumerate(lines):
        upper, cents = label.upper(), to_cents(cells[-1])
        if 'TOTAL AMOUNT DUE' in upper:
            continue
        if (water_start <= index < water_end or BRACKET_LABEL.match(upper) or upper.startswith('MINIMUM')
                or any(BRACKET_MARK.match(_text(cell)) or _text(cell).upper().startswith('MINIMUM') for cell in cells[:-1])):
            block.water_cents += cents or 0
            continue
        if not upper:
            continue
        if upper.startswith('TOTAL') or any(upper.startswith(h) for h in HEADER_LABELS):
            continue
        if upper == 'WATER BILL' and index < max(water_end, 1) or upper == 'WATER BILL' and water_end < 0 and not _coverage(cells):
            continue  # the heading of this month's water
        if DUES_LABEL.match(upper):
            dues_lines.append((row, cents or 0))
        elif cents:
            block.opening.append({'memo': _carried_label(label, cells), 'cents': cents, 'row': row})
        elif cents is None and not upper.startswith('=') and not re.fullmatch(r'[A-Z]', upper):
            texts.append(label)
    # Only extra months are carried; a smaller or empty dues line is left for the reconciliation
    # report to show, never turned into a credit nobody paid.
    block.dues_cents = sum(cents for _, cents in dues_lines)
    extra = block.dues_cents - dues_cents
    if extra > 0:
        # Dues arrears are paid with the cashier's "monthly dues" box, not with the water bill.
        block.opening.append({'memo': EXTRA_DUES, 'cents': extra, 'row': dues_lines[0][0], 'purpose': 'dues'})
    for line in _lines_left_out_of_total(block):
        block.opening.remove(line)
        texts.append(f"Listed on the statement but not counted in its total: {line['memo']} {line['cents'] / 100:,.2f}")


def unexplained_cents(block):
    """What the statement's total has beyond the lines read from it; 0 when they add up (to the peso: the office
    rounds some totals). None without a total."""
    if block.total_cents is None:
        return None
    dues = min(block.dues_cents, block.dues_cents - sum(line['cents'] for line in block.opening if line['memo'] == EXTRA_DUES))
    difference = block.total_cents - block.water_cents - dues - sum(line['cents'] for line in block.opening)
    return 0 if abs(difference) < 100 else difference


def _lines_left_out_of_total(block):
    """Staff leave a paid month's line on the statement and take it out of the TOTAL formula only. The total is
    what the homeowner was asked to pay, so the line (or the few lines) that explain the gap are not owed."""
    over = unexplained_cents(block)
    if over is None or over >= 0 or len(block.opening) > 10:
        return []
    for size in range(1, min(3, len(block.opening)) + 1):
        for lines in combinations(block.opening, size):
            if abs(sum(line['cents'] for line in lines) + over) < 100:
                return list(lines)
    return []


def _coverage(cells):
    """The period typed beside an earlier month's charge: 'September 12 to October 11, 2026', 'August', or ''."""
    days = [cell.date() if isinstance(cell, datetime) else cell for cell in cells[:-1] if isinstance(cell, date)]
    if len(days) >= 2:
        first, last = days[0], days[1]
        start = f'{first:%B} {first.day}' + (f', {first.year}' if first.year != last.year else '')
        return f'{start} to {last:%B} {last.day}, {last.year}'
    if days:
        return f'{days[0]:%B} {days[0].year}'
    words = [_text(cell) for cell in cells[:-1] if isinstance(cell, str) and _text(cell)]
    return ' '.join(words)


def _carried_label(label, cells):
    """What an old charge is called from now on, in words that still make sense on next month's statement."""
    upper = label.upper()
    name = 'Water bill' if upper == 'WATER BILL' else 'System loss' if upper in ('SYS LOSS', 'SYSTEM LOSS', 'SYS. LOSS') else label
    covered = _coverage(cells)
    return f'{name}, {covered}' if covered else name


def status_from_notes(texts):
    """'disconnected' / 'active' from the newest TD / RECONNECTED note; '' when there is none."""
    latest = {}
    undated = set()
    for text in texts:
        upper = text.upper()
        kind = 'active' if RECONNECT_NOTE.search(upper) else 'disconnected' if DISCONNECT_NOTE.search(upper) else None
        if kind is None:
            continue
        day = parse_day(upper)
        if day:
            latest[kind] = max(latest.get(kind, ''), day)
        else:
            undated.add(kind)
    if latest:
        return max(latest, key=latest.get)
    if undated == {'disconnected'}:
        return 'disconnected'
    return ''
