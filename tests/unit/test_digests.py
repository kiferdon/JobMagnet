from datetime import UTC, datetime
import unittest

from job_watcher.config_delivery import DigestSchedule


class DigestTimeTests(unittest.TestCase):
    def test_daily_time_is_strictly_after_previous_run(self):
        from job_watcher.telegram_bot.digests import next_digest_at

        schedule = DigestSchedule(enabled=True, time="10:00")
        before = datetime(2026, 10, 27, 4, tzinfo=UTC)
        self.assertEqual(
            next_digest_at(schedule, "Asia/Yekaterinburg", before),
            datetime(2026, 10, 27, 5, tzinfo=UTC),
        )
        self.assertEqual(
            next_digest_at(schedule, "Asia/Yekaterinburg", datetime(2026, 10, 27, 5, tzinfo=UTC)),
            datetime(2026, 10, 28, 5, tzinfo=UTC),
        )

    def test_selected_weekday_and_dst_gap_and_fold(self):
        from job_watcher.telegram_bot.digests import next_digest_at

        self.assertEqual(
            next_digest_at(
                DigestSchedule(weekdays=[1], time="10:00"),
                "Asia/Yekaterinburg",
                datetime(2026, 10, 27, tzinfo=UTC),
            ),
            datetime(2026, 11, 2, 5, tzinfo=UTC),
        )
        gap = DigestSchedule(time="02:30")
        self.assertEqual(
            next_digest_at(gap, "Europe/Berlin", datetime(2026, 3, 29, tzinfo=UTC)),
            datetime(2026, 3, 29, 1, tzinfo=UTC),
        )
        fold = DigestSchedule(time="02:30")
        self.assertEqual(
            next_digest_at(fold, "Europe/Berlin", datetime(2026, 10, 25, 0, 30, tzinfo=UTC)),
            datetime(2026, 10, 26, 1, 30, tzinfo=UTC),
        )

    def test_invalid_schedule_settings_are_rejected(self):
        for changes in [
            dict(time="24:00"),
            dict(weekdays=[]),
            dict(weekdays=[1, 1]),
            dict(weekdays=[0]),
            dict(max_entries=0),
            dict(version=0),
            dict(missed_runs="drop"),
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                DigestSchedule(**changes)


class DigestCardTests(unittest.TestCase):
    def test_digest_uses_readable_escaped_cards_for_rules_and_semantic_results(self):
        from job_watcher.config_live import LiveConfig
        from job_watcher.contracts.scored import EvaluationV3
        from job_watcher.telegram_bot.digests import render_digest
        from tests.live_helpers import live_config_data
        from tests.unit.test_telegram_cards import card, VisibleHTML

        config = LiveConfig.model_validate(live_config_data())
        base = card()
        payload = EvaluationV3(
            **{**base.model_dump(), "profile_results": base.profile_results}
        ).model_dump(mode="json")
        semantic = {
            **payload,
            "facts": {**payload["facts"], "role": "<script>Engineer</script>"},
            "profile_results": [dict(payload["profile_results"][0])],
        }
        semantic["profile_results"][0].update(
            evaluator_version="codex-batch-v2",
            explanation="Why it fits: raw model explanation",
            evidence=[],
            model="synthetic-model",
        )
        for manual in (False, True):
            with self.subTest(manual=manual):
                body = render_digest([payload, semantic], config, manual=manual)
                self.assertIn("<b>Senior C++ Engineer</b>", body)
                self.assertIn("&lt;script&gt;Engineer&lt;/script&gt;", body)
                self.assertIn('href="https://company.example.test/careers?a=1&amp;b=2"', body)
                self.assertIn("Remote · Russia", body)
                self.assertIn("🛠 <b>Skills</b>", body)
                self.assertIn("Criteria resolved: <b>44%</b>", body)
                self.assertNotIn("Check before applying", body)
                self.assertIn("Published: 23 Oct, 11:00:00", body)
                self.assertIn("Detected: 23 Oct, 11:00:01", body)
                self.assertNotIn("skill-10", body)
                self.assertNotIn("required:", body)
                self.assertNotIn("Why it fits", body)
                self.assertNotIn("compensation", body)
                parser = VisibleHTML()
                parser.feed(body)
                self.assertEqual(parser.stack, [])
                self.assertEqual("Preview only" in body, manual)
