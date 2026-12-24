import json
from pathlib import Path
import tempfile
import unittest

from job_watcher.config import load_config, service_settings
from tests.helpers import config_data, profile_data


class ConfigTests(unittest.TestCase):
    def load(self, data):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(data))
            return load_config(path, {})

    def test_service_credentials_are_scoped_and_redacted(self):
        config = self.load(config_data())
        settings = service_settings(
            config,
            "matcher",
            {
                "JOB_WATCHER_DATABASE_DSN": "postgresql://matcher:canary-secret@db/jobs",
                "JOB_WATCHER_BROKER_URL": "amqp://matcher:canary-secret@broker/jobs",
            },
        )
        self.assertNotIn("canary-secret", repr(settings))
        self.assertEqual(settings.database.schema_name, "matcher")
        with self.assertRaises(ValueError) as raised:
            service_settings(config, "matcher", {})
        self.assertIn("JOB_WATCHER_DATABASE_DSN", str(raised.exception))

    def test_invalid_config_fails_without_disclosing_values(self):
        cases = [
            config_data(timezone="canary-secret"),
            config_data(profiles=[profile_data(), profile_data()]),
            config_data(profiles=[profile_data(required=[])]),
            config_data(retry={"max_attempts": 5, "delays_seconds": [1]}),
            config_data(concurrency=0),
            config_data(profiles=[profile_data(version=True)]),
        ]
        for data in cases:
            with self.subTest(data=data), self.assertRaises(ValueError) as raised:
                self.load(data)
            self.assertNotIn("canary-secret", str(raised.exception))

    def test_cv_reference_is_metadata_without_file_access(self):
        config = self.load(config_data())
        self.assertEqual(config.profiles[0].cv_references, ["synthetic-cv:v1"])
