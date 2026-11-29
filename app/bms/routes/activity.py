"""Activity log screens: the list, one entry with what changed, and undoing it."""
import math
import re
from datetime import date, timedelta
from urllib.parse import urlencode

from .. import UserError, activity, audit, db, ui, undo
from ..http import DATE_PATTERN, NotFound, Redirect, Response, ShowPage, route

ADMIN_ONLY = ('admin',)
PAGE_SIZE = 50
TIMELINE_LIMIT = 50
EVERYONE_FILTER, SYSTEM_FILTER = 'all', 'system'
SORT_COLUMNS = {0: 'when', 1: 'who', 2: 'action', 3: 'record'}
ORDER = {'when': 'l.at', 'who': 'u.display_name', 'action': 'l.action', 'record': 'LOWER(l.record)'}
LOG_NO_QUERY = re.compile(r'(?:LOG-?)?([0-9A-F]{8})', re.IGNORECASE)
RECORD_FILTER = re.compile(r'([a-z_]{1,30}):([\w:.\-]{1,80})')
# Every list query: the entry, who did it, and the entry that undid it (in one query, not one per row).
COLUMNS = ('l.id, l.at, l.user_id, l.action, l.entity, l.entity_id, l.before, l.after, l.reason, l.record, l.account_id, l.reverts_id, '
           'u.display_name, u.username, v.id AS undone_by_id, v.at AS undone_at')
FROM = 'FROM audit_log l LEFT JOIN users u ON u.id = l.user_id LEFT JOIN audit_log v ON v.reverts_id = l.id'


@route('GET', '/activity', roles=ADMIN_ONLY)
def activity_list(req):
    group = req.list_filter('group', (EVERYONE_FILTER, *activity.GROUPS))
    start, end = _query_date(req, 'from'), _query_date(req, 'to')
    if start and end and start > end:
        raise UserError('The “From” date must be on or before the “To” date.')
    search = req.query.get('q', '').strip()[:80]
    record = req.query.get('record', '').strip()
    with db.connect() as c:
        people = c.all('SELECT id, display_name FROM users ORDER BY display_name')
        person = req.list_filter('person', (EVERYONE_FILTER, SYSTEM_FILTER, *(p['id'] for p in people)))
        where, params = _where(group, person, start, end, search, record)
        chosen = {k: v for k, v in (('group', group), ('person', person), ('from', start), ('to', end), ('q', search), ('record', record))
                  if v and v != EVERYONE_FILTER}
        sort = ui.Sort.from_query(req.query, '/activity' + ('?' + urlencode(chosen) if chosen else ''), SORT_COLUMNS)
        total = c.scalar(f'SELECT COUNT(*) FROM audit_log l{where}', params)
        pages = max(1, math.ceil(total / PAGE_SIZE))
        page = min(max(_int_or(req.query.get('page'), 1), 1), pages)
        order_sql, order_params = sort.order(ORDER, 'l.at DESC, l.id', 'l.at DESC, l.id')
        entries = c.all(f'SELECT {COLUMNS} {FROM}{where} ORDER BY {order_sql} LIMIT ? OFFSET ?',
                        params + order_params + (PAGE_SIZE, (page - 1) * PAGE_SIZE))
        record_name = _record_name(c, record)
    filters = ui.search_form(
        '/activity', search, label='Find an entry', placeholder='Log no., name, account, receipt, reason',
        hidden={**sort.params, 'record': record}, filtered=bool(chosen),
        extra=ui.join([
            ui.select('What happened', 'group', [(EVERYONE_FILTER, 'Everything'), *activity.GROUPS.items()], value=group),
            ui.select('Who', 'person', [(EVERYONE_FILTER, 'Everyone'), *((p['id'], p['display_name']) for p in people),
                                        (SYSTEM_FILTER, 'System or other office')], value=person),
            ui.field('From', 'from', type='date', value=start, required=False),
            ui.field('To', 'to', type='date', value=end, required=False)]))
    lead = (f'Everything recorded about {record_name}.' if record_name
            else 'Every action in the system: who did it, when, to which record, what changed and why.')
    body = ui.join([
        ui.heading('Activity log', lead), filters,
        _table(entries, sort=sort, empty='Nothing recorded for this filter.'),
        ui.pagination(page, pages, '/activity?' + urlencode({**chosen, **sort.params}), total=total, noun='entry')])
    return req.page('Activity log', body, active='activity', live=('audit_log',))


