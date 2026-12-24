from io import BytesIO
import json
import unittest

from job_watcher.config_live import LiveConfig
from tests.live_helpers import live_config_data


class LiveControlTests(unittest.TestCase):
    def test_stranger_and_group_commands_do_not_access_private_state(self):
        from job_watcher.telegram_bot.api import BotUpdate
        from job_watcher.telegram_bot.control import handle_owner_update

        config = LiveConfig.model_validate_json(json.dumps(live_config_data()))

        class NoDatabase:
            def execute(self, *args):
                raise AssertionError("unauthorized private state access")

        for changes in [
            dict(sender_id=999, chat_id=999, chat_type="private"),
            dict(sender_id=123456, chat_id=-999, chat_type="group"),
        ]:
            self.assertFalse(
                handle_owner_update(
                    NoDatabase(), BotUpdate(update_id=1, text="/start", **changes), config
                )
            )

    def test_api_parses_identity_and_update_fields_without_exposing_raw_bodies(self):
        from job_watcher.telegram_bot.api import BotApiClient

        def transport(request, timeout):
            if request.full_url.endswith("/getMe"):
                return BytesIO(
                    b'{"ok":true,"result":{"id":987654,"is_bot":true,"username":"ExampleBot","first_name":"Example"}}'
                )
            return BytesIO(
                b'{"ok":true,"result":[{"update_id":7,"message":{"message_id":10,"from":{"id":123456,"is_bot":false,"first_name":"Private"},"chat":{"id":123456,"type":"private"},"text":"/start"}}]}'
            )

        client = BotApiClient("987654:synthetic-secret-not-real", transport=transport)
        self.assertEqual(client.get_me().id, 987654)
        update = client.get_updates(0)[0]
        self.assertEqual(
            (update.update_id, update.sender_id, update.chat_id, update.text),
            (7, 123456, 123456, "/start"),
        )
        self.assertNotIn("synthetic-secret-not-real", repr(client))
        self.assertNotIn("/start", repr(update))

    def test_api_error_codes_are_safe_and_server_retry_after_is_retained(self):
        from job_watcher.telegram_bot.api import BotApiClient, BotApiError

        def transport(request, timeout):
            return BytesIO(
                b'{"ok":false,"error_code":429,"description":"secret-text-must-not-escape","parameters":{"retry_after":90}}'
            )

        client = BotApiClient("987654:synthetic-secret-not-real", transport=transport)
        with self.assertRaises(BotApiError) as raised:
            client.send_message(123456, "body")
        self.assertEqual(raised.exception.retry_after, 90)
        self.assertEqual(raised.exception.kind, "rate_limited")
        self.assertNotIn("secret", str(raised.exception))

    def test_plain_sending_has_no_paid_or_formatting_options(self):
        from job_watcher.telegram_bot.api import BotApiClient

        requests = []

        def transport(request, timeout):
            requests.append(json.loads(request.data))
            return BytesIO(
                b'{"ok":true,"result":{"message_id":41,"chat":{"id":123456,"type":"private"}}}'
            )

        result = BotApiClient("987654:synthetic-secret-not-real", transport=transport).send_message(
            123456, "<unsafe> *text*"
        )
        self.assertEqual(result.message_id, 41)
        self.assertEqual(
            requests,
            [
                {
                    "chat_id": 123456,
                    "text": "<unsafe> *text*",
                    "link_preview_options": {"is_disabled": True},
                }
            ],
        )

    def test_parts_preserve_emoji_and_application_link_without_exceeding_utf16_limit(self):
        from job_watcher.telegram_bot.rendering import split_notification

        url = "https://careers.example.test/jobs/42"
        body = "😀" * 2500 + "\n" + url + "\nend"
        parts = split_notification(body)
        self.assertEqual("".join(parts), body)
        self.assertTrue(all(len(part.encode("utf-16-le")) // 2 <= 4000 for part in parts))
        self.assertEqual(sum(url in part for part in parts), 1)
