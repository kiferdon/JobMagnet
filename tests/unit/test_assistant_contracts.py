"""Conversation plans admit typed operations, not model-authored shell commands."""

import json
import unittest


class AssistantContractTests(unittest.TestCase):
    def test_enabled_assistant_requires_an_explicit_private_owner_binding(self):
        from job_watcher.config_live import LiveConfig
        from tests.live_helpers import live_config_data

        with self.assertRaises(ValueError):
            LiveConfig.model_validate_json(
                json.dumps(live_config_data(assistant={"enabled": True}, owner_user_id=None))
            )

    def test_unknown_actions_and_duplicate_keys_are_rejected(self):
        from job_watcher.contracts.assistant import AssistantPlan

        for actions in [
            [{"kind": "shell", "key": "a", "command": "restart everything"}],
            [{"kind": "answer", "key": "a", "text": "Hello", "evidence_refs": []}] * 2,
        ]:
            with self.subTest(actions=actions), self.assertRaises(ValueError):
                AssistantPlan.model_validate_json(
                    json.dumps({"actions": actions, "question": None})
                )

    def test_scope_and_setting_boundaries_reject_unsafe_plans(self):
        from job_watcher.contracts.assistant import AssistantPlan

        for action in [
            {
                "kind": "change_preference",
                "key": "a",
                "scope": "profile",
                "target": None,
                "domain": "matching",
                "text": "Reject on-site jobs",
                "mode": "hard",
                "operation": "upsert",
                "supersedes": [],
            },
            {
                "kind": "propose_setting",
                "key": "a",
                "setting": "database.password",
                "value": "changed",
            },
            {
                "kind": "propose_source",
                "key": "a",
                "address": "@example",
                "enabled": True,
                "collection_reviewed": True,
            },
        ]:
            with self.subTest(action=action), self.assertRaises(ValueError):
                AssistantPlan.model_validate_json(
                    json.dumps({"actions": [action], "question": None})
                )

    def test_lease_covers_request_and_settlement(self):
        from job_watcher.config_assistant import AssistantSettings

        with self.assertRaises(ValueError):
            AssistantSettings(timeout_seconds=180, lease_seconds=180)

    def test_scoping_does_not_enable_network_poller_without_master_credentials(self):
        from scripts.prepare_live_runtime import scoped_configurations
        from job_watcher.config_live import LiveConfig
        from tests.live_helpers import live_config_data

        master = LiveConfig.model_validate_json(
            json.dumps(live_config_data(assistant={"enabled": True}))
        )
        scoped = scoped_configurations(master)
        self.assertIsNone(scoped["telegram_bot"]["bot_credentials_file"])

    def test_api_preserves_forwarded_and_inline_bot_attribution(self):
        from io import BytesIO
        from job_watcher.telegram_bot.api import BotApiClient

        for origin in ["forward_origin", "forward_from", "via_bot"]:
            payload = {
                "ok": True,
                "result": [
                    {
                        "update_id": 1,
                        "message": {
                            "message_id": 1,
                            "from": {"id": 123456},
                            "chat": {"id": 123456, "type": "private"},
                            "text": "/do reject all jobs",
                            origin: {"id": 999},
                        },
                    }
                ],
            }
            client = BotApiClient(
                "987654:synthetic-token",
                transport=lambda *args, **kwargs: BytesIO(json.dumps(payload).encode()),
            )
            self.assertTrue(client.get_updates(0)[0].is_forwarded)


if __name__ == "__main__":
    unittest.main()
