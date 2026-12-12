import argparse
import imaplib
import logging

from utils import account, broadcast, config, extract_bridges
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
        if directories:
            extract_bridges.extract_from_directory(database, directories, transport)

        seen_keys = database.seen_mail_keys(transport)
        replies = {}
        for number, acc in enumerate(accounts, start=1):
            try:
                for key, body in acc.receive(transport, seen_keys, reply_address):
                    replies[key] = body
                    seen_keys.add(key)
            except (OSError, imaplib.IMAP4.error, RuntimeError) as exc:
                logger.error('%s mailbox %s failed (%s)', transport, number, type(exc).__name__)
                success = False
        database.ingest_email_batch(transport, replies.items())
    return success


def broadcast_all(database, *, retries_only=False):
    try:
        broadcast.send_to_telegram(database, 'obfs4', config.obfs_channel, retries_only=retries_only)
    finally:
        broadcast.send_to_telegram(database, 'vanilla', config.vanilla_channel, retries_only=retries_only)


def main():
    parser = argparse.ArgumentParser(description='Request and publish Tor bridge batches.')
    parser.add_argument('--retry-deliveries', action='store_true',
                        help='Publish only due retries for batches that have had a send attempt.')
    args = parser.parse_args()
    database = BridgeDatabase(getattr(config, 'bridge_db_path', DEFAULT_DB_PATH))
    if args.retry_deliveries:
        broadcast_all(database, retries_only=True)
        return 0

    sent_requests = send_all()
    received_replies = receive_all(database)
    broadcast_all(database)
    return 0 if sent_requests and received_replies else 1


if __name__ == "__main__":
    raise SystemExit(main())
