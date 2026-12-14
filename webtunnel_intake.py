"""Collect WebTunnel bridges, verify due bridges, and optionally post a debug summary."""
import argparse
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, build_opener

from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH
from utils.bridge_health import run_due_checks
from utils.extract_bridges import parse_bridge
from utils.telegram_api import telegram


SOURCES = (
    ('tor-web', 'Tor Project web distributor', 'https://bridges.torproject.org/bridges?transport=webtunnel'),
    ('emerald-onion', 'Emerald Onion', 'https://emeraldonion.org/bridges/'),
)
DEBUG_CHANNEL = '@teletor_debug_channel'
MAX_PAGE_BYTES = 1_000_000
MAX_REPORT_BRIDGES = 12


class SourcePage(HTMLParser):
    blocks = {'br', 'code', 'dd', 'div', 'li', 'p', 'pre', 'script', 'style', 'td'}

    def __init__(self):
        super().__init__()
        self.text = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in self.blocks:
            self.text.append('\n')
        if tag in ('script', 'style'):
            self.hidden = True

    def handle_endtag(self, tag):
        if tag in self.blocks:
            self.text.append('\n')
        if tag in ('script', 'style'):
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.text.append(data)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def bridge_lines(html):
    page = SourcePage()
    page.feed(html)
    page.close()
    for line in ''.join(page.text).splitlines():
        bridge = parse_bridge(line, 'webtunnel')
        if bridge is not None:
            yield bridge.line


def fetch_page(url):
    with build_opener(NoRedirects()).open(url, timeout=20) as response:
        body = response.read(MAX_PAGE_BYTES + 1)
    if len(body) > MAX_PAGE_BYTES:
        raise ValueError('Response too large')
    return body.decode('utf-8', errors='replace')


def collect(database):
    collected = []
    for key, name, url in SOURCES:
        ids = []
        new_count = 0
        error = None
        try:
            lines = list(bridge_lines(fetch_page(url)))
        except HTTPError as exc:
            error = f'HTTP {exc.code}'
        except URLError as exc:
            error = 'Page request timed out' if isinstance(exc.reason, TimeoutError) else 'Could not reach the page'
        except TimeoutError:
            error = 'Page request timed out'
        except (OSError, ValueError):
            error = 'Could not read the page'
        else:
            if lines:
                ids, new_count = database.ingest_webtunnel(key, lines)
            else:
                error = 'No valid bridge lines on the page'
        collected.append((name, ids, new_count, error))
    return collected


def show_results(database, sources):
    sections = ['🌉 <b>WebTunnel intake and Tor checks</b>']
    with database.connect() as db:
        for name, ids, new_count, error in sources:
            sections.append(f'<b>{name}</b>')
            if error:
                sections.append(f'{error}.')
                continue
            sections.append(f'{new_count} new · {len(ids) - new_count} already stored')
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
    return int(any(error for _, _, _, error in sources))


if __name__ == '__main__':
    raise SystemExit(main())
