"""Read Telegram growth counters and send the private weekly summary."""
import argparse
from contextlib import contextmanager, closing
from datetime import date, datetime, timedelta, timezone
from fcntl import flock, LOCK_EX, LOCK_NB
import logging
from pathlib import Path
import sqlite3
import tempfile

from utils.bridge_db import DEFAULT_DB_PATH
from utils import channel_metrics as metrics
from utils.ops_alerts import DEBUG_CHANNEL
from utils.telegram_api import TelegramRejected, telegram

ROOT = DEFAULT_DB_PATH.parent
STATE = ROOT / 'channel_stats.sqlite3'
logger = logging.getLogger(__name__)


def utc_now():
    return datetime.now(timezone.utc)


@contextmanager
def reader(config):
    """Use a private throwaway copy of the publisher's session to avoid session DB contention."""
    from pyrogram import Client

    session = (ROOT / (config.bot_session_name + '.session')).resolve()
    with tempfile.TemporaryDirectory() as workdir:
        with metrics.readonly(session) as source, closing(sqlite3.connect(Path(workdir) / 'metrics.session')) as scratch:
            source.backup(scratch)
        with Client('metrics', workdir=workdir, no_updates=True) as app:
            yield app


def collect(db, config, bridge_db, source_dir):
    from pyrogram.errors import RPCError

    success = True
    with reader(config) as app:
        for transport, name in metrics.CHANNELS.items():
            try:
                chat = app.get_chat('@'+name)
                configured = config.obfs_channel if transport == 'obfs4' else config.vanilla_channel
                if (chat.username or '').casefold() != name or str(configured).casefold() not in {
                    '@'+name, str(chat.id)
                }:
                    raise RuntimeError('Telegram channel configuration does not match the metrics source.')
                metrics.member_count(db, app, name, chat.id, utc_now)
                posts = metrics.due_posts(db,transport,chat.id,source_dir,bridge_db,utc_now())
                metrics.capture_posts(db,app,chat.id,posts,utc_now)
            except (RPCError, OSError, sqlite3.Error) as exc:
                logger.error('Could not collect stats for @%s (%s)',name,type(exc).__name__)
                success = False
    return 0 if success else 1


def send_summary(db, now, token, *, preview=False, bridge_db=None, source_dir=None):
    week = metrics.week_dates(now)[1].isoformat()
    row = db.execute('SELECT message_id FROM weekly_summaries WHERE week_end=?', (week,)).fetchone()
    if row:
        if row[0] is None:
            raise RuntimeError('This summary has an unconfirmed send. Check the debug channel before retrying.')
        return row[0]
    chat = telegram(token,'getChat',{'chat_id':f'@{DEBUG_CHANNEL}'})
    if chat.get('username','').casefold()!=DEBUG_CHANNEL or chat.get('type')!='channel':
        raise RuntimeError('Telegram did not resolve the expected debug channel.')
    receipts = []
    if source_dir is not None and (source_dir / 'weekly_roundup.sqlite3').is_file():
        obfs4 = metrics.CHANNELS['obfs4']
        feed = telegram(token, 'getChat', {'chat_id': f'@{obfs4}'})
        if feed.get('username', '').casefold() != obfs4 or feed.get('type') != 'channel':
            raise RuntimeError('Telegram did not resolve the expected obfs4 channel.')
        receipts = metrics.weekly_receipts(source_dir, feed['id'], metrics.timestamp(now - timedelta(days=31)))
    text = metrics.weekly_summary(db, now, preview=preview, bridge_db=bridge_db, receipts=receipts)
    with db:
        db.execute('INSERT INTO weekly_summaries (week_end) VALUES (?)', (week,))
    try:
        posted = telegram(token,'sendMessage',{
            'chat_id':chat['id'], 'text':text, 'disable_notification':True,
        })
    except TelegramRejected:
        with db:
            db.execute('DELETE FROM weekly_summaries WHERE week_end=?',(week,))
        raise
    if posted['chat']['id'] != chat['id']:
        raise RuntimeError('Telegram returned a different summary destination.')
    with db:
        db.execute('UPDATE weekly_summaries SET message_id=? WHERE week_end=?',(posted['message_id'],week))
    return posted['message_id']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('collect','preview','report','record-trust'))
    parser.add_argument('--state',type=Path,default=STATE,help='Git-ignored metrics database.')
    parser.add_argument('--db',type=Path,help='Read a copy of the bridge database.')
    parser.add_argument('--receipts',type=Path,default=ROOT,help='Read setup and roundup receipts from this directory.')
    parser.add_argument('--test',action='store_true',help='Label a summary sent from a separate test database.')
    parser.add_argument('--channel', choices=metrics.CHANNELS.values(), help='Channel for a manual admin stats entry.')
    parser.add_argument('--week-start', type=date.fromisoformat, help='Monday date for a manual admin stats entry.')
    parser.add_argument('--leaves', type=int, help='Admin-reported leaves for the week.')
    parser.add_argument('--mutes', type=int, help='Admin-reported mutes for the week.')
    args = parser.parse_args()
    if args.test and args.state.resolve()==STATE.resolve():
        parser.error('Use a separate --state database for test reports.')
    trust_args = (args.channel, args.week_start, args.leaves, args.mutes)
    if args.action == 'record-trust':
        if any(value is None for value in trust_args):
            parser.error('record-trust requires --channel, --week-start, --leaves and --mutes.')
        if args.week_start.weekday() or args.week_start >= metrics.week_dates(utc_now())[1] or min(args.leaves, args.mutes) < 0:
            parser.error('Use a completed Monday–Sunday week and nonnegative counts.')
    elif any(value is not None for value in trust_args):
        parser.error('Manual admin stats options require record-trust.')
    with args.state.with_name(args.state.name+'-lock').open('a') as lock:
        try:
            flock(lock,LOCK_EX|LOCK_NB)
        except BlockingIOError:
            return 0
        with metrics.open_metrics(args.state) as db:
            if args.action == 'record-trust':
                metrics.record_trust(db, *trust_args)
                return 0
            if args.action=='preview':
                print(metrics.weekly_summary(db, utc_now(), preview=args.test, bridge_db=args.db))
                return 0
            from utils import config
            bridge_db = args.db or Path(getattr(config, 'bridge_db_path', DEFAULT_DB_PATH))
            if args.action=='collect':
                return collect(db, config, bridge_db, args.receipts)
            msg_id = send_summary(db, utc_now(), config.bot_token, preview=args.test,
                                  bridge_db=bridge_db, source_dir=args.receipts)
            print(f'https://t.me/{DEBUG_CHANNEL}/{msg_id}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
