# Teletor

Teletor collects Tor bridge lines from email and publishes batches to [@tor_bridges](https://t.me/tor_bridges) and [@vanilla_bridges](https://t.me/vanilla_bridges).

## Local database

The bridge inventory, intake history, and Telegram queue live in `bridges.sqlite3` in the Teletor directory by default. To choose another location, set `bridge_db_path` in your private `utils/config.py`. Use Python 3.10 or later. To initialize the default database without contacting email or Telegram, run this from the repository root.

```sh
python3 -c 'from utils.bridge_db import BridgeDatabase; BridgeDatabase()'
```

Git tracks [the SQL schema](utils/bridge_schema.sql) and the application code. SQLite files and their journal files are local runtime data. Keep database exports, email spools, and credentials out of commits.

| Table | Contents |
|---|---|
| `bridges` | One row per normalized bridge line, including transport, address, port, optional fingerprint, obfs4 options, first and last sightings, and publication eligibility. A changed certificate or IAT mode creates a distinct row. |
| `ingest_batches` | One row per processed source with a stable import key, timestamp, and accepted and rejected line counts. An email batch can count non-bridge prose as rejected lines. |
| `bridge_email_requests` | Hashed outgoing message IDs and mailbox addresses, requested transport, and request time. |
| `batch_bridges` | The bridge configurations found in each source. |
| `publications` | The bridge-batch queue and sent history, including state, attempt count, and Telegram message ID when recorded. The channel key is `obfs4` or `vanilla`. |
| `publication_bridges` | The bridge configurations in each post, in display order. |

Timestamps are stored in UTC. The parsed bridge configuration identifies what was collected or published. obfs4 ingestion checks that the Base64 certificate contains a 20-byte node ID and a 32-byte public key. An upgrade holds malformed stored lines for review. Each pending batch is validated again before sending.

## Bridge health reports

`bridge_check_schedules` tracks due probes and optional recheck intervals. Each new bridge from email gets one check automatically. `bridge_checks` records each TCP and Tor attempt with its result, duration, and Tor bootstrap progress when available. `bridge_health_reports` records each day's aggregate report separately by channel and language.

Run the probe worker on its own schedule. It tries a short TCP connection to the public address and port, then starts an isolated Tor client with that one bridge if TCP succeeds. A successful Tor check means the client reached 100% bootstrap from this server. Install `tor` and `lyrebird` or `obfs4proxy` on PATH, or provide their directory with `--tools-dir`. The worker defaults to the repository's private `.health-tools/` directory and covers up to three due bridges per run.

```sh
python3 bridge_health.py --seed-recent 4
python3 bridge_health.py --check
python3 bridge_health.py --preview
python3 bridge_health.py --report @teletor_debug_channel
```

`--seed-recent` enrolls up to the requested number of recently published bridges per transport for daily rechecks. The daily report runs in the debug channel only. Use `--report` for the debug channel and add `--language zh` or `--language ru` to preview a translation. Keep `--report-public` out of the production schedule. The report shows aggregate checks and publication counts without bridge lines. Teletor puts bridges with a recent successful bootstrap first within an outgoing batch and keeps other valid lines available. The report distinguishes port reachability from Tor bootstrap, and results can vary across users' networks.

### WebTunnel intake

Run the on-demand intake with a SQLite copy and a tools directory containing Tor and Lyrebird.

```bash
python3 webtunnel_intake.py --db ./webtunnel-test.sqlite3 --tools-dir /path/to/health-tools --debug
```

The command records each successful source batch and stores one bridge per fingerprint and HTTPS URL, including when both sources return it with different placeholder addresses. New entries get a TCP check against the URL host and a separate Tor bootstrap check if TCP succeeds. Existing entries keep their check history.

`--debug` posts a summary with counts and check results to `@teletor_debug_channel`. Omit it to print the summary locally. Reports show aggregate collection issues and keep source details in SQLite. This command runs on demand.

The worker also schedules the bridges in each channel's latest posted batch. The report gives that exact batch its own summary, using checks from the last 24 hours taken after it was posted. It links to the original post when its Telegram message ID is available. The first failure in a streak is retried after 15 minutes. Two recent completed failures move a bridge lower in future batches, with other valid entries still available. Checks from one server can give different results from a subscriber's network.

## Import a legacy archive

Run the importer against a local copy of the archive. It reads timestamp-named bridge files, validates each line for the source channel, and commits the import as one transaction. Repeating the same import does not duplicate rows. The importer can run without the private config or Telegram dependencies.

```sh
python3 import_legacy.py --root /path/to/legacy --archive-timezone Etc/UTC
```

Use the timezone that the archive host used to name its files. The expected filename format is `YYYY-MM-DD-HH-MM-SS`. By default, the importer reads each transport's root directory as pending, its `read/` subdirectory as sent, and its `rejected/` subdirectory as review-only. For archives with `sent/` directories, pass explicit paths.

```sh
python3 import_legacy.py --root /path/to/legacy --archive-timezone Etc/UTC \
  --obfs4-sent /path/to/legacy/obfs4/sent \
  --vanilla-sent /path/to/legacy/vanilla/sent
```

The importer records rejection counts for batches that contain no valid bridge lines. Such batches create no publication row. This includes old vanilla batches whose obfs4 entries kept `cert=` and `iat-mode=` after losing their transport prefix. Imported sent batches have a batch date and a `sent` state. Their exact send time and Telegram message ID are unknown.

## Inspect the data

Open `bridges.sqlite3` locally in a SQLite viewer, or start the SQLite shell in read-only mode.

```sh
sqlite3 -readonly bridges.sqlite3
```

```sql
SELECT transport, count(*) AS bridges
FROM bridges GROUP BY transport;

SELECT transport, count(*) AS batches,
       sum(accepted_count) AS accepted_lines, sum(rejected_count) AS rejected_lines
FROM ingest_batches GROUP BY transport;

SELECT id, channel, state, batch_at, sent_at, telegram_message_id, last_error
FROM publications ORDER BY id DESC LIMIT 20;

PRAGMA integrity_check;
PRAGMA foreign_key_check;
```

## Publishing and recovery

Every configured Gmail address requests both obfs4 and vanilla bridges. Teletor keeps the existing account slots and records each outgoing request in SQLite before sending. Incoming mail is searched by the configured reply address (`bridges@torproject.org` by default). Teletor checks sender authentication and matches `In-Reply-To` to a recorded request for that mailbox before fetching the message body. It validates bridge lines against the transport recorded on the request.

After the SQLite commit, Teletor moves each matching message with valid bridge lines to Gmail's built-in Trash using its individual IMAP UID. Show the Trash label in IMAP for each account to enable cleanup. If Trash is unavailable or a move fails, the saved reply stays in the inbox and cleanup is retried on a later run. SQLite deduplicates by mailbox, transport, UIDVALIDITY, and message UID. Unmatched messages, including replies to requests sent before request tracking, stay in the inbox. SQLite stores bridge data and counts. Message bodies stay in Gmail.

A normal gathering run also checks whether obfs4 web intake is due. Set `obfs4_web_interval_hours` in private config to change the default 24-hour minimum gap, or set it to `0` to disable collection. SQLite records the attempt before fetching, so a failed request or overlapping run still respects the interval. The first regular gathering run after the interval elapses fetches one batch. Web intake deduplicates against existing bridge records and schedules health checks for new configurations. Web results go into the inventory, and email intake continues to supply the publication queue.

Scheduled intake uses tracked Gmail replies. Use the [legacy import](#import-a-legacy-archive) for old spool files. `just_get_bridges.py` sends tracked requests on request-only schedules. `broadcast_iat_bridges.py` uses sent obfs4 batches for its weekly roundup. `replace_bridges.py` uses the latest eligible obfs4 entries from sent history and writes them to the host's Tor configuration.

Teletor compares complete bridge sets within each channel and ignores line order. New replies are recorded even when their set matches a pending or sent post. Before sending, Teletor compares the final eligible set with sent history to catch duplicates already in the queue. Those rows get a terminal `failed` state with the reason `Duplicate bridge set` and no send attempt. A different set can still be published, including a batch that adds one bridge to a previously sent set.

### Delivery recovery

- **Rate limit.** The batch returns to `queued` with the wait Telegram requests. Teletor defers sends from the bot during that wait. Slow mode defers only the affected channel.
- **Batch rejection.** A definite invalid-message rejection marks the batch `failed` and the publisher tries the next due batch. Authorization or channel access errors keep the batch queued and log the cause. The publisher retries after an hour to give the operator time to restore access.
- **Unknown delivery.** A timeout during submission or another ambiguous outcome marks the batch `uncertain`. That channel waits for reconciliation while the other channel can still publish. Check Telegram for the attempted post. If it exists, record the Telegram message ID and UTC send time and set the publication to `sent`. If you confirm it never posted, set the publication back to `queued`.

Run `python3 run.py --retry-deliveries` independently of the mail job. It handles due Telegram retries and continues batches whose health window has already started. Untouched batches stay on their regular schedule. To inspect recovery, look at `last_error`, `attempt_count`, `scheduled_at`, and `retry_scope` in `publications`.

Run the offline regression tests with `python3 -m unittest discover -s tests`.

## Prepublication bridge checks

When a selected batch contains a bridge new to that channel without a fresh, completed check, the publisher gives the checks up to 20 minutes. The probe worker prioritizes those batches. The delivery retry job checks for completion every five minutes and publishes early when all the new bridges have results, or on its next run after the deadline if any are still pending.

A bridge is verified when its latest completed check within the past 24 hours reached 100% Tor bootstrap from the Teletor server. Posts put verified bridges first, then pending bridges, then bridges that failed their latest check. The sections describe the available results without discarding valid bridge lines or changing set-based duplicate detection.

## Pinned setup guides

Use the on-demand publisher from the repository root. Start a new edition with the ID of a recent existing message in that channel.

```sh
python3 publish_setup_guides.py obfs4 --after MESSAGE_ID
python3 publish_setup_guides.py vanilla --after MESSAGE_ID
```

The publisher sends START HERE first, follows it with the English, Russian, Simplified Chinese, Persian, and French guides, then fills in the menu links and pins the menu silently. Each channel and edition has its own receipts in the local, ignored `setup_guides.sqlite3` file. Keep that file with the deployment and its backups. Repeat the same command without `--after` to resume or check an edition. A completed edition leaves the public channel as it is. Use an explicit new `--edition` label only when you want to publish a new set of posts. The debug flag targets the debug channel and skips the pin.

If a send lost its Telegram reply, the publisher looks for the matching post before attempting another send. If the post is farther back or the match is ambiguous, inspect the channel and supply its ID with `--recover-id`. If you confirm the unacknowledged post never appeared, rerun with `--confirm-not-posted` to retry it. There is no scheduled publishing job for guides.

## Weekly obfs4 roundup

The production cron runs `broadcast_iat_bridges.py` on Mondays at 12:35 UTC. It leads with the latest posted batch’s Tor results and links to the batch and pinned setup guide in five languages. The IAT and port sections show up to three lines per group from the last seven days, with recently successful checks first. A separate donation post follows. The job skips publication when there is no obfs4 batch from the last seven days.

Use `python3 broadcast_iat_bridges.py --debug --db PATH_TO_COPY` to test against a copy on the debug channel. Delivery receipts live in the ignored `weekly_roundup.sqlite3` file. A rerun for the same channel and week skips messages with saved receipts. When Telegram’s response is ambiguous, inspect the channel before reconciling the pending receipt.

## Debug watchdog

Teletor records starts and exits for the scheduled intake, bridge requests, delivery retries, probes, daily reports and weekly roundup. Wrap those cron commands with `ops_watch.py run JOB -- /bin/sh -c 'ORIGINAL_COMMAND'` and run `ops_watch.py check` once per minute. The expected UTC slots and grace periods are in `utils/ops_alerts.py`. Update them alongside any future crontab changes. Initialize the watchdog with `ops_watch.py init` before enabling it.

The watchdog posts to the debug channel when an issue opens and again when it clears. A successful vanilla mailbox read with no valid lines counts toward the three-run threshold. Mailbox errors do not count, and a valid reply clears the streak even if its bridge set was already published. Delivery alerts cover unconfirmed sends, sending states older than 15 minutes, and overdue or repeatedly failing retries. Unattempted batches waiting for a regular publishing run do not trigger alerts.

The ignored `ops_alerts.sqlite3` stores job runs, vanilla intake outcomes, incidents and alert receipts. An ambiguous Telegram response is recorded as uncertain to avoid automatically posting the same alert twice. The watchdog uses the same server and Telegram bot as Teletor, so it cannot send alerts during a host outage or while Telegram is unreachable.

## Channel growth metrics

`channel_growth.py collect` reads the two public channels without posting. It records one subscriber count per channel per UTC day. It finds published bridge drops, daily health reports, weekly roundups, donations and setup guides using their saved Telegram receipts. It snapshots post views, forwards and available reactions at 48–49 hours. The nine-day catch-up window also saves older readings as late. Weekly comparisons exclude late and unavailable readings.

The Git-ignored `channel_stats.sqlite3` stores these aggregate counts and the weekly summary delivery receipt. The collector uses a temporary SQLite backup of the existing bot session and does not store post text or individual member identities. Telegram’s admin-only sources of joins and mutes remain available through the manual channel statistics.

The production collector runs every 15 minutes. On Mondays at 13:15 UTC, `channel_growth.py report` sends the previous week’s private summary to the debug channel. Subscriber changes compare the two Monday samples. Posts are grouped by the week their 48-hour measurement was due. `channel_growth.py preview` prints the summary without sending it.

The report includes a rolling four-week scorecard with subscriber gains against the +150 obfs4 and +80 vanilla targets, age-matched views and forwards by post type, and drops with at least one successful Tor bootstrap in the 24 hours before the send attempt. For vanilla it also counts tracked days without a verified drop. The obfs4 weekly update gets its own line with raw views and forwards at 48–49 hours. The donation post and late measurements stay out of that line.

Telegram’s leaves and mutes come from the admin statistics. Enter aggregate counts for a completed Monday–Sunday week when available. The scorecard shows how many weeks have been entered.

```bash
python3 channel_growth.py record-trust --channel tor_bridges --week-start YYYY-MM-DD --leaves COUNT --mutes COUNT
```

## obfs4 bridge drops

The obfs4 feed uses Telegram rich messages to group copyable lines by check status and explain how to connect in English, Russian, Simplified Chinese, Persian, and French. The next successfully delivered obfs4 drop is followed by the Android setup guide. Its receipt lives in the same ignored `setup_guides.sqlite3` as the pinned guides, so later drops do not repost it. Telegram rejections still use the bridge outbox recovery rules.
