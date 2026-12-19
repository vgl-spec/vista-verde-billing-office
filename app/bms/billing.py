"""Rate plans, the progressive water calculation, settings access and statement numbers.

A rate plan config is {category: {"brackets": [{"upto": "5", "flat": "300"}, {"upto": "10", "flat": "300"},
{"upto": "20", "per_m3": "70"}, ..., {"per_m3": "105"}]}} with m³ and peso amounts as strings. Each bracket runs from
just above the one before it up to its "upto" (the last has none: everything above). A flat bracket is charged once
when the water used reaches it, a per m³ bracket for the m³ inside it, and the water charge is all of them added up
(Jorell, 2026-12-15: 0–5 m³ ₱300 and 6–10 m³ ₱300, so 19 m³ = 300 + 300 + 9 × 70 = ₱1,230). The office sets the
brackets themselves on the rates page.

Versions saved before then are {"minimums": [...], "steps": [7 rates per m³ for 11–20 ... 71 and above]} and work out
as they did: one minimum covers 0 to 10 m³; two minimums [m_0_5, m_6_10] charge m_0_5 up to 5 m³ and m_6_10 in all
from 6 to 10 m³ (read here as 0–5 flat m_0_5 plus 6–10 flat m_6_10 - m_0_5). Bills snapshot the plan id and the
calculated lines, so changing rates later never rewrites an existing bill.
"""
import json
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import NamedTuple, Optional

from . import UserError, db
from .money import format_reading, parse_pesos, parse_reading, round_half_up

CATEGORIES = ('residential', 'commercial')
# The fixed brackets of versions saved before 2026-12-15 ("minimums" and "steps"): 0–5 and 6–10 m³, then 10 m³ steps.
OLD_MINIMUM_TOPS = (Decimal(5), Decimal(10))
OLD_STEP_COUNT = 7
OLD_STEP_WIDTH = Decimal(10)
MAX_BRACKETS = 20
# A reading taken back keeps its row (synced rows are never deleted) and is left out of every calculation and list.
TAKEN_BACK = 'taken back'
READ = f"r.flag <> '{TAKEN_BACK}'"
# A homeowner whose water comes from the HOA (alias `a` = accounts): not marked "monthly dues only" (accounts.has_water)
# and not in a phase that pays the association only monthly dues (Phase 2A). The others are never read, billed or charged dues.
HAS_WATER = "a.has_water = 1 AND a.phase_id NOT IN (SELECT id FROM phases WHERE dues_only = 1)"
# The homeowners the water work is for: active and on HOA water. Readings, sheets, notices, counts and workbooks use this.
ON_WATER = f"a.status = 'active' AND {HAS_WATER}"
PERIOD_PATTERN = re.compile(r'\d{4}-(0[1-9]|1[0-2])')
SIX_TO_TEN_NAMESPACE = uuid.UUID('6f1d0000-0000-4000-8000-0000000006a0')  # ids of the withdrawn 6–10 m³ = ₱600 copies
TEN_CUBIC_MINIMUM_NAMESPACE = uuid.UUID('6f1d0000-0000-4000-8000-0000000010a0')  # ids of the office versions put back
BOTH_MINIMUMS_NAMESPACE = uuid.UUID('6f1d0000-0000-4000-8000-0000000010c0')  # ids of the 0–5 + 6–10 copies (2026-12-15)


@dataclass(frozen=True)
class BillLine:
    label: str
    qty: Optional[Decimal]       # None for a flat minimum
    rate_cents: Optional[int]    # per m³; None for a flat minimum
    amount_cents: int

    def to_dict(self):
        return {
            'label': self.label,
            'qty': None if self.qty is None else format_reading(self.qty),
            'rate_cents': self.rate_cents,
            'amount_cents': self.amount_cents,
        }


class Calculation(NamedTuple):
    usage: Decimal
    water_cents: int
    lines: list  # of BillLine; amounts sum exactly to water_cents


class Bracket(NamedTuple):
    lower: Decimal            # the m³ below it; it starts just above (0 for the first)
    upper: Optional[Decimal]  # None for the last: everything above
    flat: bool                # one amount once the water used reaches it; else an amount per m³ inside it
    cents: int


