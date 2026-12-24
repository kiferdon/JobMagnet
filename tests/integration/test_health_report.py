from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.contracts.events import EventEnvelope, EventEnvelopeV2, decode_event
from job_watcher.contracts.health import HealthReportRequested
from job_watcher.contracts.live import PublicationV2
from job_watcher.contracts.semantic import ApiVacancyContent
from job_watcher.matcher.live_processor import LiveMatcherProcessor
from job_watcher.telegram_bot.api import BotUpdate
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
from job_watcher.telegram_bot.processor import LiveNotificationProcessor
from tests.integration.support import ServiceCase
from tests.live_helpers import live_publication_data, make_live_settings

END = datetime(2026, 11, 30, 5, tzinfo=UTC)  # Monday 10:00 Asia/Yekaterinburg
NOW = END - timedelta(days=1)


def outbox(conn, route):
    return [
        decode_event(bytes(body), route)
        for (body,) in conn.execute(
            "SELECT body FROM outbox WHERE routing_key=%s ORDER BY event_id", (route,)
        ).fetchall()
    ]


class HealthReportCase(ServiceCase):
    def matcher_config(self):
        return make_live_settings(
            self,
            "matcher",
            codex={"enabled": True},
            match_thresholds={"soft": "0.55", "hard": "0.82"},
        ).config

    def bot_config(self, **schedule):
        settings = make_live_settings(
            self,
            "telegram_bot",
            source_labels={"a": "@alpha"},
            health_report={"enabled": True, **schedule},
        )
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, self.update(1, "/start"), settings.config, NOW)
            complete_part(conn, claim_part(conn, NOW, settings.config), 1, NOW)
        return settings.config

    def update(self, update_id, text):
        return BotUpdate(
            update_id=update_id, sender_id=123456, chat_id=123456, chat_type="private", text=text
        )

    def publish(self, conn, config, source, number, *, url, received_at):
        publication = PublicationV2.model_validate_json(
            json.dumps(
                live_publication_data(
                    source_id=source,
                    external_id=str(number),
                    application_url=url,
                    published_at=received_at.isoformat(),
                    discovered_at=received_at.isoformat(),
                )
            )
        )
        LiveMatcherProcessor(
            config.profiles, codex=config.codex, admission=config.admission
        ).handle(
            conn,
            EventEnvelopeV2(
                event_id=uuid4(),
                schema_version=2,
                occurred_at=received_at,
                correlation_id=uuid4(),
                payload=publication,
            ),
        )
        conn.execute(
            "UPDATE monitor_publications SET received_at=%s WHERE source_id=%s AND external_id=%s",
            (received_at, source, str(number)),
        )
        return conn.execute(
            "SELECT vacancy_id FROM monitor_publications WHERE source_id=%s AND external_id=%s",
            (source, str(number)),
        ).fetchone()[0]

    def request_row(self, conn, vacancy_id, number, url, state, result, requested_at):
        conn.execute(
            """INSERT INTO description_requests(request_id,vacancy_id,source_id,external_id,
            source_revision,source_hash,target_url,state,payload,result,created_at,updated_at,
            requested_at) VALUES(%s,%s,'a',%s,1,'h',%s,%s,'{}',%s,%s,%s,%s)""",
            (
                uuid4(),
                vacancy_id,
                str(number),
                url,
                state,
                Jsonb(result),
                requested_at,
                requested_at,
                requested_at,
            ),
        )

    def seed_matcher(self, conn, config):
        from job_watcher.matcher.semantic_repository import (
            accept_content,
            claim_batch,
            complete_batch,
        )
        from tests.unit.test_semantic import answer

        for number in (1, 2):
            url = f"https://hirify.me/jobs/{number}-systems"
            self.publish(conn, config, "a", number, url=url, received_at=NOW)
            accept_content(
                conn,
                ApiVacancyContent(
                    application_url=url,
                    text=f"Build C++ systems remotely. Posting {number}. " + "Duties. " * 100,
                    fetched_at=NOW,
                ),
                config.profiles,
                config.codex,
                NOW,
            )
        batch = claim_batch(conn, config, NOW + timedelta(seconds=600))
        complete_batch(
            conn,
            config,
            batch["token"],
            {"items": [answer(x["id"]) for x in batch["items"]]},
            {"input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 40},
            NOW + timedelta(seconds=601),
        )
        blocked = "https://www.linkedin.com/jobs/view/3"
        vacancy = self.publish(conn, config, "a", 3, url=blocked, received_at=NOW)
        conn.execute(
            "UPDATE codex_jobs SET state='content_unavailable',content_url=%s WHERE vacancy_id=%s",
            (blocked, vacancy),
        )
        self.request_row(
            conn,
            vacancy,
            3,
            blocked,
            "failed",
            {"outcome": "failed", "error_code": "access_denied", "http_status": 403},
            NOW,
        )
        self.request_row(
            conn,
            vacancy,
            3,
            "https://slow.example/3",
            "retrying",
            {"retry_after": (NOW - timedelta(hours=2)).isoformat()},
            NOW - timedelta(hours=3),
        )
        self.publish(
            conn,
            config,
            "b",
            4,
            url="https://hirify.me/jobs/4-old",
            received_at=NOW - timedelta(days=7),
        )


class MatcherHealthFiguresTests(HealthReportCase):
    def test_matcher_answers_with_window_and_previous_week_figures(self):
        from job_watcher.matcher.health_report import answer_health_request

        config = self.matcher_config()
        request = HealthReportRequested(
            request_id=uuid4(),
            owner_id="123456",
            trigger="manual",
            window_end=END,
            requested_at=END,
        )
        with self.role_connection("matcher") as conn:
            self.seed_matcher(conn, config)
            event = EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=END,
                correlation_id=request.request_id,
                payload=request,
            )
            answer_health_request(conn, event, END)
            (sent,) = outbox(conn, "health.report.computed")
        report = sent.payload
        self.assertEqual(sent.schema_version, 2)
        self.assertEqual(sent.correlation_id, request.request_id)
        self.assertEqual(report.request_id, request.request_id)
        current, previous = report.current, report.previous
        self.assertEqual((current.start, current.end), (END - timedelta(days=7), END))
        self.assertEqual(current.new_vacancies, 3)
        self.assertEqual(current.posts_received, 3)
        self.assertEqual(current.content.full, 2)
        self.assertEqual(current.content.short, 0)
        self.assertEqual(current.content.unavailable, 1)
        self.assertEqual(
            [(x.key, x.count) for x in current.unavailable_reasons], [("access_denied 403", 1)]
        )
        self.assertEqual([(x.key, x.count) for x in current.unavailable_sources], [("a", 1)])
        self.assertEqual(
            [(x.key, x.count) for x in current.unavailable_domains], [("linkedin.com", 1)]
        )
        self.assertEqual(current.assessed_vacancies, 2)
        self.assertEqual(report.current_details.codex_latency_samples, 2)
        self.assertGreaterEqual(report.current_details.codex_p95_job_seconds, 0)
        self.assertTrue(report.current_details.source_mix)
        self.assertEqual((current.codex.batches, current.codex.items), (1, 2))
        self.assertEqual(current.codex.input_tokens, 100)
        self.assertEqual(current.retrieval.failed, 1)
        self.assertEqual(previous.new_vacancies, 1)
        self.assertEqual(report.backlog.retrieval_retrying, 1)
        self.assertEqual(report.backlog.retrieval_stuck, 1)
        self.assertEqual(report.backlog.codex_waiting_content, 1)


