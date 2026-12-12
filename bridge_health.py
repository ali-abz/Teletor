"""Run bridge probes or publish a daily aggregate health report."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import logging
from pathlib import Path
from statistics import median

from utils.bridge_db import BridgeDatabase, DEFAULT_DB_PATH
from utils import bridge_health, health_store


PUBLIC_CHANNELS = ('@tor_bridges', '@vanilla_bridges')
logger = logging.getLogger(__name__)


def compose_report(database, now, *, html=False, bilingual=False):
    rows, counts = health_store.report_snapshot(database, now)

    def bold(text):
        return f'<b>{text}</b>' if html else text

    title = bold('Teletor · 网桥状态 / Проверка мостов' if bilingual else 'Teletor Bridge Health')
    date = (f'{now:%Y-%m-%d} · 过去 24 小时 / Последние 24 часа'
            if bilingual else f'{now.day} {now:%B %Y} · Last 24 hours')
    sections = [f'🌉 {title}\n{date}']
    vanilla_name = 'Vanilla · 普通网桥 / Обычные мосты' if bilingual else 'Vanilla'
    for transport, name in (('obfs4', 'obfs4'), ('vanilla', vanilla_name)):
        checks = [row for row in rows if row['transport'] == transport]
        sections.append('\n'.join([bold(name), *_transport_summary(checks, bilingual=bilingual)]))

    new_lines, batches = counts
    new_label = 'bridge line' if new_lines == 1 else 'bridge lines'
    batch_label = 'batch' if batches == 1 else 'batches'
    feeds = (
        '<a href="https://t.me/tor_bridges">obfs4</a> · '
        '<a href="https://t.me/vanilla_bridges">Vanilla</a>'
        if html else '@tor_bridges · @vanilla_bridges'
    )
    if bilingual:
        sections.extend((
            f'📊 {bold("频道动态 / Активность каналов")}\n'
            f'收集了 {new_lines} 条新网桥信息，发布了 {batches} 批\n'
            f'Новые строки мостов — {new_lines} · Опубликованные подборки — {batches}',
            '端口有响应后才测试 Tor。结果来自同一台服务器，你的网络情况可能不同。\n'
            'Подключение к Tor проверяем после ответа порта. Результаты получены с одного сервера '
            'и могут отличаться в вашей сети.',
            f'📬 {bold("获取网桥 / Получить мосты")}\n{feeds}',
        ))
    else:
        sections.extend((
            f'📊 {bold("Feed activity")}\n{new_lines} new {new_label} collected · {batches} {batch_label} posted',
            'We try connecting to Tor after a bridge’s port answers. These tests run from one server. '
            'A bridge may behave differently on your network.',
            f'📬 {bold("Get bridges")}\n{feeds}',
        ))
    return '\n\n'.join(sections)


def _transport_summary(checks, *, bilingual=False):
    results = Counter((row['method'], row['result']) for row in checks)
    tcp_attempts = sum(results['tcp', status] for status in ('ok', 'failed', 'timeout'))
    if not tcp_attempts:
        if bilingual:
            return (['端口检查未完成 · Проверка порта не завершена'] if checks
                    else ['没有测试记录 · Проверок не было'])
        return ['No port checks completed.' if checks else 'No bridges checked.']

    tor_attempts = sum(results['tor', status] for status in ('ok', 'failed', 'timeout'))
    reachable = results['tcp', 'ok']
    connected = results['tor', 'ok']
    port_summary = (
        f'🔌 TCP 端口有响应：{reachable} 个，共检查 {tcp_attempts} 个\n'
        f'На проверку порта ответили {reachable} из {tcp_attempts} (TCP)'
        if bilingual else f'🔌 {reachable} of {tcp_attempts} answered the port check (TCP)'
    )
    if not reachable:
        status = ('未开始 Tor 测试 · Подключение к Tor не проверялось' if bilingual
                  else 'No reachable bridges to try with Tor.')
        return [port_summary, status]

    lines = [port_summary]
    if tor_attempts:
        summary = (
            f'🔗 成功连接 Tor：{connected} 个，共测试 {tor_attempts} 个\n'
            f'К Tor подключились {connected} из {tor_attempts} проверенных'
            if bilingual else f'🔗 {connected} of {tor_attempts} connected to Tor'
        )
        lines.insert(0, summary)
    pending = reachable - tor_attempts
    if pending:
        noun = 'bridge' if pending == 1 else 'bridges'
        lines.append(
            f'⏳ {pending} 个网桥还没有 Tor 结果 · Ожидается результат проверок Tor — {pending}'
            if bilingual else f'⏳ Tor results pending for {pending} reachable {noun}'
        )
    durations = [row['duration_ms'] for row in checks if row['method'] == 'tor' and row['result'] == 'ok']
    if durations and bilingual:
        seconds = f'{median(durations) / 1000:.1f}'
        duration_label = '成功连接用时' if len(durations) == 1 else '成功连接的典型用时'
        russian_label = 'Время успешного подключения' if len(durations) == 1 else 'Типичное время подключения'
        lines.append(f'⏱ {duration_label} {seconds} 秒 · {russian_label} {seconds.replace(".", ",")} с')
    elif len(durations) == 1:
        lines.append(f'⏱ Successful Tor setup took {durations[0] / 1000:.1f} seconds')
    elif durations:
        lines.append(f'⏱ Typical successful Tor setup took {median(durations) / 1000:.1f} seconds')
    return lines


def send_report(database, config, channel, now, *, bilingual=False, public=False):
    from pyrogram import Client
    from pyrogram.enums import ChatType, ParseMode
    from pyrogram.errors import RPCError

    channel = channel.casefold()
    if public and channel not in PUBLIC_CHANNELS:
        raise ValueError('Public health reports are limited to the two bridge feeds')
    if not public and channel in {*PUBLIC_CHANNELS, str(config.obfs_channel).casefold(),
                                 str(config.vanilla_channel).casefold()}:
        raise ValueError('The health report requires a separate debug channel')
    day = now.date().isoformat()
    text = compose_report(database, now, html=True, bilingual=bilingual)
    with Client(config.bot_session_name, workdir=str(DEFAULT_DB_PATH.parent)) as app:
        chat = app.get_chat(channel)
        if chat.type != ChatType.CHANNEL or not chat.username or f'@{chat.username}'.casefold() != channel:
            raise ValueError('The report destination must resolve to the requested channel username')
        if public:
            configured = config.obfs_channel if channel == PUBLIC_CHANNELS[0] else config.vanilla_channel
            if str(configured).casefold() not in {channel, str(chat.id)}:
                raise ValueError('The public report destination must match the configured bridge feed')
        elif str(chat.id) in {str(config.obfs_channel), str(config.vanilla_channel)}:
            raise ValueError('The health report requires a separate debug channel')
        if not health_store.reserve_report(database, day, channel):
            print(f'Health report for {day} in {channel} already reserved.')
            return
        try:
            sent = app.send_message(chat.id, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            health_store.finish_report(database, day, channel, sent.id)
        except RPCError as exc:
            code = getattr(exc, 'CODE', None)
            reason = getattr(exc, 'ID', None)
            if code in (400, 401, 403, 420, 429) and reason != 'RANDOM_ID_DUPLICATE':
                with database.connect(write=True) as db:
                    db.execute(
                        """DELETE FROM bridge_health_reports WHERE report_date=? AND channel=? AND state='sending'""",
                        (day, channel),
                    )
            else:
                health_store.finish_report(database, day, channel)
            raise
        except Exception:
            health_store.finish_report(database, day, channel)
            raise
        print(f'Health report sent: https://t.me/{chat.username}/{sent.id}')


def send_public_reports(database, config, now):
    from pyrogram.errors import RPCError

    success = True
    for channel in PUBLIC_CHANNELS:
        try:
            send_report(database, config, channel, now, bilingual=True, public=True)
        except (RPCError, OSError, ValueError) as exc:
            logger.error('Health report to %s failed (%s)', channel, type(exc).__name__)
            success = False
            if getattr(exc, 'CODE', None) in (420, 429):
                break
    return success


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--check', action='store_true', help='Run due probes without posting.')
    modes.add_argument('--seed-recent', type=int, metavar='COUNT', help='Schedule up to COUNT recent bridges per transport daily.')
    modes.add_argument('--preview', action='store_true', help='Print the report without posting.')
    modes.add_argument('--report', metavar='@DEBUG_CHANNEL', help='Post the report to the named debug channel.')
    modes.add_argument('--report-public', action='store_true', help='Post one Chinese and Russian report to each bridge feed.')
    parser.add_argument('--bilingual', action='store_true', help='Use Chinese and Russian for previews or debug reports.')
    parser.add_argument('--db', type=Path)
    parser.add_argument('--tools-dir', type=Path, default=DEFAULT_DB_PATH.parent / '.health-tools')
    parser.add_argument('--limit', type=int, default=3, help='Maximum checks per worker run.')
    args = parser.parse_args()
    if args.limit < 1 or (args.seed_recent is not None and args.seed_recent < 1):
        parser.error('limits must be positive')
    if args.report and not args.report.startswith('@'):
        parser.error('report destination must be a channel username starting with @')

    config = None
    if args.db is None or args.report or args.report_public:
        from utils import config
    database = BridgeDatabase(args.db or getattr(config, 'bridge_db_path', DEFAULT_DB_PATH))
    if args.check:
        bridge_health.run_due_checks(database, args.tools_dir, args.limit)
    elif args.seed_recent is not None:
        health_store.seed_recent(database, args.seed_recent)
    elif args.preview:
        print(compose_report(database, datetime.now(timezone.utc), bilingual=args.bilingual))
    elif args.report_public:
        return 0 if send_public_reports(database, config, datetime.now(timezone.utc)) else 1
    else:
        send_report(database, config, args.report, datetime.now(timezone.utc), bilingual=args.bilingual)


if __name__ == '__main__':
    raise SystemExit(main())
