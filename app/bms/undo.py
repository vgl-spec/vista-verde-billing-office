"""Taking an action back from the activity log.

Nothing is erased: undoing writes its own entry (with the reason, who and when) that points at the entry it undoes
(audit_log.reverts_id, unique, so an entry is undone at most once even if two administrators press Undo together).
Most undo entries can be undone in turn. An undo is refused when the record moved on since: it only ever puts back a
value that is still the one the entry wrote.

UNDO maps an action to its handler(c, user, entry, before, after, reason); NOT_UNDOABLE says, for every other action,
what to do instead. tests/test_activity.py checks every logged action is in exactly one of them.
"""
import json

from . import UserError, alerts, areas, audit, auth, billing, db, ledger, september_dues, spoiled, statements
from .activity import load_snapshot
from .routes import accounts, admin, archive, cycle, drawer, payments

MOVED_ON = 'This record was changed again after that entry. Undo the newer entry first, or correct the record itself.'


def is_undoable(entry):
    return entry['action'] in UNDO


def undone_by(c, entry_id):
    """The entry that undid this one, or None."""
    return c.one('SELECT id, at, reason FROM audit_log WHERE reverts_id = ?', (entry_id,))


def undo(c, user, entry, reason):
    """Take one entry back. Raises UserError in plain words when that is not possible."""
    if not is_undoable(entry):
        raise UserError(NOT_UNDOABLE.get(entry['action'], 'This kind of entry cannot be undone.'))
    if undone_by(c, entry['id']):
        raise UserError('This entry was already undone.')
    if entry['account_id'] and c.scalar("SELECT 1 FROM accounts WHERE id = ? AND is_hidden = 1 AND archived_status <> ''", (entry['account_id'],)):
        raise UserError('This homeowner was deleted, so this entry cannot be undone.')
    UNDO[entry['action']](c, user, entry, load_snapshot(entry['before']), load_snapshot(entry['after']), reason)
    if not undone_by(c, entry['id']):  # every handler must write the entry that points back; without it nothing is saved
        raise RuntimeError(f"undo of {entry['action']} wrote no entry")


def _require(condition):
    if not condition:
        raise UserError(MOVED_ON)


# --- payments ------------------------------------------------------------------------------------------------

def _void_payment(c, user, entry, before, after, reason):
    if not payments.void_posted(c, user, payments.load_payment(c, entry['entity_id']), reason, reverts_id=entry['id']):
        raise UserError('This payment is already voided.')


def _restore_payment(c, user, entry, before, after, reason):
    payments.restore_voided(c, user, entry['entity_id'], reason, reverts_id=entry['id'])


def _put_back_on_october(c, user, entry, before, after, reason):
    payment = payments.load_payment(c, entry['entity_id'])
    _require(payment['status'] == 'posted')
    september_dues.take_back(c, user, payment, after, reason)
    cycle.refresh_drafts(c, account_id=payment['account_id'])
    audit.log(c, user, 'payment.september_dues_undo', 'payment', payment['id'], None, {'october_cents': after['october_cents']},
              reason=reason, reverts_id=entry['id'])


def _unspoil(c, user, entry, before, after, reason):
    if not spoiled.withdraw(c, user, spoiled.load(c, entry['entity_id']), reason, reverts_id=entry['id']):
        raise UserError('This spoiled receipt was already taken back.')


# --- bills -----------------------------------------------------------------------------------------------------

def _cancel_bill(c, user, entry, before, after, reason):
    if not payments.cancel_issued(c, user, payments.load_cancellable_bill(c, entry['entity_id']), reason, reverts_id=entry['id']):
        raise UserError('This bill is no longer an issued bill, so there is nothing to take back.')


def _remake_bill(c, user, entry, before, after, reason):
    cycle.remake_draft(c, user, entry['entity_id'], reason, reverts_id=entry['id'])


def _discard_bill(c, user, entry, before, after, reason):
    bill = cycle.load_bill(c, entry['entity_id'])
    if not cycle.discard_one(c, user, bill, reason, reverts_id=entry['id']):
        raise UserError('This bill is no longer a draft. Cancel it from its own page instead.')
    cycle.sync_drafts_alert(c, bill['period'])


