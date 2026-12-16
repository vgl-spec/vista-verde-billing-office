"""Vista Verde HOA billing. `main()` is the single entry point (see app/server.py).

Imports inside `main` are deliberate: the package must import cleanly for tools and tests without
dragging in the web layer or optional dependencies.
"""
import sys
from datetime import datetime, timedelta, timezone


class UserError(ValueError):
    """A problem the person can fix; the message is plain language and safe to show them."""


class NeedsConfirm(UserError):
    """Unusual but possible: the person may go on after reading why. `code` names what they confirm."""

    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


REQUEST_KEY_RETENTION = timedelta(days=30)
USAGE = 'Usage: python app/server.py [create-admin <username>]'


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    from . import auth, db
    try:
        settings = bootstrap()
    except UserError as error:
        raise SystemExit(f'Cannot start: {error}') from None
    if argv[:1] == ['create-admin'] and len(argv) == 2:
        return _create_admin(argv[1], auth, db)
    if argv:
        raise SystemExit(USAGE)
    _serve(settings)


def bootstrap(env=None):
    """Shared start-up for the office server and the serverless (Vercel) entry: config, migrations,
    node identity, housekeeping. Raises UserError on bad configuration."""
    from . import config, db, migrate
    settings = config.load(env)
    db.configure(settings)
    migrate.run()
    with db.transaction() as c:
        db.ensure_node(c)
        _run_startup_maintenance(c)
    _fees_to_ar()
    _drop_paper_from_numbers()
    _settle_excel_days()
    _void_recorded_twice()
    _add_sealed_member_list()
    _office_undos()
    return settings


def create_app(settings):
    """Register every route and open first-run setup when no user exists yet. The setup code is printed
    to the console (office) or the function log (Vercel) only, never shown in a page."""
    from . import auth, db, http, routes  # noqa: F401 - importing routes registers every handler
    app = http.App(settings)
    with db.transaction() as c:
        needs_setup = auth.count_users(c) == 0
        code = app.setup_gate.issue(c) if needs_setup else None
    if needs_setup:
        print('No users exist yet. First-run setup:', flush=True)
        print(f'  open /setup in a browser and enter this one-time code: {code}', flush=True)
        print('  (or run: python app/server.py create-admin <username>)', flush=True)
    return app


def _serve(settings):
    from . import copies, http, sync
    app = create_app(settings)
    sync.start_worker(settings)  # idles until an admin sets up and enables sync
    copies.start_worker(settings)  # daily backup and Excel copies on this computer
    http.serve(app)


def _create_admin(username, auth, db):
    import getpass
    password = getpass.getpass(f'Password (at least {auth.PASSWORD_MIN_LENGTH} characters): ')
    if password != getpass.getpass('Repeat password: '):
        raise SystemExit('The passwords did not match; no user was created.')
    try:
        with db.transaction() as c:
            auth.create_user(c, username, username, password, 'admin')
    except UserError as error:
        raise SystemExit(f'No user created: {error}') from None
    print(f'Administrator {username.strip().lower()} created. Start the server and sign in.')


def _run_startup_maintenance(c):
    from . import alerts, billing
    cutoff = (datetime.now(timezone.utc) - REQUEST_KEY_RETENTION).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    c.execute('DELETE FROM requests WHERE created_at < ?', (cutoff,))
    if billing.get_setting(c, 'policy_confirmed'):
        alerts.resolve_alert(c, 'policy_unconfirmed', 'billing-policy', None)
    else:
        alerts.raise_alert(c, 'policy_unconfirmed', 'billing-policy',
                           'Billing rules still need the office to confirm them (penalty, dues, rates).',
                           '/admin', 'warn')
    restored = billing.restore_ten_cubic_minimum(c)
    if restored:
        print(f'{restored} water rate version(s) put back: the minimum covers 0 to 10 m³ again.', flush=True)
    both = billing.charge_both_minimums(c)
    if both:
        print(f'{both} water rate version(s) now charge 0–5 m³ and 6–10 m³ both (Jorell, December 15).', flush=True)
    _drafts_follow_rates(c)


