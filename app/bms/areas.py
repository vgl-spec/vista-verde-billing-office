"""Areas: how the office divides a phase for its maintenance staff (Gemma, 2026-12-26).

Her Excel colours a cell of the SOA and of the reading notice so the people who deliver and read know which side of
Phase 1D a homeowner is on. The colour means nothing to the homeowner, so the papers homeowners receive never carry the
area's name: only its colour and, when the office types one, a short code. Names are printed on the reading sheet, which
stays with the staff.

A phase's plan (its areas in order, and the papers that are marked) is one setting, `phase_areas:<phase id>`. A homeowner
holds the id of an area in accounts.area. An id that is not in the plan counts as no area, so removing an area moves nobody
and putting it back brings its homeowners back.
"""
import json
import re
from typing import NamedTuple

from . import UserError, audit, db, ui

KEY_PREFIX = 'phase_areas:'
MAX_AREAS = 12
MAX_NAME = 24
MAX_CODE = 6
NO_AREA = ''
NO_AREA_NAME = 'No area'
COLOUR = re.compile(r'#[0-9A-F]{6}')
# The colours Excel offers first, so a paper from the system matches one from the workbook. '' prints no mark.
SWATCHES = (('', 'No colour'), ('#0070C0', 'Blue'), ('#00B0F0', 'Light blue'), ('#00B050', 'Green'), ('#92D050', 'Light green'),
            ('#FFFF00', 'Yellow'), ('#FFC000', 'Orange'), ('#FF0000', 'Red'), ('#FF66CC', 'Pink'), ('#7030A0', 'Purple'))
PAPERS = {'soa': 'SOA (both copies)', 'notice': 'Notice of meter reading', 'sheet': 'Reading sheet (staff only, with the area’s name)'}
# What the office's Excel already did for Phase 1D: blue is South, no colour is North. The ids are the workbook's own letters.
STARTING_PLANS = {'1D': [{'id': 'N', 'name': 'North', 'colour': '', 'code': ''}, {'id': 'S', 'name': 'South', 'colour': '#0070C0', 'code': ''}]}
CHANGED_MEANWHILE = ('Somebody else changed the areas of this phase while this page was open. Nothing was saved. Open the page again and make '
                     'your changes there.')


class Plan(NamedTuple):
    areas: tuple      # of dicts: id, name, colour, code; in the office's order
    papers: tuple     # keys of PAPERS that carry the mark
    version: int      # of the stored setting; 0 while the phase has its starting plan

    def find(self, area_id):
        return next((area for area in self.areas if area['id'] == area_id), None)

    def stored(self):
        return {'areas': list(self.areas), 'papers': list(self.papers)}

    def words(self):
        """For the activity log: 'North (No colour), South (Blue)'."""
        return ', '.join(f"{a['name']} ({colour_name(a['colour'])}{', ' + a['code'] if a['code'] else ''})" for a in self.areas) or 'Not divided'


def load_plans(c):
    """{phase id: Plan} of every phase, in two queries."""
    saved = {row['key'][len(KEY_PREFIX):]: row for row in c.all(
        'SELECT key, value, version FROM settings WHERE key LIKE ?', (KEY_PREFIX + '%',))}
    plans = {}
    for phase in c.all('SELECT id, code FROM phases'):
        row = saved.get(phase['id'])
        value = json.loads(row['value']) if row else {'areas': STARTING_PLANS.get(phase['code'], []), 'papers': list(PAPERS)}
        plans[phase['id']] = Plan(tuple(value['areas']), tuple(value['papers']), row['version'] if row else 0)
    return plans


def save_plan(c, user, phase_id, areas, papers, seen_version):
    """Save the phase's areas; returns the new Plan, or None when nothing changed. `seen_version` is the plan the form showed."""
    before = load_plans(c)[phase_id]
    if before.version != seen_version:
        raise UserError(CHANGED_MEANWHILE)
    after = Plan(tuple(areas), tuple(papers), seen_version + 1)
    if before.stored() == after.stored():
        return None
    _write_plan(c, user, phase_id, before, after)
    return after


def _write_plan(c, user, phase_id, before, after, **log):
    # Two people saving at once: the slower one changes no row here, or meets the unique key when the plan is new.
    row = {'value': json.dumps(after.stored()), 'updated_at': db.now(), 'updated_by': user['id']}
    if not before.version:
        c.insert('settings', {'key': KEY_PREFIX + phase_id, **row})
    elif not c.update('settings', KEY_PREFIX + phase_id, row, expected_version=before.version):
        raise UserError(CHANGED_MEANWHILE)
    audit.log(c, user, 'areas.save', 'setting', KEY_PREFIX + phase_id, _plan_entry(before), _plan_entry(after), **log)


