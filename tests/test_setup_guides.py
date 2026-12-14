from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from publish_setup_guides import Content, LANGUAGES, content_for, open_state, publish


class Telegram:
    def __init__(self):
        self.chat = SimpleNamespace(id=1, username='tor_bridges', pinned_message=None)
        self.messages = {1: self.message(1, Content('Earlier post'))}
        self.interrupt = True
        self.pin_calls = 0
        self.allow_pin = True

    @staticmethod
    def message(id, content):
        return SimpleNamespace(
            id=id, empty=False, text=content.text, date=datetime.now(timezone.utc),
            entities=[SimpleNamespace(url=url) for url in content.links],
        )

    def get_messages(self, chat, ids):
        if isinstance(ids, int):
            return self.messages.get(ids, SimpleNamespace(empty=True))
        return [self.get_messages(chat, id) for id in ids]

    def send_message(self, chat, html, **kwargs):
        id = max(self.messages) + 1
        message = self.message(id, Content(html))
        self.messages[id] = message
        if id == 4 and self.interrupt:
            self.interrupt = False
            raise TimeoutError('Connection dropped before receipt')
        return message

    def edit_message_text(self, chat, id, html, **kwargs):
        self.messages[id] = self.message(id, Content(html))

    def get_chat(self, chat):
        return self.chat

    def pin_chat_message(self, chat, id, **kwargs):
        self.pin_calls += 1
        if not self.allow_pin:
            raise PermissionError("missing pin permission")
        self.chat.pinned_message = self.messages[id]


class RecoveredSetupGuidesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'state.sqlite3'
        self.app = Telegram()
        self.content = content_for('obfs4', False)

    def publish(self, **kwargs):
        telegram_modules = {
            "pyrogram.enums": SimpleNamespace(ParseMode=SimpleNamespace(HTML="html")),
            "pyrogram.errors": SimpleNamespace(RPCError=type("RPCError", (Exception,), {})),
        }
        with patch.dict(sys.modules, telegram_modules), open_state(self.path) as db:
            return publish(self.app, self.app.chat, db, 'obfs4:v1', self.content, **kwargs)

    def test_recovers_post_without_receipt_and_repeat_is_noop(self):
        with self.assertRaises(TimeoutError):
            self.publish(after=1)
        self.assertEqual(len(self.app.messages), 4)
        self.assertEqual(self.publish(), 'https://t.me/tor_bridges/2')
        self.assertEqual(self.publish(), 'https://t.me/tor_bridges/2')
        self.assertEqual(len(self.app.messages), 7)
        self.assertEqual(self.app.pin_calls, 1)
        self.assertEqual([entity.url for entity in self.app.messages[2].entities],
                         [f'https://t.me/tor_bridges/{id}' for id in range(3, 8)])

    def test_unknown_send_with_no_matching_post_waits_for_confirmation(self):
        with self.assertRaises(TimeoutError):
            self.publish(after=1)
        del self.app.messages[4]
        with self.assertRaisesRegex(RuntimeError, 'unconfirmed send'):
            self.publish()
        self.assertEqual(len(self.app.messages), 3)
        self.publish(confirm_not_posted=True)
        self.assertEqual(len(self.app.messages), 7)

    def test_completed_edition_accepts_language_buttons_and_an_extra_guide(self):
        self.app.interrupt = False
        self.publish(after=1)
        menu = self.app.messages[2]
        language_buttons = [SimpleNamespace(text=label, url=entity.url)
                            for label, entity in zip(LANGUAGES.values(), menu.entities)]
        extra = SimpleNamespace(text='WebTunnel', url='https://t.me/tor_bridges/42')
        menu.text = 'START HERE'
        menu.entities = []
        menu.reply_markup = SimpleNamespace(inline_keyboard=[language_buttons[:3], language_buttons[3:], [extra]])
        self.assertEqual(self.publish(), 'https://t.me/tor_bridges/2')
        self.assertEqual(len(self.app.messages), 7)
        self.assertEqual(self.app.pin_calls, 1)


    def test_resumes_at_pin_once_permission_is_granted(self):
        self.app.interrupt = False
        self.app.allow_pin = False
        with self.assertRaises(PermissionError):
            self.publish(after=1)
        self.assertEqual(len(self.app.messages), 7)
        self.app.allow_pin = True
        self.publish()
        self.assertEqual(self.app.chat.pinned_message.id, 2)
        self.assertEqual(len(self.app.messages), 7)
