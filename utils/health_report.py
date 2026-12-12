"""Render one set of bridge health statistics in each supported language."""
from collections import Counter
from statistics import median


REPORT_LANGUAGES = ('zh', 'ru', 'en')
FEED_URLS = {'obfs4': 'https://t.me/tor_bridges', 'vanilla': 'https://t.me/vanilla_bridges'}
COPY = {
    'en': {
        'title': 'Teletor Bridge Health',
        'date': '{day} {month} {year} · Last 24 hours',
        'vanilla': 'Vanilla',
        'latest_batch': 'Latest posted batch · {total} {bridge}',
        'batch_connected': '{count} connected to Tor',
        'batch_port_failed': '{count} couldn’t be reached on TCP',
        'batch_tor_failed': '{count} couldn’t connect to Tor',
        'batch_pending': '{count} awaiting a fresh check',
        'all_checks': 'All checks in the last 24 hours',
        'none': 'No bridges checked.',
        'no_port_result': 'No port checks completed.',
        'port': '{ok} of {total} answered the port check (TCP)',
        'no_tor': 'No reachable bridges to try with Tor.',
        'tor': '{ok} of {total} connected to Tor',
        'pending': 'Tor results pending for {count} reachable {bridge}',
        'one_duration': 'Successful Tor setup took {seconds} seconds',
        'median_duration': 'Typical successful Tor setup took {seconds} seconds',
        'activity': 'Feed activity',
        'counts': '{new} new {bridge_line} collected · {posted} {batch} posted',
        'explanation': 'We try connecting to Tor after a bridge’s port answers. These tests run from one server. '
                       'A bridge may behave differently on your network.',
        'get_bridges': 'Get bridges',
    },
    'zh': {
        'title': 'Teletor 网桥状态',
        'date': '{year}年{month_number}月{day}日 · 过去 24 小时',
        'vanilla': 'Vanilla 普通网桥',
        'latest_batch': '最新发布 · {total} 个网桥',
        'batch_connected': '{count} 个成功连接 Tor',
        'batch_port_failed': '{count} 个 TCP 端口无法连接',
        'batch_tor_failed': '{count} 个未能连接 Tor',
        'batch_pending': '{count} 个等待本轮检测',
        'all_checks': '过去 24 小时的全部检测',
        'none': '没有测试记录。',
        'no_port_result': '端口检查未完成。',
        'port': 'TCP 端口有响应：{ok} 个，共检查 {total} 个',
        'no_tor': '没有端口响应，未开始 Tor 测试。',
        'tor': '成功连接 Tor：{ok} 个，共测试 {total} 个',
        'pending': '{count} 个网桥还没有 Tor 结果',
        'one_duration': '成功连接用时 {seconds} 秒',
        'median_duration': '成功连接的典型用时 {seconds} 秒',
        'activity': '频道动态',
        'counts': '收集了 {new} 条新网桥信息，发布了 {posted} 批',
        'explanation': '端口有响应后才测试 Tor。结果来自同一台服务器，你的网络情况可能不同。',
        'get_bridges': '获取网桥',
    },
    'ru': {
        'title': 'Teletor · Проверка мостов',
        'date': '{iso_date} · Последние 24 часа',
        'vanilla': 'Обычные мосты (Vanilla)',
        'latest_batch': 'Последняя подборка · мостов: {total}',
        'batch_connected': 'Подключение к Tor — {count}',
        'batch_port_failed': 'Порт недоступен — {count}',
        'batch_tor_failed': 'Не подключились к Tor — {count}',
        'batch_pending': 'Ожидают новой проверки — {count}',
        'all_checks': 'Все проверки за последние 24 часа',
        'none': 'Проверок не было.',
        'no_port_result': 'Проверка портов не завершена.',
        'port': 'На проверку порта ответили {ok} из {total} (TCP)',
        'no_tor': 'Ни один порт не ответил, поэтому проверку Tor не проводили.',
        'tor': 'К Tor подключились {ok} из {total} проверенных',
        'pending': 'Ожидается результат проверок Tor — {count}',
        'one_duration': 'Время успешного подключения — {seconds} с',
        'median_duration': 'Типичное время подключения — {seconds} с',
        'activity': 'Активность каналов',
        'counts': 'Получено {new} новых конфигураций мостов · Опубликовано подборок — {posted}',
        'explanation': 'Подключение к Tor проверяем после ответа порта. Результаты получены с одного сервера '
                       'и могут отличаться в вашей сети.',
        'get_bridges': 'Получить мосты',
    },
}


