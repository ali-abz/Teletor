"""Write the latest published obfs4 bridges to the system Tor config."""
import argparse
from pathlib import Path

from utils import config
from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('count', nargs='?', default=30, type=int)
    args = parser.parse_args()
    if args.count < 1:
        parser.error('count must be positive')

    database = BridgeDatabase(getattr(config, 'bridge_db_path', DEFAULT_DB_PATH))
    bridges = database.published_bridges('obfs4', limit=args.count)
    if not bridges:
        parser.exit(1, 'No published obfs4 bridges found.\n')

    torrc = 'UseBridges 1\nClientTransportPlugin obfs4 exec /usr/bin/obfs4proxy\n'
    torrc += ''.join(f'Bridge {bridge["line"]}\n' for bridge in bridges)
    Path('/etc/tor/torrc').write_text(torrc, encoding='utf-8')
    print('Done.')


if __name__ == '__main__':
    main()
