"""The activity log in words: what each action is called, what changed field by field, and where its record is.

Reads only. Entries are written by bms/audit.py; taking one back is bms/undo.py.
"""
import json
import re
from dataclasses import dataclass

from . import areas, billing, db, receipts, statements
from .cash_drawer import DENOMINATIONS, LOOSE_COINS, denomination_label
from .money import format_pesos

GROUPS = {
    'payments': 'Payments', 'bills': 'Bills and statements', 'readings': 'Readings and meters', 'homeowners': 'Homeowners',
    'drawer': 'Cash drawer', 'accounting': 'Accounting', 'settings': 'Settings and rates', 'people': 'Users and sign-in', 'import': 'Excel import',
    'other': 'Backup, downloads and other',
}

# action -> (what happened, group). Every action the code logs is listed here (tests/test_activity.py checks it).
ACTIONS = {
    'payment.record': ('Payment recorded', 'payments'),
    'payment.void': ('Payment voided', 'payments'),
    'payment.dues_months': ('Dues months of a receipt changed', 'payments'),
    'payment.restore': ('Voided payment brought back', 'payments'),
    'payment.free_number': ('Receipt number of a voided payment freed', 'payments'),
    'receipt.spoil': ('Spoiled receipt recorded', 'payments'),
    'receipt.unspoil': ('Spoiled receipt taken back', 'payments'),
    'bill.make_drafts': ('Draft bills made', 'bills'),
    'bill.discard_drafts': ('Draft bills taken back', 'bills'),
    'bill.issue': ('Bill issued', 'bills'),
    'bill.cancel': ('Bill cancelled', 'bills'),
    'bill.discard': ('Draft bill discarded', 'bills'),
    'bill.restore': ('Bill made again as a draft', 'bills'),
    'bill.charges': ('Charges on a draft bill changed', 'bills'),
    'bill.add_charge': ('Charge added to a draft bill', 'bills'),
    'bill.remove_charge': ('Charge removed from a draft bill', 'bills'),
    'bill.dues_months': ('Dues months on a draft bill changed', 'bills'),
    'bill.notes': ('Statement notes changed', 'bills'),
    'penalty.post': ('Penalties added', 'bills'),
    'penalty.undo': ('Penalties taken back', 'bills'),
    'period.change': ('Billing month changed', 'bills'),
    'reading.save': ('Reading entered', 'readings'),
    'reading.edit': ('Reading corrected', 'readings'),
    'reading.clear': ('Reading taken back', 'readings'),
    'reading.average': ('Reading billed as an average', 'readings'),
    'meter.replace': ('Meter replaced', 'readings'),
    'meter.restore': ('Meter replacement taken back', 'readings'),
    'account.create': ('Homeowner added', 'homeowners'),
    'account.update': ('Homeowner details changed', 'homeowners'),
    'account.type_check': ('Homeowner type checked', 'homeowners'),
    'areas.save': ('Areas of a phase changed', 'homeowners'),
    'areas.move': ('Homeowners moved to an area', 'homeowners'),
    'areas.move_back': ('Homeowners moved back to their areas', 'homeowners'),
    'account.archive': ('Homeowner archived', 'homeowners'),
    'account.unarchive': ('Homeowner brought back from the archive', 'homeowners'),
    'account.delete': ('Homeowner deleted from the archive', 'homeowners'),
    'account.adjust': ('Balance corrected', 'homeowners'),
    'account.adjust_undo': ('Balance correction taken back', 'homeowners'),
    'account.dues_prepaid': ('Dues paid before the system set', 'homeowners'),
    'account.import_create': ('Homeowner added from Excel', 'import'),
    'account.import_update': ('Homeowner changed from Excel', 'import'),
    'cash_drawer.open': ('Cash drawer opened', 'drawer'),
    'cash_drawer.correct_opening': ('Opening cash corrected', 'drawer'),
    'cash_drawer.close': ('Cash drawer closed', 'drawer'),
    'cash_drawer.void_closing': ('Closing voided', 'drawer'),
    'cash_drawer.take_out': ('Cash taken to the bank', 'drawer'),
    'cash_drawer.void_take_out': ('Cash taken to the bank voided', 'drawer'),
    'cash_out.voucher': ('Cash/check voucher paid out', 'accounting'),
    'cash_out.refund': ('Money of a receipt given back (refund)', 'accounting'),
    'cash_out.void': ('Cash/check voucher or refund voided', 'accounting'),
    'cash_out.check_no': ('Check number of a voucher saved', 'accounting'),
    'petty_cash.set_up': ('Petty cash fund set', 'accounting'),
    'petty_cash.request': ('Petty cash replenishment report made', 'accounting'),
    'petty_cash.refill': ('Petty cash refilled', 'accounting'),
    'petty_cash.cancel': ('Petty cash replenishment report cancelled', 'accounting'),
    'transmittal.cut': ('Morning cut-off of the transmittal slip set', 'accounting'),
    'gate.record': ('Gate collection entered', 'accounting'),
    'gate.void': ('Gate collection voided', 'accounting'),
    'deposit.count': ('Cash counted for the bank', 'drawer'),
    'payment.assign': ('Homeowner named for a payment', 'payments'),
    'cashier_note.add': ('Note left for the office', 'payments'),
    'cashier_note.done': ('Note for the office settled', 'payments'),
    'cashbook.same': ('Workbook receipt is a payment already recorded', 'payments'),
    'cashbook.not_same': ('Workbook receipt is a payment of its own', 'payments'),
    'cashbook.load_unnamed': ('Workbook receipts without a name recorded', 'payments'),
    'cashbook.name': ('Payments given to their homeowners from the cashier workbook', 'payments'),
    'cashbook.upload': ('Cashier workbook uploaded', 'payments'),
    'cashbook.pick': ('Homeowner chosen for a workbook receipt', 'payments'),
    'cashbook.leave_out': ('Workbook receipt left out', 'payments'),
    'cashbook.bring_back': ('Workbook receipt brought back', 'payments'),
    'payment.excel_days': ('Receipt of the Excel days put right', 'payments'),
    'payment.off_statement': ('Receipt put on bills already off the Excel statement', 'payments'),
    'payment.early_receipt': ('November receipt put on what it paid', 'payments'),
    'payment.september_dues_undo': ('September dues receipt put back on October', 'payments'),
    'payment.september_dues': ('September dues receipt taken off October', 'payments'),
    'payment.paper': ('Receipt moved to the right kind of paper', 'payments'),
    'payment.number': ('Receipt number written without AR, OR or SI in front', 'payments'),
    'cashbook.load': ('Payments recorded from the cashier workbook', 'payments'),
    'settings.update': ('Settings changed', 'settings'),
    'settings.receipt_form': ('Receipt printing adjusted', 'settings'),
    'maynilad.save': ('Maynilad figures saved', 'settings'),
    'year_sheet.save': ('Yearly Excel sheet read', 'import'),
    'rate_plan.create': ('New water rates saved', 'settings'),
    'user.create': ('Person added', 'people'),
    'user.role': ('Role changed', 'people'),
    'user.profile': ('Name or username changed', 'people'),
    'user.activate': ('Account turned on', 'people'),
    'user.deactivate': ('Account turned off', 'people'),
    'user.password_change': ('Password changed', 'people'),
    'user.require_password_change': ('Told to choose a new password', 'people'),
    'signature.save': ('Signature picture saved', 'people'),
    'signature.remove': ('Signature picture removed', 'people'),
    'auth.sign_in': ('Signed in', 'people'),
    'auth.sign_out': ('Signed out', 'people'),
    'auth.sign_in_failed': ('Sign-in refused (wrong password)', 'people'),
    'lock.take_over': ('Editing taken over', 'other'),
    'alert.resolve': ('Alert marked as done', 'other'),
    'alert.reopen': ('Alert opened again', 'other'),
    'import.upload': ('Workbook uploaded', 'import'),
    'import.issue': ('Import problem decided', 'import'),
    'import.skip_all': ('Import problems left out', 'import'),
    'import.map_type_codes': ('Import type codes set', 'import'),
    'import.apply': ('Import applied', 'import'),
    'backup.download': ('Backup downloaded', 'other'),
    'backup.lists': ('All lists downloaded', 'other'),
    'backup.restore': ('Backup restored', 'other'),
    'backup.copies': ('Copies saved on the main computer', 'other'),
    'backup.excel': ('Excel copy downloaded', 'other'),
    'export': ('List downloaded', 'other'),
    'sync.enable': ('Sync switched on', 'other'),
    'sync.disable': ('Sync switched off', 'other'),
    'sync.node_create': ('Office computer added', 'other'),
    'sync.node_revoke': ('Office computer removed', 'other'),
    'sync.conflict_resolve': ('Sync conflict decided', 'other'),
    'sync.hub_set': ('Online server connection saved', 'other'),
}

