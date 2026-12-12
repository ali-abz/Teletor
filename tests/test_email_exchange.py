import unittest
from email.message import EmailMessage
from unittest.mock import patch

from utils.email_exchange import BRIDGE_ADDRESS, receive_bridge_replies


class BridgeRepliesTest(unittest.TestCase):
    @patch('utils.email_exchange.imaplib.IMAP4_SSL')
    def test_reads_matching_replies_without_modifying_inbox(self, connect):
        reply = EmailMessage()
        reply['From'] = f'Bridge distributor <{BRIDGE_ADDRESS}>'
        reply.set_content('192.0.2.1:443')
        reply.add_attachment('unrelated attachment', filename='notes.txt')
        unrelated = EmailMessage()
        unrelated['From'] = 'another@example.com'
        unrelated.set_content('Unrelated content')

        mail = connect.return_value.__enter__.return_value
        mail.login.return_value = ('OK', [])
        mail.select.return_value = ('OK', [])
        mail.response.return_value = ('UIDVALIDITY', [b'123'])
        mail.uid.side_effect = [
            ('OK', [b'1 2']),
            ('OK', [(b'body', reply.as_bytes())]),
            ('OK', [(b'body', unrelated.as_bytes())]),
        ]
        replies = list(receive_bridge_replies('operator@example.com', 'fixture', 'vanilla', set()))
        self.assertEqual(len(replies), 1)
        key, body = replies[0]
        self.assertTrue(key.startswith('imap:vanilla:'))
        self.assertTrue(key.endswith(':123:1'))
        self.assertNotIn('operator@example.com', key)
        self.assertEqual(body.strip(), '192.0.2.1:443')
        mail.select.assert_called_once_with('INBOX', readonly=True)
        self.assertEqual([call.args[0] for call in mail.uid.call_args_list], ['SEARCH', 'FETCH', 'FETCH'])

        mail.uid.reset_mock(side_effect=True)
        mail.uid.return_value = ('OK', [b'1'])
        self.assertEqual(list(receive_bridge_replies('operator@example.com', 'fixture', 'vanilla', {key})), [])
        mail.uid.assert_called_once_with('SEARCH', None, 'FROM', BRIDGE_ADDRESS)
