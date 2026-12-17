"""Monthly dues paid before the system (office visit, 2026-12-05): homeowners who paid their dues ahead in the Excel days were
charged the same months again on their statements, because the system only knew dues paid at its own cashier.

Each homeowner can carry the billing month whose dues were the last paid that way (`accounts.dues_prepaid_through`, the
ledger's month: November collects October's dues). Statements (`cycle.dues_paid_ahead`) and the cashier
(`cashier.charged_dues_periods`) count every month up to it as paid.

The months come from the office's own files, read here and never saved: the Monthly Due Payers list ("MONTHS COVERED":
"JAN 2026 - DEC 2026") and the SOA statements ("PAID UNTIL FEB 2027"). Both are free text, so what is read is only a
suggestion: a person checks every month before the batch is saved (owner, 2026-12-05). Saving takes back the dues that
statements already charged for the covered months; dues charged by a receipt in the system are never touched."""
import difflib
import io
import re
from dataclasses import dataclass, field

from . import UserError, audit, billing, cashier, ledger, receipts, statements
from .importer import workbook

SOURCE_LIST = 'Monthly Due Payers list'
SOURCE_SOA = 'SOA statement'
MAX_MONTHS_AHEAD = 36             # a month further ahead than this is a typing slip, never a real advance
MAX_NOTE = 300
MAX_STATEMENT_ROWS = 60           # rows read below a statement's NAME cell, past its last line
_MONTH_NUMBERS = {'JAN': 1, 'FEB': 2, 'MAR': 3, 'APR': 4, 'MAY': 5, 'JUN': 6, 'JUL': 7, 'AUG': 8, 'SEP': 9, 'OCT': 10, 'NOV': 11, 'DEC': 12}
_MONTH = re.compile(r'\b(JAN(?:UARY)?|FEB(?:RUARY)?|MAR(?:CH)?|APR(?:IL)?|MAY|JUNE?|JULY?|AUG(?:UST)?|SEPT?(?:EMBER)?|OCT(?:OBER)?'
                    r'|NOV(?:EMBER)?|DEC(?:EMBER)?)\b\.?\s*,?\s*(\d{4})?', re.IGNORECASE)
_PAID_UNTIL = re.compile(r'PAID\s*(?:UNTIL|TILL|UP\s*TO|THRU|THROUGH)\b(.*)', re.IGNORECASE)
_COVERED_HEADING = 'MONTHS COVERED'


@dataclass(frozen=True)
class Found:
    """One line of an office file that names how far a homeowner's dues are paid."""
    source: str
    where: str            # sheet and row of `file`, for the person checking
    phase: str
    account_no: str       # '' on the Monthly Due Payers list (it has none)
    name: str
    text: str             # the months as written
    until: str            # the last dues month paid (YYYY-MM), '' when the text cannot be read
    is_year_guessed: bool = False
    paid_on: str = ''
    receipt: str = ''
    file: str = ''


@dataclass
class Suggestion:
    account: dict
    found: list
    until: str = ''       # dues month suggested (YYYY-MM), '' when nothing could be read
    notes: list = field(default_factory=list)
    take_back: list = field(default_factory=list)   # [{'id', 'period', 'amount_cents'}] for `until`
    is_ticked: bool = True


@dataclass
class Newcomer:
    """A person on the office's files whom no homeowner matched (office, 2026-12-12): someone who pays monthly dues only and
    was never in the water workbooks, or a homeowner written another way. A person adds them as a new homeowner with
    monthly dues only, or chooses the homeowner they are."""
    phase: str
    name: str
    found: list
    until: str = ''      # the latest dues month the lines name, '' when none can be read
    is_old: bool = False  # paid only for months before the system's first statement: likely moved away, never ticked


# --- reading the office's files --------------------------------------------------------------------------------

def read_file(data, filename, dues_cents):
    """[Found] from one upload: a Monthly Due Payers list (any sheet with a MONTHS COVERED column) or an SOA workbook."""
    import openpyxl
    try:
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as error:  # a damaged package is the person's file, not a server fault
        raise UserError(f'{filename}: the workbook cannot be opened ({type(error).__name__}).') from None
    try:
        found = _read_payers_list(book, filename)
        if found is not None:
            return found
        return _read_statements(book, data, filename, dues_cents)
    finally:
        book.close()  # read_only keeps the file open until closed (lessons, 2026-12-03)


