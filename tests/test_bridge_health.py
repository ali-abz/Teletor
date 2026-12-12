import base64
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bridge_health import compose_report
from utils import health_store
from utils.bridge_db import BridgeDatabase, SCHEMA_PATH
from utils.bridge_health import Result, run_due_checks, tcp_check
from utils.extract_bridges import parse_bridge


CERT = base64.b64encode(bytes(range(52))).decode().rstrip('=')
OBFS4 = f'obfs4 192.0.2.1:443 {"A" * 40} cert={CERT} iat-mode=1'
BAD = OBFS4.replace(CERT, 'A')
SECOND = OBFS4.replace('192.0.2.1:', '192.0.2.2:')


class BridgeHealthTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.database = BridgeDatabase(self.directory / 'bridges.sqlite3')

    def test_strict_certificate_and_scheduling(self):
        self.assertIsNone(parse_bridge(BAD, 'obfs4'))
        wrong_size = base64.b64encode(bytes(51)).decode().rstrip('=')
        self.assertIsNone(parse_bridge(OBFS4.replace(CERT, wrong_size), 'obfs4'))
        self.assertEqual(parse_bridge(OBFS4.replace(CERT, CERT + '=='), 'obfs4').line, OBFS4)
        self.database.ingest_email_batch('obfs4', [('first', f'{BAD}\n{OBFS4}')])
        self.database.ingest_email_batch('obfs4', [('repeat', OBFS4)])
        with self.database.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM bridge_check_schedules').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM bridges').fetchone()[0], 1)

    def test_migration_quarantines_old_invalid_rows(self):
        database_path = self.directory / 'old.sqlite3'
        with sqlite3.connect(database_path) as db:
            db.executescript(SCHEMA_PATH.read_text())
            db.execute(
                """INSERT INTO bridges (transport, address, port, cert, fingerprint, iat_mode, line,
                                        first_seen_at, last_seen_at, eligibility)
                   VALUES ('obfs4', '192.0.2.1', 443, 'A', ?, 1, ?, '', '', 'approved')""",
                ('A' * 40, BAD),
            )
        database = BridgeDatabase(database_path)
        with database.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 3)
            self.assertEqual(db.execute('SELECT eligibility FROM bridges').fetchone()[0], 'review')

    def test_bad_rows_added_after_migration_are_filtered_before_sending(self):
        self.database.ingest_email_batch('obfs4', [('fixture', f'{SECOND}\n{OBFS4}')])
        with self.database.connect(write=True) as db:
            db.execute('UPDATE bridges SET line=?, cert=? WHERE line=?', (BAD, 'A', OBFS4))
        _, _, lines = self.database.claim_publication('obfs4')
        self.assertEqual(lines, [SECOND])

    @patch('utils.bridge_health.socket.create_connection')
    def test_non_public_tcp_endpoints_are_skipped(self, connection):
        bridge = parse_bridge('127.0.0.1:443', 'vanilla')
        self.assertEqual(tcp_check(bridge).status, 'skipped')
        connection.assert_not_called()

    @patch('utils.bridge_health.tcp_check')
    @patch('utils.bridge_health.tor_check')
    def test_tor_runs_only_for_tcp_success_and_reports_each_method(self, tor, tcp):
        self.database.ingest_email_batch('obfs4', [('fixture', f'{SECOND}\n{OBFS4}')])
        tcp.side_effect = [Result('ok', 23), Result('timeout', 5010, 'connect_timeout')]
        tor.return_value = Result('ok', 3000, bootstrap_percent=100)
        self.assertEqual(run_due_checks(self.database, self.directory, 3), 2)
        tor.assert_called_once()
        with self.database.connect() as db:
            self.assertEqual(
                [tuple(row) for row in db.execute('SELECT method, result, bootstrap_percent FROM bridge_checks ORDER BY id')],
                [('tcp', 'ok', None), ('tor', 'ok', 100), ('tcp', 'timeout', None)],
            )
        report = compose_report(self.database, datetime.now(timezone.utc))
        self.assertIn('1 of 1 connected to Tor', report)
        self.assertIn('1 of 2 answered the port check (TCP)', report)
        self.assertIn('Successful Tor setup took 3.0 seconds', report)
        self.assertIn('Vanilla\nNo bridges checked.', report)
        self.assertNotIn('192.0.2.', report)
        formatted = compose_report(self.database, datetime.now(timezone.utc), html=True)
        self.assertIn('<b>Teletor Bridge Health</b>', formatted)
        self.assertIn('<a href="https://t.me/tor_bridges">obfs4</a>', formatted)

    def test_report_distinguishes_pending_tor_result_from_no_reachable_bridges(self):
        self.database.ingest_email_batch('obfs4', [('mail:obfs4', OBFS4)])
        self.database.ingest_email_batch('vanilla', [('mail:vanilla', '192.0.2.3:443')])
        obfs4, token = health_store.claim_check(self.database)
        health_store.record_check(self.database, obfs4['id'], token, 'tcp', Result('ok', 10))
        health_store.finish_check(self.database, obfs4['id'], token)
        vanilla, token = health_store.claim_check(self.database)
        health_store.record_check(self.database, vanilla['id'], token, 'tcp', Result('timeout', 30))
        report = compose_report(self.database, datetime.now(timezone.utc))
        self.assertIn('Tor results pending for 1 reachable bridge', report)
        self.assertIn('0 of 1 answered the port check (TCP)\nNo reachable bridges to try with Tor.', report)
        self.assertNotIn('connected to Tor', report)

    def test_successful_recent_result_moves_bridge_first_in_queued_post(self):
        self.database.ingest_email_batch('obfs4', [('first', f'{SECOND}\n{OBFS4}')])
        first, token = health_store.claim_check(self.database)
        health_store.finish_check(self.database, first['id'], token)
        second, token = health_store.claim_check(self.database)
        health_store.record_check(self.database, second['id'], token, 'tcp', Result('ok', 10))
        health_store.record_check(self.database, second['id'], token, 'tor', Result('ok', 55, bootstrap_percent=100))
        health_store.finish_check(self.database, second['id'], token)
        post_id, _, lines = self.database.claim_publication('obfs4')
        self.assertEqual(lines, [OBFS4, SECOND])
        with self.database.connect() as db:
            positions = db.execute(
                """SELECT b.line FROM publication_bridges p JOIN bridges b ON b.id=p.bridge_id
                   WHERE p.publication_id=? ORDER BY p.position""", (post_id,)
            ).fetchall()
        self.assertEqual([row['line'] for row in positions], lines)
