"""Homeowners > Areas (areas.py): the office divides a phase into areas of its own, gives each a colour, and puts
homeowners in them by dragging or by ticking. Dragging only fills in and sends the same forms the buttons do."""
import re
from urllib.parse import urlencode

from .. import UserError, areas, db, ui
from ..http import NotFound, Redirect, ShowPage, route
from .accounts import EDIT_ROLES, LISTED, load_phases

PAGE = '/accounts/areas'
TITLE = 'Areas for the maintenance staff'
CRUMBS = [('Homeowners', '/accounts'), 'Areas']
OWN_COLOUR = 'own'
OWN_COLOUR_START = '#808080'
ROW_KEY = re.compile(r'\d{1,2}')
FIRST_SPARE_ROWS = 2   # open rows on a phase that is not divided yet


def page_link(phase_id, find=''):
    return f"{PAGE}?{urlencode({'phase': phase_id, **({'find': find} if find else {})})}"


@route('GET', PAGE, roles=EDIT_ROLES)
def areas_page(req):
    with db.connect() as c:
        phases = load_phases(c)
        plans = areas.load_plans(c)
        phase = _chosen_phase(phases, plans, req.query.get('phase', ''))
        body = _body(req, c, phases, phase, plans[phase['id']])
    return req.page(TITLE, body, active='accounts', live=False)  # a refresh in the middle of a drag would lose it


def _chosen_phase(phases, plans, phase_id):
    """The phase asked for; without one, the first phase that is divided."""
    if not phase_id:
        return next((p for p in phases if plans[p['id']].areas), phases[0])
    phase = next((p for p in phases if p['id'] == phase_id), None)
    if phase is None:
        raise NotFound('That phase does not exist.')
    return phase


def _body(req, c, phases, phase, plan, *, typed=None, papers=None, problem=''):
    homeowners = c.all(f'SELECT a.id, a.account_no, a.name, a.address, a.status, a.area FROM accounts a WHERE a.phase_id = ? AND {LISTED} '
                       'ORDER BY a.account_no', (phase['id'],))
    chooser = ui.join([ui.raw(f'<form class="form filters" method="get" action="{PAGE}">'),
                       ui.select('Phase', 'phase', [(p['id'], p['name']) for p in phases], value=phase['id']),
                       ui.raw('<noscript><button class="btn btn-secondary" type="submit">Show</button></noscript></form>')])
    return ui.join([
        ui.heading(TITLE, 'Divide a phase the way your staff work. Homeowners see only the colour on their SOA and notice, never the name.',
                   crumbs=CRUMBS),
        ui.notice(problem, 'danger') if problem else '',
        chooser,
        ui.section(f"1. The areas of {phase['name']}", _plan_form(req, phase, plan, typed, plan.papers if papers is None else papers),
                   lead='Type a name and choose a colour. Drag an area up or down to change the order.'),
        ui.section(f"2. The homeowners of {phase['name']}", _board(req, phase, plan, homeowners),
                   lead='Drag a homeowner to another area. For many at once: tick them, then drag one of them, or choose the area below and press Move.')
        if plan.areas else '',
    ])


# --- 1. the areas ------------------------------------------------------------------------------------------------

def _plan_form(req, phase, plan, typed, papers):
    rows = list(plan.areas if typed is None else typed)
    shown = max(len(rows), FIRST_SPARE_ROWS)
    rows += [{'id': '', 'name': '', 'colour': '', 'code': ''}] * (areas.MAX_AREAS - len(rows))
    fields = ui.join([
        ui.raw(f'<input type="hidden" name="phase" value="{ui.esc(phase["id"])}"><input type="hidden" name="version" value="{plan.version}">'
               '<div class="area-rows" data-area-rows>'),
        *[_area_row(place, row, is_spare=place >= shown) for place, row in enumerate(rows)],
        ui.raw('</div><p><button class="btn btn-secondary js-only" type="button" data-area-add>Add an area</button></p>'
               '<fieldset class="area-papers"><legend>Print the colour on</legend>'),
        *[ui.checkbox(words, f'paper_{key}', checked=key in papers) for key, words in areas.PAPERS.items()],
        ui.raw('</fieldset>'),
    ])
    return ui.raw('<div class="wide">') + ui.form(f'{PAGE}/save', req.user['csrf'], fields, 'Save the areas', attrs='data-area-plan') + ui.raw('</div>')


