from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import sqlite3

from channel_growth import send_summary
from utils.bridge_db import BridgeDatabase
from utils.channel_metrics import (
    Post, bridge_coverage, capture_posts, due_posts, member_count, open_metrics, record_trust, timestamp, weekly_summary,
)


class ChannelMetricsTest(unittest.TestCase):
    def setUp(self):
        workdir = TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.path = Path(workdir.name) / 'metrics.sqlite3'
        self.now = datetime(2026, 12, 14, 13, 15, tzinfo=timezone.utc)

    def test_only_captures_after_48_hours_and_records_late_and_unavailable(self):
        posts = [Post('tor_bridges',mid,'bridge','',timestamp(self.now-timedelta(days=3))) for mid in range(1,5)]
        moments = (self.now-timedelta(hours=48,minutes=15), self.now-timedelta(hours=50),
                   self.now-timedelta(hours=47,minutes=59))
        app = SimpleNamespace(get_messages=lambda *args: [
            SimpleNamespace(id=mid,empty=False,date=when,views=200,forwards=2,
                            reactions=SimpleNamespace(reactions=[SimpleNamespace(count=4)]))
            for mid,when in enumerate(moments,1)
        ])
        with open_metrics(self.path) as db:
            capture_posts(db,app,1,posts,lambda: self.now)
            capture_posts(db,app,1,posts,lambda: self.now)
            rows = db.execute('SELECT message_id,status,reactions FROM post_metrics ORDER BY message_id')
            self.assertEqual(list(map(tuple,rows)),[(1,'48h',4),(2,'late',4),(4,'unavailable',None)])

    def test_member_count_is_once_per_day_and_summary_uses_only_on_time_stats(self):
        with open_metrics(self.path) as db:
            def unavailable(*_):
                self.fail('Should reuse today’s subscriber snapshot')

            member_count(db, SimpleNamespace(get_chat_members_count=lambda _: 120), 'tor_bridges', 1, lambda: self.now)
            member_count(db, SimpleNamespace(get_chat_members_count=unavailable), 'tor_bridges', 1, lambda: self.now)
            sent = timestamp(self.now-timedelta(days=4))
            with db:
                db.execute("INSERT INTO subscriber_counts VALUES ('tor_bridges','2026-12-07',?,100)",(sent,))
                db.executemany('INSERT INTO post_metrics VALUES (?,?,?,?,?,?,?,?,?,?)', [
                    ('tor_bridges',1,'health','en',sent,sent+48*3600,'48h',200,1,4),
                    ('tor_bridges',2,'health','ru',sent,sent+48*3600,'48h',400,2,2),
                    ('tor_bridges',3,'health','en',sent,sent+52*3600,'late',5000,44,8),
                ])
            summary = weekly_summary(db,self.now)
            self.assertIn('120 subscribers · +20 net in 7 days',summary)
            self.assertIn('English · 1 post · 200 median views · 5.0 forwards/1k views · 4 reactions',summary)
            self.assertIn('2 on time · 1 late · 0 unavailable',summary)
            self.assertNotIn('5,000',summary)

    def test_weekly_summary_targets_debug_and_repeats_no_send(self):
        with open_metrics(self.path) as db, patch('channel_growth.telegram') as telegram:
            telegram.side_effect = [
                {'id':42,'username':'teletor_debug_channel','type':'channel'},
                {'message_id':7,'chat':{'id':42}},
            ]
            self.assertEqual(send_summary(db,self.now,'token'),7)
            self.assertEqual(send_summary(db,self.now,'token'),7)
            self.assertEqual(telegram.call_count,2)
            self.assertEqual(telegram.call_args_list[0].args[2],{'chat_id':'@teletor_debug_channel'})

    def test_roundup_receipt_gets_its_own_48h_result_and_excludes_donation(self):
        bridge_db = BridgeDatabase(self.path.with_name('bridges.sqlite3'))
        sent = timestamp(self.now - timedelta(hours=48, minutes=15))
        with sqlite3.connect(self.path.with_name('weekly_roundup.sqlite3')) as receipts:
            receipts.execute('CREATE TABLE receipts (chat_id, kind, message_id, attempted_at)')
            receipts.executemany('INSERT INTO receipts VALUES (?,?,?,?)', [
                (123, 'roundup', 10, sent), (123, 'donation', 11, sent), (999, 'roundup', 12, sent),
            ])
        with open_metrics(self.path) as db:
            posts = due_posts(db, 'obfs4', 123, self.path.parent, bridge_db.path, self.now)
            self.assertEqual([(post.message_id, post.kind) for post in posts], [(10, 'roundup'), (11, 'donation')])
            app = SimpleNamespace(get_messages=lambda *args: [
                SimpleNamespace(id=mid, empty=False, date=datetime.fromtimestamp(sent, timezone.utc),
                                views=1234 if mid == 10 else 9999, forwards=7 if mid == 10 else 99, reactions=None)
                for mid in (10, 11)
            ])
            capture_posts(db, app, 123, posts, lambda: self.now)
            summary = weekly_summary(db, self.now, receipts=[(13, 'roundup', timestamp(self.now))])
            self.assertIn('#10 · 1,234 views · 7 forwards', summary)
            self.assertIn('#13 · check due', summary)
            self.assertNotIn('#11 ·', summary)
            self.assertNotIn('#12 ·', summary)

    def test_four_week_scorecard_uses_tracked_days_and_pre_send_checks(self):
        bridge_db = BridgeDatabase(self.path.with_name('bridges.sqlite3'))
        bridge_db.ingest_email_batch('vanilla', [('fixture', '192.0.2.1:443')])
        with bridge_db.connect(write=True) as db:
            db.execute("""UPDATE publications SET state='sent', attempted_at='2026-12-13T10:00:00+00:00',
                          sent_at='2026-12-13T10:00:01+00:00', telegram_message_id=20""")
            db.executemany("""INSERT INTO bridge_checks
                            (run_id,bridge_id,method,result,checked_at,duration_ms,bootstrap_percent)
                            VALUES (?,1,?,?,?,20,?)""", [
                ('before', 'tcp', 'ok', '2026-12-12T09:00:00+00:00', None),
                ('after', 'tcp', 'ok', '2026-12-13T10:05:00+00:00', None),
                ('after', 'tor', 'ok', '2026-12-13T10:06:00+00:00', 100),
            ])
        end = self.now.date()
        self.assertEqual(bridge_coverage(bridge_db.path, end - timedelta(weeks=4), end)[1], (2, 2))
        with bridge_db.connect(write=True) as db:
            db.execute("UPDATE bridge_checks SET checked_at='2026-12-13T09:06:00+00:00' WHERE run_id='after'")
        with open_metrics(self.path) as db:
            record_trust(db, 'vanilla_bridges', end - timedelta(days=7), 12, 3)
            summary = weekly_summary(db, self.now, bridge_db=bridge_db.path)
            self.assertIn('four-week target +150', summary)
            self.assertIn('four-week target +80', summary)
            self.assertIn('1/1 drops had a verified bridge before posting', summary)
            self.assertIn('1/2 tracked days without a verified vanilla drop', summary)
            self.assertIn('12 leaves · 3 mutes · 1/4 weeks recorded', summary)
