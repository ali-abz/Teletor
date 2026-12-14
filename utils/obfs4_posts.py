"""Render and publish the approved obfs4 drop and its one-time Android guide."""
from datetime import datetime, timezone
from hashlib import sha256
from html import escape
from itertools import groupby

from publish_setup_guides import STATE_PATH, open_state
from .telegram_api import TelegramRejected


SETUP_MENU = 'https://t.me/tor_bridges/3112'
ANDROID_SOURCE = 'https://support.torproject.org/tor-browser/circumvention/using-bridges/#android'
ANDROID_SCREENSHOT = 'https://support.torproject.org/tor-browser/circumvention/using-bridges/android-provide-a-bridge.png'
ANDROID_DOWNLOAD = 'https://download.torproject.org/tor-browser-for-android/'
HEALTH_LABELS = {
    'verified': 'Verified · connected to Tor from our server',
    'pending': 'Pending · waiting for a fresh Tor result',
    'failed': 'Failed · did not pass the latest check',
}

LANGUAGES = ('English','Русский','简体中文','فارسی','Français')
GUIDE = (
    (
        'Copy one complete <code>obfs4</code> line from a bridge post.',
        'Open Tor Browser. Tap <b>Configure Connection</b>, or open <b>Settings → Connection</b>. Tap <b>Config Bridge</b>, turn on <b>Use a Bridge</b>, then choose <b>Provide a Bridge I Know</b>.',
        'Paste the line, return to the connection screen, and tap <b>Connect</b>.',
        'Still offline? Try a newer bridge or choose the built-in <b>Snowflake</b> option in the same bridge settings.',
    ),
    (
        'Скопируйте одну строку моста целиком, начиная с <code>obfs4</code>.',
        'Откройте Tor Browser. На стартовом экране выберите <b>Настроить соединение</b> или откройте <b>Настройки → Подключение</b>. Откройте настройки моста, включите <b>Использовать мост</b> и выберите ручной ввод.',
        'Вставьте строку, вернитесь к экрану подключения и нажмите <b>Подключиться</b>.',
        'Если соединение не установилось, попробуйте более свежий мост или выберите встроенный <b>Snowflake</b> в тех же настройках.',
    ),
    (
        '从网桥帖复制以 <code>obfs4</code> 开头的完整一行。',
        '打开 Tor 浏览器，点击「配置连接」，或进入「设置 → 连接」。打开「配置网桥」，启用「使用网桥」，再选「输入已知网桥」。',
        '粘贴网桥，返回连接页面，点击「连接」。',
        '还是连不上？换一条较新的网桥，或在同一设置中选择内置的 <b>Snowflake</b>。',
    ),
    (
        'یک خط کامل پل را که با <code>obfs4</code> شروع می‌شود کپی کنید.',
        'مرورگر تور را باز کنید. «پیکربندی اتصال» را بزنید یا به «تنظیمات ← اتصال» بروید. تنظیمات پل را باز کنید، «استفاده از پل» را روشن کنید و ورود دستی پل را انتخاب کنید.',
        'خط را جای‌گذاری کنید، به صفحهٔ اتصال برگردید و «اتصال» را بزنید.',
        'اگر وصل نشدید، یک پل تازه‌تر را امتحان کنید یا در همان تنظیمات گزینهٔ داخلی <b>Snowflake</b> را انتخاب کنید.',
    ),
    (
        'Copiez une ligne de pont complète, à partir de <code>obfs4</code>.',
        'Ouvrez le Navigateur Tor. Choisissez <b>Configurer la connexion</b> ou ouvrez <b>Paramètres → Connexion</b>. Ouvrez la configuration des ponts, activez l’utilisation d’un pont, puis choisissez la saisie manuelle.',
        'Collez la ligne, revenez à l’écran de connexion et appuyez sur <b>Se connecter</b>.',
        'Toujours hors ligne ? Essayez un pont plus récent ou choisissez l’option intégrée <b>Snowflake</b> dans les mêmes paramètres.',
    ),
)
DROP = (
    (
        'Copy one full line, from <code>obfs4</code> through <code>iat-mode=</code> and its number.',
        '<b>Desktop:</b> Settings → Connection → Bridges → enter a known bridge. <b>Android:</b> Connection → Config Bridge → Use a Bridge → enter a known bridge.',
        'Paste the line and connect. If it fails, try another line or built-in <b>Snowflake</b>. The checks ran from one server. Your network may behave differently.',
        'Setup guides',
    ),
    (
        'Скопируйте одну строку моста целиком, включая <code>obfs4</code> и <code>iat-mode=</code> с его значением.',
        '<b>Компьютер:</b> Настройки → Подключение → Мосты → ручной ввод. <b>Android:</b> Подключение → настройка моста → включите использование моста → ручной ввод.',
        'Вставьте строку и подключитесь. Если не вышло, попробуйте другую строку или встроенный <b>Snowflake</b>. Проверки выполнены с одного сервера, и в вашей сети результат может отличаться.',
        'Инструкции',
    ),
    (
        '复制完整的一行，从 <code>obfs4</code> 一直到 <code>iat-mode=</code> 后的数字。',
        '<b>电脑</b>：设置 → 连接 → 网桥 → 手动输入。<b>Android</b>：连接 → 配置网桥 → 启用「使用网桥」→ 输入已知网桥。',
        '粘贴后点击「连接」。如果失败，换一条网桥，或试试内置的 <b>Snowflake</b>。检测来自一台服务器，你所在的网络可能有不同表现。',
        '设置指南',
    ),
    (
        'یک خط کامل، از <code>obfs4</code> تا عدد بعد از <code>iat-mode=</code>، کپی کنید.',
        '<b>رایانه:</b> تنظیمات، اتصال، پل‌ها، سپس ورود دستی. <b>اندروید:</b> اتصال، تنظیمات پل، «استفاده از پل»، سپس ورود دستی.',
        'خط را جای‌گذاری کنید و متصل شوید. اگر نشد، خط دیگری یا <b>Snowflake</b> داخلی را امتحان کنید. آزمایش از یک سرور انجام شد و نتیجه در شبکهٔ شما ممکن است متفاوت باشد.',
        'راهنمای راه‌اندازی',
    ),
    (
        'Copiez une ligne entière, de <code>obfs4</code> jusqu’au nombre après <code>iat-mode=</code>.',
        '<b>Ordinateur :</b> Paramètres → Connexion → Ponts → saisie manuelle. <b>Android :</b> Connexion → configuration des ponts → activez l’utilisation d’un pont → saisie manuelle.',
        'Collez la ligne et connectez-vous. En cas d’échec, essayez une autre ligne ou l’option intégrée <b>Snowflake</b>. Les tests ont été effectués depuis un seul serveur. Les résultats peuvent varier selon votre réseau.',
        'Guides de configuration',
    ),
)

