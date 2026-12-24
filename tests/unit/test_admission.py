import json
import unittest

from pydantic import ValidationError

from job_watcher.contracts.live import PublicationV2
from tests.live_helpers import live_publication_data


class AdmissionTests(unittest.TestCase):
    def admit(self, text, *, links=None, settings=None):
        from job_watcher.config_filtering import AdmissionSettings
        from job_watcher.domain.admission import admit_publication

        pub = PublicationV2.model_validate_json(
            json.dumps(
                live_publication_data(text=text, candidate_urls=links or [], application_url=None)
            )
        )
        return admit_publication(pub, settings or AdmissionSettings())

    def test_valid_and_uncertain_opportunities_pass_without_required_keywords(self):
        samples = [
            "Unreal Engine programmer needed. Remote.",
            "Systems engineer: networking and low latency.",
            "Trading infrastructure opportunity. Contact recruiter.",
            "Разработчик движка. Опыт обсуждается.",
            "C++ developer wanted. No salary or location specified.",
            "Реклама курса. Также ищем разработчика: откликнуться ниже.",
            "Hiring designers and engine programmers for two separate teams.",
            "Short opportunity",
            "Not a job? Details to follow.",
        ]
        for text in samples:
            with self.subTest(text=text):
                self.assertEqual(self.admit(text).state, "admitted")

    def test_empty_input_skips_but_link_only_posts_pass(self):
        self.assertEqual(self.admit(" \n").state, "locally_filtered")
        self.assertEqual(self.admit("", links=["https://example.com/jobs/1"]).state, "admitted")

    def test_templates_are_observation_only_unless_reviewed_and_activated(self):
        from job_watcher.config_filtering import AdmissionSettings

        raw = {"templates": [{"id": "admin", "pattern": "Техническое объявление"}]}
        settings = AdmissionSettings.model_validate(raw)
        result = self.admit("Техническое объявление", settings=settings)
        self.assertEqual(result.state, "admitted")
        self.assertEqual(result.template_hits, ["admin"])
        raw["templates"][0].update(active=True, reviewed=True)
        result = self.admit(
            "Техническое объявление", settings=AdmissionSettings.model_validate(raw)
        )
        self.assertEqual(result.state, "locally_filtered")
        self.assertEqual(result.reason, "administrative_template:admin")

    def test_job_cues_links_and_partial_matches_veto_administrative_skips(self):
        from job_watcher.config_filtering import AdmissionSettings

        for text, pattern, links in [
            ("Реклама: C++ developer", "Реклама: C\\+\\+ developer", []),
            ("Техническое объявление", "Техническое объявление", ["https://example.com/1"]),
            ("Техническое объявление\nHiring", "Техническое объявление", []),
        ]:
            options = AdmissionSettings.model_validate(
                {
                    "templates": [
                        {"id": "admin", "pattern": pattern, "active": True, "reviewed": True}
                    ]
                }
            )
            self.assertEqual(self.admit(text, links=links, settings=options).state, "admitted")

    def test_unsafe_or_unreviewed_templates_and_duplicate_ids_are_rejected(self):
        from job_watcher.config_filtering import AdmissionSettings

        for pattern in ["(a+)+$", "a.*", "(?=job)", "[", "\\1", "a{1,99999}"]:
            with self.subTest(pattern=pattern), self.assertRaises(ValidationError):
                AdmissionSettings(templates=[{"id": "bad", "pattern": pattern}])
        with self.assertRaises(ValidationError):
            AdmissionSettings(templates=[{"id": "bad", "pattern": "admin", "active": True}])
        with self.assertRaises(ValidationError):
            AdmissionSettings(templates=[{"id": "same", "pattern": "a"}] * 2)

    def test_long_and_disabled_inputs_fail_open(self):
        from job_watcher.config_filtering import AdmissionSettings

        self.assertEqual(self.admit("a" * 10000).state, "admitted")
        self.assertEqual(
            self.admit("", settings=AdmissionSettings(enabled=False)).state, "admitted"
        )

    def test_fingerprint_tracks_policy_and_settings(self):
        from job_watcher.config_filtering import AdmissionSettings
        from job_watcher.domain.admission import admission_fingerprint

        a = admission_fingerprint(AdmissionSettings(), [])
        self.assertEqual(a, admission_fingerprint(AdmissionSettings(), []))
        self.assertNotEqual(a, admission_fingerprint(AdmissionSettings(enabled=False), []))


class VacancyGateSettingsTests(unittest.TestCase):
    def test_defaults_skip_three_week_old_and_removed_vacancies(self):
        from job_watcher.config_filtering import AdmissionSettings

        settings = AdmissionSettings()
        self.assertEqual((settings.max_vacancy_age_days, settings.exclude_unavailable), (21, True))
        disabled = AdmissionSettings.model_validate(
            {"max_vacancy_age_days": None, "exclude_unavailable": False}
        )
        self.assertIsNone(disabled.max_vacancy_age_days)
        for value in [0, 366, "21"]:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                AdmissionSettings.model_validate({"max_vacancy_age_days": value})

    def test_age_uses_the_newest_post_and_falls_back_to_discovery(self):
        from datetime import UTC, datetime
        from job_watcher.matcher.admission_repository import newest_post_at

        older, newer, discovered = (
            PublicationV2.model_validate_json(json.dumps(live_publication_data(**changes)))
            for changes in [
                {"published_at": "2026-10-01T00:00:00Z"},
                {"published_at": "2026-10-20T00:00:00Z"},
                {"published_at": None, "discovered_at": "2026-10-25T00:00:00Z"},
            ]
        )
        self.assertEqual(newest_post_at([older, newer]), datetime(2026, 10, 20, tzinfo=UTC))
        self.assertEqual(newest_post_at([older, discovered]), datetime(2026, 10, 25, tzinfo=UTC))
        self.assertIsNone(newest_post_at([]))
