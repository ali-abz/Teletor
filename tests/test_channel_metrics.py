from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from channel_growth import send_summary
from utils.channel_metrics import Post, capture_posts, member_count, open_metrics, timestamp, weekly_summary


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
