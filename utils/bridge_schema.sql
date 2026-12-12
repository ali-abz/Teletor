BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS bridges (
    id INTEGER PRIMARY KEY,
    transport TEXT NOT NULL CHECK (transport IN ('obfs4', 'vanilla')),
    address TEXT NOT NULL,
    port INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535),
    fingerprint TEXT,
    cert TEXT,
    iat_mode INTEGER,
    line TEXT NOT NULL UNIQUE,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    eligibility TEXT NOT NULL CHECK (eligibility IN ('approved', 'review', 'retired')),
    CHECK ((transport = 'vanilla' AND cert IS NULL AND iat_mode IS NULL)
        OR (transport = 'obfs4' AND fingerprint IS NOT NULL AND cert IS NOT NULL
            AND iat_mode IS NOT NULL AND iat_mode BETWEEN 0 AND 2))
);

CREATE TABLE IF NOT EXISTS ingest_batches (
    id INTEGER PRIMARY KEY,
    source_key TEXT NOT NULL UNIQUE,
    transport TEXT NOT NULL CHECK (transport IN ('obfs4', 'vanilla')),
    received_at TEXT NOT NULL,
    accepted_count INTEGER NOT NULL CHECK (accepted_count >= 0),
    rejected_count INTEGER NOT NULL CHECK (rejected_count >= 0)
);

CREATE TABLE IF NOT EXISTS batch_bridges (
    batch_id INTEGER NOT NULL REFERENCES ingest_batches(id),
    bridge_id INTEGER NOT NULL REFERENCES bridges(id),
    PRIMARY KEY (batch_id, bridge_id)
);

CREATE TABLE IF NOT EXISTS publications (
    id INTEGER PRIMARY KEY,
    channel TEXT NOT NULL CHECK (channel IN ('obfs4', 'vanilla')),
    state TEXT NOT NULL CHECK (state IN ('queued', 'sending', 'sent', 'failed', 'uncertain')),
    batch_at TEXT NOT NULL,
    scheduled_at TEXT NOT NULL,
    attempted_at TEXT,
    sent_at TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    telegram_message_id INTEGER,
    last_error TEXT,
    retry_scope TEXT CHECK (retry_scope IN ('bot', 'channel')),
    legacy_batch_id INTEGER UNIQUE REFERENCES ingest_batches(id)
);
CREATE INDEX IF NOT EXISTS publications_queue ON publications(channel, state, scheduled_at);
CREATE INDEX IF NOT EXISTS publications_history ON publications(channel, state, sent_at);

CREATE TABLE IF NOT EXISTS publication_bridges (
    publication_id INTEGER NOT NULL REFERENCES publications(id),
    bridge_id INTEGER NOT NULL REFERENCES bridges(id),
    position INTEGER NOT NULL CHECK (position >= 0),
    PRIMARY KEY (publication_id, bridge_id),
    UNIQUE (publication_id, position)
);

PRAGMA user_version = 2;
COMMIT;
