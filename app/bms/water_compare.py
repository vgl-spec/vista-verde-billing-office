"""Compare with an Excel workbook (office, 2026-12-05): the water charged on each homeowner's statement in an office SOA
workbook, held against what the system holds for that homeowner and month (its readings, its type, its bill or the
amount worked out with the month's rates). Every difference gets the reason found and a verdict, with the trace of both
sides, so the office can settle it one homeowner at a time. Read only: nothing is recorded.

The verdict is the first explanation that fits, checked in this order: the readings differ; the system has no amount; Excel
charged the other type; a rule the board must settle (0 m³ charged nothing, or the 0 to 10 m³ minimum); Excel used another
rate version; the system's bill kept other rates; and last, an Excel amount that fits no rate the system knows."""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from . import UserError, billing, statements, xlsx
from .importer import batches

# verdict -> (what the office sees, what to do about it)
VERDICTS = {
    'readings': ('Readings differ', 'Check the reading sheet. The amount follows the readings.'),
    'no_amount': ('No amount in the system yet', 'Settle what the trace says first (type to check, closed homeowner).'),
    'type': ('Type differs', 'Confirm the type (Homeowners > Check types). The system bills the type saved there.'),
    'rule': ('Rule to decide', 'Ask Jorell which rule applies. The system follows the water rates as saved.'),
    'excel_rates': ('Excel used other rates', 'The system uses the rates in force on the 11th of the month.'),
    'bill_rates': ('System bill kept other rates', 'The bill was made with other rates. Check which rates the month should use.'),
    'excel_error': ('Excel amount fits no rate', 'The system follows the rates: likely a typing or formula slip in Excel.'),
    'excel_no_reading': ('Billed in Excel without a reading',
                         'Excel charged water with no meter reading. The system bills only from a reading: type the reading '
                         '(present = previous gives the minimum) or ask Jorell whether this homeowner pays water.'),
    'no_statement': ('No statement in Excel', 'The workbook has the readings but no statement for this homeowner. Check by hand.'),
    'not_in_excel': ('Not in the workbook', 'The system has a reading of this month; the workbook has no row for it.'),
    'not_in_system': ('Not in the system', 'No reading of this month in the system for this account number.'),
    'same': ('Same', ''),
}
TEN_CUBIC_LIMIT = 10  # the board's newer rule: the minimum covers 0 to 10 m³ (Jorell, 2026-12-04)
OTHER_TYPE = {'residential': 'commercial', 'commercial': 'residential'}


@dataclass
class Finding:
    period: str
    phase: str
    account_no: str
    name: str
    excel_previous: Decimal = None
    excel_present: Decimal = None
    excel_category: str = ''
    excel_cents: int = None
    system: dict = None           # the line of `routes.phase_totals.month_lines`, or None
    verdict: str = 'same'
    why: str = ''
    trace: list = field(default_factory=list)

    @property
    def excel_used(self):
        return None if self.excel_previous is None or self.excel_present is None else self.excel_present - self.excel_previous

    @property
    def system_cents(self):
        return self.system['cents'] if self.system else None

    @property
    def difference(self):
        """System less Excel, when both have an amount."""
        if self.system_cents is None or self.excel_cents is None:
            return None
        return self.system_cents - self.excel_cents

    @property
    def is_same(self):
        return self.verdict == 'same'


