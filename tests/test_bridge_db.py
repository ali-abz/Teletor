import base64
import sqlite3
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from import_legacy import archive_files
from utils.bridge_db import BridgeDatabase
from utils.extract_bridges import extract_from_directory, parse_bridge


FINGERPRINT = 'A' * 40
CERT = base64.b64encode(bytes(range(52))).decode().rstrip('=')
VANILLA = f'192.0.2.1:443 {FINGERPRINT}'
OBFS4 = f'obfs4 {VANILLA} cert={CERT} iat-mode=1'
SECOND_OBFS4 = OBFS4.replace('192.0.2.1:', '192.0.2.2:')
THIRD_OBFS4 = OBFS4.replace('192.0.2.1:', '192.0.2.3:')
STRIPPED = OBFS4.removeprefix('obfs4 ')


class BridgeDatabaseTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = BridgeDatabase(self.root / 'bridges.sqlite3')

    def rows(self, sql):
        with self.database.connect() as db:
            return [tuple(row) for row in db.execute(sql)]

    def test_parser_validates_transport_and_canonicalizes_lines(self):
        for line in (STRIPPED, OBFS4, '192.0.2.1:0', '[192.0.2.1]:443'):
            with self.subTest(line=line):
                self.assertIsNone(parse_bridge(line, 'vanilla'))
        self.assertEqual(parse_bridge('Bridge [2001:0db8::1]:00443', 'vanilla').line,
                         '[2001:db8::1]:443')
        reordered = f'obfs4 192.0.2.1:443 {FINGERPRINT.lower()} iat-mode=1 cert={CERT}'
        self.assertEqual(parse_bridge(reordered, 'obfs4').line, OBFS4)

    def test_spool_is_archived_and_reprocessing_does_not_duplicate_a_post(self):
        pending = self.root / 'new'
        archive = self.root / 'read'
        pending.mkdir()
        content = f'{VANILLA}\n{STRIPPED}\n'
        mail = pending / 'message.email'
        mail.write_text(content)
        directories = {'new_emails': pending, 'read_emails': archive}
        extract_from_directory(self.database, directories, 'vanilla')
        self.assertEqual((archive / mail.name).read_text(), content)
        self.assertFalse(mail.exists())
        mail.write_text(content)
        extract_from_directory(self.database, directories, 'vanilla')
        self.assertEqual(self.rows('SELECT line FROM bridges'), [(VANILLA,)])
        self.assertEqual(self.rows('SELECT accepted_count, rejected_count FROM ingest_batches'), [(1, 1)])
        self.assertEqual(self.rows('SELECT state FROM publications'), [('queued',)])

    def test_archive_import_preserves_queue_and_history_across_retries(self):
        sent = self.root / 'read'
        sent.mkdir()
        source = self.root / '2026-07-01-12-00-00'
        source.write_text(f'{OBFS4}\n{STRIPPED}')
        zone = ZoneInfo('Europe/Berlin')
        self.database.import_archive(archive_files({('obfs4', 'queued'): self.root}, zone))
        self.assertEqual(self.rows('SELECT state FROM publications'), [('queued',)])
        source.rename(sent / source.name)

        for _ in range(2):
            self.database.import_archive(archive_files({('obfs4', 'sent'): sent}, zone))
        self.assertEqual(
            self.rows('SELECT state, batch_at, sent_at, telegram_message_id FROM publications'),
            [('sent', '2026-07-01T10:00:00+00:00', None, None)],
        )
        self.assertEqual([row['line'] for row in self.database.published_bridges('obfs4')], [OBFS4])
        self.assertEqual(self.rows('PRAGMA integrity_check'), [('ok',)])
        self.assertEqual(self.rows('PRAGMA foreign_key_check'), [])

    def test_uncertain_publication_blocks_retry_until_reconciled(self):
        self.database.ingest_email_batch('obfs4', [('fixture:1', OBFS4)])
        self.database.ingest_email_batch('obfs4', [('fixture:2', SECOND_OBFS4)])
        publication, _, lines = self.database.claim_publication('obfs4')
        self.assertEqual(lines, [OBFS4])
        self.assertIsNone(self.database.claim_publication('obfs4'))
        self.database.finish_publication(publication, 'uncertain', error='TimeoutError')
        self.assertIsNone(self.database.claim_publication('obfs4'))
        self.database.finish_publication(publication, 'sent', message_id=42)
        self.assertEqual(self.rows("SELECT telegram_message_id FROM publications WHERE state = 'sent'"), [(42,)])
        self.assertIsNotNone(self.database.claim_publication('obfs4'))

    def test_reordered_set_is_suppressed_but_an_added_bridge_queues(self):
        initial = f'{OBFS4}\n{SECOND_OBFS4}'
        reordered = f'{SECOND_OBFS4}\n{OBFS4}'
        self.database.ingest_email_batch('obfs4', [('mail:1', initial)])
        self.database.ingest_email_batch('obfs4', [('mail:2', reordered)])
        self.assertEqual(self.rows('SELECT state FROM publications'), [('queued',)])

        post_id, _, lines = self.database.claim_publication('obfs4')
        self.assertEqual(lines, [OBFS4, SECOND_OBFS4])
        self.database.finish_publication(post_id, 'sent', message_id=42)
        self.database.ingest_email_batch('obfs4', [('mail:3', reordered)])
        self.assertIsNone(self.database.claim_publication('obfs4'))

        self.database.ingest_email_batch('obfs4', [('mail:4', f'{reordered}\n{THIRD_OBFS4}')])
        _, _, lines = self.database.claim_publication('obfs4')
        self.assertEqual(lines, [SECOND_OBFS4, OBFS4, THIRD_OBFS4])
        self.assertEqual(self.rows('SELECT count(*) FROM ingest_batches'), [(4,)])

    def test_existing_queue_is_rechecked_after_filtering_ineligible_bridges(self):
        self.database.import_archive(iter([
            ('obfs4', 'sent', 'old:1', '2026-01-01T00:00:00+00:00', f'{OBFS4}\n{SECOND_OBFS4}'),
            ('obfs4', 'queued', 'old:2', '2026-01-02T00:00:00+00:00',
             f'{SECOND_OBFS4}\n{THIRD_OBFS4}\n{OBFS4}'),
            ('obfs4', 'queued', 'old:3', '2026-01-03T00:00:00+00:00', SECOND_OBFS4),
        ]))
        with self.database.connect(write=True) as db:
            db.execute("UPDATE bridges SET eligibility = 'retired' WHERE line = ?", (THIRD_OBFS4,))
        _, _, lines = self.database.claim_publication('obfs4')
        self.assertEqual(lines, [SECOND_OBFS4])
        self.assertEqual(self.rows("SELECT last_error, attempt_count FROM publications WHERE state = 'failed'"),
                         [('Duplicate bridge set', 0)])

    def test_invalid_archive_rolls_back_all_rows(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.database.import_archive(iter([
                ('vanilla', 'queued', 'example:1', '2026-01-01T00:00:00+00:00', VANILLA),
                ('wrong', 'queued', 'example:2', '2026-01-02T00:00:00+00:00', VANILLA),
            ]))
        self.assertEqual(self.rows('SELECT id FROM ingest_batches'), [])


if __name__ == '__main__':
    unittest.main()
