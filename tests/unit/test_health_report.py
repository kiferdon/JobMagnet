from datetime import UTC, datetime, timedelta
import json
import unittest
from uuid import uuid4

from job_watcher.config_delivery import HealthReportSchedule
from job_watcher.contracts.health import (
    CodexStats,
    ContentOutcomes,
    HealthBacklog,
    HealthCount,
    HealthReportComputed,
    HealthReportRequested,
    HealthWindow,
    RetrievalStats,
)

END = datetime(2026, 11, 30, 5, tzinfo=UTC)  # Monday 10:00 Asia/Yekaterinburg
START = END - timedelta(days=7)
PREVIOUS = START - timedelta(days=7)


def job(state, origin=None, quality=None, length=1000, url=None, code=None, status=None):
    return {
        "state": state,
        "origin": origin,
        "quality": quality,
        "length": length,
        "content_url": url,
        "error_code": code,
        "http_status": status,
    }


def window(start, end, **changes):
    return HealthWindow(start=start, end=end, **changes)


def report(current=None, previous=None, backlog=None, computed_at=END + timedelta(minutes=1)):
    return HealthReportComputed(
        request_id=uuid4(),
        owner_id="123456",
        computed_at=computed_at,
        current=current or window(START, END),
        previous=previous or window(PREVIOUS, START),
        backlog=backlog or HealthBacklog(),
    )


def config(**changes):
    from job_watcher.config_live import LiveConfig
    from tests.live_helpers import live_config_data

    return LiveConfig.model_validate_json(
        json.dumps(live_config_data(source_labels={"allowed": "@example"}, **changes))
    )


BOT = {"alerts": 2, "digests": 1, "digest_vacancies": 5, "send_failures": 0}


class ClassificationTests(unittest.TestCase):
    def test_assessed_text_wins_over_other_links_and_prefers_full_page(self):
        from job_watcher.matcher.health_report import classify_vacancy

        cases = [
            ([job("succeeded", "original_page", "complete")], "full"),
            ([job("succeeded", "hirify_api", "complete")], "full"),
            ([job("succeeded", None, None)], "full"),
            ([job("succeeded", "telegram_post", "complete")], "telegram_post"),
            ([job("succeeded", "telegram_post", "post_fallback")], "post_fallback"),
            ([job("succeeded", "telegram_post", "fragment")], "post_fallback"),
            (
                [
                    job("content_unavailable"),
                    job("succeeded", "telegram_post", "post_fallback"),
                    job("succeeded", "original_page", "complete"),
                ],
                "full",
            ),
            ([job("content_unavailable"), job("pending")], "pending"),
            ([job("content_unavailable"), job("failed")], "unavailable"),
            ([job("failed")], "failed"),
            ([job("screened_out")], "filtered"),
            ([], "no_job"),
        ]
        for jobs, expected in cases:
            with self.subTest(expected=expected, jobs=[j["state"] for j in jobs]):
                self.assertEqual(classify_vacancy("ready", jobs)[0], expected)
        self.assertEqual(
            classify_vacancy("locally_filtered", [job("succeeded")]), ("filtered", None)
        )

    def test_content_summary_counts_short_texts_and_explains_unavailable(self):
        from job_watcher.matcher.health_report import summarize_content

        vacancies = [
            {"processing_state": "ready", "source_id": "a", "jobs": [job("succeeded", length=599)]},
            {"processing_state": "ready", "source_id": "a", "jobs": [job("succeeded")]},
            {
                "processing_state": "ready",
                "source_id": "a",
                "jobs": [
                    job(
                        "content_unavailable",
                        url="https://www.LinkedIn.com/jobs/view/1",
                        code="access_denied",
                        status="403",
                    )
                ],
            },
            {
                "processing_state": None,
                "source_id": "b",
                "jobs": [job("content_unavailable", url="https://hh.ru/vacancy/2")],
            },
            {
                "processing_state": None,
                "source_id": "b",
                "jobs": [job("content_unavailable", code="Bad Code!")],
            },
        ]
        outcomes, reasons, sources, domains = summarize_content(vacancies)
        self.assertEqual(outcomes.full, 2)
        self.assertEqual(outcomes.short, 1)
        self.assertEqual(outcomes.unavailable, 3)
        self.assertEqual(
            {r.key: r.count for r in reasons},
            {"access_denied 403": 1, "no_request": 1, "unknown": 1},
        )
        self.assertEqual([(s.key, s.count) for s in sources], [("b", 2), ("a", 1)])
        self.assertEqual(
            {d.key: d.count for d in domains}, {"linkedin.com": 1, "hh.ru": 1, "no_link": 1}
        )

    def test_retrieval_and_codex_summaries(self):
        from job_watcher.matcher.health_report import summarize_codex, summarize_retrieval

        stats, failures, domains = summarize_retrieval(
            [
                ("fetched", None, None, "https://a.example/1"),
                ("cached", None, None, "https://a.example/2"),
                ("listing", None, None, "https://a.example/3"),
                ("failed", "access_denied", "403", "https://b.example/1"),
                ("failed", "access_denied", "403", "https://b.example/2"),
                ("failed", "missing_description", None, "https://c.example/1"),
                ("superseded", "hirify_cooldown", None, "https://c.example/2"),
                ("retrying", "timeout", None, "https://c.example/3"),
            ]
        )
        self.assertEqual(
            stats,
            RetrievalStats(
                requests=8, succeeded=2, listings=1, failed=3, superseded=1, in_flight=1
            ),
        )
        self.assertEqual(failures[0], HealthCount(key="access_denied 403", count=2))
        self.assertEqual(domains[0], HealthCount(key="b.example", count=2))
        codex, errors, jobs = summarize_codex(
            [
                (None, 3, 100, 20, 10, True, True),
                ("codex_quota", 2, 0, 0, 0, False, True),
                (None, 1, 0, 0, 0, False, False),
            ],
            ["codex_input_too_large", "codex_invalid_result", "codex_invalid_result"],
        )
        self.assertEqual(
            codex,
            CodexStats(
                batches=3,
                failed_batches=1,
                items=6,
                input_tokens=100,
                cached_input_tokens=20,
                output_tokens=10,
                unknown_usage_batches=1,
            ),
        )
        self.assertEqual(errors, [HealthCount(key="codex_quota", count=1)])
        self.assertEqual(jobs[0], HealthCount(key="codex_invalid_result", count=2))

    def test_breakdowns_are_bounded_and_labels_sanitized(self):
        from collections import Counter
        from job_watcher.matcher.health_report import domain, label, top

        self.assertEqual(len(top(Counter({f"k{i}": i + 1 for i in range(20)}))), 8)
        self.assertEqual(label("<script>"), "other")
        self.assertEqual(domain("not a url"), "other")
        self.assertEqual(domain(None), "no_link")
        self.assertEqual(domain("https://xn--80ak6aa92e.com/a"), "xn--80ak6aa92e.com")


