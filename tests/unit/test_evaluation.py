import unittest

from job_watcher.domain.evaluation import evaluate, evaluate_profiles
from tests.helpers import make_profile, make_publication


class EvaluationTests(unittest.TestCase):
    def test_required_facts_produce_explained_strong_match(self):
        result = evaluate(make_publication().facts, make_profile())
        self.assertEqual(result.category, "strong")
        self.assertEqual(result.unknown, [])
        self.assertEqual(len(result.satisfied), 2)

    def test_incompatible_profiles_are_evaluated_independently(self):
        python_profile = make_profile(
            id="python",
            name="Python",
            required=[
                {"field": "skills", "operator": "all_of", "operand": ["Python"]},
            ],
        )
        results = evaluate_profiles(make_publication().facts, [make_profile(), python_profile])
        self.assertEqual([result.category for result in results], ["strong", "rejected"])
        self.assertEqual(results[1].profile_id, "python")

    def test_unknown_and_empty_skill_sets_have_different_outcomes(self):
        for skills, category in [
            (None, "potential"),
            ([], "rejected"),
            ([" c++ "], "strong"),
            (["C"], "rejected"),
        ]:
            with self.subTest(skills=skills):
                facts = make_publication().facts.model_copy(update={"skills": skills})
                self.assertEqual(evaluate(facts, make_profile()).category, category)

    def test_unknown_policy_can_reject_but_preference_cannot_rescue_failure(self):
        facts = make_publication().facts.model_copy(update={"skills": None})
        self.assertEqual(
            evaluate(facts, make_profile(unknown_policy="reject")).category, "rejected"
        )
        profile = make_profile(
            preferences=[{"field": "work_arrangement", "operator": "equals", "operand": "remote"}]
        )
        facts = facts.model_copy(update={"skills": ["Python"]})
        self.assertEqual(evaluate(facts, profile).category, "rejected")

    def test_true_and_unknown_stop_factors_block_strong_matches(self):
        profile = make_profile(
            stop_factors=[
                {"field": "hiring_countries", "operator": "intersects", "operand": ["GB"]}
            ]
        )
        self.assertEqual(evaluate(make_publication().facts, profile).category, "rejected")
        facts = make_publication().facts.model_copy(update={"hiring_countries": None})
        self.assertEqual(evaluate(facts, profile).category, "potential")

    def test_incompatible_compensation_basis_is_unknown(self):
        profile = make_profile(
            required=[
                {
                    "field": "compensation",
                    "operator": "at_least",
                    "operand": {
                        "amount": "100000",
                        "currency": "USD",
                        "period": "year",
                        "basis": "net",
                    },
                }
            ]
        )
        for compensation, category in [
            (
                {"amount": "10000", "currency": "EUR", "period": "month", "basis": "gross"},
                "potential",
            ),
            ({"amount": "90000", "currency": "USD", "period": "year", "basis": "net"}, "rejected"),
            ({"amount": "100000", "currency": "USD", "period": "year", "basis": "net"}, "strong"),
        ]:
            with self.subTest(compensation=compensation):
                facts = make_publication(facts={"compensation": compensation}).facts
                self.assertEqual(evaluate(facts, profile).category, category)

    def test_disabled_profiles_produce_no_result(self):
        self.assertEqual(
            evaluate_profiles(make_publication().facts, [make_profile(enabled=False)]), []
        )
