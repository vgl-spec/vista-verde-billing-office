"""Homeowners > November receipts to check (september_dues.py, early_receipts.py): an administrator ticks the receipts
of November 1 to 20 that the system used for the wrong month or balance."""
import json

from .. import UserError, db, early_receipts, september_dues, statements, ui
from ..http import Redirect, route
from .accounts import load_phases, phase_field
from .cycle import plan_for, refresh_draft

PAGE = '/accounts/november-receipts'
TITLE = 'November receipts to check'
ADMIN = ('admin',)


@route('GET', PAGE, roles=ADMIN)
def november_receipts_page(req):
    with db.connect() as c:
        phases = load_phases(c)
        phase_id = req.list_filter('phase', ('all',) + tuple(p['id'] for p in phases))
        september, early = september_dues.find(c), early_receipts.find(c)
    search = req.query.get('q', '').strip()[:80]
    homeowners = {row.account_id: row.phase_id for row in [*september, *early]}
    waiting = {}
    for phase in homeowners.values():
        waiting[phase] = waiting.get(phase, 0) + 1
    parts = [ui.heading(TITLE, f'{len(homeowners):,} homeowner{"" if len(homeowners) == 1 else "s"} to check before the December statements.'
                        if homeowners else '', crumbs=[('Homeowners', '/accounts'), TITLE])]
    if not homeowners:
        return req.page(TITLE, ui.join([*parts, ui.empty('Nothing left to put right.')]), active='accounts')
    parts += [
        ui.notice('The system used these receipts of November 1 to 20 for the wrong month or balance, so the next statement would ask '
                  'for too much or too little. Nothing is changed until it is ticked and saved here.', 'warn'),
        ui.search_form(PAGE, search, label='Find a homeowner', placeholder='Name, account, receipt',
                       extra=phase_field(phases, phase_id, waiting), filtered=phase_id != 'all'),
    ]

    def shown(rows):
        return [row for row in rows if phase_id in ('all', row.phase_id)
                and search.lower() in f'{row.account_no} {row.name} {row.receipt}'.lower()]

    owed_again = shown(row for row in early if row.kind == early_receipts.OWED_AGAIN)
    paid_ahead = shown(row for row in early if row.kind == early_receipts.PAID_AHEAD)
    september = shown(september)
    tables = []
    if owed_again:
        tables.append(ui.section(f'Old balances cleared by mistake ({len(owed_again):,})', ui.join([
            ui.raw('<p>The receipt names another bill, and the November statement, printed after it, still asks for these balances.</p>'),
            ui.table(['Tick', 'Homeowner', 'November receipt', 'Still owed', 'What will change'], [_early_row(row) for row in owed_again],
                     keys=[row.payment_id for row in owed_again])])))
    if paid_ahead:
        tables.append(ui.section(f'November bill already paid ({len(paid_ahead):,})', ui.join([
            ui.raw('<p>The receipt paid the bill of the November statement early, but the system still asks for it.</p>'),
            ui.table(['Tick', 'Homeowner', 'November receipt', 'Already paid', 'What will change'], [_early_row(row) for row in paid_ahead],
                     keys=[row.payment_id for row in paid_ahead])])))
    if september:
        tables.append(ui.section(f'September dues counted as October ({len(september):,})', ui.join([
            ui.raw('<p>The receipt says September dues, but the system used it to pay October.</p>'),
            ui.table(['Tick', 'Homeowner', 'November receipt', 'Dues paid after that', 'What will change'],
                     [_september_row(row) for row in september], keys=[row.payment_id for row in september])])))
    if tables:
        parts.append(ui.join([ui.raw('<div class="wide">'), ui.form(PAGE, req.user['csrf'], ui.join([
            *tables, ui.raw(f'<input type="hidden" name="phase" value="{ui.esc(phase_id)}">'),
            ui.reason('Who approved it?', hint='For example: approved by Sir Jorell, December 18. Kept in the activity log.')]),
            'Put the ticked receipts right',
            confirm='Put the ticked receipts right? Each ticked homeowner changes as the last column says.'), ui.raw('</div>')]))
    else:
        parts.append(ui.empty('No homeowner matches these filters.'))
    return req.page(TITLE, ui.join(parts), active='accounts', live=False)   # a live update would undo the ticks


def _tick(found, is_sure):
    return '' if found.is_billed else ui.raw(
        f'<input class="tick" type="checkbox" name="pick[]" value="{ui.esc(found.payment_id)}"{" checked" if is_sure else ""} '
        f'aria-label="Put right {ui.esc(found.receipt)} of {ui.esc(found.name)}">')


