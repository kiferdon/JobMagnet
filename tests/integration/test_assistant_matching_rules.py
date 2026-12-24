"""Owner rule snapshots cover future profiles and fence stale delivery."""

import json
from datetime import UTC, datetime
from uuid import uuid4

from tests.integration.support import ServiceCase
from tests.integration import test_live_control as control_helpers
from tests.live_helpers import live_profile_data, make_live_evaluation, live_evaluation_event

NOW = datetime(2026, 10, 30, 10, tzinfo=UTC)


def change(revision=1, *, action_id=None, rules=None, mode="hard"):
    from job_watcher.contracts.assistant import (
        OwnerPreferenceChanged,
        PreferenceAction,
        OwnerPreferenceRule,
    )

    ident = action_id or (rules[-1].action_id if rules else uuid4())
    action = PreferenceAction(
        key="a",
        kind="change_preference",
        domain="matching",
        scope="global",
        target=None,
        text=rules[-1].text
        if rules
        else "Exclude jobs requiring existing work authorization in Europe.",
        mode=rules[-1].mode if rules else mode,
    )
    return OwnerPreferenceChanged(
        action_id=ident,
        owner_id="123456",
        revision=revision,
        preference=action,
        rules=rules or [OwnerPreferenceRule(action_id=ident, text=action.text, mode=mode)],
        origin_update_id=2,
        occurred_at=NOW,
    )


