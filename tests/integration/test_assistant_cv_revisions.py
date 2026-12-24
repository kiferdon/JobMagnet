"""CV preference refresh retains the parent's confirmed facts and selected layout."""

from datetime import UTC, datetime
from uuid import uuid4

from tests.integration.support import ServiceCase
from tests.integration import test_application_writer as fixtures
from tests.integration import test_document_delivery as bot_fixtures

NOW = datetime(2026, 10, 30, 10, tzinfo=UTC)


class AssistantCVRevisionTests(ServiceCase):
    prepare = bot_fixtures.DocumentDeliveryTests.prepare
    accept = bot_fixtures.DocumentDeliveryTests.accept
    setup_selection = bot_fixtures.DocumentDeliveryTests.setup_selection
    callback = bot_fixtures.DocumentDeliveryTests.callback
    seed_job = bot_fixtures.DocumentDeliveryTests.seed_job
    ingest = bot_fixtures.DocumentDeliveryTests.ingest

    def test_mixed_message_waits_for_preferences_before_queueing_revision(self):
        from pathlib import Path
        from job_watcher.config_assistant import AssistantSettings
        from job_watcher.contracts.assistant import (
            AssistantPlan,
            PreferenceAction,
            ReviseCVAction,
            OwnerPreferenceApplied,
        )
        from job_watcher.assistant.actions import execute_assistant_plan, action_id
        from job_watcher.assistant.project_query import service_query
        from job_watcher.telegram_bot.assistant_repository import (
            claim_assistant_task,
            save_assistant_plan,
        )
        from job_watcher.telegram_bot.owner_preferences import accept_preference_applied
        from job_watcher.telegram_bot.control import persist_bot_update
        from job_watcher.telegram_bot.api import BotUpdate

        config = self.prepare().config.model_copy(
            update={"assistant": AssistantSettings(enabled=True)}
        )
        settings = self.settings("telegram_bot").model_copy(update={"config": config})
        with self.role_connection("telegram_bot") as conn:
            request = self.seed_job(conn, config)
            self.ingest(conn, config, bot_fixtures.DocumentDeliveryTests.completed(self, request))
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=100,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="Remove duplicate C++ and remember this for C++ CVs.",
                ),
                config,
                NOW,
            )
            claim = claim_assistant_task(conn, config, NOW)
            preference = PreferenceAction(
                kind="change_preference",
                key="pref",
                domain="cv",
                scope="template",
                target="cpp",
                text="Remove duplicate C++.",
                mode="presentation",
            )
            revise = ReviseCVAction(
                kind="revise_cv",
                key="revise",
                session_id=request.session_id,
                job_id=request.job_id,
                instructions="Remove duplicate C++.",
            )
            plan = AssistantPlan(actions=[revise, preference], question=None)
            save_assistant_plan(conn, claim, plan.model_dump(mode="json"), {}, NOW)

            class Bridge:
                def invoke(inner, service, operation, payload):
                    return service_query(
                        conn, settings, {"operation": operation, "arguments": payload}, NOW
                    )

            result = execute_assistant_plan(
                Path("."), claim, plan, Bridge(), context={"runtime": {}, "references": {}}
            )
            self.assertEqual(result["state"], "applying")
            self.assertEqual(conn.execute("SELECT count(*) FROM preparation_jobs").fetchone()[0], 1)
            receipt = OwnerPreferenceApplied(
                action_id=action_id(claim, "pref"),
                owner_id=config.owner_id,
                domain="cv",
                scope="cv:template:cpp",
                revision=1,
                state="applied",
            )
            accept_preference_applied(conn, receipt, config, NOW)
            raw = conn.execute("SELECT request FROM preparation_jobs WHERE revision=2").fetchone()[
                0
            ]
            self.assertTrue(raw["refresh_preferences"])
            self.assertFalse(raw["refresh_inputs"])
            self.assertEqual(raw["instructions"], "Remove duplicate C++.")
            accept_preference_applied(conn, receipt, config, NOW)
            self.assertEqual(conn.execute("SELECT count(*) FROM preparation_jobs").fetchone()[0], 2)

    def test_preference_refresh_retains_parent_facts_and_template(self):
        from job_watcher.application_writer.repository import claim_generation, defer_generation
        from job_watcher.application_writer.preferences import apply_cv_preference
        from job_watcher.contracts.assistant import (
            OwnerPreferenceChanged,
            OwnerPreferenceRule,
            PreferenceAction,
        )
        from job_watcher.contracts.applications import DraftRequestV3

        inputs = fixtures.ApplicationWriterTests(
            "test_duplicate_requests_pin_one_job_and_confirmed_facts_only"
        )
        inputs.setUp()
        self.addCleanup(inputs.doCleanups)
        ident = uuid4()
        preference = PreferenceAction(
            key="a",
            kind="change_preference",
            domain="cv",
            scope="global",
            target=None,
            mode="presentation",
            text="Keep C++ only once and omit its standard version.",
        )
        change = OwnerPreferenceChanged(
            action_id=ident,
            owner_id="123456",
            revision=1,
            preference=preference,
            rules=[OwnerPreferenceRule(action_id=ident, text=preference.text, mode="presentation")],
            origin_update_id=2,
            occurred_at=NOW,
        )
        with self.role_connection("application_writer") as conn:
            inputs.seed(conn)
            first = claim_generation(conn, inputs.settings, NOW)
            defer_generation(conn, first, "resume_template_needs_baseline", NOW)
            apply_cv_preference(conn, change, inputs.settings.config, NOW)
            request = DraftRequestV3(
                **{
                    **inputs.request.model_dump(),
                    "job_id": uuid4(),
                    "parent_job_id": first.request.job_id,
                    "revision": 2,
                },
                refresh_preferences=True,
            )
            inputs.processor.handle(conn, inputs.event(request), NOW)
            second = claim_generation(conn, inputs.settings, NOW)
            self.assertEqual(first.experience.sha256, second.experience.sha256)
            self.assertEqual(first.template.source_sha256, second.template.source_sha256)
            self.assertEqual(second.preferences["revisions"], {"cv:global": 1})
            self.assertEqual(second.preferences["rules"][0]["text"], preference.text)

    def test_template_preference_does_not_leak_to_hft(self):
        from job_watcher.application_writer.preferences import (
            apply_cv_preference,
            cv_preference_snapshot,
        )
        from job_watcher.contracts.assistant import (
            OwnerPreferenceChanged,
            OwnerPreferenceRule,
            PreferenceAction,
        )
        from tests.live_helpers import make_live_settings

        ident = uuid4()
        action = PreferenceAction(
            key="a",
            kind="change_preference",
            domain="cv",
            scope="template",
            target="gamedev",
            text="Do not show C++ standard versions.",
            mode="presentation",
        )
        change = OwnerPreferenceChanged(
            action_id=ident,
            owner_id="123456",
            revision=1,
            preference=action,
            rules=[OwnerPreferenceRule(action_id=ident, text=action.text, mode=action.mode)],
            origin_update_id=2,
            occurred_at=NOW,
        )
        config = make_live_settings(self, "application_writer").config
        with self.role_connection("application_writer") as conn:
            apply_cv_preference(conn, change, config, NOW)
            self.assertEqual(
                len(cv_preference_snapshot(conn, "123456", "gamedev", uuid4())["rules"]), 1
            )
            self.assertEqual(cv_preference_snapshot(conn, "123456", "hft", uuid4())["rules"], [])
