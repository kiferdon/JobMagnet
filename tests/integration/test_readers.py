from concurrent.futures import ThreadPoolExecutor

from job_watcher.telegram_reader.adapter import submit_fixture
from tests.helpers import make_publication
from tests.integration.support import ServiceCase


class ReaderTests(ServiceCase):
    def test_oversized_wire_event_rolls_back_publication_and_cursor(self):
        with self.assertRaises(ValueError):
            submit_fixture(self.settings("telegram_reader"), make_publication(text="界" * 500_000))
        with self.role_connection("telegram_reader") as conn:
            for table in ["publications", "publication_heads", "source_cursors", "outbox"]:
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_history_replay_and_cursor_are_atomic(self):
        settings = self.settings("telegram_reader")
        first = submit_fixture(settings, make_publication(source_revision=2))
        replay = submit_fixture(settings, make_publication(source_revision=2))
        old = submit_fixture(settings, make_publication(source_revision=1, text="old"))
        self.assertTrue(first.created)
        self.assertFalse(replay.created)
        self.assertIsNone(replay.emitted_event_id)
        self.assertEqual(old.current_revision, 2)
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(
                conn.execute("SELECT source_revision FROM publication_heads").fetchone()[0], 2
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM publications").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 2)
            cursor = conn.execute("SELECT ingest_sequence FROM source_cursors").fetchone()[0]
            self.assertEqual(
                cursor, conn.execute("SELECT max(ingest_sequence) FROM publications").fetchone()[0]
            )

    def test_concurrent_replay_emits_one_event(self):
        settings = self.settings("telegram_reader")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(lambda _: submit_fixture(settings, make_publication()), range(2))
            )
        self.assertEqual(sum(result.created for result in results), 1)
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)

    def test_conflicting_revision_rolls_back(self):
        settings = self.settings("telegram_reader")
        submit_fixture(settings, make_publication())
        with self.assertRaises(ValueError):
            submit_fixture(settings, make_publication(text="changed"))
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM publications").fetchone()[0], 1)

    def test_web_reader_owns_its_own_tables(self):
        from job_watcher.web_reader.adapter import submit_fixture as submit_web

        submit_web(self.settings("web_reader"), make_publication(source_id="sample-web"))
        with self.role_connection("web_reader") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM publications").fetchone()[0], 1)
        with self.role_connection("telegram_reader") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM publications").fetchone()[0], 0)
