"""Persist scheduled bridge checks, results, and report receipts."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .bridge_db import utc_now


RECHECK_SECONDS = 900


@dataclass(frozen=True)
class LatestBatchHealth:
    message_id: int | None
    counts: Counter


def _latest_posts(db, until):
    for channel in ('obfs4', 'vanilla'):
        post = db.execute(
            """SELECT id, channel, telegram_message_id, coalesce(sent_at,batch_at) AS posted_at
               FROM publications WHERE channel=? AND state='sent' AND coalesce(sent_at,batch_at)<=?
               ORDER BY posted_at DESC, id DESC LIMIT 1""",
            (channel, until),
        ).fetchone()
        if post is not None:
            yield post


def schedule_latest(database, now=None):
    """Keep the bridges in each channel's latest post checked after posting and daily."""
    now = now or datetime.now(timezone.utc)
    timestamp = now.isoformat(timespec='seconds')
    cutoff = (now - timedelta(days=1)).isoformat(timespec='seconds')
    retry_window = (now + timedelta(seconds=RECHECK_SECONDS)).isoformat(timespec='seconds')
    with database.connect(write=True) as db:
        for post in _latest_posts(db, timestamp):
            db.execute(
                """INSERT INTO bridge_check_schedules (bridge_id, next_check_at)
                   SELECT b.id, ?
                   FROM publication_bridges pb JOIN bridges b ON b.id=pb.bridge_id
                   WHERE pb.publication_id=? AND b.eligibility='approved'
                     AND NOT EXISTS (
                         SELECT 1 FROM bridge_checks
                         WHERE bridge_id=b.id AND method='tcp' AND checked_at>=? AND checked_at<=?
                     )
                   ON CONFLICT(bridge_id) DO UPDATE SET next_check_at=excluded.next_check_at
                   WHERE bridge_check_schedules.lease_token IS NULL
                     AND bridge_check_schedules.next_check_at>?""",
                (timestamp, post['id'], max(cutoff, post['posted_at']), timestamp, retry_window),
            )


def seed_recent(database, limit):
    """Check a small sample of recently published bridges once per day."""
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=7)).isoformat(timespec='seconds')
    with database.connect(write=True) as db:
        for transport in ('obfs4', 'vanilla'):
            recent = db.execute(
                """SELECT pb.bridge_id FROM publications p
                   JOIN publication_bridges pb ON pb.publication_id=p.id
                   JOIN bridges b ON b.id=pb.bridge_id
                   WHERE p.channel=? AND p.state='sent' AND b.eligibility='approved'
                     AND coalesce(p.sent_at,p.batch_at)>=?
                   GROUP BY pb.bridge_id ORDER BY max(coalesce(p.sent_at,p.batch_at)) DESC, pb.bridge_id DESC
                   LIMIT ?""",
                (transport, cutoff, limit),
            ).fetchall()
            db.executemany(
                """INSERT INTO bridge_check_schedules (bridge_id, next_check_at, interval_seconds)
                   VALUES (?, ?, 86400) ON CONFLICT(bridge_id) DO UPDATE SET interval_seconds=86400""",
                ((row['bridge_id'], now.isoformat(timespec='seconds')) for row in recent),
            )


def claim_check(database, *, transport=None):
    """Lease one due check so interrupted workers can safely retry it."""
    now = datetime.now(timezone.utc)
    timestamp = now.isoformat(timespec='seconds')
    with database.connect(write=True) as db:
        bridge = db.execute(
            """SELECT b.id, b.line, b.transport, s.interval_seconds
               FROM bridge_check_schedules s JOIN bridges b ON b.id=s.bridge_id
               WHERE b.eligibility='approved' AND s.next_check_at<=?
                 AND (s.lease_until IS NULL OR s.lease_until<=?)
                 AND (? IS NULL OR b.transport=?)
               ORDER BY EXISTS (
                   SELECT 1 FROM publication_bridges pb JOIN publications p ON p.id=pb.publication_id
                   WHERE pb.bridge_id=b.id AND p.state='queued' AND p.attempt_count=0 AND p.health_wait_until>?
               ) DESC, s.next_check_at, s.bridge_id LIMIT 1""",
            (timestamp, timestamp, transport, transport, timestamp),
        ).fetchone()
        if bridge is None:
            return None
        token = uuid4().hex
        expires = (now + timedelta(minutes=5)).isoformat(timespec='seconds')
        db.execute('UPDATE bridge_check_schedules SET lease_token=?, lease_until=? WHERE bridge_id=?',
                   (token, expires, bridge['id']))
        return bridge, token


def record_check(database, bridge_id, token, method, result):
    with database.connect(write=True) as db:
        db.execute(
            """INSERT INTO bridge_checks
                   (run_id, bridge_id, method, result, checked_at, duration_ms, reason, bootstrap_percent)
               SELECT ?, ?, ?, ?, ?, ?, ?, ? FROM bridge_check_schedules
               WHERE bridge_id=? AND lease_token=?""",
            (token, bridge_id, method, result.status, utc_now(), result.duration_ms, result.reason,
             result.bootstrap_percent, bridge_id, token),
        )


