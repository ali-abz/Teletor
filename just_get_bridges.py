"""Send bridge requests without fetching mail or publishing."""
from run import send_all
from utils import config
from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH


if __name__ == '__main__':
    database = BridgeDatabase(getattr(config, 'bridge_db_path', DEFAULT_DB_PATH))
    raise SystemExit(0 if send_all(database) else 1)