def _fees_to_ar():
    """Fees that came in from the cashier workbook as SI become AR (importer/cashbook.py). Its own transaction, and it
    never stops the server from starting: only the name of the paper is wrong until it succeeds."""
    from . import db
    from .importer import cashbook
    try:
        with db.transaction() as c:
            changed = cashbook.fees_to_ar(c)
    except Exception as error:  # noqa: BLE001 - reported on the console and tried again at the next start
        print(f'Miscellaneous receipts from Excel were not changed from SI to AR: {error}', flush=True)
        return
    if changed:
        print(f'{changed:,} miscellaneous receipts from Excel changed from SI to AR.', flush=True)


def _drop_paper_from_numbers():
    """Receipt numbers typed with their paper in front ("AR 582-B") keep only the number (cashier.py,
    drop_paper_from_numbers). Its own transaction; it never stops the server from starting."""
    from . import cashier, db
    try:
        with db.transaction() as c:
            changed, left = cashier.drop_paper_from_numbers(c)
    except Exception as error:  # noqa: BLE001 - reported on the console and tried again at the next start
        print(f'Receipt numbers typed with AR, OR or SI in front were not put right: {error}', flush=True)
        return
    if changed:
        print(f'{changed:,} receipt numbers typed with AR, OR or SI in front now keep only the number.', flush=True)
    if left:
        print(f'{left:,} receipt numbers typed with AR, OR or SI in front were left: the plain number is already used.', flush=True)


def _settle_excel_days():
    """Workbook receipts of the days before the balances were brought in, recorded as if paid that day, are put right
    (importer/cashbook.py, settle_excel_days). Its own transaction; it never stops the server from starting."""
    from . import db
    from .importer import cashbook
    try:
        with db.transaction() as c:
            fixed, left = cashbook.settle_excel_days(c)
    except Exception as error:  # noqa: BLE001 - reported on the console and tried again at the next start
        print(f'Receipts of the Excel days were not put right: {error}', flush=True)
        return
    if fixed:
        print(f'{fixed:,} receipts dated before November 21 put right: Excel had already counted them.', flush=True)
    if left:
        print(f'{left:,} receipts dated before November 21 need the developer: older balances would take their money.', flush=True)


def _void_recorded_twice():
    """A workbook receipt recorded again beside the same receipt typed at the cashier with zeros in front of its number is
    voided (importer/cashbook.py, void_recorded_twice). Its own transaction; it never stops the server from starting."""
    from . import db
    from .importer import cashbook
    from .routes.payments import void_posted
    try:
        with db.transaction() as c:
            voided = cashbook.void_recorded_twice(c, void_posted)
    except Exception as error:  # noqa: BLE001 - reported on the console and tried again at the next start
        print(f'Receipts recorded twice were not voided: {error}', flush=True)
        return
    if voided:
        print(f'{voided:,} receipts from Excel voided: the cashier had typed the same receipt with zeros in front.', flush=True)


def _office_undos():
    """Balance corrections the office asked to take back (undo.OFFICE_UNDOS). Its own transaction; it never stops the
    server from starting."""
    from . import db, undo
    try:
        with db.transaction() as c:
            done = undo.office_undos(c)
    except Exception as error:  # noqa: BLE001 - reported on the console and tried again at the next start
        print(f'Balance corrections the office asked to take back were not taken back: {error}', flush=True)
        return
    if done:
        print(f'{done} balance correction(s) taken back, as the office asked (see the activity log).', flush=True)


def _add_sealed_member_list():
    """Homeowners of a dues-only phase that came with the update (importer/members.py, sealed list). Its own
    transaction, so a failure adds nobody; it never stops the server from starting (Import Excel can still add them)."""
    from . import db
    from .importer import members
    try:
        with db.transaction() as c:
            added = members.add_sealed_list(c)
    except Exception as error:  # noqa: BLE001 - reported on the console; the office can still upload the list by hand
        print(f'The member list that came with the update was not added: {error}', flush=True)
        return
    if added:
        print(f'{added} Phase 2A homeowners added from the member list that came with the update.', flush=True)


def _drafts_follow_rates(c):
    """A rate version can arrive without anyone saving it on this computer (an update's migration, sync), and a draft
    keeps the amounts it was made with: work such drafts out again now. Never stops the server from starting; issuing
    holds and refreshes any draft still left behind."""
    from .routes import cycle
    try:
        changed = cycle.refresh_drafts_to_rates(c)
    except UserError as error:
        print(f'Draft bills were not worked out again: {error}', flush=True)
        return
    if changed:
        print(f'{changed:,} draft bills were worked out again with the water rates now in force.', flush=True)
