"""Collect aggregate Telegram counts without storing post text or member details."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from statistics import median

from .bridge_db import BridgeDatabase

CHANNELS = {'obfs4': 'tor_bridges', 'vanilla': 'vanilla_bridges'}
GROWTH_TARGETS = {'obfs4': 150, 'vanilla': 80}
AGE_SECONDS = 48 * 3600
WINDOW_SECONDS = 3600
LOOKBACK_DAYS = 9
LANGUAGES = {'en': 'English', 'ru': 'Russian', 'zh': 'Chinese', 'fa': 'Persian', 'fr': 'French', 'multilingual': 'Multilingual'}
TYPES = {
    'bridge': 'Bridge drops', 'health': 'Daily health reports', 'roundup': 'Weekly roundup',
    'donation': 'Donation post', 'menu': 'Start Here', 'guide': 'Setup guides',
}


@dataclass(frozen=True)
class Post:
    channel: str
    message_id: int
    kind: str
    language: str
    receipt_at: int


@contextmanager
def open_metrics(path):
    path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE IF NOT EXISTS subscriber_counts (
                channel TEXT NOT NULL, day TEXT NOT NULL, captured_at INTEGER NOT NULL,
                members INTEGER NOT NULL, PRIMARY KEY (channel, day)
            );
            CREATE TABLE IF NOT EXISTS post_metrics (
                channel TEXT NOT NULL, message_id INTEGER NOT NULL, kind TEXT NOT NULL,
                language TEXT NOT NULL, published_at INTEGER NOT NULL, captured_at INTEGER NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('48h','late','unavailable')),
                views INTEGER, forwards INTEGER, reactions INTEGER,
                PRIMARY KEY (channel, message_id)
            );
            CREATE INDEX IF NOT EXISTS post_metrics_age ON post_metrics(channel, published_at);
            CREATE TABLE IF NOT EXISTS weekly_summaries (
                week_end TEXT PRIMARY KEY, message_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS weekly_trust (
                channel TEXT NOT NULL, week_start TEXT NOT NULL,
                leaves INTEGER NOT NULL CHECK (leaves>=0), mutes INTEGER NOT NULL CHECK (mutes>=0),
                PRIMARY KEY (channel, week_start)
            );
        """)
        yield db


def readonly(path):
    return closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True, timeout=15))


def timestamp(moment):
    return int(moment.timestamp())


def weekly_receipts(source_dir, chat_id, since):
    path = source_dir / 'weekly_roundup.sqlite3'
    if not path.is_file():
        return []
    with readonly(path) as source:
        columns = {row[1] for row in source.execute('PRAGMA table_info(receipts)')}
        if 'attempted_at' not in columns:
            return []
        return source.execute("""
            SELECT message_id,kind,attempted_at FROM receipts
            WHERE chat_id=? AND message_id IS NOT NULL AND attempted_at>=? ORDER BY attempted_at
        """, (chat_id, since)).fetchall()


def due_posts(db, channel, chat_id, source_dir, bridge_db, now):
    """Reuse successful publication receipts. Telegram supplies the final post timestamp."""
    name = CHANNELS[channel]
    oldest = now - timedelta(days=LOOKBACK_DAYS)
    latest = timestamp(now) - AGE_SECONDS
    candidates = []
    with readonly(bridge_db) as source:
        for mid, when in source.execute("""
            SELECT telegram_message_id, sent_at FROM publications
            WHERE channel=? AND state='sent' AND telegram_message_id IS NOT NULL AND sent_at>=?
        """, (channel, oldest.isoformat(timespec='seconds'))):
            candidates.append(Post(name, mid, 'bridge', '', timestamp(datetime.fromisoformat(when))))
        for mid, language, when in source.execute("""
            SELECT telegram_message_id, language, attempted_at FROM bridge_health_reports
            WHERE channel=? AND state='sent' AND telegram_message_id IS NOT NULL AND attempted_at>=?
        """, ('@'+name, oldest.isoformat(timespec='seconds'))):
            candidates.append(Post(name, mid, 'health', language, timestamp(datetime.fromisoformat(when))))

    candidates.extend(Post(name, mid, kind, '', when)
                      for mid, kind, when in weekly_receipts(source_dir, chat_id, timestamp(oldest)))

    setup_path = source_dir / 'setup_guides.sqlite3'
    if setup_path.is_file():
        with readonly(setup_path) as source:
            prefix = f'{name}:{channel}:'
            for mid, slot, when in source.execute("""
                SELECT message_id,slot,attempted_at FROM setup_posts
                WHERE substr(edition,1,length(?))=? AND message_id IS NOT NULL AND attempted_at>=?
            """, (prefix, prefix, timestamp(oldest))):
                kind = 'menu' if slot == 'menu' else 'guide'
                candidates.append(Post(name, mid, kind, '' if kind == 'menu' else slot, int(when)))

    recorded = {row[0] for row in db.execute(
        'SELECT message_id FROM post_metrics WHERE channel=? AND published_at>=?', (name, timestamp(oldest)),
    )}
    return sorted({post.message_id: post for post in candidates
                   if post.message_id not in recorded and post.receipt_at <= latest}.values(),
                  key=lambda post: (post.receipt_at, post.message_id))


