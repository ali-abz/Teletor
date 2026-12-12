import datetime

from utils import broadcast, config
from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH


abort_sending_on_empty = False
TIME_DELTA = 7


def create_message(bridges):
    iat_bridges_1 = [bridge['line'] for bridge in bridges if bridge['iat_mode'] == 1]
    iat_bridges_2 = [bridge['line'] for bridge in bridges if bridge['iat_mode'] == 2]
    web_80 = [bridge['line'] for bridge in bridges if bridge['port'] == 80]
    web_443 = [bridge['line'] for bridge in bridges if bridge['port'] == 443]

    # stop if all lists are empty.
    if iat_bridges_1 == [] and iat_bridges_2 == [] and web_443 == [] and web_80 == [] and abort_sending_on_empty is True:
        print('aborting. no new bridges found!')
        exit()

    # message 1 (iat non zero)
    message = 'Selected bridges of past week.\n\n'

    # iat2
    message += 'Bridges with iat=2 ending:\n'
    if iat_bridges_2 == []:
        iat2_string = 'No iat=2 bridges sent in past week!'
    else:
        iat2_string = '\n'.join(iat_bridges_2)
        iat2_string = f"```iat=2\n{iat2_string}```"
    message += iat2_string + '\n\n'

    # iat1
    message += 'Bridges with iat=1 ending:\n'
    if iat_bridges_1 == []:
        iat1_string = 'No iat=1 bridges sent in past week!'
    else:
        iat1_string = '\n'.join(iat_bridges_1)
        iat1_string = f"```iat=1\n{iat1_string}```"
    message += iat1_string
    # 80 ports
    web_80_string = '\n\nBridges with 80 ports:\n'
    if web_80 == []:
        web_80_string += 'no bridges with 80 ports sent in past week!'
    else:
        web_80 = '\n'.join(web_80)
        web_80_string += f"```port:80\n{web_80}```"
    message += web_80_string

    # 443 ports
    web_443_string = '\n\nBridges with 443 ports:\n'
    if web_443 == []:
        web_443_string += 'no bridges with 443 ports sent in past week!'
    else:
        web_443 = '\n'.join(web_443)
        web_443_string += f"```port:443\n{web_443}```"
    message += web_443_string

    # donations
    donation_footnote = 'You can help our channel by making a small donation. We appriciate any amount of donation.\n\n'
    donation_footnote += 'BTC:\n`bc1qmf53ajkcz3se42am49xq5xduvhzjaaajj933n2`\n\n' 
    donation_footnote += 'Doge:\n`DEBmVQwukD2kQfvHtymUeNWQuaFXtsKcDQ`\n\n'
    donation_footnote += 'XMRT:\n`0xe82e96E53894D6fB338ddcb7684DF92700A8cc1e`\n\n'
    donation_footnote += 'XRP:\n`rQh1RsoKaqqRAV1QdcZ2XHuxYW4ZNd1XXg`\n\n'
    donation_footnote += 'SOL:\n`3J5Uc1eDFV1CmCBn2JQYSSt1SXzmrYJzvVh7LQwFRAHF`\n\n'
    donation_footnote += 'LTC:\n`ltc1q7y64hh8fge0r7clcuhru0lanuw266lmsfzgqtv`\n\n'
    donation_footnote += 'Tron network (TRX and USDT):\n`TXjoR76t7XPqFAQwrZFDxZK74admWKh2pg`\n\n'
    donation_footnote += 'Ethereum and BNB network (ETH, BNB, USDT and Doge):\n`TXjoR76t7XPqFAQwrZFDxZK74admWKh2pg`'

    return message, donation_footnote


if __name__ == "__main__":
    database = BridgeDatabase(getattr(config, 'bridge_db_path', DEFAULT_DB_PATH))
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=TIME_DELTA)
    recent_bridges = database.published_bridges('obfs4', since=cutoff.isoformat(timespec='seconds'))
    for message in create_message(recent_bridges):
        print(message)
        broadcast.broadcast_message(message, config.obfs_channel)
