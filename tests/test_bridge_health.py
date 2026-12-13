import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from bridge_health import compose_report, send_public_reports
from utils import health_store
from utils.bridge_db import BridgeDatabase, HEALTH_SCHEMA_PATH, HEALTH_WAIT_MINUTES, SCHEMA_PATH
from utils.bridge_health import Result, run_due_checks, tcp_check
from utils.extract_bridges import parse_bridge


CERT = base64.b64encode(bytes(range(52))).decode().rstrip('=')
OBFS4 = f'obfs4 192.0.2.1:443 {"A" * 40} cert={CERT} iat-mode=1'
BAD = OBFS4.replace(CERT, 'A')
SECOND = OBFS4.replace('192.0.2.1:', '192.0.2.2:')
THIRD = OBFS4.replace('192.0.2.1:', '192.0.2.3:')
FOURTH = OBFS4.replace('192.0.2.1:', '192.0.2.4:')


class BridgeHealthTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.database = BridgeDatabase(self.directory / 'bridges.sqlite3')

    def save_result(self, line, run, when, tcp, tor=None):
        with self.database.connect(write=True) as db:
            bridge_id = db.execute('SELECT id FROM bridges WHERE line=?', (line,)).fetchone()[0]
            checks = [('tcp', tcp)]
            if tor:
                checks.append(('tor', tor))
            db.executemany(
                """INSERT INTO bridge_checks (run_id, bridge_id, method, result, checked_at, duration_ms, bootstrap_percent)
                   VALUES (?, ?, ?, ?, ?, 100, ?)""",
                ((run, bridge_id, method, result, when.isoformat(timespec='seconds'),
                  100 if method == 'tor' and result == 'ok' else None)
                 for method, result in checks),
            )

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
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 6)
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
        chinese = compose_report(self.database, datetime.now(timezone.utc), html=True, language='zh')
        russian = compose_report(self.database, datetime.now(timezone.utc), html=True, language='ru')
        self.assertIn('成功连接 Tor：1 个，共测试 1 个', chinese)
        self.assertIn('TCP 端口有响应：1 个，共检查 2 个', chinese)
        self.assertIn('К Tor подключились 1 из 1 проверенных', russian)
        self.assertIn('На проверку порта ответили 1 из 2 (TCP)', russian)
        self.assertNotIn('К Tor подключились', chinese)
        self.assertNotIn('成功连接', russian)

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

    def test_latest_sent_batch_rechecks_and_reports_only_fresh_results(self):
        now = datetime.now(timezone.utc)
        posted = now - timedelta(hours=1)
        fresh = now - timedelta(minutes=5)
        older = now - timedelta(hours=2)
        self.database.import_archive([
            ('obfs4', 'sent', 'old', older.isoformat(timespec='seconds'), OBFS4),
            ('obfs4', 'sent', 'latest', posted.isoformat(timespec='seconds'), f'{OBFS4}\n{SECOND}\n{THIRD}\n{FOURTH}'),
            ('vanilla', 'queued', 'queued', fresh.isoformat(timespec='seconds'), '192.0.2.5:443'),
        ])
        self.save_result(OBFS4, 'connected', fresh, 'ok', 'ok')
        self.save_result(SECOND, 'tcp-failure', fresh, 'timeout')
        self.save_result(THIRD, 'tor-failure', fresh, 'ok', 'timeout')
        self.save_result(FOURTH, 'previous-success', older, 'ok', 'ok')
        with self.database.connect(write=True) as db:
            db.execute("UPDATE publications SET telegram_message_id=87 WHERE legacy_batch_id=2")
            db.execute(
                """INSERT INTO bridge_check_schedules (bridge_id, next_check_at, interval_seconds)
                   SELECT id, ?, 86400 FROM bridges WHERE line=?""",
                ((now + timedelta(hours=22)).isoformat(timespec='seconds'), FOURTH),
            )
        health_store.schedule_latest(self.database, now)
        with self.database.connect() as db:
            scheduled = db.execute(
                'SELECT line, next_check_at FROM bridge_check_schedules JOIN bridges ON bridges.id=bridge_id'
            ).fetchall()
        self.assertEqual([tuple(row) for row in scheduled], [(FOURTH, now.isoformat(timespec='seconds'))])
        report = compose_report(self.database, now, html=True)
        self.assertIn('href="https://t.me/tor_bridges/87">Latest posted batch · 4 bridges</a>', report)
        self.assertIn('1 connected to Tor · 1 couldn’t be reached on TCP · 1 couldn’t connect to Tor · '
                      '1 awaiting a fresh check', report)

    @patch('utils.bridge_health.tcp_check', return_value=Result('timeout', 30))
    def test_first_failure_schedules_one_early_retry(self, tcp):
        self.database.ingest_email_batch('obfs4', [('first', OBFS4)])
        self.assertEqual(run_due_checks(self.database, self.directory, 3), 1)
        with self.database.connect(write=True) as db:
            scheduled, = db.execute('SELECT next_check_at FROM bridge_check_schedules').fetchone()
            self.assertGreater(datetime.fromisoformat(scheduled) - datetime.now(timezone.utc), timedelta(minutes=14))
            db.execute("UPDATE bridge_check_schedules SET next_check_at='2000-01-01T00:00:00+00:00'")
        self.assertEqual(run_due_checks(self.database, self.directory, 3), 1)
        self.assertEqual(tcp.call_count, 2)
        with self.database.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM bridge_check_schedules').fetchone()[0], 0)

    def test_only_repeat_failures_move_behind_unchecked_bridges(self):
        now = datetime.now(timezone.utc)
        self.database.ingest_email_batch('obfs4', [('batch', '\n'.join((OBFS4, SECOND, THIRD, FOURTH)))])
        self.save_result(OBFS4, 'good', now, 'ok', 'ok')
        self.save_result(SECOND, 'repeat-1', now - timedelta(minutes=20), 'ok', 'failed')
        self.save_result(SECOND, 'repeat-2', now, 'timeout')
        self.save_result(THIRD, 'single', now, 'timeout')
        _, _, lines = self.database.claim_publication('obfs4')
        self.assertEqual(lines, [OBFS4, THIRD, FOURTH, SECOND])

    def test_health_window_sends_as_soon_as_prepublication_checks_finish(self):
        self.database.ingest_email_batch('obfs4', [('new', f'{SECOND}\n{OBFS4}')])
        t0 = datetime.now(timezone.utc) + timedelta(seconds=1)
        self.assertIsNone(self.database.claim_publication('obfs4', retries_only=True, with_health=True, now=t0))
        self.assertIsNone(self.database.claim_publication('obfs4', with_health=True, now=t0))
        t1 = t0 + timedelta(minutes=3)
        self.save_result(OBFS4, 'first-finished', t1, 'ok', 'ok')
        self.assertIsNone(self.database.claim_publication('obfs4', retries_only=True, with_health=True, now=t1))
        self.save_result(SECOND, 'second-finished', t1, 'ok', 'ok')
        post, _, entries = self.database.claim_publication('obfs4', retries_only=True, with_health=True, now=t1)
        self.assertEqual([(status, line) for status, line, _ in entries], [('verified', SECOND), ('verified', OBFS4)])
        with self.database.connect() as db:
            row = db.execute('SELECT health_wait_until, attempted_at FROM publications WHERE id=?', (post,)).fetchone()
        self.assertGreater(row['health_wait_until'], row['attempted_at'])

    def test_health_deadline_sends_one_batch_with_verified_pending_and_failed_groups(self):
        self.database.ingest_email_batch('obfs4', [('new', f'{THIRD}\n{SECOND}\n{OBFS4}')])
        self.database.ingest_email_batch('obfs4', [('another-batch', FOURTH)])
        t0 = datetime.now(timezone.utc) + timedelta(seconds=1)
        self.assertIsNone(self.database.claim_publication('obfs4', with_health=True, now=t0))
        self.save_result(OBFS4, 'passes', t0, 'ok', 'ok')
        self.save_result(THIRD, 'fails', t0, 'timeout')
        deadline = t0 + timedelta(minutes=HEALTH_WAIT_MINUTES)
        self.assertIsNone(self.database.claim_publication(
            'obfs4', retries_only=True, with_health=True, now=deadline - timedelta(seconds=1),
        ))
        post, _, entries = self.database.claim_publication('obfs4', retries_only=True, with_health=True, now=deadline)
        self.assertEqual([(status, line) for status, line, _ in entries],
                         [('verified', OBFS4), ('pending', SECOND), ('failed', THIRD)])
        self.database.finish_publication(post, 'sent', message_id=42)
        self.assertIsNone(self.database.claim_publication('obfs4', retries_only=True, with_health=True, now=deadline))

    def test_worker_prioritizes_bridges_awaiting_first_publication(self):
        self.database.ingest_email_batch('vanilla', [('background', '192.0.2.1:443')])
        self.database.ingest_email_batch('obfs4', [('new', OBFS4)])
        self.assertIsNone(self.database.claim_publication('obfs4', with_health=True))
        first, _ = health_store.claim_check(self.database)
        self.assertEqual(first['line'], OBFS4)

    def test_existing_report_migrates_to_per_language_receipts(self):
        database_path = self.directory / 'reports-v3.sqlite3'
        day = '2026-01-01'
        with sqlite3.connect(database_path) as db:
            db.executescript(SCHEMA_PATH.read_text())
            db.create_function('valid_bridge_line', 2, lambda line, kind: True)
            db.executescript(HEALTH_SCHEMA_PATH.read_text())
            db.execute("INSERT INTO bridge_health_reports VALUES (?, '@Debug', '', 'sent', 11)", (day,))

        database = BridgeDatabase(database_path)
        self.assertFalse(health_store.reserve_report(database, day, '@debug'))
        self.assertTrue(health_store.reserve_report(database, day, '@tor_bridges', language='zh'))
        self.assertTrue(health_store.reserve_report(database, day, '@tor_bridges', language='ru'))
        self.assertTrue(health_store.reserve_report(database, day, '@vanilla_bridges', language='zh'))
        self.assertFalse(health_store.reserve_report(database, day, '@tor_bridges', language='zh'))
        health_store.finish_report(database, day, '@tor_bridges', 12, language='zh')
        with database.connect() as db:
            rows = db.execute(
                'SELECT channel, language, state, telegram_message_id FROM bridge_health_reports ORDER BY channel, language'
            ).fetchall()
        self.assertEqual([tuple(row) for row in rows], [
            ('@debug', 'en', 'sent', 11),
            ('@tor_bridges', 'ru', 'sending', None),
            ('@tor_bridges', 'zh', 'sent', 12),
            ('@vanilla_bridges', 'zh', 'sending', None),
        ])

    def test_public_report_goes_to_both_configured_feeds_once_per_language(self):
        config = SimpleNamespace(obfs_channel=-1001, vanilla_channel=-1002, bot_session_name='fixture')
        ids = {'@tor_bridges': -1001, '@vanilla_bridges': -1002}
        client = MagicMock()
        app = client.return_value.__enter__.return_value
        app.get_chat.side_effect = lambda name: SimpleNamespace(id=ids[name], username=name[1:], type='channel')
        app.send_message.side_effect = [SimpleNamespace(id=number) for number in range(31, 37)]
        fake_modules = {
            'pyrogram': SimpleNamespace(Client=client),
            'pyrogram.enums': SimpleNamespace(ChatType=SimpleNamespace(CHANNEL='channel'),
                                              ParseMode=SimpleNamespace(HTML='html')),
            'pyrogram.errors': SimpleNamespace(RPCError=RuntimeError),
        }
        now = datetime.now(timezone.utc)
        with patch.dict(sys.modules, fake_modules):
            self.assertTrue(send_public_reports(self.database, config, now))
            self.assertTrue(send_public_reports(self.database, config, now))
        messages = app.send_message.call_args_list
        self.assertEqual([call.args[0] for call in messages], [-1001] * 3 + [-1002] * 3)
        for offset in (0, 3):
            self.assertIn('网桥状态', messages[offset].args[1])
            self.assertIn('Проверка мостов', messages[offset + 1].args[1])
            self.assertIn('Teletor Bridge Health', messages[offset + 2].args[1])
        self.assertTrue(all(call.kwargs['disable_notification'] for call in messages))
