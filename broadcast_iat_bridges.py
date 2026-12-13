"""Publish the obfs4 weekly roundup and its separate donation message."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from utils.bridge_db import DEFAULT_DB_PATH
from utils.weekly_roundup import CHANNEL, render_donation, render_weekly, snapshot

DEBUG_CHANNEL = 'teletor_debug_channel'
STATE_PATH = DEFAULT_DB_PATH.with_name('weekly_roundup.sqlite3')


class TelegramRejected(RuntimeError):
    """Telegram explicitly rejected the request."""


def telegram(token, method, payload):
    request = Request(f'https://api.telegram.org/bot{token}/{method}',
                      json.dumps(payload).encode('utf-8'), {'Content-Type': 'application/json'})
    for attempt in range(2):
        try:
            with urlopen(request, timeout=20) as response:
                result = json.load(response)
        except HTTPError as exc:
            # Never include the request URL, which contains the token.
            if exc.code == 429 and attempt == 0:
                try:
                    wait = json.load(exc).get('parameters', {}).get('retry_after')
                except ValueError:
                    wait = None
                if type(wait) is int and 0 < wait <= 30:
                    sleep(wait + 1)
                    continue
            if exc.code in (400, 401, 403, 404, 429):
                raise TelegramRejected(f'Telegram rejected {method} (HTTP {exc.code})') from None
            raise RuntimeError(f'{method} had an unconfirmed response (HTTP {exc.code})') from None
        except (URLError, TimeoutError, ValueError):
            raise RuntimeError(f'{method} had an unconfirmed response') from None
        if not result.get('ok'):
            raise RuntimeError(f'{method} had an unconfirmed response')
        return result['result']


def send_once(db, week, chat_id, kind, html, send):
    key = (week, chat_id, kind)
    with db:
        reserved = db.execute('INSERT OR IGNORE INTO receipts (week,chat_id,kind) VALUES (?,?,?)', key).rowcount
    if not reserved:
        message_id, = db.execute(
            'SELECT message_id FROM receipts WHERE week=? AND chat_id=? AND kind=?', key
        ).fetchone()
        if message_id is None:
            raise RuntimeError(f'{kind} has an unconfirmed send for {week}. Check Telegram before retrying.')
        return message_id
    try:
        result = send('sendRichMessage', {
            'chat_id': chat_id,
            'rich_message': {'html': html},
            'disable_notification': True,
        })
    except TelegramRejected:
        with db:
            db.execute('DELETE FROM receipts WHERE week=? AND chat_id=? AND kind=?', key)
        raise
    message_id = result['message_id']
    if result['chat']['id'] != chat_id:
        raise RuntimeError('Telegram returned a different chat for the published message')
    with db:
        db.execute('UPDATE receipts SET message_id=? WHERE week=? AND chat_id=? AND kind=?',
                   (message_id, *key))
    return message_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--debug', action='store_true', help='Publish to the debug channel only.')
    parser.add_argument('--db', type=Path, help='Read a copy of the bridge database.')
    parser.add_argument('--state', type=Path, default=STATE_PATH, help='Use a separate delivery receipt database.')
    args = parser.parse_args()
    if not args.debug and (args.db is not None or args.state != STATE_PATH):
        parser.error('Database overrides are for debug runs only.')

    from utils import config

    now = datetime.now(timezone.utc)
    data = snapshot(args.db or Path(getattr(config, 'bridge_db_path', DEFAULT_DB_PATH)), now)
    if not data or not data[1]['total']:
        print('No recent obfs4 batch to include in this week’s roundup.')
        return
    target = DEBUG_CHANNEL if args.debug else CHANNEL
    week = (now.date() - timedelta(days=now.weekday())).isoformat()

    def send(method, payload):
        return telegram(config.bot_token, method, payload)

    chat = send('getChat', {'chat_id': f'@{target}'})
    if chat.get('username', '').casefold() != target or chat['type'] != 'channel':
        raise RuntimeError('Telegram destination does not match the selected channel')
    if not args.debug and str(config.obfs_channel).casefold() not in {f'@{target}', str(chat['id'])}:
        raise RuntimeError('Telegram destination does not match the configured obfs4 channel')

    args.state.touch(mode=0o600, exist_ok=True)
    with sqlite3.connect(args.state) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                       week TEXT NOT NULL, chat_id INTEGER NOT NULL, kind TEXT NOT NULL,
                       message_id INTEGER, PRIMARY KEY (week, chat_id, kind))""")
        for kind, body in (
            ('roundup', render_weekly(data, now, debug=args.debug)),
            ('donation', render_donation(debug=args.debug)),
        ):
            message_id = send_once(db, week, chat['id'], kind, body, send)
            print(f'https://t.me/{target}/{message_id}', flush=True)


if __name__ == '__main__':
    main()
