import unittest

from job_watcher.domain.publication_revision import decide_revision
from job_watcher.telegram_reader.adapter import validate_source
from tests.helpers import config_data


class ReaderTests(unittest.TestCase):
    def test_revision_replay_has_no_new_event(self):
        replay = decide_revision("hash", "hash", 2, 2)
        self.assertFalse(replay.created)
        self.assertFalse(replay.advance_head)

    def test_conflicting_revision_fails_and_history_does_not_revert_head(self):
        with self.assertRaises(ValueError):
            decide_revision("first", "second", 2, 2)
        historical = decide_revision(None, "hash", 1, 2)
        self.assertTrue(historical.created)
        self.assertFalse(historical.advance_head)
        self.assertTrue(decide_revision(None, "hash", 3, 2).advance_head)

    def test_source_allowlist_type_and_enabled_are_enforced_before_writes(self):
        from job_watcher.config import AppConfig

        config = AppConfig.model_validate(config_data())
        self.assertEqual(validate_source(config, "sample-channel").type, "telegram")
        for source in ["sample-web", "unknown"]:
            with self.assertRaises(ValueError):
                validate_source(config, source)
        config = AppConfig.model_validate(
            config_data(sources=[{"id": "sample-channel", "type": "telegram", "enabled": False}])
        )
        with self.assertRaises(ValueError):
            validate_source(config, "sample-channel")
