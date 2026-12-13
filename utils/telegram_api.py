"""Call Telegram’s Bot API without logging the bot token."""
import json
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class TelegramRejected(RuntimeError):
    """Telegram explicitly rejected the request."""

    def __init__(self, message, *, code=None, reason=None, retry_after=None):
        super().__init__(message)
        self.CODE = code
        self.ID = reason
        self.value = retry_after


def rejection_reason(code, description):
    description = description.casefold()
    if code == 429:
        return 'SLOWMODE_WAIT' if 'slow mode' in description or 'slowmode' in description else 'FLOOD_WAIT'
    for text, reason in (
        ('chat not found', 'PEER_ID_INVALID'), ('channel_private', 'CHANNEL_PRIVATE'),
        ('not enough rights', 'CHAT_WRITE_FORBIDDEN'), ('message is too long', 'MESSAGE_TOO_LONG'),
        ('failed to get http url content', 'PHOTO_FETCH_FAILED'), ('wrong type of the web page content', 'PHOTO_FETCH_FAILED'),
    ):
        if text in description:
            return reason
    return f'BOT_API_{code}'


def telegram(token, method, payload):
    request = Request(f'https://api.telegram.org/bot{token}/{method}',
                      json.dumps(payload).encode('utf-8'), {'Content-Type': 'application/json'})
    for attempt in range(2):
        try:
            with urlopen(request, timeout=20) as response:
                result = json.load(response)
        except HTTPError as exc:
            # Never include the request URL, which contains the token.
            if exc.code in (400, 401, 403, 404, 429):
                try:
                    error = json.load(exc)
                except ValueError:
                    error = {}
                wait = error.get('parameters', {}).get('retry_after')
                if exc.code == 429 and attempt == 0 and type(wait) is int and 0 < wait <= 30:
                    sleep(wait + 1)
                    continue
                raise TelegramRejected(
                    f'Telegram rejected {method} (HTTP {exc.code})', code=exc.code,
                    reason=rejection_reason(exc.code, error.get('description', '')), retry_after=wait,
                ) from None
            raise RuntimeError(f'{method} had an unconfirmed response (HTTP {exc.code})') from None
        except (URLError, TimeoutError, ValueError):
            raise RuntimeError(f'{method} had an unconfirmed response') from None
        if not result.get('ok'):
            raise RuntimeError(f'{method} had an unconfirmed response')
        return result['result']
