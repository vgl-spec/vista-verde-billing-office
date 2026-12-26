"""Import batches: stage a parsed workbook, list and resolve its issues, reconcile, apply.

A batch is staged in local tables (never synced) and changes nothing real until `apply`, which runs
once per batch in a single transaction. Homeowners are matched by name, meter and address, never by the
workbook's row number alone: the office inserts new homeowners in the middle and renumbers everyone below
(Phase 2 was renumbered twice in three months), so a number can belong to somebody else next month.
"""
import json
import re
from collections import defaultdict
from datetime import date, timedelta

from .. import UserError, alerts, audit, billing, db, ledger
from ..money import format_reading, parse_pesos, parse_reading
from .workbook import CATEGORY_CODES, EXTRA_DUES, normalize_meter, normalize_name, unexplained_cents

NOTE_SOURCE = 'workbook'
PREVIOUS_ONLY_FLAG = 'Imported: previous reading only'
LINK_PREFERENCE = {'formula': 0, 'manual': 1, 'name_meter': 2, 'name': 3}
ISSUE_KINDS = {
    'missing_address': ('Homeowners with no address', 'Leave this homeowner out'),
    'unknown_type': ('Type code is not R (residential) or C / COMM (commercial)', 'Leave this homeowner out'),
    'duplicate_name': ('Same homeowner and meter listed twice', 'Leave this row out'),
    'reading_problem': ('Meter readings that cannot be used', 'Import without readings'),
    'unlinked_block': ('Statements (SOA) not matched to a homeowner', 'Ignore this statement and its balance'),
    'total_mismatch': ('Statement lines that do not add up to its total', 'Use the lines as they are'),
    'name_changed': ('Name is different from the one already saved', 'Keep the saved name'),
}
ACCOUNT_LEVEL_KINDS = ('missing_address', 'unknown_type', 'duplicate_name')
STATUSES = ('active', 'disconnected', 'closed')
# Our reading of the MRPH type column when it holds a status instead of R / COMM. These are only the
# defaults shown on the batch page; the office confirms or changes them before they are used.
TYPE_CODE_GUESSES = {
    '': ('residential', 'active', 'Nothing written; probably an ordinary home'),
    'RC': ('residential', 'active', 'Reconnected'),
    'TD': ('residential', 'disconnected', 'Temporarily disconnected'),
    'NC': ('residential', 'active', 'New connection'),
    'NO CONNECTION': ('residential', 'closed', 'No connection'),
    'UNINSTALLED': ('residential', 'closed', 'Meter taken out'),
    'SB': ('residential', 'active', 'Not sure what this code means'),
    'NO TENANT': ('residential', 'active', 'House is empty for now'),
    'REFUNDED': ('residential', 'closed', 'Deposit refunded; moved out'),
}
UNKNOWN_CODE_GUESS = ('residential', 'active', 'Not sure what this code means')
WORKBOOK_CODE_NOTE = 'Workbook code: '
# A status code the workbook keeps beside the type says only this much for sure.
CODE_STATUS = {'TD': 'disconnected', 'UNINSTALLED': 'closed'}


# --- staging ---------------------------------------------------------------------------------------

def find_by_hash(c, sha256):
    """The batch(es) already made from this exact file, first phase first."""
    return [row['id'] for row in c.all('SELECT id FROM import_batches WHERE sha256 = ? OR sha256 LIKE ? ORDER BY sha256',
                                       (sha256, sha256 + ':%'))]


def stage_all(c, workbooks, *, sha256, filename, user):
    """Stage every phase found in one file; the unique sha256 (+ phase) keeps a double upload to one batch each."""
    return [stage(c, parsed, sha256=sha256 if index == 0 else f'{sha256}:{parsed.phase}', filename=filename, user=user)
            for index, parsed in enumerate(workbooks)]


def phase_id_of(c, code):
    phase_id = c.scalar('SELECT id FROM phases WHERE code = ?', (code,))
    if phase_id is None:
        raise UserError(f'Phase {code} is not set up in the system yet. Add it in Homeowners, then upload again.')
    return phase_id