def _area_row(place, row, is_spare):
    e = ui.esc
    is_own = bool(row['colour']) and row['colour'] not in dict(areas.SWATCHES)
    chips = ''.join(
        f'<label class="swatch" title="{e(words)}"><input type="radio" name="colour_{place}" value="{e(colour)}"'
        f'{" checked" if colour == row["colour"] else ""}>'
        + (f'{areas.colour_block({"colour": colour, "code": ""}, "swatch-chip")}<span class="sr">{e(words)}</span>' if colour else f'<span>{e(words)}</span>')
        + '</label>' for colour, words in areas.SWATCHES)
    own = (f'<label class="swatch"><input type="radio" name="colour_{place}" value="{OWN_COLOUR}"{" checked" if is_own else ""}><span>Other</span></label>'
           f'<input class="swatch-own" type="color" name="own_{place}" value="{e((row["colour"] if is_own else OWN_COLOUR_START).lower())}" '
           'aria-label="Other colour" data-own-colour>')
    required = ' required' if row['id'] else ''
    return ui.raw(
        f'<div class="area-row" data-area-row{" data-area-spare" if is_spare else ""}>'
        f'<input type="hidden" name="row[]" value="{place}"><input type="hidden" name="id_{place}" value="{e(row["id"])}">'
        '<span class="area-grip js-only" data-area-grip title="Drag to change the order" aria-hidden="true"></span>'
        f'<label class="area-name"><span>Area name</span><input name="name_{place}" value="{e(row["name"])}" maxlength="{areas.MAX_NAME}" '
        f'autocomplete="off"{required}></label>'
        f'<label class="area-code"><span>Code on the colour (optional)</span><input name="code_{place}" value="{e(row["code"])}" maxlength="{areas.MAX_CODE}" '
        'autocomplete="off"></label>'
        f'<fieldset class="swatches"><legend>Colour</legend>{chips}{own}</fieldset>'
        '<span class="btn-row area-tools"><button class="btn btn-secondary btn-small js-only" type="button" data-area-shift="up">Up</button>'
        '<button class="btn btn-secondary btn-small js-only" type="button" data-area-shift="down">Down</button>'
        '<button class="btn btn-secondary btn-small js-only" type="button" data-area-remove>Remove</button></span></div>')


@route('POST', f'{PAGE}/save', roles=EDIT_ROLES)
def save_areas(req, c):
    phase, phases, plan = _posted_phase(req, c)
    typed, papers = _typed_rows(req), [key for key in areas.PAPERS if req.checkbox(f'paper_{key}')]
    try:
        chosen = _checked(typed, plan)
    except UserError as problem:
        raise ShowPage(TITLE, _body(req, c, phases, phase, plan, typed=typed, papers=papers, problem=str(problem)), active='accounts',
                       status=400) from None
    version = req.form.get('version', '')
    if not re.fullmatch(r'\d{1,9}', version):
        raise UserError('The form is not complete. Open the page again.')
    saved = areas.save_plan(c, req.user, phase['id'], chosen, papers, int(version))
    if saved is None:
        return Redirect(page_link(phase['id']), ('info', 'Nothing was changed.'))
    kept = {area['id'] for area in saved.areas}
    gone = [area['name'] for area in plan.areas if area['id'] not in kept]
    note = f" The homeowners of {' and '.join(gone)} are under “{areas.NO_AREA_NAME}” now." if gone else ''
    return Redirect(page_link(phase['id']), ('success', f"The areas of {phase['name']} were saved.{note}"))


def _posted_phase(req, c):
    phases, plans = load_phases(c), areas.load_plans(c)
    phase = next((p for p in phases if p['id'] == req.form.get('phase', '')), None)
    if phase is None:
        raise NotFound('That phase does not exist.')
    return phase, phases, plans[phase['id']]


def _typed_rows(req):
    """The rows as typed, in the order of the page, leaving out the open rows nobody used."""
    rows = []
    for key in req.form_lists.get('row[]', [])[:areas.MAX_AREAS]:
        if not ROW_KEY.fullmatch(key):
            raise UserError('The form is not complete. Open the page again.')
        colour = req.form.get(f'colour_{key}', '')
        if colour == OWN_COLOUR:
            colour = req.form.get(f'own_{key}', '').upper()
        row = {'id': req.form.get(f'id_{key}', ''), 'name': req.text(f'name_{key}', 'Area name', limit=areas.MAX_NAME, required=False),
               'colour': colour, 'code': req.text(f'code_{key}', 'Code', limit=areas.MAX_CODE, required=False)}
        if colour and not areas.COLOUR.fullmatch(colour):
            raise UserError('Choose one of the colours shown.')
        if any(row.values()):
            rows.append(row)
    return rows


