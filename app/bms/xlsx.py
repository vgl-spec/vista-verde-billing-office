"""Write Excel workbooks with the standard library only (the office server must not depend on a package for its copies).

A sheet is a list of rows; a cell is a plain value (str, int, Decimal, date, None) or a Cell. A formula is written with its
result beside it, so the amount shows even where nothing recalculates (a phone, a preview, this system's own Import Excel).
"""
import io
import re
import zipfile
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

XML_ILLEGAL = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f]')
SHEET_NAME_ILLEGAL = re.compile(r'[\[\]:*?/\\]')
SHEET_NAME_MAX = 31
EXCEL_DAY_ZERO = date(1899, 12, 30)

# name -> index in <cellXfs>. 0, 2 and 3 are what plain values use.
STYLES = {'': 0, 'head': 1, 'money': 2, 'date': 3, 'title': 4, 'dues': 5, 'dues_money': 6, 'total': 7, 'total_money': 8,
          'red': 9, 'table_head': 10, 'box': 11, 'box_money': 12, 'box_red': 13, 'box_money_red': 14}
_THOUSANDS, _MONEY, _DATE = 3, 4, 164
_STYLE_DETAILS = (  # (number format, font, fill, border, alignment), in the order of STYLES
    (0, 0, 0, 0, ''), (0, 1, 0, 0, ''), (_MONEY, 0, 0, 0, ''), (_DATE, 0, 0, 0, 'left'), (0, 2, 0, 0, ''),
    (0, 1, 2, 0, ''), (_MONEY, 1, 2, 0, ''), (0, 1, 0, 1, ''), (_MONEY, 1, 0, 1, ''), (0, 3, 0, 0, ''), (0, 1, 3, 2, 'center'),
    (_THOUSANDS, 0, 0, 2, ''), (_MONEY, 0, 0, 2, ''), (_THOUSANDS, 3, 0, 2, ''), (_MONEY, 3, 0, 2, ''))


@dataclass(frozen=True)
class Cell:
    value: object
    style: str = ''
    formula: str = ''   # without the leading '='; `value` is its result


@dataclass
class Sheet:
    name: str
    rows: list
    widths: tuple = ()      # column widths in characters, from column A
    frozen_rows: int = 0
    landscape: bool = False


