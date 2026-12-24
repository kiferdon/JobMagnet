import json
import unittest

from job_watcher.config_live import LiveConfig
from tests.live_helpers import live_config_data


class JobLinkTests(unittest.TestCase):
    def test_tracking_is_removed_but_job_identity_query_is_preserved(self):
        from job_watcher.domain.job_links import canonical_job_link

        self.assertEqual(
            canonical_job_link("https://jobs.example.test/view?jobId=42&utm_source=tg#apply"),
            "https://jobs.example.test/view?jobId=42",
        )
        self.assertNotEqual(
            canonical_job_link("https://jobs.example.test/view?jobId=42"),
            canonical_job_link("https://jobs.example.test/view?jobId=43"),
        )

    def test_linkedin_slug_regional_host_and_search_alias_share_identity(self):
        from job_watcher.domain.job_links import canonical_job_link

        expected = "https://www.linkedin.com/jobs/view/123456789"
        for url in [
            "https://www.linkedin.com/jobs/view/cpp-engineer-at-example-123456789?trk=feed",
            "https://uk.linkedin.com/jobs/view/123456789/",
            "https://www.linkedin.com/jobs/search/?currentJobId=123456789&keywords=cpp",
        ]:
            with self.subTest(url=url):
                self.assertEqual(canonical_job_link(url), expected)

    def test_telegram_post_reference_differs_from_contact_and_start_action(self):
        from job_watcher.domain.job_links import canonical_job_link, telegram_post_reference

        self.assertEqual(
            telegram_post_reference("https://t.me/s/ExampleJobs/123?single"), ("examplejobs", "123")
        )
        self.assertEqual(
            canonical_job_link("https://telegram.me/ExampleJobs/123"),
            "https://t.me/examplejobs/123",
        )
        for url in [
            "https://t.me/recruiter",
            "https://t.me/example_bot?start=job42",
            "https://t.me/+invite",
        ]:
            with self.subTest(url=url):
                self.assertIsNone(telegram_post_reference(url))
                self.assertIsNone(canonical_job_link(url))

    def test_unsafe_urls_have_no_candidate_identity(self):
        from job_watcher.domain.job_links import canonical_job_link

        for url in [
            "file:///etc/passwd",
            "https://user:secret@example.test/jobs/1",
            "https://127.0.0.1/jobs/1",
            "https://example.test:8443/jobs/1",
            "https://example.test/\r\nX:bad",
        ]:
            with self.subTest(url=url):
                self.assertIsNone(canonical_job_link(url))

    def test_repeated_identity_parameters_do_not_collapse_different_order(self):
        from job_watcher.domain.job_links import canonical_job_link

        self.assertNotEqual(
            canonical_job_link("https://example.test/job?id=1&id=2"),
            canonical_job_link("https://example.test/job?id=2&id=1"),
        )
        self.assertIsNone(
            canonical_job_link("https://linkedin.com/jobs/search/?currentJobId=1&currentJobId=2")
        )


