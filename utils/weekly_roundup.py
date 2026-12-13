"""Build the obfs4 weekly roundup from recorded publications and checks."""
from datetime import datetime, timedelta
from html import escape
import sqlite3

CHANNEL = 'tor_bridges'
SETUP_GUIDE = 'https://t.me/tor_bridges/3112'
GROUP_LIMIT = 3
GROUPS = (
    ('iat-mode=2', 'iat_mode', 2), ('iat-mode=1', 'iat_mode', 1),
    ('Port 80', 'port', 80), ('Port 443', 'port', 443),
)
LANGUAGES = [
    ('English','<b>{ok} of {total}</b> bridges in the latest batch connected to Tor. Tests ran from one server. Your network may behave differently.',
     'Tested batch','Setup guide'),
    ('Русский','<b>{ok} из {total}</b> мостов из последней подборки подключились к Tor. Проверка проводилась с одного сервера. В вашей сети результат может отличаться.',
     'Проверенная подборка','Инструкция по настройке'),
    ('简体中文','最新一批中，<b>{total} 条网桥有 {ok} 条成功连接 Tor</b>。检测来自一台服务器，你所在的网络可能有不同表现。',
     '查看已检测网桥','设置指南'),
    ('فارسی','در تازه‌ترین فهرست، <b>{ok} پل از {total} پل</b> به تور وصل شدند. آزمایش از یک سرور انجام شد و نتیجه در شبکهٔ شما ممکن است متفاوت باشد.',
     'پل‌های آزمایش‌شده','راهنمای راه‌اندازی'),
    ('Français','<b>{ok} ponts sur {total}</b> de la dernière liste se sont connectés à Tor. Les tests ont été effectués depuis un seul serveur. Les résultats peuvent varier selon votre réseau.',
     'Ponts testés','Guide de configuration'),
]
DONATION_ADDRESSES = (
    ('Bitcoin (BTC)', 'bc1qmf53ajkcz3se42am49xq5xduvhzjaaajj933n2'),
    ('Dogecoin (DOGE)', 'DEBmVQwukD2kQfvHtymUeNWQuaFXtsKcDQ'),
    ('XRP Ledger (XRP)', 'rQh1RsoKaqqRAV1QdcZ2XHuxYW4ZNd1XXg'),
    ('Solana (SOL)', '3J5Uc1eDFV1CmCBn2JQYSSt1SXzmrYJzvVh7LQwFRAHF'),
    ('Litecoin (LTC)', 'ltc1q7y64hh8fge0r7clcuhru0lanuw266lmsfzgqtv'),
    ('TRON (TRX, USDT TRC-20)', 'TXjoR76t7XPqFAQwrZFDxZK74admWKh2pg'),
)

PENDING = (
    '{n} still awaiting a result.', '{n} ещё ожидают результата.', '还有 {n} 条网桥等待检测。',
    'نتیجهٔ {n} پل هنوز مشخص نیست.', '{n} en attente de résultat.',
)
DIGITS = str.maketrans('0123456789', '۰۱۲۳۴۵۶۷۸۹')


def snapshot(path, now):
    stamp = now.isoformat(timespec='seconds')
    week = (now - timedelta(days=7)).isoformat(timespec='seconds')
    day = (now - timedelta(days=1)).isoformat(timespec='seconds')
    with sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        latest = db.execute("""
            SELECT id, telegram_message_id, coalesce(sent_at,batch_at) AS posted_at
            FROM publications WHERE channel='obfs4' AND state='sent' AND telegram_message_id IS NOT NULL
              AND coalesce(sent_at,batch_at) BETWEEN ? AND ?
            ORDER BY posted_at DESC, id DESC LIMIT 1
        """, (week, stamp)).fetchone()
        if latest is None:
            return None
        batch = db.execute("""
            SELECT count(*) AS total,
                   count(CASE WHEN t.result='ok' AND t.bootstrap_percent=100 THEN 1 END) AS connected,
                   count(CASE WHEN c.result IN ('failed','timeout') OR t.result IN ('failed','timeout')
                              THEN 1 END) AS failed,
                   min(CASE WHEN t.result='ok' AND t.bootstrap_percent=100 THEN t.checked_at END) AS first_ok,
                   max(CASE WHEN t.result='ok' AND t.bootstrap_percent=100 THEN t.checked_at END) AS last_ok
            FROM publication_bridges pb
            LEFT JOIN bridge_checks c ON c.id=(
                SELECT id FROM bridge_checks WHERE method='tcp' AND bridge_id=pb.bridge_id
                  AND checked_at BETWEEN ? AND ? ORDER BY checked_at DESC,id DESC LIMIT 1
            )
            LEFT JOIN bridge_checks t ON t.run_id=c.run_id AND t.method='tor' AND t.checked_at<=?
            WHERE pb.publication_id=?
        """, (max(day, latest['posted_at']), stamp, stamp, latest['id'])).fetchone()
        details = db.execute("""
            WITH published AS (
                SELECT b.id,b.line,b.port,b.iat_mode,max(coalesce(p.sent_at,p.batch_at)) AS last_posted
                FROM bridges b JOIN publication_bridges pb ON b.id=pb.bridge_id
                JOIN publications p ON p.id=pb.publication_id
                WHERE p.channel='obfs4' AND p.state='sent'
                  AND coalesce(p.sent_at,p.batch_at) BETWEEN ? AND ? AND b.eligibility='approved'
                  AND (b.iat_mode IN (1,2) OR b.port IN (80,443))
                GROUP BY b.id
            )
            SELECT b.*,t.result='ok' AND t.bootstrap_percent=100 AS connected
            FROM published b LEFT JOIN bridge_checks c ON c.id=(
                SELECT id FROM bridge_checks WHERE method='tcp' AND bridge_id=b.id
                  AND checked_at BETWEEN ? AND ? ORDER BY checked_at DESC,id DESC LIMIT 1
            )
            LEFT JOIN bridge_checks t ON t.run_id=c.run_id AND t.method='tor' AND t.checked_at<=?
            ORDER BY connected DESC,b.last_posted DESC,b.id DESC
        """, (week, stamp, day, stamp, stamp)).fetchall()
    return latest['telegram_message_id'], batch, details


