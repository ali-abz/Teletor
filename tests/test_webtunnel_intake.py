from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from utils.bridge_db import BridgeDatabase
from utils.bridge_health import Result, run_due_checks, webtunnel_tcp_check
from utils.extract_bridges import parse_bridge
from utils.web_sources import bridge_lines, collect_obfs4
from webtunnel_intake import collect, show_results


FINGERPRINT = 'a' * 40
LINE = f'webtunnel 10.0.0.2:443 {FINGERPRINT} url=https://example.com/bridge ver=0.0.2'
SAME = f'Bridge webtunnel [2001:db8::1]:443 {FINGERPRINT.upper()} ver=0.0.2 url=https://EXAMPLE.COM:443/bridge'
CHANGED = LINE.replace('/bridge', '/replacement')
CERT = 'A' * 70
OBFS4 = f'obfs4 192.0.2.1:443 {FINGERPRINT} cert={CERT} iat-mode=0'


class WebTunnelTest(TestCase):
    def test_extracts_rendered_lines_and_rejects_unsafe_options(self):
        html = f'<script>{LINE}</script><code>{SAME}</code><br/><pre>{CHANGED}</pre>'
        lines = list(bridge_lines(html, 'webtunnel'))
        self.assertEqual(len(lines), 2)
        self.assertEqual(parse_bridge(lines[0], 'webtunnel').webtunnel_url, 'https://example.com/bridge')
        for invalid in (LINE + ' addr=127.0.0.1:443', LINE + ' url=https://example.net/another',
                        LINE.replace('https://', 'http://'), LINE.replace('example.com', 'user@example.com')):
            self.assertIsNone(parse_bridge(invalid, 'webtunnel'))
        self.assertIsNone(parse_bridge(LINE, 'vanilla'))

    def test_repeated_and_cross_source_lines_share_inventory_and_health_history(self):
        with TemporaryDirectory() as directory:
            database = BridgeDatabase(Path(directory) / 'bridges.sqlite3')
            database.ingest_email_batch('vanilla', [('legacy', '8.8.8.8:443')])
            with patch('utils.web_sources.fetch_page', side_effect=[f'<code>{LINE}</code>', f'<code>{SAME}</code>']):
                sources = collect(database)
            self.assertEqual(sources, [([2], 1), ([2], 0)])
            self.assertEqual(database.ingest_web('webtunnel', 'tor-web', [LINE, SAME]), ([2], 0))
            self.assertEqual(database.ingest_web('webtunnel', 'emerald-onion', [CHANGED]), ([3], 1))
            with (patch('utils.bridge_health.webtunnel_tcp_check', return_value=(Result('ok', 25), '8.8.8.8:443')),
                  patch('utils.bridge_health.tor_check', return_value=Result('ok', 1000, bootstrap_percent=100)) as tor):
                self.assertEqual(run_due_checks(database, directory, 5, transport='webtunnel'), 2)
                self.assertEqual(run_due_checks(database, directory, 5, transport='webtunnel'), 0)
            self.assertEqual(tor.call_args.kwargs['webtunnel_endpoint'], '8.8.8.8:443')
            report = show_results(database, sources)
            self.assertEqual(report.count('Connected to Tor · 100% in 1.0 s'), 1)
            for value in ('/bridge', 'Tor Project', 'Emerald Onion', 'tor-web', 'emerald-onion'):
                self.assertNotIn(value, report)
            with database.connect() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM publications').fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT count(*) FROM bridge_checks').fetchone()[0], 4)
                self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_source_error_does_not_prevent_collecting_from_the_other(self):
        with TemporaryDirectory() as directory:
            database = BridgeDatabase(Path(directory) / 'bridges.sqlite3')
            rejected = HTTPError('https://example.com/', 429, 'Rate limited', {}, None)
            with patch('utils.web_sources.fetch_page', side_effect=[rejected, f'<code>{LINE}</code>']):
                sources = collect(database)
            self.assertEqual(sources, [([], 0), ([1], 1)])
            self.assertIn('Collection attempts without usable bridges: 1', show_results(database, sources))

    def test_uses_url_host_and_rejects_private_dns_answers(self):
        bridge = parse_bridge(LINE, 'webtunnel')
        with (patch('utils.bridge_health.socket.getaddrinfo',
                    return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))]) as resolve,
              patch('utils.bridge_health.socket.create_connection') as connect):
            result, endpoint = webtunnel_tcp_check(bridge)
        resolve.assert_called_once_with('example.com', 443, type=socket.SOCK_STREAM)
        connect.assert_not_called()
        self.assertEqual(result.status, 'skipped')
        self.assertIsNone(endpoint)


class Obfs4WebTest(TestCase):
    def test_interval_persists_and_repeat_bridges_do_not_queue(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'bridges.sqlite3'
            database = BridgeDatabase(path)
            with (patch('utils.bridge_db.utc_now', return_value='2026-12-14T01:00:00+00:00') as now,
                  patch('utils.web_sources.fetch_page', return_value=f'<pre>{OBFS4}\n{LINE}</pre>') as fetch):
                self.assertIsNone(collect_obfs4(database, 0))
                self.assertEqual(collect_obfs4(database, 24), 1)
                now.return_value = '2026-12-15T00:59:59+00:00'
                self.assertIsNone(collect_obfs4(BridgeDatabase(path), 24))
                fetch.assert_called_once()
                now.return_value = '2026-12-15T01:00:00+00:00'
                self.assertEqual(collect_obfs4(database, 24), 0)
                fetch.assert_called_with('https://bridges.torproject.org/bridges?transport=obfs4')
            with database.connect() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM bridges').fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT count(*) FROM bridge_check_schedules').fetchone()[0], 1)
                self.assertEqual(db.execute('SELECT count(*) FROM publications').fetchone()[0], 0)

    def test_failed_fetch_respects_interval(self):
        with TemporaryDirectory() as directory:
            database = BridgeDatabase(Path(directory) / 'bridges.sqlite3')
            with patch('utils.web_sources.fetch_page', side_effect=TimeoutError) as fetch:
                self.assertEqual(collect_obfs4(database, 24), 0)
                self.assertIsNone(collect_obfs4(database, 24))
            fetch.assert_called_once()
