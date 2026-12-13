"""Call Telegram’s Bot API without logging the bot token."""
import json
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class TelegramRejected(RuntimeError):
    """Telegram explicitly rejected the request."""


def telegram(token, method, payload):
    request = Request(f'https://api.telegram.org/bot{token}/{method}',
                      json.dumps(payload).encode('utf-8'), {'Content-Type': 'application/json'})
    for attempt in range(2):
        try:
            with urlopen(request, timeout=20) as response:
                result = json.load(response)
        except HTTPError as exc:
            # Never include the request URL, which contains the token.
            if exc.code == 429 and attempt == 0:
                try:
                    wait = json.load(exc).get('parameters', {}).get('retry_after')
                except ValueError:
                    wait = None
                if type(wait) is int and 0 < wait <= 30:
                    sleep(wait + 1)
                    continue
            if exc.code in (400, 401, 403, 404, 429):
                raise TelegramRejected(f'Telegram rejected {method} (HTTP {exc.code})') from None
            raise RuntimeError(f'{method} had an unconfirmed response (HTTP {exc.code})') from None
        except (URLError, TimeoutError, ValueError):
            raise RuntimeError(f'{method} had an unconfirmed response') from None
        if not result.get('ok'):
            raise RuntimeError(f'{method} had an unconfirmed response')
        return result['result']