def _where(group, person, start, end, search, record):
    clauses, params = [], []
    if group != EVERYONE_FILTER:
        actions = activity.group_actions(group)
        clauses.append(f"l.action IN ({', '.join('?' for _ in actions)})")
        params += actions
    if person == SYSTEM_FILTER:
        clauses.append('l.user_id IS NULL')
    elif person != EVERYONE_FILTER:
        clauses.append('l.user_id = ?')
        params.append(person)
    if start:
        clauses.append('l.at >= ?')
        params.append(db.office_day_start(start))
    if end:
        clauses.append('l.at < ?')
        params.append(db.office_day_start((date.fromisoformat(end) + timedelta(days=1)).isoformat()))
    if record:
        entity, entity_id = _record_filter(record)
        if entity == 'account':  # a homeowner's history includes its bills, payments, readings and meters
            clauses.append("(l.account_id = ? OR (l.entity = 'account' AND l.entity_id = ?))")
            params += [entity_id, entity_id]
        else:
            clauses.append('l.entity = ? AND l.entity_id = ?')
            params += [entity, entity_id]
    if search:
        log_no = LOG_NO_QUERY.fullmatch(search)
        if log_no:
            clauses.append('l.id LIKE ?')
            params.append(log_no.group(1).lower() + '%')
        else:
            pattern = '%' + search.lower().replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
            clauses.append("(LOWER(l.record) LIKE ? ESCAPE '!' OR LOWER(l.reason) LIKE ? ESCAPE '!')")
            params += [pattern, pattern]
    return (' WHERE ' + ' AND '.join(clauses) if clauses else ''), tuple(params)


def _record_filter(text):
    found = RECORD_FILTER.fullmatch(text)
    if not found:
        raise NotFound('That record filter is not valid.')
    return found.groups()


def _record_name(c, record):
    return audit.describe(c, *_record_filter(record))[0] if record else ''


def _table(entries, *, sort=None, empty):
    rows = []
    for entry in entries:
        href = f"/activity/{entry['id']}"
        what = [ui.raw(f'<a href="{ui.esc(href)}">{ui.esc(activity.title(entry["action"]))}</a>')]
        if entry['undone_by_id']:
            what.append(ui.pill('Undone', 'neutral'))
        elif entry['reverts_id']:
            what.append(ui.pill('Undo', 'info'))
        log_no = audit.log_no(entry['id'])
        when = ui.join([ui.esc(db.office_minute(entry['at'])),
                        ui.raw('<span class="hint">'), ui.copyable(log_no), ui.raw('</span>')])
        detail = activity.summary(entry)
        what_cell = ui.join([ui.join(what, ' '), ui.raw(f'<span class="hint">{ui.esc(detail)}</span>') if detail else ''])
        rows.append([when, _who(entry), what_cell, _record_link(entry), activity.reason_of(entry) or activity.EMPTY])
    return ui.table(['When and log no.', 'Who', 'What happened', 'Record', 'Reason or remarks'], rows, empty=empty, sort=sort,
                    keys=[e['id'] for e in entries])


def _who(entry):
    return entry['display_name'] or 'System or other office'


def _record_link(entry):
    name = entry['record'] or activity.EMPTY
    href = activity.record_href(entry)
    return ui.raw(f'<a href="{ui.esc(href)}">{ui.esc(name)}</a>') if href and entry['record'] else name


@route('GET', '/activity/{id}', roles=ADMIN_ONLY)
def activity_entry(req):
    with db.connect() as c:
        body = _entry_page(c, req.user, _load_entry(c, req.params['id']))
    return req.page('Activity log', body, active='activity', live=('audit_log',))


def _load_entry(c, entry_id):
    entry = c.one(f'SELECT {COLUMNS} {FROM} WHERE l.id = ?', (entry_id,))
    if entry is None:
        raise NotFound('That log entry was not found.')
    return entry


