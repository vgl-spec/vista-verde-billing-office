"""Accounting > Gate collection: the guards' daily gate collection, one amount a day (Jorell, 2026-12-11)."""
from datetime import date, timedelta

from .. import db, gate, statements, ui
from ..http import NotFound, Redirect, route

ACCOUNTING_ROLES = ('admin', 'staff')
ADMIN_ONLY = ('admin',)
HOME = '/admin/gate-collection'
DAYS_SHOWN = 62   # about two months: what an admin checks before the month's report


@route('GET', HOME, roles=ACCOUNTING_ROLES)
def gate_page(req):
    today = db.today()
    first = (date.fromisoformat(today) - timedelta(days=DAYS_SHOWN - 1)).isoformat()
    with db.connect() as c:
        rows = gate.between(c, first, today)
    standing = [r for r in rows if r['status'] == 'posted']
    table = ui.table(
        ['Day', 'Amount', 'Note', 'Entered by', 'Status'],
        [[statements.long_date(r['business_date']), ui.money(r['amount_cents']), r['note'],
          f"{r['made_by'] or 'Unknown'}, {db.office_minute(r['created_at'])}",
          ui.pill('Entered', 'success') if r['status'] == 'posted' else f"Voided: {r['void_reason']}"] for r in rows],
        empty='No gate collection entered in the last two months.', numeric_cols=(1,), keys=[r['id'] for r in rows],
        foot=['Total entered', ui.money(sum(r['amount_cents'] for r in standing)), '', '', ''] if standing else None)
    fields = ui.join([
        ui.field('Day collected', 'business_date', type='date', value=today),
        ui.field('Amount (₱)', 'amount', attrs='inputmode="decimal" autocomplete="off"', hint='For example 1,250'),
        ui.field('Note', 'note', required=False, attrs=f'maxlength="{gate.MAX_NOTE}" autocomplete="off"',
                 hint='For example: guard on duty, or which gate.'),
    ])
    body = ui.join([
        ui.notice('The gate collection is not taken at the cashier and never enters the cash drawer. Enter here what the guards turned over each day: one amount '
                  'a day. It is listed on the transmittal slip to the bank.'),
        ui.section('Enter a day', ui.form(HOME, req.user['csrf'], fields, 'Save the gate collection')),
        ui.section('The last two months', table),
        _void_section(req, standing) if standing and req.user['role'] == 'admin' else '',
    ])
    return req.page('Gate collection', ui.join([ui.heading('Gate collection'), body]), active='accounting')


def _void_section(req, standing):
    days = [(r['id'], f"{statements.long_date(r['business_date'])}: {ui.money(r['amount_cents'])}") for r in standing]
    fields = ui.join([ui.select('Which day', 'gate_id', [('', 'Choose ...')] + days),
                      ui.reason('Why void it?', hint='Required. For example: wrong amount, the right one is entered next.')])
    return ui.section('Correct a day', ui.form(f'{HOME}/void', req.user['csrf'], fields, 'Void', danger=True,
                                               confirm='Void this amount? The day can then be entered again.'),
                      lead='A wrong amount is voided with the reason, then the right amount is entered above.')


@route('POST', HOME, roles=ACCOUNTING_ROLES)
def save_gate(req, c):
    day = req.date('business_date', 'Day collected')
    gate.record(c, req.user, day=day, amount_cents=req.pesos('amount', 'Amount'),
                note=req.text('note', 'Note', limit=gate.MAX_NOTE, required=False))
    return Redirect(HOME, ('success', f'Gate collection of {statements.long_date(day)} saved.'))


@route('POST', f'{HOME}/void', roles=ADMIN_ONLY, reason=True)
def void_gate(req, c):
    row = gate.load(c, req.text('gate_id', 'Which day', limit=64))
    if row is None:
        raise NotFound('That gate collection was not found.')
    if not gate.void(c, req.user, row, req.text('reason', 'Reason', limit=ui.REASON_MAX)):
        return Redirect(HOME, ('info', 'That amount was already voided.'))
    return Redirect(HOME, ('success', f"The gate collection of {statements.long_date(row['business_date'])} was voided."))
