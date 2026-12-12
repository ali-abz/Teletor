BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS bridge_check_schedules (
    bridge_id INTEGER PRIMARY KEY REFERENCES bridges(id),
    next_check_at TEXT NOT NULL,
    interval_seconds INTEGER CHECK (interval_seconds > 0),
    lease_token TEXT,
    lease_until TEXT
);
CREATE INDEX IF NOT EXISTS bridge_checks_due ON bridge_check_schedules(next_check_at);

CREATE TABLE IF NOT EXISTS bridge_checks (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    bridge_id INTEGER NOT NULL REFERENCES bridges(id),
    method TEXT NOT NULL CHECK (method IN ('tcp', 'tor')),
    result TEXT NOT NULL CHECK (result IN ('ok', 'failed', 'timeout', 'skipped', 'unavailable')),
    checked_at TEXT NOT NULL,
    duration_ms INTEGER NOT NULL CHECK (duration_ms >= 0),
    reason TEXT,
    bootstrap_percent INTEGER CHECK (bootstrap_percent BETWEEN 0 AND 100),
    UNIQUE (run_id, method)
);
CREATE INDEX IF NOT EXISTS bridge_checks_history ON bridge_checks(bridge_id, method, checked_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS bridge_checks_reporting ON bridge_checks(checked_at);

CREATE TABLE IF NOT EXISTS bridge_health_reports (
    report_date TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    attempted_at TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('sending', 'sent', 'uncertain')),
    telegram_message_id INTEGER
);

UPDATE bridges SET eligibility = 'review' WHERE eligibility = 'approved' AND NOT valid_bridge_line(line, transport);

PRAGMA user_version = 3;
COMMIT;