def _homeowner(found):
    return _two_lines(ui.raw(f'<a href="/accounts/{ui.esc(found.account_id)}/balance">{ui.esc(found.name)}</a>'), found.account_no)


def _receipt(found):
    return _two_lines(f'{found.receipt}, {statements.long_date(found.paid_on)}', f'Excel says: {early_receipts.readable(found.says)}')


ISSUED = 'The December statement is already issued. Cancel it first.'


def _early_row(found):
    amount = ui.money(found.cents)
    if found.is_billed:
        change = ISSUED
    elif found.kind == early_receipts.OWED_AGAIN:
        change = ui.join([amount, ' is owed again.'])
    else:
        change = ui.join([amount, ' comes off the balance.'])
    lines = ui.raw('<span>' + ''.join(f'<span class="trace-step">{ui.esc(line.words)}: {ui.esc(ui.money(line.cents))}</span>'
                                      for line in found.lines) + '</span>')
    return [_tick(found, True), _homeowner(found), _receipt(found), lines, change]


def _september_row(found):
    later = found.later
    # The month of a later receipt typed at the cashier is known only when it paid the November statement's water too.
    is_sure = not found.is_one_of_two and (later is None or bool(later.says) or later.is_with_november)
    amount = ui.money(found.cents)
    if found.is_billed:
        change = ISSUED
    elif later is None:
        change = ui.join([amount, ' of October dues is owed again.'])
    else:
        change = (f'{later.receipt} pays October. The dues of {statements.month_label(statements.dues_month(later.period))} '
                  'are charged on their own statement.')
    if found.is_one_of_two:
        after = 'Two November receipts say the same month. Check the paper: is one of them for October?'
    elif later is None:
        after = 'None'
    else:
        after = _two_lines(f'{later.receipt}, {statements.long_date(later.paid_on)}', _later_words(later))
    return [_tick(found, is_sure), _homeowner(found), _receipt(found), after, change]


def _later_words(later):
    if later.says:
        return f'Excel says: {later.says}'
    if later.is_with_november:
        return 'Paid on the same day as the November water bill.'
    return 'Typed at the cashier. Check the receipt: is it for October?'


def _two_lines(first, second):
    # One span around both: a phone's table cell is a flex row and would put the two lines side by side.
    return ui.raw(f'<span>{ui.esc(first)}<span class="trace-step">{ui.esc(second)}</span></span>')


@route('POST', PAGE, roles=ADMIN, reason=True)
def put_november_receipts_right(req, c):
    picks = set(req.form_lists.get('pick[]', []))
    phase_id = req.form.get('phase', 'all')
    target = PAGE if phase_id == 'all' or not c.scalar('SELECT 1 FROM phases WHERE id = ?', (phase_id,)) else f'{PAGE}?phase={phase_id}'
    if not picks:
        return Redirect(target, ('info', 'No receipt was ticked, so nothing was changed.'))
    reason = req.text('reason', 'Reason', limit=ui.REASON_MAX)
    done, refused = set(), []
    for rules in (september_dues, early_receipts):
        # Found again here: a receipt somebody else put right meanwhile is no longer in the list, so it changes once only.
        for found in rules.find(c):
            if found.payment_id not in picks:
                continue
            c.execute('SAVEPOINT november_receipt')
            try:
                rules.put_right(c, req.user, found, reason)
                refresh_drafts(c, found.account_id, dues_charged_again=_month_charged_again(found))
            except UserError as error:
                c.execute('ROLLBACK TO SAVEPOINT november_receipt')
                refused.append(str(error))
            else:
                done.add(found.account_id)
            c.execute('RELEASE SAVEPOINT november_receipt')
    message = f'{len(done):,} homeowner{"" if len(done) == 1 else "s"} put right.'
    if refused:
        return Redirect(target, ('warn', f'{message} Not changed: {" ".join(refused)}'))
    return Redirect(target, ('success', message) if done else ('info', 'Those receipts were already put right.'))


def _month_charged_again(found):
    later = getattr(found, 'later', None)
    return later.period if later else ''


def refresh_drafts(c, account_id, *, dues_charged_again='', dues_paid=''):
    """Work the homeowner's drafts out again. A month whose dues are (no longer) paid by a receipt gains (loses) its line."""
    settings = statements.office_settings(c)
    for bill in c.all("SELECT id, period, detail FROM bills WHERE account_id = ? AND status = 'draft'", (account_id,)):
        months = json.loads(bill['detail'])['dues_months']
        if settings['dues_on_water_bill'] and bill['period'] == dues_charged_again:
            months = 1
        elif bill['period'] == dues_paid:
            months = 0
        refresh_draft(c, bill['id'], plan_for(c, bill['period']), settings, dues_months=months)