def previous_check_failed(database, bridge_id, token):
    """Whether the preceding completed measurement in the last day was a failure."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec='seconds')
    with database.connect() as db:
        row = db.execute(
            """SELECT coalesce(tor.result, tcp.result) AS outcome
               FROM bridge_checks tcp LEFT JOIN bridge_checks tor ON tor.run_id=tcp.run_id AND tor.method='tor'
               WHERE tcp.bridge_id=? AND tcp.method='tcp' AND tcp.run_id!=? AND tcp.checked_at>=?
                 AND (tcp.result IN ('failed', 'timeout') OR tor.result IN ('ok', 'failed', 'timeout'))
               ORDER BY tcp.checked_at DESC, tcp.id DESC LIMIT 1""",
            (bridge_id, token, cutoff),
        ).fetchone()
    return row is not None and row['outcome'] in ('failed', 'timeout')


def finish_check(database, bridge_id, token, *, retry_after=None):
    with database.connect(write=True) as db:
        schedule = db.execute(
            'SELECT interval_seconds FROM bridge_check_schedules WHERE bridge_id=? AND lease_token=?',
            (bridge_id, token),
        ).fetchone()
        if schedule is None:
            return
        interval = retry_after or schedule['interval_seconds']
        if interval is None:
            db.execute('DELETE FROM bridge_check_schedules WHERE bridge_id=? AND lease_token=?',
                       (bridge_id, token))
        else:
            next_check = datetime.now(timezone.utc) + timedelta(seconds=interval)
            db.execute(
                """UPDATE bridge_check_schedules SET next_check_at=?, lease_token=NULL, lease_until=NULL
                   WHERE bridge_id=? AND lease_token=?""",
                (next_check.isoformat(timespec='seconds'), bridge_id, token),
            )


def report_snapshot(database, now):
    since = (now - timedelta(days=1)).isoformat(timespec='seconds')
    until = now.isoformat(timespec='seconds')
    with database.connect() as db:
        db.execute('BEGIN')
        stats = db.execute(
            """WITH latest_runs AS (
                   SELECT bridge_id, run_id, row_number() OVER (
                       PARTITION BY bridge_id ORDER BY checked_at DESC, id DESC
                   ) AS rank
                   FROM bridge_checks WHERE method='tcp' AND checked_at>=? AND checked_at<=?
               )
               SELECT b.transport, c.method, c.result, c.duration_ms
               FROM latest_runs r JOIN bridge_checks c ON c.run_id=r.run_id
               JOIN bridges b ON b.id=r.bridge_id
               WHERE r.rank=1 AND b.transport IN ('obfs4', 'vanilla') AND c.checked_at<=?""",
            (since, until, until),
        ).fetchall()
        counts = db.execute(
            """SELECT (SELECT count(*) FROM bridges WHERE first_seen_at>=? AND first_seen_at<=?
                       AND transport IN ('obfs4', 'vanilla')),
                      (SELECT count(*) FROM publications WHERE state='sent' AND sent_at>=? AND sent_at<=?)""",
            (since, until, since, until),
        ).fetchone()
        batches = {}
        for post in _latest_posts(db, until):
            results = db.execute(
                """SELECT CASE WHEN tcp.result IN ('failed', 'timeout') THEN 'port_failed'
                               WHEN tor.result='ok' THEN 'connected'
                               WHEN tor.result IN ('failed', 'timeout') THEN 'tor_failed'
                               ELSE 'pending' END AS outcome
                   FROM publication_bridges pb
                   LEFT JOIN bridge_checks tcp ON tcp.id=(
                       SELECT id FROM bridge_checks
                       WHERE bridge_id=pb.bridge_id AND method='tcp' AND checked_at>=? AND checked_at<=?
                       ORDER BY checked_at DESC, id DESC LIMIT 1
                   )
                   LEFT JOIN bridge_checks tor ON tor.run_id=tcp.run_id AND tor.method='tor' AND tor.checked_at<=?
                   WHERE pb.publication_id=?""",
                (max(since, post['posted_at']), until, until, post['id']),
            )
            batches[post['channel']] = LatestBatchHealth(
                post['telegram_message_id'], Counter(row['outcome'] for row in results)
            )
    return stats, counts, batches


def reserve_report(database, day, channel, *, language='en'):
    with database.connect(write=True) as db:
        return bool(db.execute(
            """INSERT INTO bridge_health_reports (report_date, channel, language, attempted_at, state)
               VALUES (?, ?, ?, ?, 'sending') ON CONFLICT(report_date, channel, language) DO NOTHING""",
            (day, channel.casefold(), language, utc_now()),
        ).rowcount)


def finish_report(database, day, channel, message_id=None, *, language='en'):
    state = 'sent' if message_id is not None else 'uncertain'
    with database.connect(write=True) as db:
        db.execute(
            """UPDATE bridge_health_reports SET state=?, telegram_message_id=?
               WHERE report_date=? AND channel=? AND language=? AND state='sending'""",
            (state, message_id, day, channel.casefold(), language),
        )
