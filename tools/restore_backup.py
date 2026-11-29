"""Put this office server back to one of its backups, safely. Started by RESTORE BACKUP.bat on the main computer.

    python tools/restore_backup.py            (lists the backups and asks)
    python tools/restore_backup.py <backup file> --reason "..." --yes

Nothing is changed, and the reason is printed, when the billing server is running, or the chosen file is damaged, is
not a billing database, or was made by a newer version of the system. Otherwise the records as they are now are kept
first (app/data/backups/before-restore-...), then the backup takes their place, and the activity log of the restored
records says who restored what and why. Restoring the "before-restore" copy undoes a restore.
"""
import argparse
import os
import socket
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'app'))
DEFAULT_TARGET = ROOT / 'app' / 'data' / 'bms.sqlite3'
MIGRATIONS_DIR = ROOT / 'app' / 'bms' / 'migrations'
LISTED = 20
REASON_MIN = 5
CONFIRM_WORD = 'RESTORE'


class Refused(Exception):
    """A plain-language reason nothing was restored; nothing was changed."""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('backup', type=Path, nargs='?', help='the backup to restore (default: choose from a list)')
    parser.add_argument('--target', type=Path, default=DEFAULT_TARGET, help=argparse.SUPPRESS)
    parser.add_argument('--reason', default='', help='why (kept in the activity log)')
    parser.add_argument('--yes', action='store_true', help='do not ask for confirmation')
    args = parser.parse_args(argv)
    target = args.target.resolve()
    try:
        if server_running():
            raise Refused('the billing server is running. Ask everyone to save their work, close its window, then try again.')
        chosen = (args.backup or _choose(target)).resolve()
        found = inspect(chosen)
        _show(target, chosen, found)
        reason = args.reason.strip() or input('\n  Why is this backup being restored? ').strip()
        if len(reason) < REASON_MIN:
            raise Refused('a reason is needed (a few words), so the activity log can say why.')
        if not args.yes and input(f'  Type {CONFIRM_WORD} to go ahead: ').strip().upper() != CONFIRM_WORD:
            raise Refused('it was not confirmed.')
        kept = restore(chosen, target, reason)
    except Refused as problem:
        print(f'\n  NOT RESTORED: {problem}\n  Nothing was changed.')
        return 1
    print('\n  Restored. Start the server with START.bat.')
    if kept:
        print(f'  The records as they were before are kept in:\n    {kept}')
    return 0


def restore(chosen, target, reason):
    """Keep the present records, copy the backup over them, upgrade and note it. Returns the kept copy's path (or None)."""
    inspect(chosen)
    kept = None
    if target.exists():
        kept = target.parent / 'backups' / f'before-restore-{datetime.now():%Y%m%d-%H%M%S}.sqlite3'
        kept.parent.mkdir(parents=True, exist_ok=True)
        _copy(target, kept)
        for suffix in ('', '-wal', '-shm'):
            Path(f'{target}{suffix}').unlink(missing_ok=True)  # kept above
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        _copy(chosen, target)
        import bms
        from bms import audit, db
        bms.bootstrap({'BMS_DB': str(target)})
        with db.transaction() as c, audit.typed_reason(reason):
            audit.log(c, None, 'backup.restore', 'database', 'backup', None, {'filename': chosen.name, 'kept': kept.name if kept else ''})
    except BaseException:  # a closed window (Ctrl+C) or a refused upgrade (SystemExit) too
        if kept:  # put the records back exactly as they were
            for suffix in ('', '-wal', '-shm'):
                Path(f'{target}{suffix}').unlink(missing_ok=True)
            _copy(kept, target)
        raise
    return kept


def inspect(path):
    """Facts about a backup file; raises Refused for anything that must not become the office's records."""
    if not path.is_file():
        raise Refused(f'there is no file at {path}.')
    try:
        connection = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True)
        try:
            if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise Refused('that backup is damaged. Choose another one.')
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if not {'accounts', 'schema_migrations', 'payments', 'ledger_entries'} <= tables:
                raise Refused('that file is not a backup of this system.')
            versions = {row[0] for row in connection.execute('SELECT version FROM schema_migrations')}
            facts = {
                'homeowners': connection.execute('SELECT COUNT(*) FROM accounts').fetchone()[0],
                'payments': connection.execute('SELECT COUNT(*) FROM payments').fetchone()[0],
                'last payment': connection.execute('SELECT MAX(paid_on) FROM payments').fetchone()[0] or 'none',
            }
        finally:
            connection.close()
    except sqlite3.DatabaseError:
        raise Refused('that file is not a backup of this system (it could not be opened as one).') from None
    known = {file.stem.partition('.')[0] for file in MIGRATIONS_DIR.glob('*.sql')}
    if versions - known:
        raise Refused('that backup was made by a newer version of the system. Run UPDATE.bat first, then try again.')
    return facts


def server_running():
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(('127.0.0.1', int(os.environ.get('BMS_PORT', '8765')))) == 0


def _choose(target):
    backups = sorted((target.parent / 'backups').glob('*.sqlite3'), key=lambda file: file.stat().st_mtime, reverse=True)[:LISTED]
    if backups:
        print('  Backups on this computer, newest first:\n')
        for number, file in enumerate(backups, start=1):
            saved = datetime.fromtimestamp(file.stat().st_mtime)
            clock = f'{saved.hour % 12 or 12}:{saved:%M %p}'
            print(f'   {number:>2}.  {saved:%A, %B} {saved.day}, {saved.year} {clock}   {file.name}')
    answer = input('\n  Type the number (or drag a backup file, for example from the USB drive, into this window): ').strip().strip('"')
    if answer.isdigit():
        if not 1 <= int(answer) <= len(backups):
            raise Refused(f'there is no backup number {answer}.')
        return backups[int(answer) - 1]
    if not answer:
        raise Refused('no backup was chosen.')
    return Path(answer)


def _show(target, chosen, found):
    print(f'\n  Chosen backup:  {chosen}')
    print('    ' + ', '.join(f'{label}: {value}' for label, value in found.items()))
    try:
        print('  Records now:')
        print('    ' + ', '.join(f'{label}: {value}' for label, value in inspect(target).items()))
    except Refused as problem:
        print(f'    {problem}')
    print('\n  Everything saved after that backup was made will be missing until it is entered again.')


def _copy(source, target):
    reader = sqlite3.connect(f'file:{source.as_posix()}?mode=ro', uri=True)
    writer = sqlite3.connect(target)
    try:
        reader.backup(writer)
    finally:
        writer.close()
        reader.close()


if __name__ == '__main__':
    sys.exit(main())
