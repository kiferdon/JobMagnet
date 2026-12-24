import unittest
from types import SimpleNamespace
from decimal import Decimal
from job_watcher.domain.routing import route_results


class ContentRoutingTests(unittest.TestCase):
    def test_known_required_violation_wins_over_high_technical_fit(self):
        value = dict(
            profile_id="cpp",
            profile_version=1,
            score="0.98",
            score_state="scored",
            category="rejected",
            eligibility="passed",
            violated=["required: compensation at_least"],
        )
        limits = SimpleNamespace(
            soft=Decimal("0.55"), hard=Decimal("0.82"), partial=Decimal("0.40")
        )
        self.assertEqual(route_results([value], limits), "rejected")

    def test_partial_content_does_not_override_known_hard_ineligibility(self):
        value = dict(
            profile_id="cpp",
            profile_version=1,
            score="0.90",
            score_state="scored",
            category="rejected",
            eligibility="failed",
            content_quality="post_fallback",
        )
        limits = SimpleNamespace(
            soft=Decimal("0.55"), hard=Decimal("0.82"), partial=Decimal("0.40")
        )
        self.assertEqual(route_results([value], limits), "rejected")

    def test_incomplete_content_below_soft_but_above_partial_floor_is_potential(self):
        value = dict(
            profile_id="cpp",
            profile_version=1,
            score="0.45",
            score_state="scored",
            category="potential",
            eligibility="unknown",
            content_quality="post_fallback",
        )
        limits = SimpleNamespace(
            soft=Decimal("0.55"), hard=Decimal("0.82"), partial=Decimal("0.40")
        )
        self.assertEqual(route_results([value], limits), "potential")
        value.pop("content_quality")
        self.assertEqual(route_results([value], limits), "rejected")

    def test_incomplete_content_below_partial_floor_is_rejected(self):
        limits = SimpleNamespace(
            soft=Decimal("0.55"), hard=Decimal("0.82"), partial=Decimal("0.40")
        )
        for score, route in (("0.39", "rejected"), ("0.40", "potential"), ("0.95", "potential")):
            value = dict(
                profile_id="cpp",
                profile_version=1,
                score=score,
                score_state="scored",
                category="potential",
                eligibility="unknown",
                content_quality="post_fallback",
            )
            with self.subTest(score=score):
                self.assertEqual(route_results([value], limits), route)
