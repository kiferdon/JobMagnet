from datetime import UTC, datetime
from decimal import Decimal
import json
from types import SimpleNamespace
import unittest
from uuid import uuid4

from pydantic import ValidationError

from job_watcher.config_delivery import MatchThresholds
from job_watcher.contracts.events import EventEnvelope, decode_event, encode_event
from job_watcher.contracts.search_settings import (
    LocationSetting,
    OwnerSearchSettingsChanged,
    ProfileSetting,
    SearchSettings,
    location_narrowing,
)
from job_watcher.domain.routing import best_result, route_results
from job_watcher.telegram_bot.search_settings import apply_callback

ALLOWED = ["AE", "AM", "RS", "RU"]


def result(profile_id, score, version=1):
    return dict(
        profile_id=profile_id,
        profile_name=profile_id.upper(),
        profile_version=version,
        score=score,
        coverage="1.00",
        category="strong",
        eligibility="passed",
        violated=[],
    )


class ProfileWeightRoutingTests(unittest.TestCase):
    results = [result("gamedev", "0.90"), result("ai", "0.80")]
    approved = {"gamedev": 1, "ai": 1}

    def test_weight_scales_the_score_used_to_choose_and_route(self):
        best = best_result(
            self.results,
            self.approved,
            thresholds=MatchThresholds(),
            weights={"gamedev": Decimal("0.5"), "ai": Decimal("1")},
        )
        self.assertEqual(best["profile_id"], "ai")
        self.assertEqual(best["score"], "0.80")
        self.assertNotIn("raw_score", best)
        gamedev_only = route_results(
            [self.results[0]], MatchThresholds(), {"gamedev": 1}, {"gamedev": Decimal("0.5")}
        )
        self.assertEqual(gamedev_only, "rejected")

    def test_weighted_result_keeps_stored_score_for_display(self):
        best = best_result(self.results[:1], weights={"gamedev": Decimal("0.5")})
        self.assertEqual(
            (best["score"], best["raw_score"], best["weight"]), ("0.45", "0.90", "0.5")
        )

    def test_paused_profile_is_ignored_and_does_not_block_routing(self):
        weights = {"ai": Decimal("1")}
        self.assertEqual(
            route_results(self.results, MatchThresholds(), self.approved, weights), "potential"
        )
        self.assertEqual(
            best_result(self.results, self.approved, weights=weights)["profile_id"], "ai"
        )
        self.assertEqual(
            route_results(self.results, MatchThresholds(), self.approved, {}), "rejected"
        )

    def test_zero_weight_rejects_and_no_weights_keep_previous_behavior(self):
        self.assertEqual(
            route_results(self.results, MatchThresholds(), self.approved, {"gamedev": 0, "ai": 0}),
            "rejected",
        )
        self.assertEqual(route_results(self.results, MatchThresholds(), self.approved), "chosen")


class SearchSettingsContractTests(unittest.TestCase):
    def test_weights_are_bounded_two_decimal_values(self):
        self.assertEqual(ProfileSetting(weight="0.5").weight, Decimal("0.5"))
        for bad in ["1.1", "-0.1", "0.333", 0.5, True]:
            with self.assertRaises(ValidationError):
                ProfileSetting(weight=bad)

    def test_defaults_keep_every_profile_active_at_full_weight(self):
        settings = SearchSettings.model_validate({"profiles": {"hft": {"active": False}}})
        self.assertEqual(settings.weights(["one", "hft"]), {"one": Decimal("1")})

    def test_event_round_trip(self):
        change = OwnerSearchSettingsChanged(
            owner_id="123",
            revision=2,
            settings=SearchSettings.model_validate(
                {
                    "profiles": {"profile-ai": {"weight": "0.7"}},
                    "location": {"remote_only": True},
                }
            ),
            occurred_at=datetime.now(UTC),
        )
        envelope = EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=datetime.now(UTC),
            correlation_id=uuid4(),
            payload=change,
        )
        decoded = decode_event(encode_event(envelope), "owner.search-settings.changed")
        self.assertEqual(decoded.payload, change)


class LocationNarrowingTests(unittest.TestCase):
    def test_default_location_adds_nothing(self):
        self.assertIsNone(location_narrowing(LocationSetting(), ALLOWED))
        self.assertIsNone(location_narrowing(LocationSetting(onsite_countries=ALLOWED), ALLOWED))

    def test_remote_only(self):
        self.assertEqual(
            location_narrowing(LocationSetting(remote_only=True), ALLOWED), {"remote_only": True}
        )

    def test_country_subset_and_relocation(self):
        self.assertEqual(
            location_narrowing(
                LocationSetting(onsite_countries=["RU", "AM", "XX"], employer_relocation=False),
                ALLOWED,
            ),
            {"onsite_countries": ["AM", "RU"], "employer_relocation": False},
        )


