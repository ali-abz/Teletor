"""Read and validate bridge lines from HTTPS distributor pages."""
from html.parser import HTMLParser
import logging
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, build_opener

from .extract_bridges import parse_bridge


TOR_DISTRIBUTOR = 'https://bridges.torproject.org/bridges'
MAX_PAGE_BYTES = 1_000_000
logger = logging.getLogger(__name__)


class SourcePage(HTMLParser):
    blocks = {'br', 'code', 'dd', 'div', 'li', 'p', 'pre', 'script', 'style', 'td'}

    def __init__(self):
        super().__init__()
        self.text = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in self.blocks:
            self.text.append('\n')
        if tag in ('script', 'style'):
            self.hidden = True

    def handle_endtag(self, tag):
        if tag in self.blocks:
            self.text.append('\n')
        if tag in ('script', 'style'):
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.text.append(data)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def bridge_lines(html, transport):
    page = SourcePage()
    page.feed(html)
    page.close()
    for line in ''.join(page.text).splitlines():
        bridge = parse_bridge(line, transport)
        if bridge is not None:
            yield bridge.line


def fetch_page(url):
    with build_opener(NoRedirects()).open(url, timeout=20) as response:
        body = response.read(MAX_PAGE_BYTES + 1)
    if len(body) > MAX_PAGE_BYTES:
        raise ValueError('Response too large')
    return body.decode('utf-8', errors='replace')


def fetch_bridges(url, transport):
    try:
        return list(bridge_lines(fetch_page(url), transport))
    except (HTTPError, URLError, OSError, ValueError):
        # Exceptions can contain the endpoint URL. Keep collection summaries source-neutral.
        return []


def collect_obfs4(database, interval_hours):
    if not interval_hours or not database.reserve_web_fetch('obfs4:tor-web', interval_hours):
        return None

    lines = fetch_bridges(f'{TOR_DISTRIBUTOR}?transport=obfs4', 'obfs4')
    if not lines:
        logger.warning('obfs4 web intake returned no usable bridges')
        return 0
    _, new_count = database.ingest_web('obfs4', 'tor-web', lines)
    logger.info('obfs4 web intake saved %d new bridges', new_count)
    return new_count