def member_count(db, app, name, chat_id, clock):
    day = clock().date().isoformat()
    if db.execute('SELECT 1 FROM subscriber_counts WHERE channel=? AND day=?', (name, day)).fetchone():
        return
    members = app.get_chat_members_count(chat_id)
    captured = clock()
    with db:
        db.execute('INSERT OR IGNORE INTO subscriber_counts VALUES (?,?,?,?)',
                   (name, captured.date().isoformat(), timestamp(captured), members))


def capture_posts(db, app, chat_id, posts, clock):
    for offset in range(0, len(posts), 50):
        batch = posts[offset:offset+50]
        messages = {message.id: message for message in app.get_messages(chat_id, [p.message_id for p in batch])}
        captured = timestamp(clock())
        rows = []
        for post in batch:
            message = messages.get(post.message_id)
            published = post.receipt_at
            views = forwards = reactions = None
            if message and not message.empty and message.date:
                published = timestamp(message.date)
                age = captured - published
                if age < AGE_SECONDS:
                    continue
                status = '48h' if age < AGE_SECONDS + WINDOW_SECONDS else 'late'
                views, forwards = message.views, message.forwards
                if message.reactions is not None:
                    reactions = sum(item.count for item in message.reactions.reactions)
                elif views is not None:
                    reactions = 0
            else:
                status = 'unavailable'
            rows.append((post.channel, post.message_id, post.kind, post.language, published,
                         captured, status, views, forwards, reactions))
        with db:
            db.executemany('INSERT OR IGNORE INTO post_metrics VALUES (?,?,?,?,?,?,?,?,?,?)', rows)


def week_dates(now):
    today = now.astimezone(timezone.utc).date()
    end = today - timedelta(days=today.weekday())
    return end - timedelta(days=7), end


def record_trust(db, channel, week, leaves, mutes):
    with db:
        db.execute("""INSERT INTO weekly_trust (channel,week_start,leaves,mutes) VALUES (?,?,?,?)
                      ON CONFLICT(channel,week_start) DO UPDATE SET leaves=excluded.leaves,mutes=excluded.mutes""",
                   (channel, week.isoformat(), leaves, mutes))


def bridge_coverage(path, start, end):
    coverage = {kind: [0, 0] for kind in CHANNELS}
    vanilla_days = set()
    with readonly(path) as db:
        db.row_factory = sqlite3.Row
        first_check = db.execute('SELECT min(checked_at) FROM bridge_checks').fetchone()[0]
        first_day = datetime.fromisoformat(first_check).date() if first_check else end
        tracked = max(start, first_day)
        for post in db.execute("""SELECT id,channel,sent_at,coalesce(attempted_at,sent_at) AS cutoff
                                  FROM publications WHERE state='sent' AND telegram_message_id IS NOT NULL
                                    AND sent_at>=? AND sent_at<?""", (tracked.isoformat(), end.isoformat())):
            kind = post['channel']
            cutoff = datetime.fromisoformat(post['cutoff'])
            yesterday = (cutoff - timedelta(days=1)).isoformat(timespec='seconds')
            checks = BridgeDatabase._publication_health(db, post['id'], kind, yesterday, post['cutoff'], False)
            verified = any(check['health'] == 'verified' for check in checks)
            coverage[kind][0] += verified
            coverage[kind][1] += 1
            if kind == 'vanilla' and verified:
                vanilla_days.add(post['sent_at'][:10])
    days = max(0, (end - tracked).days)
    return coverage, (days - len(vanilla_days), days)


