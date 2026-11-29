"""Health check of the office server for troubleshooting. Started by CHECK.bat; also used by UPDATE.bat.

    python tools/check_system.py                 print the check and save it as app/data/check-report.txt
    python tools/check_system.py --try-upgrade   open a throw-away COPY of the database with this version of the system

Read-only: the office's records are never changed. The report holds counts, versions and error places, never a
homeowner's name, amount or number, so it can be sent to the developer.
Exit code 0 = everything needed is fine, 1 = at least one line marked FAIL.
"""
import argparse
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'app'))
DATA = ROOT / 'app' / 'data'
MIGRATIONS_DIR = ROOT / 'app' / 'bms' / 'migrations'
NEEDED_FREE_MB = 500
BACKUP_MAX_AGE_DAYS = 2
ERRORS_SHOWN = 10


class Report:
    def __init__(self):
        self.lines, self.failed = [], False

    def add(self, state, text):
        self.failed = self.failed or state == 'FAIL'
        self.lines.append(f'  {state:<5} {text}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--database', type=Path, default=DATA / 'bms.sqlite3', help=argparse.SUPPRESS)
    parser.add_argument('--try-upgrade', action='store_true')
    args = parser.parse_args(argv)
    if args.try_upgrade:
        return try_upgrade(args.database)
    report = check(args.database)
    heading = f'Vista Verde billing check, {datetime.now():%B} {datetime.now().day}, {datetime.now().year} {datetime.now():%I:%M %p}'
    text = '\n'.join([heading, '', *report.lines, '',
                      'Something needs attention: see the lines marked FAIL.' if report.failed else 'Everything needed is fine.'])
    print(text)
    try:
        args.database.parent.mkdir(parents=True, exist_ok=True)
        (args.database.parent / 'check-report.txt').write_text(text + '\n', encoding='utf-8')
        print(f"\nSaved as {args.database.parent / 'check-report.txt'} (no homeowner's data in it: safe to send to the developer)")
    except OSError as problem:
        print(f'The report could not be saved: {problem}')
    return 1 if report.failed else 0


def check(database):
    report = Report()
    _program(report)
    _disk(report, database.parent)
    _records(report, database)
    _backups(report, database)
    _server(report)
    _errors(report, database.parent)
    return report


def _program(report):
    version = sys.version_info
    report.add('OK' if version >= (3, 11) else 'FAIL', f'Python {version.major}.{version.minor}.{version.micro}')
    report.add('OK', f'Program folder {ROOT}')
    newest = max(MIGRATIONS_DIR.glob('*.sql'), key=lambda file: file.name).stem.partition('.')[0]
    report.add('OK', f'Version of the records this program uses: {newest}')
    try:
        import openpyxl
        report.add('OK', f'Excel import support (openpyxl {openpyxl.__version__})')
    except ImportError:
        report.add('WARN', 'Excel import support is missing: run SETUP.bat again with internet. Everything else works.')


def _disk(report, folder):
    while not folder.exists():
        folder = folder.parent
    free = shutil.disk_usage(folder).free // (1024 * 1024)
    report.add('OK' if free >= NEEDED_FREE_MB else 'FAIL', f'Free disk space: {free:,} MB')


