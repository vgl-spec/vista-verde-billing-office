"""Putting the water balance right box by box (office, 2026-12-23).

"Correct the balance" lowers the oldest month first, so a bill of the month before could not be lowered without the old one
going down instead. Here an administrator types what each box of the water receipt should say; the difference is posted on
that box only. Nothing is erased: every difference is an `adjustment` line of the ledger.
"""
from . import UserError, audit, cashier, ledger, receipts, statements
from .money import format_pesos

RAISED_BY_OLD_BALANCE = ('system_loss', 'penalty')   # their column comes from the kind of charge, which an adjustment has not


def correct_water(c, user, account, shown, right, reason):
    """Make each box owe `right[part]` centavos. `shown` is what the page said was owed when the amounts were typed.
    Returns {part: (before, after)} of the boxes that changed. Runs inside the caller's transaction."""
    if c.dialect == 'postgres':   # SQLite lets one writer in at a time; Postgres needs the second press to wait here
        c.one('SELECT id FROM accounts WHERE id = ? FOR UPDATE', (account['id'],))
    period = cashier.statement_period(c)
    aging = ledger.aging(c, account['id'])
    owed = cashier.water_owed(aging, period)
    if owed != shown:
        raise UserError('The balance changed while this page was open (a payment or another correction). Nothing was saved. '
                        'Open the homeowner again and check the amounts.')
    changed = {part: (owed[part], right[part]) for part in ledger.WATER_PARTS if right[part] != owed[part]}
    if not changed:
        raise UserError('Every box already says that amount. Type the right amount in the box that is wrong.')
    posted = []
    for part, (before, after) in changed.items():
        if after > before:
            posted.append(_raise(c, user, account, aging, period, part, after - before))
        else:
            posted += _lower(c, user, account, aging, period, part, before - after)
    # Money paid ahead would pay a raised box at once, and the box would not say what was typed.
    if cashier.water_owed(ledger.aging(c, account['id']), period) != right:
        raise UserError('This homeowner has money paid ahead, which would pay the amount added at once. Nothing was saved. '
                        'Open “How the balance was reached” to see that money first.')
    audit.log(c, user, 'account.adjust', 'account', account['id'],
              {f'owed_{part}_cents': before for part, (before, _) in changed.items()},
              {**{f'owed_{part}_cents': after for part, (_, after) in changed.items()},
               'amount_cents': sum(after - before for before, after in changed.values()), 'ledger_entries': posted, 'reason': reason})
    return changed


def _raise(c, user, account, aging, period, part, cents):
    if part in RAISED_BY_OLD_BALANCE:
        raise UserError(f'{ledger.WATER_PARTS[part]} can only be lowered here. To add one, use “Add an old balance” on this page.')
    month = {'current': period, 'previous': ledger.month_before(period)}.get(part) or _old_month(aging, period)
    return _post(c, user, account, cents, month, None)


def _old_month(aging, period):
    """The newest old month still owed, or the month before Previous when nothing old is owed."""
    mine = _charges(aging, period, 'old')
    return mine[-1].period if mine else ledger.month_before(ledger.month_before(period))


def _lower(c, user, account, aging, period, part, cents):
    return [_post(c, user, account, -taken, charge.period, charge.entry_id)
            for charge, taken in receipts.spread(_charges(aging, period, part), cents)]


def _charges(aging, period, part):
    return [ch for ch in aging.open_charges if ch.purpose == 'bill' and ledger.water_part(ch, period) == part]


def _post(c, user, account, cents, month, pays_id):
    # The reason stays in the activity log: a statement names an old balance by the words of its line, so a reason with
    # "dues" in it would print water as dues (statements.prior_line).
    return ledger.post(c, account['id'], 'adjustment', cents, period=month, memo=f'Water bill {statements.month_label(month)}, corrected',
                       user=user, applies_to='bill', pays_id=pays_id)


def words(changed):
    return ', '.join(f'{ledger.WATER_PARTS[part]} from {format_pesos(before)} to {format_pesos(after)}' for part, (before, after) in changed.items())