def _discard_drafts(c, user, entry, before, after, reason):
    """Only the drafts this press made and that are still drafts; issued ones are left alone and counted."""
    made_at = after.get('made_at')
    if not made_at:
        raise UserError('This entry is from before drafts could be taken back together. Discard the drafts one by one.')
    period = entry['entity_id']
    made = c.all('SELECT id, status FROM bills WHERE period = ? AND created_at = ?', (period, made_at))
    drafts = [bill['id'] for bill in made if bill['status'] == 'draft']
    if not drafts:
        raise UserError('None of those bills is a draft any more. Cancel the issued ones from their own pages.')
    for bill_id in drafts:
        c.transition('bills', bill_id, 'status', 'draft', 'cancelled', {'cancel_reason': f'Draft discarded: {reason}'})
    audit.log(c, user, 'bill.discard_drafts', 'period', period, {'status': 'draft'}, {'status': 'cancelled', 'count': len(drafts)},
              reason=reason, reverts_id=entry['id'])
    cycle.sync_drafts_alert(c, period)


def _restore_draft_values(key):
    """Undo of a change to a draft's other charges or dues months: both are inputs of refresh_draft."""
    def handler(c, user, entry, before, after, reason):
        bill = cycle.load_bill(c, entry['entity_id'])
        if bill['status'] != 'draft':
            raise UserError('This bill is no longer a draft, so its charges cannot be changed. Cancel the bill first.')
        detail_key = 'dues_months' if key == 'months' else key
        _require(key in before and key in after and json.loads(bill['detail'])[detail_key] == after[key])
        cycle.refresh_draft(c, bill['id'], cycle.plan_for(c, bill['period']), statements.office_settings(c), **{detail_key: before[key]})
        audit.log(c, user, entry['action'], 'bill', bill['id'], {key: after[key]}, {key: before[key]}, reason=reason, reverts_id=entry['id'])
    return handler


def _restore_notes(c, user, entry, before, after, reason):
    bill = cycle.load_bill(c, entry['entity_id'])
    detail = json.loads(bill['detail'])
    _require(bill['status'] == 'draft' and all(detail.get(k) == v for k, v in after.items()))
    for key, value in before.items():
        if value is None:
            detail.pop(key, None)
        else:
            detail[key] = value
    _require(c.update('bills', bill['id'], {'detail': json.dumps(detail, sort_keys=True)}, only_if={'status': 'draft'},
                      expected_version=bill['version']))
    audit.log(c, user, 'bill.notes', 'bill', bill['id'], after, before, reason=reason, reverts_id=entry['id'])


def _undo_penalties(c, user, entry, before, after, reason):
    if not after.get('started_at'):
        raise UserError('This entry is from before penalties could be taken back together. Correct each balance instead.')
    posted = c.all("SELECT id, amount_cents FROM ledger_entries l WHERE kind = 'penalty' AND period = ? AND created_at >= ? AND created_at <= ? "
                   'AND NOT EXISTS (SELECT 1 FROM ledger_entries r WHERE r.reverses_id = l.id)',
                   (entry['entity_id'], after['started_at'], after['finished_at']))
    if not posted:
        raise UserError('Those penalties were already taken back.')
    for line in posted:
        ledger.reverse(c, line['id'], f'Penalty taken back: {reason}', user)
    audit.log(c, user, 'penalty.undo', 'period', entry['entity_id'], {'penalties': 'added'},
              {'penalties': 'taken back', 'count': len(posted), 'total_cents': sum(line['amount_cents'] for line in posted)},
              reason=reason, reverts_id=entry['id'])


def _restore_period(c, user, entry, before, after, reason):
    _require(billing.current_period(c) == after['value'])
    cycle.move_period(c, user, after['value'], before['value'], reason=reason, reverts_id=entry['id'])


# --- readings and meters -------------------------------------------------------------------------------------------

READING_FIELDS = ('previous', 'present', 'read_on', 'flag', 'old_meter_used', 'old_meters')


def _reading_to_change(c, entry, expected):
    """The reading, checked: still the values the entry wrote, and no issued bill stands on it."""
    reading = c.one('SELECT * FROM readings WHERE id = ?', (entry['entity_id'],))
    _require(reading is not None and all(reading[k] == expected[k] for k in READING_FIELDS if k in expected))
    bill = c.one("SELECT id, status FROM bills WHERE account_id = ? AND period = ? AND status <> 'cancelled'",
                 (reading['account_id'], reading['period']))
    if bill and bill['status'] == 'issued':
        raise UserError('This reading already has an issued bill. Cancel the bill first.')
    return reading, bill


