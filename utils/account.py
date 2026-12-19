from .email_exchange import open_mailbox, send_request


class Account:
    def __init__(self, username, password, msg=None, directories=None):
        self.username = username
        self.password = password

    def send(self, database, transport):
        send_request(database, self.username, self.password, transport)

    def open_mailbox(self):
        return open_mailbox(self.username, self.password)
