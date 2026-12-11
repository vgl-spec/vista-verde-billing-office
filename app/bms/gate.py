"""The guards' gate collection (Jorell, 2026-12-11): one amount a day, entered by the admin, never taken at the cashier.

It is not a receipt and not drawer money: it is listed for the day and carried onto the transmittal slip to the bank. A
wrong amount is voided (with the reason) and entered again; the day keeps at most one standing amount
(unique index gate_collections_day), so a double press or two admins at once never count a day twice.
"""
from . import UserError, audit, db
from .money import format_pesos

MAX_NOTE = 200
COLUMNS = ('g.id, g.business_date, g.amount_cents, g.note, g.status, g.created_by, g.created_at, g.void_reason, g.voided_by, '
           'g.voided_at')


def record(c, user, *, day, amount_cents, note=''):
    """Enter one day's gate collection; returns its id."""
    if day > db.today():
        raise UserError('The date cannot be in the future.')
    if amount_cents <= 0:
        raise UserError('The amount must be more than zero.')
    standing = on_day(c, day)
    if standing:
        raise UserError(f'{format_pesos(standing["amount_cents"])} is already entered for that day. To change it, void it '
                        'below with the reason, then enter the right amount.')
    try:
        gate_id = c.insert('gate_collections', {'business_date': day, 'amount_cents': amount_cents, 'note': note,
                                                'status': 'posted', 'created_by': user['id'], 'created_at': db.now()})
    except db.IntegrityError:
        # Lost a race with another admin entering the same day: the winner's amount stands.
        raise UserError('The gate collection of that day was just entered by someone else. Check the list below.') from None
    audit.log(c, user, 'gate.record', 'gate_collection', gate_id, None, {'business_date': day, 'amount_cents': amount_cents, 'note': note})
    return gate_id


def void(c, user, row, reason):
    """Take back one day's amount; False when it already was."""
    if not c.transition('gate_collections', row['id'], 'status', 'posted', 'voided',
                        {'void_reason': reason, 'voided_by': user['id'], 'voided_at': db.now()}):
        return False
    audit.log(c, user, 'gate.void', 'gate_collection', row['id'], {'status': 'posted'},
              {'status': 'voided', 'business_date': row['business_date'], 'amount_cents': row['amount_cents']}, reason=reason)
    return True


def load(c, gate_id):
    return c.one(f'SELECT {COLUMNS} FROM gate_collections g WHERE g.id = ?', (gate_id,))


def on_day(c, day):
    """The day's standing amount, or None."""
    return c.one(f"SELECT {COLUMNS} FROM gate_collections g WHERE g.business_date = ? AND g.status = 'posted'", (day,))


def between(c, start, end):
    """Every amount entered for the days from `start` to `end`, voided ones too, newest day first."""
    return c.all(f"SELECT {COLUMNS}, COALESCE(u.display_name, '') AS made_by FROM gate_collections g "
                 'LEFT JOIN users u ON u.id = g.created_by WHERE g.business_date >= ? AND g.business_date <= ? '
                 'ORDER BY g.business_date DESC, g.created_at DESC', (start, end))
