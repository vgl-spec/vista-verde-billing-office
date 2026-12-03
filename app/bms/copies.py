"""The files the office server keeps of itself on the main computer: database backups and Excel copies.

Next to the database (app/data on the office server):
  backups/bms-20261130-170000.sqlite3                           the whole system, to restore from (30 days kept)
  Excel copies/2026-11 November/Phase 1A SOA November 2026.xlsx  every phase in the office's own Excel layout

Both are made by themselves once a day while the server runs (the Excel copies of the billing month are rewritten, so a
finished month stays as it was on its last day), and whenever someone presses the button in Admin > Backup. A second
copy goes to the folder named in backup-copy-folder.txt (a USB drive, the HOA's own drive) when there is one.
Resident data: these files stay on the office's computers and drives.
"""
import codecs
import os
import re
import shutil
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import alerts, billing, db, officebook, statements

BACKUPS, EXCEL = 'backups', 'Excel copies'
SECOND_FOLDER_FILE = 'backup-copy-folder.txt'
LAST_SAVED_FILE = 'last-saved.txt'
KEEP_BACKUPS = 30           # days
STAMP = re.compile(r'\d{8}-\d{6}')
DAILY_HOUR = 17             # from 5 PM office time, after the day's work
FIRST_CHECK_SECONDS, CHECK_EVERY_SECONDS = 60, 600
ALERT_KEY = 'daily'

_saving = threading.Lock()  # the button and the daily run must not write the same file at once


# --- database backups ---------------------------------------------------------------------------------

def backup(database: Path, keep: int = KEEP_BACKUPS):
    """A sound copy of the database even while people save (SQLite's online backup). Returns its path, None without one."""
    if not database.exists():
        return None
    folder = database.parent / BACKUPS
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f'{database.stem}-{datetime.now():%Y%m%d-%H%M%S}.sqlite3'
    unfinished = target.with_suffix('.part')
    source = sqlite3.connect(f'file:{database.as_posix()}?mode=ro', uri=True)
    copy = sqlite3.connect(unfinished)
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    os.replace(unfinished, target)  # a power cut never leaves half a backup under a backup's name
    _prune(folder, database.stem, keep)
    return target


