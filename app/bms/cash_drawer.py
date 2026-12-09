"""The cashier's cash drawer: counting it, what each day should hold, and the rule that keeps cash payments in a day.

One business day = one row in `cash_drawers` (opened with a counted opening balance) plus at most one standing row in
`cash_drawer_closings` (the counted ending balance). Tally for a day:

    earned today      = closing + cash taken to the bank + cash paid out (vouchers, refunds) during the day - opening
    cash collections  = posted cash payments dated that day (the same figure as the Collections report's cash line)
    difference        = earned today - cash collections   (0 = tally, below 0 = short, above 0 = over)

A day has one opening and one closing however often cash is carried to the bank; each trip is a row of
`cash_drawer_takeouts`, so a deposit made at noon is not missing money at closing.

Only cash goes into the drawer tally; check, GCash and bank payments are reported beside it. The checks sitting in the
drawer, and the GCash and bank transfers received, are counted at closing too, one by one, each method compared
with the payments of that method recorded that day.
"""
import json
from dataclasses import dataclass
from datetime import date

from . import NeedsConfirm, UserError, db, payment_details
from .money import format_pesos, parse_pesos

# Philippine notes and coins counted by pieces, largest first, in centavos (the P20 coin and note count together).
DENOMINATIONS = (100000, 50000, 20000, 10000, 5000, 2000, 1000, 500, 100)
LOOSE_COINS = 'coins'          # centavo coins are typed as one amount; nobody counts 25-centavo pieces one by one
MAX_PIECES = 99999
MAX_LOOSE_COINS_CENTS = 100000  # more than P1,000 in centavo coins is a typing mistake, not a drawer


@dataclass(frozen=True)
class DaySummary:
    """One business day's figures. `closing_cents` and the closing-only fields are None while the day is open."""
    opening_cents: int
    cash_collected_cents: int        # live: recomputed from payments every time
    other_collected_cents: int       # check, GCash, bank, other: not in the drawer
    closing_cents: int | None
    removed_cents: int | None
    collected_at_closing_cents: int | None
    taken_out_cents: int = 0         # carried to the bank while the day was open
    paid_out_cents: int = 0          # cash vouchers and refunds paid out of the drawer (bms.cash_out)

    @property
    def expected_in_drawer_cents(self):
        return self.opening_cents + self.cash_collected_cents - self.taken_out_cents - self.paid_out_cents

    @property
    def earned_cents(self):
        """The day's cash: the ending plus every peso that left the drawer during the day, minus the opening."""
        return None if self.closing_cents is None else self.closing_cents + self.taken_out_cents + self.paid_out_cents - self.opening_cents

    @property
    def difference_cents(self):
        """Counted minus expected: negative = short, positive = over. None while the day is open."""
        return None if self.closing_cents is None else self.earned_cents - self.cash_collected_cents

    @property
    def left_in_drawer_cents(self):
        return None if self.closing_cents is None else self.closing_cents - self.removed_cents

    @property
    def changed_after_closing_cents(self):
        """Cash collections added or voided after the day was closed (0 when nothing moved)."""
        if self.collected_at_closing_cents is None:
            return 0
        return self.cash_collected_cents - self.collected_at_closing_cents


# --- counting -------------------------------------------------------------------------------------------

def field_name(denomination):
    return f'count_{denomination}'


def denomination_label(denomination):
    return f'₱{denomination // 100:,}'


def parse_counts(form):
    """The counted pieces from a count form -> {'100000': pieces, ..., 'coins': centavos}. Blank means none.

    Raises UserError naming the box that is wrong, so the cashier knows which line to fix.
    """
    counts = {}
    for denomination in DENOMINATIONS:
        text = str(form.get(field_name(denomination), '')).strip().replace(',', '')
        if text == '':
            pieces = 0
        elif text.isdigit() and len(text) <= len(str(MAX_PIECES)) and int(text) <= MAX_PIECES:
            pieces = int(text)
        else:
            raise UserError(f'{denomination_label(denomination)}: type how many pieces, a whole number from 0 to {MAX_PIECES:,}.')
        counts[str(denomination)] = pieces
    coins_text = str(form.get(LOOSE_COINS, '')).strip()
    try:
        coins = parse_pesos(coins_text) if coins_text else 0
    except UserError as error:
        raise UserError(f'Coins below ₱1: {error}') from None
    if coins > MAX_LOOSE_COINS_CENTS:
        raise UserError(f'Coins below ₱1: {format_pesos(coins)} is more than {format_pesos(MAX_LOOSE_COINS_CENTS)}. '
                        'Count the ₱1 and larger coins in their own boxes.')
    counts[LOOSE_COINS] = coins
    return counts


