"""A transient API conflict preserves the callback until its action commits."""

from datetime import timedelta
from io import BytesIO
import json
from tests.integration.support import ServiceCase
from tests.integration import test_preparation as helpers
from tests.integration.test_digests import NOW
from job_watcher.telegram_bot.api import BotApiClient
from job_watcher.telegram_bot.live_runtime import poll_once


class PollRecoveryTests(ServiceCase):
    prepare = helpers.PreparationTests.prepare
    accept = helpers.PreparationTests.accept
    setup_selection = helpers.PreparationTests.setup_selection

    def test_conflict_retries_and_then_executes_owner_callback_without_advancing_early(self):
        settings = self.prepare()
        with self.role_connection("telegram_bot") as conn:
            _, _, token = self.setup_selection(conn, settings.config)
        conflicted = False

        def transport(request, timeout):
            nonlocal conflicted
            if request.full_url.endswith("/getMe"):
                return BytesIO(
                    json.dumps({"ok": True, "result": {"id": 987654, "is_bot": True}}).encode()
                )
            if request.full_url.endswith("/answerCallbackQuery"):
                return BytesIO(b'{"ok":true,"result":true}')
            if not conflicted:
                conflicted = True
                return BytesIO(
                    json.dumps(
                        {
                            "ok": False,
                            "error_code": 409,
                            "description": "Conflict: terminated by other getUpdates request",
                        }
                    ).encode()
                )
            return BytesIO(
                json.dumps(
                    {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 7,
                                "callback_query": {
                                    "id": "test-callback",
                                    "from": {"id": 123456},
                                    "data": token,
                                    "message": {
                                        "message_id": 71,
                                        "chat": {"id": 123456, "type": "private"},
                                    },
                                },
                            }
                        ],
                    }
                ).encode()
            )

        client = BotApiClient("synthetic", transport=transport)
        first = poll_once(settings, client, lambda: NOW)
        self.assertEqual(first.error_code, "polling_conflict")
        self.assertFalse(first.blocked)
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute("SELECT next_update_id FROM bot_poll_state").fetchone()[0], 2
            )
        result = poll_once(settings, client, lambda: NOW + timedelta(minutes=2))
        self.assertEqual(result.processed, 1)
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute("SELECT next_update_id FROM bot_poll_state").fetchone()[0], 8
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM preparation_sessions").fetchone()[0], 1
            )
