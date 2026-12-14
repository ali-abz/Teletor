import argparse
import imaplib
import logging
import sqlite3

from utils import account, broadcast, config, extract_bridges, ops_alerts, web_sources
from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH
from utils.email_exchange import BRIDGE_ADDRESS

# Initialize the configured request accounts by transport.
obfs_accounts = [
    account.Account(**account_config)
    for account_config in (config.obfs4_1, config.obfs4_2, config.obfs4_3)
]
vanilla_accounts = [account.Account(**config.vanilla_1)]
all_accounts = obfs_accounts + vanilla_accounts
logger = logging.getLogger(__name__)


def send_all():
    success = True
    for number, acc in enumerate(all_accounts, start=1):
        try:
            acc.send()
        except OSError as exc:
            logger.error('Request account %s failed (%s)', number, type(exc).__name__)
            success = False
    return success


def receive_all(database):
    reply_address = getattr(config, 'bridge_reply_address', BRIDGE_ADDRESS)
    success = True
    for transport, accounts in (('obfs4', obfs_accounts), ('vanilla', vanilla_accounts)):
        # Drain any pre-upgrade spool files before reading new replies directly.
        directories = getattr(config, f'{transport}_dirs', None)
        spool_count = extract_bridges.extract_from_directory(database, directories, transport) if directories else 0

        seen_keys = database.seen_mail_keys(transport)
        replies = {}
        mailbox_ok = True
        for number, acc in enumerate(accounts, start=1):
            try:
                for key, body in acc.receive(transport, seen_keys, reply_address):
                    replies[key] = body
                    seen_keys.add(key)
            except (OSError, imaplib.IMAP4.error, RuntimeError) as exc:
                logger.error('%s mailbox %s failed (%s)', transport, number, type(exc).__name__)
                mailbox_ok = False
        valid_count = database.ingest_email_batch(transport, replies.items())
        if transport == 'vanilla' and mailbox_ok:
            try:
                ops_alerts.record_vanilla(spool_count + valid_count)
            except (OSError, sqlite3.Error) as exc:
                logger.error('Could not record vanilla intake result (%s)', type(exc).__name__)
        success = success and mailbox_ok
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

    sent_requests = send_all()
    received_replies = receive_all(database)
    web_sources.collect_obfs4(database, getattr(config, 'obfs4_web_interval_hours', 24))
    broadcast_all(database)
    return 0 if sent_requests and received_replies else 1


if __name__ == "__main__":
    raise SystemExit(main())
