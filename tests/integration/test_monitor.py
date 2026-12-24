from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from job_watcher.contracts.live import FactsV2
from job_watcher.contracts.scored import EvaluationV3
from job_watcher.contracts.events import EventEnvelopeV3
from job_watcher.domain.scoring import evaluate_scored
from job_watcher.telegram_bot.api import BotIdentity, BotUpdate, SendResult, BotApiError
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
from job_watcher.telegram_bot.processor import LiveNotificationProcessor
from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_settings, make_live_evaluation

NOW = datetime(2026, 10, 23, 6, tzinfo=UTC)


class EditClient:
    def __init__(self):
        self.edits = []
        self.failure = None

    def get_me(self):
        return BotIdentity(id=987654)

    def edit_message(self, message_id, chat_id, text):
        if self.failure:
            failure = self.failure
            self.failure = None
            raise failure
        self.edits.append((message_id, chat_id, text))
        return SendResult(message_id)


class MonitorTests(ServiceCase):
    def test_edit_attempt_observer_reports_durable_failure_and_recovery(self):
        from job_watcher.telegram_bot.monitor import send_monitor_once

        self.start_monitor()
        self.event(["C++"])
        self.now += timedelta(seconds=3)
        client = EditClient()
        client.failure = BotApiError(
            "transport_failure",
            "uncertain",
            reason="tls_handshake_timeout",
            operation="editMessageText",
        )
        outcomes = []

        def observe(error):
            with self.role_connection("telegram_bot") as conn:
                code = conn.execute("SELECT last_error_code FROM monitor_sessions").fetchone()[0]
            outcomes.append((error.reason if error else None, code))

        self.assertTrue(
            send_monitor_once(self.settings, client, lambda: self.now, on_outcome=observe)
        )
        self.assertEqual(outcomes, [("tls_handshake_timeout", "transport_failure")])
        self.assertFalse(
            send_monitor_once(self.settings, client, lambda: self.now, on_outcome=observe)
        )
        self.now += timedelta(seconds=5)
        self.assertTrue(
            send_monitor_once(self.settings, client, lambda: self.now, on_outcome=observe)
        )
        self.assertEqual(outcomes[-1], (None, None))

    def test_expired_edit_claim_is_recovered_without_allowing_old_completion(self):
        from job_watcher.telegram_bot.monitor_repository import claim_edit, finish_edit
        from job_watcher.infrastructure.jobs import LeaseLost

        self.start_monitor()
        self.event(["C++"])
        self.now += timedelta(seconds=3)
        with self.role_connection("telegram_bot") as conn:
            old = claim_edit(conn, self.now, self.settings.config)
        self.now += timedelta(seconds=self.settings.config.delivery_limits.lease_seconds + 1)
        with self.role_connection("telegram_bot") as conn:
            recovered = claim_edit(conn, self.now, self.settings.config)
            self.assertEqual(recovered.body, old.body)
            finish_edit(conn, recovered, self.now, self.settings.config)
        with self.role_connection("telegram_bot") as conn:
            with self.assertRaises(LeaseLost):
                finish_edit(conn, old, self.now, self.settings.config)

    def test_identity_failure_blocks_the_global_sender_without_editing(self):
        self.start_monitor()
        self.event(["C++"])

        class Wrong(EditClient):
            def get_me(self):
                return BotIdentity(id=999)

        client = Wrong()
        self.assertTrue(self.send(client))
        self.assertFalse(client.edits)
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute("SELECT blocked_code FROM bot_send_state").fetchone()[0],
                "bot_identity_mismatch",
            )

    def setUp(self):
        super().setUp()
        self.settings = make_live_settings(
            self, "telegram_bot", notifications_enabled=True, scored_monitoring=True
        )
        self.now = NOW
        self.update = 0
        self.command("/start")
        self.ack()

    def command(self, text, owner=True):
        self.update += 1
        with self.role_connection("telegram_bot") as conn:
            return persist_bot_update(
                conn,
                BotUpdate(
                    update_id=self.update,
                    sender_id=123456 if owner else 999,
                    chat_id=123456 if owner else 999,
                    chat_type="private",
                    text=text,
                ),
                self.settings.config,
                self.now,
            )

    def ack(self):
        with self.role_connection("telegram_bot") as conn:
            while claim := claim_part(conn, self.now, self.settings.config):
                complete_part(conn, claim, 100 + self.update, self.now)

    def event(self, skills=None, version=1, ident=None):
        base = make_live_evaluation(vacancy_id=ident, version=version, notify=False)
        facts = FactsV2(skills=skills, role="Synthetic systems role", company="Example")
        data = base.model_dump(mode="json")
        data.update(
            facts=facts.model_dump(mode="json"),
            profile_results=[
                evaluate_scored(facts, self.settings.config.profiles[0]).model_dump(mode="json")
            ],
        )
        payload = EvaluationV3.model_validate_json(json.dumps(data))
        event = EventEnvelopeV3(
            event_id=uuid4(),
            schema_version=3,
            occurred_at=self.now,
            correlation_id=uuid4(),
            payload=payload,
        )
        with self.role_connection("telegram_bot") as conn:
            LiveNotificationProcessor(self.settings.config).handle(conn, event)
        return payload.vacancy_id

    def send(self, client, seconds=3):
        from job_watcher.telegram_bot.monitor import send_monitor_once

        self.now += timedelta(seconds=seconds)
        return send_monitor_once(self.settings, client, lambda: self.now)

    def start_monitor(self):
        self.command("/monitor")
        self.ack()

    def test_cancel_and_replacement_fence_uncertain_and_inflight_anchor_retries(self):
        from job_watcher.telegram_bot.delivery import (
            SendOutcome,
            mark_part_outcome,
            recover_sending_parts,
        )

        for action in ("/cancel", "/monitor"):
            for state in ("uncertain", "sending"):
                with self.subTest(action=action, state=state):
                    self.command("/monitor")
                    with self.role_connection("telegram_bot") as conn:
                        claim = claim_part(conn, self.now, self.settings.config)
                        if state == "uncertain":
                            mark_part_outcome(
                                conn,
                                claim,
                                SendOutcome(kind="uncertain"),
                                self.now,
                                self.settings.config,
                            )
                    self.command(action)
                    self.now += timedelta(seconds=600)
                    with self.role_connection("telegram_bot") as conn:
                        recover_sending_parts(conn, self.now, self.settings.config)
                        row = conn.execute(
                            "SELECT state,lease_token FROM outbound_parts WHERE part_id=%s",
                            (claim.part_id,),
                        ).fetchone()
                        self.assertEqual(
                            row, ("superseded", None), "Cancelled overview anchor can be sent again"
                        )
                        recovered = []
                        while part := claim_part(conn, self.now, self.settings.config):
                            recovered.append(part.part_id)
                            complete_part(conn, part, 999, self.now)
                        self.assertNotIn(claim.part_id, recovered)

    def test_owner_only_overview_contains_all_categories_and_scores(self):
        self.assertFalse(self.command("/monitor", owner=False))
        for skills in (["C++"], ["Python"], None):
            self.event(skills)
        self.start_monitor()
        with self.role_connection("telegram_bot") as conn:
            row = conn.execute("SELECT enabled FROM monitor_sessions").fetchone()
            self.assertEqual(row, (True,))
            body = conn.execute(
                "SELECT body FROM outbound_parts ORDER BY created_at DESC,bot_update_id DESC LIMIT 1"
            ).fetchone()[0]
            self.assertIn("3", body)
            self.assertIn("1.00", body)
            self.assertIn("0.00", body)
            self.assertIn("rejected", body)
            self.assertIn("potential", body)
        self.command("/help")
        self.ack()
        with self.role_connection("telegram_bot") as conn:
            self.assertIn(
                "/cancel",
                conn.execute(
                    "SELECT body FROM outbound_parts WHERE bot_update_id=%s", (self.update,)
                ).fetchone()[0],
            )

    def test_live_updates_coalesce_and_restart_does_not_repeat_unchanged_body(self):
        self.event(None)
        self.start_monitor()
        client = EditClient()
        self.assertFalse(self.send(client))
        self.event(["C++"])
        self.event(["Python"])
        self.assertTrue(self.send(client))
        self.assertEqual(len(client.edits), 1)
        self.assertFalse(self.send(EditClient()))
        self.command("/pause")
        self.ack()
        self.event(None)
        self.assertFalse(self.send(client))
        self.assertEqual(len(client.edits), 1)
        self.command("/resume")
        self.ack()
        self.assertTrue(self.send(client))
        self.now = NOW.replace(hour=20)
        self.event(None)
        self.assertFalse(self.send(client))

    def test_cancel_fences_claim_and_replacement_does_not_leave_two_streams(self):
        from job_watcher.telegram_bot.monitor_repository import claim_edit, finish_edit
        from job_watcher.infrastructure.jobs import LeaseLost

        self.start_monitor()
        self.event(["C++"])
        self.now += timedelta(seconds=3)
        with self.role_connection("telegram_bot") as conn:
            claim = claim_edit(conn, self.now, self.settings.config)
        self.assertIsNotNone(claim)
        self.command("/cancel")
        self.ack()
        with self.role_connection("telegram_bot") as conn:
            with self.assertRaises(LeaseLost):
                finish_edit(conn, claim, self.now, self.settings.config)
        self.assertFalse(self.send(EditClient()))
        self.start_monitor()
        self.start_monitor()
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM monitor_sessions WHERE enabled").fetchone()[0], 1
            )

    def test_uncertain_edit_retries_the_same_body_before_a_newer_revision(self):
        self.start_monitor()
        self.event(["C++"])
        client = EditClient()
        client.failure = BotApiError("transport_failure", "uncertain")
        self.assertTrue(self.send(client))
        with self.role_connection("telegram_bot") as conn:
            pending = conn.execute("SELECT pending_body FROM monitor_sessions").fetchone()[0]
        self.event(["Python"])
        self.assertTrue(self.send(client, 5))
        self.assertEqual(client.edits[0][2], pending)
        self.assertTrue(self.send(client))
        self.assertNotEqual(client.edits[-1][2], pending)
        with self.role_connection("telegram_bot") as conn:
            outcomes = [
                r[0]
                for r in conn.execute(
                    "SELECT outcome FROM monitor_attempts ORDER BY started_at"
                ).fetchall()
            ]
            self.assertEqual(outcomes, ["uncertain", "sent", "sent"])

    def test_local_anchor_failure_and_global_rate_limit_are_scoped_correctly(self):
        self.start_monitor()
        self.event(["C++"])
        client = EditClient()
        client.failure = BotApiError("rate_limited", "rate_limited", 20)
        self.assertTrue(self.send(client))
        self.assertFalse(self.send(client))
        self.assertTrue(self.send(client, 21))
        self.event(["Python"])
        client.failure = BotApiError("message_uneditable", "permanent")
        self.assertTrue(self.send(client))
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute("SELECT enabled,last_error_code FROM monitor_sessions").fetchone(),
                (False, "message_uneditable"),
            )
            self.assertIsNone(conn.execute("SELECT blocked_code FROM bot_send_state").fetchone()[0])