class ContractTests(unittest.TestCase):
    def test_events_round_trip_through_the_versioned_envelope(self):
        from job_watcher.contracts.events import EventEnvelope, decode_event, encode_event

        request = HealthReportRequested(
            request_id=uuid4(),
            owner_id="123456",
            trigger="scheduled",
            window_end=END,
            requested_at=END,
        )
        for route, payload in (
            ("health.report.requested", request),
            ("health.report.computed", report()),
        ):
            event = EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=END,
                correlation_id=uuid4(),
                payload=payload,
            )
            self.assertEqual(decode_event(encode_event(event), route), event)

    def test_routes_reach_only_their_consumers(self):
        from job_watcher.infrastructure.inbox import INPUT_ROUTES

        self.assertIn("health.report.requested", INPUT_ROUTES["matcher"])
        self.assertIn("health.report.computed", INPUT_ROUTES["telegram_bot"])
        self.assertNotIn("health.report.requested", INPUT_ROUTES["telegram_bot"])
        self.assertNotIn("health.report.computed", INPUT_ROUTES["matcher"])

    def test_invalid_snapshots_are_rejected(self):
        with self.assertRaises(ValueError):
            report(previous=window(PREVIOUS, START - timedelta(hours=1)))
        with self.assertRaises(ValueError):
            window(END, START)
        with self.assertRaises(ValueError):
            window(
                START,
                END,
                retrieval_failures=[HealthCount(key=f"k{i}", count=1) for i in range(9)],
            )
        with self.assertRaises(ValueError):
            HealthCount(key="bad\nkey", count=1)
        with self.assertRaises(ValueError):
            HealthBacklog(codex_last_error_code="Not A Code")


