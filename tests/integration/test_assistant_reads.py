"""Owner `/do` reads: the assistant role sees only views, and rounds end in a preview."""

from datetime import UTC, datetime
import json
from uuid import uuid4

from psycopg.conninfo import conninfo_to_dict, make_conninfo

from job_watcher.config_live import LiveConfig
from job_watcher.contracts.events import decode_event
from tests.integration.support import ServiceCase
from tests.helpers import recent_post_times
from tests.live_helpers import live_config_data, live_publication_data

NOW = datetime(2026, 11, 2, 19, tzinfo=UTC)


class AssistantReadCase(ServiceCase):
    def setUp(self):
        super().setUp()
        from scripts.bootstrap_database import (
            ASSISTANT_SERVICES,
            bootstrap_database,
            grant_assistant_views,
        )

        passwords = dict(self.role_passwords)
        for service in ASSISTANT_SERVICES:
            passwords[service, "assistant"] = "assistant-" + service
        bootstrap_database(self.test_dsn, passwords)
        grant_assistant_views(self.test_dsn, ASSISTANT_SERVICES)

    def env(self, service):
        params = conninfo_to_dict(self.test_dsn)
        params.update(user=f"{service}_assistant", password="assistant-" + service)
        return {"JOB_WATCHER_ASSISTANT_DSN": make_conninfo(**params)}

    def read(self, service, sql):
        from job_watcher.assistant.reads import run_read

        return run_read(self.env(service), service, sql)

    def matcher_config(self):
        from job_watcher.config_delivery import MatchThresholds

        config = LiveConfig.model_validate_json(
            json.dumps(live_config_data(scored_monitoring=True))
        )
        return config.model_copy(update={"match_thresholds": MatchThresholds()})

    def publish(self, conn, **changes):
        from job_watcher.matcher.live_processor import LiveMatcherProcessor

        config = self.matcher_config()
        event = decode_event(
            json.dumps(
                dict(
                    event_id=str(uuid4()),
                    schema_version=2,
                    occurred_at=datetime.now(UTC).isoformat(),
                    correlation_id=str(uuid4()),
                    payload=live_publication_data(**recent_post_times(self, changes)),
                )
            ).encode(),
            "publication.observed",
        )
        LiveMatcherProcessor(config.profiles, config.aliases, scored=True).handle(conn, event)
        return config


class AssistantRoleBoundaryTests(AssistantReadCase):
    def test_views_are_readable_and_everything_else_is_refused(self):
        from job_watcher.matcher.assistant_reads import refresh_read_policy

        with self.role_connection("matcher") as conn:
            config = self.publish(conn, text="Skills: C++")
            refresh_read_policy(conn, config)
        result = self.read(
            "matcher",
            "SELECT vacancy_id, role, sources, state, best_profile_id, category FROM assistant_vacancies",
        )
        self.assertEqual(result.get("row_count"), 1, result)
        self.assertEqual(result["rows"][0][3], "scored")
        scores = self.read(
            "matcher", "SELECT profile_id, weighted_score FROM assistant_profile_scores"
        )
        self.assertEqual(scores["row_count"], 1, scores)
        text = self.read("matcher", "SELECT text FROM assistant_publications")
        self.assertIn("C++", text["rows"][0][0])
        refused = {
            "SELECT * FROM vacancies": "read_not_permitted",
            "SELECT * FROM assistant_read_policy": "read_not_permitted",
            "SELECT nextval('vacancy_processing_sequence_seq')": None,
            "SELECT set_config('role','matcher_runtime',false)": None,
            "WITH r AS (SELECT set_config('role','matcher_runtime',true)) SELECT count(*) FROM r, vacancies": None,
            "WITH d AS (DELETE FROM monitor_publications RETURNING 1) SELECT * FROM d": None,
            "SELECT pg_read_file('/etc/hostname')": None,
            "SELECT * FROM telegram_bot.evaluations": None,
            "SELECT pg_sleep(6)": "read_timeout",
        }
        for sql, code in refused.items():
            with self.subTest(sql=sql):
                result = self.read("matcher", sql)
                self.assertIn("error_code", result, result)
                if code:
                    self.assertEqual(result["error_code"], code)
        with self.role_connection("matcher") as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM monitor_publications").fetchone()[0], 1
            )

    def test_category_matches_the_dashboard_feed_with_weights(self):
        from job_watcher.contracts.search_settings import (
            OwnerSearchSettingsChanged,
            SearchSettings,
        )
        from job_watcher.matcher.assistant_reads import refresh_read_policy
        from job_watcher.matcher.feed import list_feed
        from job_watcher.matcher.search_settings import store_search_settings

        with self.role_connection("matcher") as conn:
            config = self.publish(conn, text="Skills: C++")
            for weight, expected in [("1", "chosen"), ("0.5", "rejected")]:
                store_search_settings(
                    conn,
                    OwnerSearchSettingsChanged(
                        owner_id=config.owner_id,
                        revision=1 if weight == "1" else 2,
                        settings=SearchSettings.model_validate(
                            {"profiles": {config.profiles[0].id: {"weight": weight}}}
                        ),
                        occurred_at=datetime.now(UTC),
                    ),
                    None,
                )
                refresh_read_policy(conn, config)
                conn.commit()
                card = list_feed(conn, config=config)["items"][0]
                result = self.read(
                    "matcher", "SELECT category, best_score FROM assistant_vacancies"
                )
                with self.subTest(weight=weight):
                    self.assertEqual(card["category"], expected)
                    self.assertEqual(result["rows"][0][0], card["category"])
                    self.assertEqual(result["rows"][0][1], card["score"])

    def test_catalog_lists_commented_views_of_each_service(self):
        from job_watcher.assistant.reads import read_catalog

        matcher = read_catalog(self.env("matcher"), "matcher")["views"]
        self.assertEqual(
            set(matcher),
            {
                "assistant_vacancies",
                "assistant_profile_scores",
                "assistant_publications",
                "assistant_profiles",
            },
        )
        self.assertIn("untrusted", matcher["assistant_publications"]["description"])
        columns = {c["name"]: c for c in matcher["assistant_vacancies"]["columns"]}
        self.assertIn("description", columns["work_arrangements"])
        bot = read_catalog(self.env("telegram_bot"), "telegram_bot")["views"]
        self.assertIn("assistant_digests", bot)
        writer = read_catalog(self.env("application_writer"), "application_writer")["views"]
        self.assertEqual(set(writer), {"assistant_cv_jobs"})
        for service in ["telegram_bot", "application_writer"]:
            for view in read_catalog(self.env(service), service)["views"]:
                result = self.read(service, f"SELECT * FROM {view}")
                self.assertNotIn("error_code", result, (view, result))