def count_total(counts):
    return sum(int(denomination) * counts.get(str(denomination), 0) for denomination in DENOMINATIONS) + counts.get(LOOSE_COINS, 0)


def dump_counts(counts):
    return json.dumps(counts, sort_keys=True)


def load_counts(text):
    stored = json.loads(text or '{}')
    return {str(d): int(stored.get(str(d), 0)) for d in DENOMINATIONS} | {LOOSE_COINS: int(stored.get(LOOSE_COINS, 0))}


def count_form_values(counts):
    """Counts -> the form's own field values (for prefilling a count form or carrying it to the review page)."""
    values = {field_name(d): str(counts[str(d)]) if counts.get(str(d)) else '' for d in DENOMINATIONS}
    values[LOOSE_COINS] = format_pesos(counts[LOOSE_COINS]).lstrip('₱') if counts.get(LOOSE_COINS) else ''
    return values


# --- checks, GCash and transfers counted at closing ----------------------------------------------------------

# What the cashier counts at closing besides cash, each method compared on its own with what was recorded that day.
NON_CASH_METHODS = ('check', 'gcash', 'bank')
MAX_NON_CASH_ROWS = 10
NON_CASH_PARTS = ('method', 'amount', 'bank', 'bank_account_no', 'reference_no')


def non_cash_field(part, index):
    """Numbered names, not a repeated field: the review page carries every box back as a hidden field."""
    return f'noncash_{part}_{index}'


def parse_non_cash(form):
    """The checks, GCash and transfers typed on the closing form -> [{method, amount_cents, bank, bank_account_no,
    reference_no}]. A row with no amount and no detail is empty (its method choice alone does not count). A typed row
    needs what a payment of that method needs (payment_details.REQUIRED). Raises UserError naming the row."""
    items = []
    for index in range(MAX_NON_CASH_ROWS):
        typed = {part: ' '.join(str(form.get(non_cash_field(part, index), '')).split()) for part in NON_CASH_PARTS}
        if not any(typed[part] for part in NON_CASH_PARTS[1:]):
            continue
        where = f'Row {index + 1}'
        if typed['method'] not in NON_CASH_METHODS:
            raise UserError(f'{where}: choose Check, GCash or Bank transfer.')
        if not typed['amount']:
            raise UserError(f'{where}: type the amount.')
        try:
            amount = parse_pesos(typed['amount'])
            details = payment_details.clean(typed['method'], bank=typed['bank'], bank_account_no=typed['bank_account_no'],
                                            reference_no=typed['reference_no'])
        except UserError as error:
            raise UserError(f'{where}: {error}') from None
        if amount <= 0:
            raise UserError(f'{where}: the amount must be more than zero.')
        items.append({'method': typed['method'], 'amount_cents': amount, 'bank': details.bank,
                      'bank_account_no': details.bank_account_no, 'reference_no': details.reference_no})
    return items


def non_cash_by_method(items):
    """{method: centavos} of the counted items, every non-cash method present (0 when none was counted)."""
    totals = dict.fromkeys(NON_CASH_METHODS, 0)
    for item in items:
        totals[item['method']] += item['amount_cents']
    return totals


def dump_non_cash(items):
    return json.dumps(items, sort_keys=True)


def load_non_cash(text):
    return json.loads(text or '[]')


def non_cash_form_values(items):
    """Counted items -> the closing form's own field values, row by row (to the review page and back)."""
    values = {}
    for index, item in enumerate(items):
        values[non_cash_field('amount', index)] = format_pesos(item['amount_cents']).lstrip('₱')
        for part in ('method', 'bank', 'bank_account_no', 'reference_no'):
            values[non_cash_field(part, index)] = item[part]
    return values


# --- reading the drawer -------------------------------------------------------------------------------

DRAWER_COLUMNS = ('d.id, d.business_date, d.status, d.opening_cents, d.opening_counts, d.expected_opening_cents, '
                  'd.previous_drawer_id, d.opening_note, d.opened_by, d.opened_at')


