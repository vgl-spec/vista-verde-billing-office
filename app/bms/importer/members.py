"""Homeowners of a dues-only phase (Phase 2A) from the office's member list workbook.

The member list ("UPDATED LIST OF MEMBER AS OF FEBRUARY 2026.xlsx") has one sheet per phase with a serial number, Name and
Address. Phases with HOA water come in through Import Excel (their SOA workbooks); a dues-only phase has no water workbook,
so its homeowners come from this list (Jorell, 2026-12-03: a dues payment needs the homeowner's name). The office uploads it
on the Import Excel page; the list holds resident personal data, so it never travels with an update.

Each member becomes an active homeowner numbered <phase>-<serial> (2A-0001 ...). Members already there (same account
number, or the same name at the same address) are left alone, so the same or a corrected list can be uploaded again.
"""
import io
import re

from .. import UserError, audit, db

REASON = 'Added from the member list workbook'


def read_members(data, phase_code):
    """[(serial, name, address)] of the phase's sheet. Rows without a serial number (a repeated heading) are skipped."""
    import openpyxl
    try:
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:  # a damaged file Excel still calls .xlsx: say so plainly, never a 500
        raise UserError('The workbook could not be read. Open it in Excel, save it again as .xlsx, and upload that.') from None
    try:  # read-only mode keeps the workbook open until closed
        wanted = 'PH' + phase_code
        sheet = next((ws for ws in book.worksheets if _squeeze(ws.title).startswith(wanted)
                      and not _squeeze(ws.title)[len(wanted):len(wanted) + 1].isalnum()), None)
        if sheet is None:
            raise UserError(f'No sheet named "PH {phase_code}" in this workbook (its sheets: '
                            f'{", ".join(ws.title for ws in book.worksheets)[:300]}).')
        rows = list(sheet.iter_rows(values_only=True))
    finally:
        book.close()
    heading = next((i for i, row in enumerate(rows) if any(_word(v) == 'NAME' for v in row)), None)
    if heading is None:
        raise UserError(f'Sheet "{sheet.title}" has no "Name" heading.')
    columns = {_word(v): i for i, v in enumerate(rows[heading]) if _word(v)}
    if 'ADDRESS' not in columns or columns['NAME'] == 0:
        raise UserError(f'Sheet "{sheet.title}" needs a number column, then Name and Address.')
    name_at, address_at, serial_at = columns['NAME'], columns['ADDRESS'], columns['NAME'] - 1
    members = []
    for row in rows[heading + 1:]:
        serial, name = row[serial_at], _clean(row[name_at])
        if not isinstance(serial, int) or isinstance(serial, bool) or not name:
            continue
        members.append((serial, name[:120], _clean(row[address_at])[:200]))
    if not members:
        raise UserError(f'Sheet "{sheet.title}" has no members under its Name heading.')
    if len({serial for serial, _, _ in members}) != len(members):
        raise UserError(f'Sheet "{sheet.title}" uses a number twice; each member needs their own number.')
    return members


def add_members(c, user, phase_code, members):
    """Add the members not there yet; return how many were added. Only a dues-only phase takes a member list."""
    phase = c.one('SELECT id, name, dues_only FROM phases WHERE code = ?', (phase_code,))
    if phase is None or not phase['dues_only']:
        raise UserError(f'Phase {phase_code} has HOA water: its homeowners come in through Import Excel with its SOA workbook.')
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
        account_id = c.insert('accounts', {**values, 'created_at': db.now(), 'updated_at': db.now(),
                                           'updated_by': user['id'] if user else None})
        audit.log(c, user, 'account.create', 'account', account_id, None, values, reason=REASON)  # undoable one by one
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