def compare(books, system_lines, month_plans, every_plan):
    """Findings for every homeowner of the workbook's phases and months, on either side.

    `books`: parsed `importer.workbook.Workbook`s. `system_lines`: {(month, phase code): [phase_totals.month_lines dicts]}.
    `month_plans`: {month: rate plan row in force or None}. `every_plan`: every rate plan row, to recognise older rates."""
    findings = []
    for book in books:
        lines = {line['account_no']: line for line in system_lines.get((book.period, book.phase), [])}
        statements_by_row = _statements_by_row(book)
        seen = set()
        for row in book.rows:
            block = statements_by_row.get(row.sheet_row)
            billed_blind = (row.present == '' or row.previous == '') and _charges_this_month(block, book.period)
            if row.present == '' and row.previous == '' and not billed_blind:
                continue  # no meter, not connected: nothing to compare
            finding = Finding(book.period, book.phase, row.account_no, row.name,
                              excel_previous=as_number(row.previous), excel_present=as_number(row.present),
                              excel_category=row.category or _hint_category(block),
                              excel_cents=block.water_cents if block else None, system=lines.get(row.account_no))
            seen.add(row.account_no)
            finding.trace = _excel_trace(row, block) + _system_trace(finding.system)
            if billed_blind:
                finding.verdict, finding.why = 'excel_no_reading', _billed_blind_why(finding)
            else:
                finding.verdict, finding.why = _judge(finding, month_plans.get(book.period), every_plan)
            findings.append(finding)
        for account_no, line in lines.items():
            if account_no not in seen:
                findings.append(Finding(book.period, book.phase, account_no, line['name'], system=line, verdict='not_in_excel',
                                        why='The system has this homeowner\'s reading of the month; the workbook has no row with '
                                            'this account number.', trace=_system_trace(line)))
    return findings


def _statements_by_row(book):
    """{readings sheet row: this month's statement}. Linked the way Import Excel links them (the reading formula when the
    surname agrees, then name and meter, then a name used once), then by the bare formula for rows still without one. A
    statement typed by hand has no formula, so linking by formula alone called it 'No statement in Excel' (office, 2026-12-05)."""
    current = [block for block in book.blocks if block.is_current]
    by_row = {}
    for block, sheet_row, _ in batches.link_blocks(book.rows, current):
        if sheet_row:
            by_row.setdefault(sheet_row, block)
    for block in current:
        if block.link_row:
            by_row.setdefault(block.link_row, block)
    return by_row


def _charges_this_month(block, period):
    """The statement bills water for this very month. Old statements stay in the sheet with their old amounts (a
    homeowner disconnected in 2022 still shows its last bill), so the month covered must be the workbook's."""
    return block is not None and block.water_cents > 0 and block.covers == period


def _billed_blind_why(finding):
    month = statements.month_label(finding.period)
    system = (f' The system has {_pesos(finding.system_cents)}.' if finding.system_cents is not None else
              ' The system has no bill for it.')
    return f'Excel charged {_pesos(finding.excel_cents)} for {month} with no meter reading on the readings sheet.{system}'


def _judge(finding, month_plan, every_plan):
    line, excel = finding.system, finding.excel_cents
    if line is None:
        return 'not_in_system', ('No homeowner in the system matches this workbook row (name and meter, name and address, '
                                 'or the meter alone).' if not finding.account_no else
                                 f'No reading of {statements.month_label(finding.period)} in the system for {finding.account_no}.')
    if finding.excel_previous is None or finding.excel_present is None:
        return 'readings', 'A reading cell of the workbook row is empty or not a number.'
    system_previous, system_present = as_number(line['previous']), as_number(line['present'])
    if (system_previous, system_present) != (finding.excel_previous, finding.excel_present):
        return 'readings', (f'Excel {_m3(finding.excel_previous)} to {_m3(finding.excel_present)} ({_m3(finding.excel_used)} m³); the system '
                            f'{_m3(system_previous)} to {_m3(system_present)} ({_m3(line["used"])} m³).')
    if excel is None:
        return 'no_statement', 'The readings are on the readings sheet, but no statement of this month is linked to the row.'
    if line['cents'] is None:
        return 'no_amount', f"The system has no amount: {line['amount_from']}."
    if excel == line['cents']:
        return 'same', ''
    category, used = line['category'], line['used']
    month_cents = _amount(line, month_plan, category)
    other = OTHER_TYPE[category]
    if excel == _amount(line, month_plan, other):
        written = f" (written in Excel: {finding.excel_category})" if finding.excel_category else ''
        return 'type', (f'Excel charged it as {other}{written}; the system has it as {category} (type confirmed: {line["type_note"]}).')
    if used == 0 and excel == 0:
        return 'rule', f'0 m³: Excel charged nothing; the system charges the minimum, {_pesos(line["cents"])}.'
    if month_plan is not None and excel == _ten_cubic_minimum(used, billing.plan_config(month_plan), category):
        return 'rule', 'Excel used the minimum for 0 to 10 m³; the month\'s rates in the system have another 6 to 10 m³ minimum.'
    for plan in every_plan:
        if month_plan is not None and plan['id'] == month_plan['id']:
            continue
        for kind in (category, other):
            if excel == _amount(line, plan, kind):
                as_other = f', as {kind}' if kind != category else ''
                return 'excel_rates', (f"Excel follows the rates \"{plan['label']}\" (from {statements.long_date(plan['effective_from'])})"
                                       f'{as_other}. The month\'s rates give {_pesos(month_cents)}.')
    if line['is_bill'] and month_cents is not None and line['cents'] != month_cents and excel == month_cents:
        return 'bill_rates', (f"Excel follows the month's rates ({_pesos(month_cents)}); the system's {line['amount_from'].lower()} "
                              f"kept {_pesos(line['cents'])} ({line['rates']}).")
    return 'excel_error', (f'Excel\'s {_pesos(excel)} fits none of the rates in the system for {_m3(used)} m³ {category}; '
                           f'the month\'s rates give {_pesos(month_cents)}.')


