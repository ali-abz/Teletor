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


def send_all():
    for acc in all_accounts:
        acc.send()


def receive_all(database):
    reply_address = getattr(config, 'bridge_reply_address', BRIDGE_ADDRESS)
    for transport, accounts in (('obfs4', obfs_accounts), ('vanilla', vanilla_accounts)):
        # Drain any pre-upgrade spool files before reading new replies directly.
        directories = getattr(config, f'{transport}_dirs', None)
        if directories:
            extract_bridges.extract_from_directory(database, directories, transport)

        seen_keys = database.seen_mail_keys(transport)
        replies = {}
        for acc in accounts:
            for key, body in acc.receive(transport, seen_keys, reply_address):
                replies[key] = body
                seen_keys.add(key)
        database.ingest_email_batch(transport, replies.items())


def broadcast_all(database):
    try:
        broadcast.send_to_telegram(database, 'obfs4', config.obfs_channel)
    finally:
        broadcast.send_to_telegram(database, 'vanilla', config.vanilla_channel)


if __name__ == "__main__":
    database = BridgeDatabase(getattr(config, 'bridge_db_path', DEFAULT_DB_PATH))
    send_all()
    receive_all(database)
    broadcast_all(database)
