"""Command discovery uses real HTTP payloads without contacting Telegram."""

from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
import unittest

from job_watcher.config_live import LiveConfig
from job_watcher.telegram_bot.api import BotApiClient, BotUpdate
from tests.live_helpers import live_config_data


class BotCommandTests(unittest.TestCase):
    def config(self):
        return LiveConfig.model_validate(live_config_data())

    def test_owner_menu_and_slash_hints_share_all_commands(self):
        from job_watcher.telegram_bot.commands import CommandMenu

        requests = []

        def transport(request, timeout):
            requests.append((request.full_url.rsplit("/", 1)[1], json.loads(request.data)))
            return BytesIO(b'{"ok":true,"result":true}')

        menu = CommandMenu(self.config())
        client = BotApiClient("synthetic", transport=transport)
        now = datetime(2026, 11, 17, tzinfo=UTC)
        self.assertIsNone(menu.sync(client, now, ("ru",)))
        commands = [payload for method, payload in requests if method == "setMyCommands"]
        self.assertEqual({p["language_code"] for p in commands}, {"", "ru"})
        for payload in commands:
            self.assertEqual(payload["scope"], {"type": "chat", "chat_id": 123456})
            self.assertEqual(
                {c["command"] for c in payload["commands"]},
                {
                    "start",
                    "menu",
                    "help",
                    "status",
                    "health",
                    "overview",
                    "monitor",
                    "cancel",
                    "pause",
                    "resume",
                    "digest",
                    "profiles",
                    "location",
                    "prepare",
                },
            )
        self.assertIn(
            ("setChatMenuButton", {"chat_id": 123456, "menu_button": {"type": "commands"}}),
            requests,
        )
        count = len(requests)
        menu.sync(client, now + timedelta(seconds=1), ("ru",))
        self.assertEqual(len(requests), count)

    def test_menu_failure_retries_after_server_cooldown(self):
        from job_watcher.telegram_bot.commands import CommandMenu

        requests = []

        def transport(request, timeout):
            requests.append(request.full_url.rsplit("/", 1)[1])
            if len(requests) == 1:
                return BytesIO(b'{"ok":false,"error_code":429,"parameters":{"retry_after":90}}')
            return BytesIO(b'{"ok":true,"result":true}')

        menu = CommandMenu(self.config())
        client = BotApiClient("synthetic", transport=transport)
        now = datetime(2026, 11, 17, tzinfo=UTC)
        self.assertEqual(menu.sync(client, now).code, "rate_limited")
        menu.sync(client, now + timedelta(seconds=89))
        self.assertEqual(len(requests), 1)
        self.assertIsNone(menu.sync(client, now + timedelta(seconds=90)))
        self.assertIn("setChatMenuButton", requests)

    def test_polling_preserves_owner_language_for_localized_hints(self):
        def transport(request, timeout):
            return BytesIO(
                b'{"ok":true,"result":[{"update_id":1,"message":{"from":{"id":123456,"language_code":"ru"},"chat":{"id":123456,"type":"private"},"text":"/menu"}}]}'
            )

        update = BotApiClient("synthetic", transport=transport).get_updates(0)[0]
        self.assertEqual(getattr(update, "language_code", None), "ru")

    def test_menu_cannot_use_non_owner_destination(self):
        from job_watcher.telegram_bot.commands import CommandMenu

        client = BotApiClient(
            "synthetic", transport=lambda *a, **k: self.fail("unsafe metadata request")
        )
        menu = CommandMenu(self.config().model_copy(update={"destination_chat_id": 999}))
        menu.sync(client, datetime(2026, 11, 17, tzinfo=UTC))

    def test_assistant_enabled_menu_advertises_explicit_request_command(self):
        from job_watcher.telegram_bot.commands import command_catalog, render_help

        config = LiveConfig.model_validate(live_config_data(assistant={"enabled": True}))
        self.assertIn("do", {item["command"] for item in command_catalog(config)})
        self.assertIn("/do", render_help(config))

    def test_menu_is_rejected_for_strangers_without_database_access(self):
        from job_watcher.telegram_bot.control import handle_owner_update

        class NoDatabase:
            def execute(self, *args):
                raise AssertionError("unauthorized database access")

        self.assertFalse(
            handle_owner_update(
                NoDatabase(),
                BotUpdate(
                    update_id=1, sender_id=999, chat_id=999, chat_type="private", text="/menu"
                ),
                self.config(),
            )
        )