def _read_payers_list(book, filename):
    found, has_list = [], False
    for sheet in book.worksheets:
        rows = sheet.iter_rows(values_only=True)
        columns = None
        for number, row in enumerate(rows, start=1):
            texts = [str(value).strip().upper() if value is not None else '' for value in row]
            if columns is None:
                if _COVERED_HEADING in texts:
                    columns = {heading: texts.index(heading) for heading in texts if heading}
                    has_list = True
                if number > 15 and columns is None:
                    break
                continue
            name, covered = _cell(row, columns.get('NAME')), _cell(row, columns.get(_COVERED_HEADING))
            if not name or not covered:
                continue
            until, guessed = covered_until(covered)
            phase = _cell(row, columns.get('PHASE')) or sheet.title.upper().replace('PHASE', '').strip()
            found.append(Found(SOURCE_LIST, f'sheet "{sheet.title}", row {number}', _phase_code(phase), '', name, covered,
                               until, guessed, paid_on=_cell(row, columns.get('DATE OF PAYMENT')), receipt=_cell(row, columns.get('OR #')), file=filename))
    return found if has_list else None


def _read_statements(book, data, filename, dues_cents):
    """Every current statement of the SOA workbook whose lines say PAID UNTIL / TILL: the text is read across the whole
    row, because some sheets put the month and the year in cells of their own ("PAID UNTIL FEB | 2027")."""
    books = workbook.parse(data, dues_cents)
    sheets = {name.strip().upper(): name for name in book.sheetnames}
    found = []
    for parsed in books:
        account_of_row = {row.sheet_row: row for row in parsed.rows}
        by_sheet = {}
        for block in parsed.blocks:
            if block.is_current:
                by_sheet.setdefault(block.sheet, []).append(block)
        statement_month = statements.dues_month(parsed.period)
        for sheet_name, blocks in by_sheet.items():
            blocks.sort(key=lambda block: block.sheet_row)
            starts = [block.sheet_row for block in blocks]
            sheet = book[sheets.get(sheet_name.strip().upper(), sheet_name)]
            owner = 0
            for number, row in enumerate(sheet.iter_rows(min_row=starts[0], max_row=starts[-1] + MAX_STATEMENT_ROWS, values_only=True),
                                         start=starts[0]):
                while owner + 1 < len(starts) and starts[owner + 1] <= number:
                    owner += 1
                line = ' '.join(str(value).strip() for value in row if value is not None and str(value).strip())
                match = _PAID_UNTIL.search(line)
                if not match:
                    continue
                block = blocks[owner]
                meter_row = account_of_row.get(block.link_row)
                until, guessed = paid_until(match.group(1), statement_month)
                found.append(Found(SOURCE_SOA, f'sheet "{sheet_name}", row {number}', parsed.phase,
                                   meter_row.account_no if meter_row else '', block.name, line[match.start():][:120], until, guessed, file=filename))
    return found


def covered_until(text):
    """('YYYY-MM', year guessed) for the last month of "JAN 2026 - DEC 2026" / "JUL . 2025 - AUG. 2026"; ('', False) when
    no month with a year can be read. A last month without a year takes the year of the month before it, or the next. A
    range never ends before it starts: "NOV 2026 - OCT 2026" is a slip for OCT 2027 (office, SI 102033), so that year is
    guessed the same way."""
    months = [(_MONTH_NUMBERS[name[:3].upper()], int(year) if year else None) for name, year in _MONTH.findall(text)]
    if not months:
        return '', False
    month, year = months[-1]
    earlier = [(m, y) for m, y in months[:-1] if y]
    if year and not (earlier and (year, month) < earlier[-1][::-1]):
        return f'{year:04d}-{month:02d}', False
    if not earlier:
        return '', False
    start_month, start_year = earlier[-1]
    return f'{start_year + (1 if month < start_month else 0):04d}-{month:02d}', True


def paid_until(text, statement_month):
    """('YYYY-MM', year guessed) for the text after PAID UNTIL on a statement of dues month `statement_month`. Without a
    year it is the first such month from the statement's month on: "PAID TILL SEPT." on November's statement (October's
    dues) is September of next year."""
    match = _MONTH.search(text)
    if not match:
        return '', False
    month = _MONTH_NUMBERS[match.group(1)[:3].upper()]
    if match.group(2):
        return f'{int(match.group(2)):04d}-{month:02d}', False
    year = int(statement_month[:4])
    if month < int(statement_month[5:]):
        year += 1
    return f'{year:04d}-{month:02d}', True


