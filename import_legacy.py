"""Import a legacy Teletor bridge archive or selected bridge directories."""
import argparse
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH


TRANSPORTS = ('obfs4', 'vanilla')
STATES = ('queued', 'sent', 'review')


def archive_files(directories, archive_timezone):
    for (transport, state), directory in directories.items():
        for path in sorted(directory.iterdir()):
            if not path.is_file() or path.is_symlink():
                continue
            try:
                local_time = datetime.strptime(path.name, '%Y-%m-%d-%H-%M-%S')
            except ValueError:
                continue
            if local_time.strftime('%Y-%m-%d-%H-%M-%S') != path.name:
                continue
            timestamp = local_time.replace(tzinfo=archive_timezone).astimezone(timezone.utc)
            source_kind = 'legacy-review' if state == 'review' else 'legacy'
            source_key = f'{source_kind}:{transport}:{path.name}'
            yield (transport, state, source_key, timestamp.isoformat(timespec='seconds'),
                   path.read_text(encoding='utf-8', errors='replace'))


def print_summary(database):
    with database.connect() as db:
        for row in db.execute('SELECT transport, count(*) FROM bridges GROUP BY transport'):
            print(f'{row[0]} bridges: {row[1]}')
        for row in db.execute('SELECT channel, state, count(*) FROM publications GROUP BY channel, state'):
            print(f'{row[0]} {row[1]} publications: {row[2]}')
        batches, rejected = db.execute(
            """SELECT count(*), coalesce(sum(rejected_count), 0) FROM ingest_batches
               WHERE source_key LIKE 'legacy:%' OR source_key LIKE 'legacy-review:%'"""
        ).fetchone()
        print(f'Legacy batches: {batches}. Rejected nonblank lines: {rejected}.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument('--root', type=Path, help='Legacy parent containing obfs4/ and vanilla/.')
    parser.add_argument('--archive-timezone', required=True, help='Timezone used by legacy filenames.')
    for transport in TRANSPORTS:
        for state in STATES:
            parser.add_argument(f'--{transport}-{state}', type=Path)
    args = parser.parse_args()

    try:
        archive_timezone = ZoneInfo(args.archive_timezone)
    except ZoneInfoNotFoundError:
        parser.error(f'unknown timezone: {args.archive_timezone}')

    directories = {}
    for transport in TRANSPORTS:
        base = args.root / transport if args.root else None
        for state, subdirectory in (('sent', 'read'), ('queued', ''), ('review', 'rejected')):
            explicit = getattr(args, f'{transport}_{state}')
            if explicit is not None and not explicit.is_dir():
                parser.error(f'not a directory: {explicit}')
            directory = explicit if explicit is not None else (base / subdirectory if base else None)
            if directory is not None and directory.is_dir():
                directories[transport, state] = directory

    files = archive_files(directories, archive_timezone)
    first = next(files, None)
    if first is None:
        parser.error('no timestamp-named bridge files found in the selected directories')
    database = BridgeDatabase(args.db)
    database.import_archive(chain((first,), files))
    print_summary(database)


if __name__ == '__main__':
    main()