class BotHealthScheduleTests(HealthReportCase):
    def test_weekly_schedule_requests_once_and_coalesces_missed_runs(self):
        from job_watcher.telegram_bot.health_report import plan_due_health_report

        config = self.bot_config()
        with self.role_connection("telegram_bot") as conn:
            self.assertIsNone(plan_due_health_report(conn, config, NOW))
            first = plan_due_health_report(conn, config, END)
            self.assertIsNotNone(first)
            self.assertIsNone(plan_due_health_report(conn, config, END))
            (event,) = outbox(conn, "health.report.requested")
            self.assertEqual(event.payload.request_id, first)
            self.assertEqual(event.payload.window_end, END)
            self.assertEqual(event.payload.trigger, "scheduled")
            late = plan_due_health_report(conn, config, END + timedelta(days=15))
            self.assertIsNotNone(late)
            self.assertIsNone(plan_due_health_report(conn, config, END + timedelta(days=15)))
            row = conn.execute(
                "SELECT window_end FROM health_reports WHERE request_id=%s", (late,)
            ).fetchone()
            self.assertEqual(row[0], END + timedelta(days=7))
            self.assertEqual(
                conn.execute("SELECT next_run_at FROM health_report_schedule_state").fetchone()[0],
                END + timedelta(days=21),
            )

    def test_next_scheduled_policy_skips_a_missed_slot(self):
        from job_watcher.telegram_bot.health_report import plan_due_health_report

        config = self.bot_config(missed_runs="next_scheduled")
        with self.role_connection("telegram_bot") as conn:
            self.assertIsNone(plan_due_health_report(conn, config, NOW))
            self.assertIsNone(plan_due_health_report(conn, config, END + timedelta(hours=1)))
            self.assertEqual(conn.execute("SELECT count(*) FROM health_reports").fetchone()[0], 0)

    def test_manual_command_requests_now_without_moving_the_schedule(self):
        from job_watcher.telegram_bot.health_report import plan_due_health_report

        config = self.bot_config()
        with self.role_connection("telegram_bot") as conn:
            plan_due_health_report(conn, config, NOW)
            planned = conn.execute(
                "SELECT next_run_at FROM health_report_schedule_state"
            ).fetchone()[0]
            persist_bot_update(conn, self.update(2, "/health"), config, NOW)
            persist_bot_update(conn, self.update(3, "/health"), config, NOW + timedelta(minutes=1))
            rows = conn.execute(
                "SELECT trigger,window_end,bot_update_id FROM health_reports"
            ).fetchall()
            self.assertEqual(rows, [("manual", NOW, 2)])
            self.assertEqual(
                conn.execute("SELECT next_run_at FROM health_report_schedule_state").fetchone()[0],
                planned,
            )
            replies = [
                body
                for (body,) in conn.execute(
                    "SELECT body FROM outbound_parts WHERE bot_update_id IN (2,3) ORDER BY bot_update_id"
                ).fetchall()
            ]
            self.assertIn("Health report requested", replies[0])
            self.assertIn("Next planned report: 2026-11-30 10:00", replies[0])
            self.assertIn("still being prepared", replies[1])


