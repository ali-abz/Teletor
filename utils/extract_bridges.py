"""Parse bridge lines and ingest the email spool."""
import base64
import binascii
import hashlib
import ipaddress
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


BRIDGE_LINE = re.compile(
    r'(?:Bridge[ \t]+)?(?:(?P<transport>obfs4|webtunnel)[ \t]+)?'
    r'(?P<host>[0-9.]+|\[[0-9a-f:.]*:[0-9a-f:.]*\]):(?P<port>[0-9]{1,5})'
    r'(?:[ \t]+(?P<fingerprint>[0-9a-f]{40}))?(?P<options>.*)',
    re.IGNORECASE,
)
OBFS4_OPTIONS = re.compile(
    r'(?:[ \t]+cert=(?P<cert>[A-Za-z0-9+/]+={0,2})[ \t]+iat-mode=(?P<iat>[012])'
    r'|[ \t]+iat-mode=(?P<iat_first>[012])[ \t]+cert=(?P<cert_last>[A-Za-z0-9+/]+={0,2}))'
)
OBFS4_CERT_BYTES = 20 + 32  # Node ID and ntor public key.
WEBTUNNEL_URL = re.compile(r'https://[A-Za-z0-9._~:/?\[\]@!$&()*+,;=%-]+', re.IGNORECASE)
WEBTUNNEL_VERSION = re.compile(r'ver=[0-9]+(?:\.[0-9]+){1,3}')


@dataclass(frozen=True)
class Bridge:
    transport: str
    address: str
    port: int
    fingerprint: str | None
    cert: str | None
    iat_mode: int | None
    line: str
    webtunnel_url: str | None = None


def canonical_webtunnel_url(value):
    if not WEBTUNNEL_URL.fullmatch(value):
        return None
    try:
        url = urlsplit(value)
        if (not url.hostname or url.username is not None or not url.path.startswith('/')
                or url.path == '/' or url.port == 0):
            return None
        host = f'[{url.hostname}]' if ':' in url.hostname else url.hostname
        authority = f'{host}:{url.port}' if url.port not in (None, 443) else host
    except ValueError:
        return None
    return urlunsplit(('https', authority, url.path, url.query, ''))


def parse_bridge(line, transport):
    match = BRIDGE_LINE.fullmatch(line.strip())
    if not match or (match['transport'] or 'vanilla').lower() != transport:
        return None

    try:
        address = ipaddress.ip_address(match['host'].strip('[]'))
    except ValueError:
        return None
    port = int(match['port'])
    if not 1 <= port <= 65535:
        return None

    fingerprint = match['fingerprint']
    if fingerprint:
        fingerprint = fingerprint.upper()
    endpoint = f'[{address}]:{port}' if address.version == 6 else f'{address}:{port}'
    canonical = f'{endpoint} {fingerprint}' if fingerprint else endpoint

    if transport == 'vanilla':
        if match['options']:
            return None
        return Bridge(transport, str(address), port, fingerprint, None, None, canonical)

    if transport == 'webtunnel':
        if not fingerprint or not match['options'].startswith((' ', '\t')):
            return None
        options = match['options'].split()
        urls = [option[4:] for option in options if option.startswith('url=')]
        versions = [option for option in options if WEBTUNNEL_VERSION.fullmatch(option)]
        if len(urls) != 1 or len(versions) > 1 or len(options) != len(urls) + len(versions):
            return None
        url = canonical_webtunnel_url(urls[0])
        if url is None:
            return None
        canonical = ' '.join((f'webtunnel {canonical} url={url}', *versions))
        return Bridge(transport, str(address), port, fingerprint, None, None, canonical, url)

    options = OBFS4_OPTIONS.fullmatch(match['options'])
    if not fingerprint or not options:
        return None
    cert = options['cert'] or options['cert_last']
    try:
        decoded = base64.b64decode(cert + '=' * (-len(cert) % 4), validate=True)
    except binascii.Error:
        return None
    encoded = base64.b64encode(decoded).decode('ascii')
    if len(decoded) != OBFS4_CERT_BYTES or cert not in (encoded, encoded.rstrip('=')):
        return None
    cert = encoded.rstrip('=')
    iat_mode = int(options['iat'] or options['iat_first'])
    canonical = f'obfs4 {canonical} cert={cert} iat-mode={iat_mode}'
    return Bridge(transport, str(address), port, fingerprint, cert, iat_mode, canonical)


def extract_from_directory(database, directories, transport):
    """Commit spool files before archiving them, then queue one post for the batch."""
    pending = Path(directories['new_emails'])
    archive = Path(directories['read_emails'])
    if not pending.is_dir():
        return 0
    files = sorted(path for path in pending.iterdir() if path.is_file())
    if not files:
        return 0
    archive.mkdir(parents=True, exist_ok=True)

    def emails():
        for path in files:
            try:
                content = path.read_bytes()
            except FileNotFoundError:
                continue  # another runner archived it
            # Include the spool name and contents without storing mailbox identifiers.
            digest = hashlib.sha256(path.name.encode() + b'\0' + content).hexdigest()
            yield f'email:{transport}:{digest}', content.decode('utf-8', errors='replace')

    valid_count = database.ingest_email_batch(transport, emails())
    for path in files:
        try:
            path.replace(archive / path.name)
        except FileNotFoundError:
            continue
    return valid_count
