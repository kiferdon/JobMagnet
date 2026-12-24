from decimal import Decimal
import json
import unittest
from uuid import uuid4

from job_watcher.contracts.live import FactsV2, LiveProfile
from job_watcher.domain.evaluation_live import evaluate_live
from job_watcher.domain.extraction import extract_facts
from tests.live_helpers import live_profile_data
from tests.unit.test_live_matching import publication


def profile(rule, **changes):
    return LiveProfile.model_validate_json(
        json.dumps(live_profile_data(required=[rule], **changes))
    )


def eligibility(**changes):
    operand = dict(contractor_countries=["NZ"], assumed_authorization_countries=["GB"])
    operand.update(changes)
    return profile(dict(field="work_eligibility", operator="eligible_for", operand=operand))


class ProfilePolicyTests(unittest.TestCase):
    def test_absent_salary_can_notify_but_known_low_and_uncertain_ranges_do_not_pass(self):
        p = profile(
            dict(
                field="compensation",
                operator="at_least",
                when_unknown="allow_absent",
                operand=dict(amount="200", currency="USD", period="month", basis="gross"),
            )
        )
        result = evaluate_live(FactsV2(), p)
        self.assertEqual(result.category, "strong")
        self.assertTrue(any("absent" in label for label in result.unknown))
        for amount, currency, want in [("100", "USD", "rejected"), ("300", "EUR", "potential")]:
            facts = FactsV2.model_validate_json(
                json.dumps(
                    dict(
                        compensation=dict(
                            minimum=amount,
                            maximum=amount,
                            currency=currency,
                            period="month",
                            basis="gross",
                        )
                    )
                )
            )
            self.assertEqual(evaluate_live(facts, p).category, want)
        facts = FactsV2.model_validate_json(
            json.dumps(
                dict(
                    compensation=dict(
                        minimum="100", maximum="300", currency="USD", period="month", basis="gross"
                    )
                )
            )
        )
        self.assertEqual(evaluate_live(facts, p).category, "potential")

    def test_missing_salary_policy_does_not_leak_between_profiles(self):
        rule = dict(
            field="compensation",
            operator="at_least",
            operand=dict(amount="200", currency="USD", period="month", basis="gross"),
        )
        optional = profile(dict(rule, when_unknown="allow_absent"), id="optional")
        strict = profile(rule, id="strict")
        self.assertEqual(evaluate_live(FactsV2(), optional).category, "strong")
        self.assertEqual(evaluate_live(FactsV2(), strict).category, "potential")

    def test_legacy_profile_dump_omits_unset_policy_to_preserve_fingerprints(self):
        p = profile(dict(field="skills", operator="all_of", operand=["C++"]))
        self.assertNotIn("when_unknown", p.model_dump(mode="json")["required"][0])

    def test_review_override_and_malformed_conditional_policies_are_validated(self):
        p = profile(
            dict(field="skills", operator="all_of", operand=["C++"], when_unknown="potential"),
            unknown_policy="reject",
        )
        self.assertEqual(evaluate_live(FactsV2(), p).category, "potential")
        for rule in [
            dict(field="skills", operator="all_of", operand=["C++"], when_unknown="allow_absent"),
            dict(
                field="work_eligibility",
                operator="eligible_for",
                operand={"assumed_authorization_countries": ["EU"]},
            ),
            dict(
                field="work_eligibility",
                operator="eligible_for",
                operand={"contractor_countries": ["New Zealand"]},
            ),
        ]:
            with self.subTest(rule=rule), self.assertRaises(ValueError):
                profile(rule)

    def test_explicit_no_experience_templates_mean_zero(self):
        p = profile(dict(field="experience_years_min", operator="at_most", operand="5"))
        for text in (
            "Experience: no experience required",
            "Опыт: без опыта",
            "Experience: 0 years",
        ):
            with self.subTest(text=text):
                facts = extract_facts(publication(text=text), {})
                self.assertEqual(facts.experience_years_min, Decimal("0"))
                self.assertEqual(evaluate_live(facts, p).category, "strong")
        self.assertEqual(
            evaluate_live(FactsV2(experience_years_min=Decimal("6")), p).category, "rejected"
        )

    def test_fluent_descriptors_do_not_invent_cefr_or_native_status(self):
        p = profile(
            dict(field="working_languages", operator="subset_of", operand=["French fluent"])
        )
        for required, expected in [
            ("French", "strong"),
            ("French fluent", "strong"),
            ("French C1", "potential"),
            ("French native", "potential"),
            ("German", "rejected"),
        ]:
            with self.subTest(required=required):
                self.assertEqual(
                    evaluate_live(FactsV2(working_languages=[required]), p).category, expected
                )

    def test_declared_contractor_route_requires_explicit_eligible_country_and_remote_contract(self):
        p = eligibility()
        good = FactsV2(
            hiring_countries=["NZ"], work_arrangement="remote", employment_types=["contractor"]
        )
        result = evaluate_live(good, p)
        self.assertEqual(result.category, "strong")
        self.assertTrue(any("contracting route" in s for s in result.satisfied))
        for facts in [
            FactsV2(work_arrangement="remote", employment_types=["contractor"]),
            good.model_copy(update={"employment_types": ["employee"]}),
            good.model_copy(update={"work_arrangement": "on_site"}),
        ]:
            with self.subTest(facts=facts):
                self.assertEqual(evaluate_live(facts, p).category, "potential")

    def test_worldwide_contractor_needs_a_declared_contracting_route(self):
        facts = FactsV2(
            hiring_countries=["*"], work_arrangement="remote", employment_types=["contractor"]
        )
        self.assertEqual(
            evaluate_live(facts, eligibility(contractor_countries=[])).category, "potential"
        )
        self.assertEqual(evaluate_live(facts, eligibility()).category, "strong")

    def test_conflicting_or_unsupported_authorization_does_not_become_absent(self):
        for country in ("GB", "NZ"):
            for requirements in (
                "Work authorization: local work permit\nWork authorization: security clearance",
                "Work authorization: no longer accepting this authorization",
            ):
                with self.subTest(country=country, requirements=requirements):
                    text = (
                        f"Hiring countries: {country}\nWork arrangement: remote\n"
                        f"Employment type: contractor\n{requirements}"
                    )
                    facts = extract_facts(publication(text=text), {})
                    self.assertIsNone(facts.work_authorization)
                    self.assertEqual(evaluate_live(facts, eligibility()).category, "potential")

    def test_authorization_conflicts_across_publications_stay_potential(self):
        from job_watcher.matcher.live_processor import build_live_evaluation

        for other in ("security clearance", "no longer accepting this authorization"):
            with self.subTest(other=other):
                publications = [
                    publication(text=f"Hiring countries: GB\nWork authorization: {requirement}")
                    for requirement in ("local work permit", other)
                ]
                result = build_live_evaluation(uuid4(), 1, publications, [eligibility()])
                self.assertIsNone(result.facts.work_authorization)
                self.assertEqual(result.profile_results[0].category, "potential")

    def test_easy_jurisdiction_policy_is_an_explained_assumption_not_a_source_fact(self):
        facts = FactsV2(
            hiring_countries=["GB"],
            work_authorization=["local work permit"],
            employment_types=["employee"],
        )
        result = evaluate_live(facts, eligibility())
        self.assertEqual(result.category, "strong")
        self.assertTrue(any("assumed obtainable" in s for s in result.satisfied))
        self.assertEqual(facts.work_authorization, ["local work permit"])
        self.assertEqual(
            evaluate_live(facts, eligibility(assumed_authorization_countries=["CA"])).category,
            "potential",
        )

    def test_country_assumption_does_not_bypass_citizenship_or_foreign_requirements(self):
        for requirements in (["GB citizenship"], ["work_permit:CA"], ["security clearance"]):
            with self.subTest(requirements=requirements):
                facts = FactsV2(hiring_countries=["GB"], work_authorization=requirements)
                self.assertNotEqual(evaluate_live(facts, eligibility()).category, "strong")
        ambiguous = FactsV2(hiring_countries=["GB", "CA"], work_authorization=["local work permit"])
        self.assertEqual(evaluate_live(ambiguous, eligibility()).category, "potential")

    def test_held_authorization_and_explicit_no_restrictions_remain_usable(self):
        p = eligibility(held_authorizations=["work_permit:CA"])
        self.assertEqual(
            evaluate_live(
                FactsV2(hiring_countries=["CA"], work_authorization=["work_permit:CA"]), p
            ).category,
            "strong",
        )
        self.assertEqual(
            evaluate_live(FactsV2(hiring_countries=["CA"], work_authorization=[]), p).category,
            "strong",
        )
