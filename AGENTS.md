# Teletor

Teletor requests Tor bridges by email, extracts bridge lines from replies, and publishes them to the public Telegram channels [@tor_bridges](https://t.me/s/tor_bridges) for obfs4 and [@vanilla_bridges](https://t.me/s/vanilla_bridges) for vanilla bridges.

## Code map

- `run.py` is the main entry point. It sends requests, reads replies into SQLite, and posts the oldest eligible batch for each channel.
- `utils/account.py` binds account settings to the SMTP and IMAP operations in `utils/email_exchange.py`.
- `utils/extract_bridges.py` validates incoming lines and archives processed email after SQLite commits. `utils/bridge_db.py` owns the inventory, intake history, and Telegram queue. `utils/broadcast.py` sends the next queued batch.
- `just_get_bridges.py` sends email requests. `create_bot_session.py` initializes a Telegram session. `broadcast_iat_bridges.py` builds and publishes a roundup from SQLite publication history. `replace_bridges.py` reads that history and overwrites `/etc/tor/torrc`.
- `bridge_health.py` runs background TCP and Tor bootstrap checks and publishes aggregate daily reports to the configured debug destination.

## Local checks

- Run commands from this directory. Copy `utils/config.py.sample` to `utils/config.py` for a new installation and fill in the private settings. Existing deployments can keep their config and optionally set `bridge_db_path`.
- Keep credentials, Telegram sessions, local configuration, the mail spool, and the database out of Git.
- Use synthetic bridge lines, temporary directories, and mocked SMTP, IMAP, and Telegram clients when checking the pipeline locally. The live entry points send mail, read inboxes, publish posts, or write host configuration.
- Run regression tests with `python3 -m unittest discover -s tests`.

## Database

- See the [README](README.md#local-database) for schema, legacy imports, inspection queries, and publication recovery.
