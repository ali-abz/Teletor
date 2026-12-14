from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from utils.obfs4_posts import LANGUAGES, publish_android_once, render_drop
from utils.telegram_api import TelegramRejected, rejection_reason


class Obfs4PostsTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / 'setup.sqlite3'
        self.chat = {'id': 42, 'username': 'tor_bridges'}

    def test_drop_retains_all_statuses_and_language_order(self):
        post = render_drop('2026-12-13',[
            ('verified', 'verified line', '2026-12-13T00:30:07+00:00'),
            ('pending', 'pending line', None),
            ('failed', 'failed line', None),
        ])
        self.assertIn('00:30 UTC', post)
        positions = [post.index(label) for label in ('verified line','pending line','failed line',*LANGUAGES)]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(post.count('<hr/>'),5)
        self.assertEqual(post.count('https://t.me/vanilla_bridges'), 1)
        self.assertTrue(post.endswith('<a href="https://t.me/vanilla_bridges">@vanilla_bridges</a></p>'))
        self.assertNotIn('to try first',render_drop('2026-12-13',[('pending','x',None)]))

    def test_companion_is_saved_once_and_links_to_its_batch(self):
        sender = Mock(return_value={'chat':self.chat,'message_id':51})
        self.assertEqual(publish_android_once(self.chat,50,sender,state_path=self.state),51)
        self.assertIsNone(publish_android_once(self.chat,81,sender,state_path=self.state))
        sender.assert_called_once()
        message = sender.call_args.args[1]['rich_message']['html']
        self.assertIn('https://t.me/tor_bridges/50',message)
        self.assertIn('android-provide-a-bridge.png',message)

    def test_ambiguous_companion_send_is_never_repeated(self):
        sender = Mock(side_effect=RuntimeError('Timeout'))
        with self.assertRaisesRegex(RuntimeError,'Timeout'):
            publish_android_once(self.chat,50,sender,state_path=self.state)
        with self.assertRaisesRegex(RuntimeError,'unconfirmed send'):
            publish_android_once(self.chat,57,sender,state_path=self.state)
        sender.assert_called_once()

    def test_bot_api_error_preserves_retry_metadata(self):
        error = TelegramRejected('rejected',code=429,reason=rejection_reason(429,'Too Many Requests'),retry_after=60)
        self.assertEqual((error.CODE,error.ID,error.value),(429,'FLOOD_WAIT',60))
        self.assertEqual(rejection_reason(400,'Bad Request: chat not found'),'PEER_ID_INVALID')
