"""Run bridge probes or publish a daily aggregate health report."""
import argparse
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH
from utils import bridge_health, health_store


def compose_report(database, now):
    rows, counts = health_store.report_snapshot(database, now)
    sections = [f'Teletor bridge health · {now:%d %b %Y}', 'Last 24 hours · one network vantage point']
    for transport in ('obfs4', 'vanilla'):
        results = Counter((row['method'], row['result']) for row in rows if row['transport'] == transport)
        tcp_attempts = sum(results['tcp', status] for status in ('ok', 'failed', 'timeout'))
        tor_attempts = sum(results['tor', status] for status in ('ok', 'failed', 'timeout'))
        if not tcp_attempts:
            sections.append(f'{transport}: no TCP checks recorded')
            continue
        reachable = results['tcp', 'ok']
        bootstrapped = results['tor', 'ok']
        line = f'{transport}: TCP reachable {reachable}/{tcp_attempts}'
        if tor_attempts:
            line += f' · Tor connected {bootstrapped}/{tor_attempts} tested'
        else:
            line += ' · no Tor bootstrap results'
        sections.append(line)
    successful_times = [row['duration_ms'] for row in rows if row['method'] == 'tor' and row['result'] == 'ok']
    if successful_times:
        sections.append(f'Median successful Tor bootstrap: {median(successful_times) / 1000:.1f} s')
    sections.extend((
        f'New bridge configurations: {counts[0]} · Bridge batches posted: {counts[1]}',
        'TCP reachability means the port accepted a connection. Tor results reflect a full bootstrap from our probe; your network may differ.',
        'Bridge feeds · @tor_bridges and @vanilla_bridges',
    ))
    return '\n'.join(sections)


def send_report(database, config, channel, now):
    from pyrogram import Client
    from pyrogram.enums import ChatType
    from pyrogram.errors import RPCError

    if channel.casefold() in {'@tor_bridges', '@vanilla_bridges',
                              str(config.obfs_channel).casefold(), str(config.vanilla_channel).casefold()}:
        raise ValueError('The health report requires a separate debug channel')
    day = now.date().isoformat()
    text = compose_report(database, now)
    with Client(config.bot_session_name, workdir=str(DEFAULT_DB_PATH.parent)) as app:
        chat = app.get_chat(channel)
        if chat.type != ChatType.CHANNEL or not chat.username or f'@{chat.username}'.casefold() != channel.casefold():
            raise ValueError('The report destination must resolve to the requested channel username')
        if not health_store.reserve_report(database, day, channel):
            print(f'Health report for {day} already reserved.')
            return
        try:
            sent = app.send_message(chat.id, text)
            health_store.finish_report(database, day, sent.id)
        except RPCError as exc:
            code = getattr(exc, 'CODE', None)
            reason = getattr(exc, 'ID', None)
            if code in (400, 401, 403, 420, 429) and reason != 'RANDOM_ID_DUPLICATE':
                with database.connect(write=True) as db:
                    db.execute("DELETE FROM bridge_health_reports WHERE report_date=? AND state='sending'", (day,))
            else:
                health_store.finish_report(database, day)
            raise
        except Exception:
            health_store.finish_report(database, day)
            raise
        print(f'Health report sent: https://t.me/{chat.username}/{sent.id}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--check', action='store_true', help='Run due probes without posting.')
    modes.add_argument('--seed-recent', type=int, metavar='COUNT', help='Schedule up to COUNT recent bridges per transport daily.')
    modes.add_argument('--preview', action='store_true', help='Print the report without posting.')
    modes.add_argument('--report', metavar='@DEBUG_CHANNEL', help='Post the report to the named debug channel.')
    parser.add_argument('--db', type=Path)
    parser.add_argument('--tools-dir', type=Path, default=DEFAULT_DB_PATH.parent / '.health-tools')
    parser.add_argument('--limit', type=int, default=3, help='Maximum checks per worker run.')
    args = parser.parse_args()
    if args.limit < 1 or (args.seed_recent is not None and args.seed_recent < 1):
        parser.error('limits must be positive')
    if args.report and not args.report.startswith('@'):
        parser.error('report destination must be a channel username starting with @')

    config = None
    if args.db is None or args.report:
        from utils import config
    database = BridgeDatabase(args.db or getattr(config, 'bridge_db_path', DEFAULT_DB_PATH))
    if args.check:
        bridge_health.run_due_checks(database, args.tools_dir, args.limit)
    elif args.seed_recent is not None:
        health_store.seed_recent(database, args.seed_recent)
    elif args.preview:
        print(compose_report(database, datetime.now(timezone.utc)))
    else:
        send_report(database, config, args.report, datetime.now(timezone.utc))


if __name__ == '__main__':
    main()