def calculate(previous, present, plan, category, *, old_meter_used=Decimal(0)):
    """Water charge for one meter reading pair, plus the m³ of a meter removed that month (`old_meter_usage`).
    Raises UserError on bad input (fail closed)."""
    if category not in CATEGORIES:
        raise UserError(f'Unknown account type: {category!r}.')
    usage = parse_reading(present) - parse_reading(previous)
    if usage < 0:
        raise UserError('Present reading cannot be lower than the previous reading. Check for a meter replacement or a typing mistake.')
    usage += old_meter_used
    lines = water_lines(usage, plan_brackets(plan, category))
    return Calculation(usage, sum(line.amount_cents for line in lines), lines)


def calculate_reading(reading, plan, category):
    """`calculate` for a stored reading row, the old meter's last m³ included."""
    return calculate(reading['previous'], reading['present'], plan, category, old_meter_used=old_meter_usage(reading))


def old_meter_usage(reading):
    """m³ the meter(s) taken off in the reading's month ran before they came off (readings.old_meter_used, '' when no
    meter was replaced). The office bills them with the new meter's: 22 + 25 = 47 m³ (Jorell, 2026-12-17)."""
    return Decimal(0) if reading['old_meter_used'] == '' else parse_reading(reading['old_meter_used'])


def old_meters(reading):
    """The meters taken off in the reading's month, oldest first: [{'meter_no', 'previous', 'present'}]."""
    return json.loads(reading['old_meters']) if reading['old_meters'] else []


def old_meters_words(reading):
    """'Old meter 3419 to 3441' for a screen that lists the reading, '' when no meter came off: the previous and present
    beside it are the new meter's only, so without these words the old meter's water looks lost (Gemma, 2026-12-17)."""
    meters = old_meters(reading)
    ranges = ', then '.join(f"{m['previous']} to {m['present']}" for m in meters)
    return f"Old {'meter' if len(meters) == 1 else 'meters'} {ranges}" if meters else ''


def old_meter_columns(meters):
    """readings.old_meter_used / old_meters for this list of meters taken off (see `old_meters`)."""
    if not meters:
        return {'old_meter_used': '', 'old_meters': ''}
    used = sum(parse_reading(m['present']) - parse_reading(m['previous']) for m in meters)
    return {'old_meter_used': format_reading(used), 'old_meters': json.dumps(meters)}


def reading_usage(reading):
    """All the water a reading row bills: the new (or only) meter's m³ plus the old meter's last m³."""
    return parse_reading(reading['present']) - parse_reading(reading['previous']) + old_meter_usage(reading)


def never_ran(reading):
    """A meter still at 0: no water went through it yet (a new connection, or a month typed 0 to 0 from before the homeowner
    was connected). Such a month says nothing about what the homeowner uses, so no average counts it."""
    return parse_reading(reading['present']) == 0 and reading_usage(reading) == 0


def usage_sql(alias):
    """`reading_usage` in SQL over the readings row `alias`."""
    return (f'(CAST({alias}.present AS NUMERIC) - CAST({alias}.previous AS NUMERIC) '
            f"+ CASE WHEN {alias}.old_meter_used = '' THEN 0 ELSE CAST({alias}.old_meter_used AS NUMERIC) END)")


def water_lines(usage, brackets):
    """One line per bracket charged; the first bracket is always charged (the minimum, even for 0 m³)."""
    lines = []
    for index, bracket in enumerate(brackets):
        label = bracket_label(bracket)
        if bracket.flat:
            # A ₱0 flat bracket only comes from an old two-minimum version with equal minimums: nothing to print.
            if (index == 0 or usage > bracket.lower) and bracket.cents:
                lines.append(BillLine(f'{label} (minimum)' if index == 0 else label, None, None, bracket.cents))
            continue
        top = usage if bracket.upper is None else min(usage, bracket.upper)
        qty = max(Decimal(0), top - bracket.lower)
        if qty:
            lines.append(BillLine(label, qty, bracket.cents, round_half_up(qty * bracket.cents)))
    return lines