def stage(c, parsed, *, sha256, filename, user):
    """Store a parsed workbook as a batch in review; returns its id."""
    batch_id = db.new_id()
    c.execute('INSERT INTO import_batches (id, sha256, filename, period, phase, uploaded_by, uploaded_at) VALUES (?, ?, ?, ?, ?, ?, ?)',
              (batch_id, sha256, filename[:200], parsed.period, parsed.phase, user['id'], db.now()))
    saved = c.all('SELECT a.id, a.account_no, a.name, a.address FROM accounts a WHERE a.phase_id = ? AND a.is_hidden = 0',
                  (phase_id_of(c, parsed.phase),))
    existing = {row['account_no']: row for row in saved}
    match_homeowners(c, parsed.rows, saved, parsed.phase)
    evidence = type_evidence(c, parsed)
    row_ids, seen, issues = {}, {}, []
    for row in parsed.rows:
        row_id = db.new_id()
        row_ids[row.sheet_row] = row_id
        proof = evidence[row.sheet_row]
        c.execute(
            'INSERT INTO import_rows (id, batch_id, sheet_row, serial, account_no, name, address, type_code, category, status, '
            'route, meter_no, present, present_on, previous, previous_on, charged_type, proven_type, type_check) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (row_id, batch_id, row.sheet_row, row.serial, row.account_no, row.name, row.address, row.type_code, row.category,
             CODE_STATUS.get(row.type_code, 'active'), row.route, row.meter_no, row.present, row.present_on,
             row.previous, row.previous_on, proof['charged'], proof['proven'], proof['type_check']))
        issues += _row_issues(row, row_id, seen, existing, proof['sheet'])
    blocks = link_blocks(parsed.rows, parsed.blocks)
    rows_by_sheet_row = {row.sheet_row: row for row in parsed.rows}
    for block, sheet_row, method in blocks:
        block_id = db.new_id()
        _carry_old_statement(block, rows_by_sheet_row.get(sheet_row), parsed.period)
        c.execute(
            'INSERT INTO import_blocks (id, batch_id, sheet, sheet_row, name, meter_no, row_id, link_method, is_current, total_cents, '
            'opening, notes, status_hint, former_owner) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (block_id, batch_id, block.sheet, block.sheet_row, block.name or '(no name)', block.meter_no,
             row_ids.get(sheet_row), method, int(block.is_current), block.total_cents, json.dumps(block.opening),
             json.dumps(block.notes), block.status_hint, block.former_owner))
        gap = unexplained_cents(block)
        if block.is_current and sheet_row and gap:
            issues.append(('total_mismatch', block_id,
                           f'{block.sheet} row {block.sheet_row}: the lines on the statement of "{block.name}" add up to '
                           f'₱{(block.total_cents - gap) / 100:,.2f} but its TOTAL AMOUNT DUE is ₱{block.total_cents / 100:,.2f}.'))
        if block.is_current and not sheet_row:
            amount = sum(line['cents'] for line in block.opening)
            issues.append(('unlinked_block', block_id,
                           f'{block.sheet} row {block.sheet_row}: statement for "{block.name or "(no name)"}" (meter {block.meter_no or "none"}) '
                           f'did not match any homeowner. Carried balance on it: ₱{amount / 100:,.2f}.'))
    for kind, target, message in issues:
        c.execute('INSERT INTO import_issues (id, batch_id, kind, target_id, message) VALUES (?, ?, ?, ?, ?)',
                  (db.new_id(), batch_id, kind, target, message))
    summary = {'rows': len(parsed.rows), 'blocks': len(parsed.blocks), 'skipped_rows': parsed.skipped_rows,
               'linked_blocks': sum(1 for _, sheet_row, _ in blocks if sheet_row)}
    c.execute('UPDATE import_batches SET summary = ? WHERE id = ?', (json.dumps(summary), batch_id))
    audit.log(c, user, 'import.upload', 'import_batch', batch_id, None, {'filename': filename, 'period': parsed.period, **summary})
    refresh_alert(c, batch_id)
    return batch_id


def _carry_old_statement(block, row, period):
    """A disconnected homeowner's block is never refreshed: it still shows the last bill of some earlier month. All of
    it is an old balance then, its water and dues included, since this month's bill will not contain them."""
    if not block.is_current or not block.issued_on or block.issued_on[:7] >= period or not block.total_cents:
        return
    if row is not None and row.present and row.previous and row.present != row.previous:
        return  # the meter turned: this month's bill was made on the block and only its date was not updated
    issued = date.fromisoformat(block.issued_on)
    when = f'{issued:%B} {issued.year}'
    extra = sum(line['cents'] for line in block.opening if line['memo'] == EXTRA_DUES)
    if block.water_cents:
        block.opening.append({'memo': f'Water bill, statement of {when}', 'cents': block.water_cents, 'row': block.sheet_row})
    if block.dues_cents - extra:
        block.opening.append({'memo': f'Monthly dues, statement of {when}', 'cents': block.dues_cents - extra, 'row': block.sheet_row,
                              'purpose': 'dues'})
    block.water_cents = block.dues_cents = 0
    for line in block.opening:  # extra months stay dues, now named by the statement they come from
        if line['memo'] == EXTRA_DUES:
            line['memo'] = f'Monthly dues, earlier months (statement of {when})'


def house_key(name, meter_no, address):
    """One owner with several houses or meters is normal; the same name on the same meter (or, with no meter, at the
    same address) is one line typed twice."""
    return normalize_name(name), normalize_meter(meter_no) or _house(name, address)[1]


def _house(name, address):
    return normalize_name(name), re.sub(r'[^A-Z0-9]', '', str(address).upper())