def drawer_on(c, day):
    """The drawer opened for this business date, or None."""
    return c.one(f'SELECT {DRAWER_COLUMNS} FROM cash_drawers d WHERE d.business_date = ?', (day,))


def load_drawer(c, drawer_id):
    return c.one(f'SELECT {DRAWER_COLUMNS} FROM cash_drawers d WHERE d.id = ?', (drawer_id,))


def posted_closing(c, drawer_id):
    return c.one("SELECT * FROM cash_drawer_closings WHERE drawer_id = ? AND status = 'posted'", (drawer_id,))


def unclosed_before(c, day):
    """The earliest day before `day` that was opened and never closed (its closing missing or voided), or None.
    Answered from the partial index of open days, so it stays instant however many days have been closed."""
    return c.one("SELECT id, business_date FROM cash_drawers WHERE status = 'open' AND business_date < ? "
                 'ORDER BY business_date LIMIT 1', (day,))


def last_closed_before(c, day):
    """The latest day before `day` with a standing closing: (drawer row, closing row), or (None, None)."""
    drawer = c.one(f"SELECT {DRAWER_COLUMNS} FROM cash_drawers d WHERE d.status = 'closed' "
                   'AND d.business_date < ? ORDER BY d.business_date DESC LIMIT 1', (day,))
    if drawer is None:
        return None, None
    return drawer, posted_closing(c, drawer['id'])


def day_collections(c, day):
    """(cash, everything else) collected on this day, posted payments only, in one index-only query."""
    row = c.one("SELECT COALESCE(SUM(CASE WHEN method = 'cash' THEN amount_cents ELSE 0 END), 0) AS cash, "
                "COALESCE(SUM(CASE WHEN method <> 'cash' THEN amount_cents ELSE 0 END), 0) AS other "
                "FROM payments WHERE paid_on = ? AND status = 'posted'", (day,))
    return row['cash'], row['other']


def taken_out(c, drawer_id):
    """Cash carried to the bank while this day was open, voided trips not counted."""
    return c.scalar("SELECT COALESCE(SUM(amount_cents), 0) FROM cash_drawer_takeouts WHERE drawer_id = ? AND status = 'posted'", (drawer_id,))


def paid_out(c, drawer_id):
    """Cash paid out of this day's drawer by cash vouchers and refunds (bms.cash_out), voided ones not counted."""
    return c.scalar("SELECT COALESCE(SUM(amount_cents), 0) FROM cash_outs WHERE drawer_id = ? AND status = 'posted'", (drawer_id,))


def summarize(c, drawer, closing=None):
    """The day's figures; pass the standing closing (or None while the day is open)."""
    cash, other = day_collections(c, drawer['business_date'])
    return DaySummary(
        opening_cents=drawer['opening_cents'],
        cash_collected_cents=cash,
        other_collected_cents=other,
        closing_cents=closing['closing_cents'] if closing else None,
        removed_cents=closing['removed_cents'] if closing else None,
        collected_at_closing_cents=closing['cash_collected_cents'] if closing else None,
        taken_out_cents=taken_out(c, drawer['id']),
        paid_out_cents=paid_out(c, drawer['id']),
    )


# --- the cash payment rule ----------------------------------------------------------------------------

def check_cash_payment(c, paid_on):
    """Ask before saving a cash payment that makes a day's drawer differ from what was counted.

    Today's cash needs today's drawer opened first, and a day already closed was already counted. The payer is at the
    window all the same, so both can be confirmed (NeedsConfirm); the day then shows the difference and the office gets
    a note. Days with no drawer at all are earlier history (before the drawer was used) and need no question.
    """
    drawer = drawer_on(c, paid_on)
    if drawer is None:
        if paid_on == db.today():
            raise NeedsConfirm('Open today’s cash drawer first: Cashier > Cash drawer, count the opening cash. If the payer cannot '
                               'wait, save this payment now and leave its money out when you count the opening cash.', 'unopened')
        return
    if drawer['status'] == 'closed':
        raise NeedsConfirm(f'The cash drawer for {db.spoken_date(date.fromisoformat(paid_on))} is already closed. This payment can be saved as a '
                           'late entry: it counts in that day’s collections, and that day’s closing will show the difference. '
                           'If the closing itself is wrong, it can be voided and the day counted again.', 'late')