def _entry_page(c, user, entry, *, error='', typed=''):
    log_no = audit.log_no(entry['id'])
    facts = [('Log no.', ui.copyable(log_no)), ('What happened', activity.title(entry['action'])),
             ('Who', f"{entry['display_name']} ({entry['username']})" if entry['display_name'] else _who(entry)),
             ('When', db.office_minute(entry['at'])), ('Record', _record_link(entry)),
             ('Record ID', ui.copyable(f"{entry['entity']}:{entry['entity_id']}")),
             ('Reason or remarks', activity.reason_of(entry) or 'None was typed.')]
    if entry['reverts_id']:
        facts.append(('This undoes', _log_link(entry['reverts_id'])))
    if entry['undone_by_id']:
        facts.append(('Undone by', ui.join([_log_link(entry['undone_by_id']), ui.esc(f" on {db.office_minute(entry['undone_at'])}")])))
    changed = activity.changes(entry)
    parts = [ui.heading(activity.title(entry['action']), crumbs=[('Activity log', '/activity'), log_no])]
    if error:
        parts.append(ui.notice(error, 'danger'))
    parts += [ui.facts(facts), ui.section('What changed', ui.table(
        ['Detail', 'Before', 'After'], [[ch.label, ch.before, ch.after] for ch in changed], empty='No values were changed by this.',
        fixed_order=True)), _undo_section(user, entry, typed)]
    timeline = c.all(f'SELECT {COLUMNS} {FROM} WHERE l.entity = ? AND l.entity_id = ? ORDER BY l.at DESC, l.id LIMIT ?',
                     (entry['entity'], entry['entity_id'], TIMELINE_LIMIT))
    links = [ui.button_link('/activity?' + urlencode({'record': f"{entry['entity']}:{entry['entity_id']}"}), 'Everything about this record',
                            kind='secondary')]
    if entry['account_id']:
        links.append(ui.button_link('/activity?' + urlencode({'record': f"account:{entry['account_id']}"}), 'Everything about this homeowner',
                                    kind='secondary'))
    if entry['user_id']:
        links.append(ui.button_link('/activity?' + urlencode({'person': entry['user_id']}), 'Everything this person did', kind='secondary'))
    parts.append(ui.section('History of this record', ui.join([
        _table(timeline, empty='Nothing else is recorded.'), ui.raw('<div class="form-actions">'), *links, ui.raw('</div>')])))
    return ui.join(parts)


def _undo_section(user, entry, typed):
    if entry['undone_by_id']:
        text = ui.raw(f'<p>This was already undone on {ui.esc(db.office_minute(entry["undone_at"]))}. See {_log_link(entry["undone_by_id"])}.</p>')
    elif not undo.is_undoable(entry):
        text = ui.raw(f'<p>{ui.esc(undo.NOT_UNDOABLE.get(entry["action"], "This kind of entry cannot be undone."))}</p>')
    else:
        text = ui.form(f"/activity/{entry['id']}/undo", user['csrf'],
                       ui.reason('Why is it being undone?', value=typed,
                                 hint='Required. The undo gets its own log entry with your name; nothing is erased.'),
                       'Undo this', danger=True, confirm=f'Undo “{activity.title(entry["action"])}”? The record goes back to how it was before.')
    return ui.section('Undo', text)


def _log_link(entry_id):
    return ui.raw(f'<a href="/activity/{ui.esc(entry_id)}">{ui.esc(audit.log_no(entry_id))}</a>')


@route('POST', '/activity/{id}/undo', roles=ADMIN_ONLY, reason=True)
def undo_entry(req, c):
    entry = _load_entry(c, req.params['id'])
    reason = req.text('reason', 'Reason', limit=ui.REASON_MAX)
    if entry['undone_by_id']:
        return Redirect(f"/activity/{entry['undone_by_id']}", ('info', 'This was already undone.'))
    try:
        undo.undo(c, req.user, entry, reason)
    except UserError as exc:  # back to the entry with the reason still typed; the transaction rolls back
        raise ShowPage('Activity log', _entry_page(c, req.user, entry, error=str(exc), typed=reason), active='activity', status=400) from None
    return Redirect(f"/activity/{undo.undone_by(c, entry['id'])['id']}",
                    ('success', f'{audit.log_no(entry["id"])} was undone. This is the entry that undid it.'))


@route('GET', '/payments/audit', roles=ADMIN_ONLY)
def old_audit_address(req):
    """The audit trail moved here; bookmarks on office computers still point at the old address."""
    return Response.redirect('/activity')


def _query_date(req, name):
    value = req.query.get(name, '').strip()
    try:
        return date.fromisoformat(value).isoformat() if DATE_PATTERN.fullmatch(value) else ''
    except ValueError:
        return ''


def _int_or(text, default):
    try:
        return int(text)
    except (TypeError, ValueError):
        return default
