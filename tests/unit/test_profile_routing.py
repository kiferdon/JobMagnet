from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from job_watcher.config import load_config
from tests.live_helpers import live_config_data, live_profile_data


class ProfileFilesTests(unittest.TestCase):
    def test_numeric_thresholds_enable_scores_without_an_extra_hidden_flag(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "live.json"
            path.write_text(
                json.dumps(live_config_data(match_thresholds={"soft": "0.55", "hard": "0.82"}))
            )
            config = load_config(path, {})
            self.assertTrue(config.scored_monitoring)
            from job_watcher.contracts.live import PublicationV2
            from job_watcher.matcher.live_processor import build_live_evaluation
            from tests.live_helpers import live_publication_data
            from uuid import uuid4

            pub = PublicationV2.model_validate_json(json.dumps(live_publication_data()))
            evaluation = build_live_evaluation(
                uuid4(), 1, [pub], config.profiles, scored=config.scored_monitoring
            )
            self.assertEqual(evaluation.profile_results[0].score, Decimal("1.00"))

    def test_only_selected_files_are_loaded_relative_to_configuration(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            directory = root / "job_profiles"
            directory.mkdir()
            for ident in ("systems", "backend"):
                (directory / f"{ident}.json").write_text(json.dumps(live_profile_data(id=ident)))
            (directory / "unused.json").write_text("broken unselected draft")
            data = live_config_data()
            del data["profiles"]
            data.update(profile_directory="job_profiles", active_profiles=["backend", "systems"])
            path = root / "live.json"
            path.write_text(json.dumps(data))
            config = load_config(path, {})
            self.assertEqual([p.id for p in config.profiles], ["backend", "systems"])
            from scripts.prepare_live_runtime import scoped_configurations

            scoped = scoped_configurations(config)
            self.assertEqual(len(scoped["matcher"]["profiles"]), 2)
            self.assertEqual(scoped["telegram_bot"]["profiles"], [])
            self.assertEqual(
                scoped["telegram_bot"]["approved_profiles"], {"backend": 1, "systems": 1}
            )
            self.assertIsNone(scoped["matcher"].get("profile_directory"))

    def test_invalid_selection_never_loads_an_accidental_profile(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            (root / "good.json").write_text(json.dumps(live_profile_data(id="other")))
            for selection in (["missing"], ["good", "good"], ["../good"], ["good"], []):
                with self.subTest(selection=selection):
                    path = root / "live.json"
                    data = live_config_data(profile_directory=".", active_profiles=selection)
                    del data["profiles"]
                    path.write_text(json.dumps(data))
                    with self.assertRaises(ValueError):
                        load_config(path, {})

    def test_inline_profiles_and_file_selection_cannot_be_mixed(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "live.json"
            path.write_text(
                json.dumps(live_config_data(profile_directory=".", active_profiles=["x"]))
            )
            with self.assertRaises(ValueError):
                load_config(path, {})


class ScoreRoutingTests(unittest.TestCase):
    def test_score_boundaries_override_evidence_category(self):
        from job_watcher.config_delivery import MatchThresholds
        from job_watcher.domain.routing import route_results

        thresholds = MatchThresholds(soft=Decimal("0.60"), hard=Decimal("0.80"))
        for score, want in [
            ("0.59", "rejected"),
            ("0.60", "potential"),
            ("0.80", "potential"),
            ("0.81", "chosen"),
        ]:
            with self.subTest(score=score):
                result = dict(
                    profile_id="a",
                    profile_version=1,
                    category="potential",
                    score=score,
                    score_state="scored",
                )
                self.assertEqual(route_results([result], thresholds, {"a": 1}), want)

    def test_highest_current_profile_wins_and_ties_are_stable(self):
        from job_watcher.config_delivery import MatchThresholds
        from job_watcher.domain.routing import best_result, route_results

        results = [
            dict(profile_id="b", profile_version=1, score="0.95"),
            dict(profile_id="a", profile_version=1, score="0.95"),
        ]
        self.assertEqual(best_result(results)["profile_id"], "a")
        self.assertEqual(route_results(results, MatchThresholds(), {"a": 1, "b": 1}), "chosen")
        # An assessment by an older version of an active profile stays routable.
        self.assertEqual(route_results(results, MatchThresholds(), {"a": 2, "b": 1}), "chosen")
        self.assertEqual(best_result(results, {"a": 2})["profile_id"], "a")
        # Only a vacancy no active profile has assessed is pending.
        self.assertEqual(route_results(results, MatchThresholds(), {"c": 1}), "pending")
        self.assertEqual(route_results([], MatchThresholds(), {"a": 1}), "pending")

    def test_thresholds_validate_order_range_and_nonfinite_values(self):
        from job_watcher.config_delivery import MatchThresholds

        for soft, hard in [("0.9", "0.8"), ("-0.1", "0.8"), ("0.6", "1.1"), ("NaN", "0.8")]:
            with self.subTest(soft=soft, hard=hard), self.assertRaises(ValueError):
                MatchThresholds(soft=soft, hard=hard)

    def test_partial_content_floor_defaults_below_soft_and_never_exceeds_it(self):
        from job_watcher.config_delivery import MatchThresholds

        self.assertEqual(MatchThresholds().partial, Decimal("0.40"))
        self.assertEqual(MatchThresholds(soft=Decimal("0.30")).partial, Decimal("0.30"))
        self.assertEqual(
            MatchThresholds.model_validate_json('{"partial": "0.35"}').partial, Decimal("0.35")
        )
        with self.assertRaises(ValueError):
            MatchThresholds(soft=Decimal("0.50"), partial=Decimal("0.60"))


if __name__ == "__main__":
    unittest.main()
