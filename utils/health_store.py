"""Persist scheduled bridge checks, results, and report receipts."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .bridge_db import utc_now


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


def claim_check(database):
    """Lease one due check so interrupted workers can safely retry it."""
    now = datetime.now(timezone.utc)
    timestamp = now.isoformat(timespec='seconds')
    with database.connect(write=True) as db:
        bridge = db.execute(
            """SELECT b.id, b.line, b.transport, s.interval_seconds
               FROM bridge_check_schedules s JOIN bridges b ON b.id=s.bridge_id
               WHERE b.eligibility='approved' AND s.next_check_at<=?
                 AND (s.lease_until IS NULL OR s.lease_until<=?)
               ORDER BY s.next_check_at, s.bridge_id LIMIT 1""",
            (timestamp, timestamp),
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
               WHERE r.rank=1 AND c.checked_at<=?""",
            (since, until, until),
        ).fetchall()
        counts = db.execute(
            """SELECT (SELECT count(*) FROM bridges WHERE first_seen_at>=? AND first_seen_at<=?),
                      (SELECT count(*) FROM publications WHERE state='sent' AND sent_at>=? AND sent_at<=?)""",
            (since, until, since, until),
        ).fetchone()
    return stats, counts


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
