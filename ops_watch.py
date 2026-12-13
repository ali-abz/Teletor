"""Record scheduled Teletor runs and deliver alerts to the debug channel."""
import argparse
from fcntl import flock, LOCK_EX, LOCK_NB
import logging
from pathlib import Path
import sqlite3
import subprocess

from utils.bridge_db import DEFAULT_DB_PATH
from utils import ops_alerts
from utils.telegram_api import telegram

logger = logging.getLogger(__name__)


def run_job(slug, command):
    run_id = None
    try:
        with ops_alerts.open_state() as db:
            run_id = ops_alerts.start_job(db, slug, ops_alerts.utc_now())
    except (OSError, sqlite3.Error) as exc:
        logger.error('Cannot record start of %s (%s)', slug, type(exc).__name__)
    try:
        status = subprocess.call(command)
    except OSError as exc:
        status = 127
        logger.error('Cannot start %s (%s)', slug, type(exc).__name__)
    if run_id is not None:
        try:
            with ops_alerts.open_state() as db:
                ops_alerts.finish_job(db, run_id, status, ops_alerts.utc_now())
        except (OSError, sqlite3.Error) as exc:
            logger.error('Cannot record completion of %s (%s)', slug, type(exc).__name__)
    return 128 - status if status < 0 else status


def debug_sender(token):
    def send(method, payload):
        return telegram(token, method, payload)

    target = ops_alerts.DEBUG_CHANNEL
    chat = send('getChat', {'chat_id': f'@{target}'})
    if chat.get('username', '').casefold() != target or chat.get('type') != 'channel':
        raise RuntimeError('Telegram did not resolve the expected debug channel')
    return chat['id'], send


def check():
    from utils import config

    lock_path = ops_alerts.STATE.with_name(ops_alerts.STATE.name + '-lock')
    with lock_path.open('a') as lock:
        try:
            flock(lock, LOCK_EX | LOCK_NB)
        except BlockingIOError:
            return
        with ops_alerts.open_state() as db:
            path = Path(getattr(config, 'bridge_db_path', DEFAULT_DB_PATH))
            now = ops_alerts.utc_now()
            ops_alerts.observe(db, path, ops_alerts.WEEKLY_STATE, now)
            if db.execute("SELECT 1 FROM notices WHERE state IN ('queued','sending') LIMIT 1").fetchone():
                chat_id, send = debug_sender(config.bot_token)
                ops_alerts.deliver(db, chat_id, send, now=now)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='operation', required=True)
    job = sub.add_parser('run', help='Record the status of one scheduled command.')
    job.add_argument('job', choices=ops_alerts.JOBS)
    job.add_argument('command', nargs=argparse.REMAINDER)
    sub.add_parser('check', help='Check for incidents and deliver notifications.')
    init = sub.add_parser('init', help='Start monitoring from the current time without sending alerts.')
    init.add_argument('--job', action='append', choices=ops_alerts.JOBS, default=[])
    args = parser.parse_args()
    if args.operation == 'run':
        command = args.command[1:] if args.command[:1] == ['--'] else args.command
        if not command:
            parser.error('run requires a command after the job name')
        return run_job(args.job, command)
    if args.operation == 'init':
        now = ops_alerts.utc_now()
        with ops_alerts.open_state(now=now) as db, db:
            db.executemany('INSERT OR IGNORE INTO settings VALUES (?,?)',
                           ((f'enabled:{job}', ops_alerts.timestamp(now)) for job in args.job))
    else:
        check()


if __name__ == '__main__':
    raise SystemExit(main())
