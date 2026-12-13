"""Record cron health and send an alert only when an incident changes state."""
from contextlib import contextmanager, closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import sqlite3

from .bridge_db import DEFAULT_DB_PATH
from .telegram_api import TelegramRejected

STATE = DEFAULT_DB_PATH.with_name('ops_alerts.sqlite3')
WEEKLY_STATE = DEFAULT_DB_PATH.with_name('weekly_roundup.sqlite3')
DEBUG_CHANNEL = 'teletor_debug_channel'
EMPTY_RUNS = 3
STUCK_MINUTES = 15


@dataclass(frozen=True)
class Job:
    name: str
    cron: str
    grace: int
    enable_separately: bool = False

    def latest_due(self, now):
        minute_field, hour_field, day, month, weekday_field = self.cron.split()
        if (day, month) != ('*', '*'):
            raise ValueError(f'Unsupported cron schedule for {self.name}')
        hours, minutes = cron_values(hour_field, 23), cron_values(minute_field, 59)
        weekdays = {(value - 1) % 7 for value in cron_values(weekday_field, 6)}
        latest = (now - timedelta(minutes=self.grace)).replace(second=0, microsecond=0)
        for offset in range(8):
            day = latest - timedelta(days=offset)
            if day.weekday() not in weekdays:
                continue
            for hour in reversed(hours):
                for minute in reversed(minutes):
                    slot = day.replace(hour=hour, minute=minute)
                    if slot <= latest:
                        return slot
        raise ValueError(f'No schedule window for {self.name}')


def cron_values(field, maximum):
    values = set()
    for part in field.split(','):
        span, _, step = part.partition('/')
        if span == '*':
            start, end = 0, maximum
        else:
            first, _, last = span.partition('-')
            start, end = int(first), int(last or first)
        values.update(range(start, end + 1, int(step or 1)))
    return sorted(values)


# Cron uses Sunday=0 and Python uses Monday=0. Expected slots use UTC.
JOBS = {
    'intake': Job('Bridge email intake and publishing', '5 0,12 * * *', 12),
    'requests': Job('Bridge email requests', '5 4,8,16,20 * * *', 10),
    'retries': Job('Telegram delivery retry job', '2-57/5 * * * *', 3),
    'probes': Job('Bridge health probes', '*/10 * * * *', 6),
    'debug-report': Job('Debug health report', '25 12 * * *', 8),
    'public-report': Job('Public health reports', '45 12 * * *', 8),
    'weekly': Job('Weekly obfs4 roundup', '35 12 * * 1', 10),
    'growth-collect': Job('Channel growth metrics collection', '14,29,44,59 * * * *', 8, True),
    'growth-summary': Job('Weekly debug growth summary', '15 13 * * 1', 10, True),
}


def utc_now():
    return datetime.now(timezone.utc)


def timestamp(value):
    return int(value.timestamp())