class AssistantMatchingRuleTests(ServiceCase):
    def test_preference_request_is_idempotent_and_undo_keeps_other_rules(self):
        from job_watcher.config_assistant import AssistantSettings
        from job_watcher.telegram_bot.control import persist_bot_update
        from job_watcher.telegram_bot.assistant_repository import (
            claim_assistant_task,
            save_assistant_plan,
            complete_assistant_task,
        )
        from job_watcher.contracts.assistant import AssistantPlan
        from job_watcher.assistant.actions import action_id
        from job_watcher.assistant.project_query import service_query
        from tests.live_helpers import make_live_settings

        config = self.config().model_copy(update={"assistant": AssistantSettings(enabled=True)})
        settings = make_live_settings(self, "telegram_bot").model_copy(update={"config": config})
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, self.update(), config, NOW)
            persist_bot_update(
                conn, self.update(2, "Exclude authorization requirements"), config, NOW
            )
            claim = claim_assistant_task(conn, config, NOW)
            action = change().preference
            plan = AssistantPlan(actions=[action], question=None)
            save_assistant_plan(conn, claim, plan.model_dump(mode="json"), {}, NOW)
            args = {
                "claim": claim.model_dump(mode="json"),
                "action": action.model_dump(mode="json"),
                "action_id": str(action_id(claim, "a")),
            }
            first = service_query(
                conn, settings, {"operation": "apply_action", "arguments": args}, NOW
            )
            again = service_query(
                conn, settings, {"operation": "apply_action", "arguments": args}, NOW
            )
            self.assertEqual(first, again)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM assistant_preferences").fetchone()[0], 1
            )
            complete_assistant_task(
                conn, claim, {"actions": {"a": first}, "text": first["text"]}, {}, NOW, config
            )
            self.assertEqual(
                conn.execute("SELECT state FROM assistant_tasks").fetchone()[0], "applying"
            )

    def test_undo_callback_queues_a_typed_action_without_model_inference(self):
        from job_watcher.config_assistant import AssistantSettings
        from job_watcher.telegram_bot.control import persist_bot_update
        from job_watcher.telegram_bot.assistant_repository import (
            claim_assistant_task,
            save_assistant_plan,
            complete_assistant_task,
        )
        from job_watcher.contracts.assistant import AssistantPlan, OwnerPreferenceApplied
        from job_watcher.assistant.actions import action_id
        from job_watcher.telegram_bot.owner_preferences import (
            request_preference,
            accept_preference_applied,
        )

        config = self.config().model_copy(update={"assistant": AssistantSettings(enabled=True)})
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, self.update(), config, NOW)
            persist_bot_update(
                conn, self.update(2, "Exclude authorization requirements"), config, NOW
            )
            claim = claim_assistant_task(conn, config, NOW)
            action = change().preference
            save_assistant_plan(
                conn,
                claim,
                AssistantPlan(actions=[action], question=None).model_dump(mode="json"),
                {},
                NOW,
            )
            ident = action_id(claim, "a")
            request_preference(conn, claim, action, ident, config, NOW)
            accept_preference_applied(
                conn,
                OwnerPreferenceApplied(
                    action_id=ident,
                    owner_id=config.owner_id,
                    domain="matching",
                    scope="matching:global",
                    revision=1,
                    state="applied",
                ),
                config,
                NOW,
            )
            complete_assistant_task(
                conn,
                claim,
                {"actions": {"a": {"state": "pending"}}, "text": "pending"},
                {},
                NOW,
                config,
            )
            token = conn.execute(
                "SELECT token FROM assistant_tokens WHERE action='undo'"
            ).fetchone()[0]
            update = self.update(3, None, callback_data="c:" + token, callback_id="3")
            self.assertTrue(persist_bot_update(conn, update, config, NOW))
            undo = claim_assistant_task(conn, config, NOW)
            self.assertIsNotNone(undo.plan)
            self.assertEqual(undo.plan.actions[0].operation, "remove")
            self.assertEqual(undo.plan.actions[0].supersedes, [ident])
            self.assertEqual(conn.execute("SELECT count(*) FROM assistant_usage").fetchone()[0], 1)

    def config(self):
        from job_watcher.contracts.semantic import CodexSettings

        return control_helpers.LiveControlIntegrationTests.config(self).model_copy(
            update={"codex": CodexSettings(enabled=True)}
        )

    update = control_helpers.LiveControlIntegrationTests.update
    start = control_helpers.LiveControlIntegrationTests.start

    def test_global_rule_is_inherited_by_a_profile_created_later_and_replay_is_idempotent(self):
        from job_watcher.matcher.owner_preferences import (
            apply_matching_preference,
            matching_preference_snapshot,
        )
        from job_watcher.matcher.feedback_learning import active_rules
        from job_watcher.contracts.live import LiveProfile

        event = change()
        config = self.config()
        with self.role_connection("matcher") as conn:
            self.assertTrue(apply_matching_preference(conn, event, config, NOW))
            self.assertFalse(apply_matching_preference(conn, event, config, NOW))
            new = LiveProfile.model_validate_json(
                json.dumps(live_profile_data(id="hft-new", name="HFT"))
            )
            rules = active_rules(conn, [new])
            self.assertEqual(rules[0]["profile_ids"], ["hft-new"])
            self.assertEqual(rules[0]["condition"], event.preference.text)
            self.assertEqual(matching_preference_snapshot(conn, [new]), {"matching:global": 1})
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='owner.preference.applied'"
                ).fetchone()[0],
                1,
            )

    def test_out_of_order_full_scope_snapshot_cannot_remove_a_newer_rule(self):
        from job_watcher.contracts.assistant import OwnerPreferenceRule
        from job_watcher.matcher.owner_preferences import apply_matching_preference
        from job_watcher.matcher.feedback_learning import active_rules

        older = change()
        newer = change(
            2,
            rules=[
                *older.rules,
                OwnerPreferenceRule(action_id=uuid4(), text="Prefer remote work.", mode="soft"),
            ],
        )
        with self.role_connection("matcher") as conn:
            apply_matching_preference(conn, newer, self.config(), NOW)
            apply_matching_preference(conn, older, self.config(), NOW)
            rules = active_rules(conn, self.config().profiles)
            self.assertEqual(len(rules), 2)
            self.assertEqual({rule["mode"] for rule in rules}, {"hard", "soft"})

    def test_old_unsent_alert_waits_for_new_rule_snapshot(self):
        from psycopg.types.json import Jsonb
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor
        from job_watcher.telegram_bot.delivery_repository import claim_part
        from job_watcher.telegram_bot.owner_preferences import preferences_current

        config = self.config()
        evaluation = make_live_evaluation()
        with self.role_connection("telegram_bot") as conn:
            self.start(conn)
            LiveNotificationProcessor(config).handle(conn, live_evaluation_event(evaluation))
            conn.execute(
                "UPDATE outbound_parts SET state='sent',telegram_message_id=10 WHERE purpose='control'"
            )
            conn.execute(
                "INSERT INTO assistant_rule_heads VALUES(%s,'matching:global','matching','global',NULL,1)",
                (config.owner_id,),
            )
            self.assertFalse(preferences_current(conn, evaluation.model_dump(mode="json"), config))
            self.assertIsNone(claim_part(conn, NOW, config))
            updated = {
                **evaluation.model_dump(mode="json"),
                "preference_revisions": {"matching:global": 1},
            }
            conn.execute("UPDATE live_delivery_snapshots SET payload=%s", (Jsonb(updated),))
            self.assertIsNotNone(claim_part(conn, NOW, config))


