"""Run bridge probes or publish a daily aggregate health report."""
import argparse
from datetime import datetime, timezone
import logging
from pathlib import Path

from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH
from utils import bridge_health, health_store
from utils.health_report import REPORT_LANGUAGES, render_report


PUBLIC_CHANNELS = ('@tor_bridges', '@vanilla_bridges')
logger = logging.getLogger(__name__)


def compose_report(database, now, *, html=False, language='en'):
    return render_report(*health_store.report_snapshot(database, now), now, language, html=html)


def _report_chat(app, config, channel, *, public):
    from pyrogram.enums import ChatType

    channel = channel.casefold()
    configured_channels = {str(config.obfs_channel).casefold(), str(config.vanilla_channel).casefold()}
    if not public and channel in {*PUBLIC_CHANNELS, *configured_channels}:
        raise ValueError('The health report requires a separate debug channel')
    chat = app.get_chat(channel)
    if chat.type != ChatType.CHANNEL or not chat.username or f'@{chat.username}'.casefold() != channel:
        raise ValueError('The report destination must resolve to the requested channel username')
    if public:
        configured = config.obfs_channel if channel == PUBLIC_CHANNELS[0] else config.vanilla_channel
        if str(configured).casefold() not in {channel, str(chat.id)}:
            raise ValueError('The public report destination must match the configured bridge feed')
    elif str(chat.id) in configured_channels:
        raise ValueError('The health report requires a separate debug channel')
    return chat


def _deliver_report(database, app, chat, day, language, text, *, silent):
    from pyrogram.enums import ParseMode
    from pyrogram.errors import RPCError

    channel = f'@{chat.username}'.casefold()
    if not health_store.reserve_report(database, day, channel, language=language):
        print(f'Health report for {day} in {channel} ({language}) already reserved.')
        return
    try:
        sent = app.send_message(
            chat.id, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True,
            disable_notification=silent,
        )
        health_store.finish_report(database, day, channel, sent.id, language=language)
    except RPCError as exc:
        code = getattr(exc, 'CODE', None)
        reason = getattr(exc, 'ID', None)
        if code in (400, 401, 403, 420, 429) and reason != 'RANDOM_ID_DUPLICATE':
            with database.connect(write=True) as db:
                db.execute(
                    """DELETE FROM bridge_health_reports
                       WHERE report_date=? AND channel=? AND language=? AND state='sending'""",
                    (day, channel, language),
                )
        else:
            health_store.finish_report(database, day, channel, language=language)
        raise
    except Exception:
        health_store.finish_report(database, day, channel, language=language)
        raise
    print(f'Health report ({language}) sent: https://t.me/{chat.username}/{sent.id}')


def send_report(database, config, channel, now, *, language='en'):
    from pyrogram import Client

    text = compose_report(database, now, html=True, language=language)
    with Client(config.bot_session_name, workdir=str(DEFAULT_DB_PATH.parent)) as app:
        chat = _report_chat(app, config, channel, public=False)
        _deliver_report(database, app, chat, now.date().isoformat(), language, text, silent=False)


def send_public_reports(database, config, now):
    from pyrogram import Client
    from pyrogram.errors import RPCError

    rows, counts = health_store.report_snapshot(database, now)
    reports = {language: render_report(rows, counts, now, language, html=True) for language in REPORT_LANGUAGES}
    day = now.date().isoformat()
    success = True
    with Client(config.bot_session_name, workdir=str(DEFAULT_DB_PATH.parent)) as app:
        for channel in PUBLIC_CHANNELS:
            try:
                chat = _report_chat(app, config, channel, public=True)
            except (RPCError, OSError, ValueError) as exc:
                logger.error('Health report could not resolve %s (%s)', channel, type(exc).__name__)
                success = False
                if getattr(exc, 'CODE', None) in (420, 429):
                    break
                continue
            for language, text in reports.items():
                try:
                    _deliver_report(database, app, chat, day, language, text, silent=True)
                except (RPCError, OSError) as exc:
                    logger.error('Health report to %s (%s) failed (%s)', channel, language, type(exc).__name__)
                    success = False
                    if getattr(exc, 'CODE', None) in (420, 429):
                        return False
    return success


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--check', action='store_true', help='Run due probes without posting.')
    modes.add_argument('--seed-recent', type=int, metavar='COUNT', help='Schedule up to COUNT recent bridges per transport daily.')
    modes.add_argument('--preview', action='store_true', help='Print the report without posting.')
    modes.add_argument('--report', metavar='@DEBUG_CHANNEL', help='Post the report to the named debug channel.')
    modes.add_argument('--report-public', action='store_true', help='Post separate Chinese, Russian, and English reports to each bridge feed.')
    parser.add_argument('--language', choices=REPORT_LANGUAGES, default='en', help='Language for a preview or debug report.')
    parser.add_argument('--bilingual', action='store_true', help='Use Chinese and Russian for previews or debug reports.')
    parser.add_argument('--db', type=Path)
    parser.add_argument('--tools-dir', type=Path, default=DEFAULT_DB_PATH.parent / '.health-tools')
    parser.add_argument('--limit', type=int, default=3, help='Maximum checks per worker run.')
    args = parser.parse_args()
    if args.limit < 1 or (args.seed_recent is not None and args.seed_recent < 1):
        parser.error('limits must be positive')
    if args.report and not args.report.startswith('@'):
        parser.error('report destination must be a channel username starting with @')

    language = 'bilingual' if args.bilingual else args.language
    config = None
    if args.db is None or args.report or args.report_public:
        from utils import config
    database = BridgeDatabase(args.db or getattr(config, 'bridge_db_path', DEFAULT_DB_PATH))
    if args.check:
        bridge_health.run_due_checks(database, args.tools_dir, args.limit)
    elif args.seed_recent is not None:
        health_store.seed_recent(database, args.seed_recent)
    elif args.preview:
        print(compose_report(database, datetime.now(timezone.utc), language=language))
    elif args.report_public:
        return 0 if send_public_reports(database, config, datetime.now(timezone.utc)) else 1
    else:
        send_report(database, config, args.report, datetime.now(timezone.utc), language=language)


if __name__ == '__main__':
    raise SystemExit(main())