class BotSettingsCallbackTests(unittest.TestCase):
    config = SimpleNamespace(
        role="telegram_bot",
        approved_profiles={"profile-ai": 1, "profile-gamedev": 4},
        location_countries=ALLOWED,
    )

    def test_toggle_and_weight_buttons(self):
        settings, panel = apply_callback(SearchSettings(), "s:pt:profile-gamedev", self.config)
        self.assertEqual(panel, "profiles")
        self.assertFalse(settings.profile("profile-gamedev").active)
        settings, _ = apply_callback(settings, "s:pw:profile-ai:-", self.config)
        self.assertEqual(settings.profile("profile-ai").weight, Decimal("0.9"))
        unchanged, _ = apply_callback(SearchSettings(), "s:pw:profile-ai:+", self.config)
        self.assertIsNone(unchanged)
        low = SearchSettings.model_validate({"profiles": {"profile-ai": {"weight": "0"}}})
        self.assertIsNone(apply_callback(low, "s:pw:profile-ai:-", self.config)[0])

    def test_unknown_profile_or_malformed_data_changes_nothing(self):
        self.assertEqual(
            apply_callback(SearchSettings(), "s:pt:profile-hft", self.config), (None, "profiles")
        )
        self.assertEqual(apply_callback(SearchSettings(), "s:noop", self.config), (None, None))
        self.assertEqual(
            apply_callback(SearchSettings(), "s:lc:US", self.config), (None, "location")
        )

    def test_location_mode_countries_and_relocation(self):
        settings, panel = apply_callback(SearchSettings(), "s:lm:r", self.config)
        self.assertEqual(panel, "location")
        self.assertTrue(settings.location.remote_only)
        settings, _ = apply_callback(SearchSettings(), "s:lc:RS", self.config)
        self.assertEqual(settings.location.onsite_countries, ["AE", "AM", "RU"])
        settings, _ = apply_callback(settings, "s:lc:RS", self.config)
        self.assertIsNone(settings.location.onsite_countries)
        settings, _ = apply_callback(settings, "s:lr", self.config)
        self.assertFalse(settings.location.employer_relocation)
        self.assertEqual(
            json.loads(settings.model_dump_json())["location"]["employer_relocation"], False
        )


if __name__ == "__main__":
    unittest.main()


class MatcherSettingsReconcileTests(unittest.TestCase):
    def test_a_stored_change_requeues_work_without_rescoring(self):
        from job_watcher.matcher.search_settings import store_search_settings

        class Connection:
            def __init__(self, stored):
                self.stored, self.sql = stored, []

            def execute(self, sql, params=None):
                self.sql.append((sql, params))
                row = ("owner",) if self.stored else None
                return SimpleNamespace(fetchone=lambda: row)

        change = OwnerSearchSettingsChanged(
            owner_id="owner",
            revision=2,
            settings=SearchSettings(),
            occurred_at=datetime(2026, 11, 29, tzinfo=UTC),
        )
        for stored in [True, False]:
            conn = Connection(stored)
            self.assertEqual(store_search_settings(conn, change, "owner"), stored)
            recheck = [p for sql, p in conn.sql if "owner_preference_recheck" in sql]
            with self.subTest(stored=stored):
                # refresh_policy=False keeps existing assessments.
                self.assertEqual(recheck, [(False, False)] if stored else [])


class MatcherLocationRuleTests(unittest.TestCase):
    def test_location_rule_scopes_only_profiles_with_work_options(self):
        from job_watcher.contracts.live import LiveProfile
        from job_watcher.matcher.search_settings import LOCATION_RULE_ID, location_rules

        work = dict(
            field="work_options",
            operator="any_of",
            operand=dict(allowed_countries=ALLOWED),
            weight="0",
        )
        role = dict(field="role", operator="one_of", operand=["Engineer"])
        profiles = [
            LiveProfile.model_validate(
                dict(id="with-work", name="A", version=1, required=[role, work], reviewed=True)
            ),
            LiveProfile.model_validate(
                dict(id="plain", name="B", version=1, required=[role], reviewed=True)
            ),
        ]

        class Connection:
            def __init__(self, row):
                self.row = row

            def execute(self, sql, params=None):
                return SimpleNamespace(fetchone=lambda: self.row)

        self.assertEqual(location_rules(Connection(None), profiles), [])
        rules = location_rules(Connection((5, {"location": {"remote_only": True}})), profiles)
        self.assertEqual(len(rules), 1)
        self.assertEqual(
            (rules[0]["rule_id"], rules[0]["revision"], rules[0]["mode"], rules[0]["profile_ids"]),
            (LOCATION_RULE_ID, 5, "work_options", ["with-work"]),
        )
        self.assertEqual(rules[0]["work_options"], {"remote_only": True})