LABELS = {
    'account_no': 'Account no.', 'name': 'Name', 'address': 'Address', 'category': 'Type', 'type_check': 'Type to check', 'has_water': 'Water from the HOA (1 yes, 0 no)', 'has_dues': 'Monthly dues (1 yes, 0 no)', 'dues_taken_off_cents': 'Unpaid dues taken off', 'drafts_discarded': 'Draft bills discarded', 'water_source': 'Water source',
    'former_owner': 'Former owner', 'notes': 'Notes', 'status': 'Status', 'route': 'Route', 'area': 'Area', 'areas': 'Areas', 'marked_papers': 'Colour printed on', 'meter_no': 'Meter no.',
    'start_reading': 'Starting reading', 'installed_on': 'Date installed', 'previous': 'Previous reading', 'present': 'Present reading',
    'read_on': 'Date read', 'flag': 'Flag', 'old_meter_used': 'Old meter’s m³', 'm3': 'Average m³ billed', 'basis': 'How the average was worked out', 'receipt_type': 'Receipt', 'receipt_no': 'Receipt no.', 'amount_cents': 'Amount',
    'paid_on': 'Date paid', 'method': 'Paid by', 'purpose': 'Kind of payment', 'for': 'For', 'dues_months': 'Dues months',
    'statement_no': 'Statement no.', 'total_cents': 'Amount of this bill', 'prior_balance_cents': 'Previous balance', 'due_on': 'Due date',
    'other_lines': 'Other charges', 'months': 'Months of dues', 'show_penalty': 'Penalty note', 'show_disconnection': 'Disconnection notice',
    'note': 'Note', 'count': 'How many', 'made_at': 'Made at', 'value': 'Billing month', 'opening_cents': 'Opening cash',
    'opening_counts': 'Opening count', 'opening_note': 'Opening note', 'expected_opening_cents': 'Left the day before',
    'difference_cents': 'Difference', 'counts': 'Count', 'business_date': 'Business day', 'closing_cents': 'Ending cash',
    'earned_cents': 'Earned', 'cash_collected_cents': 'Cash collected', 'removed_cents': 'Taken out for the bank', 'taken_out_cents': 'Taken to the bank during the day', 'role': 'Role',
    'username': 'Username', 'active': 'Account is on', 'label': 'Name of this version', 'effective_from': 'Starts on',
    'config': 'Rates', 'computer': 'From computer', 'filename': 'File', 'period': 'Billing month', 'problem': 'Problem',
    'decision': 'Decision', 'editing': 'Who is editing', 'alert_state': 'Alert', 'format': 'File type', 'rows': 'Rows',
    'kept': 'Records before it kept as', 'from': 'From', 'to': 'To', 'bytes': 'File size (bytes)', 'files': 'Files', 'type': 'Picture type', 'hub_url': 'Online server',
    'choice': 'Decision', 'owed': 'Old balance to carry', 'penalties': 'Penalties', 'posted': 'Balance line',
    'maynilad_bill_cents': 'Total Maynilad bill', 'maynilad_m3': 'Maynilad cubic metres', 'loss_cents': 'System loss amount', 'meters': 'Mother meters',
    'loss_m3': 'System loss cubic metres', 'subsidy_percent': 'HOA subsidy (%)', 'charge_loss': 'System loss charged to homeowners', 'dues_cents': 'Monthly dues (per month)',
    'penalty_rate_percent': 'Penalty rate (%)', 'policy_confirmed': 'Billing rules confirmed',
    'policy_confirmed_at': 'Rules confirmed at', 'association_name': 'Association name', 'association_address': 'Association address',
    'association_contact': 'Contact number or email', 'penalty_note': 'Penalty note text', 'disconnection_note': 'Disconnection note text',
    'payment_instructions': 'How to pay', 'issue_day': 'Day bills are issued', 'due_day': 'Day bills are due',
    'penalty_day': 'First day of penalty', 'show_penalty_note': 'Print the penalty note',
    'show_disconnection_note': 'Print the disconnection notice', 'dues_on_water_bill': 'Monthly dues on the water bill',
    'maynilad_rate_per_m3': 'Maynilad rate per m³', 'disconnect_after_months': 'Months unpaid before disconnection',
    'owed_current_cents': 'Current bill', 'owed_previous_cents': 'Previous bill', 'owed_old_cents': 'Old accounts',
    'owed_system_loss_cents': 'System loss', 'owed_penalty_cents': 'Penalty',
    'october_cents': 'October dues', 'later_receipt': 'Receipt that pays October', 'month_moved': 'Dues month it was on (statement)',
    'balance_cents': 'Balance taken out', 'readings': 'Readings taken out', 'created': 'Homeowners added', 'updated': 'Homeowners updated', 'homeowners': 'Homeowners', 'statements': 'Statements',
}
_LABEL_ORDER = {key: index for index, key in enumerate(LABELS)}
# Keys that only undo needs (record ids and moments): never shown as a change. `reason` has its own line.
HIDDEN = frozenset({'account_id', 'phase_id', 'ledger_entry', 'ledger_entries', 'closing_id', 'old_meter_id', 'old_meters', 'new_meter_id', 'reading_id', 'reading_row',
                    'restored_from', 'started_at', 'finished_at', 'made_at', 'entered_by', 'entered_at', 'policy_confirmed_by', 'reason',
                    'local_id', 'bill_ids', 'settled_entry', 'later_payment', 'area_plan', 'area_of', 'area_id'})