def match_homeowners(c, rows, saved, phase):
    """Give each workbook row the account number of the homeowner already in the system (same name and
    meter, else same name and address, else the same meter). A homeowner not there yet gets the workbook's
    number, or the next free one when that number already belongs to somebody else."""
    by_meter, by_name_meter, by_house = defaultdict(set), defaultdict(set), defaultdict(set)
    numbers = {account['id']: account['account_no'] for account in saved}
    meters = defaultdict(list)
    for meter in c.all('SELECT account_id, meter_no FROM meters WHERE removed_on IS NULL'):
        if meter['account_id'] in numbers:
            meters[meter['account_id']].append(normalize_meter(meter['meter_no']))
    for account in saved:
        by_house[_house(account['name'], account['address'])].add(account['account_no'])
        for meter_no in filter(None, meters[account['id']]):
            by_meter[meter_no].add(account['account_no'])
            by_name_meter[(normalize_name(account['name']), meter_no)].add(account['account_no'])
    taken, unmatched = set(), []
    for find in (lambda row: by_name_meter[(normalize_name(row.name), normalize_meter(row.meter_no))] if row.meter_no else (),
                 lambda row: by_house[_house(row.name, row.address)],
                 lambda row: by_meter[normalize_meter(row.meter_no)] if row.meter_no else ()):
        unmatched = []
        for row in rows:
            found = [number for number in find(row) if number not in taken]
            if len(found) == 1:
                row.account_no = found[0]
                taken.add(found[0])
            else:
                unmatched.append(row)
        rows = unmatched
    used = set(numbers.values())
    highest = max([row.serial for row in unmatched] + [int(n.rsplit('-', 1)[1]) for n in used if re.fullmatch(r'.+-\d{4}', n)], default=0)
    for row in unmatched:
        if row.account_no in used:
            highest += 1
            row.account_no = f'{phase}-{highest:04d}'
        used.add(row.account_no)


def charged_category(row, block, plan):
    """The one category whose rate gives the water amount the office charged on the statement, else ''. Two
    categories can price a small use alike, and that proves nothing."""
    if plan is None or not block.water_cents or not row.present or not row.previous:
        return ''
    try:
        if parse_reading(row.present) < parse_reading(row.previous):
            return ''
        fits = [category for category in billing.CATEGORIES
                if billing.calculate(row.previous, row.present, plan, category).water_cents == block.water_cents]
    except UserError:
        return ''
    return fits[0] if len(fits) == 1 else ''


def type_evidence(c, parsed):
    """What the workbook says about each homeowner's type, from three places: the type column, the word written on
    the statement and the rate the office charged. {sheet_row: {charged, proven, type_check}}. One source or several
    that agree prove the type; sources that disagree, or none, leave a reason a person must settle. Sets row.category
    to the best available type (blank when nothing is known)."""
    plan_row = billing.current_plan(c, f'{parsed.period}-01')
    plan = billing.plan_config(plan_row) if plan_row else None
    by_row = {row.sheet_row: row for row in parsed.rows}
    statement = {}  # sheet_row -> (hint, charged) of the first current statement that shows anything
    for block, sheet_row, _ in link_blocks(parsed.rows, parsed.blocks):
        row = by_row.get(sheet_row)
        if row is None or not block.is_current or sheet_row in statement:
            continue
        charged = charged_category(row, block, plan)
        if charged or block.category_hint:
            statement[sheet_row] = (block.category_hint, charged)
    evidence = {}
    for row in parsed.rows:
        hint, charged = statement.get(row.sheet_row, ('', ''))
        sheet = row.category  # the parser sets it only from a written R / COMM
        known = {sheet, hint, charged} - {''}
        proven, reason = '', ''
        if len(known) > 1:
            reason = _type_conflict(sheet, hint, charged)
            row.category = sheet or charged or hint
        elif known:
            proven = row.category = known.pop()
        else:
            row.category = ''
            reason = ('The workbook gives no type' if not row.type_code
                      else f'The workbook has "{row.type_code}" where the type should be')
        evidence[row.sheet_row] = {'sheet': sheet, 'charged': charged, 'proven': proven, 'type_check': reason}
    return evidence


def _type_conflict(sheet, hint, charged):
    if sheet and charged and sheet != charged:
        return f'Marked {sheet.capitalize()}, but charged the {charged} rate'
    if sheet and hint and sheet != hint:
        return f'Marked {sheet.capitalize()}, but the statement says {hint.capitalize()}'
    return f'The statement says {hint.capitalize()}, but it was charged the {charged} rate'


def _row_issues(row, row_id, seen, existing, sheet):
    issues = []
    where = f'Row {row.sheet_row} ({row.account_no}, {row.name})'
    if not row.address:
        issues.append(('missing_address', row_id, f'{where} has no address.'))
    # A status code (TD, NC...) still needs its status mapped when the evidence gave the type; a row whose type column
    # already said R / COMM beside its status code has nothing to map.
    if not row.category or (row.type_code and row.type_code not in CATEGORY_CODES and not sheet):
        code = f'type code "{row.type_code}"' if row.type_code else 'no type code'
        issues.append(('unknown_type', row_id, f'{where} has {code}.'))
    name = normalize_name(row.name)
    house = house_key(row.name, row.meter_no, row.address)
    if house in seen:
        issues.append(('duplicate_name', row_id, f'{where} is the same homeowner and meter as row {seen[house]}.'))
    seen.setdefault(house, row.sheet_row)
    if not row.present or not row.previous:
        issues.append(('reading_problem', row_id, f'{where}: present or previous reading is missing or not a number.'))
    elif parse_reading(row.present) < parse_reading(row.previous):
        issues.append(('reading_problem', row_id, f'{where}: present reading {row.present} is lower than previous {row.previous}.'))
    saved = existing.get(row.account_no)
    if saved and normalize_name(saved['name']) != name:
        issues.append(('name_changed', row_id, f'{row.account_no} is saved as "{saved["name"]}" but the workbook says "{row.name}".'))
    return issues