def _restore_reading(c, user, entry, before, after, reason):
    reading, bill = _reading_to_change(c, entry, after)
    values = {k: before[k] for k in READING_FIELDS if k in before}
    c.update('readings', reading['id'], {**values, 'entered_by': user['id'], 'entered_at': db.now()})
    audit.log(c, user, 'reading.edit', 'reading', reading['id'], {k: after[k] for k in values}, values, reason=reason, reverts_id=entry['id'])
    alerts.sync_type_checks(c)
    if bill:
        cycle.refresh_draft(c, bill['id'], cycle.plan_for(c, reading['period']), statements.office_settings(c))
    cycle.sync_readings_alert(c, reading['period'])


def _clear_reading(c, user, entry, before, after, reason):
    reading, bill = _reading_to_change(c, entry, after)
    if bill:
        raise UserError('This reading already has a draft bill. Discard the draft first, then take the reading back.')
    c.update('readings', reading['id'], {'present': reading['previous'], 'flag': cycle.TAKEN_BACK})
    audit.log(c, user, 'reading.clear', 'reading', reading['id'], {k: reading[k] for k in READING_FIELDS}, None, reason=reason,
              reverts_id=entry['id'])
    alerts.resolve_alert(c, 'reading_flag', f"{reading['account_id']}:{reading['period']}", user)
    cycle.sync_readings_alert(c, reading['period'])


def _put_reading_back(c, user, entry, before, after, reason):
    reading, _ = _reading_to_change(c, entry, {'flag': cycle.TAKEN_BACK})
    c.update('readings', reading['id'], {**before, 'entered_by': user['id'], 'entered_at': db.now()})
    audit.log(c, user, 'reading.save', 'reading', reading['id'], None, before, reason=reason, reverts_id=entry['id'])
    cycle.sync_readings_alert(c, reading['period'])


def _restore_meter(c, user, entry, before, after, reason):
    if not after.get('new_meter_id'):
        raise UserError('This entry is from before a meter replacement could be taken back. Use “Meter replaced” with the old number.')
    new = c.one('SELECT id, removed_on, installed_on FROM meters WHERE id = ?', (after['new_meter_id'],))
    _require(new is not None and new['removed_on'] is None)
    reading = c.one('SELECT * FROM readings WHERE id = ?', (after['reading_id'],)) if after.get('reading_id') else None
    bill = None
    if reading:
        bill = c.one("SELECT id, status FROM bills WHERE account_id = ? AND period = ? AND status <> 'cancelled'",
                     (reading['account_id'], reading['period']))
        if bill and bill['status'] == 'issued':
            raise UserError('This month’s bill is already issued with the new meter. Cancel the bill first.')
        _require(reading['meter_id'] == new['id'] and reading['present'] == after['present'])
        if bill and not before.get('reading_row'):
            raise UserError('A draft bill was made from the new meter’s reading. Discard the draft first.')
    c.update('meters', new['id'], {'removed_on': new['installed_on'] or db.today()})
    if before.get('old_meter_id'):
        c.update('meters', before['old_meter_id'], {'removed_on': None})
    if reading:
        values = before.get('reading_row') or {'present': reading['previous'], 'flag': cycle.TAKEN_BACK,
                                               'old_meter_used': '', 'old_meters': ''}
        c.update('readings', reading['id'], values)
        if bill:
            cycle.refresh_draft(c, bill['id'], cycle.plan_for(c, reading['period']), statements.office_settings(c))
        cycle.sync_readings_alert(c, reading['period'])
    audit.log(c, user, 'meter.restore', 'account', entry['entity_id'], {'meter_no': after['meter_no']}, {'meter_no': before.get('meter_no')},
              reason=reason, reverts_id=entry['id'])


# --- homeowners ------------------------------------------------------------------------------------------------------

ACCOUNT_FIELDS = ('account_no', 'name', 'address', 'category', 'type_check', 'has_water', 'has_dues', 'water_source', 'former_owner', 'notes', 'status', 'route')


