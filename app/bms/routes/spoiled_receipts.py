"""Payments > Spoiled receipts: record a receipt written wrong or torn, with no money (spoiled.py has the rules)."""
from .. import UserError, cashier, db, receipts, spoiled, statements, ui
from ..http import Redirect, route
from .payments import ADMIN_ONLY, CASHIER_CRUMB, CASHIER_ROLES, MAX_RECEIPT_LENGTH, PAYMENTS_CRUMB

HOME = '/payments/spoiled'
SHOWN = 200  # a few a month at most; the list is a guide, every entry stays in the activity log


@route('GET', HOME, roles=CASHIER_ROLES)
def spoiled_page(req):
    with db.connect() as c:
        rows = c.all('SELECT s.id, s.receipt_type, s.receipt_no, s.spoiled_on, s.reason, s.status, u.display_name AS who '
                     'FROM spoiled_receipts s LEFT JOIN users u ON u.id = s.created_by '
                     f'ORDER BY s.spoiled_on DESC, s.created_at DESC LIMIT {SHOWN}')
    is_admin = req.user['role'] == 'admin'
    form = ui.form(HOME, req.user['csrf'], ui.join([
        ui.select('Receipt', 'receipt_type', [(k, f'{v} ({k})') for k, v in receipts.RECEIPT_TYPES.items()], value='AR'),
        ui.field('Receipt number', 'receipt_no', attrs=f'maxlength="{MAX_RECEIPT_LENGTH}" autocomplete="off"'),
        ui.field('Date', 'spoiled_on', type='date', value=db.today()),
        ui.reason('Why is it spoiled?', hint='Required. For example: written wrong, torn, wrong name.'),
    ]), 'Save as spoiled', confirm='Save this receipt as spoiled? No money is recorded and the number counts as used.')
    table = ui.table(
        ['Date', 'Receipt', 'Why', 'Saved by', 'Status', ''],
        [[statements.long_date(r['spoiled_on']), f"{r['receipt_type']} {r['receipt_no']}", r['reason'], r['who'] or '',
          ui.pill('Spoiled', 'neutral') if r['status'] == 'spoiled' else ui.pill('Taken back', 'info'),
          _take_back_form(req, r) if is_admin and r['status'] == 'spoiled' else ''] for r in rows],
        empty='No spoiled receipts yet.', keys=[r['id'] for r in rows])
    body = ui.join([
        ui.heading('Spoiled receipts', 'A receipt written wrong or torn: kept on record with no money.',
                   crumbs=[CASHIER_CRUMB, PAYMENTS_CRUMB, 'Spoiled receipts']),
        ui.section('Record a spoiled receipt', form,
                   lead='Nothing is paid and no balance changes. It shows on the daily report of its day. A payment can no '
                        'longer take this number without the cashier confirming it.'),
        ui.section('Spoiled receipts', table, lead=f'The latest {SHOWN} are shown, newest first.'),
    ])
    return req.page('Spoiled receipts', body, active='payments', live=False)  # a local table: no change events


def _take_back_form(req, row):
    return ui.form(f"{HOME}/{row['id']}/withdraw", req.user['csrf'],
                   ui.reason('Why take it back?', hint='Required. For example: typed by mistake.'),
                   'Take back', quiet=True, confirm='Take back this spoiled receipt? Its number can be used again.')


@route('POST', HOME, roles=CASHIER_ROLES, reason=True)
def record_spoiled(req, c):
    receipt_type = req.choice('receipt_type', receipts.RECEIPT_TYPES, 'receipt')
    number = cashier.typed_number(req.text('receipt_no', 'Receipt number', limit=MAX_RECEIPT_LENGTH))
    spoiled_on = req.date('spoiled_on', 'Date')
    if spoiled_on > db.today():
        raise UserError('The date of a spoiled receipt cannot be later than today.')
    _, is_new = spoiled.record(c, req.user, receipt_type, number, spoiled_on,
                               req.text('reason', 'Reason', limit=ui.REASON_MAX))
    if not is_new:
        return Redirect(HOME, ('info', f'{receipt_type} {number} is already recorded as spoiled. Nothing new was saved.'))
    return Redirect(HOME, ('success', f'{receipt_type} {number} is saved as spoiled. No money was recorded.'))


@route('POST', HOME + '/{id}/withdraw', roles=ADMIN_ONLY, reason=True)
def withdraw_spoiled(req, c):
    row = spoiled.load(c, req.params['id'])
    if not spoiled.withdraw(c, req.user, row, req.text('reason', 'Reason', limit=ui.REASON_MAX)):
        return Redirect(HOME, ('info', 'This spoiled receipt was already taken back.'))
    return Redirect(HOME, ('success', f"{row['receipt_type']} {row['receipt_no']} is no longer spoiled. Its number can be used again."))
