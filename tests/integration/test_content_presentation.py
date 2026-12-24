from datetime import timedelta
import json

from job_watcher.matcher.live_processor import LiveMatcherProcessor
from tests.integration.support import ServiceCase
from tests.integration import test_opportunities as opportunities
from tests.live_helpers import make_live_settings

NOW = opportunities.NOW
FULL = opportunities.FULL
URL = opportunities.URL


class ContentPresentationTests(ServiceCase):
    result = opportunities.OpportunitiesDatabaseTests.result
    complete = opportunities.OpportunitiesDatabaseTests.complete

    def test_preview_uses_assessed_original_body_and_exact_job_link(self):
        from job_watcher.contracts.events import decode_event
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor
        from job_watcher.telegram_bot.digests import EVALUATION
        from job_watcher.telegram_bot.rendering import render_live_notification

        body = "Technical Lead\nExampleCo\nWork arrangement: remote\nRequirements: C++"
        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub, text=body)
            self.complete(conn)
            route, raw = conn.execute(
                "SELECT routing_key,body FROM outbox WHERE routing_key='vacancy.evaluated'"
            ).fetchone()
            event = decode_event(bytes(raw), route)
            self.assertEqual(event.schema_version, 8)
            self.assertEqual(event.payload.preview.role.value, "Technical Lead")
            self.assertEqual(event.payload.preview.company.value, "ExampleCo")
            self.assertEqual(event.payload.application_url, URL)
            self.assertIsNone(event.payload.facts.role)
            self.assertIn("ExampleCo", render_live_notification(event.payload, "UTC"))
        with self.role_connection("telegram_bot") as conn:
            LiveNotificationProcessor(self.config).handle(conn, event)
            stored, version = conn.execute(
                "SELECT payload,payload_schema_version FROM evaluations"
            ).fetchone()
            self.assertEqual(version, 8)
            self.assertEqual(
                EVALUATION.validate_json(json.dumps(stored)).preview.company.value, "ExampleCo"
            )

    def test_model_display_quotes_name_an_unlabelled_employer_on_the_card(self):
        from job_watcher.contracts.events import decode_event
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch
        from job_watcher.telegram_bot.rendering import render_live_notification
        from tests.unit.test_semantic import answer

        body = "#jobs\n1С Гейм Студиос\nПрограммист игрового AI\nRequirements: C++"
        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub, text=body)
            batch = claim_batch(conn, self.config, NOW + timedelta(days=1))
            display = {"role": "Программист игрового AI", "company": "1С Гейм Студиос"}
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {
                    "items": [
                        {**answer(x["id"]), "kind": "evaluated", "display": display}
                        for x in batch["items"]
                    ]
                },
                {"input_tokens": 100, "output_tokens": 50},
                NOW + timedelta(days=1, seconds=1),
            )
            self.assertEqual(
                conn.execute("SELECT display FROM codex_display").fetchone()[0], display
            )
            route, raw = conn.execute(
                "SELECT routing_key,body FROM outbox WHERE routing_key='vacancy.evaluated'"
            ).fetchone()
            preview = decode_event(bytes(raw), route).payload.preview
            self.assertEqual(preview.extractor_version, "job-card-v2")
            self.assertEqual(preview.company.value, "1С Гейм Студиос")
            self.assertEqual(body[preview.role.start : preview.role.end], preview.role.value)
            card = render_live_notification(decode_event(bytes(raw), route).payload, "UTC")
            self.assertTrue(card.startswith("<b>Программист игрового AI</b>\n<b>1С Гейм"))

    def test_partial_description_cannot_erase_confirmed_eligibility_failure(self):
        from job_watcher.contracts.semantic import SemanticMatchResult
        from job_watcher.matcher.semantic import validate_results
        from job_watcher.matcher.semantic_repository import install_result
        from tests.unit.test_semantic import answer
        from job_watcher.domain.routing import route_results

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub, outcome="failed")
            ident, key = conn.execute("SELECT vacancy_id,cache_key FROM codex_jobs").fetchone()
            values, _ = validate_results(
                {"items": [answer()]},
                [{"id": "a", "text": FULL}],
                self.config.profiles,
                self.config.codex,
            )
            blocked = values["a"][0].model_copy(
                update={
                    "eligibility": "failed",
                    "category": "rejected",
                    "violated": ["Explicit incompatible hiring restriction."],
                }
            )
            self.assertIsInstance(blocked, SemanticMatchResult)
            install_result(conn, ident, key, [blocked], self.config.profiles, NOW, False)
            payload = conn.execute("SELECT payload FROM live_evaluations").fetchone()[0]
            self.assertEqual(payload["profile_results"][0]["eligibility"], "failed")
            self.assertEqual(
                route_results(payload["profile_results"], self.config.match_thresholds), "rejected"
            )

    def test_feed_filters_reject_known_blocker_despite_high_fit_and_partial_body(self):
        from decimal import Decimal
        from job_watcher.matcher.semantic import validate_results
        from job_watcher.matcher.semantic_repository import install_result
        from job_watcher.matcher.feed import list_feed
        from tests.unit.test_semantic import answer

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub, outcome="failed")
            ident, key = conn.execute("SELECT vacancy_id,cache_key FROM codex_jobs").fetchone()
            values, _ = validate_results(
                {"items": [answer()]},
                [{"id": "a", "text": FULL}],
                self.config.profiles,
                self.config.codex,
            )
            blocked = values["a"][0].model_copy(
                update={
                    "score": Decimal("0.98"),
                    "eligibility": "passed",
                    "category": "rejected",
                    "violated": ["required: compensation at_least"],
                }
            )
            install_result(conn, ident, key, [blocked], self.config.profiles, NOW, False)
            conn.execute("UPDATE codex_jobs SET state='succeeded'")
            self.assertEqual(list_feed(conn, config=self.config, category="chosen")["total"], 0)
            rejected = list_feed(conn, config=self.config, category="rejected")
            self.assertEqual(rejected["total"], 1)
            self.assertEqual(rejected["items"][0]["category"], "rejected")

    def post(self, conn, **values):
        publication = opportunities.OpportunitiesDatabaseTests.post(self, conn, **values)
        # Reports use the fixture clock; server-default receipt times must use
        # that same clock rather than drifting outside the report window.
        conn.execute("UPDATE monitor_publications SET received_at=%s", (NOW,))
        return publication

    def setUp(self):
        super().setUp()
        self.config = make_live_settings(
            self,
            "matcher",
            content={"enabled": True},
            codex={"enabled": True},
            match_thresholds={"soft": "0.55", "hard": "0.82"},
        ).config
        self.processor = LiveMatcherProcessor(
            self.config.profiles,
            codex=self.config.codex,
            admission=self.config.admission,
            content=self.config.content,
        )

    def test_partial_evaluation_has_explicit_new_wire_and_survives_bot_digest_parsing(self):
        from job_watcher.contracts.events import decode_event
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor
        from job_watcher.telegram_bot.digests import EVALUATION

        with self.role_connection("matcher") as conn:
            p = self.post(conn, text=FULL)
            self.result(conn, p, outcome="failed")
            self.complete(conn)
            route, body = conn.execute(
                "SELECT routing_key,body FROM outbox WHERE routing_key='vacancy.evaluated'"
            ).fetchone()
            event = decode_event(bytes(body), route)
            self.assertEqual(event.schema_version, 8)
            self.assertEqual(event.payload.profile_results[0].content_quality, "post_fallback")
        with self.role_connection("telegram_bot") as conn:
            LiveNotificationProcessor(self.config).handle(conn, event)
            raw = conn.execute("SELECT payload FROM evaluations").fetchone()[0]
            self.assertEqual(
                EVALUATION.validate_json(json.dumps(raw)).profile_results[0].content_quality,
                "post_fallback",
            )

    def test_feed_details_explain_retrieval_failure_and_preserve_links(self):
        from job_watcher.matcher.feed import list_feed, read_item

        with self.role_connection("matcher") as conn:
            p = self.post(conn, text=FULL)
            self.result(conn, p, outcome="failed")
            self.complete(conn)
            card = list_feed(conn, config=self.config)["items"][0]
            self.assertTrue(card["partial_content"])
            self.assertEqual(card["retrieval"]["error_code"], "access_denied")
            detail = read_item(conn, card["id"], config=self.config)
            self.assertIn(URL, detail["source_links"])
            self.assertIn(p.publication_url, detail["source_links"])
            self.assertIn("denied", detail["retrieval"]["message"])

    def test_digest_does_not_double_job_yield_or_matching_tokens(self):
        from job_watcher.matcher.source_statistics import source_statistics

        with self.role_connection("matcher") as conn:
            p = self.post(conn, text=FULL)
            self.result(conn, p)
            self.complete(conn)
            self.post(
                conn,
                external_id="200",
                publication_url="https://t.me/example/200",
                text="Job digest: C++ jobs",
                application_url=None,
                candidate_urls=[URL, "https://careers.example.test/jobs/99"],
            )
            stats = source_statistics(conn, self.config, NOW + timedelta(days=2), minimum_sample=1)
            value = next(x for x in stats["sources"] if x["source_id"] == "allowed")
            self.assertEqual(value["raw_posts"], 2)
            self.assertEqual(value["unique_jobs"], 2)
            self.assertEqual(value["settled"], 1)
            self.assertEqual(value["useful"], 1)
            self.assertEqual(stats["matching_usage"]["actual_tokens"], 150)

    def test_partial_fallback_is_unsettled_for_source_ranking(self):
        from job_watcher.matcher.source_statistics import source_statistics

        with self.role_connection("matcher") as conn:
            p = self.post(conn, text=FULL)
            self.result(conn, p, outcome="failed")
            self.complete(conn)
            value = source_statistics(conn, self.config, NOW + timedelta(days=2), minimum_sample=1)[
                "sources"
            ][0]
            self.assertEqual(value["partial_content"], 1)
            self.assertEqual(value["settled"], 0)
            self.assertEqual(value["rank_state"], "insufficient_sample")

    def test_short_ad_can_use_compact_ai_screening_without_a_fake_partial_match(self):
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch
        from job_watcher.matcher.source_statistics import source_statistics

        with self.role_connection("matcher") as conn:
            text = "Join our salary negotiation course this weekend."
            self.post(conn, text=text, application_url=None)
            batch = claim_batch(conn, self.config, NOW + timedelta(days=1))
            result = complete_batch(
                conn,
                self.config,
                batch["token"],
                {
                    "items": [
                        {
                            "id": batch["items"][0]["id"],
                            "kind": "screened_out",
                            "reason": "not_a_vacancy",
                            "evidence": text,
                            "profile_ids": [self.config.profiles[0].id],
                        }
                    ]
                },
                {"input_tokens": 30, "output_tokens": 10},
                NOW + timedelta(days=1, seconds=1),
            )
            self.assertEqual(result["completed"], 1)
            self.assertEqual(
                conn.execute("SELECT state FROM codex_jobs").fetchone()[0], "screened_out"
            )
            value = source_statistics(conn, self.config, NOW + timedelta(days=2), minimum_sample=1)[
                "sources"
            ][0]
            self.assertEqual(value["settled"], 1)
            self.assertEqual(value["useful"], 0)

    def test_structural_triage_tokens_are_attributed_to_the_source(self):
        from job_watcher.matcher.post_segmentation import claim_segmentation
        from job_watcher.matcher.semantic_repository import complete_batch
        from job_watcher.matcher.source_statistics import source_statistics

        with self.role_connection("matcher") as conn:
            text = "Multiple jobs in different teams: C++ engineer; Unity artist."
            self.post(conn, text=text, application_url=None)
            batch = claim_segmentation(conn, self.config, NOW)
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {"classification": "uncertain", "spans": []},
                {"input_tokens": 70, "output_tokens": 20},
                NOW + timedelta(seconds=1),
            )
            stats = source_statistics(conn, self.config, NOW + timedelta(days=2))
            value = stats["sources"][0]
            self.assertEqual(value["raw_posts"], 1)
            self.assertEqual(value["unique_jobs"], 0)
            self.assertEqual(value["triage_uncertain"], 1)
            self.assertEqual(value["estimated_tokens"], 90)
            self.assertEqual(stats["matching_usage"]["actual_tokens"], 90)

    def test_full_retrieval_upgrades_identical_fallback_without_another_ai_call(self):
        from job_watcher.matcher.content_repository import request_description
        from job_watcher.matcher.repository import current_observations
        from job_watcher.matcher.semantic_repository import claim_batch

        with self.role_connection("matcher") as conn:
            p = self.post(conn, text=FULL)
            self.result(conn, p, outcome="failed")
            self.complete(conn)
            ident = conn.execute("SELECT vacancy_id FROM vacancies").fetchone()[0]
            current = current_observations(conn, ident)[0]
            request_description(
                conn, current, ident, URL, NOW + timedelta(days=1, seconds=2), force=True
            )
            self.result(conn, p, text=FULL)
            raw = conn.execute(
                "SELECT payload FROM live_evaluations ORDER BY vacancy_version DESC LIMIT 1"
            ).fetchone()[0]
            self.assertEqual(raw["profile_results"][0]["content_quality"], "complete")
            self.assertIsNone(claim_batch(conn, self.config, NOW + timedelta(days=2)))
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.application-context.ready'"
                ).fetchone()[0],
                1,
            )

    def test_hirify_alias_collapse_settles_existing_conflict_from_cache(self):
        from job_watcher.contracts.semantic import ApiVacancyContent
        from job_watcher.matcher.semantic_repository import accept_content, claim_batch
        from job_watcher.matcher.content_jobs import enqueue_current_content

        with self.role_connection("matcher") as conn:
            url = "https://hirify.me/jobs/123-new-title"
            alias = "https://hirify.me/jobs/123-old-title"
            accept_content(
                conn,
                ApiVacancyContent(
                    application_url=url, text="Cached C++ description", fetched_at=NOW
                ),
                self.config.profiles,
                self.config.codex,
                NOW,
            )
            self.post(conn, text=FULL, application_url=url, candidate_urls=[alias])
            self.complete(conn)
            ident, version = conn.execute(
                "SELECT vacancy_id,current_version FROM vacancies"
            ).fetchone()
            job = conn.execute("SELECT job_id FROM current_content_jobs").fetchone()[0]
            conn.execute("INSERT INTO current_content_jobs VALUES(%s,%s,%s)", (ident, alias, job))
            conn.execute(
                "UPDATE live_evaluations SET input_fingerprint='legacy-conflict' WHERE vacancy_id=%s",
                (ident,),
            )
            enqueue_current_content(
                conn,
                ident,
                self.config.profiles,
                self.config.codex,
                NOW + timedelta(days=1, seconds=2),
                refresh_policy=False,
                content=self.config.content,
            )
            self.assertEqual(
                conn.execute("SELECT current_version FROM vacancies").fetchone()[0], version + 1
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM current_content_jobs").fetchone()[0], 1
            )
            self.assertIsNone(claim_batch(conn, self.config, NOW + timedelta(days=2)))
