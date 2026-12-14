"""Collect WebTunnel bridges, verify due bridges, and optionally post a debug summary."""
import argparse
from pathlib import Path

from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH
from utils.bridge_health import run_due_checks
from utils.telegram_api import telegram
from utils.web_sources import TOR_DISTRIBUTOR, fetch_bridges


SOURCES = (
    ('tor-web', f'{TOR_DISTRIBUTOR}?transport=webtunnel'),
    ('emerald-onion', 'https://emeraldonion.org/bridges/'),
)
DEBUG_CHANNEL = '@teletor_debug_channel'
MAX_REPORT_BRIDGES = 12


def collect(database):
    collected = []
    for key, url in SOURCES:
        lines = fetch_bridges(url, 'webtunnel')
        if lines:
            collected.append(database.ingest_web('webtunnel', key, lines))
        else:
            collected.append(([], 0))
    return collected


def show_results(database, sources):
    ids = list(dict.fromkeys(bridge_id for source_ids, _ in sources for bridge_id in source_ids))
    new_count = sum(count for _, count in sources)
    unavailable = sum(not source_ids for source_ids, _ in sources)
    sections = [
        '🌉 <b>WebTunnel intake and Tor checks</b>',
        f'{new_count} new · {len(ids) - new_count} already stored',
    ]
    if unavailable:
        sections.append(f'Collection attempts without usable bridges: {unavailable}.')
    with database.connect() as db:
        for position, bridge_id in enumerate(ids[:MAX_REPORT_BRIDGES], 1):
            checks = db.execute(
                """SELECT method, result, duration_ms, bootstrap_percent FROM bridge_checks
                   WHERE bridge_id=? AND run_id=(
                       SELECT run_id FROM bridge_checks WHERE bridge_id=? AND method='tcp'
                       ORDER BY checked_at DESC, id DESC LIMIT 1
                   )""",
                (bridge_id, bridge_id),
            )
            results = {row['method']: row for row in checks}
            tcp = results.get('tcp')
            tor = results.get('tor')
            if tor and tor['result'] == 'ok' and tor['bootstrap_percent'] == 100:
                detail = f"✅ Connected to Tor · 100% in {tor['duration_ms'] / 1000:.1f} s"
            elif tor:
                progress = f" at {tor['bootstrap_percent']}%" if tor['bootstrap_percent'] is not None else ''
                detail = f"⚠️ Tor {tor['result']}{progress}"
            elif tcp:
                detail = f"⚠️ TCP {tcp['result']} · no completed Tor check"
            else:
                detail = '⏳ Awaiting a check'
            sections.append(f'{position}. {detail}')
    if len(ids) > MAX_REPORT_BRIDGES:
        sections.append(f'{len(ids) - MAX_REPORT_BRIDGES} more stored in SQLite.')
    sections.append('Checks ran from the Teletor server. Results can vary by network.')
    return '\n'.join(sections)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True, help='SQLite database to update.')
    parser.add_argument('--tools-dir', type=Path, default=DEFAULT_DB_PATH.parent / '.health-tools')
    parser.add_argument('--limit', type=int, default=8, help='Maximum due WebTunnel checks to run.')
    parser.add_argument('--debug', action='store_true', help=f'Post results to {DEBUG_CHANNEL}.')
    args = parser.parse_args()
    if args.limit < 1:
        parser.error('--limit must be positive')

    database = BridgeDatabase(args.db)
    sources = collect(database)
    run_due_checks(database, args.tools_dir, args.limit, transport='webtunnel')
    report = show_results(database, sources)
    if args.debug:
        from utils import config

        message = telegram(config.bot_token, 'sendMessage', {
            'chat_id': DEBUG_CHANNEL, 'text': report, 'parse_mode': 'HTML', 'disable_notification': True,
        })
        print(f"Debug report sent: https://t.me/{DEBUG_CHANNEL[1:]}/{message['message_id']}", flush=True)
    else:
        print(report)
    return int(any(not ids for ids, _ in sources))


if __name__ == '__main__':
    raise SystemExit(main())