def _cell(row, index):
    if index is None or index >= len(row) or row[index] is None:
        return ''
    value = row[index]
    if hasattr(value, 'strftime'):
        return statements.long_date(value.strftime('%Y-%m-%d'))
    return str(value).strip()


def _phase_code(value):
    """'1D', 'PHASE 1D', 'PH2', '2.0' -> the code the phases table uses."""
    text = re.sub(r'\s+', '', str(value).strip().upper())
    text = text[:-2] if text.endswith('.0') else text
    return re.sub(r'^(PHASE|PH)', '', text)


# --- matching and suggesting -------------------------------------------------------------------------------------

def suggest(c, found):
    """([Suggestion] one per homeowner, [Newcomer] one per person no homeowner matched). SOA lines match by account
    number. List lines match by name within the phase: the same name, else the same words in another order, else every
    word of the list's name in the system's (a middle name the list leaves out); a name that fits two homeowners matches
    neither. Each homeowner says whether the HOA gives them water and how many readings they have, so the person sees
    who pays water and who pays monthly dues only."""
    accounts = c.all("SELECT a.id, a.account_no, a.name, a.dues_prepaid_through, a.dues_prepaid_note, p.code AS phase, "
                     f"CASE WHEN {billing.HAS_WATER} THEN 1 ELSE 0 END AS on_water, "
                     "(SELECT COUNT(*) FROM readings r WHERE r.account_id = a.id) AS readings "
                     "FROM accounts a LEFT JOIN phases p ON p.id = a.phase_id WHERE a.is_hidden = 0 AND a.archived_status = ''")
    by_number = {account['account_no']: account for account in accounts}
    in_phase = {}
    for account in accounts:
        in_phase.setdefault(account['phase'] or '', []).append(account)
    grouped, unmatched = {}, {}
    first_month = _first_statement_month(c)
    for line in found:
        account, how = (by_number.get(line.account_no), '') if line.account_no else _match_name(line, in_phase.get(line.phase, []))
        if account is None:
            unmatched.setdefault((line.phase, workbook.normalize_name(line.name)), []).append(line)
        else:
            grouped.setdefault(account['id'], (account, [], set()))[1].append(line)
            grouped[account['id']][2].add(how)
    handled = _already_handled(c, grouped)
    suggestions = [_suggestion(c, dict(account), lines, first_month, hows, handled.get(account['id'], ()))
                   for account, lines, hows in grouped.values()]
    suggestions.sort(key=lambda s: (not s.is_ticked, s.account['account_no']))
    newcomers = [_newcomer(lines, first_month) for lines in unmatched.values()]
    newcomers.sort(key=lambda n: (n.is_old, n.phase, workbook.normalize_name(n.name)))
    return suggestions, newcomers


def _newcomer(lines, first_month):
    until = max((line.until for line in lines if line.until), default='')
    return Newcomer(lines[0].phase, lines[0].name.strip(), lines, until, is_old=bool(until) and to_period(until) < first_month)


MATCH_WORDS, MATCH_SOME_WORDS = 'words', 'some words'


def _match_name(line, accounts):
    """(account, how) for a list line within its phase, (None, '') when no single homeowner fits."""
    for how, fits in (('', lambda mine, theirs: mine == theirs),
                      (MATCH_WORDS, lambda mine, theirs: sorted(name_words(mine)) == sorted(name_words(theirs))),
                      (MATCH_SOME_WORDS, lambda mine, theirs: len(name_words(mine)) >= 2 and set(name_words(mine)) <= set(name_words(theirs)))):
        mine = workbook.normalize_name(line.name)
        same = [account for account in accounts if fits(mine, workbook.normalize_name(account['name']))]
        if len(same) == 1:
            return same[0], how
        if same:
            return None, ''   # two homeowners fit: a person chooses
    return None, ''


def name_words(name):
    return re.sub(r'[^A-ZÑ ]', ' ', name.upper()).split()


