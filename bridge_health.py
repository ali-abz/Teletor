"""Run bridge probes or publish a daily aggregate health report."""
import argparse
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH
from utils import bridge_health, health_store


def compose_report(database, now, *, html=False):
    rows, counts = health_store.report_snapshot(database, now)

    def bold(text):
        return f'<b>{text}</b>' if html else text

    title = bold('Teletor Bridge Health')
    date = f'{now.day} {now:%B %Y} · Last 24 hours'
    sections = [f'🌉 {title}\n{date}']
    for transport, name in (('obfs4', 'obfs4'), ('vanilla', 'Vanilla')):
        checks = [row for row in rows if row['transport'] == transport]
        sections.append('\n'.join([bold(name), *_transport_summary(checks)]))

    new_lines, batches = counts
    new_label = 'bridge line' if new_lines == 1 else 'bridge lines'
    batch_label = 'batch' if batches == 1 else 'batches'
    feeds = (
        '<a href="https://t.me/tor_bridges">obfs4</a> · '
        '<a href="https://t.me/vanilla_bridges">Vanilla</a>'
        if html else '@tor_bridges · @vanilla_bridges'
    )
    sections.extend((
        f'📊 {bold("Feed activity")}\n{new_lines} new {new_label} collected · {batches} {batch_label} posted',
        'We try connecting to Tor after a bridge’s port answers. These tests run from one server. '
        'A bridge may behave differently on your network.',
        f'📬 {bold("Get bridges")}\n{feeds}',
    ))
    return '\n\n'.join(sections)


def _transport_summary(checks):
    results = Counter((row['method'], row['result']) for row in checks)
    tcp_attempts = sum(results['tcp', status] for status in ('ok', 'failed', 'timeout'))
    if not tcp_attempts:
        return ['No port checks completed.' if checks else 'No bridges checked.']

    tor_attempts = sum(results['tor', status] for status in ('ok', 'failed', 'timeout'))
    reachable = results['tcp', 'ok']
    connected = results['tor', 'ok']
    port_summary = f'🔌 {reachable} of {tcp_attempts} answered the port check (TCP)'
    if not reachable:
        return [port_summary, 'No reachable bridges to try with Tor.']

    lines = [port_summary]
    if tor_attempts:
        lines.insert(0, f'🔗 {connected} of {tor_attempts} connected to Tor')
    pending = reachable - tor_attempts
    if pending:
        noun = 'bridge' if pending == 1 else 'bridges'
        lines.append(f'⏳ Tor results pending for {pending} reachable {noun}')
    durations = [row['duration_ms'] for row in checks if row['method'] == 'tor' and row['result'] == 'ok']
    if len(durations) == 1:
        lines.append(f'⏱ Successful Tor setup took {durations[0] / 1000:.1f} seconds')
    elif durations:
        lines.append(f'⏱ Typical successful Tor setup took {median(durations) / 1000:.1f} seconds')
    return lines


def send_report(database, config, channel, now):
    from pyrogram import Client
    from pyrogram.enums import ChatType, ParseMode
    from pyrogram.errors import RPCError

    if channel.casefold() in {'@tor_bridges', '@vanilla_bridges',
                              str(config.obfs_channel).casefold(), str(config.vanilla_channel).casefold()}:
        raise ValueError('The health report requires a separate debug channel')
    day = now.date().isoformat()
    text = compose_report(database, now, html=True)
    with Client(config.bot_session_name, workdir=str(DEFAULT_DB_PATH.parent)) as app:
        chat = app.get_chat(channel)
        if chat.type != ChatType.CHANNEL or not chat.username or f'@{chat.username}'.casefold() != channel.casefold():
            raise ValueError('The report destination must resolve to the requested channel username')
        if not health_store.reserve_report(database, day, channel):
            print(f'Health report for {day} already reserved.')
            return
        try:
            sent = app.send_message(chat.id, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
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
