from datetime import UTC, datetime
import json
from uuid import uuid4

from job_watcher.contracts.events import decode_event
from tests.integration.support import ServiceCase
from tests.live_helpers import live_config_data, live_publication_data
from job_watcher.config_live import LiveConfig

NOW = datetime(2026, 10, 23, 6, tzinfo=UTC)


class LiveMatchingIntegrationTests(ServiceCase):
    def test_conflicting_authorization_evidence_stays_unresolved_after_storage_and_recheck(self):
        from job_watcher.contracts.live import LiveProfile
        from job_watcher.matcher.live_processor import LiveMatcherProcessor, recheck_profile
        from tests.live_helpers import live_profile_data

        profile = LiveProfile.model_validate_json(
            json.dumps(
                live_profile_data(
                    required=[
                        dict(
                            field="work_eligibility",
                            operator="eligible_for",
                            operand=dict(assumed_authorization_countries=["GB"]),
                        )
                    ]
                )
            )
        )
        processor = LiveMatcherProcessor([profile])
        with self.role_connection("matcher") as conn:
            for external_id, requirement in (
                ("101", "local work permit"),
                ("102", "security clearance"),
            ):
                processor.handle(
                    conn,
                    self.event(
                        external_id=external_id,
                        text=f"Hiring countries: GB\nWork authorization: {requirement}",
                    ),
                )
            newer = profile.model_copy(update={"version": 2})
            recheck_profile(conn, [newer], newer.id, limit=1, after=None)
            saved = conn.execute(
                "SELECT payload FROM live_evaluations ORDER BY vacancy_version DESC LIMIT 1"
            ).fetchone()[0]
            self.assertIsNone(saved["facts"]["work_authorization"])
            self.assertIn("work_authorization", saved["facts"]["evidence"])
            self.assertEqual(saved["profile_results"][0]["category"], "potential")
            self.assertFalse(saved["notify"])

    def test_conditional_policy_survives_persistence_replay_and_no_alert_recheck(self):
        from job_watcher.contracts.live import LiveProfile
        from job_watcher.matcher.live_processor import LiveMatcherProcessor, recheck_profile
        from tests.live_helpers import live_profile_data

        rules = [
            dict(field="skills", operator="all_of", operand=["C++"]),
            dict(
                field="compensation",
                operator="at_least",
                operand=dict(amount="200", currency="USD", period="month", basis="gross"),
                when_unknown="allow_absent",
            ),
            dict(
                field="work_eligibility",
                operator="eligible_for",
                operand=dict(contractor_countries=["NZ"]),
            ),
        ]
        profile = LiveProfile.model_validate_json(json.dumps(live_profile_data(required=rules)))
        processor = LiveMatcherProcessor([profile])
        event = self.event(
            text="Skills: C++\nHiring countries: NZ\nWork arrangement: remote\n"
            "Employment type: contractor"
        )
        with self.role_connection("matcher") as conn:
            processor.handle(conn, event)
            processor.handle(conn, event)
            self.assertEqual(conn.execute("SELECT count(*) FROM live_evaluations").fetchone()[0], 1)
            saved = conn.execute("SELECT payload FROM live_evaluations").fetchone()[0]
            self.assertEqual(saved["profile_results"][0]["category"], "strong")
            self.assertTrue(
                any("salary absent" in s for s in saved["profile_results"][0]["unknown"])
            )
            self.assertIsNone(saved["facts"]["work_authorization"])
            rules[1]["when_unknown"] = "potential"
            newer = LiveProfile.model_validate_json(
                json.dumps(live_profile_data(required=rules, version=2))
            )
            recheck_profile(conn, [newer], newer.id, limit=1, after=None)
            saved = conn.execute(
                "SELECT payload FROM live_evaluations ORDER BY vacancy_version DESC LIMIT 1"
            ).fetchone()[0]
            self.assertFalse(saved["notify"])
            self.assertEqual(saved["profile_results"][0]["category"], "potential")
            self.assertEqual(saved["profile_results"][0]["profile_version"], 2)

    def test_pre_policy_profile_fingerprint_remains_compatible_with_saved_version(self):
        from hashlib import sha256
        from psycopg.types.json import Jsonb
        from job_watcher.matcher.repository import register_profiles

        profile = self.processor().profiles[0]
        original = profile.model_dump(mode="json")
        for kind in ("required", "stop_factors", "preferences"):
            for rule in original[kind]:
                rule.pop("when_unknown", None)
        fingerprint = sha256(
            json.dumps(original, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        with self.role_connection("matcher") as conn:
            conn.execute(
                "INSERT INTO profile_versions VALUES (%s,%s,%s,%s)",
                (profile.id, profile.version, fingerprint, Jsonb(original)),
            )
            register_profiles(conn, [profile])
            self.assertEqual(conn.execute("SELECT count(*) FROM profile_versions").fetchone()[0], 1)

    def event(self, **changes):
        payload = live_publication_data(**changes)
        return decode_event(
            json.dumps(
                {
                    "event_id": str(uuid4()),
                    "schema_version": 2,
                    "occurred_at": NOW.isoformat(),
                    "correlation_id": str(uuid4()),
                    "payload": payload,
                }
            ).encode(),
            "publication.observed",
        )

    def processor(self):
        from job_watcher.matcher.live_processor import LiveMatcherProcessor

        config = LiveConfig.model_validate_json(json.dumps(live_config_data()))
        return LiveMatcherProcessor(config.profiles, config.aliases)

    def test_mixed_v1_v2_observations_share_job_identity_and_replay_is_safe(self):
        processor = self.processor()
        with self.role_connection("matcher") as conn:
            legacy = self.publication_event(ats_namespace=None, employer_job_id=None)
            processor.handle(conn, legacy)
            live = self.event()
            processor.handle(conn, live)
            processor.handle(conn, live)
            self.assertEqual(conn.execute("SELECT count(*) FROM vacancies").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM observations").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 2)

    def test_material_raw_edit_is_evaluated_even_when_extracted_facts_are_equal(self):
        processor = self.processor()
        with self.role_connection("matcher") as conn:
            processor.handle(conn, self.event())
            processor.handle(
                conn,
                self.event(
                    source_revision=2,
                    text=live_publication_data()["text"]
                    + "\nAdditional unspecified hiring restriction",
                ),
            )
            self.assertEqual(conn.execute("SELECT current_version FROM vacancies").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 2)

    def test_explicit_recheck_is_bounded_and_does_not_send_old_vacancies_by_default(self):
        from job_watcher.matcher.live_processor import recheck_profile

        processor = self.processor()
        with self.role_connection("matcher") as conn:
            processor.handle(conn, self.event())
            newer = processor.profiles[0].model_copy(update={"version": 2})
            result = recheck_profile(conn, [newer], newer.id, limit=1, after=None)
            self.assertEqual(result.count, 1)
            last = conn.execute(
                "SELECT payload FROM live_evaluations ORDER BY vacancy_version DESC LIMIT 1"
            ).fetchone()[0]
            self.assertFalse(last["notify"])
            self.assertEqual(last["profile_results"][0]["profile_version"], 2)

    def test_legacy_update_remains_processable_after_live_observations(self):
        from job_watcher.matcher.processor import MatcherProcessor
        from tests.helpers import make_profile

        with self.role_connection("matcher") as conn:
            self.processor().handle(conn, self.event())
            MatcherProcessor([make_profile()]).handle(
                conn, self.publication_event(ats_namespace=None, employer_job_id=None)
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM observations").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT current_version FROM vacancies").fetchone()[0], 2)

    def test_legacy_jobs_are_not_automatically_exported_as_live_alerts(self):
        with self.role_connection("matcher") as conn:
            self.processor().handle(conn, self.publication_event())
            self.assertFalse(
                conn.execute("SELECT payload FROM live_evaluations").fetchone()[0]["notify"]
            )

    def test_unreviewed_profile_cannot_classify_a_live_publication(self):
        from job_watcher.matcher.live_processor import LiveMatcherProcessor

        profile = self.processor().profiles[0].model_copy(update={"reviewed": False})
        with self.role_connection("matcher") as conn:
            with self.assertRaises(ValueError):
                LiveMatcherProcessor([profile]).handle(conn, self.event())
            self.assertEqual(conn.execute("SELECT count(*) FROM observations").fetchone()[0], 0)

    def test_explicit_notify_recheck_can_promote_legacy_suppressed_evaluation(self):
        from job_watcher.matcher.live_processor import recheck_profile

        processor = self.processor()
        with self.role_connection("matcher") as conn:
            processor.handle(conn, self.publication_event())
            result = recheck_profile(
                conn,
                list(processor.profiles),
                processor.profiles[0].id,
                limit=1,
                after=None,
                notify=True,
            )
            self.assertEqual(result.count, 1)
            self.assertTrue(
                conn.execute(
                    "SELECT payload FROM live_evaluations ORDER BY vacancy_version DESC LIMIT 1"
                ).fetchone()[0]["notify"]
            )