class PostTriageTests(unittest.TestCase):
    def test_informative_single_and_short_uncertain_posts_remain_available(self):
        from job_watcher.domain.post_triage import triage_post

        full = triage_post(
            "Вакансия: C++ разработчик. Требования: опыт C++, Linux. Задачи: разработка движка. Условия: удаленно. Пишите @recruiter.",
            [],
        )
        self.assertEqual(full.kind, "single")
        self.assertTrue(full.informative)
        short = triage_post("C++ programmer wanted", [])
        self.assertIn(short.kind, {"single", "uncertain"})
        self.assertFalse(short.rejected)

    def test_only_external_link_is_the_job_link_without_job_words(self):
        from job_watcher.domain.post_triage import triage_post

        article = "https://teletype.in/@synthetic/AbC123"
        sdet = triage_post("STAFF SDET | RELOCATION | SYNTHETIC #qa " + article, [article])
        self.assertEqual((sdet.kind, sdet.links), ("linked", (article,)))
        page = "https://synthetic.example.test/open/sdet-lead"
        self.assertEqual(triage_post("#JOB Lead SDET", [page]).links, (page,))
        # Several links without job words remain unadmitted.
        two = triage_post("Read more", [page, "https://synthetic.example.test/other/page"])
        self.assertEqual(two.links, ())

    def test_article_hosts_are_job_page_candidates(self):
        from job_watcher.domain.job_links import candidate_job_link

        for url in [
            "https://teletype.in/@synthetic/AbC123",
            "https://telegra.ph/Synthetic-Role-11-20",
        ]:
            with self.subTest(url=url):
                self.assertEqual(candidate_job_link(url, job_context=False), url)
        self.assertIsNone(candidate_job_link("https://teletype.in/", job_context=False))

    def test_linked_job_and_later_digest_have_the_same_canonical_link(self):
        from job_watcher.domain.post_triage import triage_post

        first = triage_post(
            "C++ engineer vacancy", ["https://careers.example.test/jobs/42?utm_source=tg"]
        )
        digest = triage_post(
            "Дайджест вакансий",
            ["https://careers.example.test/jobs/42", "https://careers.example.test/jobs/43"],
        )
        self.assertEqual(first.kind, "linked")
        self.assertEqual(digest.kind, "multiple")
        self.assertEqual(first.links[0], digest.links[0])

    def test_repeated_link_in_one_post_is_only_one_opportunity(self):
        from job_watcher.domain.post_triage import triage_post

        result = triage_post(
            "Вакансия C++",
            ["https://jobs.example.test/job/42", "https://jobs.example.test/job/42?utm_medium=tg"],
        )
        self.assertEqual(result.kind, "linked")
        self.assertEqual(len(result.links), 1)

    def test_mixed_job_and_ad_is_not_rejected(self):
        from job_watcher.domain.post_triage import triage_post

        result = triage_post(
            "Реклама: разместить вакансию. Также ищем C++ разработчика. Требования: Linux. Отклик @recruiter",
            [],
        )
        self.assertNotEqual(result.kind, "other")
        self.assertFalse(result.rejected)

    def test_contacts_socials_and_training_links_are_not_job_parts(self):
        from job_watcher.domain.post_triage import triage_post

        result = triage_post(
            "C++ engineer, requirements Linux, remote. Apply @recruiter",
            [
                "https://t.me/recruiter",
                "https://youtube.com/watch?v=1",
                "https://example.test/course/cpp",
            ],
        )
        self.assertEqual(result.links, ())
        self.assertFalse(result.rejected)

    def test_text_only_multiple_jobs_preserve_exact_source_spans(self):
        from job_watcher.domain.post_triage import triage_post

        text = "Вакансия: C++ разработчик\nТребования: Linux. Отклик @recruiter\n\nВакансия: Unreal developer\nТребования: UE5. Пишите @recruiter"
        result = triage_post(text, [])
        self.assertEqual(result.kind, "multiple")
        self.assertEqual(len(result.spans), 2)
        for start, end in result.spans:
            self.assertTrue(text[start:end].strip())
        self.assertIn("C++", text[slice(*result.spans[0])])
        self.assertIn("Unreal", text[slice(*result.spans[1])])

    def test_ambiguous_many_roles_do_not_silently_choose_one(self):
        from job_watcher.domain.post_triage import triage_post

        result = triage_post(
            "Ищем C++ разработчика и технического художника в разные команды. Пишите @recruiter", []
        )
        self.assertIn(result.kind, {"multiple", "uncertain"})
        self.assertFalse(result.rejected)

    def test_plain_admin_notice_can_be_other_but_does_not_imply_fit_rejection(self):
        from job_watcher.domain.post_triage import triage_post

        result = triage_post("Техническое объявление: завтра канал на обслуживании.", [])
        self.assertEqual(result.kind, "other")
        self.assertFalse(result.rejected)