def closeness(name, other):
    """0..1, how alike two names are with the word order ignored: puts the likely homeowner first in a list to choose from."""
    return difflib.SequenceMatcher(None, ' '.join(sorted(name_words(name))), ' '.join(sorted(name_words(other)))).ratio()


def _already_handled(c, grouped):
    """{account id: [note]} for homeowners whose paid-ahead dues the office already put in the system another way: the
    list's own receipt typed at the cashier, or dues taken off by hand. Saving such a homeowner again would take back dues
    that money already paid, a free month (office records, 2026-12-17: 10 typed receipts and 2 hand corrections). A few
    batched queries for the whole list, never one per homeowner."""
    owners_of_number = {}   # every written form of a list receipt number -> the homeowners whose lines name it
    for account_id, (_, lines, _) in grouped.items():
        for line in lines:
            digits = re.sub(r'\D', '', line.receipt)
            for form in cashier.number_forms(digits) if digits else ():
                owners_of_number.setdefault(form, set()).add(account_id)
    notes = {}
    papers = tuple(receipts.RECEIPT_TYPES)   # named so the lookup uses the (receipt_type, receipt_no) index
    for chunk in _chunks(sorted(owners_of_number)):
        for row in c.all("SELECT account_id, receipt_type, receipt_no, paid_on FROM payments WHERE status = 'posted' "
                         f"AND receipt_type IN ({_marks(papers)}) AND receipt_no IN ({_marks(chunk)})", (*papers, *chunk)):
            if row['account_id'] in owners_of_number[row['receipt_no']]:
                notes.setdefault(row['account_id'], []).append(
                    f"The list's receipt is already in the system ({row['receipt_type']} {row['receipt_no']}, "
                    f"{statements.long_date(row['paid_on'])}): its months may be paid already. Ticked, it takes back dues "
                    'that money paid. Look at the homeowner first.')
    for chunk in _chunks(sorted(grouped)):
        for row in c.all("SELECT l.account_id, l.memo FROM ledger_entries l WHERE l.kind = 'adjustment' AND l.applies_to = 'dues' "
                         f"AND l.amount_cents < 0 AND l.account_id IN ({_marks(chunk)}) "
                         'AND NOT EXISTS (SELECT 1 FROM ledger_entries r WHERE r.reverses_id = l.id)', chunk):
            notes.setdefault(row['account_id'], []).append(
                f'Dues were already taken off by hand ("{row["memo"]}"). Ticked, they come off twice. Look at the homeowner first.')
    return notes


def _chunks(values, size=500):
    """Slices small enough for one IN (...) list on every database the app runs on."""
    return [values[start:start + size] for start in range(0, len(values), size)]


def _marks(values):
    return ', '.join('?' * len(values))


def _suggestion(c, account, lines, first_month, hows=frozenset(), handled=()):
    readable = sorted({line.until for line in lines if line.until})
    suggestion = Suggestion(account, lines, until=readable[-1] if readable else '')
    if not readable:
        suggestion.notes.append('The months cannot be read: type the last month paid, or leave it unticked.')
        suggestion.is_ticked = False
    if len(readable) > 1:
        suggestion.notes.append('The files name different months: the latest is suggested.')
    if MATCH_SOME_WORDS in hows:
        suggestion.notes.append('The name on the list is shorter than in the system: check it is this homeowner.')
        suggestion.is_ticked = False
    elif MATCH_WORDS in hows:
        suggestion.notes.append('The name on the list is written in another order: check it.')
    if any(line.is_year_guessed and line.until == suggestion.until for line in lines):
        suggestion.notes.append('The year is not written: check it.')
    now = account['dues_prepaid_through']
    if suggestion.until and now and to_period(suggestion.until) <= now:
        suggestion.notes.append(f'Already set: paid until {month_words(now)}.')
        suggestion.is_ticked = False
    elif suggestion.until and to_period(suggestion.until) < first_month:
        suggestion.notes.append(f'Ends before {statements.month_label(statements.dues_month(first_month))}, the first month the system '
                                'charged: nothing changes.')
        suggestion.is_ticked = False
    if account.get('on_water') and not account.get('readings'):
        suggestion.notes.append('No meter reading in the system: if the HOA gives this homeowner no water, set "Water from the '
                                'HOA" to No on their page.')
    if handled:
        suggestion.notes += handled
        suggestion.is_ticked = False
    if suggestion.until:
        suggestion.take_back = charges_to_take_back(c, account['id'], to_period(suggestion.until))
    if suggestion.take_back:
        open_ids = {charge.entry_id for charge in ledger.aging(c, account['id']).open_charges}
        paid = [charge for charge in suggestion.take_back if charge['id'] not in open_ids]
        if paid:
            suggestion.notes.append(f'{len(paid):,} of the dues it takes back {"were" if len(paid) != 1 else "was"} already paid: the '
                                    'homeowner keeps that money as dues credit for a later month.')
    return suggestion


