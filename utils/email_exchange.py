"""Send bridge requests and read replies from Gmail."""
import email
import hashlib
import imaplib
import smtplib
import ssl
from email import policy
from email.utils import parseaddr
from time import sleep


BRIDGE_ADDRESS = 'bridges@torproject.org'


def send_mail(username, password, msg):
    """Send an email to the Tor Project bridge distributor."""
    with smtplib.SMTP('smtp.gmail.com', 587, timeout=30) as server:
        server.ehlo()
        server.starttls(context=ssl.create_default_context())
        server.ehlo()
        server.login(username, password)
        server.sendmail(username, [BRIDGE_ADDRESS], msg)
    sleep(5)


def _require_ok(result, action):
    status, data = result
    if status != 'OK':
        raise RuntimeError(f'IMAP could not {action}')
    return data


def _reply_body(message):
    parts = (
        part.get_content() for part in message.walk()
        if part.get_content_type() == 'text/plain' and part.get_content_disposition() != 'attachment'
    )
    return '\n'.join(parts)


def receive_bridge_replies(username, password, transport, seen_keys, reply_address=BRIDGE_ADDRESS):
    """Yield stable source keys and plain text from new, matching replies."""
    with imaplib.IMAP4_SSL('imap.gmail.com', ssl_context=ssl.create_default_context(), timeout=30) as mail:
        _require_ok(mail.login(username, password), 'log in')
        _require_ok(mail.select('INBOX', readonly=True), 'open the inbox')
        _, uidvalidity = mail.response('UIDVALIDITY')
        if not uidvalidity or not uidvalidity[0]:
            raise RuntimeError('IMAP inbox did not provide UIDVALIDITY')
        mailbox = hashlib.sha256(username.lower().encode()).hexdigest()
        prefix = f'imap:{transport}:{mailbox}:{uidvalidity[0].decode("ascii")}:'
        uids = _require_ok(mail.uid('SEARCH', None, 'FROM', reply_address), 'find bridge replies')

        for uid in b' '.join(value for value in uids if value).split():
            key = prefix + uid.decode('ascii')
            if key in seen_keys:
                continue
            response = _require_ok(mail.uid('FETCH', uid, '(BODY.PEEK[])'), 'fetch a bridge reply')
            raw = next((item[1] for item in response if isinstance(item, tuple)), None)
            if raw is None:
                continue  # the reply was removed between search and fetch
            message = email.message_from_bytes(raw, policy=policy.default)
            if parseaddr(message.get('From', ''))[1].casefold() == reply_address.casefold():
                yield key, _reply_body(message)
