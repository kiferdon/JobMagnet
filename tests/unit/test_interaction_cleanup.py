"""Cleanup is idempotent and targets only the exact temporary bot message."""

from io import BytesIO
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from job_watcher.telegram_bot.api import BotApiClient, BotApiError, SendResult


class CleanupApiTests(unittest.TestCase):
    def client(self, result):
        self.calls = []

        def transport(request, timeout):
            self.calls.append((request.full_url, json.loads(request.data)))
            return BytesIO(json.dumps(result).encode())

        return BotApiClient("synthetic", transport=transport)

    def test_delete_success_and_already_missing_are_idempotent(self):
        for response in [
            {"ok": True, "result": True},
            {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: message to delete not found",
            },
        ]:
            client = self.client(response)
            result = client.delete_message(91, 42)
            self.assertEqual((result.message_id, result.cleanup_outcome), (91, "deleted"))
            self.assertEqual(self.calls[0][1], {"chat_id": 42, "message_id": 91})

    def test_old_message_clears_controls_instead_of_losing_saved_action(self):
        from job_watcher.telegram_bot.delivery import perform_outbound

        client = Mock()
        client.delete_message.side_effect = BotApiError("message_undeletable", "permanent")
        client.edit_message.return_value = SendResult(91)
        claim = SimpleNamespace(
            operation="delete",
            destination=42,
            target_message_id=91,
            parse_mode=None,
            reply_markup=None,
        )
        result = perform_outbound(claim, client, None)
        self.assertEqual(result.cleanup_outcome, "cleared")
        client.edit_message.assert_called_once_with(
            91, 42, "Action complete.", reply_markup={"inline_keyboard": []}
        )

    def test_delete_rejects_unconfirmed_response_and_keeps_rate_limits(self):
        with self.assertRaises(BotApiError):
            self.client({"ok": True, "result": False}).delete_message(91, 42)
        client = self.client({"ok": False, "error_code": 429, "parameters": {"retry_after": 7}})
        with self.assertRaises(BotApiError) as caught:
            client.delete_message(91, 42)
        self.assertEqual(caught.exception.retry_after, 7)

    def test_old_prompt_fallback_preserves_immutable_force_reply_flag(self):
        from job_watcher.telegram_bot.delivery import perform_outbound

        client = Mock()
        client.delete_message.side_effect = BotApiError("message_undeletable", "permanent")
        claim = SimpleNamespace(
            operation="delete",
            destination=42,
            target_message_id=91,
            reply_markup={"force_reply": True},
        )
        perform_outbound(claim, client, None)
        client.edit_message.assert_called_once_with(
            91, 42, "Action complete.", reply_markup={"inline_keyboard": [], "force_reply": True}
        )

    def test_free_feedback_v2_keeps_all_profile_versions_without_reason(self):
        from datetime import UTC, datetime
        from uuid import uuid4
        from job_watcher.contracts.applications import VacancyFeedback, FeedbackProfile
        from job_watcher.contracts.events import EventEnvelopeV2, encode_event, decode_event

        payload = VacancyFeedback(
            feedback_id=uuid4(),
            owner_id="42",
            vacancy_id=uuid4(),
            vacancy_version=2,
            profile_versions=[
                FeedbackProfile(profile_id="cpp", profile_version=3),
                FeedbackProfile(profile_id="hft", profile_version=7),
            ],
            text="Не подходит: опыт и локация другие.",
            revision=1,
            recorded_at=datetime.now(UTC),
        )
        event = EventEnvelopeV2(
            event_id=uuid4(),
            schema_version=2,
            occurred_at=datetime.now(UTC),
            correlation_id=payload.feedback_id,
            payload=payload,
        )
        decoded = decode_event(encode_event(event), "vacancy.match-feedback.recorded")
        self.assertEqual(decoded.payload, payload)
        self.assertNotIn("reason", payload.model_dump())