STORED_DATE = re.compile(r'\d{4}-\d{2}-\d{2}')
STORED_MONTH = re.compile(r'\d{4}-(0[1-9]|1[0-2])')
STORED_MOMENT = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z?')
NAMED_VALUES = {
    'method': receipts.METHOD_LABELS, 'receipt_type': receipts.RECEIPT_TYPES,
    'purpose': {'bill': 'Water bill', 'dues': 'Monthly dues', 'misc': 'Miscellaneous'},
    'role': {'admin': 'Administrator', 'staff': 'Office staff', 'cashier': 'Cashier'},
}
EMPTY = '—'


@dataclass(frozen=True)
class Change:
    label: str
    before: str
    after: str


def title(action):
    return ACTIONS.get(action, (action.replace('.', ' ').replace('_', ' ').capitalize(), 'other'))[0]


def group_actions(group):
    return tuple(action for action, (_, its_group) in ACTIONS.items() if its_group == group)


def load_snapshot(text):
    """A stored before/after snapshot as a dict ({} when there is none or it is not one)."""
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def reason_of(entry):
    """The reason on the entry; entries written before 2026-11-30 kept it inside the snapshot."""
    after = load_snapshot(entry['after'])
    return entry['reason'] or str(after.get('reason') or after.get('note') or '')


