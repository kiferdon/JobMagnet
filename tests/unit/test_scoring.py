from decimal import Decimal
import json
import unittest

from job_watcher.contracts.live import FactsV2, LiveProfile
from tests.live_helpers import live_profile_data, make_live_evaluation


def profile(rules=None, **changes):
    rules = rules or [
        dict(field="role", operator="one_of", operand=["Engineer"]),
        dict(field="seniority", operator="one_of", operand=["senior"]),
        dict(field="skills", operator="all_of", operand=["C++", "SQL"]),
        dict(field="work_arrangement", operator="one_of", operand=["remote"]),
        dict(field="hiring_countries", operator="intersects", operand=["NZ"]),
        dict(field="experience_years_min", operator="at_most", operand="8"),
        dict(field="working_languages", operator="subset_of", operand=["French fluent"]),
        dict(field="employment_types", operator="intersects", operand=["contractor"]),
    ]
    return LiveProfile.model_validate_json(json.dumps(live_profile_data(required=rules, **changes)))


def full_facts():
    return FactsV2(
        role="Engineer",
        seniority="senior",
        skills=["C++", "SQL"],
        work_arrangement="remote",
        hiring_countries=["NZ"],
        experience_years_min=Decimal("3"),
        working_languages=["French"],
        employment_types=["contractor"],
    )


class ScoringTests(unittest.TestCase):
    def evaluate(self, facts, p=None):
        from job_watcher.domain.scoring import evaluate_scored

        return evaluate_scored(facts, p or profile())

    def test_full_fit_and_known_blocker_have_independent_score_and_category(self):
        result = self.evaluate(full_facts())
        self.assertEqual(
            (result.score, result.coverage, result.category),
            (Decimal("1.00"), Decimal("1.00"), "strong"),
        )
        blocked = self.evaluate(full_facts().model_copy(update={"hiring_countries": ["CA"]}))
        self.assertEqual(
            (blocked.score, blocked.coverage, blocked.category),
            (Decimal("0.88"), Decimal("1.00"), "rejected"),
        )
        self.assertTrue(blocked.violated)

    def test_unknowns_have_explicit_coverage_and_no_invented_half_credit(self):
        facts = FactsV2(
            role="Engineer",
            skills=["C++", "SQL"],
            work_arrangement="remote",
            hiring_countries=["NZ"],
        )
        result = self.evaluate(facts)
        self.assertEqual((result.score, result.coverage), (Decimal("0.50"), Decimal("0.50")))
        empty = self.evaluate(FactsV2())
        self.assertEqual(
            (empty.score, empty.coverage, empty.score_state),
            (Decimal("0.00"), Decimal("0.00"), "insufficient"),
        )

    def test_allowed_absent_salary_is_exempt_from_denominator(self):
        p = profile()
        data = p.model_dump(mode="json")
        data["required"].append(
            dict(
                field="compensation",
                operator="at_least",
                when_unknown="allow_absent",
                operand=dict(amount="200", currency="USD", period="month", basis="gross"),
            )
        )
        result = self.evaluate(full_facts(), LiveProfile.model_validate_json(json.dumps(data)))
        self.assertEqual((result.score, result.coverage), (Decimal("1.00"), Decimal("1.00")))
        self.assertEqual(result.breakdown[-1].outcome, "exempt")

    def test_partial_skills_and_weights_are_independent_per_profile(self):
        rules = [
            dict(field="skills", operator="all_of", operand=["C++", "SQL"]),
            dict(field="role", operator="one_of", operand=["Engineer"]),
        ]
        facts = FactsV2(skills=["C++"], role="Other")
        result = self.evaluate(facts, profile(rules))
        self.assertEqual(
            (result.score, result.coverage, result.category),
            (Decimal("0.25"), Decimal("1.00"), "rejected"),
        )
        rules[0]["weight"] = "3"
        weighted = self.evaluate(facts, profile(rules))
        self.assertEqual(weighted.score, Decimal("0.38"))
        self.assertEqual(result.score, Decimal("0.25"))

    def test_weights_validate_and_legacy_dump_is_unchanged(self):
        self.assertNotIn("weight", profile().model_dump(mode="json")["required"][0])
        for weight in ("-1", "NaN", "Infinity", 1.2, "0"):
            with self.subTest(weight=weight), self.assertRaises(ValueError):
                profile(
                    [dict(field="role", operator="one_of", operand=["Engineer"], weight=weight)]
                )

    def test_v3_roundtrip_keeps_v2_decoding_and_wire_limits(self):
        from job_watcher.contracts.scored import EvaluationV3
        from job_watcher.contracts.events import EventEnvelopeV3, decode_event, encode_event

        base = make_live_evaluation()
        data = base.model_dump(mode="json")
        data["profile_results"] = [self.evaluate(full_facts()).model_dump(mode="json")]
        evaluation = EvaluationV3.model_validate_json(json.dumps(data))
        from uuid import uuid4

        event = EventEnvelopeV3(
            event_id=uuid4(),
            schema_version=3,
            occurred_at=base.evaluated_at,
            correlation_id=uuid4(),
            payload=evaluation,
        )
        decoded = decode_event(encode_event(event), "vacancy.evaluated")
        self.assertEqual(decoded.payload.profile_results[0].score, Decimal("1.00"))
        self.assertEqual(decoded.schema_version, 3)
        huge = event.model_copy(
            update={
                "payload": evaluation.model_copy(
                    update={
                        "profile_results": [
                            evaluation.profile_results[0].model_copy(
                                update={"profile_name": "x" * 1100000}
                            )
                        ]
                    }
                )
            }
        )
        with self.assertRaises(ValueError):
            encode_event(huge)

    def test_zero_runtime_applicable_weight_is_insufficient(self):
        p = profile(
            [
                dict(
                    field="compensation",
                    operator="at_least",
                    when_unknown="allow_absent",
                    operand=dict(amount="200", currency="USD", period="month", basis="gross"),
                )
            ]
        )
        result = self.evaluate(FactsV2(), p)
        self.assertEqual(
            (result.score, result.coverage, result.score_state),
            (Decimal("0.00"), Decimal("0.00"), "insufficient"),
        )
