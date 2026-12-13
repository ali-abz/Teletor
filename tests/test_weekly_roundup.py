from datetime import datetime, timezone
import sqlite3
import unittest
from unittest.mock import Mock

from broadcast_iat_bridges import TelegramRejected, send_once
from utils.weekly_roundup import render_donation, render_weekly


class WeeklyRoundupTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE receipts (
                         week, chat_id, kind, message_id, attempted_at, PRIMARY KEY (week,chat_id,kind))""")

    def test_roundup_labels_pending_and_keeps_details_below_all_languages(self):
        now = datetime(2026, 12, 14, 12, 35, tzinfo=timezone.utc)
        counts = dict(total=3, connected=1, failed=1, first_ok=now.isoformat(), last_ok=now.isoformat())
        details = [dict(port=443, iat_mode=0, connected=index == 0, line=f'example {index}')
                   for index in range(4)]
        message = render_weekly((123, counts, details), now)
        self.assertIn('1 still awaiting a result.', message)
        self.assertIn('<b>2 of 3</b>', render_weekly((123, {**counts, 'connected': 2}, details), now))
        self.assertIn('Showing 3 of 4 lines.', message)
        self.assertNotIn('example 3', message)
        markers = ['English', 'Русский', '简体中文', 'فارسی', 'Français', 'IAT and ports']
        offsets = [message.index(label) for label in markers]
        self.assertEqual(offsets, sorted(offsets))
        self.assertEqual(message.count('<hr/>'), 5)
        self.assertIn('https://t.me/tor_bridges/123', message)
        self.assertNotIn('Ethereum', render_donation())
        self.assertNotIn('Preview', message)

    def test_donation_can_retry_after_rejection_without_resending_roundup(self):
        sender = Mock(side_effect=[
            {'message_id': 10, 'chat': {'id': 42}},
            TelegramRejected('rate limited'),
            {'message_id': 11, 'chat': {'id': 42}},
        ])
        self.assertEqual(send_once(self.db, '2026-12-14', 42, 'roundup', 'body', sender), 10)
        with self.assertRaises(TelegramRejected):
            send_once(self.db, '2026-12-14', 42, 'donation', 'body', sender)
        self.assertEqual(send_once(self.db, '2026-12-14', 42, 'roundup', 'body', sender), 10)
        self.assertEqual(send_once(self.db, '2026-12-14', 42, 'donation', 'body', sender), 11)
        self.assertEqual(sender.call_count, 3)

    def test_unknown_telegram_response_does_not_repeat_send(self):
        sender = Mock(side_effect=RuntimeError('connection failed'))
        with self.assertRaisesRegex(RuntimeError, 'connection failed'):
            send_once(self.db, '2026-12-14', 42, 'roundup', 'body', sender)
        with self.assertRaisesRegex(RuntimeError, 'unconfirmed send'):
            send_once(self.db, '2026-12-14', 42, 'roundup', 'body', sender)
        sender.assert_called_once()