def _amount(line, plan, category):
    if plan is None:
        return None
    try:
        return billing.calculate(line['previous'], line['present'], billing.plan_config(plan), category).water_cents
    except UserError:
        return None


def _ten_cubic_minimum(used, config, category):
    minimums, steps = billing.plan_rates(config, category)
    total = minimums[0]
    for index, rate_cents in enumerate(steps):
        above = used - (TEN_CUBIC_LIMIT + billing.STEP_WIDTH * index)
        qty = max(Decimal(0), above if index == len(steps) - 1 else min(above, billing.STEP_WIDTH))
        total += billing.round_half_up(qty * rate_cents)
    return total


def _excel_trace(row, block):
    where = [f'Excel: readings sheet row {row.sheet_row}']
    if block:
        where.append(f'Excel: statement on sheet "{block.sheet}", row {block.sheet_row}')
    return where


def _system_trace(line):
    if line is None:
        return []
    trace = [f"System amount: {line['amount_from']}", f"System readings: {line['reading_from']}"]
    if line['rates']:
        trace.append(f"System rates: {line['rates']}")
    if line['statement_no']:
        trace.append(f"System statement {line['statement_no']}")
    return trace


def _hint_category(block):
    hint = (block.category_hint if block else '').strip().upper()
    return {'RESIDENTIAL': 'residential', 'R': 'residential', 'COMMERCIAL': 'commercial', 'C': 'commercial'}.get(hint, '')


def as_number(value):
    try:
        return Decimal(str(value)) if str(value).strip() != '' else None
    except InvalidOperation:
        return None


def _m3(value):
    return '' if value is None else f'{value.normalize():f}' if value == value.to_integral() else f'{value:f}'


def _pesos(cents):
    return '—' if cents is None else f'₱{cents / 100:,.2f}'


# --- summary and the workbook the office downloads --------------------------------------------------------------

def totals(findings):
    """[(month, phase, homeowners, Excel m³, system m³, Excel amount, system amount)]: the office's per-phase totals on both
    sides, each side counting only what it has."""
    groups = {}
    for finding in findings:
        group = groups.setdefault((finding.period, finding.phase), [0, Decimal(0), Decimal(0), 0, 0])
        group[0] += 1
        group[1] += finding.excel_used or 0
        group[2] += finding.system['used'] if finding.system else 0
        group[3] += finding.excel_cents or 0
        group[4] += finding.system_cents or 0
    return [(period, phase, *group) for (period, phase), group in sorted(groups.items())]