def link_blocks(rows, blocks):
    """[(block, linked MRPH sheet row or 0, method)]: the present-reading formula first (if the
    surname agrees, since old sheets point at rows that have since moved), then name + meter."""
    by_row = {row.sheet_row: row for row in rows}
    by_name_meter = {(normalize_name(row.name), normalize_meter(row.meter_no)): row for row in rows if row.meter_no}
    by_name = defaultdict(list)
    for row in rows:
        by_name[normalize_name(row.name)].append(row)
    linked = []
    for block in blocks:
        name, meter = normalize_name(block.name), normalize_meter(block.meter_no)
        target = by_row.get(block.link_row)
        if target and _surname(target.name) == _surname(block.name):
            linked.append((block, target.sheet_row, 'formula'))
        elif meter and (name, meter) in by_name_meter:
            linked.append((block, by_name_meter[(name, meter)].sheet_row, 'name_meter'))
        elif name and len(by_name.get(name, [])) == 1:
            linked.append((block, by_name[name][0].sheet_row, 'name'))
        else:
            linked.append((block, 0, ''))
    # The name on a statement is often written differently from the reading sheet (given name first, the new
    # owner's name). When nothing else claimed the row its formula names, the same meter or a shared name settles it.
    claimed = {sheet_row for _, sheet_row, _ in linked if sheet_row}
    for position, (block, sheet_row, _) in enumerate(linked):
        target = by_row.get(block.link_row)
        if sheet_row or not target or not block.is_current or target.sheet_row in claimed:
            continue
        same_meter = block.meter_no and normalize_meter(block.meter_no) == normalize_meter(target.meter_no)
        shared = {word for word in normalize_name(block.name).split() if len(word) > 2} & set(normalize_name(target.name).split())
        if same_meter or shared:
            linked[position] = (block, target.sheet_row, 'formula')
            claimed.add(target.sheet_row)
    return linked


def _surname(name):
    return normalize_name(str(name).split(',')[0])


# --- reading a batch ------------------------------------------------------------------------------------

def load(c, batch_id):
    batch = c.one('SELECT * FROM import_batches WHERE id = ?', (batch_id,))
    if batch:
        batch['summary'] = json.loads(batch['summary'])
        batch['type_mapping'] = json.loads(batch['type_mapping'])
    return batch


def issue_counts(c, batch_id):
    """{kind: (open, total)} in display order."""
    counts = {kind: [0, 0] for kind in ISSUE_KINDS}
    for row in c.all('SELECT kind, state, COUNT(*) AS n FROM import_issues WHERE batch_id = ? GROUP BY kind, state', (batch_id,)):
        counts[row['kind']][1] += row['n']
        if row['state'] == 'open':
            counts[row['kind']][0] += row['n']
    return {kind: tuple(value) for kind, value in counts.items() if value[1]}


def type_codes(c, batch_id):
    """Every type code that needed a type and status, most common first: [{code, open, total,
    category, status, guess}]. category/status are the office's saved answer, else our guess."""
    saved = load(c, batch_id)['type_mapping']
    found = c.all(
        "SELECT r.type_code AS code, COUNT(*) AS total, SUM(CASE WHEN i.state = 'open' THEN 1 ELSE 0 END) AS open_count "
        "FROM import_issues i JOIN import_rows r ON r.id = i.target_id "
        "WHERE i.batch_id = ? AND i.kind = 'unknown_type' GROUP BY r.type_code ORDER BY COUNT(*) DESC, r.type_code", (batch_id,))
    codes = []
    for row in found:
        category, status, guess = TYPE_CODE_GUESSES.get(row['code'], UNKNOWN_CODE_GUESS)
        answer = saved.get(row['code'], {})
        codes.append({'code': row['code'], 'open': int(row['open_count']), 'total': int(row['total']), 'guess': guess,
                      'category': answer.get('category', category), 'status': answer.get('status', status)})
    return codes


def primary_blocks(c, batch_id):
    """{import row id: the statement whose balance is used}: current-month sheets only, best link first."""
    chosen = {}
    for block in c.all('SELECT * FROM import_blocks WHERE batch_id = ? AND row_id IS NOT NULL AND is_current = 1 AND skipped = 0 '
                       'ORDER BY sheet, sheet_row', (batch_id,)):
        current = chosen.get(block['row_id'])
        if current is None or LINK_PREFERENCE[block['link_method']] < LINK_PREFERENCE[current['link_method']]:
            chosen[block['row_id']] = block
    return chosen


def reconcile(c, batch_id):
    """Per homeowner: workbook TOTAL AMOUNT DUE vs opening + system-calculated water + dues."""
    batch = load(c, batch_id)
    plan_row = billing.current_plan(c, f"{batch['period']}-01")
    plan = billing.plan_config(plan_row) if plan_row else None
    dues = billing.get_setting(c, 'dues_cents')
    primary = primary_blocks(c, batch_id)
    results = []
    for row in c.all('SELECT * FROM import_rows WHERE batch_id = ? AND skip_account = 0 ORDER BY sheet_row', (batch_id,)):
        block = primary.get(row['id'])
        entry = {'row': row, 'block': block, 'workbook_cents': None, 'system_cents': None}
        if block is None:
            entry['state'] = 'unlinked'
        elif block['total_cents'] is None:
            entry['state'] = 'no_total'
        else:
            entry['workbook_cents'] = block['total_cents']
            water = _water_cents(row, plan)
            if water is None:
                entry['state'] = 'cannot_calculate'
            else:
                opening = sum(line['cents'] for line in json.loads(block['opening']))
                entry['system_cents'] = opening + water + dues
                entry['state'] = 'matched' if entry['system_cents'] == block['total_cents'] else 'differs'
        results.append(entry)
    return results