def four_week_scorecard(db, end, bridge_db):
    start = end - timedelta(weeks=4)
    window_start, window_end = (timestamp(datetime.combine(day, datetime.min.time(), timezone.utc))-AGE_SECONDS
                                for day in (start, end))
    result = [f'\n🎯 Four-week scorecard · {start:%d %b}–{end-timedelta(days=1):%d %b %Y} UTC']
    coverage, vanilla_days = bridge_coverage(bridge_db, start, end) if bridge_db is not None else ({}, (0, 0))
    for kind, name in CHANNELS.items():
        result.append(f'\n@{name}')
        sizes = db.execute("""SELECT day,members FROM subscriber_counts WHERE channel=?
                              AND day BETWEEN ? AND ? ORDER BY day""",
                           (name, start.isoformat(), end.isoformat())).fetchall()
        growth = 'baseline still forming'
        if len(sizes) >= 2:
            first, last = sizes[0], sizes[-1]
            elapsed = (date.fromisoformat(last['day']) - date.fromisoformat(first['day'])).days
            unit = 'day' if elapsed == 1 else 'days'
            growth = f'{last["members"]-first["members"]:+,} net in {elapsed} {unit}'
        result.append(f'👥 {growth} · four-week target +{GROWTH_TARGETS[kind]:,}')

        rows = db.execute("""SELECT kind,views,forwards FROM post_metrics WHERE channel=?
                             AND kind IN ('bridge','health','roundup') AND status='48h' AND views IS NOT NULL
                             AND published_at>=? AND published_at<? ORDER BY kind""",
                          (name, window_start, window_end)).fetchall()
        for group in ('bridge', 'health', 'roundup'):
            samples = [row for row in rows if row['kind'] == group]
            if not samples:
                continue
            paired = [row for row in samples if row['forwards'] is not None]
            views = sum(row['views'] for row in paired)
            rate = f'{1000*sum(row["forwards"] for row in paired)/views:.1f} forwards/1k views' if views else 'forward rate unavailable'
            result.append(f'{TYPES[group]} · {len(samples)} measured · {median(row["views"] for row in samples):,.0f} median views · {rate}')
        if not rows:
            result.append('👁 48-hour engagement baseline still forming')

        passed, total = coverage.get(kind, (0, 0))
        result.append(f'🌉 {passed}/{total} drops had a verified bridge before posting' if total
                      else '🌉 Verified-drop coverage unavailable')
        if kind == 'vanilla' and vanilla_days[1]:
            result.append(f'{vanilla_days[0]}/{vanilla_days[1]} tracked days without a verified vanilla drop')
        weeks, leaves, mutes = db.execute("""SELECT count(*),sum(leaves),sum(mutes) FROM weekly_trust
                                            WHERE channel=? AND week_start>=? AND week_start<?""",
                                         (name, start.isoformat(), end.isoformat())).fetchone()
        result.append(f'🔕 {leaves:,} leaves · {mutes:,} mutes · {weeks}/4 weeks recorded' if weeks
                      else '🔕 Leaves and mutes · awaiting admin stats')
    return result