def summary(findings):
    """[(verdict, homeowners, Excel total, system total)] in the order of VERDICTS, verdicts with nobody left out."""
    groups = {}
    for finding in findings:
        group = groups.setdefault(finding.verdict, [0, 0, 0])
        group[0] += 1
        group[1] += finding.excel_cents or 0
        group[2] += finding.system_cents or 0
    return [(verdict, *groups[verdict]) for verdict in VERDICTS if verdict in groups]


HEADERS = ['Month', 'Phase', 'Account no.', 'Homeowner', 'Excel previous', 'Excel present', 'Excel m3', 'Excel type', 'Excel amount',
           'System previous', 'System present', 'System m3', 'System type', 'System amount', 'Difference (system less Excel)',
           'Verdict', 'Why', 'What to do', 'Where the figures come from']
WIDTHS = (15, 7, 12, 30, 10, 10, 9, 12, 13, 10, 10, 9, 12, 13, 16, 26, 60, 50, 80)


def workbook_bytes(findings):
    differ = [finding for finding in findings if not finding.is_same]
    return xlsx.workbook([
        xlsx.Sheet('Summary', _summary_rows(findings), widths=(30, 12, 16, 16, 16, 60, 16, 16), frozen_rows=1),
        xlsx.Sheet('Differences', [_head()] + [_row(finding) for finding in differ], widths=WIDTHS, frozen_rows=1),
        xlsx.Sheet('Every homeowner', [_head()] + [_row(finding) for finding in findings], widths=WIDTHS, frozen_rows=1),
    ])


def _head():
    return [xlsx.Cell(text, 'head') for text in HEADERS]


def _money(cents):
    return None if cents is None else xlsx.Cell(Decimal(cents) / 100, 'money')


def _quantity(value):
    return None if value is None else xlsx.Cell(value)


def _row(finding):
    line = finding.system or {}
    label, action = VERDICTS[finding.verdict]
    return [statements.month_label(finding.period), finding.phase, finding.account_no, finding.name,
            _quantity(finding.excel_previous), _quantity(finding.excel_present), _quantity(finding.excel_used),
            finding.excel_category.title(), _money(finding.excel_cents),
            _quantity(as_number(line.get('previous'))), _quantity(as_number(line.get('present'))), _quantity(line.get('used')),
            line.get('category', '').title(), _money(finding.system_cents), _money(finding.difference),
            label if finding.is_same else xlsx.Cell(label, 'red'), finding.why, action, '; '.join(finding.trace)]


def _summary_rows(findings):
    rows = [[xlsx.Cell(text, 'head') for text in ('Month', 'Phase', 'Homeowners', 'Excel m3', 'System m3', 'Excel total', 'System total',
                                                    'Difference')]]
    for period, phase, count, excel_m3, system_m3, excel, system in totals(findings):
        rows.append([statements.month_label(period), phase, count, xlsx.Cell(excel_m3), xlsx.Cell(system_m3), _money(excel),
                     _money(system), _money(system - excel)])
    rows += [[], [xlsx.Cell(text, 'head') for text in ('Verdict', 'Homeowners', 'Excel total', 'System total', 'Difference', 'What to do')]]
    for verdict, count, excel, system in summary(findings):
        label, action = VERDICTS[verdict]
        rows.append([label, count, _money(excel), _money(system), _money(system - excel), action])
    excel_total = sum(finding.excel_cents or 0 for finding in findings)
    system_total = sum(finding.system_cents or 0 for finding in findings)
    rows.append([xlsx.Cell('Total', 'total'), xlsx.Cell(len(findings), 'total'), xlsx.Cell(Decimal(excel_total) / 100, 'total_money'),
                 xlsx.Cell(Decimal(system_total) / 100, 'total_money'), xlsx.Cell(Decimal(system_total - excel_total) / 100, 'total_money')])
    rows += [[], ['Excel amount: the water charged on the homeowner\'s statement in the workbook.'],
             ['System amount: the homeowner\'s bill in the system (issued or draft), or the amount worked out from the system\'s '
              'readings with the month\'s rates.'],
             ['The verdict is the first explanation that fits; "Excel amount fits no rate" is left when nothing else does.']]
    return rows