def _plan_entry(plan):
    return {'areas': plan.words(), 'marked_papers': [PAPERS[key] for key in plan.papers] or 'None', 'area_plan': plan.stored()}


def restore_plan(c, user, entry, before, after, reason):
    """Undo of a saved plan; False when the areas changed again since."""
    phase_id = entry['entity_id'][len(KEY_PREFIX):]
    current = load_plans(c).get(phase_id)
    if current is None or current.stored() != after['area_plan']:
        return False
    old = Plan(tuple(before['area_plan']['areas']), tuple(before['area_plan']['papers']), current.version + 1)
    _write_plan(c, user, phase_id, current, old, reason=reason, reverts_id=entry['id'])
    return True


def move(c, user, phase_id, account_ids, area_id):
    """Put homeowners of one phase in an area (or in none). Returns how many were somewhere else before."""
    plan = load_plans(c)[phase_id]
    area = plan.find(area_id)
    if area is None and area_id != NO_AREA:
        raise UserError('That area is no longer there. Open the page again and choose from the areas it shows.')
    found = {row['id']: row['area'] for row in c.all(
        "SELECT id, area FROM accounts WHERE phase_id = ? AND is_hidden = 0 AND archived_status = ''", (phase_id,))}
    if any(account_id not in found for account_id in account_ids):
        raise UserError('One of these homeowners is no longer in this phase. Open the page again. Nobody was moved.')
    moved = {account_id: found[account_id] for account_id in account_ids if found[account_id] != area_id}
    if moved:
        _set_areas(c, user, {account_id: area_id for account_id in moved})
        audit.log(c, user, 'areas.move', 'setting', KEY_PREFIX + phase_id, {'area_of': moved},
                  {'homeowners': len(moved), 'area': area['name'] if area else NO_AREA_NAME, 'area_id': area_id})
    return len(moved)


def move_back(c, user, entry, before, after, reason):
    """Undo of a move; False when one of the homeowners was moved again since."""
    now_in = {row['id']: row['area'] for row in c.all(
        'SELECT id, area FROM accounts WHERE phase_id = ?', (entry['entity_id'][len(KEY_PREFIX):],))}
    if any(now_in.get(account_id) != after['area_id'] for account_id in before['area_of']):
        return False
    _set_areas(c, user, before['area_of'])
    audit.log(c, user, 'areas.move_back', 'setting', entry['entity_id'], {'area': after['area']},
              {'homeowners': len(before['area_of'])}, reason=reason, reverts_id=entry['id'])
    return True


def _set_areas(c, user, area_of):
    now = db.now()
    for account_id, area_id in area_of.items():
        c.update('accounts', account_id, {'area': area_id, 'updated_at': now, 'updated_by': user['id']})


def order_sql(plans):
    """(ORDER BY expression, params): the office's order of the areas, homeowners with no area last."""
    places = [(phase_id, area['id'], place) for phase_id, plan in plans.items() for place, area in enumerate(plan.areas)]
    if not places:
        return '0', ()
    cases = ' '.join('WHEN a.phase_id = ? AND a.area = ? THEN CAST(? AS INTEGER)' for _ in places)
    return f'CASE {cases} ELSE {MAX_AREAS} END', tuple(value for place in places for value in place)


# --- the mark --------------------------------------------------------------------------------------------------

def mark(plans, account, paper):
    """The mark of a paper a homeowner receives: colour and code, never the area's name. '' when there is none."""
    plan = plans[account['phase_id']]
    area = plan.find(account['area'])
    return colour_block(area) if area and area['colour'] and paper in plan.papers else ''


def colour_block(area, css='area-mark'):
    """A block of the area's colour. Drawn as an SVG shape because browsers leave out background colours when they print."""
    colour = area['colour']
    ink = '#000000' if _is_light(colour) else '#FFFFFF'
    code = (f'<text x="50%" y="50%" text-anchor="middle" dominant-baseline="central" fill="{ink}">{ui.esc(area["code"])}</text>'
            if area['code'] else '')
    return ui.raw(f'<svg class="{css}" aria-hidden="true"><rect width="100%" height="100%" fill="{ui.esc(colour)}"/>{code}</svg>')


def _is_light(colour):
    red, green, blue = (int(colour[i:i + 2], 16) for i in (1, 3, 5))
    return red * 299 + green * 587 + blue * 114 > 150_000


def colour_name(colour):
    return dict(SWATCHES).get(colour, colour)
