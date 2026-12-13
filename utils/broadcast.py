"""Publish bridge batches from the SQLite outbox."""
import logging
from itertools import groupby

from pyrogram import Client
from pyrogram.errors import RPCError

from . import config


FOOTER = (
    'Official Bridge Bot: @GetBridgesBot\n'
    'Official Tor Project Support: @TorProjectSupportBot\n'
    'Get Tor Browser: @GetTor_Bot'
)
CHANNEL_ERRORS = {
    'CHANNEL_INVALID',
    'CHANNEL_PRIVATE',
    'CHAT_ADMIN_REQUIRED',
    'CHAT_FORBIDDEN',
    'CHAT_GUEST_SEND_FORBIDDEN',
    'CHAT_RESTRICTED',
    'CHAT_WRITE_FORBIDDEN',
    'PEER_ID_INVALID',
    'USER_BANNED_IN_CHANNEL',
}
logger = logging.getLogger(__name__)


def _record_rejection(database, publication_id, error):
    """Record the disposition of an explicit Telegram rejection."""
    code = getattr(error, 'CODE', None)
    reason = (getattr(error, 'ID', None) or type(error).__name__).removesuffix('_X')
    if code in (420, 429):
        wait = getattr(error, 'value', None)
        if wait is None:  # Older Pyrogram releases use x for the wait duration.
            wait = getattr(error, 'x', None)
        delay = max(1, wait) if isinstance(wait, int) else 300
        scope = 'channel' if reason == 'SLOWMODE_WAIT' else 'bot'
        database.retry_publication(publication_id, reason, delay=delay, scope=scope)
        logger.warning('Publication %s deferred for %s seconds (%s)', publication_id, delay, reason)
    elif code == 401 or code == 403 or reason in CHANNEL_ERRORS:
        scope = 'bot' if code == 401 else 'channel'
        database.retry_publication(publication_id, reason, delay=3600, scope=scope)
        logger.error('Publication %s needs Telegram access restored (%s); retry in one hour', publication_id, reason)
    elif code == 400 and reason != 'RANDOM_ID_DUPLICATE':
        database.finish_publication(publication_id, 'failed', error=reason)
        logger.error('Publication %s rejected by Telegram (%s)', publication_id, reason)
        return 'failed'
    else:
        return None
    return 'deferred'


HEALTH_LABELS = {
    'verified': 'Verified · connected to Tor from our server',
    'pending': 'Pending · waiting for a fresh Tor result',
    'failed': 'Failed · did not pass the latest check',
}


def format_bridge_post(batch_at, lines):
    sections = [f'{batch_at[:10]}:']
    for health, entries in groupby(lines, key=lambda entry: entry[0]):
        lines_in_section = '\n'.join(line for _, line in entries)
        sections.append(f'**{HEALTH_LABELS[health]}**\n```Bridges\n{lines_in_section}```')
    return '\n\n'.join([*sections, FOOTER])


def send_to_telegram(database, channel, channel_id, *, retries_only=False):
    """Send one ready batch, advancing past definite batch failures."""
    while publication := database.claim_publication(channel, retries_only=retries_only, with_health=True):
        publication_id, batch_at, lines = publication
        message = format_bridge_post(batch_at, lines)
        attempting = False
        recorded = False
        try:
            app = Client(config.bot_session_name)
            with app:
                attempting = True
                response = app.send_message(channel_id, message)
                message_id = getattr(response, 'id', None) or response.message_id
                database.finish_publication(publication_id, 'sent', message_id=message_id)
                recorded = True
        except Exception as exc:
            if recorded:
                logger.warning('Publication %s was sent; Telegram session shutdown failed (%s)',
                               publication_id, type(exc).__name__)
                return

            if isinstance(exc, RPCError):
                outcome = _record_rejection(database, publication_id, exc)
                if outcome == 'failed':
                    continue
                if outcome == 'deferred':
                    return

            if attempting:
                error = getattr(exc, 'ID', None) or type(exc).__name__
                database.finish_publication(publication_id, 'uncertain', error=error)
                logger.error('Publication %s needs delivery reconciliation (%s)', publication_id, error)
            else:
                database.retry_publication(publication_id, type(exc).__name__, scope='bot')
                logger.warning('Publication %s could not start a Telegram session (%s); retry in five minutes',
                               publication_id, type(exc).__name__)
            return

        print(f'Publication {publication_id} sent to Telegram.')
        return


def broadcast_message(msg: str, channel_id):
    app = Client(config.bot_session_name)
    with app:
        app.send_message(channel_id, msg)
        print('message broadcasted')