class ScheduleTests(unittest.TestCase):
    def test_default_is_monday_ten_and_settings_are_validated(self):
        from job_watcher.telegram_bot.digests import next_digest_at

        schedule = HealthReportSchedule(enabled=True)
        self.assertEqual(
            next_digest_at(schedule, "Asia/Yekaterinburg", datetime(2026, 11, 29, tzinfo=UTC)),
            END,
        )
        self.assertEqual(
            next_digest_at(schedule, "Asia/Yekaterinburg", END),
            END + timedelta(days=7),
        )
        self.assertEqual(
            next_digest_at(
                HealthReportSchedule(time="02:30"),
                "Europe/Berlin",
                datetime(2026, 3, 24, tzinfo=UTC),
            ),
            datetime(2026, 3, 30, 0, 30, tzinfo=UTC),
        )
        for changes in [
            dict(time="7:00"),
            dict(weekdays=[]),
            dict(weekdays=[8]),
            dict(weekdays=[1, 1]),
            dict(missed_runs="drop"),
            dict(version=1),
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                HealthReportSchedule(**changes)

    def test_live_config_accepts_the_schedule_and_defaults_to_disabled(self):
        self.assertFalse(config().health_report.enabled)
        self.assertEqual(
            config(health_report={"enabled": True, "weekdays": [1, 4]}).health_report.weekdays,
            [1, 4],
        )


class RenderingTests(unittest.TestCase):
    def test_worse_rules_ignore_noise_and_flag_real_regressions(self):
        from job_watcher.telegram_bot.health_report import share_worse, worse_down, worse_up

        self.assertFalse(worse_up(2, 0))
        self.assertTrue(worse_up(3, 0))
        self.assertFalse(worse_up(110, 100))
        self.assertTrue(worse_up(120, 100))
        self.assertTrue(worse_down(70, 100))
        self.assertFalse(worse_down(90, 100))
        self.assertTrue(share_worse(20, 100, 10, 100))
        self.assertFalse(share_worse(20, 200, 10, 100))
        self.assertTrue(share_worse(40, 100, 50, 100, higher_is_worse=False))

    def test_report_is_compact_russian_plain_text_with_regressions_marked(self):
        from job_watcher.telegram_bot.health_report import render_health_report

        current = window(
            START,
            END,
            posts_received=1777,
            new_vacancies=400,
            assessed_vacancies=200,
            content=ContentOutcomes(
                full=150, post_fallback=40, telegram_post=20, short=12, unavailable=60, pending=5
            ),
            unavailable_reasons=[HealthCount(key="access_denied 403", count=40)],
            unavailable_sources=[HealthCount(key="allowed", count=60)],
            unavailable_domains=[HealthCount(key="no_link", count=3)],
            retrieval=RetrievalStats(requests=300, succeeded=180, failed=120),
            retrieval_failures=[HealthCount(key="missing_description", count=70)],
            codex=CodexStats(
                batches=90,
                failed_batches=12,
                items=400,
                input_tokens=4_100_000,
                output_tokens=21_000,
            ),
            codex_batch_errors=[HealthCount(key="codex_quota", count=12)],
        )
        previous = window(
            PREVIOUS,
            START,
            new_vacancies=380,
            assessed_vacancies=210,
            content=ContentOutcomes(full=200, post_fallback=40, unavailable=20),
            retrieval=RetrievalStats(requests=300, succeeded=250, failed=50),
            codex=CodexStats(batches=80, failed_batches=2),
        )
        text = render_health_report(
            report(
                current,
                previous,
                HealthBacklog(
                    retrieval_stuck=2,
                    codex_pending=4,
                    codex_oldest_pending_at=END - timedelta(hours=3),
                ),
            ),
            {"current": BOT, "previous": BOT},
            config(),
        )
        self.assertIn("🩺 Состояние системы за 7 дней", text)
        self.assertIn("23.11 10:00 — 30.11 10:00 (Asia/Yekaterinburg)", text)
        self.assertIn("Content unavailable: 60 · 22% (8%) ⚠️", text)
        self.assertIn("источники: @example — 60", text)
        self.assertIn("домены: без ссылки — 3", text)
        self.assertIn("Токены: вход 4,1 млн", text)
        self.assertIn("старейшее ожидание 3 ч ⚠️", text)
        self.assertIn("зависло >1 ч: 2 ⚠️", text)
        self.assertIn("Итог: хуже — ", text)
        self.assertIn("полный текст", text.rsplit("Итог", 1)[1])
        self.assertNotIn("оценено Codex,", text.rsplit("Итог", 1)[1])
        self.assertNotRegex(text, r"</?[a-z]+>")
        self.assertLess(len(text), 3000)

    def test_unchanged_week_reports_no_regressions(self):
        from job_watcher.telegram_bot.health_report import render_health_report

        text = render_health_report(report(), {"current": BOT, "previous": BOT}, config())
        self.assertIn("Итог: ухудшений нет ✅", text)
        self.assertNotIn("⚠️ —", text.split("\n", 3)[3])
        late = render_health_report(
            report(computed_at=END + timedelta(days=2)), {"current": BOT, "previous": BOT}, config()
        )
        self.assertIn("отчёт запоздал", late)


if __name__ == "__main__":
    unittest.main()