@contextmanager
def open_state(path=STATE, now=None):
    path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS job_runs (
                id INTEGER PRIMARY KEY, job TEXT NOT NULL, started INTEGER NOT NULL,
                finished INTEGER, exit_code INTEGER
            );
            CREATE INDEX IF NOT EXISTS job_runs_by_slot ON job_runs(job, started);
            CREATE TABLE IF NOT EXISTS vanilla_intake (
                id INTEGER PRIMARY KEY, checked INTEGER NOT NULL, valid_bridges INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS incidents (key TEXT PRIMARY KEY, label TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS notices (
                id INTEGER PRIMARY KEY, text TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
                attempted INTEGER, message_id INTEGER
            );
        """)
        with db:
            db.execute("INSERT OR IGNORE INTO settings VALUES ('enabled',?)", (timestamp(now or utc_now()),))
        yield db


def start_job(db, slug, now):
    with db:
        return db.execute('INSERT INTO job_runs (job,started) VALUES (?,?)',
                          (slug, timestamp(now))).lastrowid


def finish_job(db, run_id, exit_code, now):
    with db:
        db.execute('UPDATE job_runs SET finished=?,exit_code=? WHERE id=?',
                   (timestamp(now), exit_code, run_id))


def record_vanilla(valid_count, path=STATE, now=None):
    now = now or utc_now()
    with open_state(path, now) as db, db:
        db.execute('INSERT INTO vanilla_intake (checked,valid_bridges) VALUES (?,?)',
                   (timestamp(now), valid_count))


def job_incidents(db, now, jobs=JOBS):
    enabled, = db.execute("SELECT value FROM settings WHERE key='enabled'").fetchone()
    job_starts = dict(db.execute("SELECT key,value FROM settings WHERE key LIKE 'enabled:%'"))
    for slug, job in jobs.items():
        started = job_starts.get(f'enabled:{slug}', None if job.enable_separately else enabled)
        if started is None:
            continue
        slot = job.latest_due(now)
        start = timestamp(slot)
        if start < started:
            continue
        completed, observed = db.execute("""
            SELECT count(CASE WHEN exit_code=0 THEN 1 END), count(*)
            FROM job_runs WHERE job=? AND started BETWEEN ? AND ?
        """, (slug, start, timestamp(now))).fetchone()
        if not completed:
            reason = 'did not complete successfully' if observed else 'did not start'
            yield f'job:{slug}', job.name, f'The run due at {slot:%d %b %H:%M UTC} {reason}.'


def intake_incident(db):
    last = db.execute(
        'SELECT valid_bridges FROM vanilla_intake ORDER BY checked DESC,id DESC LIMIT ?', (EMPTY_RUNS,)
    ).fetchall()
    if len(last) == EMPTY_RUNS and all(row[0] == 0 for row in last):
        yield ('vanilla:empty', 'Vanilla intake is empty',
               f'{EMPTY_RUNS} consecutive successful mailbox reads yielded no valid vanilla bridges.')


def delivery_incidents(bridge_path, weekly_path, now):
    cutoff = now - timedelta(minutes=STUCK_MINUTES)
    stale = cutoff.isoformat(timespec='seconds')
    with closing(sqlite3.connect(bridge_path.resolve().as_uri()+'?mode=ro', uri=True, timeout=15)) as db:
        waiting_too_long = ''
        args = (stale, stale, stale)
        if db.execute('PRAGMA user_version').fetchone()[0] >= 6:
            waiting_too_long = "OR (state='queued' AND attempt_count=0 AND health_wait_until<=?)"
            args += (stale,)
        for channel, count in db.execute(f"""
            SELECT channel,count(*) FROM publications
            WHERE state='uncertain' OR (state='sending' AND coalesce(attempted_at,scheduled_at)<=?)
               OR (state='queued' AND (
                   (attempt_count>0 AND scheduled_at<=?)
                   OR (attempt_count>=3 AND last_error IS NOT NULL AND batch_at<=?)
               ))
               {waiting_too_long}
            GROUP BY channel
        """, args):
            yield f'bridges:{channel}', f'Stuck Telegram send · {channel}', f'{count} bridge batch(es) need attention.'
        for channel, count in db.execute("""
            SELECT r.channel,count(*) FROM bridge_health_reports r
            WHERE (r.state='uncertain' OR (r.state='sending' AND r.attempted_at<=?))
              AND NOT EXISTS (
                  SELECT 1 FROM bridge_health_reports newer WHERE newer.channel=r.channel
                    AND newer.language=r.language AND newer.report_date>r.report_date AND newer.state='sent'
              )
            GROUP BY r.channel
        """, (stale,)):
            yield f'reports:{channel}', f'Stuck health report send · {channel}', f'{count} report send(s) need attention.'
    if weekly_path.is_file():
        with closing(sqlite3.connect(weekly_path.resolve().as_uri()+'?mode=ro', uri=True, timeout=15)) as db:
            columns = {row[1] for row in db.execute('PRAGMA table_info(receipts)')}
            if 'attempted_at' in columns and db.execute("""
                SELECT 1 FROM receipts WHERE message_id IS NULL AND attempted_at<=? LIMIT 1
            """, (timestamp(cutoff),)).fetchone():
                yield ('weekly:send', 'Stuck weekly Telegram send', 'A weekly roundup or donation send needs reconciliation.')


def observe(db, bridge_path, weekly_path, now, *, jobs=JOBS, preview=False):
    """Persist incident transitions and enqueue both alerts and clear messages."""
    with db:
        db.execute('BEGIN IMMEDIATE')
        current = {
            key: (label, detail) for key, label, detail in (
                *job_incidents(db, now, jobs), *intake_incident(db),
                *delivery_incidents(bridge_path, weekly_path, now),
            )
        }
        active = dict(db.execute('SELECT key,label FROM incidents'))
        changes = []
        prefix = 'TEST · ' if preview else ''
        for key, (label, detail) in current.items():
            if key not in active:
                db.execute('INSERT INTO incidents VALUES (?,?)', (key, label))
                changes.append(f'{prefix}⚠️ Teletor alert\n{label}\n{detail}')
        for key, label in active.items():
            if key not in current:
                db.execute('DELETE FROM incidents WHERE key=?', (key,))
                changes.append(f'{prefix}✅ Teletor cleared\n{label}')
        db.executemany('INSERT INTO notices (text) VALUES (?)', ((text,) for text in changes))
    return changes


def deliver(db, chat_id, send, *, now=None):
    """Retry explicit rejections, but never repeat a submission of unknown outcome."""
    now = now or utc_now()
    with db:
        db.execute("""
            UPDATE notices SET state='uncertain' WHERE state='sending' AND attempted<=?
        """, (timestamp(now - timedelta(minutes=5)),))
    while True:
        with db:
            db.execute('BEGIN IMMEDIATE')
            notice = db.execute("SELECT id,text FROM notices WHERE state='queued' ORDER BY id LIMIT 1").fetchone()
            if notice is None:
                return
            notice_id, text = notice
            db.execute("UPDATE notices SET state='sending',attempted=? WHERE id=?",
                       (timestamp(now), notice_id))
        try:
            message = send('sendMessage', {'chat_id': chat_id, 'text': text})
            if message['chat']['id'] != chat_id:
                raise RuntimeError('Telegram returned a different alert destination')
        except TelegramRejected:
            with db:
                db.execute("UPDATE notices SET state='queued' WHERE id=?", (notice_id,))
            raise
        except Exception:
            with db:
                db.execute("UPDATE notices SET state='uncertain' WHERE id=?", (notice_id,))
            raise
        with db:
            db.execute("UPDATE notices SET state='sent',message_id=? WHERE id=?", (message['message_id'], notice_id))