def _checked(typed, plan):
    known, names, chosen = {area['id'] for area in plan.areas}, set(), []
    for row in typed:
        if not row['name']:
            raise UserError('Every area needs a name. To take an area away, press Remove beside it.')
        if row['name'].casefold() in names or row['name'].casefold() == areas.NO_AREA_NAME.casefold():
            raise UserError(f"“{row['name']}” is used already. Give each area its own name.")
        if row['id'] and row['id'] not in known:
            raise UserError(areas.CHANGED_MEANWHILE)
        names.add(row['name'].casefold())
        known.discard(row['id'])  # an area is on the form once
        chosen.append({**row, 'id': row['id'] or db.new_id()})
    return chosen


# --- 2. the homeowners -------------------------------------------------------------------------------------------

def _board(req, phase, plan, homeowners):
    columns = {areas.NO_AREA: [], **{area['id']: [] for area in plan.areas}}
    for homeowner in homeowners:
        columns.get(homeowner['area'], columns[areas.NO_AREA]).append(homeowner)
    names = {areas.NO_AREA: areas.NO_AREA_NAME, **{area['id']: area['name'] for area in plan.areas}}
    find = req.query.get('find', '').strip()[:80]
    fields = ui.join([
        ui.raw(f'<input type="hidden" name="phase" value="{ui.esc(phase["id"])}">'
               '<div class="area-find js-only"><label>Find a homeowner<input type="search" data-area-find autocomplete="off" '
               f'placeholder="Name, address or account no." value="{ui.esc(find)}"></label>'
               '<button class="btn btn-secondary" type="button" data-area-tick>Tick all shown</button>'
               '<button class="btn btn-secondary" type="button" data-area-untick>Untick all</button></div>'
               '<div class="area-board" data-area-board>'),
        *[_column(area_id, names[area_id], plan.find(area_id), cards) for area_id, cards in columns.items()],
        ui.raw('</div><p class="area-count" role="status" data-area-count></p>'),
        ui.select('Move the ticked homeowners to', 'to_area', [('', 'Choose the area'), *((_target(key), words) for key, words in names.items())]),
    ])
    return ui.raw('<div class="wide">') + ui.form(f'{PAGE}/move', req.user['csrf'], fields, 'Move') + ui.raw('</div>')


# "No area" is the empty id, and an empty choice in the drop-down means nothing was chosen yet: ids are sent with a letter in front.
TARGET_PREFIX = 'area:'


def _target(area_id):
    return TARGET_PREFIX + area_id


def _column(area_id, name, area, cards):
    e = ui.esc
    chip = areas.colour_block({**area, 'code': ''}, 'swatch-chip') if area and area['colour'] else ''
    items = ''.join(
        f'<label class="area-card" draggable="true" data-area-card><input class="tick" type="checkbox" name="pick[]" value="{e(h["id"])}">'
        f'<span><strong>{e(h["account_no"])}</strong> {e(h["name"])}<small>{e(h["address"])}'
        f'{"" if h["status"] == "active" else " · " + e(h["status"].title())}</small></span></label>' for h in cards)
    return ui.raw(f'<section class="area-column" data-area-column="{e(_target(area_id))}"><h3>{chip}<span>{e(name)}</span>'
                  f'<span class="area-total" data-area-total>{len(cards):,}</span></h3><div class="area-cards" data-area-cards tabindex="0" '
                  f'aria-label="{e(name)}">{items}</div></section>')


@route('POST', f'{PAGE}/move', roles=EDIT_ROLES)
def move_homeowners(req, c):
    phase, _, plan = _posted_phase(req, c)
    target = req.form.get('to_area', '')
    if not target.startswith(TARGET_PREFIX):
        raise UserError('Choose the area to move them to.')
    picked = set(req.form_lists.get('pick[]', []))
    if not picked:
        raise UserError('Tick the homeowners to move first.')
    area_id = target[len(TARGET_PREFIX):]
    moved = areas.move(c, req.user, phase['id'], picked, area_id)
    name = plan.find(area_id)['name'] if area_id else areas.NO_AREA_NAME
    if not moved:
        return Redirect(page_link(phase['id']), ('info', f'They were in {name} already.'))
    return Redirect(page_link(phase['id']), ('success', f"{moved:,} homeowner{'' if moved == 1 else 's'} moved to {name}."))