def _water_cents(row, plan):
    if plan is None or row['skip_reading'] or not row['category'] or not row['present'] or not row['previous']:
        return None
    try:
        return billing.calculate(row['previous'], row['present'], plan, row['category']).water_cents
    except UserError:
        return None


# --- resolving issues --------------------------------------------------------------------------------------

def resolve_issue(c, batch_id, issue_id, action, values, user):
    """Fix (with `values` from the inline form) or skip one issue. Returns False if already resolved."""
    batch = _batch_in_review(c, batch_id)
    issue = c.one('SELECT * FROM import_issues WHERE id = ? AND batch_id = ?', (issue_id, batch['id']))
    if issue is None:
        raise UserError('That issue was not found.')
    if action not in ('fix', 'skip'):
        raise UserError('Choose fix or skip.')
    if issue['state'] != 'open':
        return False
    updates = _skip_effect(issue) if action == 'skip' else _fix_effect(c, batch['id'], issue, values)
    claimed = c.execute("UPDATE import_issues SET state = ?, resolved_by = ?, resolved_at = ? WHERE id = ? AND state = 'open'",
                        ('skipped' if action == 'skip' else 'fixed', user['id'], db.now(), issue['id'])).rowcount
    if not claimed:
        return False
    _apply_staging_update(c, updates)
    if action == 'skip' and issue['kind'] in ACCOUNT_LEVEL_KINDS:
        _close_row_issues(c, batch['id'], issue['target_id'], user)
    audit.log(c, user, 'import.issue', 'import_batch', batch['id'], {'problem': issue['message']},
              {'decision': 'left out' if action == 'skip' else 'fixed', **{k: v for k, v in values.items() if v and action == 'fix'}})
    refresh_alert(c, batch['id'])
    return True


def skip_kind(c, batch_id, kind, user):
    """Skip every open issue of one kind; returns how many were skipped."""
    batch = _batch_in_review(c, batch_id)
    if kind not in ISSUE_KINDS:
        raise UserError('Unknown kind of issue.')
    issues = c.all("SELECT * FROM import_issues WHERE batch_id = ? AND kind = ? AND state = 'open'", (batch['id'], kind))
    for issue in issues:
        claimed = c.execute("UPDATE import_issues SET state = 'skipped', resolved_by = ?, resolved_at = ? WHERE id = ? AND state = 'open'",
                            (user['id'], db.now(), issue['id'])).rowcount
        if claimed:
            _apply_staging_update(c, _skip_effect(issue))
            if kind in ACCOUNT_LEVEL_KINDS:
                _close_row_issues(c, batch['id'], issue['target_id'], user)
    if issues:
        audit.log(c, user, 'import.skip_all', 'import_batch', batch['id'], None, {'problem': ISSUE_KINDS[kind][0], 'count': len(issues)})
    refresh_alert(c, batch['id'])
    return len(issues)


def map_type_codes(c, batch_id, mapping, user):
    """Fix every open `unknown_type` issue whose row carries a code in `mapping` ({code: (category,
    status)}). Returns how many homeowners were fixed; 0 when a repeat finds nothing left open."""
    batch = _batch_in_review(c, batch_id)
    if not mapping:
        raise UserError('There are no type codes to save.')
    for category, status in mapping.values():
        if category not in billing.CATEGORIES or status not in STATUSES:
            raise UserError('Choose a type and a status for every code.')
    known = {row['type_code'] for row in c.all(
        "SELECT DISTINCT r.type_code FROM import_issues i JOIN import_rows r ON r.id = i.target_id "
        "WHERE i.batch_id = ? AND i.kind = 'unknown_type'", (batch['id'],))}
    if not set(mapping) <= known:
        raise UserError('This page is out of date. Reload it and try again.')
    open_issues = c.all(
        "SELECT i.id, i.target_id, r.type_code FROM import_issues i JOIN import_rows r ON r.id = i.target_id "
        "WHERE i.batch_id = ? AND i.kind = 'unknown_type' AND i.state = 'open'", (batch['id'],))
    fixed = defaultdict(int)
    for issue in open_issues:
        if issue['type_code'] not in mapping:
            continue
        # Conditional claim: a concurrent or repeated submit finds the issue no longer open and changes nothing.
        claimed = c.execute("UPDATE import_issues SET state = 'fixed', resolved_by = ?, resolved_at = ? WHERE id = ? AND state = 'open'",
                            (user['id'], db.now(), issue['id'])).rowcount
        if claimed:
            category, status = mapping[issue['type_code']]
            # A meter that turned this month is not a closed account, whatever its code usually means. A type the
            # workbook already gave (written, or proved by the charge) is kept; the mapping is a guess for the whole code and never clears type_check.
            c.execute("UPDATE import_rows SET category = CASE WHEN category <> '' THEN category ELSE ? END, "
                      "status = CASE WHEN ? = 'closed' AND present <> '' AND present <> previous THEN 'active' ELSE ? END WHERE id = ?",
                      (category, status, status, issue['target_id']))
            fixed[issue['type_code']] += 1
    if fixed:
        used = {code: {'category': mapping[code][0], 'status': mapping[code][1], 'homeowners': count} for code, count in fixed.items()}
        before = {code: batch['type_mapping'][code] for code in used if code in batch['type_mapping']}
        saved = {**batch['type_mapping'], **{code: {'category': v['category'], 'status': v['status']} for code, v in used.items()}}
        c.execute('UPDATE import_batches SET type_mapping = ? WHERE id = ?', (json.dumps(saved, sort_keys=True), batch['id']))
        audit.log(c, user, 'import.map_type_codes', 'import_batch', batch['id'], before or None, used)
        refresh_alert(c, batch['id'])
    return sum(fixed.values())