def _restore_account(c, user, entry, before, after, reason):
    account = c.one('SELECT * FROM accounts WHERE id = ?', (entry['entity_id'],))
    values = {k: before[k] for k in ACCOUNT_FIELDS if k in before and k in after}
    _require(account is not None)
    accounts.refuse_archived(account)
    _require(values and all(account[k] == after[k] for k in values))
    if values.get('type_check') and c.scalar("SELECT 1 FROM bills WHERE account_id = ? AND status <> 'cancelled' AND created_at >= ?",
                                             (account['id'], entry['at'])):
        raise UserError('A bill was already made with this type. Cancel or discard that bill first.')
    if not {**account, **values}['has_water'] and not {**account, **values}['has_dues']:
        raise UserError('This homeowner would have neither water nor monthly dues. Press “Charge monthly dues” on its page first.')
    if 'account_no' in values and c.scalar('SELECT 1 FROM accounts WHERE phase_id = ? AND account_no = ? AND id <> ?',
                                           (account['phase_id'], values['account_no'], account['id'])):
        raise UserError(f"Account number {values['account_no']} now belongs to someone else in this phase.")
    _require(c.update('accounts', account['id'], {**values, 'updated_at': db.now(), 'updated_by': user['id']}, expected_version=account['version']))
    if after.get('dues_taken_off_cents'):   # switched to water only: the dues it took off are owed again
        ledger.reverse(c, after['ledger_entry'], f'Switch to water only taken back: {reason}', user)
    cycle.refresh_drafts(c, account_id=account['id'])
    audit.log(c, user, 'account.update', 'account', account['id'], {k: after[k] for k in values}, values, reason=reason, reverts_id=entry['id'])


def _close_account(c, user, entry, before, after, reason):
    """A homeowner added by mistake. Records are never erased, so the account is closed, and only while nothing hangs on it."""
    account = c.one('SELECT * FROM accounts WHERE id = ?', (entry['entity_id'],))
    _require(account is not None and account['status'] != 'closed')
    for table in ('readings', 'bills', 'payments', 'ledger_entries'):
        if c.scalar(f'SELECT 1 FROM {table} WHERE account_id = ?', (account['id'],)):
            raise UserError('This homeowner already has readings, bills, payments or a balance. Set the status to Closed on its page '
                            'if the account is no longer used.')
    _require(c.update('accounts', account['id'], {'status': 'closed', 'updated_at': db.now(), 'updated_by': user['id']},
                      expected_version=account['version']))
    audit.log(c, user, 'account.update', 'account', account['id'], {'status': account['status']}, {'status': 'closed'}, reason=reason,
              reverts_id=entry['id'])


def _bring_back(c, user, entry, before, after, reason):
    archive.bring_back(c, user, entry['entity_id'], reason, reverts_id=entry['id'])


def _reverse_adjustment(c, user, entry, before, after, reason):
    for entry_id in after.get('ledger_entries') or [after['ledger_entry']]:   # one per box put right, or the one amount
        ledger.reverse(c, entry_id, f'Correction taken back: {reason}', user)
    audit.log(c, user, 'account.adjust_undo', 'account', entry['entity_id'], {'amount_cents': after['amount_cents']},
              {'posted': 'taken back', 'amount_cents': -after['amount_cents']}, reason=reason, reverts_id=entry['id'])


# --- cash drawer ---------------------------------------------------------------------------------------------------

def _void_closing(c, user, entry, before, after, reason):
    closing = c.one('SELECT k.*, d.business_date FROM cash_drawer_closings k JOIN cash_drawers d ON d.id = k.drawer_id WHERE k.id = ?',
                    (after.get('closing_id'),))
    if closing is None or not drawer.void_standing(c, user, closing, reason, reverts_id=entry['id']):
        raise UserError('This closing was already voided.')


def _restore_opening(c, user, entry, before, after, reason):
    row = c.one('SELECT * FROM cash_drawers WHERE id = ?', (entry['entity_id'],))
    _require(row is not None and all(row[k] == after[k] for k in drawer.OPENING_FIELDS))
    drawer.set_opening(c, user, row, {k: before[k] for k in drawer.OPENING_FIELDS}, reason, reverts_id=entry['id'])


# --- settings, rates, people, alerts --------------------------------------------------------------------------------------

