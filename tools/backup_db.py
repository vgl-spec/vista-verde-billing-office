"""Make a consistent copy of the office database while it may be in use, and keep the newest N days of copies.

    python tools/backup_db.py [database path] [--keep 30]

Uses SQLite's online backup API, so a copy taken while people are saving is still a valid database
(copying the file by hand could catch it half-written). Copies go to app/data/backups/ next to the
database and are named <database>-YYYYMMDD-HHMMSS.sqlite3. Resident data: keep them on this computer
or a locked USB drive; never email them.
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'app'))
DEFAULT_DB = ROOT / 'app' / 'data' / 'bms.sqlite3'

from bms import copies  # noqa: E402 - needs the path set above


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('database', nargs='?', default=str(DEFAULT_DB))
    parser.add_argument('--keep', type=int, default=30, help='how many days of copies of this database to keep (default 30)')
    parser.add_argument('--copy-to', default='', help='also keep a copy in this folder (for example a Google Drive folder)')
    args = parser.parse_args(argv)
    database = Path(args.database)
    made = copies.backup(database, args.keep)
    if made is None:
        print(f'No database yet at {database}; nothing to back up.')
        return
    print(f'Backup saved: {made}')
    if args.copy_to.strip():
        try:
            print(f"Second copy saved: {copies.second_copy(made, Path(args.copy_to.strip()), database.stem, args.keep)}")
        except OSError as error:  # a missing USB drive or folder must never stop the office from starting the server
            print(f'Could not save the second copy in {args.copy_to}: {error}')


if __name__ == '__main__':
    main(sys.argv[1:])
