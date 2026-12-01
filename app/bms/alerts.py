"""Open-issue alerts shown under the bell. One row per (kind, key); raising again reopens it."""
from . import db

KINDS = frozenset({
    'readings_missing', 'reading_flag', 'bills_draft', 'overdue', 'disconnect_candidate',
    'import_issue', 'sync_conflict', 'sync_error', 'policy_unconfirmed', 'copy_failed', 'type_check',
    'to_settle',
})
SEVERITIES = ('info', 'warn', 'urgent')


# Raised again by just opening a report: marked as done, they stay done until the numbers in them change.
STAYS_DONE = ('overdue', 'disconnect_candidate')
STATES = {'all': '', 'open': ' WHERE a.resolved_at IS NULL', 'done': ' WHERE a.resolved_at IS NOT NULL'}


def raise_alert(c, kind, key, title, link, severity='warn'):
    if kind not in KINDS:
        raise ValueError(f'Unknown alert kind: {kind!r}')
    if severity not in SEVERITIES:
        raise ValueError(f'Unknown alert severity: {severity!r}')
    if kind in STAYS_DONE and c.scalar('SELECT 1 FROM alerts WHERE kind = ? AND key = ? AND title = ? AND resolved_by IS NOT NULL',
                                       (kind, str(key), title)):
        return
    c.execute(
        'INSERT INTO alerts (id, kind, key, title, link, severity, created_at) VALUES (?, ?, ?, ?, ?, ?, ?) '
        'ON CONFLICT (kind, key) DO UPDATE SET title = excluded.title, link = excluded.link, '
        'severity = excluded.severity, '
        # A reopened alert counts as new; one still open keeps its original age.
        'created_at = CASE WHEN alerts.resolved_at IS NULL THEN alerts.created_at ELSE excluded.created_at END, '
        'resolved_at = NULL, resolved_by = NULL',
        (db.new_id(), kind, str(key), title, link, severity, db.now()),
    )


def sync_type_checks(c):
    """One alert while any homeowner's type still has to be confirmed (no water bill is made for them until then)."""
    waiting = c.scalar("SELECT COUNT(*) FROM accounts WHERE type_check <> '' AND archived_status = ''")
    if waiting:
        raise_alert(c, 'type_check', 'all', f'{waiting:,} homeowner{"" if waiting == 1 else "s"} get no water bill until the type '
                    '(residential or commercial) is checked.', '/type-checks', 'warn')
    else:
        resolve_alert(c, 'type_check', 'all', None)


def sync_to_settle(c):
    """One alert while payments without a homeowner or notes of the cashier wait on Cashier > To settle."""
    from .cashier import NAME_LATER_ID
    names = c.scalar("SELECT COUNT(*) FROM payments WHERE account_id = ? AND status = 'posted'", (NAME_LATER_ID,))
    notes = c.scalar("SELECT COUNT(*) FROM cashier_notes WHERE status = 'open'")
    if names or notes:
        raise_alert(c, 'to_settle', 'all', f'{names:,} payment{"" if names == 1 else "s"} without a homeowner and {notes:,} '
                    f'note{"" if notes == 1 else "s"} of the cashier to settle.', '/payments/to-settle', 'warn')
    else:
        resolve_alert(c, 'to_settle', 'all', None)


def resolve_alert(c, kind, key, user):
    """Returns True if an open alert was closed."""
    affected = c.execute(
        'UPDATE alerts SET resolved_at = ?, resolved_by = ? WHERE kind = ? AND key = ? AND resolved_at IS NULL',
        (db.now(), user['id'] if user else None, kind, str(key)),
    ).rowcount
    return affected == 1


def reopen(c, alert_id):
    """Put an alert marked as done back among the open ones. Returns True if it was done."""
    return c.execute('UPDATE alerts SET resolved_at = NULL, resolved_by = NULL WHERE id = ? AND resolved_at IS NOT NULL',
                     (alert_id,)).rowcount == 1


def listed(c, state, limit, offset=0):
    """Open alerts first (most severe first), then the done ones, newest first. Nothing leaves the list."""
    return c.all(
        'SELECT a.*, u.display_name AS resolved_by_name FROM alerts a LEFT JOIN users u ON u.id = a.resolved_by' + STATES[state] +
        " ORDER BY CASE WHEN a.resolved_at IS NOT NULL THEN 3 WHEN a.severity = 'urgent' THEN 0 WHEN a.severity = 'warn' THEN 1 ELSE 2 END, "
        'COALESCE(a.resolved_at, a.created_at) DESC, a.id LIMIT ? OFFSET ?', (limit, offset))


def count_all(c):
    return c.scalar('SELECT COUNT(*) FROM alerts')


def count_open(c):
    return c.scalar('SELECT COUNT(*) FROM alerts WHERE resolved_at IS NULL')