def _restore_settings(c, user, entry, before, after, reason):
    """Values saved by that entry go back; only while each is still the one it saved."""
    stored = {row['key']: json.loads(row['value']) for row in c.all('SELECT key, value FROM settings')}
    current = {**statements.SETTING_DEFAULTS, **stored}
    _require(all(current.get(key) == value for key, value in after.items()))
    values = {key: before.get(key) if before.get(key) is not None else statements.SETTING_DEFAULTS.get(key, '') for key in after}
    for key, value in values.items():
        billing.set_setting(c, key, value, user)
    if 'dues_cents' in values:
        cycle.refresh_drafts(c)
    audit.log(c, user, entry['action'], entry['entity'], entry['entity_id'], after, values, reason=reason, reverts_id=entry['id'])


def _restore_areas(c, user, entry, before, after, reason):
    _require(areas.restore_plan(c, user, entry, before, after, reason))


def _move_back_to_areas(c, user, entry, before, after, reason):
    _require(areas.move_back(c, user, entry, before, after, reason))


def _restore_receipt_form(c, user, entry, before, after, reason):
    key = entry['entity_id']
    _require(json.loads(c.scalar('SELECT value FROM settings WHERE key = ?', (key,)) or 'null') == after)
    billing.set_setting(c, key, before, user)
    audit.log(c, user, entry['action'], 'setting', key, after, before, reason=reason, reverts_id=entry['id'])


def _restore_maynilad(c, user, entry, before, after, reason):
    period = entry['entity_id'][len(billing.BULK_KEY_PREFIX):]
    _require((billing.get_bulk_water(c, period) or {}) == after)
    admin.set_bulk_water(c, user, period, after or None, before or None, reason=reason, reverts_id=entry['id'])


def _restore_rates(c, user, entry, before, after, reason):
    """Rates are never edited: the version in force just before comes back as a new version with the same start date."""
    plan = billing.get_plan(c, entry['entity_id'])
    _require(plan is not None and billing.current_plan(c, plan['effective_from'])['id'] == plan['id'])
    previous = c.one('SELECT * FROM rate_plans WHERE effective_from < ? OR (effective_from = ? AND created_at < ?) '
                     'ORDER BY effective_from DESC, created_at DESC LIMIT 1',
                     (plan['effective_from'], plan['effective_from'], plan['created_at']))
    if previous is None:
        raise UserError('There are no earlier rates to go back to. Save a new rate version instead.')
    now = db.now()
    label = f"{previous['label']} (put back {db.office_day(now)})"
    if c.scalar('SELECT 1 FROM rate_plans WHERE label = ? AND effective_from = ?', (label, plan['effective_from'])):
        label = f"{previous['label']} (put back {db.office_minute(now)})"
    config = json.loads(previous['config'])
    new_id = c.insert('rate_plans', {'label': label, 'config': previous['config'], 'effective_from': plan['effective_from'], 'note': reason,
                                     'created_at': now, 'created_by': user['id']})
    audit.log(c, user, 'rate_plan.create', 'rate_plan', new_id, {'config': json.loads(plan['config'])},
              {'label': label, 'effective_from': plan['effective_from'], 'config': config}, reason=reason, reverts_id=entry['id'])
    cycle.refresh_drafts(c)


def _restore_role(c, user, entry, before, after, reason):
    person = admin.load_user(c, entry['entity_id'])
    _require(person['role'] == after['role'])
    admin.set_role(c, user, person, before['role'], reason=reason, reverts_id=entry['id'])


def _restore_profile(c, user, entry, before, after, reason):
    person = admin.load_user(c, entry['entity_id'])
    _require(person['username'] == after['username'] and person['display_name'] == after['display_name'])
    auth.update_profile(c, user, person, before['username'], before['display_name'], reason=reason, reverts_id=entry['id'])


def _set_active(active):
    def handler(c, user, entry, before, after, reason):
        person = admin.load_user(c, entry['entity_id'])
        _require(bool(person['active']) != active)
        admin.set_active(c, user, person, active, reason=reason, reverts_id=entry['id'])
    return handler


