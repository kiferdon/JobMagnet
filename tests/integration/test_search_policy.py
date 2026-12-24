from datetime import timedelta
from decimal import Decimal
import json

from psycopg.types.json import Jsonb

from job_watcher.contracts.events import decode_event
from job_watcher.contracts.semantic import EvaluationV5
from job_watcher.matcher.feed import list_feed, read_item
from job_watcher.matcher.semantic_repository import claim_batch, complete_batch
from job_watcher.telegram_bot.digests import digest_candidates
from job_watcher.telegram_bot.processor import LiveNotificationProcessor
from tests.integration.support import ServiceCase
from tests.integration import test_semantic as semantic_fixture
from tests.live_helpers import make_live_settings
from tests.unit import test_search_policy as policy_fixture

NOW = semantic_fixture.NOW


class SharedSearchPipelineTests(ServiceCase):
    def test_preview_eligibility_agrees_across_feed_alerts_digests_and_replay(self):
        self.config = make_live_settings(
            self,
            "matcher",
            scored_monitoring=True,
            codex={"enabled": True},
            match_thresholds={"soft": "0.55", "hard": "0.82"},
        ).config.model_copy(update={"profiles": [policy_fixture.policy_profile()]})
        with self.role_connection("matcher") as conn:
            for number in range(1, 4):
                semantic_fixture.SemanticDatabaseTests.seed(
                    self, conn, number, text="C++ Remote", notify=True
                )
            batch = claim_batch(conn, self.config, NOW + timedelta(seconds=600))
            outcomes = [("matched", "Remote"), ("mismatched", "Remote"), ("unknown", "")]
            response = dict(items=[])
            for entry, (outcome, evidence) in zip(batch["items"], outcomes):
                item = policy_fixture.SharedPolicySemanticTests().response(outcome, evidence)[
                    "items"
                ][0]
                item["id"] = entry["id"]
                response["items"].append(item)
            complete_batch(
                conn,
                self.config,
                batch["token"],
                response,
                {"input_tokens": 100},
                NOW + timedelta(seconds=601),
            )
            page = list_feed(conn, config=self.config)
            self.assertEqual(
                {i["category"] for i in page["items"]}, {"chosen", "potential", "rejected"}
            )
            for category in ("chosen", "potential", "rejected"):
                self.assertEqual(list_feed(conn, config=self.config, category=category)["total"], 1)
            for item in page["items"]:
                self.assertEqual(
                    read_item(conn, item["id"], config=self.config)["category"], item["category"]
                )
            bodies = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='vacancy.evaluated'"
            ).fetchall()
        bot = make_live_settings(
            self,
            "telegram_bot",
            notifications_enabled=True,
            match_thresholds={"soft": "0.55", "hard": "0.82"},
        ).config
        with self.role_connection("telegram_bot") as conn:
            from job_watcher.telegram_bot.api import BotUpdate
            from job_watcher.telegram_bot.control import persist_bot_update

            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=1,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="/start",
                ),
                bot,
                NOW,
            )
            processor = LiveNotificationProcessor(bot)
            for (body,) in bodies:
                event = decode_event(bytes(body), "vacancy.evaluated")
                self.assertEqual(event.schema_version, 8)
                self.assertIsInstance(event.payload, EvaluationV5)
                processor.handle(conn, event)
                processor.handle(conn, event)
            self.assertEqual(conn.execute("SELECT count(*) FROM deliveries").fetchone()[0], 1)
            self.assertEqual(len(digest_candidates(conn, bot)), 2)

    def test_sql_ranks_capped_decisions_before_scores_across_profiles(self):
        from job_watcher.matcher.live_processor import LiveMatcherProcessor
        from tests.integration.test_monitor_feed import MonitorFeedTests
        from job_watcher.domain.routing import route_results

        config = make_live_settings(
            self,
            "matcher",
            scored_monitoring=True,
            match_thresholds={"soft": "0.55", "hard": "0.82"},
        ).config
        config = config.model_copy(
            update={
                "profiles": [
                    config.profiles[0],
                    config.profiles[0].model_copy(update={"id": "second"}),
                ]
            }
        )
        with self.role_connection("matcher") as conn:
            LiveMatcherProcessor(config.profiles, scored=True).handle(
                conn, MonitorFeedTests().event(text="Skills: C++")
            )
            payload = conn.execute("SELECT payload FROM live_evaluations").fetchone()[0]
            values = payload["profile_results"]
            for scores, gates, wanted in [
                (("0.20", "0.95"), ("passed", "unknown"), "potential"),
                (("0.85", "0.99"), ("passed", "failed"), "chosen"),
                (("0.99", "0.99"), ("failed", "failed"), "rejected"),
            ]:
                for result, score, gate in zip(values, scores, gates):
                    result.update(score=score, eligibility=gate)
                conn.execute("UPDATE live_evaluations SET payload=%s", (Jsonb(payload),))
                card = list_feed(conn, config=config)["items"][0]
                self.assertEqual(card["category"], wanted)
                self.assertEqual(route_results(values, config.match_thresholds), wanted)

            values[0].update(score="0.99", eligibility="passed", score_state="insufficient")
            values[1].update(score="0.85", eligibility="passed", score_state="scored")
            conn.execute("UPDATE live_evaluations SET payload=%s", (Jsonb(payload),))
            card = list_feed(conn, config=config)["items"][0]
            self.assertEqual(card["category"], "chosen")
            self.assertEqual(card["profile_id"], "second")

    def test_sender_rechecks_eligible_scores_after_threshold_change(self):
        from uuid import uuid4
        from job_watcher.config_delivery import MatchThresholds
        from job_watcher.contracts.events import EventEnvelopeV5
        from job_watcher.telegram_bot.api import BotUpdate
        from job_watcher.telegram_bot.control import persist_bot_update
        from job_watcher.telegram_bot.delivery_repository import claim_part, complete_part
        from tests.live_helpers import make_live_evaluation

        config = make_live_settings(
            self,
            "telegram_bot",
            notifications_enabled=True,
            match_thresholds={"soft": "0.55", "hard": "0.82"},
        ).config
        config = config.model_copy(
            update={
                "profiles": [
                    config.profiles[0],
                    config.profiles[0].model_copy(update={"id": "second"}),
                ]
            }
        )
        raw = make_live_evaluation().model_dump(mode="json")
        base = dict(
            raw["profile_results"][0],
            evaluator_version="codex-batch-v4",
            score="0.85",
            coverage="1.00",
            score_state="scored",
            breakdown=[],
            explanation="Synthetic assessment.",
            evidence=[],
            model="synthetic",
            eligibility="passed",
        )
        raw["profile_results"] = [
            base,
            dict(base, profile_id="second", score="0.99", eligibility="failed"),
        ]
        evaluation = EvaluationV5.model_validate_json(json.dumps(raw))
        with self.role_connection("telegram_bot") as conn:
            persist_bot_update(
                conn,
                BotUpdate(
                    update_id=1,
                    sender_id=123456,
                    chat_id=123456,
                    chat_type="private",
                    text="/start",
                ),
                config,
                NOW,
            )
            complete_part(conn, claim_part(conn, NOW, config), 1, NOW)
            LiveNotificationProcessor(config).handle(
                conn,
                EventEnvelopeV5(
                    event_id=uuid4(),
                    schema_version=5,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=evaluation,
                ),
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM deliveries").fetchone()[0], 1)
            changed = config.model_copy(
                update={"match_thresholds": MatchThresholds(hard=Decimal("0.90"))}
            )
            self.assertIsNone(claim_part(conn, NOW + timedelta(minutes=1), changed))
