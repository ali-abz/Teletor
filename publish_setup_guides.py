"""Publish an ordered, resumable setup-guide edition on demand."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from fcntl import LOCK_EX, LOCK_NB, flock
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import Path
import sqlite3

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / 'setup_guides.sqlite3'
CHANNELS = {'obfs4': 'tor_bridges', 'vanilla': 'vanilla_bridges'}
DEBUG_CHANNEL = 'teletor_debug_channel'
LANGUAGES = {
    'en': 'English', 'ru': 'Русский', 'zh-CN': '简体中文', 'fa': 'فارسی', 'fr': 'Français',
}
MENU = ' · '.join(LANGUAGES.values())


class Content(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.html = html
        self.parts = []
        self.links = []
        self.feed(html)
        self.close()
        self.text = ''.join(self.parts)

    def handle_data(self, text):
        self.parts.append(text)

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.links.append(dict(attrs)['href'])

    def matches(self, message):
        return (
            bool(message) and not message.empty and message.text == self.text
            and [entity.url for entity in message.entities or [] if entity.url] == self.links
        )


def content_for(transport, debug):
    suffix = f'\nDraft · @{CHANNELS[transport]}' if debug else ''
    menu = Content(f'<b>START HERE</b>\n{MENU}{suffix}')
    return {
        'menu': menu,
        **{
            language: Content((ROOT / 'utils' / 'setup_guides' / f'{transport}.{language}.html')
                              .read_text(encoding='utf-8').strip())
            for language in LANGUAGES
        },
    }


def matches_button_menu(message, links):
    markup = getattr(message, 'reply_markup', None)
    if not markup or message.text != 'START HERE':
        return False
    buttons = [(button.text, button.url) for row in markup.inline_keyboard for button in row
               if button.text in LANGUAGES.values()]
    return buttons == list(zip(LANGUAGES.values(), links))


@contextmanager
def open_state(path):
    path.touch(mode=0o600, exist_ok=True)
    # A separate advisory lock spans Telegram calls. SQLite transactions stay short.
    with path.with_name(path.name + '-lock').open('a') as lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('Another setup-guide publisher is running') from exc
        with sqlite3.connect(path) as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE IF NOT EXISTS setup_editions (
                    key TEXT PRIMARY KEY, anchor INTEGER NOT NULL,
                    digest TEXT NOT NULL, finished INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS setup_posts (
                    edition TEXT NOT NULL, slot TEXT NOT NULL, attempted_at REAL NOT NULL,
                    message_id INTEGER, PRIMARY KEY (edition, slot)
                );
            """)
            yield db


def remember_message(db, key, slot, message_id):
    with db:
        db.execute('UPDATE setup_posts SET message_id=? WHERE edition=? AND slot=?',
                   (message_id, key, slot))


def find_pending(app, chat, anchor, attempt, content, recover_id=None):
    if recover_id is not None and recover_id <= anchor:
        raise RuntimeError('Recovery message must follow the previous publication')
    ids = [recover_id] if recover_id is not None else range(anchor + 1, anchor + 201)
    matches = []
    for start in range(0, len(ids), 50):
        for message in app.get_messages(chat.id, list(ids[start:start + 50])):
            if content.matches(message) and message.date.timestamp() >= int(attempt):
                matches.append(message.id)
    if len(matches) > 1:
        raise RuntimeError('Multiple matching posts found. Rerun with --recover-id to identify the receipt')
    return matches[0] if matches else None