def _first_statement_month(c):
    return c.scalar("SELECT MIN(period) FROM bills WHERE status = 'issued'") or billing.current_period(c)


def to_period(dues_month):
    """The billing month that collects a dues month (the statement of November collects October's dues)."""
    return statements.add_months(dues_month, 1)


def month_words(period):
    """'2027-03' (billing month) -> 'February 2027', the dues month as the office names it."""
    return statements.month_label(statements.dues_month(period))


# --- saving ------------------------------------------------------------------------------------------------------

def charges_to_take_back(c, account_id, through):
    """Dues that statements charged for billing months up to `through` and that still stand: [{'id', 'period',
    'amount_cents'}]. Dues charged by a receipt in the system (payment_id set) are its own record and stay."""
    return c.all("SELECT l.id, l.period, l.amount_cents FROM ledger_entries l WHERE l.account_id = ? AND l.kind = 'dues' "
                 "AND l.bill_id IS NOT NULL AND l.payment_id IS NULL AND l.period <> '' AND l.period <= ? AND l.amount_cents > 0 "
                 'AND NOT EXISTS (SELECT 1 FROM ledger_entries r WHERE r.reverses_id = l.id) ORDER BY l.period', (account_id, through))


def check_through(c, through):
    """A billing month the office may save ('' clears it); UserError otherwise (fail closed)."""
    if through == '':
        return through
    if not billing.PERIOD_PATTERN.fullmatch(through or ''):
        raise UserError('Choose the last month of dues paid.')
    if through > statements.add_months(billing.current_period(c), MAX_MONTHS_AHEAD):
        raise UserError(f'{month_words(through)} is more than three years ahead. Check the month.')
    return through


def save(c, user, account_id, through, note, reason):
    """Set how far the homeowner's dues were paid before the system and take back the dues statements charged for those
    months. Returns the charges taken back ([] when nothing changed); None when the value was already this."""
    through = check_through(c, through)
    note = (note or '').strip()[:MAX_NOTE]
    account = c.one('SELECT id, account_no, name, dues_prepaid_through, dues_prepaid_note FROM accounts WHERE id = ? AND is_hidden = 0',
                    (account_id,))
    if account is None:
        raise UserError('That homeowner was not found.')
    if (account['dues_prepaid_through'], account['dues_prepaid_note']) == (through, note):
        return None
    # Conditional: two people saving the same homeowner at once change it once; the second finds the new value.
    if not c.update('accounts', account['id'], {'dues_prepaid_through': through, 'dues_prepaid_note': note},
                    only_if={'dues_prepaid_through': account['dues_prepaid_through']}):
        return None
    taken_back = charges_to_take_back(c, account['id'], through) if through else []
    memo = f'Dues paid before the system, until {month_words(through)}' if through else ''
    for charge in taken_back:
        ledger.reverse(c, charge['id'], f'{memo}: {reason}', user)
    audit.log(c, user, 'account.dues_prepaid', 'account', account['id'],
              {'paid_until': account['dues_prepaid_through'], 'from': account['dues_prepaid_note']},
              {'paid_until': through, 'from': note, 'taken_back': [{'period': ch['period'], 'cents': ch['amount_cents']} for ch in taken_back]},
              reason=reason)
    return taken_back


def prepaid_accounts(c):
    """Every homeowner with dues paid before the system, for the list on the page."""
    return c.all("SELECT a.id, a.account_no, a.name, a.dues_prepaid_through, a.dues_prepaid_note, p.code AS phase FROM accounts a "
                 "LEFT JOIN phases p ON p.id = a.phase_id WHERE a.dues_prepaid_through <> '' AND a.is_hidden = 0 ORDER BY a.account_no")