class AssistantReadRoundTests(AssistantReadCase):
    def test_read_round_ends_in_a_digest_preview_without_touching_digest_state(self):
        from pathlib import Path
        import tempfile

        from job_watcher.assistant.project_query import service_query
        from job_watcher.assistant.reads import handle_read
        from job_watcher.contracts.assistant import AssistantPlan
        from job_watcher.dashboard.assistant_worker import run_assistant_once
        from job_watcher.telegram_bot.assistant_commands import handle_assistant_command
        from job_watcher.telegram_bot.control import persist_bot_update
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor
        from tests.integration import test_assistant_intake as intake
        from tests.live_helpers import (
            live_evaluation_event,
            make_live_evaluation,
            make_live_settings,
        )

        settings = make_live_settings(self, "telegram_bot", assistant={"enabled": True})
        config = settings.config
        value = make_live_evaluation(notify=False)
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(conn, intake.AssistantIntakeTests.update(self), config, NOW)
            LiveNotificationProcessor(config).handle(conn, live_evaluation_event(value))
            persist_bot_update(
                conn,
                intake.AssistantIntakeTests.update(self, 2, "/do digest of remote C++ this week"),
                config,
                NOW,
            )
            before = conn.execute(
                "SELECT (SELECT count(*) FROM digest_runs),(SELECT count(*) FROM digest_members),"
                "(SELECT count(*) FROM digest_schedule_state)"
            ).fetchone()
        case = self
        contexts = []

        class Client:
            def interpret(self, claim, context):
                contexts.append(context)
                if not context.get("observations"):
                    plan = {
                        "actions": [
                            {
                                "kind": "read_data",
                                "key": "week",
                                "service": "matcher",
                                "sql": "SELECT vacancy_id FROM assistant_vacancies",
                                "purpose": "Remote C++ vacancies of the last week",
                            }
                        ],
                        "needs_results": True,
                    }
                else:
                    plan = {
                        "actions": [
                            {
                                "kind": "show_results",
                                "key": "show",
                                "read_key": "week",
                                "format": "digest",
                                "title": "Remote C++ this week",
                            },
                            {"kind": "answer", "key": "note", "text": "Filter: last 7 days."},
                        ]
                    }
                return AssistantPlan.model_validate(plan), {}

        class Bridge:
            def command(self, name, payload=None):
                with case.role_connection("telegram_bot") as conn:
                    return handle_assistant_command(conn, config, name, payload, NOW)

            def invoke(self, service, operation, payload=None):
                incoming = {"operation": operation, "arguments": payload or {}}
                if operation == "read_data" and service == "matcher":
                    return {
                        "columns": ["vacancy_id"],
                        "rows": [[str(value.vacancy_id)], [str(uuid4())]],
                        "row_count": 2,
                        "truncated": False,
                    }
                if operation in {"read_data", "read_catalog"}:
                    return handle_read(case.env(service), service, incoming)
                if service != "telegram_bot":
                    return {"unavailable": True}
                with case.role_connection(service) as conn:
                    return service_query(conn, settings, incoming, NOW)

        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(
                run_assistant_once(
                    Path(directory), bridge=Bridge(), client_factory=lambda options: Client()
                )
            )
        self.assertIn("assistant_digests", contexts[0]["read"]["catalog"]["telegram_bot"])
        self.assertEqual(contexts[1]["observations"][0]["reads"][0]["key"], "week")
        with self.role_connection("telegram_bot") as conn:
            state, result, observations = conn.execute(
                "SELECT state,result,observations FROM assistant_tasks ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(state, "applied", result)
            self.assertEqual(len(observations), 1)
            self.assertIn("1 vacancies shown as a digest preview", result["text"])
            self.assertIn("1 vacancies were not delivered", result["text"])
            parts = dict(
                conn.execute(
                    "SELECT assistant_role,body FROM outbound_parts WHERE assistant_role LIKE 'results:%' OR assistant_role LIKE 'reading:%'"
                ).fetchall()
            )
            self.assertIn("Remote C++ this week", parts["results:show:0"])
            self.assertIn("Preview only", parts["results:show:0"])
            self.assertIn("Remote C++ vacancies of the last week", parts["reading:0"])
            after = conn.execute(
                "SELECT (SELECT count(*) FROM digest_runs),(SELECT count(*) FROM digest_members),"
                "(SELECT count(*) FROM digest_schedule_state)"
            ).fetchone()
            self.assertEqual(before, after)