def second_copy(file: Path, folder: Path, database_stem: str, keep: int = KEEP_BACKUPS):
    """The same backup in another folder (USB drive, the HOA's own drive)."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / file.name
    unfinished = target.with_suffix('.part')
    shutil.copyfile(file, unfinished)
    os.replace(unfinished, target)  # a drive pulled out half-way never leaves half a backup under a backup's name
    _prune(folder, database_stem, keep)
    return target


def second_folder(data_folder: Path):
    """The folder the office wrote into backup-copy-folder.txt, or None."""
    try:
        typed = (data_folder / SECOND_FOLDER_FILE).read_bytes()
    except OSError:
        return None
    lines = _notepad_text(typed).splitlines()
    return Path(lines[0].strip()) if lines and lines[0].strip() else None


def _notepad_text(data):
    """Notepad saves as UTF-8, UTF-16 or the Windows code page, depending on its version and what was picked."""
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode('utf-16', 'replace')
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return data.decode('cp1252', 'replace')


def _prune(folder, stem, keep):
    """Only this server's own dated copies are ever removed (bms-YYYYMMDD-HHMMSS), never another file in the folder.
    The last copy of every day among the newest `keep` days stays, so many restarts in one day cannot push out the month."""
    by_day = {}
    for path in sorted(folder.glob(f'{stem}-*.sqlite3')):
        stamp = path.stem[len(stem) + 1:]
        if STAMP.fullmatch(stamp):
            by_day.setdefault(stamp[:8], []).append(path)
    if keep <= 0:
        return
    days = sorted(by_day)
    for day in days[:-keep]:
        for old in by_day[day]:
            old.unlink()
    for day in days[-keep:-1]:  # today's copies all stay until tomorrow
        for earlier in by_day[day][:-1]:
            earlier.unlink()


# --- Excel copies ---------------------------------------------------------------------------------------

def save_excel(data_folder: Path):
    """Write every phase's workbook of the billing month, in the second folder too. Returns (file names saved, names that
    could not be written somewhere)."""
    with _saving:
        with db.connect() as c:
            period = billing.current_period(c)
            books = [(officebook.file_name(phase['code'], period), officebook.build(c, phase, period))
                     for phase in c.all('SELECT id, code, name FROM phases WHERE dues_only = 0 ORDER BY code')]  # 2A: no water workbook
        saved, blocked = [], []
        for folder in filter(None, (data_folder, second_folder(data_folder))):
            month = folder / EXCEL / f'{period} {statements.month_label(period).split()[0]}'
            try:
                month.mkdir(parents=True, exist_ok=True)
            except OSError:  # the USB drive is not plugged in
                blocked.append(str(month))
                continue
            for name, data in books:
                if data is None:
                    continue
                try:
                    _write(month / name, data)
                    saved.append(name)
                except OSError:  # open in Excel, a full drive or a drive pulled out: the next run writes it
                    blocked.append(name)
        marker = data_folder / EXCEL / LAST_SAVED_FILE
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(db.now(), encoding='utf-8')
        return sorted(set(saved)), sorted(set(blocked))


def _write(path, data):
    unfinished = path.with_suffix('.part')
    try:
        unfinished.write_bytes(data)
        os.replace(unfinished, path)
    except OSError:
        unfinished.unlink(missing_ok=True)
        raise


def last_saved(data_folder: Path):
    """UTC timestamp of the newest Excel copies, '' when there are none."""
    try:
        saved_at = (data_folder / EXCEL / LAST_SAVED_FILE).read_text(encoding='utf-8').strip()
        db.office_time(saved_at)
    except (OSError, ValueError):  # missing or damaged: new copies are made and the file is written again
        return ''
    return saved_at


def excel_files(data_folder: Path):
    """Saved workbooks, newest month first: [(month folder, file name, bytes, UTC timestamp)]."""
    root = data_folder / EXCEL
    found = [(path.parent.name, path.name, *_facts(path)) for path in root.glob('*/*.xlsx')]
    return sorted(sorted(found, key=lambda file: file[1]), key=lambda file: file[0], reverse=True)


def backup_files(data_folder: Path):
    """Database copies, newest first: [(file name, bytes, UTC timestamp)]."""
    found = [(path.name, *_facts(path)) for path in (data_folder / BACKUPS).glob('*.sqlite3')]
    return sorted(found, key=lambda file: file[2], reverse=True)


def find_excel(data_folder: Path, month: str, name: str):
    """Path of one saved workbook, matched against the real listing so a typed address can never leave the folder."""
    if any((month, name) == file[:2] for file in excel_files(data_folder)):
        return data_folder / EXCEL / month / name
    return None


def _facts(path):
    facts = path.stat()
    return facts.st_size, datetime.fromtimestamp(facts.st_mtime, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


# --- the daily run ------------------------------------------------------------------------------------------

class Worker(threading.Thread):
    """Checks every ten minutes whether today's copies are due. Runs only on the office server (never online)."""

    def __init__(self, config):
        super().__init__(name='bms-copies', daemon=True)
        self.database = config.db_path
        self.stop_event = threading.Event()

    def run(self):
        delay = FIRST_CHECK_SECONDS
        while not self.stop_event.wait(delay):
            self.tick()
            delay = CHECK_EVERY_SECONDS

    def tick(self):
        """One check. Never raises (the thread must survive); a failure becomes an alert on every screen."""
        try:
            if not is_due(last_saved(self.database.parent)):
                return False
            # When only the Excel copies fail, trying again every ten minutes must not pile up full backups until the
            # disk is full: the backup this run already made is enough.
            newest = next((saved_at for _, _, saved_at in backup_files(self.database.parent)), '')
            if is_due(newest):
                run_daily(self.database)
            else:
                save_excel(self.database.parent)
        except Exception as error:  # noqa: BLE001 - logged by type only: messages may hold resident data
            print(f'ERROR daily copies {type(error).__name__}', file=sys.stderr, flush=True)
            with db.transaction() as c:
                alerts.raise_alert(c, 'copy_failed', ALERT_KEY, 'The daily backup on the main computer could not be saved. '
                                   'Check its free disk space, then press "Save copies now".', '/admin/backup', 'urgent')
            return False
        with db.transaction() as c:
            alerts.resolve_alert(c, 'copy_failed', ALERT_KEY, None)
        return True


def is_due(saved_at, now=None):
    """The last 5 PM has no copies yet. A server that was off at 5 PM catches up as soon as it runs again."""
    now = now or db.office_time(db.now())
    saved = db.office_time(saved_at) if saved_at else None
    last_mark = now.replace(hour=DAILY_HOUR, minute=0, second=0, microsecond=0)
    if now < last_mark:
        last_mark -= timedelta(days=1)
    return saved is None or saved < last_mark


def run_daily(database: Path):
    made = backup(database)
    folder = second_folder(database.parent)
    if made and folder:
        try:
            second_copy(made, folder, database.stem)
        except OSError as problem:  # a drive that is not plugged in must not stop the copies on this computer
            print(f'ERROR the second backup copy could not be saved ({type(problem).__name__})', file=sys.stderr, flush=True)
    return save_excel(database.parent)


_worker = None


def start_worker(config):
    global _worker
    if _worker is None and config.mode == 'lan' and not config.uses_postgres:
        _worker = Worker(config)
        _worker.start()
    return _worker