class ContentSettingsTests(unittest.TestCase):
    def test_old_installations_keep_the_previous_content_mode(self):
        config = LiveConfig.model_validate_json(json.dumps(live_config_data()))
        self.assertFalse(config.content.enabled)

    def test_limits_and_scoping_validate_without_model_or_profile_changes(self):
        from scripts.prepare_live_runtime import scoped_configurations

        config = LiveConfig.model_validate_json(
            json.dumps(live_config_data(content={"enabled": True, "telegram_text": True}))
        )
        scoped = scoped_configurations(config)
        self.assertTrue(scoped["matcher"]["content"]["enabled"])
        self.assertTrue(scoped["web_reader"]["content"]["enabled"])
        self.assertEqual(
            scoped["matcher"]["profiles"], [p.model_dump(mode="json") for p in config.profiles]
        )
        for value in [
            {"max_redirects": 50},
            {"fetch_timeout_seconds": 0},
            {"cache_ttl_seconds": -1},
            {"max_response_bytes": 1},
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                LiveConfig.model_validate_json(json.dumps(live_config_data(content=value)))


if __name__ == "__main__":
    unittest.main()


class HirifyAliasTriageTests(unittest.TestCase):
    def test_same_hirify_numeric_identity_is_one_link_with_preferred_description_url(self):
        from job_watcher.domain.post_triage import triage_post

        primary = "https://hirify.me/jobs/123-new-title"
        old = "https://hirify.me/jobs/123-old-title"
        result = triage_post("C++ engineer vacancy", [primary, old])
        self.assertEqual(result.links, (primary,))
        self.assertEqual(result.kind, "linked")
        distinct = triage_post("Job digest", [primary, "https://hirify.me/jobs/124-other-role"])
        self.assertEqual(len(distinct.links), 2)


class RetrievalLinkAdmissionTests(unittest.TestCase):
    def test_ingamejob_employment_survey_is_not_a_job_link(self):
        from job_watcher.domain.post_triage import triage_post

        survey = "https://ingamejob.com/en/games-industry-employment-survey/2026"
        vacancy = "https://ingamejob.com/en/job/synthetic-engineer"
        self.assertEqual(triage_post("Опрос индустрии", [survey]).links, ())
        self.assertEqual(triage_post("Hiring a C++ engineer", [survey, vacancy]).links, (vacancy,))

    def test_survey_attachment_does_not_become_the_only_job_link(self):
        from job_watcher.domain.post_triage import triage_post

        survey = "https://ingamejob.com/en/games-industry-employment-survey/2026"
        attachment = "https://media.controller.bot/media/files/123/sample.png?sig=example"
        vacancy = "https://ingamejob.com/en/job/synthetic-engineer"
        self.assertEqual(triage_post("Опрос индустрии", [survey, attachment]).links, ())
        self.assertEqual(
            triage_post("Hiring a C++ engineer", [survey, attachment, vacancy]).links,
            (vacancy,),
        )

    def test_conflicting_linkedin_identity_is_rejected(self):
        from job_watcher.domain.job_links import canonical_job_link, candidate_job_link

        for suffix in ("?currentJobId=43", "?currentJobId=42&currentJobId=43"):
            url = "https://fi.linkedin.com/jobs/view/engineer-42" + suffix
            with self.subTest(url=url):
                self.assertIsNone(canonical_job_link(url))
                self.assertIsNone(candidate_job_link(url))

    def test_unknown_query_cannot_turn_arbitrary_linkedin_path_into_job(self):
        from job_watcher.domain.job_links import canonical_job_link, candidate_job_link

        for path in ("in/person", "company/studio", "unknown", "posts/person-activity-123"):
            with self.subTest(path=path):
                value = canonical_job_link("https://linkedin.com/" + path + "?currentJobId=42")
                self.assertNotEqual(value, "https://www.linkedin.com/jobs/view/42")
        self.assertIsNone(candidate_job_link("https://linkedin.com.evil.example/jobs/view/42"))
        self.assertEqual(
            candidate_job_link("https://lnkd.in/p/synthetic"), "https://lnkd.in/p/synthetic"
        )
        self.assertNotEqual(
            canonical_job_link("https://studio.example/jobs/42?version=one"),
            canonical_job_link("https://studio.example/jobs/42?version=two"),
        )