def workbook(sheets):
    """Bytes of an .xlsx file holding the sheets in order."""
    parts = {
        '[Content_Types].xml': (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            + ''.join(f'<Override PartName="/xl/worksheets/sheet{n}.xml" ContentType="application/vnd.openxmlformats-officedocument.'
                      'spreadsheetml.worksheet+xml"/>' for n, _ in enumerate(sheets, start=1))
            + '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
              '</Types>'),
        '_rels/.rels': (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'),
        'xl/workbook.xml': (
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
            + ''.join(f'<sheet name="{_xml(name)}" sheetId="{n}" r:id="rId{n}"/>' for n, name in enumerate(_sheet_names(sheets), start=1))
            # Viewers show each formula's stored result; Excel itself recalculates everything when it opens the file.
            + '</sheets><calcPr fullCalcOnLoad="1"/></workbook>'),
        'xl/_rels/workbook.xml.rels': (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + ''.join(f'<Relationship Id="rId{n}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                      f'Target="worksheets/sheet{n}.xml"/>' for n, _ in enumerate(sheets, start=1))
            + f'<Relationship Id="rId{len(sheets) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
              'Target="styles.xml"/></Relationships>'),
        'xl/styles.xml': _styles(),
    }
    for number, sheet in enumerate(sheets, start=1):
        parts[f'xl/worksheets/sheet{number}.xml'] = _sheet_xml(sheet)
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path, text in parts.items():
            archive.writestr(path, '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + text)
    return output.getvalue()


def column_letter(index):
    """0 -> 'A', 26 -> 'AA'."""
    letters = ''
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def _sheet_names(sheets):
    return [SHEET_NAME_ILLEGAL.sub(' ', sheet.name)[:SHEET_NAME_MAX] or f'Sheet{n}' for n, sheet in enumerate(sheets, start=1)]


def _sheet_xml(sheet):
    pane = (f'<pane ySplit="{sheet.frozen_rows}" topLeftCell="A{sheet.frozen_rows + 1}" activePane="bottomLeft" state="frozen"/>'
            if sheet.frozen_rows else '')
    columns = ''.join(f'<col min="{n}" max="{n}" width="{width}" customWidth="1"/>' for n, width in enumerate(sheet.widths, start=1))
    rows = ''.join(_row_xml(number, row) for number, row in enumerate(sheet.rows, start=1))
    return ('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetViews><sheetView workbookViewId="0">{pane}</sheetView></sheetViews>'
            + (f'<cols>{columns}</cols>' if columns else '') + f'<sheetData>{rows}</sheetData>'
            + ('<pageSetup paperSize="9" orientation="landscape"/>' if sheet.landscape else '') + '</worksheet>')


def _row_xml(number, values):
    cells = ''.join(_cell_xml(f'{column_letter(index)}{number}', value) for index, value in enumerate(values))
    return f'<row r="{number}">{cells}</row>'


def _cell_xml(ref, cell):
    if not isinstance(cell, Cell):
        cell = Cell(cell, 'money' if isinstance(cell, Decimal) else 'date' if isinstance(cell, date) else '')
    value, style = cell.value, STYLES[cell.style]
    styled = f' s="{style}"' if style else ''
    formula = f'<f>{_xml(cell.formula)}</f>' if cell.formula else ''
    if isinstance(value, date):
        return f'<c r="{ref}"{styled}>{formula}<v>{(value - EXCEL_DAY_ZERO).days}</v></c>'
    if isinstance(value, (int, Decimal)) and not isinstance(value, bool):
        return f'<c r="{ref}"{styled}>{formula}<v>{value}</v></c>'
    if value is None or value == '':
        return f'<c r="{ref}"{styled}/>' if style else ''
    if formula:
        return f'<c r="{ref}" t="str"{styled}>{formula}<v>{_xml(value)}</v></c>'
    # Text is always stored as text, so a homeowner named "=HYPERLINK(...)" can never become a formula.
    return f'<c r="{ref}" t="inlineStr"{styled}><is><t xml:space="preserve">{_xml(value)}</t></is></c>'


def _styles():
    fonts = ('<font><sz val="11"/><name val="Calibri"/></font>', '<font><b/><sz val="11"/><name val="Calibri"/></font>',
             '<font><b/><sz val="14"/><name val="Calibri"/></font>',
             '<font><b/><sz val="11"/><color rgb="FFC00000"/><name val="Calibri"/></font>')
    fills = ('<fill><patternFill patternType="none"/></fill>', '<fill><patternFill patternType="gray125"/></fill>',
             _solid_fill('FFFFE699'), _solid_fill('FFE2EFDA'))
    borders = ('<border><left/><right/><top/><bottom/><diagonal/></border>',
               '<border><left/><right/>' + _edge('top', 'thin') + _edge('bottom', 'double') + '<diagonal/></border>',
               '<border>' + ''.join(_edge(side, 'thin') for side in ('left', 'right', 'top', 'bottom')) + '<diagonal/></border>')
    formats = ''.join(
        f'<xf numFmtId="{number}" fontId="{font}" fillId="{fill}" borderId="{border}" xfId="0" applyNumberFormat="1" applyFont="1" '
        'applyFill="1" applyBorder="1"' + (f' applyAlignment="1"><alignment horizontal="{align}"/></xf>' if align else '/>')
        for number, font, fill, border, align in _STYLE_DETAILS)
    return ('<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<numFmts count="1"><numFmt numFmtId="{_DATE}" formatCode="mmm\\. d\\,\\ yyyy"/></numFmts>'
            f'<fonts count="{len(fonts)}">{"".join(fonts)}</fonts><fills count="{len(fills)}">{"".join(fills)}</fills>'
            f'<borders count="{len(borders)}">{"".join(borders)}</borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            f'<cellXfs count="{len(_STYLE_DETAILS)}">{formats}</cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')


def _solid_fill(color):
    return f'<fill><patternFill patternType="solid"><fgColor rgb="{color}"/><bgColor indexed="64"/></patternFill></fill>'


def _edge(side, style):
    return f'<{side} style="{style}"><color auto="1"/></{side}>'


def _xml(value):
    text = XML_ILLEGAL.sub('', str(value))
    return text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')