class HealthReportEventPathTests(HealthReportCase):
    def test_request_reaches_matcher_and_report_is_delivered_once_even_when_paused(self):
        from job_watcher.telegram_bot.health_report import plan_due_health_report

        matcher_config = self.matcher_config()
        bot_config = self.bot_config()
        with self.role_connection("telegram_bot") as conn:
            plan_due_health_report(conn, bot_config, NOW)
            plan_due_health_report(conn, bot_config, END)
            (requested,) = outbox(conn, "health.report.requested")
        with self.role_connection("matcher") as conn:
            self.seed_matcher(conn, matcher_config)
            LiveMatcherProcessor(
                matcher_config.profiles,
                codex=matcher_config.codex,
                admission=matcher_config.admission,
                owner_id=matcher_config.owner_id,
            ).handle(conn, requested)
            (computed,) = outbox(conn, "health.report.computed")
        processor = LiveNotificationProcessor(bot_config)
        with self.role_connection("telegram_bot") as conn:
            conn.execute("UPDATE bot_control SET paused=true WHERE singleton")
            processor.handle(conn, computed)
            processor.handle(conn, computed)
            parts = conn.execute(
                "SELECT body FROM outbound_parts WHERE purpose='health'"
            ).fetchall()
            self.assertEqual(len(parts), 1)
            body = parts[0][0]
            self.assertIn("Состояние системы", body)
            self.assertIn("источники: @alpha — 1", body)
            self.assertIn("access_denied 403 — 1", body)
            # The processor queues parts at the real clock, which is later than END.
            sent = max(END, datetime.now(UTC))
            claim = claim_part(conn, sent, bot_config)
            self.assertEqual(claim.purpose, "health")
            complete_part(conn, claim, 77, sent)
            state, snapshot = conn.execute(
                "SELECT state,snapshot FROM health_reports WHERE request_id=%s",
                (requested.payload.request_id,),
            ).fetchone()
            self.assertEqual(state, "sent")
            self.assertEqual(snapshot["current"]["new_vacancies"], 3)
