"""SQLite storage for bridge intake and Telegram publication history."""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from uuid import uuid4

from .extract_bridges import parse_bridge


DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / 'bridges.sqlite3'
SCHEMA_PATH = Path(__file__).with_name('bridge_schema.sql')
HEALTH_SCHEMA_PATH = Path(__file__).with_name('bridge_health_schema.sql')
HEALTH_WAIT_MINUTES = 20


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class BridgeDatabase:
    def __init__(self, path=DEFAULT_DB_PATH):
        self.path = Path(path)
        # Bridge addresses and their publication history stay local by default.
        try:
            self.path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        with self.connect() as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == 0:
                db.executescript(SCHEMA_PATH.read_text(encoding='utf-8'))
                version = db.execute('PRAGMA user_version').fetchone()[0]
            elif version == 1:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('PRAGMA user_version').fetchone()[0] == 1:
                    db.execute("""ALTER TABLE publications ADD COLUMN retry_scope TEXT
                                  CHECK (retry_scope IN ('bot', 'channel'))""")
                    db.execute('PRAGMA user_version = 2')
                db.commit()
                version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == 2:
                db.create_function('valid_bridge_line', 2, lambda line, kind: parse_bridge(line, kind) is not None)
                db.executescript(HEALTH_SCHEMA_PATH.read_text(encoding='utf-8'))
                version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == 3:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('PRAGMA user_version').fetchone()[0] == 3:
                    db.execute("""CREATE TABLE bridge_health_reports_v4 (
                                      report_date TEXT NOT NULL,
                                      channel TEXT NOT NULL,
                                      attempted_at TEXT NOT NULL,
                                      state TEXT NOT NULL CHECK (state IN ('sending', 'sent', 'uncertain')),
                                      telegram_message_id INTEGER,
                                      PRIMARY KEY (report_date, channel)
                                  )""")
                    db.execute("""INSERT INTO bridge_health_reports_v4
                                  SELECT report_date, lower(channel), attempted_at, state, telegram_message_id
                                  FROM bridge_health_reports""")
                    db.execute('DROP TABLE bridge_health_reports')
                    db.execute('ALTER TABLE bridge_health_reports_v4 RENAME TO bridge_health_reports')
                    db.execute('PRAGMA user_version = 4')
                db.commit()
                version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == 4:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('PRAGMA user_version').fetchone()[0] == 4:
                    db.execute("""CREATE TABLE bridge_health_reports_v5 (
                                      report_date TEXT NOT NULL,
                                      channel TEXT NOT NULL,
                                      language TEXT NOT NULL CHECK (language IN ('en', 'zh', 'ru', 'bilingual')),
                                      attempted_at TEXT NOT NULL,
                                      state TEXT NOT NULL CHECK (state IN ('sending', 'sent', 'uncertain')),
                                      telegram_message_id INTEGER,
                                      PRIMARY KEY (report_date, channel, language)
                                  )""")
                    db.execute("""INSERT INTO bridge_health_reports_v5
                                  SELECT report_date, channel,
                                         CASE WHEN channel IN ('@tor_bridges', '@vanilla_bridges')
                                              THEN 'bilingual' ELSE 'en' END,
                                         attempted_at, state, telegram_message_id
                                  FROM bridge_health_reports""")
                    db.execute('DROP TABLE bridge_health_reports')
                    db.execute('ALTER TABLE bridge_health_reports_v5 RENAME TO bridge_health_reports')
                    db.execute('PRAGMA user_version = 5')
                db.commit()
                version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == 5:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('PRAGMA user_version').fetchone()[0] == 5:
                    db.execute('ALTER TABLE publications ADD COLUMN health_wait_until TEXT')
                    db.execute('CREATE INDEX publication_bridge_history ON publication_bridges(bridge_id, publication_id)')
                    db.execute('PRAGMA user_version = 6')
                db.commit()
                version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == 6:
                self._migrate_webtunnel(db)
                version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == 7:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('PRAGMA user_version').fetchone()[0] == 7:
                    db.execute('CREATE TABLE web_fetch_attempts (feed TEXT PRIMARY KEY, attempted_at TEXT NOT NULL)')
                    db.execute('PRAGMA user_version = 8')
                db.commit()
                version = db.execute('PRAGMA user_version').fetchone()[0]
            if version == 8:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('PRAGMA user_version').fetchone()[0] == 8:
                    db.execute('''CREATE TABLE bridge_email_requests (
                        request_key TEXT PRIMARY KEY,
                        mailbox_key TEXT NOT NULL,
                        transport TEXT NOT NULL CHECK (transport IN ('obfs4', 'vanilla')),
                        created_at TEXT NOT NULL
                    )''')
                    db.execute('CREATE INDEX bridge_email_mailbox ON bridge_email_requests(mailbox_key, created_at)')
                    db.execute('PRAGMA user_version = 9')
                db.commit()
                version = db.execute('PRAGMA user_version').fetchone()[0]
            if version != 9:
                raise ValueError(f'Unsupported bridge database schema version: {version}')

    @staticmethod
    def _migrate_webtunnel(db):
        # Rebuild the parent tables in place so existing child references keep their names and IDs.
        db.execute('PRAGMA foreign_keys = OFF')
        db.execute('BEGIN IMMEDIATE')
        if db.execute('PRAGMA user_version').fetchone()[0] == 6:
            db.execute("""CREATE TABLE bridges_v7 (
                id INTEGER PRIMARY KEY,
                transport TEXT NOT NULL CHECK (transport IN ('obfs4', 'vanilla', 'webtunnel')),
                address TEXT NOT NULL,
                port INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535),
                fingerprint TEXT,
                cert TEXT,
                iat_mode INTEGER,
                line TEXT NOT NULL UNIQUE,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                eligibility TEXT NOT NULL CHECK (eligibility IN ('approved', 'review', 'retired')),
                webtunnel_url TEXT,
                UNIQUE (fingerprint, webtunnel_url),
                CHECK ((transport='vanilla' AND cert IS NULL AND iat_mode IS NULL AND webtunnel_url IS NULL)
                    OR (transport='obfs4' AND fingerprint IS NOT NULL AND cert IS NOT NULL
                        AND iat_mode IS NOT NULL AND iat_mode BETWEEN 0 AND 2 AND webtunnel_url IS NULL)
                    OR (transport='webtunnel' AND fingerprint IS NOT NULL AND cert IS NULL
                        AND iat_mode IS NULL AND webtunnel_url IS NOT NULL))
            )""")
            db.execute('INSERT INTO bridges_v7 SELECT bridges.*, NULL FROM bridges')
            db.execute("""CREATE TABLE ingest_batches_v7 (
                id INTEGER PRIMARY KEY,
                source_key TEXT NOT NULL UNIQUE,
                transport TEXT NOT NULL CHECK (transport IN ('obfs4', 'vanilla', 'webtunnel')),
                received_at TEXT NOT NULL,
                accepted_count INTEGER NOT NULL CHECK (accepted_count >= 0),
                rejected_count INTEGER NOT NULL CHECK (rejected_count >= 0)
            )""")
            db.execute('INSERT INTO ingest_batches_v7 SELECT * FROM ingest_batches')
            db.execute('DROP TABLE bridges')
            db.execute('DROP TABLE ingest_batches')
            db.execute('ALTER TABLE bridges_v7 RENAME TO bridges')
            db.execute('ALTER TABLE ingest_batches_v7 RENAME TO ingest_batches')
            if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
                raise ValueError('Bridge database migration failed its foreign key check')
            db.execute('PRAGMA user_version = 7')
        db.commit()
        db.execute('PRAGMA foreign_keys = ON')

    @contextmanager
    def connect(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        try:
            with db:
                if write:
                    db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    def _ingest(self, db, transport, source_key, text, seen_at, eligibility, *, check_new=False):
        if db.execute('SELECT 1 FROM ingest_batches WHERE source_key = ?', (source_key,)).fetchone():
            return None, [], 0

        bridges = {}
        accepted = rejected = 0
        for line in text.splitlines():
            if not line.strip():
                continue
            bridge = parse_bridge(line, transport)
            if bridge is None:
                rejected += 1
                continue
            accepted += 1
            key = (bridge.fingerprint, bridge.webtunnel_url) if bridge.webtunnel_url else bridge.line
            bridges.setdefault(key, bridge)

        batch = db.execute(
            '''INSERT INTO ingest_batches (source_key, transport, received_at, accepted_count, rejected_count)
               VALUES (?, ?, ?, ?, ?)''',
            (source_key, transport, seen_at, accepted, rejected),
        ).lastrowid
        bridge_ids = []
        new_count = 0
        for bridge in bridges.values():
            inserted = db.execute(
                '''INSERT INTO bridges
                       (transport, address, port, fingerprint, cert, iat_mode, line,
                        first_seen_at, last_seen_at, eligibility, webtunnel_url)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT DO NOTHING''',
                (bridge.transport, bridge.address, bridge.port, bridge.fingerprint,
                 bridge.cert, bridge.iat_mode, bridge.line, seen_at, seen_at, eligibility, bridge.webtunnel_url),
            )
            if inserted.rowcount:
                bridge_id = inserted.lastrowid
                new_count += 1
                if check_new:
                    db.execute('INSERT INTO bridge_check_schedules (bridge_id, next_check_at) VALUES (?, ?)',
                               (bridge_id, seen_at))
            else:
                if bridge.webtunnel_url:
                    bridge_id = db.execute('SELECT id FROM bridges WHERE fingerprint=? AND webtunnel_url=?',
                                           (bridge.fingerprint, bridge.webtunnel_url)).fetchone()[0]
                else:
                    bridge_id = db.execute('SELECT id FROM bridges WHERE line = ?', (bridge.line,)).fetchone()[0]
                db.execute(
                    '''UPDATE bridges SET first_seen_at = min(first_seen_at, ?),
                       last_seen_at = max(last_seen_at, ?) WHERE id = ?''',
                    (seen_at, seen_at, bridge_id),
                )
            bridge_ids.append(bridge_id)
            db.execute('INSERT INTO batch_bridges VALUES (?, ?)', (batch, bridge_id))
        return batch, bridge_ids, new_count

    def _queue(self, db, transport, bridge_ids, batch_at, state, *, legacy_batch_id=None):
        if not bridge_ids:
            return
        publication = db.execute(
            '''INSERT INTO publications (channel, state, batch_at, scheduled_at, legacy_batch_id)
               VALUES (?, ?, ?, ?, ?)''',
            (transport, state, batch_at, batch_at, legacy_batch_id),
        ).lastrowid
        db.executemany(
            'INSERT INTO publication_bridges VALUES (?, ?, ?)',
            ((publication, bridge_id, position) for position, bridge_id in enumerate(bridge_ids)),
        )

    def _has_matching_publication(self, db, channel, bridge_ids, *, include_queued=False):
        bridge_ids = set(bridge_ids)
        if not bridge_ids:
            return False

        # An identical set must contain this bridge. Compare all members of
        # each candidate so a shared bridge or a subset cannot block a post.
        candidates = db.execute(
            """SELECT p.id AS publication_id, pb.bridge_id
               FROM publications p JOIN publication_bridges pb ON pb.publication_id = p.id
               WHERE p.channel = ?
                 AND (p.state IN ('sending', 'uncertain', 'sent') OR (? AND p.state = 'queued'))
                 AND EXISTS (
                     SELECT 1 FROM publication_bridges
                     WHERE publication_id = p.id AND bridge_id = ?
                 )
               ORDER BY p.id""",
            (channel, include_queued, min(bridge_ids)),
        )
        return any(
            {row['bridge_id'] for row in members} == bridge_ids
            for _, members in groupby(candidates, key=lambda row: row['publication_id'])
        )

    def ingest_email_batch(self, transport, emails):
        now = utc_now()
        with self.connect(write=True) as db:
            bridge_ids = {}
            for source_key, text in emails:
                _, ids, _ = self._ingest(db, transport, source_key, text, now, 'approved', check_new=True)
                bridge_ids.update(dict.fromkeys(ids))
            if not self._has_matching_publication(db, transport, bridge_ids, include_queued=True):
                self._queue(db, transport, bridge_ids, now, 'queued')
            return len(bridge_ids)

    def record_email_request(self, request_key, mailbox_key, transport):
        # Commit before SMTP so a fast reply or an ambiguous send remains matchable.
        with self.connect(write=True) as db:
            db.execute('INSERT INTO bridge_email_requests VALUES (?, ?, ?, ?)',
                       (request_key, mailbox_key, transport, utc_now()))

    def email_requests(self, mailbox_key):
        with self.connect() as db:
            return db.execute('''SELECT request_key, transport, created_at FROM bridge_email_requests
                                 WHERE mailbox_key=? ORDER BY created_at''', (mailbox_key,)).fetchall()

    def reserve_web_fetch(self, feed, interval_hours):
        if interval_hours < 0:
            raise ValueError('Web collection interval must be nonnegative')
        now = utc_now()
        cutoff = (datetime.fromisoformat(now) - timedelta(hours=interval_hours)).isoformat(timespec='seconds')
        with self.connect(write=True) as db:
            return bool(db.execute(
                '''INSERT INTO web_fetch_attempts (feed, attempted_at) VALUES (?, ?)
                   ON CONFLICT(feed) DO UPDATE SET attempted_at=excluded.attempted_at
                   WHERE web_fetch_attempts.attempted_at<=?''',
                (feed, now, cutoff),
            ).rowcount)

    def ingest_web(self, transport, source, lines):
        with self.connect(write=True) as db:
            _, ids, new_count = self._ingest(
                db, transport, f'web:{transport}:{source}:{uuid4().hex}', '\n'.join(lines), utc_now(),
                'approved', check_new=True,
            )
            return ids, new_count

    def import_archive(self, files):
        with self.connect(write=True) as db:
            for transport, state, source_key, timestamp, text in files:
                eligibility = 'approved' if state in ('queued', 'sent') else 'review'
                batch_id, bridge_ids, _ = self._ingest(db, transport, source_key, text, timestamp, eligibility)
                if batch_id is not None and state in ('queued', 'sent'):
                    self._queue(db, transport, bridge_ids, timestamp, state, legacy_batch_id=batch_id)
                elif state == 'sent':
                    db.execute(
                        """UPDATE publications SET state = 'sent'
                           WHERE state = 'queued' AND attempt_count = 0 AND legacy_batch_id =
                               (SELECT id FROM ingest_batches WHERE source_key = ?)""",
                        (source_key,),
                    )

    @staticmethod
    def _publication_health(db, publication_id, channel, cutoff, now, grouped):
        return db.execute(
            """WITH recent AS (
                   SELECT tcp.bridge_id, (tor.result IS 'ok' AND tor.bootstrap_percent IS 100) AS connected,
                          tor.checked_at AS tor_checked_at,
                          row_number() OVER (
                              PARTITION BY tcp.bridge_id ORDER BY tcp.checked_at DESC, tcp.id DESC
                          ) AS rank
                   FROM bridge_checks tcp
                   JOIN publication_bridges chosen ON chosen.bridge_id=tcp.bridge_id
                   LEFT JOIN bridge_checks tor ON tor.run_id=tcp.run_id AND tor.method='tor' AND tor.checked_at<=?
                   WHERE chosen.publication_id=? AND tcp.method='tcp' AND tcp.checked_at BETWEEN ? AND ?
                     AND (tcp.result IN ('failed','timeout') OR tor.result IN ('failed','timeout')
                          OR (tor.result='ok' AND tor.bootstrap_percent=100))
               )
               SELECT pb.bridge_id AS id, pb.position, newest.tor_checked_at,
                      CASE newest.connected WHEN 1 THEN 'verified' WHEN 0 THEN 'failed' ELSE 'pending' END AS health,
                      NOT EXISTS (
                          SELECT 1 FROM publication_bridges history
                          JOIN publications sent ON sent.id=history.publication_id
                          WHERE history.bridge_id=pb.bridge_id AND sent.channel=? AND sent.state='sent'
                      ) AS new_to_channel
               FROM publication_bridges pb
               LEFT JOIN recent newest ON newest.bridge_id=pb.bridge_id AND newest.rank=1
               LEFT JOIN recent previous ON previous.bridge_id=pb.bridge_id AND previous.rank=2
               WHERE pb.publication_id=?
               ORDER BY CASE WHEN newest.connected=1 THEN 1
                             WHEN newest.connected=0 AND previous.connected=0 THEN -2
                             WHEN newest.connected=0 AND ? THEN -1
                             ELSE 0 END DESC, pb.position""",
            (now, publication_id, cutoff, now, channel, publication_id, grouped),
        ).fetchall()

    @staticmethod
    def _wait_for_health(db, publication, bridges, moment, now):
        if publication['attempt_count']:
            return False
        pending = [row['id'] for row in bridges if row['health'] == 'pending' and row['new_to_channel']]
        if not pending:
            return False
        deadline = publication['health_wait_until']
        if deadline is None:
            deadline = (moment + timedelta(minutes=HEALTH_WAIT_MINUTES)).isoformat(timespec='seconds')
            db.execute('UPDATE publications SET health_wait_until=? WHERE id=?', (deadline, publication['id']))
            db.executemany(
                """INSERT INTO bridge_check_schedules (bridge_id, next_check_at) VALUES (?, ?)
                   ON CONFLICT(bridge_id) DO UPDATE SET next_check_at=excluded.next_check_at
                   WHERE bridge_check_schedules.lease_token IS NULL
                     AND bridge_check_schedules.next_check_at>excluded.next_check_at""",
                ((bridge_id, now) for bridge_id in pending),
            )
        return deadline > now

    def claim_publication(self, channel, *, retries_only=False, with_health=False, now=None):
        moment = now or datetime.now(timezone.utc)
        now = moment.isoformat(timespec='seconds')
        stale_at = (moment - timedelta(minutes=15)).isoformat(timespec='seconds')
        health_cutoff = (moment - timedelta(days=1)).isoformat(timespec='seconds')
        with self.connect(write=True) as db:
            db.execute(
                """UPDATE publications SET state = 'uncertain', last_error = 'Interrupted attempt'
                   WHERE channel = ? AND state = 'sending' AND attempted_at < ?""",
                (channel, stale_at),
            )
            if db.execute(
                "SELECT 1 FROM publications WHERE channel = ? AND state IN ('sending', 'uncertain')",
                (channel,),
            ).fetchone():
                return None
            if db.execute(
                """SELECT 1 FROM publications WHERE state = 'queued' AND scheduled_at > ?
                   AND (retry_scope = 'bot' OR (retry_scope = 'channel' AND channel = ?))""",
                (now, channel),
            ).fetchone():
                return None

            while True:
                publication = db.execute(
                    """SELECT id, batch_at, attempt_count, health_wait_until FROM publications
                       WHERE channel = ? AND state = 'queued' AND scheduled_at <= ?
                         AND (NOT ? OR attempt_count > 0 OR health_wait_until IS NOT NULL)
                       ORDER BY (attempt_count > 0) DESC, scheduled_at, id LIMIT 1""",
                    (channel, now, retries_only),
                ).fetchone()
                if publication is None:
                    return None

                # Validate pending rows again, including anything written before the stricter parser.
                approved = db.execute(
                    """SELECT b.id, b.line FROM publication_bridges pb JOIN bridges b ON b.id = pb.bridge_id
                       WHERE pb.publication_id = ? AND b.eligibility = 'approved'""",
                    (publication['id'],),
                ).fetchall()
                db.executemany("UPDATE bridges SET eligibility = 'review' WHERE id = ?",
                               ((row['id'],) for row in approved if parse_bridge(row['line'], channel) is None))

                # Persist the precise eligible set being sent.
                db.execute(
                    '''DELETE FROM publication_bridges WHERE publication_id = ?
                       AND bridge_id IN (SELECT id FROM bridges WHERE eligibility != 'approved')''',
                    (publication['id'],),
                )
                bridges = self._publication_health(db, publication['id'], channel, health_cutoff, now, with_health)
                if not bridges:
                    skip_reason = 'No eligible bridges'
                elif self._has_matching_publication(db, channel, (row['id'] for row in bridges)):
                    skip_reason = 'Duplicate bridge set'
                else:
                    skip_reason = None
                if skip_reason:
                    db.execute(
                        "UPDATE publications SET state = 'failed', last_error = ? WHERE id = ?",
                        (skip_reason, publication['id']),
                    )
                    continue
                if with_health and self._wait_for_health(db, publication, bridges, moment, now):
                    return None

                positions = [row['position'] for row in bridges]
                if positions != sorted(positions):
                    offset = max(positions) + 1
                    db.execute('UPDATE publication_bridges SET position = position + ? WHERE publication_id = ?',
                               (offset, publication['id']))
                    db.executemany(
                        'UPDATE publication_bridges SET position = ? WHERE publication_id = ? AND bridge_id = ?',
                        ((position, publication['id'], row['id']) for position, row in enumerate(bridges)),
                    )

                db.execute(
                    """UPDATE publications SET state = 'sending', attempted_at = ?,
                       attempt_count = attempt_count + 1, last_error = NULL, retry_scope = NULL WHERE id = ?""",
                    (now, publication['id']),
                )
                lines_by_id = {row['id']: row['line'] for row in approved}
                if with_health:
                    lines = [(row['health'], lines_by_id[row['id']], row['tor_checked_at']) for row in bridges]
                else:
                    lines = [lines_by_id[row['id']] for row in bridges]
                return publication['id'], publication['batch_at'], lines

    def finish_publication(self, publication_id, state, *, message_id=None, error=None):
        with self.connect(write=True) as db:
            db.execute(
                '''UPDATE publications SET state = ?, telegram_message_id = ?, last_error = ?, sent_at = ?
                   WHERE id = ? AND state IN ('sending', 'uncertain')''',
                (state, message_id, error, utc_now() if state == 'sent' else None, publication_id),
            )

    def retry_publication(self, publication_id, error, *, delay=300, scope=None):
        retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(timespec='microseconds')
        with self.connect(write=True) as db:
            db.execute(
                """UPDATE publications SET state = 'queued', scheduled_at = ?, last_error = ?, retry_scope = ?
                   WHERE id = ? AND state = 'sending'""",
                (retry_at, error, scope, publication_id),
            )

    def published_bridges(self, channel, *, since=None, limit=-1):
        with self.connect() as db:
            return db.execute(
                '''SELECT b.line, b.port, b.iat_mode
                   FROM bridges b JOIN publication_bridges pb ON b.id = pb.bridge_id
                   JOIN publications p ON p.id = pb.publication_id
                   WHERE p.channel = ? AND p.state = 'sent' AND coalesce(p.sent_at, p.batch_at) >= ?
                         AND b.eligibility = 'approved'
                   GROUP BY b.id ORDER BY max(coalesce(p.sent_at, p.batch_at)) DESC, b.id DESC LIMIT ?''',
                (channel, since or '', limit),
            ).fetchall()
