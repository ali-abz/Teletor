import importlib.util
import sqlite3
import sys
import tempfile
import unittest
from contextlib import nullcontext
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import utils
from utils.bridge_db import BridgeDatabase
from utils.email_exchange import (
    BRIDGE_ADDRESS, BRIDGE_COMMANDS, REPLY_HEADERS, _digest, mailbox_key,
    move_replies_to_trash, receive_bridge_replies, send_request,
)
from test_bridge_db import OBFS4, VANILLA


USERNAME = 'operator@example.com'
OBFS_REQUEST = '<obfs4-request@example.com>'
VANILLA_REQUEST = '<vanilla-request@example.com>'
TOR_AUTH = 'mx.google.com; dmarc=pass (p=reject) header.from=torproject.org'


def email_fixture(request, body, *, sender=BRIDGE_ADDRESS, auth=TOR_AUTH):
    msg = EmailMessage()
    msg['From'] = sender
    msg['In-Reply-To'] = request
    msg['Authentication-Results'] = auth
    msg.set_content(body)
    return msg


class BridgeRepliesTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = BridgeDatabase(Path(temporary.name) / 'bridges.sqlite3')
        self.database.record_email_request(_digest(OBFS_REQUEST), mailbox_key(USERNAME), 'obfs4')
        self.database.record_email_request(_digest(VANILLA_REQUEST), mailbox_key(USERNAME), 'vanilla')
        self.mail = Mock()
        self.mail.select.return_value = ('OK', [])
        self.mail.response.return_value = ('OK', [b'123'])
        self.mail.capability.return_value = ('OK', [b'IMAP4rev1 MOVE'])
        self.mail.list.return_value = ('OK', [b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"'])

    def set_messages(self, messages):
        def uid_command(command, *args):
            if command == 'SEARCH':
                return 'OK', [b' '.join(messages)]
            if command == 'FETCH':
                uid, spec = args
                raw = messages[uid].as_bytes()
                if spec == REPLY_HEADERS:
                    raw = raw.split(b'\n\n', 1)[0] + b'\n\n'
                return 'OK', [(b'message data', raw)]
            return 'OK', []
        self.mail.uid.side_effect = uid_command

    @patch('utils.email_exchange.smtplib.SMTP')
    def test_records_both_request_types_before_smtp(self, smtp):
        def send(message):
            rows = {row['request_key']: row['transport'] for row in self.database.email_requests(mailbox_key(USERNAME))}
            transport = rows[_digest(str(message['Message-ID']))]
            self.assertEqual(message.get_content().strip(), BRIDGE_COMMANDS[transport])
            self.assertEqual(str(message['To']), BRIDGE_ADDRESS)
        client = smtp.return_value.__enter__.return_value
        client.send_message.side_effect = send
        send_request(self.database, USERNAME, 'fixture', 'obfs4')
        send_request(self.database, USERNAME, 'fixture', 'vanilla')
        self.assertEqual(client.send_message.call_count, 2)

    def test_checks_sender_authentication_and_request_before_fetching_bodies(self):
        self.database.record_email_request(_digest('<other@example.com>'), mailbox_key('other@example.com'), 'obfs4')
        self.set_messages({
            b'1': email_fixture(OBFS_REQUEST, OBFS4),
            b'2': email_fixture(f'<{VANILLA_REQUEST}>', VANILLA),
            b'3': email_fixture('<other@example.com>', OBFS4),
            b'4': email_fixture(OBFS_REQUEST, OBFS4, sender='personal@example.com'),
            b'5': email_fixture(OBFS_REQUEST, OBFS4, auth=TOR_AUTH.replace('dmarc=pass', 'dmarc=fail')),
            b'6': email_fixture(OBFS_REQUEST, VANILLA),
            b'7': email_fixture(VANILLA_REQUEST, VANILLA, auth=TOR_AUTH.replace('torproject.org', 'torproject.org.invalid')),
            b'8': email_fixture(f'{VANILLA_REQUEST} {OBFS_REQUEST}', VANILLA),
        })
        validity, replies = receive_bridge_replies(self.mail, self.database, USERNAME)
        self.assertEqual(validity, b'123')
        self.assertEqual([(reply.uid, reply.transport) for reply in replies], [(b'1','obfs4'), (b'2','vanilla')])
        self.assertNotIn(USERNAME, replies[0].source_key)
        self.mail.select.assert_called_once_with('INBOX', readonly=True)
        self.assertEqual([call.args[1] for call in self.mail.uid.call_args_list
                          if call.args[0] == 'FETCH' and call.args[2] == '(BODY.PEEK[])'], [b'1', b'2', b'6'])

    def test_cleanup_refuses_missing_trash_or_changed_uidvalidity(self):
        self.set_messages({b'1': email_fixture(OBFS_REQUEST, OBFS4)})
        validity, replies = receive_bridge_replies(self.mail, self.database, USERNAME)
        self.mail.list.return_value = ('OK', [b'(\\HasNoChildren) "/" "Trash"'])
        with self.assertRaisesRegex(RuntimeError, 'Trash is not visible'):
            move_replies_to_trash(self.mail, validity, replies)
        self.mail.list.return_value = ('OK', [b'(\\Trash) "/" "[Gmail]/Trash"'])
        self.mail.response.return_value = ('OK', [b'456'])
        with self.assertRaisesRegex(RuntimeError, 'UIDVALIDITY changed'):
            move_replies_to_trash(self.mail, validity, replies)
        self.assertFalse(any(call.args[0] == 'MOVE' for call in self.mail.uid.call_args_list))

    def test_pipeline_moves_only_committed_messages_and_can_retry(self):
        config = SimpleNamespace(**{slot: {'username': USERNAME, 'password': 'fixture'} for slot in
                                     ('obfs4_1', 'obfs4_2', 'obfs4_3', 'vanilla_1')})
        spec = importlib.util.spec_from_file_location('test_run_email', Path(__file__).resolve().parents[1] / 'run.py')
        run = importlib.util.module_from_spec(spec)
        with patch.object(utils, 'config', config, create=True), patch.dict(sys.modules, {'utils.broadcast': Mock()}):
            spec.loader.exec_module(run)
        self.assertEqual(len(run.all_accounts), 1)
        account = next(iter(run.all_accounts.values()))
        self.set_messages({b'1': email_fixture(OBFS_REQUEST, OBFS4), b'2': email_fixture(VANILLA_REQUEST, VANILLA),
                           b'3': email_fixture('<unknown@example.com>', VANILLA)})
        original = self.mail.uid.side_effect
        move_attempts = []
        moved = []
        def uid_command(command, *args):
            if command == 'MOVE':
                with self.database.connect() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM ingest_batches WHERE accepted_count > 0').fetchone()[0], 2)
                move_attempts.append(args[0])
                if len(move_attempts) == 1:
                    return 'NO', [b'Temporary failure']
                moved.append(args)
            return original(command, *args)
        self.mail.uid.side_effect = uid_command
        with patch.object(account, 'open_mailbox', side_effect=lambda: nullcontext(self.mail)), \
             patch.object(run.ops_alerts, 'record_vanilla'):
            with patch.object(self.database, 'ingest_email_batch', side_effect=sqlite3.OperationalError):
                with self.assertRaises(sqlite3.OperationalError):
                    run.receive_all(self.database)
            self.assertEqual(moved, [])
            with self.assertLogs(run.logger, level='WARNING'):
                self.assertTrue(run.receive_all(self.database))
            self.assertTrue(run.receive_all(self.database))
        self.assertEqual(move_attempts, [b'1', b'1', b'2'])
        self.assertEqual(moved, [(b'1', b'"[Gmail]/Trash"'), (b'2', b'"[Gmail]/Trash"')])
        with self.database.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM publications').fetchone()[0], 2)
