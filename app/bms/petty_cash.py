"""The petty cash fund (Lucille's recording and the owner, 2026-12-22).

A fixed amount of cash (P20,000) stays with one person for small expenses. Each expense is a petty cash voucher: a row of
`cash_outs` with source 'petty' and a PCV number, a series of its own. When the cash runs low:

    1. a replenishment report lists the vouchers not yet refilled ('requested'; its vouchers wait on it)
    2. accounting makes one check for its total, under one CV ('filled'), and the fund is whole again

So nothing keeps a running balance that could drift: the cash that should be on hand is always the fund less every standing
voucher whose money has not come back. Vouchers dated before the fund's first day were refilled outside the system and do
not count. The refill's CV is a cash/check voucher that no "total paid out" adds, because its vouchers are already in it.
"""
import re
from dataclasses import dataclass

from . import UserError, audit, billing, cash_out, db
from .funds import FUNDS

SETTING = 'petty_cash'
USUAL_FUND_CENTS = 2_000_000       # what the office keeps (recording of 2026-12-22): offered, never assumed
LOW_SHARE = 4                      # "running low" when a quarter of the fund or less is left
LISTED = 500                       # voucher lines one report can carry: far more than a fund this size pays
NUMBERS_READ = 200                 # the latest vouchers looked at for the next PCV number
STATUS_WORDS = {'requested': 'Waiting for the check', 'filled': 'Refilled', 'cancelled': 'Cancelled'}
# A voucher takes cash out of the fund until its report is refilled.
_NOT_BACK = ("FROM cash_outs c LEFT JOIN petty_replenishments r ON r.id = c.replenishment_id WHERE c.source = 'petty' "
             "AND c.status = 'posted' AND c.paid_on >= ? AND (c.replenishment_id IS NULL OR r.status = 'requested')")


@dataclass(frozen=True)
class Fund:
    amount_cents: int
    fund: str           # the fund (bank account) whose money fills it: a FUNDS key
    start: str          # the first day whose vouchers count
    spent_cents: int    # paid out and not yet refilled

    @property
    def on_hand_cents(self):
        return self.amount_cents - self.spent_cents

    @property
    def is_low(self):
        return self.on_hand_cents * LOW_SHARE <= self.amount_cents


def load(c):
    """The fund as it stands now; None until the office sets it up."""
    try:
        saved = billing.get_setting(c, SETTING)
    except KeyError:
        return None
    spent = c.scalar(f'SELECT COALESCE(SUM(c.amount_cents), 0) {_NOT_BACK}', (saved['start'],))
    return Fund(saved['amount_cents'], saved['fund'], saved['start'], spent)


def set_up(c, user, *, amount_cents, fund, start):
    """Set or change the fund. Vouchers already saved stay as they are; the cash on hand follows the new amount."""
    if amount_cents <= 0:
        raise UserError('The petty cash fund must be more than zero.')
    if fund not in FUNDS:
        raise UserError('Choose which money fills the petty cash.')
    if start > db.today():
        raise UserError('The first day cannot be after today.')
    before = load(c)
    after = {'amount_cents': amount_cents, 'fund': fund, 'start': start}
    billing.set_setting(c, SETTING, after, user)
    audit.log(c, user, 'petty_cash.set_up', 'setting', SETTING,
              {'amount_cents': before.amount_cents, 'fund': before.fund, 'start': before.start} if before else None, after)


def next_number(c, taken=()):
    """The PCV number after the highest one used, keeping the zeros in front ('0012' -> '0013'); '1' for the first."""
    recent = [row['voucher_no'] for row in c.all(
        "SELECT voucher_no FROM cash_outs WHERE source = 'petty' ORDER BY created_at DESC LIMIT ?", (NUMBERS_READ,))]
    numbers = [number for number in (*recent, *taken) if re.fullmatch(r'[0-9]+', number)]
    highest = max(numbers, key=int, default='0')
    return str(int(highest) + 1).zfill(len(highest))


def not_reported(c, fund):
    """The lines of every voucher no report carries yet, oldest first."""
    return c.all(f'SELECT {cash_out.COLUMNS} FROM cash_outs c WHERE c.source = \'petty\' AND c.status = \'posted\' '
                 'AND c.replenishment_id IS NULL AND c.paid_on >= ? ORDER BY c.paid_on, c.created_at, c.voucher_no, c.line_no LIMIT ?',
                 (fund.start, LISTED))


