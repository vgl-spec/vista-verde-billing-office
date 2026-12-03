"""Add the homeowners of a dues-only phase (Phase 2A) from the office's member list workbook.

The member list ("UPDATED LIST OF MEMBER AS OF FEBRUARY 2026.xlsx") has one sheet per phase with a serial number, Name and
Address. Phases with HOA water come in through Import Excel (their water workbooks); a dues-only phase has no water workbook,
so its homeowners come from this list (Jorell, 2026-12-03: a dues payment needs the homeowner's name). The workbook holds
resident personal data: it travels by USB only and nothing here prints a name or an address.

    python tools/load_members.py <member list .xlsx> [--phase 2A] [--dry-run]

Each member becomes an active homeowner with account number <phase>-<serial> (2A-0001 ...). Running it again adds only
members not there yet (same account number, or the same name at the same address), so a corrected list can be loaded later.
Refused, changing nothing, when the server is running, the phase is not a dues-only phase, or the sheet is not found.
"""
import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'app'))
sys.path.insert(0, str(ROOT / 'tools'))
DEFAULT_TARGET = ROOT / 'app' / 'data' / 'bms.sqlite3'
REASON = 'Added from the member list workbook'


class Refused(Exception):
    """A plain-language reason nothing was added."""


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('workbook', type=Path, help='the member list workbook (.xlsx) from the USB drive')
    parser.add_argument('--phase', default='2A', help='the dues-only phase whose sheet is read (default 2A)')
    parser.add_argument('--dry-run', action='store_true', help='count what would be added; change nothing')
    parser.add_argument('--target', type=Path, default=DEFAULT_TARGET, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        result = load(args.workbook.resolve(), args.phase.strip().upper(), args.target.resolve(), dry_run=args.dry_run)
    except Refused as reason:
        print(f'\n  NOT LOADED: {reason}\n  Nothing was changed.')
        return 1
    verb = 'Would add' if args.dry_run else 'Added'
    print(f"\n  {verb} {result['added']} homeowners to Phase {args.phase}; {result['already']} were already there. "
          f"{result['in_sheet']} members in the sheet.")
    return 0


def read_members(workbook_path, phase_code):
    """[(serial, name, address)] of the phase's sheet. Rows without a serial number (a repeated heading) are skipped."""
    import openpyxl
    try:
        book = openpyxl.load_workbook(workbook_path, read_only=True, data_only=True)
    except Exception as error:  # a damaged, old .xls or password-protected file: say so plainly
        raise Refused(f'the workbook could not be opened ({type(error).__name__}). Save it again as .xlsx in Excel.') from None
    try:  # read-only mode keeps the file open until closed: Windows could not move or delete it otherwise
        wanted = 'PH' + phase_code
        sheet = next((ws for ws in book.worksheets if _squeeze(ws.title).startswith(wanted)
                      and not _squeeze(ws.title)[len(wanted):len(wanted) + 1].isalnum()), None)
        if sheet is None:
            raise Refused(f'no sheet named "PH {phase_code}" in the workbook (sheets: {", ".join(ws.title for ws in book.worksheets)}).')
        rows = list(sheet.iter_rows(values_only=True))
    finally:
        book.close()
    heading = next((i for i, row in enumerate(rows) if any(_word(v) == 'NAME' for v in row)), None)
    if heading is None:
        raise Refused(f'sheet "{sheet.title}" has no "Name" heading.')
    columns = {_word(v): i for i, v in enumerate(rows[heading]) if _word(v)}
    if 'ADDRESS' not in columns or columns['NAME'] == 0:
        raise Refused(f'sheet "{sheet.title}" needs a serial number, a Name and an Address column.')
    name_at, address_at, serial_at = columns['NAME'], columns['ADDRESS'], columns['NAME'] - 1
    members = []
    for row in rows[heading + 1:]:
        serial, name = row[serial_at], _clean(row[name_at])
        if not isinstance(serial, int) or isinstance(serial, bool) or not name:
            continue
        members.append((serial, name, _clean(row[address_at])))
    if len({serial for serial, _, _ in members}) != len(members):
        raise Refused(f'sheet "{sheet.title}" uses a serial number twice; each member needs their own number.')
    return members


def load(workbook_path, phase_code, target, *, dry_run=False):
    from load_records import _server_running
    if _server_running():
        raise Refused('the billing server is running. Close its window, then try again.')
    members = read_members(workbook_path, phase_code)
    import bms
    from bms import audit, db
    bms.bootstrap({'BMS_DB': str(target)})  # brings the database up to this version (Phase 2A comes with migration 0615)
    try:
        with db.transaction() as c:
            added = _add_members(c, audit, db, phase_code, members)
            if dry_run:
                raise _DryRun(added)  # leaving the transaction by an exception rolls every insert back
    except _DryRun as counted:
        added = counted.added
    return {'added': added, 'already': len(members) - added, 'in_sheet': len(members)}


class _DryRun(Exception):
    def __init__(self, added):
        super().__init__(added)
        self.added = added


def _add_members(c, audit, db, phase_code, members):
    """Insert the members not there yet (same account number, or same name at the same address); return how many."""
    phase = c.one('SELECT id, dues_only FROM phases WHERE code = ?', (phase_code,))
    if phase is None or not phase['dues_only']:
        raise Refused(f'Phase {phase_code} is not a dues-only phase. Phases with HOA water come in through Import Excel.')
    known = c.all('SELECT account_no, name, address FROM accounts WHERE phase_id = ?', (phase['id'],))
    numbers = {row['account_no'] for row in known}
    people = {(_key(row['name']), _key(row['address'])) for row in known}
    added = 0
    for serial, name, address in members:
        account_no = f'{phase_code}-{serial:04d}'
        if account_no in numbers or (_key(name), _key(address)) in people:
            continue
        values = {'phase_id': phase['id'], 'account_no': account_no, 'name': name, 'address': address,
                  'category': 'residential', 'status': 'active'}
        account_id = c.insert('accounts', {**values, 'created_at': db.now(), 'updated_at': db.now()})
        audit.log(c, None, 'account.create', 'account', account_id, None, values, reason=REASON)  # undoable one by one
        numbers.add(account_no)
        people.add((_key(name), _key(address)))
        added += 1
    return added


def _squeeze(text):
    return re.sub(r'\s+', '', str(text or '')).upper()


def _word(value):
    return str(value).strip().upper() if isinstance(value, str) else ''


def _clean(value):
    return re.sub(r'\s+', ' ', str(value)).strip() if value is not None else ''


def _key(text):
    return re.sub(r'[^A-Z0-9]', '', str(text or '').upper())


if __name__ == '__main__':
    sys.exit(main())
