from datetime import UTC, datetime
import json
from uuid import uuid4

from job_watcher.contracts.events import decode_event, encode_event
from job_watcher.config_live import LiveConfig
from tests.integration.support import ServiceCase
from tests.helpers import recent_post_times
from tests.live_helpers import live_config_data, live_publication_data


class MonitorFeedTests(ServiceCase):
    def test_configured_thresholds_choose_high_scores_and_mark_stale_profiles(self):
        from job_watcher.matcher.feed import list_feed, read_item
        from job_watcher.config_delivery import MatchThresholds

        config = LiveConfig.model_validate_json(
            json.dumps(live_config_data(scored_monitoring=True))
        )
        config = config.model_copy(update={"match_thresholds": MatchThresholds()})
        with self.role_connection("matcher") as conn:
            self.processor().handle(conn, self.event(text="Skills: C++"))
            conn.execute(
                "UPDATE live_evaluations SET payload=jsonb_set(payload,'{profile_results,0,category}','\"potential\"')"
            )
            page = list_feed(conn, config=config, category="chosen")
            self.assertEqual(page["total"], 1)
            card = page["items"][0]
            self.assertEqual(card["category"], "chosen")
            self.assertEqual(card["evidence_category"], "potential")
            self.assertEqual(read_item(conn, card["id"], config=config)["category"], "chosen")
            changed = config.model_copy(
                update={"profiles": [config.profiles[0].model_copy(update={"version": 2})]}
            )
            # An older profile version keeps its score visible instead of waiting forever.
            card = list_feed(conn, config=changed)["items"][0]
            self.assertEqual(card["state"], "scored")
            self.assertEqual(card["score"], "1.00")
            self.assertTrue(card["stale_profile"])
            self.assertEqual(list_feed(conn, config=changed, category="chosen")["total"], 1)
            self.assertFalse(list_feed(conn, config=config)["items"][0]["stale_profile"])
            from job_watcher.contracts.search_settings import (
                OwnerSearchSettingsChanged,
                SearchSettings,
            )
            from job_watcher.matcher.search_settings import store_search_settings

            profile_id = config.profiles[0].id

            def settings(revision, **profile):
                return OwnerSearchSettingsChanged(
                    owner_id=config.owner_id,
                    revision=revision,
                    settings=SearchSettings.model_validate({"profiles": {profile_id: profile}}),
                    occurred_at=datetime.now(UTC),
                )

            self.assertTrue(store_search_settings(conn, settings(2, weight="0.5"), None))
            self.assertFalse(store_search_settings(conn, settings(1, active=False), None))
            card = list_feed(conn, config=config)["items"][0]
            self.assertEqual(
                (card["score"], card["raw_score"], card["weight"]), ("0.50", "1.00", "0.5")
            )
            self.assertEqual(card["category"], "rejected")
            self.assertTrue(store_search_settings(conn, settings(3, active=False), None))
            card = list_feed(conn, config=config)["items"][0]
            self.assertEqual(card["state"], "pending")
            self.assertIsNone(card["score"])
            store_search_settings(conn, settings(4), None)
            conn.execute(
                "UPDATE live_evaluations SET payload=jsonb_set(payload,'{profile_results,0,score_state}','\"insufficient\"')"
            )
            card = list_feed(conn, config=config)["items"][0]
            self.assertEqual(card["state"], "pending")
            self.assertIsNone(card["score"])

    def event(self, **changes):
        return decode_event(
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

    def processor(self):
        from job_watcher.matcher.live_processor import LiveMatcherProcessor

        config = LiveConfig.model_validate_json(
            json.dumps(live_config_data(scored_monitoring=True))
        )
        return LiveMatcherProcessor(config.profiles, config.aliases, scored=True)

    def test_received_raw_job_is_visible_before_evaluation(self):
        from job_watcher.infrastructure.inbox import persist_input
        from job_watcher.matcher.feed import list_feed, read_item

        event = self.event(text="Unstructured synthetic incoming message")
        with self.role_connection("matcher") as conn:
            persist_input(conn, "matcher", "publication.observed", encode_event(event))
            page = list_feed(conn)
            self.assertEqual(page["total"], 1)
            self.assertEqual(page["items"][0]["state"], "pending")
            self.assertIsNone(page["items"][0]["score"])
            self.assertNotIn("text", page["items"][0])
            detail = read_item(conn, page["items"][0]["id"])
            self.assertEqual(
                detail["publications"][0]["text"], "Unstructured synthetic incoming message"
            )
            conn.execute("UPDATE jobs SET state='failed' WHERE event_id=%s", (event.event_id,))
            self.assertEqual(list_feed(conn)["items"][0]["state"], "failed")

    def test_all_categories_scores_edits_and_dedup_are_visible(self):
        from job_watcher.matcher.feed import list_feed, read_item

        processor = self.processor()
        with self.role_connection("matcher") as conn:
            processor.handle(conn, self.event(text="Skills: C++"))
            processor.handle(
                conn,
                self.event(
                    external_id="102",
                    application_url="https://other.example/jobs/43",
                    text="Skills: Python",
                ),
            )
            processor.handle(
                conn,
                self.event(
                    external_id="103",
                    application_url="https://other.example/jobs/44",
                    text="Unstructured synthetic post",
                ),
            )
            page = list_feed(conn)
            self.assertEqual(page["total"], 3)
            self.assertEqual(
                {i["category"] for i in page["items"]}, {"strong", "rejected", "potential"}
            )
            self.assertEqual({i["score"] for i in page["items"]}, {"1.00", "0.00"})
            processor.handle(conn, self.event(external_id="104", text="Skills: C++"))
            self.assertEqual(list_feed(conn)["total"], 3)
            processor.handle(conn, self.event(source_revision=2, text="Skills: Python"))
            card = next(i for i in list_feed(conn)["items"] if i["source_count"] == 2)
            detail = read_item(conn, card["id"])
            self.assertGreaterEqual(len(detail["revisions"]), 2)
            self.assertEqual(detail["evaluation"]["profile_results"][0]["category"], "potential")

    def test_filters_pagination_and_arguments_are_bounded(self):
        from job_watcher.matcher.feed import list_feed

        processor = self.processor()
        with self.role_connection("matcher") as conn:
            for index in range(3):
                processor.handle(
                    conn,
                    self.event(
                        external_id=str(200 + index),
                        application_url=f"https://other.example/jobs/{200 + index}",
                        text="Skills: C++",
                    ),
                )
            first = list_feed(conn, limit=2)
            self.assertEqual((len(first["items"]), first["total"]), (2, 3))
            second = list_feed(conn, limit=2, page=1)
            self.assertFalse({i["id"] for i in first["items"]} & {i["id"] for i in second["items"]})
            processor.handle(
                conn,
                self.event(
                    external_id="999",
                    application_url="https://other.example/jobs/999",
                    text="Skills: C++",
                ),
            )
            stable = list_feed(conn, limit=2, page=1, snapshot=first["snapshot"])
            self.assertEqual([i["id"] for i in stable["items"]], [i["id"] for i in second["items"]])
            self.assertEqual(list_feed(conn, q="missing")["total"], 0)
            self.assertEqual(list_feed(conn, category="rejected")["total"], 0)
            self.assertEqual(list_feed(conn, source="missing")["total"], 0)
            for change in [
                dict(limit=1001),
                dict(page=-1),
                dict(sort="DROP TABLE jobs"),
                dict(q="x" * 501),
            ]:
                with self.subTest(change=change), self.assertRaises(ValueError):
                    list_feed(conn, **change)

    def test_v3_event_is_retained_by_bot_and_recheck_does_not_notify(self):
        from job_watcher.matcher.live_processor import recheck_profile
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor

        processor = self.processor()
        with self.role_connection("matcher") as conn:
            processor.handle(conn, self.event(text="Skills: C++"))
            body = bytes(
                conn.execute(
                    "SELECT body FROM outbox WHERE routing_key='vacancy.evaluated'"
                ).fetchone()[0]
            )
            event = decode_event(body, "vacancy.evaluated")
            self.assertEqual(event.schema_version, 3)
            recheck_profile(
                conn, list(processor.profiles), processor.profiles[0].id, 10, None, scored=True
            )
            saved = conn.execute(
                "SELECT payload FROM live_evaluations ORDER BY vacancy_version DESC LIMIT 1"
            ).fetchone()[0]
            self.assertFalse(saved["notify"])
        config = LiveConfig.model_validate_json(
            json.dumps(live_config_data(scored_monitoring=True))
        )
        with self.role_connection("telegram_bot") as conn:
            handler = LiveNotificationProcessor(config)
            handler.handle(conn, event)
            handler.handle(conn, event)
            self.assertEqual(conn.execute("SELECT count(*) FROM evaluations").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT payload_schema_version FROM evaluations").fetchone()[0], 3
            )


class RetrievalVisibilityTests(ServiceCase):
    """Actual retrieval causes are visible and distinct from AI scoring."""

    def setUp(self):
        from job_watcher.matcher.live_processor import LiveMatcherProcessor
        from tests.live_helpers import make_live_settings

        super().setUp()
        self.config = make_live_settings(
            self, "matcher", content={"enabled": True}, codex={"enabled": True}
        ).config
        self.processor = LiveMatcherProcessor(
            self.config.profiles,
            codex=self.config.codex,
            admission=self.config.admission,
            content=self.config.content,
        )

    from tests.integration import test_opportunities as _opportunities

    post = _opportunities.OpportunitiesDatabaseTests.post
    result = _opportunities.OpportunitiesDatabaseTests.result
    discovery_result = _opportunities.DiscoveryLifecycleTests.discovery_result
    apply = _opportunities.DiscoveryLifecycleTests.apply
    POST = _opportunities.DiscoveryLifecycleTests.POST
    del _opportunities

    def deliver(self, conn, payload, version=1):
        from job_watcher.contracts.events import EventEnvelope, EventEnvelopeV2

        envelope = EventEnvelopeV2 if version == 2 else EventEnvelope
        self.processor.handle(
            conn,
            envelope(
                event_id=uuid4(),
                schema_version=version,
                occurred_at=datetime(2026, 11, 3, 8, tzinfo=UTC),
                correlation_id=uuid4(),
                payload=payload,
            ),
        )

    def vacancy(self, conn, target):
        return conn.execute(
            "SELECT vacancy_id FROM description_requests WHERE target_url=%s", (target,)
        ).fetchone()[0]

    def test_network_stage_attempts_version_and_safe_target_are_visible(self):
        from job_watcher.contracts.content import DescriptionResultV2
        from job_watcher.matcher.feed import list_feed

        with self.role_connection("matcher") as conn:
            pub = self.post(
                conn,
                text="Role: C++ engineer",
                application_url=self.POST,
                candidate_urls=[self.POST],
            )
            snapshot = self.discovery_result(conn, pub, [])
            failed = DescriptionResultV2(
                **snapshot.model_dump(
                    exclude={
                        "outcome",
                        "discovery",
                        "links",
                        "error_code",
                        "retry_after",
                        "message",
                        "diagnostic_stage",
                        "diagnostic_attempts",
                    }
                ),
                outcome="failed",
                error_code="timeout",
                message="The website did not respond.",
                diagnostic_stage="connect",
                diagnostic_attempts=2,
            )
            self.deliver(conn, failed, version=2)
            card = list_feed(conn, config=self.config)["items"][0]
            view = card["retrieval"]
            self.assertEqual(
                (view["cause"], view["family"], view["stage"], view["code"], view["attempts"]),
                ("timeout", "network", "connect", "timeout", 2),
            )
            self.assertEqual(view["extractor_version"], self.config.content.extraction_fingerprint)
            self.assertEqual(view["target"], "www.linkedin.com/feed/update/urn:li:activity:123")
            self.assertEqual(view["target_url"], self.POST)
            self.assertIn("while connecting", view["label"])
            self.assertEqual(view["discovery"]["status"], "failed")
            self.assertFalse(view["retry_eligible"])

    def test_scheduled_retry_then_actual_ai_scoring(self):
        from job_watcher.contracts.content import DescriptionResult, PublicationReference
        from job_watcher.matcher.feed import list_feed, read_item

        target = "https://careers.example.test/jobs/42?ref=abc&token=SECRET"
        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text="Role: C++ engineer", application_url=target)
            raw = conn.execute(
                "SELECT request_id,payload->'publication' FROM description_requests"
            ).fetchone()
            self.deliver(
                conn,
                DescriptionResult(
                    request_id=raw[0],
                    publication=PublicationReference.model_validate(raw[1]),
                    target_url=target,
                    outcome="failed",
                    error_code="partial_response",
                    retry_after=datetime(2026, 11, 3, 9, tzinfo=UTC),
                ),
            )
            card = list_feed(conn, config=self.config)["items"][0]
            view = card["retrieval"]
            self.assertEqual((view["cause"], view["phase"]), ("scheduled_retry", "retrieval"))
            self.assertTrue(view["retry_eligible"])
            self.assertEqual(view["code"], "partial_response")
            self.assertEqual(view["target"], "careers.example.test/jobs/42")
            self.assertNotIn(
                "SECRET", json.dumps({k: v for k, v in view.items() if k != "target_url"})
            )
            self.result(conn, pub)
            detail = read_item(conn, card["id"], config=self.config)
            self.assertEqual(detail["retrieval"]["cause"], "fetched")
            self.assertEqual(detail["retrieval"]["phase"], "ai_scoring")
            self.assertTrue(detail["retrieval"]["ai_scoring"])

    def test_links_only_discovery_stale_and_removed_bindings(self):
        from job_watcher.contracts.content import DescriptionResultV2
        from job_watcher.matcher.content_repository import request_description
        from job_watcher.matcher.feed import retrieval_states

        child_url = "https://careers.example.test/jobs/42"
        with self.role_connection("matcher") as conn:
            pub = self.post(
                conn,
                text="Role: C++ engineer",
                application_url=self.POST,
                candidate_urls=[self.POST],
            )
            root = self.vacancy(conn, self.POST)
            self.apply(conn, self.discovery_result(conn, pub, [child_url]))
            child = self.vacancy(conn, child_url)
            states = retrieval_states(conn, [root, child])
            self.assertEqual(states[str(root)]["cause"], "discovery")
            self.assertEqual(states[str(root)]["discovery"]["links"], 1)
            self.assertEqual(states[str(child)]["binding"], "current")
            later = datetime(2026, 11, 3, 8, 5, tzinfo=UTC)
            request_description(conn, pub, root, self.POST, later, force=True)
            stale = self.discovery_result(conn, pub, [])
            self.deliver(
                conn,
                DescriptionResultV2(
                    **stale.model_dump(
                        exclude={
                            "outcome",
                            "discovery",
                            "links",
                            "error_code",
                            "retry_after",
                            "diagnostic_stage",
                        }
                    ),
                    outcome="failed",
                    error_code="render_required",
                    diagnostic_stage="extraction",
                ),
                version=2,
            )
            states = retrieval_states(conn, [root, child])
            self.assertEqual(states[str(root)]["cause"], "render_required")
            self.assertTrue(states[str(root)]["discovery_stale"])
            self.assertEqual(states[str(child)]["binding"], "stale")
            request_description(conn, pub, root, self.POST, later, force=True)
            self.apply(conn, self.discovery_result(conn, pub, []))
            states = retrieval_states(conn, [root, child])
            self.assertEqual(states[str(root)]["cause"], "discovery_empty")
            self.assertEqual(states[str(child)]["cause"], "removed")
            self.assertEqual(states[str(child)]["binding"], "removed")
