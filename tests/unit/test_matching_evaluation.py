import json
from pathlib import Path
import subprocess
import sys
from unittest import TestCase

from scripts.evaluate_matching import compare, decide, Snapshot, Labels, render_html


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "matching_evaluation"


class MatchingEvaluationTests(TestCase):
    def test_comparison_keeps_owner_verdicts_separate_from_routing(self):
        assessments = [
            ("lost", "0.61", False, None),
            ("recovered", "0.39", False, "post_fallback"),
            ("suppressed", "0.57", False, None),
            ("blocked", "0.90", True, None),
            ("unlabeled", "0.56", False, None),
        ]
        snapshot = Snapshot.model_validate_json(
            json.dumps(
                {
                    "schema_version": 1,
                    "thresholds": {"soft": "0.55", "hard": "0.82", "partial": "0.40"},
                    "include_hard_matches": True,
                    "profiles": {"backend": 1},
                    "weights": {"backend": "1"},
                    "cases": [
                        {
                            "id": f"{key}:1",
                            "title": key,
                            "results": [
                                {
                                    "profile_id": "backend",
                                    "profile_version": 1,
                                    "score": score,
                                    "violated": blocked,
                                    "content_quality": quality,
                                }
                            ],
                        }
                        for key, score, blocked, quality in assessments
                    ],
                }
            )
        )
        labels = Labels(
            schema_version=1,
            verdicts={
                "lost:1": "apply",
                "recovered:1": "review",
                "suppressed:1": "skip",
                "blocked:1": "skip",
            },
        )
        result = compare(snapshot, labels, soft="0.65", partial="0.35")

        self.assertEqual(["lost:1"], [row["id"] for row in result["lost_apply"]])
        self.assertEqual(["recovered:1"], [row["id"] for row in result["gained_review"]])
        self.assertEqual(["suppressed:1"], [row["id"] for row in result["suppressed_skip"]])
        self.assertEqual(4, result["labeled"])
        self.assertEqual(1, result["unlabeled"])
        self.assertEqual({"apply": 1, "review": 0, "skip": 1}, result["baseline_visible"])
        self.assertEqual({"apply": 0, "review": 1, "skip": 0}, result["candidate_visible"])

        with self.assertRaisesRegex(ValueError, "snapshot"):
            compare(snapshot, Labels(schema_version=1, verdicts={"lost:2": "apply"}))

        result["lost_apply"][0].update(title="<script>unsafe</script>", url="javascript:alert(1)")
        page = render_html(result)
        self.assertIn("&lt;script&gt;unsafe&lt;/script&gt;", page)
        self.assertNotIn("<script>", page)
        self.assertNotIn("javascript:", page)

    def test_policy_change_at_equal_thresholds_uses_independent_decisions(self):
        from tests.fixtures.matching_evaluation.policy import require_known_eligibility

        snapshot = Snapshot.model_validate_json((FIXTURES / "snapshot.json").read_bytes())
        labels = Labels.model_validate_json((FIXTURES / "labels.json").read_bytes())
        baseline = decide(snapshot, "production")
        candidate = decide(snapshot, "require-known", policy=require_known_eligibility)
        report = compare(snapshot, labels, baseline_run=baseline, candidate_run=candidate)

        self.assertEqual(report["baseline_thresholds"], report["candidate_thresholds"])
        self.assertEqual({"apply": 2, "review": 0, "skip": 1}, report["baseline_visible"])
        self.assertEqual({"apply": 1, "review": 0, "skip": 1}, report["candidate_visible"])
        self.assertEqual(["api-engineer:1"], [row["id"] for row in report["lost_apply"]])
        self.assertEqual(report["lost_apply"][0]["after"]["reason"], "eligibility_not_confirmed")

        incomplete = candidate.model_copy(update={"decisions": {}})
        with self.assertRaisesRegex(ValueError, "every case"):
            compare(snapshot, labels, candidate_run=incomplete)
        different = snapshot.model_copy(update={"include_hard_matches": False})
        with self.assertRaisesRegex(ValueError, "different snapshot"):
            compare(different, labels, candidate_run=candidate)

    def test_cli_loads_a_policy_that_returns_the_shared_decision_model(self):
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.evaluate_matching",
                "decide",
                str(FIXTURES / "snapshot.json"),
                "--name",
                "require-known",
                "--policy",
                "tests.fixtures.matching_evaluation.policy:require_known_eligibility",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            json.loads(run.stdout)["decisions"]["api-engineer:1"]["reason"],
            "eligibility_not_confirmed",
        )