def _skip_effect(issue):
    target = issue['target_id']
    return {
        'missing_address': ('import_rows', target, {'skip_account': 1}),
        'unknown_type': ('import_rows', target, {'skip_account': 1}),
        'duplicate_name': ('import_rows', target, {'skip_account': 1}),
        'reading_problem': ('import_rows', target, {'skip_reading': 1}),
        'unlinked_block': ('import_blocks', target, {'skipped': 1}),
        'total_mismatch': ('import_blocks', target, {}),
        'name_changed': ('import_rows', target, {'keep_name': 1}),
    }[issue['kind']]


def _fix_effect(c, batch_id, issue, values):
    target, kind = issue['target_id'], issue['kind']
    if kind == 'missing_address':
        address = values.get('address', '').strip()
        if not address or len(address) > 200:
            raise UserError('Type the address (up to 200 characters).')
        return ('import_rows', target, {'address': address})
    if kind == 'unknown_type':
        category, status = values.get('category', ''), values.get('status', '')
        if category not in billing.CATEGORIES or status not in STATUSES:
            raise UserError('Choose the type and the status.')
        # One person looked at this homeowner: the type is confirmed.
        return ('import_rows', target, {'category': category, 'status': status, 'type_check': '', 'type_chosen': 1})
    if kind == 'reading_problem':
        previous = format_reading(parse_reading(values.get('previous', '')))
        present = format_reading(parse_reading(values.get('present', '')))
        if parse_reading(present) < parse_reading(previous):
            raise UserError('The present reading cannot be lower than the previous reading.')
        return ('import_rows', target, {'previous': previous, 'present': present})
    if kind == 'total_mismatch':
        block = c.one('SELECT total_cents, opening FROM import_blocks WHERE id = ?', (target,))
        owed = parse_pesos(values.get('owed', ''))
        return ('import_blocks', target, {'opening': json.dumps(
            [{'memo': 'Old balance, checked by the office', 'cents': owed, 'row': 0}] if owed else [])})
    if kind == 'unlinked_block':
        row_id = c.scalar('SELECT id FROM import_rows WHERE batch_id = ? AND account_no = ?', (batch_id, values.get('account_no', '').strip().upper()))
        if row_id is None:
            raise UserError('No homeowner in this workbook has that account number (for example 1D-0042).')
        return ('import_blocks', target, {'row_id': row_id, 'link_method': 'manual'})
    return ('import_rows', target, {})  # duplicate_name: keep as its own homeowner; name_changed: use the new name


def _apply_staging_update(c, update):
    table, target, changes = update
    if changes:
        assignments = ', '.join(f'{column} = ?' for column in changes)
        c.execute(f'UPDATE {table} SET {assignments} WHERE id = ?', list(changes.values()) + [target])


def _close_row_issues(c, batch_id, row_id, user):
    """A homeowner left out has nothing left to fix."""
    c.execute("UPDATE import_issues SET state = 'skipped', resolved_by = ?, resolved_at = ? "
              "WHERE batch_id = ? AND target_id = ? AND state = 'open'", (user['id'], db.now(), batch_id, row_id))


def _batch_in_review(c, batch_id):
    batch = load(c, batch_id)
    if batch is None:
        raise UserError('That import was not found.')
    if batch['status'] != 'review':
        raise UserError('This import was already applied; it can no longer be changed.')
    return batch


def refresh_alert(c, batch_id):
    open_count = c.scalar("SELECT COUNT(*) FROM import_issues WHERE batch_id = ? AND state = 'open'", (batch_id,))
    if open_count:
        alerts.raise_alert(c, 'import_issue', batch_id, f'Excel import: {open_count} things to check before it can be applied.',
                           f'/import/{batch_id}', 'warn')
    else:
        alerts.resolve_alert(c, 'import_issue', batch_id, None)


# --- apply ------------------------------------------------------------------------------------------------

