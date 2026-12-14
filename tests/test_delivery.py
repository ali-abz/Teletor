import importlib.util
import base64
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from utils.bridge_db import BridgeDatabase, SCHEMA_PATH, utc_now


CERT = base64.b64encode(bytes(range(52))).decode().rstrip('=')


class MockRPCError(Exception):
    def __init__(self, code, name, value=None):
        self.CODE = code
        self.ID = name
        self.value = value


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = BridgeDatabase(Path(temporary.name) / 'delivery.sqlite3')
        self.client = MagicMock()
        self.sender = self.client.return_value.send_message
        self.sender.return_value = SimpleNamespace(id=42)

        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location('utils.test_broadcast', root / 'utils' / 'broadcast.py')
        self.broadcast = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {
            'utils.config': SimpleNamespace(bot_session_name='fixture', bot_token='fixture'),
            'pyrogram': SimpleNamespace(Client=self.client),
            'pyrogram.errors': SimpleNamespace(RPCError=MockRPCError),
        }):
            spec.loader.exec_module(self.broadcast)

        def rich_send(token, method, payload):
            self.assertEqual(method, 'sendRichMessage')
            response = self.sender(payload['chat_id'], payload['rich_message']['html'])
            return {'message_id': response.id, 'chat': {'id': payload['chat_id']}}

        self.broadcast.telegram = rich_send

    def queue(self, transport, number):
        line = f'192.0.2.{number}:443'
        if transport == 'obfs4':
            line = f'obfs4 {line} {"A" * 40} cert={CERT} iat-mode=1'
        key = f'mail:{transport}:{number}'
        self.database.ingest_email_batch(transport, [(key, line)])
        now = utc_now()
        with self.database.connect(write=True) as db:
            bridge_id, = db.execute('SELECT id FROM bridges WHERE line=?', (line,)).fetchone()
            db.executemany(
                """INSERT INTO bridge_checks
                   (run_id, bridge_id, method, result, checked_at, duration_ms, bootstrap_percent)
                   VALUES (?, ?, ?, 'ok', ?, 100, ?)""",
                ((key, bridge_id, method, now, percent) for method, percent in [('tcp', None), ('tor', 100)]),
            )

    def send(self, transport='obfs4', *, retries_only=False):
        self.broadcast.send_to_telegram(self.database, transport, 'debug', retries_only=retries_only)

    def jobs(self):
        with self.database.connect() as db:
            return [tuple(row) for row in db.execute(
                'SELECT state, last_error, attempt_count, retry_scope, telegram_message_id '
                'FROM publications ORDER BY id'
            )]

    def test_vanilla_drop_ends_with_one_obfs4_cross_link(self):
        self.queue('vanilla', 1)
        self.send('vanilla')
        body = self.sender.call_args.args[1]
        link = '[@tor_bridges](https://t.me/tor_bridges)'
        self.assertTrue(body.endswith(link))
        self.assertEqual(body.count(link), 1)
        self.assertTrue(self.sender.call_args.kwargs['disable_web_page_preview'])

    def test_rate_limit_defers_bot_and_due_retry_runs_without_fresh_posts(self):
        self.queue('obfs4', 1)
        self.queue('obfs4', 2)
        self.queue('vanilla', 3)
        self.send(retries_only=True)
        self.sender.assert_not_called()

        self.sender.side_effect = [MockRPCError(420, 'FLOOD_WAIT_X', 60), SimpleNamespace(id=42)]
        self.send()
        self.send()
        self.send('vanilla')
        self.assertEqual(self.sender.call_count, 1)
        self.assertEqual(self.jobs()[0], ('queued', 'FLOOD_WAIT', 1, 'bot', None))

        with self.database.connect(write=True) as db:
            db.execute("UPDATE publications SET scheduled_at='2000-01-01T00:00:00+00:00' WHERE id=1")
        self.send(retries_only=True)
        self.send(retries_only=True)
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(self.jobs(), [
            ('sent', None, 2, None, 42),
            ('queued', None, 0, None, None),
            ('queued', None, 0, None, None),
        ])

    def test_known_bad_batch_fails_and_publisher_moves_to_next(self):
        self.queue('obfs4', 1)
        self.queue('obfs4', 2)
        self.sender.side_effect = [MockRPCError(400, 'MESSAGE_TOO_LONG'), SimpleNamespace(id=43)]
        self.send()
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(self.jobs(), [('failed', 'MESSAGE_TOO_LONG', 1, None, None),
                                       ('sent', None, 1, None, 43)])

    def test_timeout_keeps_uncertain_batch_for_reconciliation(self):
        self.queue('obfs4', 1)
        self.queue('obfs4', 2)
        self.queue('vanilla', 3)
        self.sender.side_effect = [TimeoutError(), SimpleNamespace(id=44)]
        self.send()
        self.send()
        self.send(retries_only=True)
        self.send('vanilla')
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(self.jobs(), [('uncertain', 'TimeoutError', 1, None, None),
                                       ('queued', None, 0, None, None), ('sent', None, 1, None, 44)])

    def test_permission_error_preserves_affected_channel_and_allows_other_channel(self):
        self.queue('obfs4', 1)
        self.queue('obfs4', 2)
        self.queue('vanilla', 3)
        self.sender.side_effect = [MockRPCError(403, 'CHAT_WRITE_FORBIDDEN'), SimpleNamespace(id=45)]
        self.send()
        self.send()
        self.send('vanilla')
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(self.jobs(), [('queued', 'CHAT_WRITE_FORBIDDEN', 1, 'channel', None),
                                       ('queued', None, 0, None, None), ('sent', None, 1, None, 45)])

    def test_v1_database_migrates_with_queued_rows_intact(self):
        old_path = self.database.path.with_name('old.sqlite3')
        old_schema = SCHEMA_PATH.read_text().replace(
            "    retry_scope TEXT CHECK (retry_scope IN ('bot', 'channel')),\n", ''
        ).replace('PRAGMA user_version = 2', 'PRAGMA user_version = 1')
        with sqlite3.connect(old_path) as db:
            db.executescript(old_schema)
            db.execute("""INSERT INTO publications (channel, state, batch_at, scheduled_at)
                          VALUES ('obfs4', 'queued', '', '')""")
        database = BridgeDatabase(old_path)
        with database.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 8)
            self.assertEqual(tuple(db.execute('SELECT state, retry_scope FROM publications').fetchone()), ('queued', None))
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
