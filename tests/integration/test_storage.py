import psycopg

from job_watcher.infrastructure.migrations import apply_migrations
from tests.integration.support import ServiceCase


class StorageTests(ServiceCase):
    def test_runtime_role_cannot_read_matcher_results(self):
        with self.role_connection("telegram_reader") as conn:
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                with conn.transaction():
                    conn.execute("SELECT * FROM matcher.results")

    def test_runtime_role_cannot_create_tables_or_change_history(self):
        with self.role_connection("matcher") as conn:
            for statement in [
                "CREATE TABLE matcher.forbidden (id int)",
                "DELETE FROM matcher.schema_migrations",
                "SET ROLE matcher_migrator",
            ]:
                with (
                    self.subTest(statement=statement),
                    self.assertRaises(psycopg.errors.InsufficientPrivilege),
                ):
                    with conn.transaction():
                        conn.execute(statement)

    def test_migrations_are_idempotent_and_owner_tables_are_usable(self):
        with self.role_connection("matcher", "migrator") as conn:
            before = conn.execute(
                "SELECT name, checksum FROM schema_migrations ORDER BY name"
            ).fetchall()
            apply_migrations(conn, "matcher")
            after = conn.execute(
                "SELECT name, checksum FROM schema_migrations ORDER BY name"
            ).fetchall()
            self.assertEqual(before, after)
        with self.role_connection("matcher") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM results").fetchone()[0], 0)

    def test_runtime_role_cannot_write_other_service(self):
        with self.role_connection("web_reader") as conn:
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                with conn.transaction():
                    conn.execute("DELETE FROM telegram_bot.deliveries")
