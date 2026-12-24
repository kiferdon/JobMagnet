from decimal import Decimal
import json
import unittest

from job_watcher.contracts.live import FactsV2, LiveProfile, PublicationV2
from tests.live_helpers import live_profile_data, live_publication_data


def publication(**changes):
    return PublicationV2.model_validate_json(json.dumps(live_publication_data(**changes)))


class LiveMatchingTests(unittest.TestCase):
    def test_listing_and_category_links_do_not_merge_distinct_publications(self):
        from job_watcher.domain.extraction import select_application_url
        from job_watcher.domain.identity import canonical_key

        for path in ("/careers/search", "/jobs/engineering", "/careers/open-positions"):
            url = "https://example.test" + path
            with self.subTest(path=path):
                self.assertIsNone(select_application_url([url]))
                first = publication(application_url=None, candidate_urls=[url])
                second = publication(application_url=None, candidate_urls=[url], external_id="102")
                self.assertNotEqual(canonical_key(first), canonical_key(second))

    def test_numeric_requirements_need_unambiguous_supported_units(self):
        from job_watcher.domain.extraction import extract_facts

        for text, field in [
            ("Experience: 6 months", "experience_years_min"),
            ("Experience: 3 years Python and 5 years total", "experience_years_min"),
            ("Experience: 3-5 years", "experience_years_min"),
            ("Required overlap hours: 1 day per week", "required_overlap_hours"),
            (
                "Required overlap hours: 2 hours morning and 3 hours evening",
                "required_overlap_hours",
            ),
        ]:
            with self.subTest(text=text):
                self.assertIsNone(getattr(extract_facts(publication(text=text), {}), field))
        facts = extract_facts(
            publication(text="Experience: 3 years\nRequired overlap hours: 4 hours"), {}
        )
        self.assertEqual(facts.experience_years_min, Decimal("3"))
        self.assertEqual(facts.required_overlap_hours, Decimal("4"))

    def test_russian_gross_basis_does_not_change_salary_bounds(self):
        from job_watcher.domain.extraction import extract_facts

        for value, minimum, maximum in [
            ("300000 RUB/month до налогов", Decimal("300000"), Decimal("300000")),
            ("от 300000 RUB/month до налогов", Decimal("300000"), None),
            ("до 300000 RUB/month до налогов", None, Decimal("300000")),
        ]:
            with self.subTest(value=value):
                salary = extract_facts(publication(text="Salary: " + value), {}).compensation
                self.assertEqual(
                    (salary.minimum, salary.maximum, salary.basis), (minimum, maximum, "gross")
                )

    def test_explicit_template_values_have_traceable_evidence(self):
        from job_watcher.domain.extraction import extract_facts

        pub = publication()
        facts = extract_facts(pub, {})
        self.assertEqual(facts.role, "C++ engineer")
        self.assertEqual(facts.skills, ["C++"])
        self.assertEqual(facts.work_arrangement, "remote")
        span = facts.evidence["role"][0]
        self.assertEqual(pub.text[span.start : span.end], "C++ engineer")
        self.assertEqual(span.external_id, "101")

    def test_incidental_technology_remote_and_posting_language_are_not_requirements(self):
        from job_watcher.domain.extraction import extract_facts

        facts = extract_facts(
            publication(text="Python support\nWe once used C++.\nOur remote team speaks English."),
            {},
        )
        self.assertIsNone(facts.skills)
        self.assertIsNone(facts.hiring_countries)
        self.assertIsNone(facts.working_languages)
        self.assertIsNone(facts.work_arrangement)

    def test_negated_and_conflicting_values_stay_unknown(self):
        from job_watcher.domain.extraction import extract_facts

        facts = extract_facts(
            publication(
                text="Skills: C++ not required\nWork arrangement: remote\nWork arrangement: on-site"
            ),
            {},
        )
        self.assertIsNone(facts.skills)
        self.assertIsNone(facts.work_arrangement)

    def test_salary_range_and_incompatible_units_do_not_become_matches(self):
        from job_watcher.domain.evaluation_live import evaluate_live

        profile = LiveProfile.model_validate_json(
            json.dumps(
                live_profile_data(
                    required=[
                        {
                            "field": "compensation",
                            "operator": "at_least",
                            "operand": {
                                "amount": "150",
                                "currency": "USD",
                                "period": "month",
                                "basis": "gross",
                            },
                        }
                    ]
                )
            )
        )
        for salary, want in [
            (
                {
                    "minimum": "100",
                    "maximum": "200",
                    "currency": "USD",
                    "period": "month",
                    "basis": "gross",
                },
                "potential",
            ),
            ({"minimum": "160", "currency": "USD", "period": "month", "basis": "gross"}, "strong"),
            (
                {"maximum": "149", "currency": "USD", "period": "month", "basis": "gross"},
                "rejected",
            ),
            ({"minimum": "160", "currency": "USD", "period": "month"}, "potential"),
            (
                {"minimum": "160", "currency": "EUR", "period": "month", "basis": "gross"},
                "potential",
            ),
        ]:
            with self.subTest(salary=salary):
                facts = FactsV2.model_validate_json(json.dumps({"compensation": salary}))
                self.assertEqual(evaluate_live(facts, profile).category, want)

    def test_criteria_do_not_mix_profiles_and_unknown_policy_is_explicit(self):
        from job_watcher.domain.evaluation_live import evaluate_live

        facts = FactsV2(skills=["C++"])
        a = LiveProfile.model_validate(live_profile_data())
        b = LiveProfile.model_validate(
            live_profile_data(
                id="python",
                required=[{"field": "skills", "operator": "all_of", "operand": ["Python"]}],
            )
        )
        self.assertEqual([evaluate_live(facts, p).category for p in (a, b)], ["strong", "rejected"])
        self.assertEqual(evaluate_live(FactsV2(), a).category, "potential")
        self.assertEqual(
            evaluate_live(FactsV2(), a.model_copy(update={"unknown_policy": "reject"})).category,
            "rejected",
        )

    def test_candidate_language_level_and_experience_are_compared_in_right_direction(self):
        from job_watcher.domain.evaluation_live import evaluate_live

        p = LiveProfile.model_validate_json(
            json.dumps(
                live_profile_data(
                    required=[
                        {
                            "field": "working_languages",
                            "operator": "subset_of",
                            "operand": ["English C1"],
                        },
                        {"field": "experience_years_min", "operator": "at_most", "operand": "5"},
                    ]
                )
            )
        )
        self.assertEqual(
            evaluate_live(
                FactsV2(working_languages=["English B2"], experience_years_min=Decimal("3")), p
            ).category,
            "strong",
        )
        self.assertEqual(
            evaluate_live(
                FactsV2(working_languages=["English C2"], experience_years_min=Decimal("3")), p
            ).category,
            "rejected",
        )
        self.assertEqual(
            evaluate_live(
                FactsV2(working_languages=["English B2"], experience_years_min=Decimal("6")), p
            ).category,
            "rejected",
        )

    def test_ambiguous_application_links_and_generic_urls_never_merge_jobs(self):
        from job_watcher.domain.extraction import select_application_url
        from job_watcher.domain.identity import canonical_key

        one = "https://careers.example.test/jobs/42"
        two = "https://careers.example.test/jobs/43"
        self.assertEqual(select_application_url([one]), one)
        self.assertIsNone(select_application_url([one, two]))
        self.assertIsNone(select_application_url(["https://careers.example.test/"]))
        a = publication(application_url=None)
        b = publication(application_url=None, external_id="102")
        self.assertNotEqual(canonical_key(a), canonical_key(b))
        self.assertEqual(
            canonical_key(publication()), canonical_key(publication(external_id="102"))
        )

    def test_template_salary_does_not_invent_tax_basis(self):
        from job_watcher.domain.extraction import extract_facts

        facts = extract_facts(publication(text="Salary: 100-200 USD/month"), {})
        self.assertEqual(facts.compensation.minimum, Decimal("100"))
        self.assertEqual(facts.compensation.maximum, Decimal("200"))
        self.assertIsNone(facts.compensation.basis)

    def test_multiple_currencies_periods_and_tax_bases_are_not_guessed(self):
        from job_watcher.domain.extraction import extract_facts

        for value in [
            "100 USD or 200 EUR/month gross",
            "100 USD/month or /year gross",
            "13th month bonus plus 100 USD/month gross",
        ]:
            with self.subTest(value=value):
                self.assertIsNone(
                    extract_facts(publication(text="Salary: " + value), {}).compensation
                )
        salary = extract_facts(
            publication(text="Salary: 100 USD/month gross or net"), {}
        ).compensation
        self.assertIsNone(salary.basis)

    def test_thousands_and_shorthand_are_not_misread_as_tiny_salaries(self):
        from job_watcher.domain.extraction import extract_facts

        for value in ["100,000 USD/month gross", "100 000 USD/month gross", "100k USD/month gross"]:
            with self.subTest(value=value):
                self.assertEqual(
                    extract_facts(publication(text="Salary: " + value), {}).compensation.minimum,
                    Decimal("100000"),
                )
