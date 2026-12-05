"""Spoiled receipts (office visit 2026-12-05): a pre-printed receipt written wrong or torn is kept on record with no
money. Until then the office typed such a number as a ₱0.01 "Others" payment, which put a centavo in the books.

A spoiled receipt never touches a balance, the ledger or the cash drawer. Its number counts as used: recording a payment
with it asks the cashier first (payments._number_to_use), and a number already on a payment cannot be spoiled (that
payment is voided on its own page instead). The daily report lists the day's spoiled receipts beside the voided ones."""
import uuid

from . import UserError, audit, db, statements

ACTIVE_SQL = ('SELECT id, receipt_type, receipt_no, spoiled_on, reason, created_by, created_at FROM spoiled_receipts '
              "WHERE receipt_type = ? AND receipt_no = ? AND status = 'spoiled'")


def find(c, receipt_type, number):
    """The standing spoiled entry of this receipt, or None."""
    return c.one(ACTIVE_SQL, (receipt_type, number))


def load(c, spoiled_id):
    row = c.one('SELECT * FROM spoiled_receipts WHERE id = ?', (spoiled_id,))
    if row is None:
        raise UserError('That spoiled receipt was not found. Reload the page.')
    return row


def record(c, user, receipt_type, number, spoiled_on, reason):
    """Save one spoiled receipt. Returns (id, True) when saved now, (id, False) when this receipt is already spoiled."""
    payment = c.one('SELECT status, paid_on, amount_cents FROM payments WHERE receipt_type = ? AND receipt_no = ?', (receipt_type, number))
    if payment:
        state = 'a voided payment' if payment['status'] == 'voided' else 'a payment'
        raise UserError(f'{receipt_type} {number} is already recorded as {state} on {statements.long_date(payment["paid_on"])}. '
                        'Open it on the Payments page: a paid receipt is voided there, not recorded as spoiled.')
    existing = find(c, receipt_type, number)
    if existing:
        return existing['id'], False
    spoiled_id = str(uuid.uuid4())
    c.insert('spoiled_receipts', {'id': spoiled_id, 'receipt_type': receipt_type, 'receipt_no': number, 'spoiled_on': spoiled_on,
                                  'reason': reason, 'created_by': user['id'], 'created_at': db.now()})
    audit.log(c, user, 'receipt.spoil', 'spoiled_receipt', spoiled_id, None,
              {'receipt': f'{receipt_type} {number}', 'spoiled_on': spoiled_on}, reason=reason)
    return spoiled_id, True


def withdraw(c, user, row, reason, *, reverts_id=None):
    """Take a spoiled entry back (typed by mistake, or the receipt was paid after all); False when it already was."""
    if not c.transition('spoiled_receipts', row['id'], 'status', 'spoiled', 'withdrawn',
                        {'withdrawn_by': user['id'], 'withdrawn_at': db.now(), 'withdraw_reason': reason}):
        return False
    audit.log(c, user, 'receipt.unspoil', 'spoiled_receipt', row['id'], {'status': 'spoiled'}, {'status': 'withdrawn'},
              reason=reason, reverts_id=reverts_id)
    return True


def of_day(c, day):
    """The day's standing spoiled receipts, in the order of their numbers."""
    return c.all("SELECT receipt_type, receipt_no, reason FROM spoiled_receipts WHERE spoiled_on = ? AND status = 'spoiled' "
                 'ORDER BY receipt_type, receipt_no', (day,))
