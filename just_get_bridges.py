from utils import account
from utils import config
from utils import extract_bridges
from utils import broadcast

# init email accounts
obfs1 = account.Account(**config.obfs4_1)
obfs2 = account.Account(**config.obfs4_2)
obfs3 = account.Account(**config.obfs4_3)
obfs_accounts = [obfs1, obfs2, obfs3]

vanilla1 = account.Account(**config.vanilla_1)
vanilla_accounts = [vanilla1]

all_accounts = [obfs1, obfs2, obfs3, vanilla1]


def send_all():
    for acc in all_accounts:
        acc.send()

if __name__ == "__main__":
    send_all()