def render_drop(batch_at, lines):
    verified = [datetime.fromisoformat(checked) for health, _, checked in lines if health == 'verified']
    title = '<h2>obfs4 bridges to try first</h2>' if verified else '<h2>obfs4 bridges</h2>'
    sections = [title, f'<p>Bridge batch · {batch_at[:10]}</p>']
    for health, entries in groupby(lines, key=lambda row: row[0]):
        sections.append(f'<h3>{HEALTH_LABELS[health]}</h3>')
        if health == 'verified':
            last = max(verified).astimezone(timezone.utc)
            sections.append(f'<p>Latest successful check · {last:%d %b %Y · %H:%M UTC}</p>')
        sections.extend(f'<pre>{escape(line)}</pre>' for _, line, _ in entries)
    sections.append('<hr/>'.join(
        f'<h3>{lang}</h3><p>{copy}</p><p>{path}</p><p>{connect}</p><p><a href="{SETUP_MENU}">{label}</a></p>'
        for lang, (copy, path, connect, label) in zip(LANGUAGES, DROP)
    ))
    sections.append('<hr/><p>🌉 Looking for vanilla bridges? <a href="https://t.me/vanilla_bridges">@vanilla_bridges</a></p>')
    return ''.join(sections)


def render_android(example_url, *, photo=True):
    guide = '<h2>Add an obfs4 bridge on Android</h2>' + '<hr/>'.join(
        f'<h3>{lang}</h3><ol>'+''.join(f'<li>{step}</li>' for step in (copy, settings, paste))
        + '</ol>'+f'<p>{fallback}</p>'
        for lang, (copy, settings, paste, fallback) in zip(LANGUAGES, GUIDE)
    )
    if photo:
        guide += (f'<figure><img src="{ANDROID_SCREENSHOT}" alt="Tor Browser Android bridge settings"/>'
                  '<figcaption>Android bridge settings<cite>Tor Project</cite></figcaption></figure>')
    else:
        guide += f'<p><a href="{ANDROID_SCREENSHOT}">Screenshot of Android bridge settings</a></p>'
    return (
        guide + f'<p><a href="{example_url}">Example bridge drop</a> · '
        f'<a href="{ANDROID_DOWNLOAD}">Official Android download</a> · '
        f'<a href="{ANDROID_SOURCE}">Tor Project Android instructions</a></p>'
    )


def publish_android_once(chat, batch_id, send, *, state_path=STATE_PATH):
    """Send the guide after the first delivered drop. Retain an unknown send without resubmitting it."""
    name, chat_id = chat['username'], chat['id']
    key = f'{name.casefold()}:obfs4:android-v1'
    example = f'https://t.me/{name}/{batch_id}'
    slot = 'multilingual'
    html = render_android(example)
    with open_state(state_path) as db:
        row = db.execute('SELECT message_id FROM setup_posts WHERE edition=? AND slot=?', (key, slot)).fetchone()
        if row:
            if row['message_id'] is None:
                raise RuntimeError('The Android guide has an unconfirmed send. Check Telegram before retrying.')
            return None
        with db:
            db.execute('INSERT OR IGNORE INTO setup_editions (key,anchor,digest) VALUES (?,?,?)',
                       (key, batch_id, sha256(html.encode()).hexdigest()))
            db.execute('INSERT INTO setup_posts (edition,slot,attempted_at) VALUES (?,?,?)',
                       (key, slot, datetime.now(timezone.utc).timestamp()))
        try:
            def publish(body):
                return send('sendRichMessage', {
                    'chat_id': chat_id, 'rich_message': {'html': body}, 'disable_notification': True,
                })

            try:
                sent = publish(html)
            except TelegramRejected as exc:
                if getattr(exc, 'ID', None) != 'PHOTO_FETCH_FAILED':
                    raise
                sent = publish(render_android(example, photo=False))
        except TelegramRejected:
            with db:
                db.execute('DELETE FROM setup_posts WHERE edition=? AND slot=?', (key, slot))
                db.execute('DELETE FROM setup_editions WHERE key=?', (key,))
            raise
        if sent['chat']['id'] != chat_id:
            raise RuntimeError('Unexpected Android guide destination.')
        with db:
            db.execute('UPDATE setup_posts SET message_id=? WHERE edition=? AND slot=?',
                       (sent['message_id'], key, slot))
            db.execute('UPDATE setup_editions SET finished=1 WHERE key=?', (key,))
        return sent['message_id']