def _alert(open_again):
    def handler(c, user, entry, before, after, reason):
        alert = c.one('SELECT kind, key, resolved_at FROM alerts WHERE id = ?', (entry['entity_id'],))
        _require(alert is not None and bool(alert['resolved_at']) == open_again)
        if open_again:
            c.execute('UPDATE alerts SET resolved_at = NULL, resolved_by = NULL WHERE id = ?', (entry['entity_id'],))
        else:
            alerts.resolve_alert(c, alert['kind'], alert['key'], user)
        audit.log(c, user, 'alert.reopen' if open_again else 'alert.resolve', 'alert', entry['entity_id'],
                  {'alert_state': 'done' if open_again else 'open'}, {'alert_state': 'open' if open_again else 'done'},
                  reason=reason, reverts_id=entry['id'])
    return handler


UNDO = {
    'payment.record': _void_payment, 'payment.restore': _void_payment, 'payment.void': _restore_payment, 'receipt.spoil': _unspoil,
    'bill.issue': _cancel_bill, 'bill.cancel': _remake_bill, 'bill.discard': _remake_bill, 'bill.restore': _discard_bill,
    'bill.make_drafts': _discard_drafts, 'bill.charges': _restore_draft_values('other_lines'),
    'bill.dues_months': _restore_draft_values('months'), 'bill.notes': _restore_notes, 'penalty.post': _undo_penalties,
    'period.change': _restore_period,
    'payment.september_dues': _put_back_on_october,
    'reading.save': _clear_reading, 'reading.edit': _restore_reading, 'reading.clear': _put_reading_back, 'meter.replace': _restore_meter,
    'account.create': _close_account, 'account.import_create': _close_account, 'account.update': _restore_account,
    'account.type_check': _restore_account, 'account.import_update': _restore_account, 'account.adjust': _reverse_adjustment, 'account.archive': _bring_back,
    'cash_drawer.close': _void_closing, 'cash_drawer.correct_opening': _restore_opening,
    'areas.save': _restore_areas, 'areas.move': _move_back_to_areas,
    'settings.update': _restore_settings, 'settings.receipt_form': _restore_receipt_form, 'maynilad.save': _restore_maynilad,
    'rate_plan.create': _restore_rates, 'user.role': _restore_role, 'user.profile': _restore_profile, 'user.create': _set_active(False),
    'user.activate': _set_active(False), 'user.deactivate': _set_active(True), 'alert.resolve': _alert(True), 'alert.reopen': _alert(False),
}

