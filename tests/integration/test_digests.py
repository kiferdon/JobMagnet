from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from job_watcher.contracts.events import EventEnvelopeV3
from job_watcher.contracts.scored import EvaluationV3, ScoredMatchResult
from job_watcher.telegram_bot.api import BotUpdate
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
from job_watcher.telegram_bot.processor import LiveNotificationProcessor
from tests.integration.support import ServiceCase
from tests.live_helpers import make_live_evaluation, make_live_settings

NOW = datetime(2026, 10, 27, 5, tzinfo=UTC)


def scored(score, category="potential", *, vacancy_id=None, version=1):
    evaluation = make_live_evaluation(vacancy_id, version)
    result = ScoredMatchResult.model_validate(
        {
            **evaluation.profile_results[0].model_dump(mode="json"),
            "evaluator_version": "rules-v3",
            "category": category,
            "score": str(score),
            "coverage": "0.75",
            "score_state": "scored",
            "breakdown": [],
        }
    )
    return EvaluationV3(**{**evaluation.model_dump(), "profile_results": [result]})


def event(evaluation):
    return EventEnvelopeV3(
        event_id=uuid4(),
        schema_version=3,
        occurred_at=NOW,
        correlation_id=uuid4(),
        payload=evaluation,
    )


class DigestDatabaseTests(ServiceCase):
    def prepare(self, **schedule):
        settings = make_live_settings(
            self,
            "telegram_bot",
            notifications_enabled=True,
            match_thresholds={"soft": "0.55", "hard": "0.82"},
            digest_schedule={"enabled": True, "time": "10:00", **schedule},
        )
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=1,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="/start",
                ),
                settings.config,
                NOW - timedelta(days=1),
            )
            complete_part(conn, claim_part(conn, NOW, settings.config), 1, NOW)
            from job_watcher.telegram_bot.digests import plan_due_digest

            self.assertIsNone(
                plan_due_digest(
                    conn, settings.config, NOW - timedelta(days=1) + timedelta(minutes=1)
                )
            )
        return settings

    def accept(self, conn, config, value):
        LiveNotificationProcessor(config).handle(conn, event(value))

    def test_high_potential_score_alerts_and_also_enters_exactly_one_digest(self):
        from job_watcher.telegram_bot.digests import plan_due_digest

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            self.accept(conn, config, scored("0.90"))
            self.accept(conn, config, scored("0.82", "strong"))
            self.accept(conn, config, scored("0.55", "rejected"))
            self.accept(conn, config, scored("0.54", "strong"))
            self.assertEqual(conn.execute("SELECT count(*) FROM deliveries").fetchone()[0], 1)
            ident = plan_due_digest(conn, config, NOW)
            self.assertIsNotNone(ident)
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 3)
            self.assertIsNone(plan_due_digest(conn, config, NOW))
        with self.role_connection("telegram_bot") as conn:
            self.assertIsNone(plan_due_digest(conn, config, NOW + timedelta(minutes=1)))
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_runs").fetchone()[0], 1)

    def test_planned_and_manual_cards_persist_html_without_reserving_preview_members(self):
        from job_watcher.telegram_bot.digests import plan_due_digest
        from tests.unit.test_telegram_cards import VisibleHTML

        config = self.prepare().config.model_copy(update={"delivery_limits": self.prepare_limits()})
        value = scored("0.70")
        value = value.model_copy(
            update={"facts": value.facts.model_copy(update={"company": "😀 & <Systems> " * 50})}
        )
        with self.role_connection("telegram_bot") as conn:
            self.accept(conn, config, value)
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=2,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="/digest",
                ),
                config,
                NOW,
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 0)
            run_id = plan_due_digest(conn, config, NOW)
            parts = conn.execute(
                "SELECT body,parse_mode FROM outbound_parts WHERE bot_update_id=2 OR digest_run_id=%s",
                (run_id,),
            ).fetchall()
            self.assertGreater(len(parts), 2)
            for body, parse_mode in parts:
                self.assertEqual(parse_mode, "HTML")
                self.assertLessEqual(len(body.encode("utf-16-le")) // 2, 256)
                parser = VisibleHTML()
                parser.feed(body)
                self.assertEqual(parser.stack, [])
            bodies = "".join(body for body, _ in parts)
            self.assertIn("&lt;Systems&gt;", bodies)
            self.assertNotIn("<Systems>", bodies)
            planned = conn.execute(
                "SELECT body FROM outbound_parts WHERE digest_run_id=%s ORDER BY part_index",
                (run_id,),
            ).fetchall()
            self.assertIn("<b>Vacancy digest</b>", planned[0][0])
            self.assertTrue(all(body.endswith("</i>") for (body,) in planned))

    def test_limit_late_evaluations_and_manual_preview_do_not_lose_candidates(self):
        from job_watcher.telegram_bot.digests import plan_due_digest, render_manual_digest

        config = self.prepare(max_entries=1).config
        with self.role_connection("telegram_bot") as conn:
            for score in ("0.70", "0.75"):
                self.accept(conn, config, scored(score))
            preview = render_manual_digest(conn, config)
            self.assertIn("0.75", preview)
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 0)
            first = plan_due_digest(conn, config, NOW)
            claim = claim_part(conn, NOW, config)
            self.assertEqual(claim.digest_run_id, first)
            complete_part(conn, claim, 100, NOW)
            self.accept(conn, config, scored("0.71"))
            plan_due_digest(conn, config, NOW + timedelta(days=1))
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 2)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM digest_runs WHERE state='sent'").fetchone()[0], 1
            )

    def test_partial_digest_continues_after_restart_and_profile_change(self):
        from job_watcher.telegram_bot.digests import plan_due_digest

        config = self.prepare().config.model_copy(update={"delivery_limits": self.prepare_limits()})
        with self.role_connection("telegram_bot") as conn:
            value = scored("0.70")
            value = value.model_copy(
                update={"facts": value.facts.model_copy(update={"company": "Company " * 80})}
            )
            self.accept(conn, config, value)
            ident = plan_due_digest(conn, config, NOW)
            first = claim_part(conn, NOW, config)
            complete_part(conn, first, 100, NOW)
        with self.role_connection("telegram_bot") as conn:
            changed = config.model_copy(
                update={"profiles": [config.profiles[0].model_copy(update={"version": 2})]}
            )
            next_part = claim_part(conn, NOW, changed)
            self.assertEqual(next_part.digest_run_id, ident)
            self.assertEqual(next_part.part_index, 1)
            self.assertEqual(next_part.parse_mode, "HTML")

    def prepare_limits(self):
        from job_watcher.config_live import DeliveryLimits

        return DeliveryLimits(max_utf16_units=256)

    def test_unstarted_stale_digest_releases_members_for_current_evaluation(self):
        from job_watcher.telegram_bot.digests import plan_due_digest

        config = self.prepare().config
        value = scored("0.70")
        with self.role_connection("telegram_bot") as conn:
            self.accept(conn, config, value)
            ident = plan_due_digest(conn, config, NOW)
            changed = config.model_copy(
                update={"profiles": [config.profiles[0].model_copy(update={"version": 2})]}
            )
            self.assertIsNone(claim_part(conn, NOW, changed))
            plan_due_digest(conn, changed, NOW + timedelta(minutes=1))
            self.assertEqual(
                conn.execute("SELECT state FROM digest_runs WHERE run_id=%s", (ident,)).fetchone()[
                    0
                ],
                "superseded",
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 0)

    def test_empty_digest_and_missed_run_coalesce_are_durable(self):
        from job_watcher.telegram_bot.digests import plan_due_digest

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            ident = plan_due_digest(conn, config, NOW + timedelta(days=3))
            self.assertIsNotNone(ident)
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_runs").fetchone()[0], 1)
            self.assertIn(
                "No matching vacancies",
                conn.execute("SELECT body FROM outbound_parts WHERE purpose='digest'").fetchone()[
                    0
                ],
            )
            self.assertIsNone(plan_due_digest(conn, config, NOW + timedelta(days=3, seconds=1)))

    def test_quiet_hours_pause_and_urgent_override_keep_digest_deferred(self):
        from job_watcher.telegram_bot.delivery import send_once
        from tests.integration.test_live_delivery import GoodClient
        from job_watcher.config_delivery import DigestSchedule

        settings = self.prepare()
        night = NOW.replace(hour=19)
        settings = settings.model_copy(
            update={
                "config": settings.config.model_copy(
                    update={
                        "urgent_override_quiet_hours": True,
                        "digest_schedule": DigestSchedule(enabled=True, version=2, time="00:00"),
                    }
                )
            }
        )
        with self.role_connection("telegram_bot") as conn:
            self.accept(conn, settings.config, scored("0.90"))
        client = GoodClient()
        self.assertTrue(send_once(settings, client, lambda: night))
        self.assertFalse(send_once(settings, client, lambda: night + timedelta(seconds=2)))
        self.assertEqual(len(client.messages), 1)
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT attempt_count FROM outbound_parts WHERE purpose='digest'"
                ).fetchone()[0],
                0,
            )
            conn.execute("UPDATE bot_control SET paused=true")
        self.assertFalse(send_once(settings, client, lambda: NOW + timedelta(days=1)))

    def test_manual_command_and_retry_preserve_schedule_and_snapshot(self):
        from job_watcher.telegram_bot.delivery import send_once
        from job_watcher.telegram_bot.api import BotApiError
        from tests.integration.test_live_delivery import GoodClient

        settings = self.prepare()
        config = settings.config
        with self.role_connection("telegram_bot") as conn:
            self.accept(conn, config, scored("0.70"))
            before = conn.execute("SELECT next_run_at FROM digest_schedule_state").fetchone()[0]
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=2,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="/digest",
                ),
                config,
                NOW,
            )
            self.assertEqual(
                conn.execute("SELECT next_run_at FROM digest_schedule_state").fetchone()[0], before
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 0)
            preview = claim_part(conn, NOW, config)
            self.assertIn("preview", preview.body)
            complete_part(conn, preview, 2, NOW)

        class Timeout(GoodClient):
            def send_message(self, chat_id, text, *, parse_mode=None, **kwargs):
                raise BotApiError("transport_failure", "uncertain")

        self.assertTrue(send_once(settings, Timeout(), lambda: NOW))
        client = GoodClient()
        self.assertTrue(send_once(settings, client, lambda: NOW + timedelta(seconds=5)))
        self.assertFalse(send_once(settings, client, lambda: NOW + timedelta(seconds=10)))
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(conn.execute("SELECT state FROM digest_runs").fetchone()[0], "sent")
            self.assertEqual(
                conn.execute(
                    "SELECT attempt_count FROM outbound_parts WHERE purpose='digest'"
                ).fetchone()[0],
                2,
            )

    def test_slow_digest_planning_sends_the_first_part_once(self):
        from job_watcher.telegram_bot.delivery import send_once
        from tests.integration.test_live_delivery import GoodClient

        settings = self.prepare()
        with self.role_connection("telegram_bot") as conn:
            self.accept(conn, settings.config, scored("0.70"))
        # Planning outlasts the lease: the claim must lease from when it starts.
        after_planning = NOW + timedelta(seconds=settings.config.delivery_limits.lease_seconds + 30)
        times = iter([NOW])
        client = GoodClient()
        self.assertTrue(send_once(settings, client, lambda: next(times, after_planning)))
        later = after_planning + timedelta(minutes=5)
        self.assertFalse(send_once(settings, client, lambda: later))
        self.assertEqual(len(client.messages), 1)
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT state,attempt_count FROM outbound_parts WHERE purpose='digest'"
                ).fetchone(),
                ("sent", 1),
            )
            self.assertEqual(conn.execute("SELECT state FROM digest_runs").fetchone()[0], "sent")

    def test_next_scheduled_missed_policy_and_empty_disabled_do_not_reserve(self):
        from job_watcher.telegram_bot.digests import plan_due_digest

        config = self.prepare(missed_runs="next_scheduled", send_empty=False).config
        with self.role_connection("telegram_bot") as conn:
            self.assertIsNone(plan_due_digest(conn, config, NOW + timedelta(days=1, hours=1)))
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_runs").fetchone()[0], 0)
            self.assertIsNone(plan_due_digest(conn, config, NOW + timedelta(days=2)))
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_runs").fetchone()[0], 0)

    def test_schedule_version_change_preserves_undelivered_candidates(self):
        from job_watcher.telegram_bot.digests import plan_due_digest
        from job_watcher.config_delivery import DigestSchedule

        config = self.prepare().config
        with self.role_connection("telegram_bot") as conn:
            self.accept(conn, config, scored("0.70"))
            changed = config.model_copy(
                update={"digest_schedule": DigestSchedule(enabled=True, version=2, time="11:00")}
            )
            self.assertIsNone(plan_due_digest(conn, changed, NOW))
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 0)
            self.assertIsNotNone(plan_due_digest(conn, changed, NOW + timedelta(hours=1)))

    def test_oversized_link_does_not_block_shared_sender_or_manual_preview(self):
        from job_watcher.telegram_bot.delivery import send_once
        from tests.integration.test_live_delivery import GoodClient

        settings = self.prepare()
        settings = settings.model_copy(
            update={
                "config": settings.config.model_copy(
                    update={"delivery_limits": self.prepare_limits()}
                )
            }
        )
        value = scored("0.70").model_copy(
            update={"application_url": "https://example.test/" + "a" * 300}
        )
        with self.role_connection("telegram_bot") as conn:
            self.accept(conn, settings.config, value)
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=2,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="/digest",
                ),
                settings.config,
                NOW,
            )
        client = GoodClient()
        self.assertTrue(send_once(settings, client, lambda: NOW))
        # Full cards may put the oversized-link fallback in a later part.
        for seconds in range(5, 300, 5):
            if not send_once(settings, client, lambda: NOW + timedelta(seconds=seconds)):
                break
        else:
            self.fail("digest and preview parts did not finish")
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 1)
            snapshot = conn.execute("SELECT payload FROM digest_runs").fetchone()[0]
            self.assertEqual(snapshot["members"][0]["application_url"], value.application_url)
        self.assertTrue(any("dashboard" in message for _, message in client.messages))

    def test_exhausted_digest_replay_preserves_sent_parts_and_reserved_members(self):
        from job_watcher.infrastructure.diagnostics import read_status
        from job_watcher.telegram_bot.incidents import check_delivery_health
        from job_watcher.telegram_bot.digests import plan_due_digest
        from job_watcher.telegram_bot.delivery import (
            mark_part_outcome,
            recover_sending_parts,
            replay_delivery,
            SendOutcome,
        )
        from job_watcher.config_live import LiveRetry

        config = self.prepare().config
        config = config.model_copy(
            update={
                "delivery_limits": self.prepare_limits(),
                "retry": LiveRetry(max_attempts=1, delays_seconds=[]),
            }
        )
        value = scored("0.70")
        value = value.model_copy(
            update={"facts": value.facts.model_copy(update={"company": "Company " * 80})}
        )
        with self.role_connection("telegram_bot") as conn:
            self.accept(conn, config, value)
            run_id = plan_due_digest(conn, config, NOW)
            first = claim_part(conn, NOW, config)
            complete_part(conn, first, 100, NOW)
            second = claim_part(conn, NOW, config)
            mark_part_outcome(
                conn,
                second,
                SendOutcome(kind="retryable", error_code="transport_failure"),
                NOW,
                config,
            )
            self.assertIsNone(claim_part(conn, NOW + timedelta(seconds=5), config))
            self.assertTrue(check_delivery_health(conn, config, NOW + timedelta(seconds=5)))
            self.assertFalse(check_delivery_health(conn, config, NOW + timedelta(seconds=6)))
            notice = claim_part(conn, NOW + timedelta(seconds=5), config)
            self.assertEqual(notice.purpose, "health")
            self.assertIn("Scheduled digests failed: 1", notice.body)
            mark_part_outcome(
                conn,
                notice,
                SendOutcome(kind="retryable", error_code="transport_failure"),
                NOW + timedelta(seconds=5),
                config,
            )
            recover_sending_parts(conn, NOW + timedelta(seconds=5), config)
            queued_notice = conn.execute(
                "SELECT state,next_attempt_at FROM outbound_parts WHERE part_id=%s",
                (notice.part_id,),
            ).fetchone()
            self.assertEqual(queued_notice, ("pending", NOW + timedelta(seconds=905)))
            self.assertIsNone(claim_part(conn, NOW + timedelta(seconds=5), config))
            status = read_status(conn, "telegram_bot", config)
            latest = status["digests"]["recent_runs"][0]
            self.assertEqual(latest["run_id"], str(run_id))
            self.assertEqual(latest["state"], "ready")
            self.assertEqual(latest["sent_parts"], 1)
            self.assertEqual(latest["failed_parts"], 1)
            self.assertEqual(latest["error_codes"], ["transport_failure"])
            self.assertTrue(replay_delivery(conn, run_id, NOW + timedelta(seconds=5)))
            retry = claim_part(conn, NOW + timedelta(seconds=5), config)
            self.assertEqual(retry.part_index, 1)
            self.assertEqual(retry.body, second.body)
            self.assertEqual(retry.parse_mode, "HTML")
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 1)
            self.assertEqual(
                conn.execute(
                    "SELECT state FROM outbound_parts WHERE part_id=%s", (first.part_id,)
                ).fetchone()[0],
                "sent",
            )

    def test_best_score_across_profiles_sends_one_alert_and_one_digest_entry(self):
        from job_watcher.telegram_bot.digests import plan_due_digest

        config = self.prepare().config
        other = config.profiles[0].model_copy(update={"id": "backend", "name": "Backend"})
        config = config.model_copy(update={"profiles": [*config.profiles, other]})
        value = scored("0.60")
        second = value.profile_results[0].model_copy(
            update={"profile_id": "backend", "profile_name": "Backend", "score": Decimal("0.95")}
        )
        value = value.model_copy(update={"profile_results": [*value.profile_results, second]})
        with self.role_connection("telegram_bot") as conn:
            self.accept(conn, config, value)
            self.accept(conn, config, value)
            self.assertEqual(conn.execute("SELECT count(*) FROM deliveries").fetchone()[0], 1)
            self.assertIn(
                "Backend",
                conn.execute("SELECT body FROM outbound_parts WHERE purpose='alert'").fetchone()[0],
            )
            plan_due_digest(conn, config, NOW)
            self.assertEqual(conn.execute("SELECT count(*) FROM digest_members").fetchone()[0], 1)
