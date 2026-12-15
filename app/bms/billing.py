"""Rate plans, the progressive water calculation, settings access and statement numbers.

A rate plan config is {category: {"minimums": [m_0_10], "steps": [s_11_20 ... s_71_up]}} with peso amounts as strings:
one flat minimum for 0 to 10 m³ (Jorell, 2026-12-15), then a rate per m³ for each bracket above. Versions saved before
then have two minimums, [m_0_5, m_6_10], one of which is charged (never both); they still work out as they did. Bills snapshot the plan id and the calculated lines, so changing
rates later never rewrites an existing bill.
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
MINIMUM_LABELS = ('0–5 m³', '6–10 m³')   # versions saved before 2026-12-15
TEN_CUBIC_LABELS = ('0–10 m³',)
MINIMUM_CEILINGS = (Decimal(5), Decimal(10))
STEP_WIDTH = Decimal(10)
STEP_LABELS = ('11–20 m³', '21–30 m³', '31–40 m³', '41–50 m³', '51–60 m³', '61–70 m³', '71 m³ and above')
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
FLAT_MINIMUM_NAMESPACE = uuid.UUID('6f1d0000-0000-4000-8000-0000000010b0')  # ids of the one-minimum copies (2026-12-15)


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


def calculate(previous, present, plan, category):
    """Water charge for one meter reading pair. Raises UserError on bad input (fail closed)."""
    if category not in CATEGORIES:
        raise UserError(f'Unknown account type: {category!r}.')
    usage = parse_reading(present) - parse_reading(previous)
    if usage < 0:
        raise UserError('Present reading cannot be lower than the previous reading. Check for a meter replacement or a typing mistake.')
    minimums, steps = plan_rates(plan, category)
    tier = 0 if usage <= MINIMUM_CEILINGS[0] or len(minimums) == 1 else 1
    lines = [BillLine(f'{minimum_labels(minimums)[tier]} (minimum)', None, None, minimums[tier])]
    for index, rate_cents in enumerate(steps):
        lower = MINIMUM_CEILINGS[1] + STEP_WIDTH * index
        qty = max(Decimal(0), usage - lower)
        if index < len(steps) - 1:
            qty = min(qty, STEP_WIDTH)
        if qty:
            lines.append(BillLine(STEP_LABELS[index], qty, rate_cents, round_half_up(qty * rate_cents)))
    return Calculation(usage, sum(line.amount_cents for line in lines), lines)


def minimum_labels(minimums):
    """What the minimums of a version cover: one flat 0–10 m³, or 0–5 and 6–10 m³ in a version saved before 2026-12-15."""
    return TEN_CUBIC_LABELS if len(minimums) == len(TEN_CUBIC_LABELS) else MINIMUM_LABELS


def lines_to_json(lines):
    return json.dumps([line.to_dict() for line in lines])


def validate_plan_config(config):
    """Reject anything that is not a complete, parseable plan (used before saving a new plan)."""
    if not isinstance(config, dict) or set(config) != set(CATEGORIES):
        raise UserError('A rate plan needs both residential and commercial rates.')
    for category in CATEGORIES:
        plan_rates(config, category)


def plan_rates(plan, category):
    """(minimums, steps) of one type in centavos; UserError when the plan is incomplete."""
    try:
        entry = plan[category]
        minimums = [parse_pesos(value) for value in entry['minimums']]
        steps = [parse_pesos(value) for value in entry['steps']]
    except (KeyError, TypeError):
        raise UserError('Rate plan is incomplete.') from None
    if len(minimums) not in (len(TEN_CUBIC_LABELS), len(MINIMUM_LABELS)) or len(steps) != len(STEP_LABELS):
        raise UserError('A rate plan needs the 0–10 m³ minimum and seven per-m³ rates.')
    return minimums, steps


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
    every start or on a second computer adds nothing more.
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


def one_ten_cubic_minimum(c):
    """Give the office's version one flat 0–10 m³ minimum; return how many copies were added.

    Jorell, 2026-12-15: the rates page listed "0–5 m³ ₱300" and "6–10 m³ ₱300" and read as charging both ("doble
    singil"), though only one was ever charged. Where the version in force from a start date has the same amount for both,
    in both types, a newer copy with that one amount for 0–10 m³ takes its place: the same bills, one line. A version
    whose two minimums differ (the seeded ₱300 / ₱600) is a different rule and is left alone. Ids are derived, so a later
    start or a second computer adds nothing more.
    """
    newest = {}   # start date: the version that counts from it (the newest saved)
    for plan in c.all('SELECT * FROM rate_plans ORDER BY effective_from, created_at'):
        newest[plan['effective_from']] = plan
    added = 0
    for plan in newest.values():
        config = plan_config(plan)
        if not all(len(config[category]['minimums']) == len(MINIMUM_LABELS)
                   and len(set(plan_rates(config, category)[0])) == 1 for category in CATEGORIES):
            continue
        copy_id = str(uuid.uuid5(FLAT_MINIMUM_NAMESPACE, plan['id']))
        if get_plan(c, copy_id):
            continue
        flat = {category: {'minimums': config[category]['minimums'][:1], 'steps': config[category]['steps']} for category in CATEGORIES}
        c.insert('rate_plans', {
            'id': copy_id, 'label': f'{plan["label"]} (one 0–10 m³ minimum)'[:120],
            'config': json.dumps(flat, sort_keys=True), 'effective_from': plan['effective_from'],
            'created_at': _later_than(db.now(), plan['created_at']),
            'note': 'Put in by an update (December 15): one amount for 0 to 10 m³, the same bills as before. 0–5 and 6–10 m³ '
                    'had the same amount and only one of them was ever charged.'})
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

BULK_KEY_PREFIX = 'bulk_water:'
# The village's two Maynilad mother meters, as the office names them on its "Total consumption per phase" sheet
# (gen. luis + llano = MAYNILAD). Typing them is optional; when typed they must add up to the month's Maynilad m³.
MOTHER_METERS = (('gen_luis', 'Gen. Luis'), ('llano', 'Llano'))
CENTAVO = Decimal('0.01')


class BulkRates(NamedTuple):
    maynilad_rate: Decimal      # pesos per m³, 2 dp
    loss_rate: Decimal          # full system loss, pesos per m³, 2 dp
    charged_loss_rate: Decimal  # what a homeowner pays per m³ after the subsidy, 2 dp
    subsidy_percent: int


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
    subsidy = int(figures.get('subsidy_percent', 0))
    charged = (loss * (100 - subsidy) / 100).quantize(CENTAVO, 'ROUND_HALF_UP')
    return BulkRates(maynilad, loss, charged, subsidy)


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
