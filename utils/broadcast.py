"""Publish bridge batches from the SQLite outbox."""
from pyrogram import Client

from . import config


FOOTER = (
    'Official Bridge Bot: @GetBridgesBot\n'
    'Official Tor Project Support: @TorProjectSupportBot\n'
    'Get Tor Browser: @GetTor_Bot'
)


def send_to_telegram(database, channel, channel_id):
    """Send one eligible batch, keeping ambiguous attempts for reconciliation."""
    publication = database.claim_publication(channel)
    if publication is None:
        return

    publication_id, batch_at, lines = publication
    bridges = '\n\n'.join(lines)
    message = f'{batch_at[:10]}:\n\n```Bridges\n{bridges}```\n\n{FOOTER}'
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
        if not attempting:
            database.retry_publication(publication_id, type(exc).__name__)
        elif not recorded:
            database.finish_publication(publication_id, 'uncertain', error=type(exc).__name__)
        raise

    print(f'Publication {publication_id} sent to Telegram.')


def broadcast_message(msg: str, channel_id):
    app = Client(config.bot_session_name)
    with app:
        app.send_message(channel_id, msg)
        print('message broadcasted')
