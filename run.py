from pathlib import Path

from utils import account, broadcast, config, extract_bridges
from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH

# init email accounts
obfs_accounts = [
    account.Account(**account_config)
    for account_config in (config.obfs4_1, config.obfs4_2, config.obfs4_3)
]
vanilla_accounts = [account.Account(**config.vanilla_1)]
all_accounts = obfs_accounts + vanilla_accounts


def send_all():
    for acc in all_accounts:
        acc.send()


def recieve_all():
    for acc in all_accounts:
        Path(acc.new_emails_dir).mkdir(parents=True, exist_ok=True)
        acc.receive()


def extract_all(database):
    extract_bridges.extract_from_directory(database, config.obfs4_dirs, 'obfs4')
    extract_bridges.extract_from_directory(database, config.vanilla_dirs, 'vanilla')


def broadcast_all(database):
    try:
        broadcast.send_to_telegram(database, 'obfs4', config.obfs_channel)
    finally:
        broadcast.send_to_telegram(database, 'vanilla', config.vanilla_channel)


if __name__ == "__main__":
    database = BridgeDatabase(getattr(config, 'bridge_db_path', DEFAULT_DB_PATH))
    send_all()
    recieve_all()
    extract_all(database)
    broadcast_all(database)