_NOTHING = 'Nothing was changed by this, so there is nothing to undo.'
_SYNC = 'Change it back in Admin > Sync.'
_IMPORT_REVIEW = 'While the import is not applied yet, upload the workbook again to start over. After that, undo the homeowner’s own entries.'
NOT_UNDOABLE = {
    'areas.move_back': 'Move the homeowners again on Homeowners > Areas.',
    'year_sheet.save': 'Read the right workbook again (Reports > Totals per phase): its figures take the place of these.',
    'reading.average': 'Correct the reading on the readings page, or bill the average again from the bill’s page.',
    'payment.excel_days': 'Done by an update: Excel had already counted this receipt. If it had not, void the payment and record it again.',
    'payment.number': 'Done by an update: only the paper name in front of the number was dropped. Nothing else changed.',
    'payment.paper': 'Done by an update: the receipt was written on that paper. If it was not, void the payment and record it again.',
    'payment.dues_months': 'Change the months again on the receipt’s page (Payments > the receipt).',
    'payment.september_dues_undo': 'Void the November receipt and record it again: it is then taken as settled in Excel.',
    'payment.early_receipt': 'Void the receipt and record it again: what it paid is then worked out again.',
    'payment.off_statement': 'Void the payment and record it again: the statement lines it paid stay owed.',
    'receipt.unspoil': 'Record the receipt as spoiled again (Payments > Spoiled receipts).',
    'payment.free_number': 'The payment stays voided. If it was real, take back its void; it comes back under a marked number.',
    'bill.discard_drafts': 'Press “Make draft bills” on the Bills page to make them again.',
    'bill.add_charge': 'This entry is from before charges could be undone. Remove the charge from the draft bill.',
    'bill.remove_charge': 'This entry is from before charges could be undone. Add the charge to the draft bill again.',
    'penalty.undo': 'Press “Add penalties” on the Penalties page to add them again.',
    'meter.restore': 'Use “Meter replaced” on the readings page to record the new meter again.',
    'account.unarchive': 'Open the homeowner and archive it again.',
    'account.delete': 'A deleted homeowner cannot come back. Add the homeowner again.',
    'account.adjust_undo': 'Correct the balance again on the homeowner’s page.',
    'account.dues_prepaid': 'Set the month again on Homeowners > Dues paid before the system. Dues it took back are charged again with Correct the balance.',
    'cash_drawer.open': 'A day stays open once opened. If the count was wrong, use “Correct the opening” on that day’s page.',
    'cash_drawer.void_closing': 'Count the drawer and close the day again. The voided closing stays in the day’s history.',
    'cash_drawer.take_out': 'Void it on that day’s page in Cashier > Cash drawer.',
    'cash_drawer.void_take_out': 'Record the cash taken to the bank again on the Cash drawer page.',
    'cash_out.voucher': 'Void the cash/check voucher on its page (Accounting > Cash out).',
    'cash_out.refund': 'Void the refund on its page (Accounting > Cash out).',
    'cash_out.void': 'Record the cash/check voucher or refund again (Accounting > Cash out) with the same CV number.',
    'cash_out.check_no': 'Type the right check number on the voucher’s page (Accounting > Cash out).',
    'petty_cash.set_up': 'Set the fund again on Accounting > Petty cash > Fund amount.',
    'petty_cash.request': 'Cancel the report on its page (Accounting > Petty cash > Replenish).',
    'petty_cash.refill': 'Cancel the report on its page (Accounting > Petty cash > Replenish): the CV of the refill is voided with it.',
    'petty_cash.cancel': 'Make the report again on Accounting > Petty cash > Replenish. Its vouchers are waiting there.',
    'transmittal.cut': 'Set the time again on Accounting > Transmittal slip and cash out.',
    'gate.record': 'Void the amount on Accounting > Gate collection, with the reason, then enter the right one.',
    'gate.void': 'Enter the amount of that day again on Accounting > Gate collection.',
    'payment.assign': 'Void the payment, then record it again for the right homeowner (its number can be freed after the void).',
    'cashier_note.add': 'Mark the note done on Cashier > To settle.',
    'cashier_note.done': 'Leave the note again on the payment or homeowner page.',
    'cashbook.same': 'If it is another receipt after all, record it at the cashier; the cashier asks about the number.',
    'cashbook.not_same': 'If it is the same receipt, leave this one out or void the payment.',
    'cashbook.load_unnamed': 'Each payment has its own entry and can be voided by itself.',
    'cashbook.name': 'Each payment has its own entry and can be voided by itself.',
    'cashbook.upload': 'Nothing is recorded by uploading. Leave out the receipts that should not be loaded.',
    'cashbook.pick': 'Choose another homeowner for the receipt. If it is recorded already, void the payment.',
    'cashbook.leave_out': 'Bring it back in Cashier > Excel receipts.',
    'cashbook.bring_back': 'Leave it out again in Cashier > Excel receipts.',
    'cashbook.load': 'Each payment has its own entry and can be voided by itself.',
    'deposit.count': 'Count the cash again in Cashier > Daily collections.',
    'user.password_change': 'Passwords are never kept, so the old one cannot come back. Reset the password in Admin > Users.',
    'user.require_password_change': 'The person chooses a new password at their next sign-in; nothing else changes.',
    'signature.save': 'The person saves the right picture again in My signature.',
    'signature.remove': 'The person saves the picture again in My signature.',
    'auth.sign_in': _NOTHING, 'auth.sign_out': _NOTHING, 'auth.sign_in_failed': _NOTHING, 'lock.take_over': _NOTHING,
    'import.upload': _IMPORT_REVIEW, 'import.issue': _IMPORT_REVIEW, 'import.skip_all': _IMPORT_REVIEW,
    'import.map_type_codes': _IMPORT_REVIEW,
    'import.apply': 'To take a whole import back, restore the backup made before it (RESTORE BACKUP.bat on the server computer).',
    'backup.download': _NOTHING, 'backup.lists': _NOTHING, 'backup.restore': 'Restore the “before-restore” backup the same way (RESTORE BACKUP.bat on the main computer).',
    'backup.copies': _NOTHING, 'backup.excel': _NOTHING, 'export': _NOTHING,
    'sync.enable': _SYNC, 'sync.disable': _SYNC, 'sync.node_create': _SYNC, 'sync.node_revoke': _SYNC, 'sync.hub_set': _SYNC,
    'sync.conflict_resolve': 'The other offices already follow the decision. Correct the record itself.',
}
