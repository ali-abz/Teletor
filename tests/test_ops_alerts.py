from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from utils.bridge_db import BridgeDatabase
from utils import ops_alerts as ops
from utils.telegram_api import TelegramRejected


class OpsAlertsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.state = root / 'ops.sqlite3'
        self.weekly = root / 'weekly.sqlite3'
        self.bridges = BridgeDatabase(root / 'bridges.sqlite3')
        self.now = datetime(2026, 12, 14, 12, 35, tzinfo=timezone.utc)
        self.start = self.now - timedelta(hours=1)

    def test_alerts_and_clears_once_for_each_of_the_three_conditions(self):
        with self.bridges.connect(write=True) as db:
            db.execute("""
                INSERT INTO publications (channel,state,batch_at,scheduled_at,attempted_at,attempt_count)
                VALUES ('vanilla','sending',?,?,?,1)
            """, (self.start.isoformat(),) * 3)
            db.execute("""
                INSERT INTO publications (channel,state,batch_at,scheduled_at)
                VALUES ('obfs4','queued',?,?)
            """, (self.start.isoformat(),) * 2)
        for offset in range(3):
            ops.record_vanilla(0, self.state, self.start + timedelta(minutes=offset))
        jobs = {'intake': ops.JOBS['intake']}
        with ops.open_state(self.state, self.start) as db:
            def observe(when):
                return ops.observe(db, self.bridges.path, self.weekly, when, jobs=jobs, preview=True)

            opened = observe(self.now)
            self.assertEqual(len(opened), 3)
            self.assertIn('did not start', opened[0])
            self.assertIn('3 consecutive successful', opened[1])
            self.assertIn('Stuck Telegram send · vanilla', opened[2])
            self.assertEqual(observe(self.now), [])
            ops.record_vanilla(2, self.state, self.now)
            run_id = ops.start_job(db, 'intake', self.now)
            ops.finish_job(db, run_id, 0, self.now)
            with self.bridges.connect(write=True) as bridge_db:
                bridge_db.execute("UPDATE publications SET state='sent' WHERE channel='vanilla'")
            self.assertEqual(len(observe(self.now)), 3)
            self.assertEqual(observe(self.now), [])
            sender = Mock(side_effect=[
                {'message_id': message_id, 'chat': {'id': 42}} for message_id in range(1,7)
            ])
            ops.deliver(db, 42, sender, now=self.now)
            ops.deliver(db, 42, sender, now=self.now)
            self.assertEqual(sender.call_count, 6)
            self.assertEqual(db.execute("SELECT count(*) FROM notices WHERE state='sent'").fetchone()[0], 6)

    def test_activation_does_not_warn_about_earlier_slots_and_checks_tolerances(self):
        with ops.open_state(self.state, self.now) as db:
            self.assertEqual(list(ops.job_incidents(db, self.now)), [])
        slot = self.now.replace(hour=12, minute=35)
        self.assertEqual(ops.JOBS['weekly'].latest_due(slot + timedelta(minutes=9)),
                         slot - timedelta(days=7))
        self.assertEqual(ops.JOBS['weekly'].latest_due(slot + timedelta(minutes=10)), slot)
        retry = slot.replace(minute=42)
        self.assertEqual(ops.JOBS['retries'].latest_due(retry + timedelta(minutes=3)), retry)

    def test_notice_retries_definite_rejections_and_does_not_repeat_an_unknown_send(self):
        with ops.open_state(self.state, self.start) as db, db:
            db.execute("INSERT INTO notices (text) VALUES ('Alert')")
        with ops.open_state(self.state) as db:
            send = Mock(side_effect=[TelegramRejected('denied'), RuntimeError('timeout')])
            with self.assertRaises(TelegramRejected):
                ops.deliver(db, 42, send, now=self.now)
            with self.assertRaisesRegex(RuntimeError,'timeout'):
                ops.deliver(db, 42, send, now=self.now)
            ops.deliver(db, 42, send, now=self.now)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(db.execute('SELECT state FROM notices').fetchone()[0], 'uncertain')

    def test_valid_reply_counts_even_when_its_bridge_set_was_already_queued(self):
        body = '192.0.2.1:443'
        self.assertEqual(self.bridges.ingest_email_batch('vanilla',[('first',body)]), 1)
        self.assertEqual(self.bridges.ingest_email_batch('vanilla',[('second',body)]), 1)
        self.assertEqual(self.bridges.ingest_email_batch('vanilla',[('bad','mail text')]), 0)
        with self.bridges.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM publications').fetchone()[0],1)