def roundup_engagement(db, now, receipts):
    lines = ['\n📣 obfs4 weekly update · 48-hour results']
    name = CHANNELS['obfs4']
    cutoff = timestamp(now - timedelta(weeks=4, hours=48, minutes=60))
    rows = db.execute("""SELECT message_id,published_at,status,views,forwards FROM post_metrics
                         WHERE channel=? AND kind='roundup' AND published_at>=?""", (name, cutoff)).fetchall()
    measured = {row['message_id']: row for row in rows}
    published = {mid: when for mid, kind, when in receipts if kind == 'roundup' and when >= cutoff}
    published.update((row['message_id'], row['published_at']) for row in rows)
    for mid, when in sorted(published.items(), key=lambda item: item[1], reverse=True):
        row = measured.get(mid)
        day = datetime.fromtimestamp(when, timezone.utc)
        due = day + timedelta(hours=48)
        if row and row['status'] == '48h':
            views = f'{row["views"]:,} views' if row['views'] is not None else 'views unavailable'
            forwards = f'{row["forwards"]:,} forwards' if row['forwards'] is not None else 'forwards unavailable'
            status = f'{views} · {forwards}'
        elif now < due + timedelta(seconds=WINDOW_SECONDS) and row is None:
            status = f'check due {due:%d %b %H:%M} UTC'
        else:
            status = '48-hour measurement unavailable'
        lines.append(f'{day:%d %b} · #{mid} · {status}')
    if not published:
        lines.append('Awaiting the first tracked weekly update.')
    return lines


def weekly_summary(db, now, *, preview=False, bridge_db=None, receipts=()):
    start, end = week_dates(now)
    window_start, window_end = (timestamp(datetime.combine(date, datetime.min.time(), timezone.utc))-AGE_SECONDS
                                for date in (start, end))
    prefix = 'TEST · ' if preview else ''
    result = [
        f'{prefix}📊 Teletor growth · {start:%d %b}–{end-timedelta(days=1):%d %b %Y} UTC',
        'Post stats use the 48–49 hour window. Posts are grouped by the week their 48-hour check was due.',
    ]
    result.extend(roundup_engagement(db, now, receipts))
    result.extend(four_week_scorecard(db, end, bridge_db))
    result.append('\n📅 Last week by channel')
    for name in CHANNELS.values():
        sizes = dict(db.execute('SELECT day,members FROM subscriber_counts WHERE channel=? AND day IN (?,?)',
                                (name, start.isoformat(), end.isoformat())))
        start_count, end_count = (sizes.get(date.isoformat()) for date in (start, end))
        trend = f'{end_count-start_count:+,} net in 7 days' if None not in (start_count, end_count) else '7-day change unavailable'
        ending = f'{end_count:,} subscribers' if end_count is not None else 'Monday subscriber count unavailable'
        result.append(f'\n@{name}\n{ending} · {trend}')
        samples = db.execute("""
            SELECT kind,language,status,views,forwards,reactions FROM post_metrics
            WHERE channel=? AND published_at>=? AND published_at<? ORDER BY kind,language
        """, (name, window_start, window_end)).fetchall()
        groups = {}
        for entry in samples:
            if entry['status']=='48h' and entry['views'] is not None:
                groups.setdefault((entry['kind'],entry['language']), []).append(entry)
        order = {language: index for index, language in enumerate(LANGUAGES)}
        for kind, language in sorted(groups, key=lambda group: (
            tuple(TYPES).index(group[0]) if group[0] in TYPES else len(TYPES),
            order.get(group[1].removesuffix('-CN'), len(order)), group[1],
        )):
            entries = groups[kind, language]
            label = TYPES.get(kind, kind)
            if language:
                label += ' · ' + LANGUAGES.get(language.removesuffix('-CN'), language)
            view_median = median(row['views'] for row in entries)
            paired = [row for row in entries if row['forwards'] is not None]
            denom = sum(row['views'] for row in paired)
            forwards = (f'{1000*sum(row["forwards"] for row in paired)/denom:.1f} forwards/1k views'
                        if denom else 'forward rate unavailable')
            reaction_counts = [row['reactions'] for row in entries if row['reactions'] is not None]
            reactions = f'{sum(reaction_counts):,} reactions' if reaction_counts else 'reactions unavailable'
            sample_size = '1 post' if len(entries) == 1 else f'{len(entries)} posts'
            result.append(f'{label} · {sample_size} · {view_median:,.0f} median views · {forwards} · {reactions}')
        late = sum(row['status']=='late' for row in samples)
        unavailable = sum(row['status']=='unavailable' or (row['status']=='48h' and row['views'] is None)
                          for row in samples)
        result.append(f'{sum(map(len,groups.values()))} on time · {late} late · {unavailable} unavailable')
    return '\n'.join(result)
