from .email_exchange import receive_bridge_replies, send_mail


class Account:
    def __init__(self, username, password, msg, directories=None):
        self.username = username
        self.password = password
        self.msg = msg

    def send(self):
        send_mail(self.username, self.password, self.msg)

    def receive(self, transport, seen_keys, reply_address):
        return receive_bridge_replies(self.username, self.password, transport, seen_keys, reply_address)
