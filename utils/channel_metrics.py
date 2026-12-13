"""Collect aggregate Telegram counts without storing post text or member details."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from statistics import median

CHANNELS = {'obfs4': 'tor_bridges', 'vanilla': 'vanilla_bridges'}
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
        """)
        yield db


def readonly(path):
    return closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True, timeout=15))


def timestamp(moment):
    return int(moment.timestamp())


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

    weekly_path = source_dir / 'weekly_roundup.sqlite3'
    if weekly_path.is_file():
        with readonly(weekly_path) as source:
            columns = {row[1] for row in source.execute('PRAGMA table_info(receipts)')}
            if 'attempted_at' in columns:
                for mid, kind, when in source.execute("""
                    SELECT message_id, kind, attempted_at FROM receipts
                    WHERE chat_id=? AND message_id IS NOT NULL AND attempted_at>=?
                """, (chat_id, timestamp(oldest))):
                    candidates.append(Post(name, mid, kind, '', when))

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


def weekly_summary(db, now, *, preview=False):
    start, end = week_dates(now)
    window_start, window_end = (timestamp(datetime.combine(date, datetime.min.time(), timezone.utc))-AGE_SECONDS
                                for date in (start, end))
    prefix = 'TEST · ' if preview else ''
    result = [
        f'{prefix}📊 Teletor growth · {start:%d %b}–{end-timedelta(days=1):%d %b %Y} UTC',
        'Post stats use the 48–49 hour window. Posts are grouped by the week their 48-hour check was due.',
    ]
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