def bracket_label(bracket):
    """'0–5 m³', '6–10 m³', '71 m³ and above': whole m³ as the office writes them."""
    first = '0' if bracket.lower == 0 else format_reading(bracket.lower + 1)
    if bracket.upper is None:
        return f'{first} m³ and above'
    return f'{first}–{format_reading(bracket.upper)} m³'


def lines_to_json(lines):
    return json.dumps([line.to_dict() for line in lines])


def validate_plan_config(config):
    """Reject anything that is not a complete, parseable plan (used before saving a new plan)."""
    if not isinstance(config, dict) or set(config) != set(CATEGORIES):
        raise UserError('A rate plan needs both residential and commercial rates.')
    for category in CATEGORIES:
        plan_brackets(config, category)


def plan_brackets(plan, category):
    """The brackets of one type, in order; UserError when the plan is incomplete or out of order."""
    try:
        entry = plan[category]
        if 'brackets' in entry:
            return _saved_brackets(entry['brackets'])
        return _old_brackets([parse_pesos(value) for value in entry['minimums']], [parse_pesos(value) for value in entry['steps']])
    except (KeyError, TypeError, AttributeError):
        raise UserError('Rate plan is incomplete.') from None


def _saved_brackets(saved):
    if not saved or len(saved) > MAX_BRACKETS:
        raise UserError(f'A rate plan needs 1 to {MAX_BRACKETS} brackets.')
    brackets, lower = [], Decimal(0)
    for index, item in enumerate(saved):
        last = index == len(saved) - 1
        if ('upto' in item) == last:
            raise UserError('Only the last bracket is open (everything above); every other bracket needs its "up to" m³.')
        upper = None if last else parse_reading(item['upto'])
        if upper is not None and (upper != upper.to_integral_value() or upper <= lower):
            raise UserError('Each bracket must end on a whole number of m³ above the bracket before it.')
        kinds = [kind for kind in ('flat', 'per_m3') if kind in item]
        if len(kinds) != 1:
            raise UserError('Each bracket is either a flat amount or an amount per m³.')
        cents = parse_pesos(item[kinds[0]])
        if cents < 0:
            raise UserError('A bracket amount cannot be below ₱0.')
        brackets.append(Bracket(lower, upper, kinds[0] == 'flat', cents))
        lower = upper
    return brackets


def _old_brackets(minimums, steps):
    if len(minimums) not in (1, 2) or len(steps) != OLD_STEP_COUNT:
        raise UserError('A rate plan needs the 0–10 m³ minimum and seven per-m³ rates.')
    if len(minimums) == 1:
        brackets = [Bracket(Decimal(0), OLD_MINIMUM_TOPS[1], True, minimums[0])]
    else:
        brackets = [Bracket(Decimal(0), OLD_MINIMUM_TOPS[0], True, minimums[0]),
                    Bracket(OLD_MINIMUM_TOPS[0], OLD_MINIMUM_TOPS[1], True, minimums[1] - minimums[0])]
    for index, cents in enumerate(steps):
        lower = OLD_MINIMUM_TOPS[1] + OLD_STEP_WIDTH * index
        brackets.append(Bracket(lower, None if index == len(steps) - 1 else lower + OLD_STEP_WIDTH, False, cents))
    return brackets


def shared_brackets(config):
    """[(bracket, residential cents, commercial cents)]: both types share the "up to" m³ and the kinds (the rates
    page sets them once). UserError for a version where they differ, which no page can save."""
    residential, commercial = (plan_brackets(config, category) for category in CATEGORIES)
    if [(b.upper, b.flat) for b in residential] != [(b.upper, b.flat) for b in commercial]:
        raise UserError('This rate version has different brackets for residential and commercial.')
    return [(home, home.cents, shop.cents) for home, shop in zip(residential, commercial)]


def brackets_config(rows):
    """The stored config of rows [(upper or None, flat, residential cents, commercial cents)], last row open."""
    def item(upper, flat, cents):
        return {**({} if upper is None else {'upto': format_reading(upper)}), ('flat' if flat else 'per_m3'): cents_text(cents)}
    return {category: {'brackets': [item(upper, flat, amounts[index]) for upper, flat, *amounts in rows]}
            for index, category in enumerate(CATEGORIES)}


