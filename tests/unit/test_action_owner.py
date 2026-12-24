import unittest
from job_watcher.config_live import LiveConfig
from tests.live_helpers import live_config_data


class ActionOwnerTests(unittest.TestCase):
    def test_source_role_can_validate_action_owner_without_telegram_account_configuration(self):
        config = LiveConfig.model_validate(
            live_config_data(
                role="web_reader",
                profiles=[],
                aliases={},
                notifications_enabled=False,
                owner_user_id=None,
                destination_chat_id=None,
                notification_bot_id=None,
                application_owner_id="123456",
            )
        )
        self.assertEqual(config.owner_id, "123456")
        self.assertIsNone(config.owner_user_id)
        self.assertIsNone(config.notification_bot_id)
