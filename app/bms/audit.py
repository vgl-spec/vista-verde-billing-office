"""The activity log: who did what, to which record, what changed and why (synced, append-only).

Every business action writes one entry through `log`. `describe` names the record in words at the time of writing, so
the entry still reads right after a homeowner is renamed or a bill is cancelled. The reason is the one typed on the
form being saved (http.py puts it in `typed_reason` for the length of the request) unless the caller passes its own.
bms/activity.py turns entries into sentences and bms/undo.py takes an entry back.
"""
import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date

from . import db

LOG_NO_PREFIX = 'LOG-'
LOG_NO_DIGITS = 8

_typed_reason = ContextVar('typed_reason', default='')


@contextmanager
def typed_reason(text):
    """The reason or remarks typed on the form being saved: every entry written inside carries it."""
    token = _typed_reason.set(text)
    try:
        yield
    finally:
        _typed_reason.reset(token)


def actor_id(user):
    """`user` is a session user dict, or None for system actions (startup, importer, sync)."""
    return user['id'] if user else None


def log(c, user, action, entity, entity_id, before=None, after=None, *, reason='', reverts_id=None):
    """Write one entry and return its id. `reverts_id` is the entry this one undoes (unique: undone once)."""
    record, account_id = describe(c, entity, str(entity_id))
    return c.insert('audit_log', {
        'at': db.now(),
        'user_id': actor_id(user),
        'action': action,
        'entity': entity,
        'entity_id': str(entity_id),
        'before': _dump(before),
        'after': _dump(after),
        'reason': reason or _typed_reason.get(),
        'record': record,
        'account_id': account_id,
        'reverts_id': reverts_id,
    })


def log_no(entry_id):
    """The number staff quote: 'LOG-4F9A21C0' (the first digits of the entry's id)."""
    return LOG_NO_PREFIX + entry_id[:LOG_NO_DIGITS].upper()


def _dump(snapshot):
    return None if snapshot is None else json.dumps(snapshot, sort_keys=True, default=str)


# --- naming the record -------------------------------------------------------------------------------------

def describe(c, entity, entity_id):
    """(the record in words, the homeowner it concerns or None) as they are now."""
    reader = _READERS.get(entity)
    found = reader(c, entity_id) if reader else None
    return found or (_FIXED_NAMES.get((entity, entity_id)) or '', None)


def _homeowner(row):
    return f"{row['account_no']} {row['name']}"


def _account(c, entity_id):
    row = c.one('SELECT id, account_no, name FROM accounts WHERE id = ?', (entity_id,))
    return (_homeowner(row), row['id']) if row else None


def _payment(c, entity_id):
    row = c.one('SELECT p.receipt_type, p.receipt_no, p.payer_name, a.id, a.account_no, a.name FROM payments p '
                'JOIN accounts a ON a.id = p.account_id WHERE p.id = ?', (entity_id,))
    return (f"{row['receipt_type']} {row['receipt_no']} of {row['payer_name'] or _homeowner(row)}", None if row['payer_name'] else row['id']) if row else None


def _bill(c, entity_id):
    row = c.one('SELECT b.statement_no, b.period, a.id, a.account_no, a.name FROM bills b '
                'JOIN accounts a ON a.id = b.account_id WHERE b.id = ?', (entity_id,))
    if not row:
        return None
    number = 'draft bill' if row['statement_no'].startswith('DRAFT-') else f"bill {row['statement_no']}"
    return f"{_month(row['period'])} {number} of {_homeowner(row)}", row['id']


def _reading(c, entity_id):
    row = c.one('SELECT r.period, a.id, a.account_no, a.name FROM readings r JOIN accounts a ON a.id = r.account_id '
                'WHERE r.id = ?', (entity_id,))
    return (f"{_month(row['period'])} reading of {_homeowner(row)}", row['id']) if row else None


def _user(c, entity_id):
    row = c.one('SELECT username, display_name FROM users WHERE id = ?', (entity_id,))
    return (f"{row['display_name']} ({row['username']})", None) if row else None


def _cash_drawer(c, entity_id):
    day = c.scalar('SELECT business_date FROM cash_drawers WHERE id = ?', (entity_id,))
    return (f'Cash drawer of {_day(day)}', None) if day else None


def _deposit(c, entity_id):
    row = c.one('SELECT business_date, fund FROM deposit_counts WHERE id = ?', (entity_id,))
    return (f"Cash for the bank, {row['fund'].replace('_', ' ')}, {_day(row['business_date'])}", None) if row else None