# --- rate plan access -------------------------------------------------------------------------

def get_plan(c, plan_id):
    return c.one('SELECT * FROM rate_plans WHERE id = ?', (plan_id,))


def current_plan(c, on=None):
    """Newest plan whose effective date has arrived (ties broken by creation time)."""
    return c.one(
        'SELECT * FROM rate_plans WHERE effective_from <= ? ORDER BY effective_from DESC, created_at DESC LIMIT 1',
        (on or db.today(),),
    )


def plan_config(plan_row):
    return json.loads(plan_row['config'])


def cents_text(cents):
    """Centavos as a rate plan stores them: '300', or '72.50' when there are centavos."""
    return str(cents // 100) if cents % 100 == 0 else f'{Decimal(cents) / 100:.2f}'


def restore_ten_cubic_minimum(c):
    """Put back the office's own version wherever the withdrawn December 3 update replaced it; return how many.

    Gemma saved "correction of 6-10 cum rate" (starts 2026-12-03) with 6–10 m³ equal to 0–5 m³: ₱300 residential, ₱400
    commercial. That update read it as a typing slip ("6-10 is another 300") and, at start-up, added a newer copy with
    ₱600 / ₱800 (id uuid5(SIX_TO_TEN_NAMESPACE, typed id)). Jorell, 2026-12-04: the minimum is 0 to 10 m³ = ₱300
    residential, ₱400 commercial, so that copy was wrong. Where it exists, a newer copy of the office's own version
    (same start) makes the office's amounts count again; both stay in the history. Ids are derived, so running this at
    every start or on a second computer adds nothing more. Jorell changed the rule again on December 15 (both minimums
    charged): `charge_both_minimums` runs after this and gives the office's version that rule.
    """
    restored = 0
    for plan in c.all('SELECT id, label, config, effective_from FROM rate_plans ORDER BY created_at'):
        wrong_copy = str(uuid.uuid5(SIX_TO_TEN_NAMESPACE, plan['id']))
        restore_id = str(uuid.uuid5(TEN_CUBIC_MINIMUM_NAMESPACE, plan['id']))
        if not get_plan(c, wrong_copy) or get_plan(c, restore_id):
            continue
        c.insert('rate_plans', {
            'id': restore_id, 'label': f'{plan["label"]} (0–10 m³ minimum)'[:120],
            'config': json.dumps(plan_config(plan), sort_keys=True), 'effective_from': plan['effective_from'],
            'created_at': db.now(),
            'note': 'Put back by an update: the minimum covers 0 to 10 m³ (office, December 4); '
                    'the 6–10 m³ amount of ₱600 / ₱800 added by the December 3 update was wrong.'})
        restored += 1
    return restored


# Jorell, 2026-12-15: 0–5 m³ and 6–10 m³ are both charged, ₱300 each (residential); commercial ₱400 each, as the board's
# ₱400 / ₱800 and the November workbooks.
BOTH_MINIMUMS = {'residential': 30000, 'commercial': 40000}


def charge_both_minimums(c):
    """Make the office's version charge 0–5 m³ and 6–10 m³ both; return how many copies were added.

    Jorell, 2026-12-15: "0 to 5 300, 6 to 10 300, ganyan pala dapat": 19 m³ is ₱1,230 (Gemma), as in the November
    workbooks. The office's versions of December 3 (₱300 for 0–5 and ₱300 for 6–10, of which only one was charged) and
    the update of the same morning (one ₱300 for 0 to 10 m³) charged ₱300 for 0 to 10 m³. Where the version that counts
    from a start date is one of those (₱300 / ₱400, one minimum or two equal ones), a newer copy with the same start
    charges 0–5 and 6–10 m³ both, then the same rates per m³. Any other amount was typed on purpose and is left for the
    office to check. Ids are derived, so a later start or a second computer adds nothing more.
    """
    newest = {}   # start date: the version that counts from it (the newest saved)
    for plan in c.all('SELECT * FROM rate_plans ORDER BY effective_from, created_at'):
        newest[plan['effective_from']] = plan
    added = 0
    for plan in newest.values():
        config = plan_config(plan)
        if not all('minimums' in config[category] and {parse_pesos(m) for m in config[category]['minimums']} == {cents}
                   for category, cents in BOTH_MINIMUMS.items()):
            continue
        copy_id = str(uuid.uuid5(BOTH_MINIMUMS_NAMESPACE, plan['id']))
        if get_plan(c, copy_id):
            continue
        residential, commercial = (plan_brackets(config, category) for category in CATEGORIES)
        rows = [(OLD_MINIMUM_TOPS[0], True, BOTH_MINIMUMS['residential'], BOTH_MINIMUMS['commercial']),
                (OLD_MINIMUM_TOPS[1], True, BOTH_MINIMUMS['residential'], BOTH_MINIMUMS['commercial'])]
        rows += [(home.upper, False, home.cents, shop.cents) for home, shop in zip(residential, commercial) if not home.flat]
        c.insert('rate_plans', {
            'id': copy_id, 'label': f'{plan["label"]} (0–5 and 6–10 m³ both charged)'[:120],
            'config': json.dumps(brackets_config(rows), sort_keys=True), 'effective_from': plan['effective_from'],
            'created_at': _later_than(db.now(), plan['created_at']),
            'note': 'Put in by an update (December 15, Jorell): 0–5 m³ and 6–10 m³ are both charged, ₱300 each '
                    '(commercial ₱400 each), then the same rates per m³.'})
        added += 1
    return added


def _later_than(now, other):
    """`now`, or just after `other` when the clock has not moved past it (one Windows clock tick is ~15 ms)."""
    if now > other:
        return now
    moment = datetime.strptime(other, '%Y-%m-%dT%H:%M:%S.%fZ') + timedelta(microseconds=1)
    return moment.strftime('%Y-%m-%dT%H:%M:%S.%fZ')


# --- settings -----------------------------------------------------------------------------------

def get_setting(c, key):
    """JSON-decoded value; KeyError for an unknown key (settings are seeded by migration)."""
    raw = c.scalar('SELECT value FROM settings WHERE key = ?', (key,))
    if raw is None:
        raise KeyError(key)
    return json.loads(raw)


def set_setting(c, key, value, user):
    stamp = {'value': json.dumps(value), 'updated_at': db.now(), 'updated_by': user['id'] if user else None}
    if c.scalar('SELECT 1 FROM settings WHERE key = ?', (key,)):
        c.update('settings', key, stamp)
    else:
        c.insert('settings', {'key': key, **stamp})


# --- Maynilad bill and system loss (per billing month) ---------------------------------------------
#
# The office's own method (their written note, 2026-11-15): Maynilad rate = total Maynilad bill ÷ Maynilad m³
# (₱3,215,356.84 ÷ 55,619 = ₱57.81); system loss rate = system loss amount ÷ its m³
# (₱439,773.24 ÷ 21,692 = ₱20.27). Homeowners pay consumption × system loss rate as a separate line,
# less any HOA subsidy (June 2026 SOA: HOA paid 50% of ₱26.54, homeowner charged 16 m³ × ₱13.27).
# Rates are rounded to the centavo once, the way the office writes them on the statement.
#
# Homeowners pay it only in a month whose `charge_loss` is ticked (office, 2026-12-19: it was charged for the bills of May to
# August 2026 and not since). Left out, the figures are kept for the reports and no bill has a system loss line; system loss
# still owed from older months is in the ledger and stays on the statement.

BULK_KEY_PREFIX = 'bulk_water:'
# The village's two Maynilad mother meters, as the office names them on its "Total consumption per phase" sheet
# (gen. luis + llano = MAYNILAD). Typing them is optional; when typed they must add up to the month's Maynilad m³.
MOTHER_METERS = (('gen_luis', 'Gen. Luis'), ('llano', 'Llano'))
CENTAVO = Decimal('0.01')


class BulkRates(NamedTuple):
    maynilad_rate: Decimal      # pesos per m³, 2 dp
    loss_rate: Decimal          # full system loss, pesos per m³, 2 dp
    charged_loss_rate: Decimal  # what a homeowner pays per m³ after the subsidy, 2 dp; 0 when the month does not charge it
    subsidy_percent: int
    is_charged: bool


def bulk_key(period):
    return f'{BULK_KEY_PREFIX}{period}'


def get_bulk_water(c, period):
    """The saved Maynilad figures for a billing month (some may still be missing: bulk_missing), or None."""
    raw = c.scalar('SELECT value FROM settings WHERE key = ?', (bulk_key(period),))
    return json.loads(raw) if raw is not None else None


# The figures a month needs before anybody is charged system loss. The office saves what it has and adds the rest later
# (Jorell, 2026-12-14), so a saved month may lack any of them.
BULK_FIGURES = {'maynilad_bill_cents': 'total Maynilad bill', 'maynilad_m3': 'total Maynilad cubic metres',
                'loss_cents': 'system loss amount', 'loss_m3': 'system loss cubic metres'}


def bulk_missing(figures):
    """The figures a month still lacks, in words; every one of them when nothing is saved."""
    return [label for key, label in BULK_FIGURES.items() if (figures or {}).get(key) is None]


def charges_loss(figures):
    """Whether the homeowners pay the month's system loss. A month saved without the choice does not charge it."""
    return (figures or {}).get('charge_loss') is True


def rate_per_m3(cents, m3):
    """Pesos per m³, rounded to the centavo once; None while either figure is missing."""
    if cents is None or m3 is None:
        return None
    return (Decimal(cents) / 100 / Decimal(m3)).quantize(CENTAVO, 'ROUND_HALF_UP')


def bulk_rates(figures):
    """Per-m³ rates from saved figures; None until the month is complete, so no bill is made from half of them."""
    if bulk_missing(figures):
        return None
    maynilad = rate_per_m3(figures['maynilad_bill_cents'], figures['maynilad_m3'])
    loss = rate_per_m3(figures['loss_cents'], figures['loss_m3'])
    subsidy, is_charged = int(figures.get('subsidy_percent', 0)), charges_loss(figures)
    charged = (loss * (100 - subsidy) / 100).quantize(CENTAVO, 'ROUND_HALF_UP') if is_charged else Decimal(0)
    return BulkRates(maynilad, loss, charged, subsidy, is_charged)


def period_bulk_rates(c, period):
    return bulk_rates(get_bulk_water(c, period))


def parse_cubic_meters(text, label):
    """'55,619' or '55619.5' -> Decimal m³ above zero (a zero divisor would make no rate)."""
    value = str(text).strip().replace(',', '')
    try:
        m3 = parse_reading(value)
    except UserError:
        raise UserError(f'{label}: type cubic metres as a number, like 55,619.') from None
    if m3 <= 0:
        raise UserError(f'{label} must be more than zero.')
    return m3


def current_period(c):
    """Billing period being worked on (YYYY-MM): the `current_period` setting, else LAST month.

    The office bills a month after it ends (site visit: "if it is November now, October should appear"), so a
    new install starts on the previous month; the administrator moves it on from Reading & SOA.
    """
    raw = c.scalar("SELECT value FROM settings WHERE key = 'current_period'")
    if raw is not None:
        return json.loads(raw)
    first_of_month = date.fromisoformat(db.today()).replace(day=1)
    return (first_of_month - timedelta(days=1)).strftime('%Y-%m')


# --- statement numbers --------------------------------------------------------------------------

def next_statement_no(c, period):
    """'<node_short>-YYYYMM-<seq:05d>'; seq counts per node and period.

    Must run inside the issuing transaction: the write lock makes read-max-then-insert safe, and the
    node prefix means two offices never need to coordinate numbers.
    """
    if not PERIOD_PATTERN.fullmatch(period):
        raise UserError('Use a billing period in YYYY-MM format.')
    db.ensure_node(c)
    node_short = c.scalar("SELECT value FROM sync_state WHERE key = 'node_short'")
    prefix = f"{node_short}-{period.replace('-', '')}-"
    last = c.scalar('SELECT MAX(statement_no) FROM bills WHERE statement_no LIKE ?', (prefix + '%',))
    sequence = int(last[len(prefix):]) + 1 if last else 1
    return f'{prefix}{sequence:05d}'
