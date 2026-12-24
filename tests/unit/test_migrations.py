import unittest

from job_watcher.infrastructure.migrations import Migration, validate_history


class MigrationHistoryTests(unittest.TestCase):
    def test_changed_applied_migration_is_rejected(self):
        migration = Migration("shared/001.sql", "SELECT 1;")
        with self.assertRaises(ValueError):
            validate_history([migration], {migration.name: "0" * 64})

    def test_deleted_applied_migration_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_history([], {"service/001.sql": "0" * 64})

    def test_only_unapplied_migrations_are_returned(self):
        first = Migration("shared/001.sql", "SELECT 1;")
        second = Migration("matcher/001.sql", "SELECT 2;")
        self.assertEqual(validate_history([first, second], {first.name: first.checksum}), [second])

    def test_duplicate_migration_names_are_rejected(self):
        migration = Migration("shared/001.sql", "SELECT 1;")
        with self.assertRaises(ValueError):
            validate_history([migration, migration], {})