def _cashbook(c, entity_id):
    row = c.one('SELECT receipt_type, receipt_no FROM cashbook_rows WHERE id = ?', (entity_id,))
    return (f"Workbook receipt {row['receipt_type']} {row['receipt_no']}", None) if row else ('Cashier workbook', None)


def _cash_out(c, entity_id):
    row = c.one('SELECT kind, source, voucher_no, paid_to FROM cash_outs WHERE id = ?', (entity_id,))
    if not row:
        return None
    kind = 'Refund' if row['kind'] == 'refund' else 'Petty cash voucher' if row['source'] == 'petty' else 'Cash/check voucher'
    return f"{kind} {'PCV' if row['source'] == 'petty' else 'CV'} {row['voucher_no']} to {row['paid_to']}", None


def _petty_replenishment(c, entity_id):
    number = c.scalar('SELECT report_no FROM petty_replenishments WHERE id = ?', (entity_id,))
    return (f'Petty cash replenishment report {number}', None) if number else None


def _gate_collection(c, entity_id):
    day = c.scalar('SELECT business_date FROM gate_collections WHERE id = ?', (entity_id,))
    return (f'Gate collection of {db.spoken_date(date.fromisoformat(day))}', None) if day else None


def _cashier_note(c, entity_id):
    words = c.scalar('SELECT words FROM cashier_notes WHERE id = ?', (entity_id,))
    return (f'Note: {words}', None) if words else None


def _spoiled_receipt(c, entity_id):
    row = c.one('SELECT receipt_type, receipt_no FROM spoiled_receipts WHERE id = ?', (entity_id,))
    return (f"Spoiled receipt {row['receipt_type']} {row['receipt_no']}", None) if row else None


def _rate_plan(c, entity_id):
    label = c.scalar('SELECT label FROM rate_plans WHERE id = ?', (entity_id,))
    return (f'Water rates: {label}', None) if label else None


def _import_batch(c, entity_id):
    row = c.one('SELECT filename, phase FROM import_batches WHERE id = ?', (entity_id,))
    return (f"Phase {row['phase']} workbook {row['filename']}", None) if row else None


def _alert(c, entity_id):
    title = c.scalar('SELECT title FROM alerts WHERE id = ?', (entity_id,))
    return (title, None) if title else None


def _period(c, entity_id):
    return f'Billing month {_month(entity_id)}', None


def _setting(c, entity_id):
    kind, _, rest = entity_id.partition(':')
    if kind == 'bulk_water':
        return f'Maynilad bill of {_month(rest)}', None
    if kind == 'phase_areas':
        return f"Areas of {c.scalar('SELECT name FROM phases WHERE id = ?', (rest,)) or 'a phase'}", None
    if kind == 'morning_cut':
        return f'Transmittal cut-off of {_day(rest)}', None
    if entity_id.startswith('receipt_form_'):
        return f'Receipt printing ({entity_id[len("receipt_form_"):]})', None
    return _FIXED_NAMES.get(('settings', entity_id), entity_id), None


def _export(c, entity_id):
    return f'{entity_id.title()} list', None


def _sync_node(c, entity_id):
    name = c.scalar('SELECT name FROM sync_nodes WHERE node_id = ?', (entity_id,))
    return (f'Office computer {name}', None) if name else None


_READERS = {
    'account': _account, 'payment': _payment, 'bill': _bill, 'reading': _reading, 'user': _user, 'cash_drawer': _cash_drawer,
    'deposit': _deposit, 'cashbook': _cashbook, 'cashier_note': _cashier_note, 'cash_out': _cash_out, 'spoiled_receipt': _spoiled_receipt,
    'gate_collection': _gate_collection, 'petty_replenishment': _petty_replenishment,
    'rate_plan': _rate_plan, 'import_batch': _import_batch, 'alert': _alert, 'period': _period, 'setting': _setting,
    'settings': _setting, 'export': _export, 'sync_node': _sync_node,
}
_FIXED_NAMES = {
    ('settings', 'office'): 'Office settings', ('settings', 'current_period'): 'Billing month',
    ('settings', 'petty_cash'): 'Petty cash fund',
    ('database', 'backup'): 'Whole database', ('database', 'lists'): 'All lists', ('database', 'copies'): 'Copies on the main computer',
    ('sync', 'consent'): 'Sync', ('sync', 'hub'): 'Online server connection',
}


def _month(period):
    from .statements import month_label   # statements imports modules that log: not at the top
    return month_label(period)


def _day(iso_day):
    from .statements import long_date
    return long_date(iso_day)