def apply(c, batch_id, user):
    """Write the batch into real records, exactly once. Returns a summary dict, or None if this
    batch was already applied (a replay)."""
    batch = load(c, batch_id)
    if batch is None:
        raise UserError('That import was not found.')
    if batch['status'] == 'review' and c.scalar("SELECT COUNT(*) FROM import_issues WHERE batch_id = ? AND state = 'open'", (batch_id,)):
        raise UserError('Some things still need checking. Fix or skip each one first.')
    # The conditional transition is the once-only guard: a concurrent second apply matches nothing.
    if c.execute("UPDATE import_batches SET status = 'applied', applied_by = ?, applied_at = ? WHERE id = ? AND status = 'review'",
                 (user['id'], db.now(), batch_id)).rowcount != 1:
        return None
    period = batch['period']
    previous_period, opening_day = _previous_period(period)
    rows = c.all('SELECT * FROM import_rows WHERE batch_id = ? AND skip_account = 0 ORDER BY sheet_row', (batch_id,))
    primary = primary_blocks(c, batch_id)
    notes_by_row = defaultdict(list)
    for block in c.all('SELECT row_id, notes FROM import_blocks WHERE batch_id = ? AND row_id IS NOT NULL AND skipped = 0 '
                       'ORDER BY is_current DESC, sheet, sheet_row', (batch_id,)):
        notes_by_row[block['row_id']] += json.loads(block['notes'])
    phase_id = phase_id_of(c, batch['phase'])
    accounts = {row['account_no']: row for row in c.all('SELECT * FROM accounts WHERE phase_id = ?', (phase_id,))}
    with_ledger = {row['account_id'] for row in c.all('SELECT DISTINCT account_id FROM ledger_entries')}
    refreshable = _opening_only(c)
    meters = defaultdict(dict)
    for meter in c.all('SELECT id, account_id, meter_no FROM meters'):
        meters[meter['account_id']][meter['meter_no']] = meter['id']
    readings = {(r['account_id'], r['period']) for r in c.all('SELECT account_id, period FROM readings WHERE period IN (?, ?)', (period, previous_period))}
    saved_notes = {(n['account_id'], n['note']) for n in c.all('SELECT account_id, note FROM history_notes WHERE source = ?', (NOTE_SOURCE,))}
    totals = defaultdict(int)
    for row in rows:
        block = primary.get(row['id'])
        account_id, created = _upsert_account(c, row, block, accounts.get(row['account_no']), phase_id, user, period)
        totals['created' if created else 'updated'] += 1
        meter_id = _ensure_meter(c, account_id, row['meter_no'], meters)
        if block and account_id in refreshable and refreshable[account_id]['period'] < previous_period:
            totals['refreshed'] += 1
            for entry_id in refreshable[account_id]['ids']:
                ledger.reverse(c, entry_id, f"Replaced by the {billing_month(batch['period'])} workbook", user)
            with_ledger.discard(account_id)
        if block and account_id not in with_ledger:
            for line in json.loads(block['opening']):
                ledger.post(c, account_id, 'opening', line['cents'], period=previous_period, posted_on=opening_day, user=user,
                            memo=f"{line['memo']} (Excel {block['sheet']} row {line['row']})", applies_to=line.get('purpose', ''))
                totals['opening_lines'] += 1
        totals['readings'] += _add_readings(c, row, account_id, meter_id, period, previous_period, readings, user)
        for note in dict.fromkeys(notes_by_row[row['id']]):
            if (account_id, note) not in saved_notes:
                c.insert('history_notes', {'account_id': account_id, 'note': note[:1000], 'source': NOTE_SOURCE, 'created_at': db.now()})
                saved_notes.add((account_id, note))
                totals['notes'] += 1
        c.execute('UPDATE import_rows SET account_id = ? WHERE id = ?', (account_id, row['id']))
    summary = {**batch['summary'], **totals}
    c.execute('UPDATE import_batches SET summary = ? WHERE id = ?', (json.dumps(summary), batch_id))
    audit.log(c, user, 'import.apply', 'import_batch', batch_id, None, summary)
    alerts.resolve_alert(c, 'import_issue', batch_id, user)
    alerts.sync_type_checks(c)
    return summary


def _opening_only(c):
    """{account: {period, ids}} for homeowners whose only records are old balances from an earlier workbook: no bill,
    payment or correction yet. A later month's workbook may replace those balances; anything else is left alone."""
    found = {}
    for row in c.all('SELECT account_id, MAX(period) AS period FROM ledger_entries GROUP BY account_id '
                     "HAVING SUM(CASE WHEN kind NOT IN ('opening', 'reversal') THEN 1 ELSE 0 END) = 0"):
        found[row['account_id']] = {'period': row['period'], 'ids': []}
    for row in c.all("SELECT id, account_id FROM ledger_entries l WHERE kind = 'opening' "
                     'AND NOT EXISTS (SELECT 1 FROM ledger_entries r WHERE r.reverses_id = l.id)'):
        if row['account_id'] in found:
            found[row['account_id']]['ids'].append(row['id'])
    return found


def _upsert_account(c, row, block, existing, phase_id, user, period):
    # Without R / COMM the office chose the type and status itself, which beats a hint read from SOA notes.
    is_office_choice = row['type_code'] not in CATEGORY_CODES
    status = block['status_hint'] if block and block['status_hint'] and not is_office_choice else row['status']
    values = {'name': row['name'], 'address': row['address'], 'category': row['category'], 'route': row['route'], 'status': status}
    if existing is None:
        values['type_check'] = row['type_check']
    elif row['type_chosen']:
        values['type_check'] = ''
    else:
        # A person's confirmed type is never rewritten by a workbook; a workbook that proves otherwise only asks for a re-check.
        values.pop('category')
        if existing['type_check'] == '' and row['proven_type'] and row['proven_type'] != existing['category']:
            values['type_check'] = (f"The {billing_month(period)} workbook says {row['proven_type'].capitalize()}, "
                                    f"the system says {existing['category'].capitalize()}")
    if is_office_choice:
        values['notes'] = _with_workbook_code(existing['notes'] if existing else '', row['type_code'])
    if block and block['former_owner']:
        values['former_owner'] = block['former_owner'][:120]
    now = db.now()
    if existing is None:
        account_id = c.insert('accounts', {'phase_id': phase_id, 'account_no': row['account_no'], 'former_owner': '', **values,
                                           'area': row['route'],  # only a new homeowner: the office moves the others itself (areas.py)
                                           'created_at': now, 'updated_at': now, 'updated_by': user['id']})
        audit.log(c, user, 'account.import_create', 'account', account_id, None, {'account_no': row['account_no'], **values})
        return account_id, True
    if row['keep_name']:
        values.pop('name')
    if existing['archived_status']:  # a workbook never takes a homeowner out of the archive
        values.pop('status')
    changes = {key: value for key, value in values.items() if existing[key] != value}
    if changes:
        c.update('accounts', existing['id'], {**changes, 'updated_at': now, 'updated_by': user['id']})
        audit.log(c, user, 'account.import_update', 'account', existing['id'], {key: existing[key] for key in changes}, changes)
    return existing['id'], False