def publish(app, chat, db, key, contents, *, after=None, debug=False,
            recover_id=None, confirm_not_posted=False):
    from pyrogram.enums import ParseMode
    from pyrogram.errors import RPCError

    digest = sha256('\0'.join(content.html for content in contents.values()).encode()).hexdigest()
    edition = db.execute('SELECT * FROM setup_editions WHERE key=?', (key,)).fetchone()
    if not edition:
        if after is None or after < 1:
            raise RuntimeError('Use --after with an existing Telegram message ID for the first run')
        anchor = app.get_messages(chat.id, after)
        if anchor.empty:
            raise RuntimeError('The --after message does not exist in this channel')
        with db:
            db.execute('INSERT INTO setup_editions (key, anchor, digest) VALUES (?, ?, ?)',
                       (key, after, digest))
        edition = db.execute('SELECT * FROM setup_editions WHERE key=?', (key,)).fetchone()
    if digest != edition['digest']:
        raise RuntimeError('This edition has different guide text. Choose a new edition to publish revised text')

    ids = {}
    anchor = edition['anchor']
    for slot, content in contents.items():
        row = db.execute('SELECT * FROM setup_posts WHERE edition=? AND slot=?', (key, slot)).fetchone()
        if row and row['message_id'] is None:
            recovered = find_pending(app, chat, anchor, row['attempted_at'], content, recover_id)
            if recovered is not None:
                remember_message(db, key, slot, recovered)
                ids[slot] = anchor = recovered
                print(f'Recovered {slot} · {recovered}', flush=True)
                recover_id = None
                continue
            if not confirm_not_posted:
                raise RuntimeError(f'{slot} has an unconfirmed send. Inspect Telegram before retrying')
            confirm_not_posted = False
        elif row:
            ids[slot] = anchor = row['message_id']
            continue

        with db:
            db.execute('INSERT OR REPLACE INTO setup_posts (edition, slot, attempted_at) VALUES (?, ?, ?)',
                       (key, slot, datetime.now(timezone.utc).timestamp()))
        try:
            sent = app.send_message(chat.id, content.html, parse_mode=ParseMode.HTML,
                                    disable_notification=True, disable_web_page_preview=True)
        except RPCError as exc:
            # Clear a reservation only for explicit rejections. An unknown outcome is reconciled on resume.
            if getattr(exc, 'CODE', None) in (400, 401, 403, 420, 429) and exc.ID != 'RANDOM_ID_DUPLICATE':
                with db:
                    db.execute('DELETE FROM setup_posts WHERE edition=? AND slot=?', (key, slot))
            raise
        remember_message(db, key, slot, sent.id)
        ids[slot] = anchor = sent.id
        print(f'Published {slot} · {sent.id}', flush=True)

    base = f'https://t.me/{chat.username}'
    links = ' · '.join(f'<a href="{base}/{ids[lang]}">{name}</a>' for lang, name in LANGUAGES.items())
    menu = Content(contents['menu'].html.replace(MENU, links))
    messages = app.get_messages(chat.id, list(ids.values()))
    for slot, message in zip(ids, messages):
        if slot == 'menu':
            continue
        if not contents[slot].matches(message):
            raise RuntimeError(f'The saved {slot} post is missing or differs from this edition')
    finished_button_menu = edition['finished'] and not debug and matches_button_menu(messages[0], menu.links)
    if not menu.matches(messages[0]) and not finished_button_menu:
        if edition['finished'] or not contents['menu'].matches(messages[0]):
            raise RuntimeError('The saved START HERE post is missing or differs from this edition')
        app.edit_message_text(chat.id, ids['menu'], menu.html, parse_mode=ParseMode.HTML,
                              disable_web_page_preview=True)
        if not menu.matches(app.get_messages(chat.id, ids['menu'])):
            raise RuntimeError('Could not verify the START HERE links')

    if not debug and not edition['finished']:
        pinned = app.get_chat(chat.id).pinned_message
        if not pinned or pinned.id != ids['menu']:
            try:
                app.pin_chat_message(chat.id, ids['menu'], disable_notification=True)
            except RPCError as exc:
                if getattr(exc, 'ID', None) in ('CHAT_ADMIN_REQUIRED', 'CHAT_WRITE_FORBIDDEN'):
                    raise RuntimeError(
                        f'{base}/{ids["menu"]} is published. Enable Edit Messages for the bot '
                        'and rerun this edition to finish pinning'
                    ) from exc
                raise
        pinned = app.get_chat(chat.id).pinned_message
        if not pinned or pinned.id != ids['menu']:
            raise RuntimeError('Could not verify the START HERE pin')
    with db:
        db.execute('UPDATE setup_editions SET finished=1 WHERE key=?', (key,))
    return f'{base}/{ids["menu"]}'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('transport', choices=CHANNELS)
    parser.add_argument('--edition', default='v1', help='Use a new label only to publish a new edition.')
    parser.add_argument('--after', type=int, help='Recent channel message ID, required on the first run.')
    parser.add_argument('--debug', action='store_true', help='Send to the debug channel without pinning.')
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument('--recover-id', type=int, help='Existing message ID for an unconfirmed send.')
    recovery.add_argument('--confirm-not-posted', action='store_true',
                          help='Retry one unconfirmed send after inspecting the channel and confirming its absence.')
    args = parser.parse_args()

    from pyrogram import Client
    from pyrogram.enums import ChatType
    from utils import config

    target = DEBUG_CHANNEL if args.debug else CHANNELS[args.transport]
    key = f'{target}:{args.transport}:{args.edition}'
    with open_state(STATE_PATH) as db, Client(config.bot_session_name, workdir=str(ROOT),
                                             no_updates=True, sleep_threshold=60) as app:
        chat = app.get_chat('@' + target)
        if chat.type != ChatType.CHANNEL or (chat.username or '').casefold() != target:
            raise RuntimeError('The Telegram destination did not match the selected channel')
        if not args.debug:
            configured = config.obfs_channel if args.transport == 'obfs4' else config.vanilla_channel
            if str(configured).casefold() not in {f'@{target}', str(chat.id)}:
                raise RuntimeError('The destination does not match the configured public channel')
            member = app.get_chat_member(chat.id, 'me')
            rights = member.privileges
            if not rights or not rights.can_post_messages:
                raise RuntimeError('The bot needs permission to post in this channel')
        print(publish(app, chat, db, key, content_for(args.transport, args.debug),
                      after=args.after, debug=args.debug, recover_id=args.recover_id,
                      confirm_not_posted=args.confirm_not_posted))


if __name__ == '__main__':
    main()
