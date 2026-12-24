import asyncio
import json
from types import SimpleNamespace
import unittest

from job_watcher.config_live import LiveConfig
from tests.live_helpers import live_config_data


class LiveRuntimeTests(unittest.TestCase):
    def test_flood_wait_variants_preserve_duration_and_gate_following_rpcs(self):
        from telethon import errors
        from job_watcher.telegram_reader.client import SourceError, TelethonSourceClient

        for variant in (errors.FloodWaitError, errors.FloodPremiumWaitError):
            with self.subTest(variant=variant.__name__):

                async def run():
                    recorded = []
                    client = TelethonSourceClient(
                        self.settings("telegram_reader").config, None, on_flood_wait=recorded.append
                    )

                    async def limited():
                        raise variant(request=None, capture=121)

                    async def permitted():
                        return True

                    with self.assertRaises(SourceError) as first:
                        await client._call(limited)
                    self.assertEqual(first.exception.retry_after, 121)
                    self.assertEqual(
                        first.exception.premium, variant is errors.FloodPremiumWaitError
                    )
                    with self.assertRaises(SourceError) as waiting:
                        await client._call(permitted)
                    self.assertTrue(waiting.exception.cooling_down)
                    self.assertEqual(len(recorded), 1)
                    client.retry_at = asyncio.get_running_loop().time()
                    self.assertTrue(await client._call(permitted))

                asyncio.run(run())

    def settings(self, service, **changes):
        config = LiveConfig.model_validate_json(json.dumps(live_config_data(**changes)))
        return SimpleNamespace(service=service, config=config)

    def test_live_targets_are_role_scoped_and_have_exactly_one_external_sender(self):
        from job_watcher.infrastructure.runtime import process_targets

        reader = self.settings(
            "telegram_reader", reader_enabled=True, reader_credentials_file="/private/reader.json"
        )
        self.assertIn("_live_reader", [fn.__name__ for fn in process_targets(reader)])
        self.assertNotIn(
            "_live_reader",
            [fn.__name__ for fn in process_targets(self.settings("telegram_reader"))],
        )
        bot = self.settings("telegram_bot", concurrency=3, bot_credentials_file="/private/bot.json")
        names = [fn.__name__ for fn in process_targets(bot)]
        self.assertEqual(names.count("_live_sender"), 1)
        self.assertEqual(names.count("_work"), 3)
        self.assertIn("_live_poller", names)
        self.assertNotIn("_live_reader", names)

    def test_content_retrieval_runs_its_finalizer_and_recovery_sweeps(self):
        from job_watcher.infrastructure.runtime import process_targets

        web = self.settings("web_reader", content={"enabled": True})
        self.assertIn("_retrieval_finalizer", [fn.__name__ for fn in process_targets(web)])
        matcher = self.settings("matcher", content={"enabled": True})
        self.assertIn("_retrieval_recovery", [fn.__name__ for fn in process_targets(matcher)])

    def test_live_configuration_selects_live_processors_without_changing_local_mode(self):
        from job_watcher.infrastructure.runtime import make_handler, process_targets
        from job_watcher.matcher.live_processor import LiveMatcherProcessor
        from job_watcher.telegram_bot.processor import (
            LiveNotificationProcessor,
            NotificationProcessor,
        )
        from job_watcher.config import AppConfig
        from tests.helpers import config_data

        self.assertIsInstance(make_handler(self.settings("matcher")).__self__, LiveMatcherProcessor)
        self.assertIsInstance(
            make_handler(self.settings("telegram_bot")).__self__, LiveNotificationProcessor
        )
        local = SimpleNamespace(
            service="telegram_bot", config=AppConfig.model_validate(config_data())
        )
        self.assertIsInstance(make_handler(local).__self__, NotificationProcessor)
        self.assertNotIn("_live_sender", [fn.__name__ for fn in process_targets(local)])

    def test_reader_attempt_closes_transport_even_when_connect_fails(self):
        from job_watcher.infrastructure.runtime import reader_attempt
        from job_watcher.telegram_reader.client import SourceError

        class Client:
            closed = False

            async def connect(self):
                raise SourceError("auth_required", terminal=True)

            async def close(self):
                self.closed = True

        client = Client()
        settings = self.settings("telegram_reader", reader_enabled=True)
        with self.assertRaises(SourceError):
            asyncio.run(reader_attempt(settings, client, SimpleNamespace(is_set=lambda: False)))
        self.assertTrue(client.closed)

    def test_bot_verification_saves_identity_privately_without_database_credentials(self):
        from contextlib import redirect_stdout
        from io import StringIO
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from job_watcher.cli import main
        from job_watcher.telegram_bot.api import BotIdentity

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "live.json"
            config.write_text(json.dumps(live_config_data()))
            output = Path(directory) / "identity.json"
            stdout = StringIO()
            with (
                patch.dict(os.environ, {"JOB_WATCHER_CONFIG": str(config)}, clear=True),
                patch(
                    "job_watcher.telegram_bot.live_runtime.create_bot_client",
                    return_value=SimpleNamespace(get_me=lambda: BotIdentity(id=987654)),
                ),
                redirect_stdout(stdout),
            ):
                self.assertEqual(main(["telegram-bot", "verify", "--output", str(output)]), 0)
            self.assertEqual(json.loads(output.read_bytes())["notification_bot_id"], 987654)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("987654", stdout.getvalue())

    def test_live_smoke_refuses_unreviewed_activation_before_running_compose(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from scripts.check_live_pipeline import main

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "live.json"
            config.write_text(json.dumps(live_config_data()))
            with patch("subprocess.run", side_effect=AssertionError("unreviewed live action")):
                self.assertEqual(main(["--live-smoke", "--config", str(config)]), 2)

    def test_recovery_probe_refuses_database_names_outside_its_owned_prefix(self):
        from scripts.live_recovery import validate_database_name

        with self.assertRaises(ValueError):
            validate_database_name("job_watcher")
        self.assertEqual(
            validate_database_name("jwtest_live_012345abcdef"), "jwtest_live_012345abcdef"
        )

    def test_runtime_configs_keep_profile_contents_and_credentials_in_owning_services(self):
        from scripts.prepare_live_runtime import scoped_configurations

        master = LiveConfig.model_validate_json(
            json.dumps(
                live_config_data(
                    notifications_enabled=True,
                    hirify_enabled=True,
                    hirify_credentials_file="/private/synthetic-hirify-key.txt",
                    profiles=[
                        {
                            "id": "profile-one",
                            "name": "canary-private-name",
                            "version": 1,
                            "reviewed": True,
                            "declared_fields": ["skills"],
                            "required": [
                                {
                                    "field": "skills",
                                    "operator": "all_of",
                                    "operand": ["canary-private-skill"],
                                }
                            ],
                        }
                    ],
                )
            )
        )
        configs = scoped_configurations(master)
        for service, data in configs.items():
            LiveConfig.model_validate_json(json.dumps(data))
            encoded = json.dumps(data)
            if service != "matcher":
                self.assertNotIn("canary-private", encoded)
            if service == "matcher":
                self.assertIn("canary-private-skill", encoded)
            if service != "telegram_reader":
                self.assertIsNone(data["reader_credentials_file"])
            if service != "telegram_bot":
                self.assertIsNone(data["bot_credentials_file"])
            if service != "web_reader":
                self.assertIsNone(data["hirify_credentials_file"])
                self.assertFalse(data["hirify_enabled"])
        self.assertTrue(configs["web_reader"]["hirify_enabled"])
        self.assertEqual(
            configs["web_reader"]["hirify_credentials_file"], "/run/secrets/hirify-key.txt"
        )
        self.assertEqual(configs["telegram_bot"]["approved_profiles"], {"profile-one": 1})

    def test_jev_settings_reach_only_the_matcher(self):
        from scripts.prepare_live_runtime import scoped_configurations

        master = LiveConfig.model_validate_json(
            json.dumps(live_config_data(codex={"enabled": True}, jev={"enabled": True}))
        )
        configs = scoped_configurations(master)
        self.assertTrue(configs["matcher"]["jev"]["enabled"])
        # Images built before the setting existed reject unknown keys.
        for service in set(configs) - {"matcher"}:
            self.assertNotIn("jev", configs[service])
