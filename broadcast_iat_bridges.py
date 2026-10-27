from utils import config
from utils import broadcast
import pathlib
import datetime


abort_sending_on_empty = False
TIME_DELTA = 7


def get_file_names_and_dates(read_from: str):
    addressed = candid_date = sorted(vpn_path.iterdir())
    date_strings = [x.name for x in addressed]
    dates_listed = [list(map(int, x.split('-'))) for x in date_strings]
    parsed_dates = [datetime.datetime(*x) for x in dates_listed]
    all_dates = list(zip(addressed, date_strings, dates_listed, parsed_dates))
    return all_dates


def get_recent_files_names(read_from: str, days: int):
    all_dates = get_file_names_and_dates(read_from)
    current_time = datetime.datetime.now()
    days_delta = datetime.timedelta(days=days)
    target_time = current_time - days_delta
    print(f'current_time: {current_time}')
    print(f'days_delta: {days_delta}')
    print(f'target_time: {target_time}')
    valid_dates = [x[0] for x in all_dates if target_time <= x[3]]
    print(f'found {len(valid_dates)} valid files')
    return valid_dates


def read_and_get_iat_bridges(file_address):
    with open(file_address, 'r') as f:
        text = f.read()
    bridges = text.strip().split('\n')
    bridges = [x for x in bridges if x != '']  # remove empty lines
    bridges = [x for x in bridges if x.startswith('obfs4 ')]  # just in case, lazy programming here
    iat1 = [x for x in bridges if x.endswith('iat-mode=1')]
    iat2 = [x for x in bridges if x.endswith('iat-mode=2')]
    ssl = [x for x in bridges if ':443 ' in x]
    http = [x for x in bridges if ':80 ' in x]
    return iat1, iat2, ssl, http


def create_message(current_files):
    iat_bridges_1, iat_bridges_2, web_80, web_443 = [], [], [], []
    for file_address in current_files:
        iat1, iat2, ssl, http = read_and_get_iat_bridges(file_address)
        iat_bridges_1.extend(iat1)
        iat_bridges_2.extend(iat2)
        web_443.extend(ssl)
        web_80.extend(http)

    # remove duplicated bridges
    iat_bridges_1 = list(set(iat_bridges_1))
    iat_bridges_2 = list(set(iat_bridges_2))
    web_443 = list(set(web_443))
    web_80 = list(set(web_80))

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
    vpn_path = pathlib.Path(config.obfs4_sent)
    current_files = get_recent_files_names(vpn_path, TIME_DELTA)
    msg = create_message(current_files)
    for m in msg:
        print(m)
        broadcast.broadcast_message(m, config.obfs_channel)
    # broadcast.broadcast_message(msg, config.obfs_channel)
