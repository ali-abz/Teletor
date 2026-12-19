"""Send tracked bridge requests and move only validated replies to Gmail Trash."""

import email
import hashlib
import imaplib
import re
import smtplib
import ssl
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .extract_bridges import parse_bridge


BRIDGE_ADDRESS = 'bridges@torproject.org'
BRIDGE_COMMANDS = {'obfs4': 'get transport obfs4', 'vanilla': 'get transport vanilla'}
REPLY_HEADERS = '(BODY.PEEK[HEADER.FIELDS (FROM IN-REPLY-TO AUTHENTICATION-RESULTS)])'
MESSAGE_ID = re.compile(r'<[^<>\s]+>')
TRASH_LIST_ITEM = re.compile(rb'\(([^)]*)\) (?:"[^"\\]*"|NIL) ("(?:[^"\\]|\\.)*"|[^\s]+)$')


@dataclass(frozen=True)
class BridgeReply:
    uid: bytes
    transport: str
    source_key: str
    body: str


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def mailbox_key(username):
    return _digest(username.casefold())


def send_request(database, username, password, transport):
    """Record the request ID before sending so even quick replies can be matched."""
    msg = EmailMessage(policy=policy.SMTP)
    msg['From'] = username
    msg['To'] = BRIDGE_ADDRESS
    msg['Date'] = formatdate()
    msg['Message-ID'] = make_msgid(domain=username.rsplit('@', 1)[-1])
    msg.set_content(BRIDGE_COMMANDS[transport])
    database.record_email_request(_digest(str(msg['Message-ID'])), mailbox_key(username), transport)
    with smtplib.SMTP('smtp.gmail.com', 587, timeout=30) as server:
        server.ehlo()
        server.starttls(context=ssl.create_default_context())
        server.ehlo()
        server.login(username, password)
        server.send_message(msg)


def _require_ok(result, action):
    status, data = result
    if status != 'OK':
        raise RuntimeError(f'IMAP could not {action}')
    return data


@contextmanager
def open_mailbox(username, password):
    with imaplib.IMAP4_SSL('imap.gmail.com', ssl_context=ssl.create_default_context(), timeout=30) as mail:
        _require_ok(mail.login(username, password), 'log in')
        yield mail


def _select_inbox(mail, *, readonly):
    _require_ok(mail.select('INBOX', readonly=readonly), 'open the inbox')
    _, values = mail.response('UIDVALIDITY')
    if not values or not values[0] or not values[0].isdigit():
        raise RuntimeError('IMAP inbox did not provide UIDVALIDITY')
    return values[0]


def _fetch_message(mail, uid, spec):
    rows = _require_ok(mail.uid('FETCH', uid, spec), 'fetch a bridge reply')
    raw = next((item[1] for item in rows if isinstance(item, tuple)), None)
    return email.message_from_bytes(raw, policy=policy.default) if raw is not None else None


def _matched_transport(headers, requests, reply_address):
    from_fields = headers.get_all('From', [])
    if len(from_fields) != 1 or len(from_fields[0].addresses) != 1:
        return None
    if from_fields[0].addresses[0].addr_spec.casefold() != reply_address.casefold():
        return None
    reply_fields = headers.get_all('In-Reply-To', [])
    if len(reply_fields) != 1:
        return None
    reply_id = str(reply_fields[0]).strip()
    # Tor's distributor can add brackets around an already bracketed Message-ID.
    if reply_id.startswith('<<') and reply_id.endswith('>>'):
        reply_id = reply_id[1:-1]
    if not MESSAGE_ID.fullmatch(reply_id):
        return None
    transport = requests.get(_digest(reply_id))
    if transport is None:
        return None
    # Gmail adds its own result above any authentication headers from the sender.
    result = str(headers.get('Authentication-Results', '')).strip()
    domain = re.escape(reply_address.rsplit('@', 1)[-1])
    if not re.match(r'^mx\.google\.com\s*;', result, re.I) or not re.search(
        rf';\s*dmarc=pass\b[^;]*\bheader\.from={domain}(?=\s|;|$)', result, re.I,
    ):
        return None
    return transport


def receive_bridge_replies(mail, database, username, reply_address=BRIDGE_ADDRESS):
    """Read headers first, then fetch only authenticated replies to this mailbox's requests."""
    mailbox = mailbox_key(username)
    rows = database.email_requests(mailbox)
    if not rows:
        return None, []
    uidvalidity = _select_inbox(mail, readonly=True)
    requests = {row['request_key']: row['transport'] for row in rows}
    # IMAP evaluates SINCE in the server's date zone, so include the previous day.
    since = (datetime.fromisoformat(rows[0]['created_at']) - timedelta(days=1)).strftime('%d-%b-%Y')
    uids = _require_ok(mail.uid('SEARCH', None, 'FROM', reply_address, 'SINCE', since), 'find bridge replies')
    replies = []
    for uid in b' '.join(value for value in uids if value).split():
        if not uid.isdigit():
            raise RuntimeError('IMAP returned an invalid message UID')
        headers = _fetch_message(mail, uid, REPLY_HEADERS)
        transport = _matched_transport(headers, requests, reply_address) if headers is not None else None
        if transport is None:
            continue
        message = _fetch_message(mail, uid, '(BODY.PEEK[])')
        part = message.get_body(preferencelist=('plain',)) if message is not None else None
        if part is None:
            continue
        body = part.get_content()
        if not any(parse_bridge(line, transport) is not None for line in body.splitlines()):
            continue
        source_key = f'imap:{transport}:{mailbox}:{uidvalidity.decode()}:{uid.decode()}'
        replies.append(BridgeReply(uid, transport, source_key, body))
    return uidvalidity, replies


def move_replies_to_trash(mail, uidvalidity, replies):
    """Move individually after the caller has committed all supplied replies."""
    if not replies:
        return
    capabilities = _require_ok(mail.capability(), 'check MOVE support')
    if b'MOVE' not in b' '.join(capabilities).upper().split():
        raise RuntimeError('Gmail does not expose UID MOVE')
    trash_folders = []
    for row in _require_ok(mail.list(), 'discover the Gmail Trash folder'):
        match = TRASH_LIST_ITEM.fullmatch(row) if isinstance(row, bytes) else None
        if match and b'\\trash' in match[1].lower().split():
            trash_folders.append(match[2])
    if len(trash_folders) != 1:
        raise RuntimeError('Gmail Trash is not visible over IMAP')
    if _select_inbox(mail, readonly=False) != uidvalidity:
        raise RuntimeError('Inbox UIDVALIDITY changed before cleanup')
    for reply in replies:
        _require_ok(mail.uid('MOVE', reply.uid, trash_folders[0]), 'move a saved Tor reply to Trash')