def changes(entry):
    """What changed, field by field, in words. A new record has no "before" column values."""
    before, after = load_snapshot(entry['before']), load_snapshot(entry['after'])
    found = []
    for key in sorted({*before, *after}, key=lambda k: (_LABEL_ORDER.get(k, len(LABELS)), k)):
        if key in HIDDEN or (key == 'note' and entry['action'].startswith(('cash_drawer.', 'rate_plan.'))):
            continue
        was, now = _show(key, before[key]) if key in before else EMPTY, _show(key, after[key]) if key in after else EMPTY
        if was != now or key not in before:
            found.append(Change(LABELS.get(key, key.replace('_', ' ').capitalize()), was, now))
    return found


def summary(entry, limit=3):
    """One line for the list: the first few changes."""
    parts = []
    for change in [ch for ch in changes(entry) if (ch.before, ch.after) != (EMPTY, EMPTY)][:limit]:
        parts.append(f'{change.label}: {change.before} to {change.after}' if change.before != EMPTY else f'{change.label}: {change.after}')
    return '; '.join(parts)


def _show(key, value):
    if value is None or value == '' or value == [] or value == {}:
        return EMPTY
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    if key.endswith('_cents') and isinstance(value, int):
        return format_pesos(value) if value >= 0 else f'-{format_pesos(-value)}'
    if key in ('opening_counts', 'counts'):
        return _counts(value)
    if key == 'other_lines':
        return '; '.join(f'{statements.other_line_label(line)} {format_pesos(line["amount_cents"])}' for line in value)
    if key == 'config':
        return '; '.join(f"{category.title()}: " + ', '.join(
            f"{billing.bracket_label(bracket)} {format_pesos(bracket.cents)}{'' if bracket.flat else ' per m³'}"
            for bracket in billing.plan_brackets(value, category)) for category in value)
    if isinstance(value, dict):
        return '; '.join(f'{LABELS.get(k, str(k))}: {_show(str(k), v)}' for k, v in value.items())
    if isinstance(value, list):
        return ', '.join(_show(key, item) for item in value)
    text = NAMED_VALUES.get(key, {}).get(value, str(value))
    if STORED_MOMENT.fullmatch(text):
        return db.office_minute(text)
    if STORED_DATE.fullmatch(text):
        return statements.long_date(text)
    if STORED_MONTH.fullmatch(text):
        return statements.month_label(text)
    return text.capitalize() if key in ('category', 'status', 'flag', 'decision', 'alert_state') else text