def _records(report, database):
    if not database.exists():
        report.add('WARN', 'No records yet on this computer. Start the server once, or use LOAD RECORDS.bat.')
        return
    try:
        connection = sqlite3.connect(f'file:{database.as_posix()}?mode=ro', uri=True, timeout=10)
        try:
            sound = connection.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            report.add('OK' if sound else 'FAIL', 'The records file is sound' if sound else
                       'The records file is DAMAGED. Do not type anything more; use RESTORE BACKUP.bat or call the developer.')
            versions = {row[0] for row in connection.execute('SELECT version FROM schema_migrations')}
            known = {file.stem.partition('.')[0] for file in MIGRATIONS_DIR.glob('*.sql')}
            if versions - known:
                report.add('FAIL', f'The records are newer than this program ({max(versions)}). Run UPDATE.bat.')
            elif known - versions:
                report.add('OK', f'The records are upgraded at the next start ({len(known - versions)} steps waiting)')
            for name, count in connection.execute('SELECT p.name, COUNT(a.id) FROM phases p LEFT JOIN accounts a ON a.phase_id = p.id '
                                                  'GROUP BY p.name ORDER BY p.name'):
                report.add('OK', f'{name}: {count:,} homeowners')
            for period, count in connection.execute('SELECT period, COUNT(*) FROM readings GROUP BY period ORDER BY period DESC LIMIT 3'):
                report.add('OK', f'Readings of {period}: {count:,}')
            people = connection.execute("SELECT role, COUNT(*) FROM users WHERE active = 1 AND username <> 'import-office' GROUP BY role ORDER BY role").fetchall()
            report.add('OK' if people else 'WARN', 'People who can sign in: ' + (', '.join(f'{count} {role}' for role, count in people) or 'none yet'))
        finally:
            connection.close()
    except sqlite3.DatabaseError as problem:
        report.add('FAIL', f'The records file could not be read ({problem}). Use RESTORE BACKUP.bat or call the developer.')


def _backups(report, database):
    from bms import copies
    backups = copies.backup_files(database.parent)
    if not backups:
        report.add('WARN' if not database.exists() else 'FAIL', 'No backup yet. Start the server once (it backs up first).')
        return
    age = (time.time() - (database.parent / copies.BACKUPS / backups[0][0]).stat().st_mtime) / 86400
    report.add('OK' if age <= BACKUP_MAX_AGE_DAYS else 'WARN', f'Backups kept: {len(backups)}, the newest is {age:.1f} days old')
    second = copies.second_folder(database.parent)
    if second is None:
        report.add('WARN', 'No second backup folder (a USB drive, for example) is set in app\\data\\backup-copy-folder.txt')
    else:
        report.add('OK' if second.is_dir() else 'WARN', f'Second backup folder {second}' + ('' if second.is_dir() else ' is not connected now'))


def _server(report):
    port = int(os.environ.get('BMS_PORT', '8765'))
    with socket.socket() as probe:
        probe.settimeout(2)
        running = probe.connect_ex(('127.0.0.1', port)) == 0
    report.add('OK' if running else 'WARN', f'The billing server is running (port {port})' if running else
               'The billing server is not running. Double-click START.bat.')


def _errors(report, folder):
    from bms.http import ERROR_LOG
    try:
        lines = (folder / ERROR_LOG).read_text(encoding='utf-8', errors='replace').splitlines()
    except FileNotFoundError:
        report.add('OK', 'No errors have been recorded')
        return
    report.add('WARN', f'{len(lines)} recorded errors; the newest:')
    report.lines += [f'          {line}' for line in lines[-ERRORS_SHOWN:]]


def try_upgrade(database):
    """Open a copy of the records with this version of the program: proves an update can read them before START does."""
    import bms
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / 'trial.sqlite3'
        if database.exists():
            reader = sqlite3.connect(f'file:{database.as_posix()}?mode=ro', uri=True)
            writer = sqlite3.connect(copy)
            try:
                reader.backup(writer)
            finally:
                writer.close()
                reader.close()
        try:
            bms.bootstrap({'BMS_DB': str(copy)})
            from bms import db, routes  # noqa: F401 - importing the routes proves every screen's code loads
            with db.connect() as c:
                homeowners = c.scalar('SELECT COUNT(*) FROM accounts')
        except (Exception, SystemExit) as problem:  # noqa: BLE001 - whatever goes wrong, the update must be taken back
            print(f'  The new version cannot open the records ({type(problem).__name__}).')
            return 1
        print(f'  The new version opens the records: {homeowners:,} homeowners.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