class AssistantRecheckTests(ServiceCase):
    def test_new_rule_rechecks_previously_succeeded_vacancy(self):
        from datetime import timedelta
        from tests.integration import test_semantic as semantic_helpers
        from tests.unit.test_semantic import answer
        from tests.live_helpers import make_live_settings
        from job_watcher.matcher.semantic_repository import (
            claim_batch,
            complete_batch,
            advance_recheck,
        )
        from job_watcher.matcher.owner_preferences import apply_matching_preference

        self.config = make_live_settings(
            self, "matcher", scored_monitoring=True, codex={"enabled": True}
        ).config
        with self.role_connection("matcher") as conn:
            semantic_helpers.SemanticDatabaseTests.seed(self, conn)
            batch = claim_batch(conn, self.config, semantic_helpers.NOW + timedelta(seconds=600))
            outcome = complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {},
                semantic_helpers.NOW + timedelta(seconds=600),
            )
            self.assertEqual(outcome["completed"], 1)
            apply_matching_preference(conn, change(), self.config, NOW)
            advance_recheck(conn, self.config, NOW)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='pending'").fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='succeeded'").fetchone()[
                    0
                ],
                1,
            )

    def test_startup_recheck_and_location_rule_keep_existing_assessment(self):
        from datetime import timedelta
        from tests.integration import test_semantic as semantic_helpers
        from tests.unit.test_semantic import answer
        from tests.live_helpers import make_live_settings
        from job_watcher.contracts.search_settings import (
            LocationSetting,
            OwnerSearchSettingsChanged,
            SearchSettings,
        )
        from job_watcher.matcher.repository import register_profiles
        from job_watcher.matcher.search_settings import store_search_settings
        from job_watcher.matcher.semantic_repository import (
            advance_recheck,
            claim_batch,
            complete_batch,
            schedule_recheck,
            sync_jobs,
        )

        self.config = make_live_settings(
            self, "matcher", scored_monitoring=True, codex={"enabled": True}
        ).config
        with self.role_connection("matcher") as conn:
            semantic_helpers.SemanticDatabaseTests.seed(self, conn)
            later = semantic_helpers.NOW + timedelta(seconds=600)
            batch = claim_batch(conn, self.config, later)
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {},
                later,
            )
            changed = [
                p.model_copy(update={"version": p.version + 1}) for p in self.config.profiles
            ]
            register_profiles(conn, changed)
            config = self.config.model_copy(update={"profiles": changed})
            schedule_recheck(conn, refresh_policy=False)
            advance_recheck(conn, config, later)
            store_search_settings(
                conn,
                OwnerSearchSettingsChanged(
                    owner_id=config.owner_id,
                    revision=1,
                    settings=SearchSettings(location=LocationSetting(remote_only=True)),
                    occurred_at=later,
                ),
                config.owner_id,
            )
            sync_jobs(conn, config, later)
            states = conn.execute(
                "SELECT j.state FROM current_content_jobs b JOIN codex_jobs j USING(job_id)"
            ).fetchall()
            self.assertEqual(states, [("succeeded",)])
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='pending'").fetchone()[0],
                0,
            )
            # An owner matching rule still refreshes policy, and a startup
            # reconciliation scheduled meanwhile does not downgrade it.
            schedule_recheck(conn)
            schedule_recheck(conn, refresh_policy=False)
            advance_recheck(conn, config, later)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='pending'").fetchone()[0],
                1,
            )

    def test_undo_republishes_cached_result_with_current_rule_revision(self):
        from datetime import timedelta
        from tests.integration import test_semantic as semantic_helpers
        from tests.unit.test_semantic import answer
        from tests.live_helpers import make_live_settings
        from job_watcher.matcher.semantic_repository import (
            claim_batch,
            complete_batch,
            advance_recheck,
        )
        from job_watcher.matcher.owner_preferences import apply_matching_preference
        from job_watcher.contracts.assistant import OwnerPreferenceChanged

        self.config = make_live_settings(
            self, "matcher", scored_monitoring=True, codex={"enabled": True}
        ).config
        with self.role_connection("matcher") as conn:
            semantic_helpers.SemanticDatabaseTests.seed(self, conn)
            batch = claim_batch(conn, self.config, semantic_helpers.NOW + timedelta(seconds=600))
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(batch["items"][0]["id"])]},
                {},
                semantic_helpers.NOW + timedelta(seconds=600),
            )
            rule = change()
            apply_matching_preference(conn, rule, self.config, NOW)
            undo = OwnerPreferenceChanged(
                action_id=uuid4(),
                owner_id=rule.owner_id,
                revision=2,
                preference=rule.preference.model_copy(
                    update={"operation": "remove", "supersedes": [rule.action_id]}
                ),
                rules=[],
                origin_update_id=3,
                occurred_at=NOW,
            )
            apply_matching_preference(conn, undo, self.config, NOW)
            advance_recheck(conn, self.config, NOW)
            current = conn.execute(
                "SELECT e.payload FROM live_evaluations e JOIN vacancies v ON v.vacancy_id=e.vacancy_id AND v.current_version=e.vacancy_version"
            ).fetchone()[0]
            self.assertEqual(current.get("preference_revisions"), {"matching:global": 2})


class AssistantAlertRefreshTests(ServiceCase):
    config = AssistantMatchingRuleTests.config
    start = AssistantMatchingRuleTests.start
    update = AssistantMatchingRuleTests.update

    def test_quiet_rule_recheck_refreshes_existing_pending_alert_only(self):
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor

        config = self.config()
        old = make_live_evaluation()
        with self.role_connection("telegram_bot") as conn:
            self.start(conn)
            processor = LiveNotificationProcessor(config)
            processor.handle(conn, live_evaluation_event(old))
            processor.handle(
                conn,
                live_evaluation_event(
                    old.model_copy(update={"vacancy_version": 2, "notify": False})
                ),
            )
            rows = conn.execute(
                "SELECT s.vacancy_version FROM outbound_parts p JOIN live_delivery_snapshots s USING(snapshot_id) WHERE p.purpose='alert' AND p.state='pending'"
            ).fetchall()
            self.assertEqual(rows, [(2,)])
