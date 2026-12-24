"""Temporary competing polls must not permanently disable vacancy buttons."""

from io import BytesIO
import json
import unittest
from job_watcher.telegram_bot.api import BotApiClient, BotApiError


class PollConflictTests(unittest.TestCase):
    def test_other_poll_conflict_is_retryable_but_real_webhook_conflict_is_permanent(self):
        cases = [
            (
                "Conflict: terminated by other getUpdates request; make sure that only one bot instance is running",
                "polling_conflict",
                "retryable",
            ),
            (
                "Conflict: can't use getUpdates method while webhook is active; use deleteWebhook to delete the webhook first",
                "webhook_conflict",
                "permanent",
            ),
        ]
        for description, code, kind in cases:
            with self.subTest(code=code):

                def transport(request, timeout):
                    return BytesIO(
                        json.dumps(
                            {"ok": False, "error_code": 409, "description": description}
                        ).encode()
                    )

                with self.assertRaises(BotApiError) as caught:
                    BotApiClient("synthetic", transport=transport).get_updates(10)
                self.assertEqual((caught.exception.code, caught.exception.kind), (code, kind))