def _counts(value):
    counts = json.loads(value) if isinstance(value, str) else value
    pieces = [f'{counts[str(d)]} × {denomination_label(d)}' for d in DENOMINATIONS if counts.get(str(d))]
    if counts.get(LOOSE_COINS):
        pieces.append(f'coins {format_pesos(counts[LOOSE_COINS])}')
    return ', '.join(pieces) or 'No cash'


def record_href(entry):
    """Where the record itself is on screen, or ''."""
    entity, entity_id = entry['entity'], entry['entity_id']
    fixed = {'settings': '/admin', 'setting': '/admin', 'rate_plan': '/admin/rates', 'alert': '/alerts', 'sync': '/admin/sync',
             'sync_node': '/admin/sync', 'database': '/admin/backup', 'export': '/reports'}
    if entity in fixed:
        if entity_id.startswith(areas.KEY_PREFIX):
            return f'/accounts/areas?phase={entity_id[len(areas.KEY_PREFIX):]}'
        return '/cycle' if entity_id == 'current_period' else fixed[entity]
    paths = {'account': '/accounts/{id}', 'payment': '/payments/{id}', 'bill': '/cycle/bills/{id}', 'user': '/admin/users/{id}',
             'cash_drawer': '/cash-drawer/{id}', 'import_batch': '/import/{id}', 'period': '/cycle/bills?period={id}'}
    if entity == 'reading':
        return f"/accounts/{entry['account_id']}" if entry['account_id'] else ''
    if entity == 'user' and entity_id == 'unknown':
        return ''
    return paths[entity].format(id=entity_id) if entity in paths else ''
