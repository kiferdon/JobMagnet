"""Adding writer support must preserve existing four-service installations."""

import os
import unittest
from unittest.mock import patch

from job_watcher.config import SERVICES
from scripts.live_recovery import RecoveryScenario


class OptionalWriterSetupTests(unittest.TestCase):
    def test_legacy_recovery_does_not_require_unconfigured_writer_credentials(self):
        environment = {
            "JOB_WATCHER_TEST_ISOLATED": "1",
            "JOB_WATCHER_TEST_ADMIN_DSN": "postgresql://test@localhost/postgres",
            "JOB_WATCHER_TEST_BROKER_URL": "amqp://unused/",
        }
        for service in SERVICES:
            if service != "application_writer":
                for kind in ("runtime", "migrator"):
                    environment[f"{service.upper()}_{kind.upper()}_PASSWORD"] = "synthetic-only"
        with patch.dict(os.environ, environment, clear=True):
            scenario = RecoveryScenario("123456abcdef")
        self.assertNotIn(("application_writer", "runtime"), scenario.passwords)
        self.assertIn(("matcher", "runtime"), scenario.passwords)

    def test_enabled_writer_scopes_private_inputs_and_reader_credentials(self):
        from scripts.prepare_live_runtime import scoped_configurations
        from tests.live_helpers import live_config_data
        from job_watcher.config_live import LiveConfig
        import json

        master = LiveConfig.model_validate_json(
            json.dumps(
                live_config_data(
                    writer={"enabled": True, "service_token_file": "secrets/writer-service.json"}
                )
            )
        )
        scopes = scoped_configurations(master)
        self.assertIn("application_writer", scopes)
        for role, data in scopes.items():
            self.assertEqual(data["writer"]["enabled"], role == "application_writer")
            if role != "application_writer":
                self.assertNotIn("experience_file", data["writer"])
            if role != "telegram_bot":
                self.assertIsNone(data.get("writer_artifact_credentials_file"))
        self.assertEqual(
            scopes["telegram_bot"]["writer_artifact_credentials_file"],
            "/run/writer-reader/access.json",
        )

    def test_writer_lifecycle_reads_hyphenated_generated_configuration(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import json
        from job_watcher.dashboard.worker_lifecycle import worker_status

        with TemporaryDirectory() as root:
            directory = Path(root) / "private/live"
            directory.mkdir(parents=True)
            (directory / "application-writer.json").write_text(
                json.dumps({"writer": {"enabled": True}})
            )
            self.assertEqual(worker_status(root, component="writer")["state"], "stopped")

    def test_writer_setup_is_idempotent_and_does_not_rotate_existing_secrets(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import json
        from scripts.prepare_writer import prepare_writer
        from tests.live_helpers import live_config_data

        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config").mkdir()
            path = root / "config/live.local.json"
            path.write_text(json.dumps(live_config_data()))
            path.chmod(0o600)
            (root / ".env").write_text("EXISTING_PASSWORD=keep-this-value\n")
            (root / ".env").chmod(0o600)
            self.assertTrue(prepare_writer(root, path, enable=True)["enabled"])
            tokens = (root / "secrets/writer-service.json").read_bytes()
            environment = (root / ".env").read_bytes()
            prepare_writer(root, path, enable=True)
            self.assertEqual((root / "secrets/writer-service.json").read_bytes(), tokens)
            self.assertEqual((root / ".env").read_bytes(), environment)
            self.assertIn(b"EXISTING_PASSWORD=keep-this-value", environment)

    def test_synthetic_live_overlay_never_uses_real_writer_reader_mount(self):
        from scripts.run_integration import synthetic_live_overlay
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            root = Path(directory)
            generated = {name: {} for name in ["telegram_reader", "matcher", "telegram_bot"]}
            services = synthetic_live_overlay(root, generated)
            mounts = services["telegram-bot"]["volumes"]
            reader = [value.split(":", 1)[0] for value in mounts if ":/run/writer-reader:" in value]
            self.assertEqual(len(reader), 1)
            self.assertTrue(Path(reader[0]).is_relative_to(root))
            self.assertEqual(Path(reader[0]).stat().st_mode & 0o777, 0o700)
            self.assertFalse((Path(reader[0]) / "access.json").exists())