def _with_workbook_code(notes, code):
    """Keep the original MRPH code on the account as one line that a later import replaces."""
    lines = [line for line in notes.splitlines() if not line.startswith(WORKBOOK_CODE_NOTE)]
    return '\n'.join(lines + [WORKBOOK_CODE_NOTE + (code or '(blank)')])


def _ensure_meter(c, account_id, meter_no, meters):
    if not meter_no:
        return None
    if meter_no not in meters[account_id]:
        meters[account_id][meter_no] = c.insert('meters', {'account_id': account_id, 'meter_no': meter_no[:40]})
    return meters[account_id][meter_no]


def _add_readings(c, row, account_id, meter_id, period, previous_period, existing, user):
    """This month's reading pair, plus last month's present as its own row. Readings already in the
    system are kept (they are facts entered by staff)."""
    if row['skip_reading'] or not row['present'] or not row['previous']:
        return 0
    added = 0
    for reading_period, previous, present, read_on, flag in (
            (period, row['previous'], row['present'], row['present_on'], ''),
            (previous_period, row['previous'], row['previous'], row['previous_on'], PREVIOUS_ONLY_FLAG)):
        if (account_id, reading_period) in existing:
            continue
        c.insert('readings', {'account_id': account_id, 'meter_id': meter_id, 'period': reading_period, 'previous': previous,
                              'present': present, 'read_on': read_on or None, 'flag': flag, 'entered_by': user['id'], 'entered_at': db.now()})
        existing.add((account_id, reading_period))
        added += 1
    return added


def billing_month(period):
    return f"{date.fromisoformat(period + '-01'):%B %Y}"


def _previous_period(period):
    first = date.fromisoformat(f'{period}-01')
    last_of_previous = first - timedelta(days=1)
    return last_of_previous.strftime('%Y-%m'), last_of_previous.isoformat()


# --- parallel run -------------------------------------------------------------------------------------------

def parallel_report(c, batch_id):
    """After the system issues this month's bills: per homeowner, the system's amount due vs the
    workbook's, and the checklist for retiring Excel."""
    batch = load(c, batch_id)
    primary = primary_blocks(c, batch_id)
    rows = c.all(
        'SELECT r.id, r.account_no, r.name, r.account_id, b.water_cents, b.dues_cents, b.other_cents, '
        "(SELECT COALESCE(SUM(l.amount_cents), 0) FROM ledger_entries l WHERE l.account_id = r.account_id AND l.kind = 'opening') AS opening_cents "
        "FROM import_rows r LEFT JOIN bills b ON b.account_id = r.account_id AND b.period = ? AND b.status = 'issued' "
        'WHERE r.batch_id = ? AND r.account_id IS NOT NULL ORDER BY r.sheet_row', (batch['period'], batch_id))
    lines, counts = [], defaultdict(int)
    for row in rows:
        block = primary.get(row['id'])
        workbook = block['total_cents'] if block else None
        if row['water_cents'] is None:
            state, system = 'not_billed', None
        else:
            system = row['opening_cents'] + row['water_cents'] + row['dues_cents'] + row['other_cents']
            state = 'no_workbook_total' if workbook is None else 'matched' if system == workbook else 'differs'
        counts[state] += 1
        lines.append({**row, 'workbook_cents': workbook, 'system_cents': system, 'state': state})
    open_issues = c.scalar("SELECT COUNT(*) FROM import_issues WHERE batch_id = ? AND state = 'open'", (batch_id,))
    backup_after = c.scalar("SELECT 1 FROM audit_log WHERE action = 'backup.download' AND at > ?", (batch['applied_at'] or '',))
    checklist = [
        ('Every imported homeowner has an issued bill for this month', counts['not_billed'] == 0 and bool(rows)),
        ('Every bill matches the Excel total (or the difference is explained)', counts['differs'] == 0 and bool(rows)),
        ('Nothing left to check in the import', open_issues == 0),
        ('The office confirmed the billing rules (Admin → Settings)', bool(billing.get_setting(c, 'policy_confirmed'))),
        ('A backup was downloaded after the import (Admin → Backup)', bool(backup_after)),
    ]
    return {'batch': batch, 'lines': lines, 'counts': dict(counts), 'checklist': checklist,
            'ready': all(done for _, done in checklist)}