def render_report(rows, counts, batches, now, language, *, html=False):
    if language == 'bilingual':
        return '\n\n'.join(render_report(rows, counts, batches, now, code, html=html) for code in ('zh', 'ru'))
    copy = COPY[language]

    def bold(text):
        return f'<b>{text}</b>' if html else text

    date = copy['date'].format(day=now.day, month=now.strftime('%B'), year=now.year,
                               month_number=now.month, iso_date=now.date().isoformat())
    sections = [f'🌉 {bold(copy["title"])}\n{date}']
    for transport, name in (('obfs4', 'obfs4'), ('vanilla', copy['vanilla'])):
        checks = [row for row in rows if row['transport'] == transport]
        lines = [bold(name)]
        if transport in batches:
            lines.extend(_batch_summary(batches[transport], transport, copy, html=html))
            lines.extend(('', bold(copy['all_checks'])))
        lines.extend(_transport_summary(checks, copy, language))
        sections.append('\n'.join(lines))

    new_lines, posted_batches = counts
    activity = copy['counts'].format(new=new_lines, posted=posted_batches,
                                     bridge_line='bridge line' if new_lines == 1 else 'bridge lines',
                                     batch='batch' if posted_batches == 1 else 'batches')
    feeds = (
        '<a href="https://t.me/tor_bridges">obfs4</a> · '
        f'<a href="https://t.me/vanilla_bridges">{copy["vanilla"]}</a>'
        if html else '@tor_bridges · @vanilla_bridges'
    )
    sections.extend((
        f'📊 {bold(copy["activity"])}\n{activity}',
        copy['explanation'],
        f'📬 {bold(copy["get_bridges"])}\n{feeds}',
    ))
    return '\n\n'.join(sections)


def _batch_summary(batch, transport, copy, *, html):
    total = sum(batch.counts.values())
    title = copy['latest_batch'].format(total=total, bridge='bridge' if total == 1 else 'bridges')
    if html and batch.message_id is not None:
        title = f'<a href="{FEED_URLS[transport]}/{batch.message_id}">{title}</a>'
    outcomes = [
        copy[f'batch_{status}'].format(count=batch.counts[status])
        for status in ('connected', 'port_failed', 'tor_failed', 'pending') if batch.counts[status]
    ]
    return [f'📌 {title}', ' · '.join(outcomes)]


def _transport_summary(checks, copy, language):
    results = Counter((row['method'], row['result']) for row in checks)
    tcp_attempts = sum(results['tcp', status] for status in ('ok', 'failed', 'timeout'))
    if not tcp_attempts:
        return [copy['no_port_result'] if checks else copy['none']]

    tor_attempts = sum(results['tor', status] for status in ('ok', 'failed', 'timeout'))
    reachable = results['tcp', 'ok']
    connected = results['tor', 'ok']
    port_summary = '🔌 ' + copy['port'].format(ok=reachable, total=tcp_attempts)
    if not reachable:
        return [port_summary, copy['no_tor']]

    lines = [port_summary]
    if tor_attempts:
        lines.insert(0, '🔗 ' + copy['tor'].format(ok=connected, total=tor_attempts))
    pending = reachable - tor_attempts
    if pending:
        lines.append('⏳ ' + copy['pending'].format(count=pending, bridge='bridge' if pending == 1 else 'bridges'))
    durations = [row['duration_ms'] for row in checks if row['method'] == 'tor' and row['result'] == 'ok']
    if durations:
        seconds = f'{median(durations) / 1000:.1f}'
        if language == 'ru':
            seconds = seconds.replace('.', ',')
        label = 'one_duration' if len(durations) == 1 else 'median_duration'
        lines.append('⏱ ' + copy[label].format(seconds=seconds))
    return lines
