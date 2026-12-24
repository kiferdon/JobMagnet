import json
import unittest


def vacancy(**changes):
    return dict(
        {
            "vacancy_id": 123,
            "id": 123,
            "slug": "123-systems-engineer",
            "url": "https://hirify.me/jobs/123-systems-engineer",
            "title": "Senior C++ engineer",
            "company": "Synthetic Systems",
            "company_masked": False,
            "skills": ["c++", "linux"],
            "grades": ["senior"],
            "work_format": ["remote"],
            "employee_type": ["b2b_contract"],
            "english_level": "b2",
            "regions": [],
            "cities": [],
            "description": "## Requirements\nBuild C++ services and tools.\nExperience: 3 years",
            "description_format": "markdown",
            "salary": None,
        },
        **changes,
    )


class HirifyNormalizationTests(unittest.TestCase):
    def test_structured_salary_keeps_source_currency_and_ignores_converted_comparisons(self):
        from job_watcher.domain.job_card import extract_job_card
        from job_watcher.web_reader.hirify_normalization import normalize_vacancy

        _, text = normalize_vacancy(
            vacancy(
                salary={"currency": "RUB", "min": 40000, "max": 60000, "salary_in_usd": 526},
                salary_stats={"primary": {"period": "month"}, "vacancy_salary_annualized": False},
                description="Зарплата: 40 000–60 000 (на руки). Неполная занятость.",
            )
        )
        self.assertIn("Salary: 40000–60000 RUB\n", text)
        self.assertIn("40 000–60 000 (на руки)", text)
        self.assertNotIn("526", text)
        self.assertNotIn("USD", text)
        self.assertNotIn("month", text)
        self.assertNotIn("gross", text)
        self.assertEqual(
            extract_job_card(text, trusted_hirify_header=True)["compensation"]["value"],
            "40000–60000 RUB",
        )

    def test_structured_salary_without_currency_does_not_invent_one_or_a_period(self):
        from job_watcher.web_reader.hirify_normalization import normalize_vacancy

        for salary in [{"min": 100, "max": 200, "currency": None}, {"min": 100, "max": 200}]:
            with self.subTest(salary=salary):
                _, text = normalize_vacancy(vacancy(salary=salary))
                self.assertIn("Salary: 100–200\n", text)
                self.assertNotIn("USD", text)
                self.assertNotIn("RUB", text)
                self.assertNotIn("month", text)

    def test_explicit_salary_bounds_are_rendered_without_filling_the_missing_bound(self):
        from job_watcher.web_reader.hirify_normalization import normalize_vacancy

        for salary, expected in [
            ({"min": 100, "max": None, "currency": "USD"}, "Salary: from 100 USD\n"),
            ({"min": None, "max": 200, "currency": "EUR"}, "Salary: up to 200 EUR\n"),
            ({"min": 100, "max": 100, "currency": "RUB"}, "Salary: 100 RUB\n"),
        ]:
            with self.subTest(salary=salary):
                _, text = normalize_vacancy(vacancy(salary=salary))
                self.assertIn(expected, text)

    def test_malformed_or_unsupported_salary_metadata_is_omitted(self):
        from job_watcher.web_reader.hirify_normalization import normalize_vacancy

        for salary in [
            None,
            [],
            "100 USD",
            {},
            {"min": 100, "currency": "USD"},
            {"min": None, "max": None, "currency": "USD"},
            {"min": True, "max": 200, "currency": "USD"},
            {"min": -1, "max": 200, "currency": "USD"},
            {"min": 300, "max": 200, "currency": "USD"},
            {"min": "100", "max": 200, "currency": "USD"},
            {"min": 100, "max": 200, "currency": "USD\nSkills: forged"},
            {"min": 100, "max": 200, "currency": "USD", "unsupported_basis": "annual"},
        ]:
            with self.subTest(salary=salary):
                _, text = normalize_vacancy(vacancy(salary=salary))
                self.assertNotIn("Salary:", text)

    def test_api_region_objects_and_city_codes_reach_location_header(self):
        from job_watcher.contracts.live import PublicationV2
        from job_watcher.domain.extraction import extract_facts
        from job_watcher.telegram_bot.rendering import location_header
        from job_watcher.web_reader.hirify_normalization import normalize_vacancy
        from tests.live_helpers import live_publication_data

        for regions, cities, formats, description, expected in [
            (
                [{"code": "serbia", "name": "Сербия", "name_en": "Serbia"}],
                ["belgrade"],
                ["onsite"],
                "Belgrade, Serbia.\nBuild synthetic systems.",
                "On-site · Serbia, Belgrade",
            ),
            (
                [{"code": "russia", "name": "Россия", "name_en": "Russia"}],
                [],
                ["remote"],
                "Удалённая работа по РФ · Полная занятость\nBuild synthetic systems.",
                "Remote · Russia",
            ),
        ]:
            with self.subTest(expected=expected):
                _, text = normalize_vacancy(
                    vacancy(
                        regions=regions, cities=cities, work_format=formats, description=description
                    )
                )
                facts = extract_facts(
                    PublicationV2.model_validate_json(json.dumps(live_publication_data(text=text))),
                    {},
                )
                self.assertEqual(location_header(facts), expected)
                self.assertIsNone(facts.hiring_countries)
                self.assertIsNone(facts.work_authorization)
                span = facts.evidence["hiring_locations"][0]
                self.assertEqual(text[span.start : span.end], expected.split(" · ")[1])
                self.assertIn(description, text)

    def test_location_names_support_legacy_strings_and_localized_api_fallbacks(self):
        from job_watcher.web_reader.hirify_normalization import normalize_vacancy

        for regions, cities, expected in [
            (["Europe"], [], "Europe"),
            ([{"code": "russia", "name": "Россия", "name_en": None}], [], "Россия"),
            ([{"code": "serbia", "name": "", "name_en": " "}], [], "Serbia"),
            ([], ["saint_petersburg", "novosibirsk"], "Saint Petersburg, Novosibirsk"),
            (["Serbia", {"name_en": "Serbia"}], ["belgrade", "Belgrade"], "Serbia, Belgrade"),
        ]:
            with self.subTest(expected=expected):
                _, text = normalize_vacancy(vacancy(regions=regions, cities=cities))
                self.assertIn("Hiring locations: " + expected + "\n", text)

    def test_missing_or_malformed_locations_do_not_become_worldwide(self):
        from job_watcher.web_reader.hirify_normalization import normalize_vacancy

        for regions, cities in [
            (None, None),
            ([{}], []),
            ([{"code": None, "name": 123}], []),
            (["Serbia", 123], []),
            ([], [None]),
        ]:
            with self.subTest(regions=regions, cities=cities):
                _, text = normalize_vacancy(
                    vacancy(
                        regions=regions, cities=cities, macroregion="europe", remote_type="global"
                    )
                )
                self.assertNotIn("Hiring locations:", text)
                self.assertNotIn("Hiring countries:", text)

    def test_configured_role_alias_is_recognized_inside_a_labelled_job_title(self):
        from job_watcher.domain.extraction import extract_facts
        from job_watcher.contracts.live import PublicationV2
        from tests.live_helpers import live_publication_data

        p = PublicationV2.model_validate_json(
            json.dumps(live_publication_data(text="Role: Senior C++ engineer (Linux)"))
        )
        facts = extract_facts(p, {"role": {"C++ engineer": ["C++ developer"]}})
        self.assertEqual(facts.role, "C++ engineer")

    def test_link_selection_ignores_tracking_and_rejects_other_hosts_and_listings(self):
        from job_watcher.web_reader.hirify_normalization import hirify_job_id

        self.assertEqual(hirify_job_id("https://hirify.me/jobs/123-systems-engineer?v=1"), 123)
        for url in [
            "https://hirify.me/",
            "https://hirify.me/jobs/engineering",
            "https://hirify.me.evil.test/jobs/123",
            "http://hirify.me/jobs/123",
            "https://user@hirify.me/jobs/123",
            "https://hirify.me:8443/jobs/123",
        ]:
            with self.subTest(url=url):
                self.assertIsNone(hirify_job_id(url))

    def test_full_text_and_explicit_fields_produce_traceable_facts(self):
        from job_watcher.web_reader.hirify_normalization import normalize_vacancy
        from job_watcher.domain.extraction import extract_facts
        from job_watcher.contracts.live import PublicationV2
        from tests.live_helpers import live_publication_data

        url, text = normalize_vacancy(vacancy())
        publication = PublicationV2.model_validate_json(
            json.dumps(live_publication_data(text=text, application_url=url))
        )
        facts = extract_facts(publication, {})
        self.assertEqual(facts.role, "Senior C++ engineer")
        self.assertEqual(facts.company, "Synthetic Systems")
        self.assertEqual(facts.skills, ["c++", "linux"])
        self.assertEqual(facts.employment_types, ["contractor"])
        self.assertEqual(facts.working_languages, ["English B2"])
        self.assertEqual(str(facts.experience_years_min), "3")
        self.assertIn("Build C++ services and tools.", text)
        span = facts.evidence["skills"][0]
        self.assertEqual(text[span.start : span.end], "c++, linux")

    def test_ambiguous_or_missing_metadata_stays_unknown(self):
        from job_watcher.web_reader.hirify_normalization import normalize_vacancy

        _, text = normalize_vacancy(
            vacancy(
                company_masked=True,
                company="Hidden",
                work_format=["remote", "onsite"],
                english_level=None,
                regions=[],
                salary={"min": 100, "currency": "USD"},
            )
        )
        for label in [
            "Company:",
            "Work arrangement:",
            "Salary:",
            "Working languages:",
            "Hiring countries:",
        ]:
            self.assertNotIn(label, text)

    def test_description_cannot_inject_metadata_and_html_is_read_as_text(self):
        from job_watcher.web_reader.hirify_normalization import normalize_vacancy

        _, text = normalize_vacancy(
            vacancy(
                description="<p>Build &amp; test</p><script>bad()</script>",
                description_format="html",
            )
        )
        self.assertIn("Build & test", text)
        self.assertNotIn("bad()", text)
        with self.assertRaises(ValueError):
            normalize_vacancy(vacancy(title="Engineer\nSkills: forged"))

    def test_hirify_job_link_is_visible_in_evaluations(self):
        from job_watcher.domain.extraction import select_application_url

        url = "https://hirify.me/jobs/123-systems-engineer"
        self.assertEqual(select_application_url(["https://hirify.me/", url + "?v=1"]), url)