def check_time(batch, now):
    if not batch['last_ok']:
        return f'Status as of {now:%d %b %Y · %H:%M UTC}'
    first = datetime.fromisoformat(batch['first_ok'])
    last = datetime.fromisoformat(batch['last_ok'])
    if first.strftime('%H:%M') == last.strftime('%H:%M'):
        return f'Successful Tor checks {first:%d %b %Y · %H:%M UTC}'
    if first.date() != last.date():
        return f'Latest successful test {last:%d %b %Y · %H:%M UTC}'
    return f'Successful Tor checks {first:%d %b %Y · %H:%M}–{last:%H:%M UTC}'


def render_weekly(data, now, *, debug=False):
    message_id, batch, details = data
    prefix = '<p>Preview · @tor_bridges</p>' if debug else ''
    html = [prefix + '<h2>obfs4 · Weekly bridge roundup</h2>', f'<p>{check_time(batch, now)}</p>']
    batch_link = f'https://t.me/{CHANNEL}/{message_id}'
    pending = batch['total'] - batch['connected'] - batch['failed']
    for index, (language, phrasing, link_text, setup_text) in enumerate(LANGUAGES):
        if index:
            html.append('<hr/>')
        ok, total, count = map(str, (batch['connected'], batch['total'], pending))
        if language == 'فارسی':
            ok, total, count = (value.translate(DIGITS) for value in (ok, total, count))
        result = phrasing.format(ok=ok, total=total)
        if pending:
            result += ' ' + PENDING[index].format(n=count)
        html.append(f'<h3>{language}</h3><p>{result}</p>'
                    f'<p><a href="{batch_link}">{link_text}</a> · <a href="{SETUP_GUIDE}">{setup_text}</a></p>')

    html.append('<hr/><h3>IAT and ports · Last 7 days</h3>'
                '<p>Copy a full line. A group can include bridges without a successful Tor check in the last 24 hours.</p>')
    for label, field, target in GROUPS:
        group = [row for row in details if row[field] == target]
        connected = sum(row['connected'] == 1 for row in group)
        if not group:
            html.append(f'<p><b>{label}</b> · No bridges posted this week.</p>')
            continue
        shown = f' Showing {GROUP_LIMIT} of {len(group)} lines.' if len(group) > GROUP_LIMIT else ''
        html.append(f'<p><b>{label}</b> · {connected} of {len(group)} passed a Tor check in the last 24 hours.{shown}</p>')
        html.append('<pre>'+'\n'.join(escape(row['line']) for row in group[:GROUP_LIMIT])+'</pre>')
    return ''.join(html)


def render_donation(*, debug=False):
    prefix = '<p>Preview · @tor_bridges</p>' if debug else ''
    return (prefix + '<h2>Support Tor Bridges</h2>'
            '<p>Donations are optional. If you send one, use the network listed below.</p>'
            '<p>Пожертвования добровольные. Если хотите поддержать канал, используйте указанную сеть.</p>'
            '<p>捐赠完全自愿。如需捐赠，请使用下方标明的网络。</p>'
            '<p>کمک مالی اختیاری است. اگر کمک می‌کنید، از شبکهٔ مشخص‌شده استفاده کنید.</p>'
            '<p>Les dons sont facultatifs. Si vous faites un don, utilisez le réseau indiqué.</p><hr/>' +
            ''.join(f'<p><b>{label}</b></p><pre>{address}</pre>' for label, address in DONATION_ADDRESSES))