def request(c, user, first_line_ids):
    """Make the replenishment report of the vouchers chosen (the id of each one's first line); returns the report's id.
    Refused whole when one of them was voided or put on another report meanwhile."""
    fund = load(c)
    if fund is None:
        raise UserError('Set the petty cash fund first.')
    waiting = not_reported(c, fund)
    chosen = {(row['voucher_no'], row['created_at']) for row in waiting if row['id'] in first_line_ids}
    if not first_line_ids:
        raise UserError('Tick at least one petty cash voucher.')
    if len(chosen) != len(first_line_ids):
        raise UserError('One of these vouchers was voided or is already on a report. Look at the list again.')
    lines = [row for row in waiting if (row['voucher_no'], row['created_at']) in chosen]
    total = sum(row['amount_cents'] for row in lines)
    report_no = (c.scalar('SELECT MAX(report_no) FROM petty_replenishments') or 0) + 1
    report_id = c.insert('petty_replenishments', {
        'report_no': report_no, 'made_on': db.today(), 'amount_cents': total, 'fund_cents': fund.amount_cents, 'status': 'requested',
        'created_by': user['id'], 'created_at': db.now()})
    for row in lines:
        # A local table, so plain SQL is allowed here; the condition keeps one voucher off two reports.
        if c.execute("UPDATE cash_outs SET replenishment_id = ? WHERE id = ? AND status = 'posted' AND replenishment_id IS NULL",
                     (report_id, row['id'])).rowcount != 1:
            raise UserError('One of these vouchers was changed just now. Look at the list again.')
    audit.log(c, user, 'petty_cash.request', 'petty_replenishment', report_id, None,
              {'report_no': report_no, 'amount_cents': total, 'vouchers': sorted({row['voucher_no'] for row in lines})})
    return report_id


def refill(c, user, report, *, voucher_no, check_no, paid_on, paid_to):
    """The check of a report came in: its CV is recorded and the fund is whole again. False when it already was."""
    if not c.transition('petty_replenishments', report['id'], 'status', 'requested', 'filled', {'refilled_on': paid_on}):
        return False
    if paid_on < report['made_on']:
        raise UserError('The check cannot be dated before its replenishment report.')
    line = cash_out.Line(load(c).fund, f"Petty cash replenishment, report {report['report_no']}", report['amount_cents'])
    cash_out.record_vouchers(c, user, [cash_out.Voucher(voucher_no, paid_on, paid_to, (line,), check_no)], cash_out.OFFICE,
                             replenishment_id=report['id'])
    audit.log(c, user, 'petty_cash.refill', 'petty_replenishment', report['id'], {'status': 'requested'},
              {'status': 'filled', 'voucher_no': voucher_no, 'check_no': check_no, 'amount_cents': report['amount_cents']})
    return True


def cancel(c, user, report, reason):
    """Take a report back: its vouchers wait for another one, and the CV of a refill is voided. False when it already was."""
    if report['status'] == 'cancelled':
        return False
    refill_row = refill_of(c, report)
    if not c.transition('petty_replenishments', report['id'], 'status', report['status'], 'cancelled',
                        {'cancel_reason': reason, 'cancelled_by': user['id'], 'cancelled_at': db.now()}):
        return False
    if refill_row:
        cash_out.void(c, user, refill_row, reason, with_report=True)
    lines = lines_of(c, report)
    for row in lines:
        c.update('cash_outs', row['id'], {'replenishment_id': None})
    audit.log(c, user, 'petty_cash.cancel', 'petty_replenishment', report['id'], {'status': report['status']},
              {'status': 'cancelled', 'vouchers': sorted({row['voucher_no'] for row in lines})}, reason=reason)
    return True


def report_of(c, report_id):
    return c.one("SELECT r.*, COALESCE(u.display_name, '') AS made_by FROM petty_replenishments r "
                 'LEFT JOIN users u ON u.id = r.created_by WHERE r.id = ?', (report_id,))


def reports(c, limit):
    """The latest reports first, each with the CV and check that refilled it ('' until then)."""
    return c.all("SELECT r.*, COALESCE(v.voucher_no, '') AS voucher_no, COALESCE(v.check_no, '') AS check_no FROM petty_replenishments r "
                 "LEFT JOIN cash_outs v ON v.replenishment_id = r.id AND v.source <> 'petty' AND v.status = 'posted' "
                 'ORDER BY r.report_no DESC LIMIT ?', (limit,))


def lines_of(c, report):
    """The petty cash lines a report carries, oldest first (none once it is cancelled)."""
    return c.all(f"SELECT {cash_out.COLUMNS} FROM cash_outs c WHERE c.replenishment_id = ? AND c.source = 'petty' "
                 'ORDER BY c.paid_on, c.created_at, c.voucher_no, c.line_no', (report['id'],))


def refill_of(c, report):
    """The standing cash/check voucher that paid a report, or None."""
    return c.one(f"SELECT {cash_out.COLUMNS} FROM cash_outs c WHERE c.replenishment_id = ? AND c.source <> 'petty' "
                 "AND c.status = 'posted'", (report['id'],))
