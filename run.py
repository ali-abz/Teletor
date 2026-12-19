import argparse
import imaplib
import logging
import sqlite3
from contextlib import ExitStack

from utils import account, broadcast, config, ops_alerts, web_sources
from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH
from utils.email_exchange import BRIDGE_ADDRESS, BRIDGE_COMMANDS, move_replies_to_trash, receive_bridge_replies

# Keep the existing private configuration slots and use every distinct address for both types.
all_accounts = {}
for settings in (config.obfs4_1, config.obfs4_2, config.obfs4_3, config.vanilla_1):
    all_accounts.setdefault(settings['username'].casefold(), account.Account(**settings))
logger = logging.getLogger(__name__)


def send_all(database):
    success = True
    for number, acc in enumerate(all_accounts.values(), start=1):
        for transport in BRIDGE_COMMANDS:
            try:
                acc.send(database, transport)
            except OSError as exc:
                logger.error('%s request account %s failed (%s)', transport, number, type(exc).__name__)
                success = False
    return success


def receive_all(database, *, trash=True):
    reply_address = getattr(config, 'bridge_reply_address', BRIDGE_ADDRESS)
    success = True
    mailbox_results = []
    replies = {transport: [] for transport in BRIDGE_COMMANDS}
    with ExitStack() as stack:
        for number, acc in enumerate(all_accounts.values(), start=1):
            try:
                mail = stack.enter_context(acc.open_mailbox())
                uidvalidity, matched = receive_bridge_replies(mail, database, acc.username, reply_address)
                for reply in matched:
                    replies[reply.transport].append((reply.source_key, reply.body))
                mailbox_results.append((number, mail, uidvalidity, matched))
            except (OSError, imaplib.IMAP4.error, RuntimeError) as exc:
                logger.error('Mailbox %s failed (%s)', number, type(exc).__name__)
                success = False
        saved = {transport: database.ingest_email_batch(transport, items) for transport, items in replies.items()}
        if success and trash:
            try:
                ops_alerts.record_vanilla(saved['vanilla'])
            except (OSError, sqlite3.Error) as exc:
                logger.error('Could not record vanilla intake result (%s)', type(exc).__name__)
        if trash:
            # A failed move leaves a saved reply in the inbox for an idempotent retry.
            for number, mail, uidvalidity, matched in mailbox_results:
                try:
                    move_replies_to_trash(mail, uidvalidity, matched)
                except RuntimeError as exc:
                    logger.warning('Mailbox %s cleanup deferred: %s', number, exc)
                except (OSError, imaplib.IMAP4.error) as exc:
                    logger.warning('Mailbox %s cleanup deferred (%s)', number, type(exc).__name__)
    return success


def broadcast_all(database, *, retries_only=False):
    try:
        broadcast.send_to_telegram(database, 'obfs4', config.obfs_channel, retries_only=retries_only)
    finally:
        broadcast.send_to_telegram(database, 'vanilla', config.vanilla_channel, retries_only=retries_only)


def main():
    parser = argparse.ArgumentParser(description='Request and publish Tor bridge batches.')
    parser.add_argument('--retry-deliveries', action='store_true',
                        help='Publish due Telegram retries and finish batches already waiting on health checks.')
    args = parser.parse_args()
    database = BridgeDatabase(getattr(config, 'bridge_db_path', DEFAULT_DB_PATH))
    if args.retry_deliveries:
        broadcast_all(database, retries_only=True)
        return 0

    sent_requests = send_all(database)
    received_replies = receive_all(database)
    web_sources.collect_obfs4(database, getattr(config, 'obfs4_web_interval_hours', 24))
    broadcast_all(database)
    return 0 if sent_requests and received_replies else 1


if __name__ == "__main__":
    raise SystemExit(main())
