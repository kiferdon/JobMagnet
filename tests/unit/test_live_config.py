import json
from pathlib import Path
import tempfile
import unittest

from job_watcher.config import load_config, service_settings
from tests.live_helpers import live_config_data, live_profile_data


class LiveConfigTests(unittest.TestCase):
    def test_delivery_lease_covers_identity_and_send_timeouts_plus_persistence(self):
        for lease in (16, 25):
            with self.subTest(lease=lease), self.assertRaises(ValueError):
                self.load(
                    live_config_data(
                        delivery_limits={"request_timeout_seconds": 10, "lease_seconds": lease}
                    )
                )
        self.load(
            live_config_data(delivery_limits={"request_timeout_seconds": 10, "lease_seconds": 26})
        )

    def load(self, data):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(data))
            return load_config(path, {})

    def test_explicit_live_mode_loads_without_changing_synthetic_default(self):
        config = self.load(live_config_data())
        self.assertEqual(config.mode, "live")
        self.assertEqual(config.owner_id, "123456")
        self.assertFalse(config.notifications_enabled)
        from tests.helpers import config_data

        self.assertEqual(self.load(config_data()).owner_id, "synthetic-owner")

    def test_activation_rejects_missing_owner_policy_review_and_unsupported_criteria(self):
        for changes in [
            {"owner_user_id": None},
            {"destination_chat_id": 999},
            {"quiet_hours": None},
            {"profiles": [live_profile_data(reviewed=False)]},
            {"profiles": [live_profile_data(declared_fields=["skills", "unrepresented"])]},
            {
                "profiles": [
                    live_profile_data(
                        required=[{"field": "unsupported", "operator": "equals", "operand": "x"}]
                    )
                ]
            },
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.load(live_config_data(notifications_enabled=True, **changes))
        self.assertTrue(
            self.load(live_config_data(notifications_enabled=True)).notifications_enabled
        )

    def test_reader_activation_requires_source_review_and_pinned_peer(self):
        for source in [
            {"id": "s", "type": "telegram", "address": "@example", "peer_id": -100123},
            {"id": "s", "type": "telegram", "address": "@example", "collection_reviewed": True},
        ]:
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.load(live_config_data(reader_enabled=True, sources=[source]))

    def test_duplicate_peer_and_unsafe_limits_are_rejected(self):
        data = live_config_data()
        data["sources"].append(dict(data["sources"][0], id="other"))
        for invalid in [
            data,
            live_config_data(delivery_limits={"request_timeout_seconds": 60, "lease_seconds": 30}),
            live_config_data(quiet_hours={"start": "25:00", "end": "08:00"}),
            live_config_data(owner_user_id=True),
        ]:
            with self.subTest(), self.assertRaises(ValueError):
                self.load(invalid)

    def test_coverage_and_profile_version_reuse_are_not_silently_accepted(self):
        from job_watcher.config_live import LiveProfile, validate_profile_coverage
        from job_watcher.matcher.repository import assert_profile_unchanged, profile_fingerprint

        profile = LiveProfile.model_validate_json(json.dumps(live_profile_data()))
        self.assertEqual(
            validate_profile_coverage(profile, {"skills", "unrepresented"}), ["unrepresented"]
        )
        altered = profile.model_copy(update={"name": "Different"})
        with self.assertRaises(ValueError):
            assert_profile_unchanged(profile_fingerprint(profile), altered)

    def test_live_service_credentials_remain_scoped_and_redacted(self):
        config = self.load(live_config_data())
        settings = service_settings(
            config,
            "matcher",
            {
                "JOB_WATCHER_DATABASE_DSN": "postgresql://matcher:canary-secret@db/jobs",
                "JOB_WATCHER_BROKER_URL": "amqp://matcher:canary-secret@broker/jobs",
            },
        )
        self.assertNotIn("canary-secret", repr(settings))
        self.assertEqual(settings.config.mode, "live")


class DiscoveryCacheSettingsTests(unittest.TestCase):
    def test_discovery_cache_ttl_is_bounded_and_changes_extraction_fingerprint(self):
        from job_watcher.config_content import ContentSettings

        self.assertEqual(ContentSettings().discovery_cache_ttl_seconds, 900)
        self.assertNotEqual(
            ContentSettings().extraction_fingerprint,
            ContentSettings(discovery_cache_ttl_seconds=1200).extraction_fingerprint,
        )
        for invalid in [0, 59, 86401, True, "900"]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                ContentSettings(discovery_cache_ttl_seconds=invalid)


class TransportFallbackSettingsTests(unittest.TestCase):
    def test_defaults_match_the_bounded_fallback_design(self):
        from job_watcher.config_content import ContentSettings

        settings = ContentSettings()
        self.assertEqual(
            (
                settings.max_address_attempts,
                settings.max_total_attempts,
                settings.address_timeout_seconds,
                settings.fetch_timeout_seconds,
                settings.total_timeout_seconds,
                settings.max_redirects,
                settings.max_response_bytes,
            ),
            (2, 6, 5, 15, 30, 3, 2097152),
        )

    def test_fallback_knobs_are_strictly_bounded(self):
        from job_watcher.config_content import ContentSettings

        for key, invalid in [
            ("max_address_attempts", 0),
            ("max_address_attempts", 5),
            ("max_address_attempts", True),
            ("max_address_attempts", "2"),
            ("max_total_attempts", 0),
            ("max_total_attempts", 13),
            ("max_total_attempts", 2.0),
            ("address_timeout_seconds", 0),
            ("address_timeout_seconds", 61),
            ("address_timeout_seconds", "5"),
        ]:
            with self.subTest(key=key, invalid=invalid), self.assertRaises(ValueError):
                ContentSettings(**{key: invalid})

    def test_fallback_knobs_must_fit_hop_and_total_budgets(self):
        from job_watcher.config_content import ContentSettings

        for invalid in [
            dict(max_address_attempts=3, max_total_attempts=2),
            dict(max_address_attempts=4, max_total_attempts=1),
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                ContentSettings(**invalid)
        accepted = ContentSettings(
            max_address_attempts=1, max_total_attempts=4, address_timeout_seconds=15
        )
        self.assertEqual(accepted.max_total_attempts, 4)
        # Existing short hop timeouts stay loadable; the hop deadline still wins.
        self.assertEqual(
            ContentSettings(
                fetch_timeout_seconds=3, total_timeout_seconds=5
            ).address_timeout_seconds,
            5,
        )

    def test_transport_knobs_do_not_invalidate_extraction_caches(self):
        from job_watcher.config_content import ContentSettings

        baseline = ContentSettings().extraction_fingerprint
        for changes in [
            dict(max_address_attempts=1),
            dict(max_total_attempts=4),
            dict(address_timeout_seconds=3),
        ]:
            with self.subTest(changes=changes):
                self.assertEqual(ContentSettings(**changes).extraction_fingerprint, baseline)

    def test_live_config_accepts_and_validates_fallback_settings(self):
        loader = LiveConfigTests.load
        config = loader(
            None,
            live_config_data(
                content={"enabled": True, "max_address_attempts": 1, "address_timeout_seconds": 4}
            ),
        )
        self.assertEqual(
            (config.content.max_address_attempts, config.content.address_timeout_seconds), (1, 4)
        )
        with self.assertRaises(ValueError):
            loader(None, live_config_data(content={"max_total_attempts": 99}))
