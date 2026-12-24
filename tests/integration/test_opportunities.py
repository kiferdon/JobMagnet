from datetime import UTC, datetime, timedelta
import json
from uuid import UUID, uuid4

from job_watcher.contracts.content import (
    DescriptionResult,
    DescriptionResultV2,
    PublicationReference,
    VacancyContent,
)
from job_watcher.contracts.events import EventEnvelope, EventEnvelopeV2
from job_watcher.contracts.live import PublicationV2
from job_watcher.matcher.live_processor import LiveMatcherProcessor
from tests.integration.support import ServiceCase
from tests.live_helpers import live_publication_data, make_live_settings
from tests.unit.test_semantic import answer

NOW = datetime(2026, 11, 3, 8, tzinfo=UTC)
URL = "https://careers.example.test/jobs/42"
FULL = "We are hiring a C++ developer. Requirements: C++ experience. Responsibilities: build engines. Remote work. Apply to @recruiter."


class OpportunitiesDatabaseTests(ServiceCase):
    def setUp(self):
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

    def post(self, conn, **changes):
        pub = PublicationV2.model_validate_json(json.dumps(live_publication_data(**changes)))
        event = EventEnvelopeV2(
            event_id=uuid4(), schema_version=2, occurred_at=NOW, correlation_id=uuid4(), payload=pub
        )
        self.processor.handle(conn, event)
        return pub

    def result(self, conn, pub, *, text="Full original C++ job description", outcome="fetched"):
        raw = conn.execute(
            "SELECT request_id,target_url,payload->'publication' FROM description_requests WHERE source_id=%s AND external_id=%s ORDER BY source_revision DESC LIMIT 1",
            (pub.source_id, pub.external_id),
        ).fetchone()
        result = DescriptionResult(
            request_id=raw[0],
            publication=PublicationReference.model_validate(raw[2]),
            target_url=raw[1],
            outcome=outcome,
            **(
                {
                    "content": VacancyContent(
                        origin="original_page", key=raw[1], text=text, fetched_at=NOW
                    )
                }
                if outcome == "fetched"
                else {
                    "error_code": "access_denied",
                    "message": "The website denied access.",
                    "http_status": 403,
                }
            ),
        )
        self.processor.handle(
            conn,
            EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=result,
            ),
        )
        return result

    def complete(self, conn):
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch

        batch = claim_batch(conn, self.config, NOW + timedelta(days=1))
        self.assertIsNotNone(batch)
        return complete_batch(
            conn,
            self.config,
            batch["token"],
            {"items": [answer(x["id"]) for x in batch["items"]]},
            {"input_tokens": 100, "output_tokens": 50},
            NOW + timedelta(days=1, seconds=1),
        )

    def test_telegram_text_is_queued_without_an_extra_classifier_or_fake_api(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL, application_url=None)
            row = conn.execute("SELECT state,text_body,content_url FROM codex_jobs").fetchone()
            self.assertEqual(row, ("pending", FULL, "telegram:allowed:101"))
            self.assertEqual(
                conn.execute("SELECT count(*) FROM description_requests").fetchone()[0], 0
            )
            self.complete(conn)
            ctx = conn.execute(
                "SELECT content_metadata->>'origin' FROM codex_job_context"
            ).fetchone()
            self.assertEqual(ctx[0], "telegram_post")

    def test_linked_job_waits_for_full_description_then_repeated_digest_reuses_result(self):
        from job_watcher.matcher.semantic_repository import claim_batch
        from job_watcher.matcher.feed import list_feed

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.assertEqual(
                conn.execute("SELECT state FROM codex_jobs").fetchone()[0], "waiting_content"
            )
            self.result(conn, pub)
            self.complete(conn)
            before = conn.execute("SELECT count(*) FROM live_evaluations").fetchone()[0]
            self.post(
                conn,
                external_id="200",
                publication_url="https://t.me/example/200",
                application_url=None,
                candidate_urls=[URL + "?utm_source=digest", "https://careers.example.test/jobs/99"],
                text="Job digest: two developer roles",
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM vacancies").fetchone()[0], 2)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM description_requests").fetchone()[0], 2
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='succeeded'").fetchone()[
                    0
                ],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM live_evaluations").fetchone()[0], before
            )
            self.assertIsNone(claim_batch(conn, self.config, NOW + timedelta(days=2)))
            cards = list_feed(conn)["items"]
            self.assertEqual(len(cards), 2)
            self.assertTrue(all("Job digest: two" not in (x.get("role") or "") for x in cards))

    def test_numeric_post_reference_reuses_known_job_but_contact_links_do_not_fetch(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL, application_url=None)
            self.complete(conn)
            self.post(
                conn,
                external_id="200",
                publication_url="https://t.me/example/200",
                application_url=None,
                candidate_urls=["https://t.me/example/101", "https://t.me/some_recruiter"],
                text="Job digest: C++ engineer",
            )
            self.assertEqual(conn.execute("SELECT count(*) FROM vacancies").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM description_requests").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='succeeded'").fetchone()[
                    0
                ],
                1,
            )

    def test_digest_child_removal_fences_old_fetch_and_keeps_independent_source(self):
        with self.role_connection("matcher") as conn:
            self.post(
                conn,
                external_id="200",
                application_url=None,
                candidate_urls=[URL, "https://careers.example.test/jobs/99"],
                text="Job digest: C++ developer roles",
            )
            request = conn.execute(
                "SELECT payload FROM description_requests WHERE target_url=%s", (URL,)
            ).fetchone()[0]
            self.post(
                conn, external_id="201", publication_url="https://t.me/another/201", text=FULL
            )
            self.post(
                conn,
                external_id="200",
                source_revision=2,
                application_url=None,
                candidate_urls=["https://careers.example.test/jobs/99"],
                text="Only this job remains",
            )
            from job_watcher.contracts.content import DescriptionRequest

            old = DescriptionRequest.model_validate_json(json.dumps(request))
            value = DescriptionResult(
                request_id=old.request_id,
                publication=old.publication,
                target_url=old.target_url,
                outcome="fetched",
                content=VacancyContent(
                    origin="original_page", key=URL, text="Obsolete role", fetched_at=NOW
                ),
            )
            self.processor.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=value,
                ),
            )
            self.assertIsNone(
                conn.execute(
                    "SELECT text_body FROM vacancy_descriptions WHERE content_key=%s", (URL,)
                ).fetchone()
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM opportunity_links WHERE active AND content_key=%s", (URL,)
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT state FROM description_requests WHERE request_id=%s", (old.request_id,)
                ).fetchone()[0],
                "superseded",
            )
            self.post(
                conn,
                external_id="200",
                source_revision=1,
                application_url=None,
                candidate_urls=[URL, "https://careers.example.test/jobs/99"],
                text="Job digest: C++ developer roles",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM opportunity_links WHERE active AND content_key=%s", (URL,)
                ).fetchone()[0],
                1,
            )

    def test_clear_text_multi_roles_are_separate_without_merging_and_no_job_is_dropped(self):
        with self.role_connection("matcher") as conn:
            text = "Position: C++ Engineer\nRequirements: C++\nRemote work\nPosition: Unity Artist\nRequirements: Unity\nRemote work"
            self.post(conn, application_url=None, text=text)
            rows = conn.execute("SELECT text_body FROM codex_jobs ORDER BY text_body").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(("C++ Engineer" in x[0]) != ("Unity Artist" in x[0]) for x in rows))
            self.assertEqual(conn.execute("SELECT count(*) FROM vacancies").fetchone()[0], 2)
            urls = [f"https://careers.example.test/jobs/{n}" for n in range(125)]
            self.post(
                conn,
                external_id="999",
                application_url=None,
                text="Job digest",
                candidate_urls=urls,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM opportunity_links WHERE parent_external_id='999' AND active"
                ).fetchone()[0],
                125,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM description_requests").fetchone()[0], 125
            )

    def test_failed_link_uses_informative_post_as_potential_and_never_cv_context(self):
        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub, outcome="failed")
            self.complete(conn)
            row = conn.execute(
                "SELECT payload->'profile_results' FROM live_evaluations ORDER BY vacancy_version DESC LIMIT 1"
            ).fetchone()[0][0]
            self.assertEqual(row["category"], "potential")
            self.assertEqual(row["eligibility"], "unknown")
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM outbox WHERE routing_key='vacancy.application-context.ready'"
                ).fetchone()[0],
                0,
            )

    def test_short_unknown_post_is_not_locally_rejected(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, application_url=None, text="Ищем C++ разработчика. Пишите @recruiter")
            self.assertEqual(conn.execute("SELECT state FROM codex_jobs").fetchone()[0], "pending")
            self.assertEqual(
                conn.execute("SELECT quality FROM vacancy_descriptions").fetchone()[0], "fragment"
            )

    def test_content_mode_off_keeps_legacy_waiting_content_behavior(self):
        from job_watcher.config_content import ContentSettings

        self.processor = LiveMatcherProcessor(
            self.config.profiles, codex=self.config.codex, content=ContentSettings()
        )
        with self.role_connection("matcher") as conn:
            self.post(conn, application_url=None, text=FULL)
            self.assertEqual(
                conn.execute("SELECT state FROM codex_jobs").fetchone()[0], "waiting_content"
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM vacancy_descriptions").fetchone()[0], 0
            )

    def test_ambiguous_multi_post_uses_one_budgeted_triage_and_validated_exact_spans(self):
        from job_watcher.matcher.post_segmentation import claim_segmentation
        from job_watcher.matcher.semantic_repository import complete_batch

        with self.role_connection("matcher") as conn:
            text = "Multiple roles in different teams: C++ developer; Unity artist."
            self.post(conn, application_url=None, text=text)
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_jobs").fetchone()[0], 0)
            batch = claim_segmentation(conn, self.config, NOW)
            self.assertIsNotNone(batch)
            cut = text.index("Unity")
            outcome = complete_batch(
                conn,
                self.config,
                batch["token"],
                {
                    "classification": "multiple",
                    "spans": [{"start": 0, "end": cut}, {"start": cut, "end": len(text)}],
                },
                {"input_tokens": 50, "output_tokens": 20},
                NOW + timedelta(seconds=1),
            )
            self.assertEqual(outcome["completed"], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM codex_jobs").fetchone()[0], 2)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM codex_batches WHERE purpose='post_triage'"
                ).fetchone()[0],
                1,
            )

    def test_older_triage_cannot_revive_children_after_parent_edit(self):
        from job_watcher.matcher.post_segmentation import claim_segmentation
        from job_watcher.matcher.semantic_repository import complete_batch

        with self.role_connection("matcher") as conn:
            text = "Multiple jobs for different teams: C++ developer; Unity artist."
            self.post(conn, application_url=None, text=text)
            batch = claim_segmentation(conn, self.config, NOW)
            self.post(conn, source_revision=2, application_url=None, text=FULL)
            complete_batch(
                conn,
                self.config,
                batch["token"],
                {"classification": "single", "spans": [{"start": 0, "end": len(text)}]},
                {"input_tokens": 50, "output_tokens": 20},
                NOW + timedelta(seconds=1),
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM opportunity_links WHERE active").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT text_body FROM codex_jobs WHERE state='pending'").fetchone()[
                    0
                ],
                FULL,
            )

    def test_exact_direct_linkedin_result_flows_from_reader_to_matcher_idempotently(self):
        from job_watcher.config_content import ContentSettings
        from job_watcher.contracts.events import decode_event
        from job_watcher.web_reader.original_processor import OriginalProcessor
        from tests.integration.test_original_processor import Fetcher
        from tests.unit.test_readable_job_pages import POST, card

        with self.role_connection("matcher") as conn:
            self.post(
                conn,
                text="Hiring C++ engineer. Full details at original link.",
                application_url=POST,
            )
            body = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='vacancy.description.requested'"
            ).fetchone()[0]
            event = decode_event(bytes(body), "vacancy.description.requested")
        fetcher = Fetcher(
            body=card(extra='<section class="comments">Comment poison</section>').encode()
        )
        reader = OriginalProcessor(
            ContentSettings(enabled=True, host_interval_seconds=0),
            fetcher=fetcher,
            clock=lambda: NOW,
        )
        with self.role_connection("web_reader") as conn:
            reader.handle(conn, event)
            raw_result = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='vacancy.description.resolved'"
            ).fetchone()[0]
            resolved = decode_event(bytes(raw_result), "vacancy.description.resolved")
        with self.role_connection("matcher") as conn:
            self.processor.handle(conn, resolved)
            self.processor.handle(conn, resolved)
            stored = conn.execute(
                "SELECT content_key,text_body,content_sha256,quality,metadata FROM vacancy_descriptions WHERE origin='original_page'"
            ).fetchone()
            self.assertEqual(
                stored[:4],
                (
                    POST,
                    resolved.payload.content.text,
                    resolved.payload.content.content_sha256,
                    "complete",
                ),
            )
            self.assertEqual(stored[4]["adapter"], "linkedin_post")
            self.assertNotIn("Comment poison", stored[1])
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM vacancy_descriptions WHERE origin='original_page'"
                ).fetchone()[0],
                1,
            )
            aliases = {row[0] for row in conn.execute("SELECT alias_url FROM content_url_aliases")}
            self.assertLessEqual(aliases, {POST})

    def test_preview_refusal_from_reader_never_installs_complete_content_or_cv_context(self):
        from tests.unit.test_readable_job_pages import DESCRIPTION, POST, card

        preview = (
            DESCRIPTION
            + "<p>This is only a preview. The rest of the job description is available after login.</p>"
        )
        self.assert_reader_refusal_without_cv_context(POST, card(preview).encode())

    def test_outer_generic_continuation_veto_reaches_matcher_without_cv_context(self):
        from tests.unit.test_readable_job_pages import DESCRIPTION

        preview = (
            "<main><article>"
            + DESCRIPTION
            + "</article><p>This is only a preview. The rest of the job description is available after login.</p></main>"
        )
        self.assert_reader_refusal_without_cv_context(
            "https://example.org/opportunity/42", preview.encode()
        )

    def assert_reader_refusal_without_cv_context(self, target, body):
        from job_watcher.config_content import ContentSettings
        from job_watcher.contracts.events import decode_event
        from job_watcher.web_reader.original_processor import OriginalProcessor
        from tests.integration.test_original_processor import Fetcher

        with self.role_connection("matcher") as conn:
            self.post(
                conn,
                text="Hiring C++ engineer. Full details at original link.",
                application_url=target,
            )
            body = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='vacancy.description.requested'"
            ).fetchone()[0]
            event = decode_event(bytes(body), "vacancy.description.requested")
        reader = OriginalProcessor(
            ContentSettings(enabled=True, host_interval_seconds=0),
            fetcher=Fetcher(body=body),
            clock=lambda: NOW,
        )
        with self.role_connection("web_reader") as conn:
            reader.handle(conn, event)
            raw_result = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='vacancy.description.resolved'"
            ).fetchone()[0]
            resolved = decode_event(bytes(raw_result), "vacancy.description.resolved")
            self.assertEqual(
                (resolved.payload.outcome, resolved.payload.error_code, resolved.payload.content),
                ("failed", "missing_description", None),
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM original_fetch_cache").fetchone()[0], 0
            )
        with self.role_connection("matcher") as conn:
            self.processor.handle(conn, resolved)
            self.processor.handle(conn, resolved)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM vacancy_descriptions WHERE origin='original_page'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='pending'").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM application_source_versions WHERE content_metadata->>'origin'='original_page'"
                ).fetchone()[0],
                0,
            )

    def test_legacy_linkedin_listing_expands_external_original_without_alias_or_post_fallback(self):
        from job_watcher.web_reader.job_pages import extract_job_page
        from tests.unit.test_readable_job_pages import POST, card

        external = "https://studio.example/requisition/42"
        page = extract_job_page(POST, card(extra=f'<a href="{external}">Apply</a>'))
        with self.role_connection("matcher") as conn:
            self.post(
                conn,
                text="Hiring C++ engineer. Full details at original link.",
                application_url=POST,
            )
            # Seed the retained v1 slot, as produced before discovery generations.
            conn.execute(
                "UPDATE description_requests SET retrieval_generation=0,payload=payload-'retrieval_generation'-'extraction_version'"
            )
            conn.execute("DELETE FROM link_discovery_heads")
            raw = conn.execute("SELECT payload FROM description_requests").fetchone()[0]
            result = DescriptionResult(
                request_id=UUID(raw["request_id"]),
                publication=raw["publication"],
                target_url=POST,
                outcome="listing",
                links=list(page.candidate_links),
            )
            event = EventEnvelope(
                event_id=uuid4(),
                schema_version=1,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=result,
            )
            self.processor.handle(conn, event)
            self.processor.handle(conn, event)
            self.assertEqual(
                {
                    row[0]
                    for row in conn.execute(
                        "SELECT content_key FROM opportunity_links WHERE active"
                    )
                },
                {external},
            )
            raw = conn.execute(
                "SELECT payload FROM description_requests WHERE target_url=%s", (external,)
            ).fetchone()[0]
            failed = DescriptionResult(
                request_id=UUID(raw["request_id"]),
                publication=raw["publication"],
                target_url=external,
                outcome="failed",
                error_code="access_denied",
                http_status=403,
                message="The website denied access.",
            )
            self.processor.handle(
                conn, event.model_copy(update={"event_id": uuid4(), "payload": failed})
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM vacancy_descriptions WHERE origin='original_page'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM content_url_aliases").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='pending'").fetchone()[0],
                0,
            )

    def test_verified_redirect_alias_reuses_job_identity_and_complete_content(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            raw = conn.execute("SELECT payload FROM description_requests").fetchone()[0]
            final = "https://employer.example.test/jobs/42"
            result = DescriptionResult(
                request_id=UUID(raw["request_id"]),
                publication=raw["publication"],
                target_url=URL,
                outcome="fetched",
                redirects=[final],
                content=VacancyContent(
                    origin="original_page", key=final, text="Full canonical job", fetched_at=NOW
                ),
            )
            self.processor.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=result,
                ),
            )
            self.post(conn, external_id="202", application_url=final, text="C++ role repost")
            self.assertEqual(conn.execute("SELECT count(*) FROM vacancies").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM description_requests").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM current_content_jobs").fetchone()[0], 1
            )

    def test_removed_only_child_invalidates_in_flight_ai_and_is_absent_from_feed(self):
        from job_watcher.matcher.semantic_repository import claim_batch, complete_batch
        from job_watcher.matcher.feed import list_feed

        with self.role_connection("matcher") as conn:
            self.post(
                conn,
                application_url=None,
                text="Position: C++ engineer\nRequirements C++\nPosition: Unity artist\nRequirements Unity",
            )
            batch = claim_batch(conn, self.config, NOW + timedelta(days=1))
            self.post(conn, source_revision=2, application_url=None, text="")
            outcome = complete_batch(
                conn,
                self.config,
                batch["token"],
                {"items": [answer(x["id"]) for x in batch["items"]]},
                {"input_tokens": 50, "output_tokens": 10},
                NOW + timedelta(days=1, seconds=1),
            )
            self.assertEqual(outcome["completed"], 0)
            self.assertFalse(any(x["state"] == "scored" for x in list_feed(conn)["items"]))
            self.assertEqual(conn.execute("SELECT count(*) FROM live_evaluations").fetchone()[0], 0)

    def test_linked_listing_expands_every_new_job_and_does_not_leave_a_fake_parent(self):
        with self.role_connection("matcher") as conn:
            self.post(conn, text="Job digest with original listings")
            raw = conn.execute("SELECT payload FROM description_requests").fetchone()[0]
            links = ["https://employer.example.test/jobs/1", "https://employer.example.test/jobs/2"]
            result = DescriptionResult.model_validate_json(
                json.dumps(
                    dict(
                        request_id=raw["request_id"],
                        publication=raw["publication"],
                        target_url=raw["target_url"],
                        outcome="listing",
                        links=links,
                    )
                )
            )
            self.processor.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=result,
                ),
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM opportunity_links WHERE active").fetchone()[0], 2
            )
            self.assertEqual(
                {
                    r[0]
                    for r in conn.execute("SELECT content_key FROM opportunity_links WHERE active")
                },
                set(links),
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM description_requests WHERE state='pending'"
                ).fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM codex_jobs WHERE state IN ('pending','waiting_content')"
                ).fetchone()[0],
                2,
            )

    def test_single_external_link_resolved_through_a_telegram_reference_is_revisioned_locally(self):
        with self.role_connection("matcher") as conn:
            post = self.post(
                conn,
                application_url=None,
                text="C++ vacancy",
                candidate_urls=["https://t.me/example/999"],
            )
            raw = conn.execute("SELECT payload FROM description_requests").fetchone()[0]
            result = DescriptionResult.model_validate_json(
                json.dumps(
                    dict(
                        request_id=raw["request_id"],
                        publication=raw["publication"],
                        target_url=raw["target_url"],
                        outcome="listing",
                        links=[URL],
                    )
                )
            )
            self.processor.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=result,
                ),
            )
            self.assertEqual(
                conn.execute("SELECT content_key FROM opportunity_links WHERE active").fetchone()[
                    0
                ],
                URL,
            )
            self.assertEqual(
                conn.execute("SELECT source_revision FROM source_post_heads").fetchone()[0],
                post.source_revision,
            )
            self.assertEqual(
                conn.execute("SELECT source_revision FROM observation_heads").fetchone()[0], 2
            )
            # A loop back to the source reference cannot enqueue another traversal.
            raw = conn.execute(
                "SELECT payload FROM description_requests WHERE state='pending'"
            ).fetchone()[0]
            loop = DescriptionResult.model_validate_json(
                json.dumps(
                    dict(
                        request_id=raw["request_id"],
                        publication=raw["publication"],
                        target_url=raw["target_url"],
                        outcome="listing",
                        links=["https://t.me/example/999"],
                    )
                )
            )
            self.processor.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=loop,
                ),
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM description_requests WHERE state='pending'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM opportunity_links WHERE active").fetchone()[0], 0
            )

    def test_retained_discovery_is_paged_idempotent_and_suppresses_old_urgent_alerts(self):
        from job_watcher.matcher.opportunities import discover_retained
        from job_watcher.matcher.feed import capture_receipt
        from types import SimpleNamespace

        with self.role_connection("matcher") as conn:
            for number in range(3):
                pub = PublicationV2.model_validate_json(
                    json.dumps(
                        live_publication_data(
                            external_id=str(number + 500), text=FULL, application_url=None
                        )
                    )
                )
                capture_receipt(conn, SimpleNamespace(payload=pub, event_id=uuid4()))
            page = discover_retained(conn, self.config, NOW, limit=2)
            self.assertEqual(page["examined"], 2)
            self.assertFalse(page["complete"])
            page = discover_retained(conn, self.config, NOW, limit=2, after=page["next_after"])
            self.assertEqual(page["examined"], 1)
            self.assertTrue(page["complete"])
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE notify").fetchone()[0], 0
            )
            self.assertEqual(discover_retained(conn, self.config, NOW, limit=2)["examined"], 0)

    def test_manual_reprocess_retries_a_failed_link_and_recheck_keeps_general_content(self):
        from job_watcher.matcher.admission_repository import reprocess_publication
        from job_watcher.matcher.live_processor import recheck_profile

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub, outcome="failed")
            old = conn.execute("SELECT request_id FROM description_requests").fetchone()[0]
            reprocess_publication(
                conn, self.config, pub.source_id, pub.external_id, pub.source_revision, NOW
            )
            current = conn.execute("SELECT request_id,state FROM description_requests").fetchone()
            self.assertNotEqual(current[0], old)
            self.assertEqual(current[1], "pending")
            recheck_profile(
                conn,
                self.config.profiles,
                self.config.profiles[0].id,
                100,
                None,
                codex=self.config.codex,
                content=self.config.content,
            )
            self.assertFalse(
                conn.execute("SELECT 1 FROM codex_jobs WHERE state='waiting_content'").fetchone()
            )

    def test_review_mixed_linked_and_text_sections_preserve_both_jobs(self):
        with self.role_connection("matcher") as conn:
            text = "Position: C++ developer\nRequirements: C++ experience\nRemote work\nhttps://careers.example.test/jobs/42\nPosition: Unity artist\nRequirements: Unity experience\nRemote work"
            self.post(conn, text=text, application_url=None, candidate_urls=[URL])
            self.assertEqual(
                conn.execute("SELECT count(*) FROM opportunity_links WHERE active").fetchone()[0], 2
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM codex_jobs WHERE state='pending'").fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM codex_jobs WHERE state='waiting_content'"
                ).fetchone()[0],
                1,
            )
            self.assertIn(
                "Unity artist",
                conn.execute("SELECT text_body FROM codex_jobs WHERE state='pending'").fetchone()[
                    0
                ],
            )

    def test_review_shared_intro_restrictions_reach_every_text_child_without_full_context(self):
        with self.role_connection("matcher") as conn:
            prefix = "EU work authorization is mandatory for all roles.\n"
            text = (
                prefix
                + "Position: C++ developer\nRequirements: C++ experience\nRemote work\nPosition: Unity artist\nRequirements: Unity experience\nRemote work"
            )
            self.post(conn, text=text, application_url=None)
            rows = conn.execute("SELECT text_body,quality FROM vacancy_descriptions").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(prefix in text and quality == "fragment" for text, quality in rows))

    def test_hirify_post_aliases_reuse_one_cached_opportunity_without_fetch(self):
        from job_watcher.contracts.semantic import ApiVacancyContent
        from job_watcher.matcher.semantic_repository import accept_content

        with self.role_connection("matcher") as conn:
            current = "https://hirify.me/jobs/123-new-title"
            previous = "https://hirify.me/jobs/123-old-title"
            accept_content(
                conn,
                ApiVacancyContent(
                    application_url=current, text="Cached C++ description", fetched_at=NOW
                ),
                self.config.profiles,
                self.config.codex,
                NOW,
            )
            self.post(conn, text=FULL, application_url=current, candidate_urls=[previous])
            self.assertEqual(
                conn.execute("SELECT count(*) FROM opportunity_links WHERE active").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM description_requests").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT content_key FROM opportunity_links WHERE active").fetchone()[
                    0
                ],
                current,
            )

    def test_hirify_slug_alias_in_a_section_does_not_create_an_extra_text_job(self):
        with self.role_connection("matcher") as conn:
            current = "https://hirify.me/jobs/123-new-title"
            old = "https://hirify.me/jobs/123-old-title"
            text = f"Position: C++ developer\nRequirements C++\nRemote work\n{old}\nPosition: Unity artist\nRequirements Unity\nRemote work"
            self.post(conn, text=text, application_url=current, candidate_urls=[old])
            self.assertEqual(
                conn.execute("SELECT count(*) FROM opportunity_links WHERE active").fetchone()[0], 2
            )

    def test_legacy_parent_without_graph_is_invalidated_when_expanded(self):
        from job_watcher.config_content import ContentSettings
        from job_watcher.matcher.repository import current_observations

        legacy = LiveMatcherProcessor(
            self.config.profiles, codex=self.config.codex, content=ContentSettings()
        )
        with self.role_connection("matcher") as conn:
            current = self.processor
            self.processor = legacy
            self.post(conn, text=FULL, application_url=None)
            ident = conn.execute("SELECT vacancy_id FROM vacancies").fetchone()[0]
            self.processor = current
            self.post(
                conn,
                source_revision=2,
                text="Job digest: developer roles",
                application_url=None,
                candidate_urls=[URL, URL + "9"],
            )
            self.assertEqual(current_observations(conn, ident), [])
            state = conn.execute(
                "SELECT state,invalidated_through FROM vacancy_processing WHERE vacancy_id=%s",
                (ident,),
            ).fetchone()
            self.assertIsNotNone(state)
            self.assertEqual(state[0], "locally_filtered")
            self.assertGreaterEqual(state[1], 0)
            self.assertTrue(
                conn.execute(
                    "SELECT 1 FROM outbox WHERE routing_key='vacancy.processing.changed' "
                    "AND convert_from(body,'UTF8')::jsonb->'payload'->>'vacancy_id'=%s",
                    (str(ident),),
                ).fetchone()
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM observations WHERE vacancy_id=%s", (ident,)
                ).fetchone()[0],
                1,
            )

    def test_failed_opaque_roundup_links_never_reuse_whole_body(self):
        with self.role_connection("matcher") as conn:
            self.post(
                conn,
                text=FULL + " Staff Backend engineer vacancy",
                application_url=None,
                candidate_urls=[URL, URL + "9"],
            )
            children = conn.execute(
                "SELECT payload FROM observations ORDER BY external_id"
            ).fetchall()
            for (raw,) in children:
                self.result(
                    conn, PublicationV2.model_validate_json(json.dumps(raw)), outcome="failed"
                )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM vacancy_descriptions").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM opportunity_links WHERE active").fetchone()[0], 2
            )

    def test_failed_exact_link_section_retains_only_its_own_text(self):
        with self.role_connection("matcher") as conn:
            text = f"Position: C++ engineer\n{FULL}\n{URL}\nPosition: Unity artist\nRequirements Unity\nRemote work"
            self.post(conn, text=text, application_url=None, candidate_urls=[URL])
            (raw,) = conn.execute(
                "SELECT payload FROM observations WHERE payload->>'application_url'=%s", (URL,)
            ).fetchone()
            self.result(conn, PublicationV2.model_validate_json(json.dumps(raw)), outcome="failed")
            (body,) = conn.execute(
                "SELECT text_body FROM vacancy_descriptions WHERE content_key=%s", (URL,)
            ).fetchone()
            self.assertIn("C++ engineer", body)
            self.assertNotIn("Unity artist", body)

    def test_preferred_application_url_keeps_current_child_identity(self):
        from job_watcher.matcher.opportunities import preferred_application_url

        with self.role_connection("matcher") as conn:
            self.post(
                conn,
                text="Job digest: two engineer roles",
                application_url=None,
                candidate_urls=[URL, URL + "9"],
            )
            for ident, url in conn.execute(
                "SELECT o.vacancy_id,l.content_key FROM opportunity_links l "
                "JOIN observations o USING(source_id,external_id) WHERE l.active"
            ).fetchall():
                self.assertEqual(preferred_application_url(conn, ident), url)

    def test_preferred_application_url_refuses_conflicting_current_job_bindings(self):
        from job_watcher.matcher.opportunities import preferred_application_url, register_alias

        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL)
            ident = conn.execute("SELECT vacancy_id FROM vacancies").fetchone()[0]
            other = "https://careers.example.test/jobs/99"
            register_alias(conn, other, ident)
            self.post(conn, external_id="202", text=FULL, application_url=other)
            # Model retained conflicting bindings after an earlier identity merge.
            conn.execute(
                "UPDATE opportunity_links SET content_key=%s WHERE external_id='202'",
                (other,),
            )
            self.assertIsNone(preferred_application_url(conn, ident))

    def test_cached_whole_roundup_fallback_is_invalidated_after_graph_correction(self):
        from job_watcher.matcher.opportunities import install_post_content

        with self.role_connection("matcher") as conn:
            self.post(
                conn,
                text=FULL + " Staff Backend engineer",
                application_url=None,
                candidate_urls=[URL, URL + "9"],
            )
            raw = conn.execute(
                "SELECT o.payload FROM observations o JOIN opportunity_links l "
                "USING(source_id,external_id) WHERE l.content_key=%s",
                (URL,),
            ).fetchone()[0]
            pub = PublicationV2.model_validate_json(json.dumps(raw))
            ident = conn.execute(
                "SELECT vacancy_id FROM observations WHERE external_id=%s", (pub.external_id,)
            ).fetchone()[0]
            # Reproduce a legacy cached full-body fallback before container repair
            # (a fallback follows a final retrieval failure).
            conn.execute("UPDATE source_post_heads SET container=false")
            conn.execute(
                "UPDATE description_requests SET state='failed' WHERE target_url=%s", (URL,)
            )
            install_post_content(conn, pub, URL, NOW)
            self.processor.process_current(conn, ident, NOW)
            self.complete(conn)
            version = conn.execute(
                "SELECT current_version FROM vacancies WHERE vacancy_id=%s", (ident,)
            ).fetchone()[0]
            conn.execute("UPDATE source_post_heads SET container=true")
            self.processor.process_current(conn, ident, NOW, refresh_policy=False)
            self.assertEqual(
                conn.execute(
                    "SELECT j.state FROM current_content_jobs b JOIN codex_jobs j USING(job_id) "
                    "WHERE b.vacancy_id=%s",
                    (ident,),
                ).fetchone()[0],
                "waiting_content",
            )
            self.assertGreaterEqual(
                conn.execute(
                    "SELECT invalidated_through FROM vacancy_processing WHERE vacancy_id=%s",
                    (ident,),
                ).fetchone()[0],
                version,
            )

    def test_unusable_cached_fallback_is_refetched_once_not_after_every_failure(self):
        from unittest.mock import patch

        def requested():
            return conn.execute(
                "SELECT count(*) FROM outbox WHERE routing_key='vacancy.description.requested'"
            ).fetchone()[0]

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub, outcome="failed")
            ident = conn.execute("SELECT vacancy_id FROM vacancies").fetchone()[0]
            before = requested()
            # A fallback cached under older rules no longer qualifies.
            with patch(
                "job_watcher.matcher.opportunities.post_fallback_quality", return_value=False
            ):
                later = NOW + timedelta(minutes=1)
                self.processor.process_current(conn, ident, later, refresh_policy=False)
                self.assertEqual(requested(), before + 1)
                for minutes in range(2, 5):
                    self.result(conn, pub, outcome="failed")
                    self.processor.process_current(
                        conn, ident, NOW + timedelta(minutes=minutes), refresh_policy=False
                    )
                self.assertEqual(requested(), before + 1)

    def test_coherent_sibling_cached_fallback_survives_unresolved_roundup_source(self):
        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub, outcome="failed")
            self.complete(conn)
            ident = conn.execute("SELECT vacancy_id FROM vacancies").fetchone()[0]
            self.post(
                conn,
                external_id="202",
                text=FULL + " Staff Backend engineer",
                application_url=None,
                candidate_urls=[URL, URL + "9"],
            )
            self.processor.process_current(conn, ident, NOW, refresh_policy=False)
            self.assertEqual(
                conn.execute(
                    "SELECT j.state FROM current_content_jobs b JOIN codex_jobs j USING(job_id) "
                    "WHERE b.vacancy_id=%s",
                    (ident,),
                ).fetchone()[0],
                "succeeded",
            )

    def test_same_link_edit_cannot_reuse_previous_revision_fallback_or_score(self):
        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub, outcome="failed")
            self.complete(conn)
            ident, version = conn.execute(
                "SELECT vacancy_id,current_version FROM vacancies"
            ).fetchone()
            self.post(
                conn,
                source_revision=2,
                text="We are hiring a C++ developer. Requirements: Linux systems experience. "
                "Responsibilities: maintain services. Remote work. Apply to @recruiter.",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT j.state FROM current_content_jobs b JOIN codex_jobs j USING(job_id) "
                    "WHERE b.vacancy_id=%s",
                    (ident,),
                ).fetchone()[0],
                "waiting_content",
            )
            self.assertGreaterEqual(
                conn.execute(
                    "SELECT invalidated_through FROM vacancy_processing WHERE vacancy_id=%s",
                    (ident,),
                ).fetchone()[0],
                version,
            )
            request = conn.execute(
                "SELECT state,source_revision FROM description_requests WHERE target_url=%s "
                "ORDER BY source_revision DESC LIMIT 1",
                (URL,),
            ).fetchone()
            self.assertEqual(request, ("pending", 2))

    def test_legacy_cached_fallback_requires_current_raw_source_head_without_graph(self):
        from job_watcher.matcher.content_jobs import usable_cached_post_fallback
        from job_watcher.matcher.content_repository import load_content

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub, outcome="failed")
            snapshot = load_content(conn, URL, allow_general=True)
            conn.execute("DELETE FROM opportunity_links")
            # Legacy direct observations share the raw source hash (new graph
            # children may normalize candidate_urls and acquire a different hash).
            conn.execute(
                "UPDATE source_post_heads SET content_hash=%s",
                (snapshot.metadata["source"]["content_hash"],),
            )
            self.assertTrue(usable_cached_post_fallback(conn, snapshot))
            conn.execute("UPDATE source_post_heads SET source_revision=source_revision+1")
            self.assertFalse(usable_cached_post_fallback(conn, snapshot))

    def test_current_succeeded_binding_survives_policy_model_change_until_explicit_refresh(self):
        from unittest.mock import patch
        from job_watcher.matcher.content_jobs import enqueue_current_content
        from job_watcher.matcher.repository import register_profiles

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub)
            self.complete(conn)
            ident = conn.execute("SELECT vacancy_id FROM vacancies").fetchone()[0]
            old_job = conn.execute("SELECT job_id FROM current_content_jobs").fetchone()[0]
            old_counts = conn.execute(
                "SELECT (SELECT count(*) FROM codex_jobs),(SELECT count(*) FROM outbox)"
            ).fetchone()
            changed = [
                p.model_copy(update={"version": p.version + 1}) for p in self.config.profiles
            ]
            register_profiles(conn, changed)
            options = self.config.codex.model_copy(update={"reasoning": "medium"})
            with patch(
                "job_watcher.matcher.semantic.PROFESSIONAL_FIT_POLICY_VERSION",
                "synthetic-next-fit-policy",
            ):
                enqueue_current_content(
                    conn,
                    ident,
                    changed,
                    options,
                    NOW,
                    refresh_policy=False,
                    content=self.config.content,
                )
                self.assertEqual(
                    conn.execute("SELECT job_id FROM current_content_jobs").fetchone()[0], old_job
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT (SELECT count(*) FROM codex_jobs),(SELECT count(*) FROM outbox)"
                    ).fetchone(),
                    old_counts,
                )
                enqueue_current_content(
                    conn,
                    ident,
                    changed,
                    options,
                    NOW,
                    refresh_policy=True,
                    content=self.config.content,
                )
            self.assertEqual(
                conn.execute(
                    "SELECT j.state FROM current_content_jobs b JOIN codex_jobs j USING(job_id)"
                ).fetchone()[0],
                "pending",
            )

    def test_unbound_historical_job_cannot_be_retained_after_policy_change(self):
        from unittest.mock import patch
        from job_watcher.matcher.content_jobs import enqueue_current_content

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub)
            self.complete(conn)
            ident = conn.execute("SELECT vacancy_id FROM vacancies").fetchone()[0]
            conn.execute("DELETE FROM current_content_jobs")
            with patch(
                "job_watcher.matcher.semantic.PROFESSIONAL_FIT_POLICY_VERSION",
                "synthetic-next-fit-policy",
            ):
                enqueue_current_content(
                    conn,
                    ident,
                    self.config.profiles,
                    self.config.codex,
                    NOW,
                    refresh_policy=False,
                    content=self.config.content,
                )
            self.assertEqual(
                conn.execute(
                    "SELECT j.state FROM current_content_jobs b JOIN codex_jobs j USING(job_id)"
                ).fetchone()[0],
                "pending",
            )

    def test_same_text_changed_provenance_bypasses_current_result_retention(self):
        from job_watcher.matcher.content_repository import record_content, load_content
        from job_watcher.matcher.content_jobs import retained_binding_matches

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            result = self.result(conn, pub)
            self.complete(conn)
            ident = conn.execute("SELECT vacancy_id FROM vacancies").fetchone()[0]
            replacement = result.content.model_copy(
                update={
                    "fetched_at": NOW + timedelta(seconds=1),
                    "source_url": "https://careers.example.test/source-revised",
                }
            )
            record_content(conn, replacement, NOW + timedelta(seconds=1))
            job_id = conn.execute("SELECT job_id FROM current_content_jobs").fetchone()[0]
            self.assertFalse(
                retained_binding_matches(
                    conn, ident, URL, load_content(conn, URL, allow_general=True), job_id
                )
            )
            self.processor.process_current(conn, ident, NOW, refresh_policy=False)
            self.assertEqual(
                conn.execute(
                    "SELECT j.state FROM current_content_jobs b JOIN codex_jobs j USING(job_id)"
                ).fetchone()[0],
                "succeeded",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT c.content_metadata->>'source_url' FROM current_content_jobs b "
                    "JOIN codex_job_context c USING(job_id)"
                ).fetchone()[0],
                "https://careers.example.test/source-revised",
            )

    def test_changed_content_text_bypasses_current_result_retention(self):
        from job_watcher.matcher.content_repository import record_content

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            result = self.result(conn, pub)
            self.complete(conn)
            ident = conn.execute("SELECT vacancy_id FROM vacancies").fetchone()[0]
            replacement = result.content.model_copy(
                update={
                    "fetched_at": NOW + timedelta(seconds=1),
                    "text": "Updated C++ job with additional runtime duties.",
                    "content_sha256": None,
                }
            )
            record_content(conn, replacement, NOW + timedelta(seconds=1))
            self.processor.process_current(conn, ident, NOW, refresh_policy=False)
            self.assertEqual(
                conn.execute(
                    "SELECT j.state FROM current_content_jobs b JOIN codex_jobs j USING(job_id)"
                ).fetchone()[0],
                "pending",
            )

    def test_source_edit_bypasses_old_policy_retention_even_if_original_content_is_unchanged(self):
        from unittest.mock import patch

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL)
            self.result(conn, pub)
            self.complete(conn)
            with patch(
                "job_watcher.matcher.semantic.PROFESSIONAL_FIT_POLICY_VERSION",
                "synthetic-next-fit-policy",
            ):
                self.post(conn, source_revision=2, text=FULL + " Updated post.")
            self.assertEqual(
                conn.execute(
                    "SELECT j.state FROM current_content_jobs b JOIN codex_jobs j USING(job_id)"
                ).fetchone()[0],
                "pending",
            )

    def test_mixed_group_change_refreshes_whole_baseline_under_new_policy(self):
        from unittest.mock import patch
        from job_watcher.matcher.content_jobs import enqueue_current_content
        from job_watcher.matcher.content_repository import record_content
        from job_watcher.matcher.repository import observe, register_profiles
        from job_watcher.matcher.semantic import semantic_key

        with self.role_connection("matcher") as conn:
            first = self.post(conn, text=FULL)
            self.result(conn, first)
            self.complete(conn)
            ident, identity = conn.execute(
                "SELECT vacancy_id,canonical_key FROM vacancies"
            ).fetchone()
            other_url = "https://careers.example.test/jobs/99"
            second = PublicationV2.model_validate_json(
                json.dumps(
                    live_publication_data(
                        external_id="202",
                        application_url=other_url,
                        text=FULL + " Alternate source.",
                    )
                )
            )
            observe(conn, second, identity_key=identity)
            record_content(
                conn,
                VacancyContent(
                    origin="original_page",
                    key=other_url,
                    text="Original alternate C++ duties",
                    fetched_at=NOW,
                ),
                NOW,
            )
            enqueue_current_content(
                conn,
                ident,
                self.config.profiles,
                self.config.codex,
                NOW,
                refresh_policy=True,
                content=self.config.content,
            )
            self.complete(conn)
            old_jobs = {r[0] for r in conn.execute("SELECT job_id FROM current_content_jobs")}
            self.assertEqual(len(old_jobs), 2)
            old_events = conn.execute(
                "SELECT count(*) FROM outbox WHERE routing_key='vacancy.evaluated'"
            ).fetchone()[0]
            changed = [
                p.model_copy(update={"version": p.version + 1}) for p in self.config.profiles
            ]
            register_profiles(conn, changed)
            record_content(
                conn,
                VacancyContent(
                    origin="original_page",
                    key=other_url,
                    text="Updated alternate C++ runtime duties",
                    fetched_at=NOW + timedelta(seconds=1),
                ),
                NOW + timedelta(seconds=1),
            )
            self.config = self.config.model_copy(update={"profiles": changed})
            with patch(
                "job_watcher.matcher.semantic.PROFESSIONAL_FIT_POLICY_VERSION",
                "synthetic-next-fit-policy",
            ):
                enqueue_current_content(
                    conn,
                    ident,
                    changed,
                    self.config.codex,
                    NOW,
                    refresh_policy=False,
                    content=self.config.content,
                )
                jobs = conn.execute(
                    "SELECT j.job_id,j.state,j.base_cache_key,j.text_body FROM current_content_jobs b "
                    "JOIN codex_jobs j USING(job_id)"
                ).fetchall()
                self.assertEqual(len(jobs), 2)
                self.assertTrue(old_jobs.isdisjoint({r[0] for r in jobs}))
                for _, state, key, text in jobs:
                    self.assertEqual(state, "pending")
                    self.assertEqual(key, semantic_key(text, changed, self.config.codex))
                self.assertEqual(
                    conn.execute(
                        "SELECT count(*) FROM outbox WHERE routing_key='vacancy.evaluated'"
                    ).fetchone()[0],
                    old_events,
                )
                self.complete(conn)
            versions = conn.execute(
                "SELECT r.results->0->>'profile_version' FROM current_content_jobs b "
                "JOIN codex_job_results r USING(job_id)"
            ).fetchall()
            self.assertEqual(versions, [(str(changed[0].version),)] * 2)


class DiscoveryLifecycleTests(ServiceCase):
    """Source refresh changes evidence without changing its publication revision."""

    POST = "https://www.linkedin.com/feed/update/urn:li:activity:123"

    def setUp(self):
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

    post = OpportunitiesDatabaseTests.post

    def discovery_result(self, conn, pub, links, *, complete=True, request_id=None):
        from job_watcher.contracts.content import (
            DescriptionResultV2,
            DiscoveredJobLink,
            LinkDiscoverySnapshot,
        )

        row = (
            conn.execute(
                "SELECT payload FROM description_requests WHERE request_id=%s", (request_id,)
            ).fetchone()
            if request_id
            else conn.execute(
                "SELECT payload FROM description_requests WHERE target_url=%s ORDER BY updated_at DESC LIMIT 1",
                (self.POST,),
            ).fetchone()
        )
        self.assertIsNotNone(row, "source post must enqueue its retrieval request")
        data = row[0]
        self.assertIn("retrieval_generation", data, "discovery source request must be version 2")
        evidence = [
            DiscoveredJobLink(
                raw_href=u,
                candidate_url=u,
                origin="author_comment",
                comment_id=str(i),
                revision_sha256="b" * 64,
                author_key="https://www.linkedin.com/in/owner",
            )
            for i, u in enumerate(links)
        ]
        return DescriptionResultV2.model_validate_json(
            json.dumps(
                dict(
                    request_id=data["request_id"],
                    publication=data["publication"],
                    target_url=data["target_url"],
                    retrieval_generation=data["retrieval_generation"],
                    extraction_version=data["extraction_version"],
                    outcome="discovery",
                    discovery=LinkDiscoverySnapshot(
                        post_url=self.POST,
                        final_url=self.POST,
                        post_key="urn:li:activity:123",
                        author_key="https://www.linkedin.com/in/owner",
                        observed_at=NOW,
                        document_sha256="a" * 64,
                        links=evidence,
                        complete=complete,
                    ).model_dump(mode="json"),
                )
            )
        )

    def apply(self, conn, result):
        self.processor.handle(
            conn,
            EventEnvelopeV2(
                event_id=uuid4(),
                schema_version=2,
                occurred_at=NOW,
                correlation_id=uuid4(),
                payload=result,
            ),
        )

    def test_complete_empty_replaces_scope_and_late_content_cannot_revive(self):
        from job_watcher.matcher.content_repository import request_description, current_reference

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=self.POST, candidate_urls=[self.POST])
            first = self.discovery_result(conn, pub, [URL])
            self.apply(conn, first)
            self.apply(conn, first)
            child = conn.execute(
                "SELECT payload FROM description_requests WHERE target_url=%s", (URL,)
            ).fetchone()[0]
            root_id = conn.execute(
                "SELECT vacancy_id FROM description_requests WHERE target_url=%s", (self.POST,)
            ).fetchone()[0]
            request_description(
                conn, pub, root_id, self.POST, NOW + timedelta(seconds=1), force=True
            )
            second = self.discovery_result(conn, pub, [])
            self.apply(conn, second)
            self.assertFalse(
                current_reference(conn, PublicationReference.model_validate(child["publication"]))
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM link_discovery_snapshots").fetchone()[0], 2
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM opportunity_links WHERE kind='discovery' AND active"
                ).fetchone()[0],
                0,
            )
            late = DescriptionResult.model_validate_json(
                json.dumps(
                    dict(
                        request_id=child["request_id"],
                        publication=child["publication"],
                        target_url=URL,
                        outcome="fetched",
                        content=VacancyContent(
                            origin="original_page", key=URL, text="Late content", fetched_at=NOW
                        ).model_dump(mode="json"),
                    )
                )
            )
            self.processor.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=late,
                ),
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM vacancy_descriptions WHERE content_key=%s", (URL,)
                ).fetchone()[0],
                0,
            )

    def test_new_generation_fences_backwards_results_and_partial_keeps_edges(self):
        from job_watcher.matcher.content_repository import request_description

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=self.POST, candidate_urls=[self.POST])
            old = self.discovery_result(conn, pub, [URL])
            self.apply(conn, old)
            root_id = conn.execute(
                "SELECT vacancy_id FROM description_requests WHERE target_url=%s", (self.POST,)
            ).fetchone()[0]
            request_description(
                conn, pub, root_id, self.POST, NOW + timedelta(seconds=1), force=True
            )
            current = self.discovery_result(conn, pub, [URL])
            self.apply(conn, current)
            self.apply(conn, old)
            request_description(
                conn, pub, root_id, self.POST, NOW + timedelta(seconds=2), force=True
            )
            partial = self.discovery_result(conn, pub, [], complete=False)
            self.apply(conn, partial)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM opportunity_links WHERE kind='discovery' AND active"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT status FROM link_discovery_heads").fetchone()[0], "partial"
            )

    def test_repeated_force_while_pending_keeps_one_generation(self):
        from job_watcher.matcher.content_repository import request_description

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=self.POST, candidate_urls=[self.POST])
            first = self.discovery_result(conn, pub, [])
            root_id = conn.execute(
                "SELECT vacancy_id FROM description_requests WHERE target_url=%s", (self.POST,)
            ).fetchone()[0]
            # Automated callers (unusable cached fallback, reprocess) force on every cycle;
            # in-flight work must not be re-issued or it never settles.
            for second in range(1, 4):
                self.assertEqual(
                    request_description(
                        conn, pub, root_id, self.POST, NOW + timedelta(seconds=second), force=True
                    ),
                    first.request_id,
                )
            self.assertEqual(
                conn.execute(
                    "SELECT retrieval_generation FROM description_requests WHERE target_url=%s",
                    (self.POST,),
                ).fetchone()[0],
                1,
            )

    def test_empty_scope_preserves_direct_source_and_v1_cannot_overwrite_head(self):
        from job_watcher.matcher.content_repository import request_description
        from job_watcher.matcher.repository import current_observations

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=self.POST, candidate_urls=[self.POST])
            first = self.discovery_result(conn, pub, [URL])
            legacy = DescriptionResult(
                request_id=first.request_id,
                publication=first.publication,
                target_url=self.POST,
                outcome="listing",
                links=[URL],
            )
            self.processor.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=legacy,
                ),
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM link_discovery_snapshots").fetchone()[0], 0
            )
            self.apply(conn, first)
            self.post(conn, text=FULL, external_id="202", application_url=URL, candidate_urls=[URL])
            root_id = conn.execute(
                "SELECT vacancy_id FROM description_requests WHERE target_url=%s", (self.POST,)
            ).fetchone()[0]
            vacancy_id = conn.execute("SELECT vacancy_id FROM link_discovery_edges").fetchone()[0]
            request_description(
                conn, pub, root_id, self.POST, NOW + timedelta(seconds=1), force=True
            )
            self.apply(conn, self.discovery_result(conn, pub, []))
            self.assertEqual(
                [p.external_id for p in current_observations(conn, vacancy_id)], ["202"]
            )
            self.assertEqual(
                conn.execute(
                    "SELECT active FROM opportunity_links WHERE external_id='202'"
                ).fetchone()[0],
                True,
            )
            self.assertNotEqual(
                conn.execute(
                    "SELECT state FROM vacancy_processing WHERE vacancy_id=%s", (vacancy_id,)
                ).fetchone()[0],
                "locally_filtered",
            )

    def test_failed_refresh_and_source_revision_fence_old_snapshot(self):
        from job_watcher.contracts.content import DescriptionResultV2
        from job_watcher.matcher.content_repository import request_description

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=self.POST, candidate_urls=[self.POST])
            self.apply(conn, self.discovery_result(conn, pub, [URL]))
            root_id = conn.execute(
                "SELECT vacancy_id FROM description_requests WHERE target_url=%s", (self.POST,)
            ).fetchone()[0]
            request_description(
                conn, pub, root_id, self.POST, NOW + timedelta(seconds=1), force=True
            )
            stale = self.discovery_result(conn, pub, [])
            failed = DescriptionResultV2(
                **stale.model_dump(
                    exclude={"outcome", "discovery", "links", "error_code", "retry_after"}
                ),
                outcome="failed",
                error_code="timeout",
                retry_after=NOW + timedelta(seconds=30),
            )
            self.apply(conn, failed)
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM opportunity_links WHERE kind='discovery' AND active"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                conn.execute("SELECT status FROM link_discovery_heads").fetchone()[0], "failed"
            )
            self.post(
                conn,
                text=FULL + " Changed post.",
                source_revision=2,
                application_url=self.POST,
                candidate_urls=[self.POST],
            )
            self.apply(conn, stale)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM link_discovery_snapshots").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM opportunity_links WHERE kind='discovery' AND active"
                ).fetchone()[0],
                0,
            )

    def completed_result(self, conn, pub):
        """Current V2 request resolved as a complete post with an empty snapshot."""
        from job_watcher.contracts.content import DescriptionResultV2

        snapshot = self.discovery_result(conn, pub, [])
        payload = conn.execute(
            "SELECT payload FROM description_requests WHERE request_id=%s",
            (snapshot.request_id,),
        ).fetchone()[0]
        content = VacancyContent(
            origin="original_page",
            key=self.POST,
            text=FULL,
            fetched_at=NOW,
            source=PublicationReference.model_validate(payload["publication"]),
        )
        return DescriptionResultV2.model_validate_json(
            json.dumps(
                {
                    **snapshot.model_dump(mode="json"),
                    "outcome": "fetched",
                    "content": content.model_dump(mode="json"),
                }
            )
        )

    def test_complete_post_after_links_only_discovery_restores_current_binding(self):
        from job_watcher.matcher.content_repository import request_description
        from job_watcher.matcher.repository import current_observations

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=self.POST, candidate_urls=[self.POST])
            root_id = conn.execute(
                "SELECT vacancy_id FROM description_requests WHERE target_url=%s", (self.POST,)
            ).fetchone()[0]
            self.apply(conn, self.discovery_result(conn, pub, [URL]))
            self.assertEqual(current_observations(conn, root_id), [])
            request_description(
                conn, pub, root_id, self.POST, NOW + timedelta(seconds=1), force=True
            )
            self.apply(conn, self.completed_result(conn, pub))
            self.assertEqual(
                [p.external_id for p in current_observations(conn, root_id)], [pub.external_id]
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM opportunity_links WHERE kind='discovery' AND active"
                ).fetchone()[0],
                0,
            )

    def test_links_only_discovery_keeps_triage_container_after_complete_post(self):
        from job_watcher.matcher.content_repository import request_description

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=self.POST, candidate_urls=[self.POST])
            root_id = conn.execute(
                "SELECT vacancy_id FROM description_requests WHERE target_url=%s", (self.POST,)
            ).fetchone()[0]
            # A container decided by local triage is not owned by discovery.
            conn.execute("UPDATE source_post_heads SET container=true")
            self.apply(conn, self.discovery_result(conn, pub, [URL]))
            request_description(
                conn, pub, root_id, self.POST, NOW + timedelta(seconds=1), force=True
            )
            self.apply(conn, self.completed_result(conn, pub))
            self.assertTrue(conn.execute("SELECT container FROM source_post_heads").fetchone()[0])

    def test_complete_post_expiry_reaches_generation_refresh_on_normal_processing(self):
        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=self.POST, candidate_urls=[self.POST])
            root_id = conn.execute(
                "SELECT vacancy_id FROM description_requests WHERE target_url=%s", (self.POST,)
            ).fetchone()[0]
            self.apply(conn, self.completed_result(conn, pub))
            self.processor.process_current(conn, root_id, NOW + timedelta(seconds=899))
            generation = "SELECT retrieval_generation FROM description_requests WHERE target_url=%s"
            self.assertEqual(conn.execute(generation, (self.POST,)).fetchone()[0], 1)
            self.processor.process_current(conn, root_id, NOW + timedelta(seconds=901))
            self.assertEqual(conn.execute(generation, (self.POST,)).fetchone()[0], 2)

    SIBLING = "https://careers.example.test/jobs/99"

    def digest(self, conn):
        self.post(
            conn,
            external_id="500",
            application_url=None,
            candidate_urls=[self.POST, self.SIBLING],
            text="Job digest: C++ developer roles",
        )
        return conn.execute(
            "SELECT vacancy_id,payload FROM description_requests WHERE target_url=%s",
            (self.POST,),
        ).fetchone()

    def test_links_only_discovery_hides_digest_post_child_until_content(self):
        from job_watcher.matcher.content_repository import request_description
        from job_watcher.matcher.repository import current_observations

        with self.role_connection("matcher") as conn:
            post_vacancy, payload = self.digest(conn)
            self.assertEqual(payload["parent"]["external_id"], "500")
            self.apply(conn, self.discovery_result(conn, None, [URL]))
            self.assertEqual(current_observations(conn, post_vacancy), [])
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM opportunity_links WHERE kind='discovery' AND active"
                ).fetchone()[0],
                1,
            )
            # Hidden, not retired: a later refresh with a complete description is admitted.
            request_description(
                conn,
                PublicationReference.model_validate(payload["publication"]),
                post_vacancy,
                self.POST,
                NOW + timedelta(seconds=1),
                force=True,
                parent=PublicationReference.model_validate(payload["parent"]),
            )
            self.apply(conn, self.completed_result(conn, None))
            self.assertEqual(
                [p.external_id for p in current_observations(conn, post_vacancy)],
                [payload["publication"]["external_id"]],
            )

    def test_sibling_v1_listing_does_not_launder_discovery_edges(self):
        from job_watcher.matcher.content_repository import request_description

        with self.role_connection("matcher") as conn:
            post_vacancy, payload = self.digest(conn)
            self.apply(conn, self.discovery_result(conn, None, [URL]))
            sibling = conn.execute(
                "SELECT payload FROM description_requests WHERE target_url=%s", (self.SIBLING,)
            ).fetchone()[0]
            listing = DescriptionResult.model_validate_json(
                json.dumps(
                    dict(
                        request_id=sibling["request_id"],
                        publication=sibling["publication"],
                        target_url=self.SIBLING,
                        outcome="listing",
                        links=["https://employer.example.test/jobs/7"],
                    )
                )
            )
            self.processor.handle(
                conn,
                EventEnvelope(
                    event_id=uuid4(),
                    schema_version=1,
                    occurred_at=NOW,
                    correlation_id=uuid4(),
                    payload=listing,
                ),
            )
            bound = "SELECT kind FROM opportunity_links WHERE content_key=%s AND active"
            self.assertEqual(conn.execute(bound, (URL,)).fetchall(), [("discovery",)])
            request_description(
                conn,
                PublicationReference.model_validate(payload["publication"]),
                post_vacancy,
                self.POST,
                NOW + timedelta(seconds=1),
                force=True,
                parent=PublicationReference.model_validate(payload["parent"]),
            )
            self.apply(conn, self.discovery_result(conn, None, []))
            self.assertEqual(conn.execute(bound, (URL,)).fetchall(), [])

    def test_partial_snapshot_adds_links_and_complete_refresh_retires_whole_scope(self):
        from job_watcher.matcher.content_repository import request_description

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=self.POST, candidate_urls=[self.POST])
            root_id = conn.execute(
                "SELECT vacancy_id FROM description_requests WHERE target_url=%s", (self.POST,)
            ).fetchone()[0]
            self.apply(conn, self.discovery_result(conn, pub, [URL]))
            request_description(
                conn, pub, root_id, self.POST, NOW + timedelta(seconds=1), force=True
            )
            other = "https://employer.example.test/jobs/8"
            self.apply(conn, self.discovery_result(conn, pub, [other], complete=False))
            active = "SELECT content_key FROM opportunity_links WHERE kind='discovery' AND active ORDER BY 1"
            self.assertEqual(conn.execute(active).fetchall(), [(URL,), (other,)])
            request_description(
                conn, pub, root_id, self.POST, NOW + timedelta(seconds=2), force=True
            )
            self.apply(conn, self.discovery_result(conn, pub, []))
            self.assertEqual(conn.execute(active).fetchall(), [])

    def test_stale_cached_observation_triggers_at_most_one_refresh(self):
        legacy = "https://www.linkedin.com/posts/acme-games_hiring-cpp"
        generation = (
            "SELECT retrieval_generation,state FROM description_requests WHERE target_url=%s"
        )
        with self.role_connection("matcher") as conn:
            self.post(conn, text="C++ vacancy", application_url=legacy, candidate_urls=[legacy])
            seen = []
            for _ in range(3):
                payload = conn.execute(
                    "SELECT payload FROM description_requests WHERE target_url=%s", (legacy,)
                ).fetchone()[0]
                # The same old cache entry (observed at NOW) answers every generation.
                result = DescriptionResultV2.model_validate_json(
                    json.dumps(
                        dict(
                            request_id=payload["request_id"],
                            publication=payload["publication"],
                            target_url=legacy,
                            retrieval_generation=payload["retrieval_generation"],
                            extraction_version=payload["extraction_version"],
                            outcome="cached",
                            content=VacancyContent(
                                origin="original_page",
                                key=legacy,
                                text=FULL,
                                fetched_at=NOW,
                                source=PublicationReference.model_validate(payload["publication"]),
                            ).model_dump(mode="json"),
                        )
                    )
                )
                self.processor.handle(
                    conn,
                    EventEnvelopeV2(
                        event_id=uuid4(),
                        schema_version=2,
                        occurred_at=NOW + timedelta(hours=1),
                        correlation_id=uuid4(),
                        payload=result,
                    ),
                )
                seen.append(conn.execute(generation, (legacy,)).fetchone())
            self.assertEqual(seen, [(2, "pending"), (2, "cached"), (2, "cached")])

    def test_pre_discovery_request_insert_remains_valid_for_rollback(self):
        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=URL, candidate_urls=[URL])
            vacancy_id = conn.execute("SELECT vacancy_id FROM description_requests").fetchone()[0]
            # The pre-013 matcher inserts twelve positional values and no requested_at.
            conn.execute(
                "INSERT INTO description_requests VALUES(%s,%s,%s,%s,%s,%s,%s,'pending',%s,NULL,%s,%s)",
                (
                    uuid4(),
                    vacancy_id,
                    pub.source_id,
                    pub.external_id,
                    pub.source_revision,
                    pub.content_hash,
                    URL + "/other",
                    json.dumps({}),
                    NOW,
                    NOW,
                ),
            )

    def test_discovery_request_expiry_allocates_new_generation_without_source_edit(self):
        from job_watcher.matcher.content_repository import request_description

        with self.role_connection("matcher") as conn:
            pub = self.post(conn, text=FULL, application_url=self.POST, candidate_urls=[self.POST])
            first = self.discovery_result(conn, pub, [])
            self.apply(conn, first)
            root_id = conn.execute(
                "SELECT vacancy_id FROM description_requests WHERE target_url=%s", (self.POST,)
            ).fetchone()[0]
            self.assertEqual(
                request_description(conn, pub, root_id, self.POST, NOW + timedelta(seconds=899)),
                first.request_id,
            )
            new = request_description(conn, pub, root_id, self.POST, NOW + timedelta(seconds=900))
            self.assertNotEqual(new, first.request_id)
            self.assertEqual(
                conn.execute(
                    "SELECT retrieval_generation FROM description_requests WHERE request_id=%s",
                    (new,),
                ).fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute("SELECT source_revision FROM source_post_heads").fetchone()[0], 1
            )

    def test_sparse_web_post_reaches_matching_as_a_fragment(self):
        from tests.unit.test_linkedin_discovery import html
        from tests.integration.test_original_processor import Fetcher
        from job_watcher.config_content import ContentSettings
        from job_watcher.contracts.events import decode_event
        from job_watcher.web_reader.original_processor import OriginalProcessor

        with self.role_connection("matcher") as conn:
            self.post(conn, text=FULL, application_url=self.POST, candidate_urls=[self.POST])
            body = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='vacancy.description.requested'"
            ).fetchone()[0]
            event = decode_event(bytes(body), "vacancy.description.requested")

        source_text = "Hiring C++ SWE"
        reader = OriginalProcessor(
            ContentSettings(enabled=True, host_interval_seconds=0),
            fetcher=Fetcher(body=html(body=source_text).encode()),
            clock=lambda: NOW,
        )
        with self.role_connection("web_reader") as conn:
            reader.handle(conn, event)
            body = conn.execute(
                "SELECT body FROM outbox WHERE routing_key='vacancy.description.resolved'"
            ).fetchone()[0]
            result = decode_event(bytes(body), "vacancy.description.resolved")
            self.assertEqual(result.payload.outcome, "fetched")
            self.assertEqual(result.payload.content.quality, "fragment")
            self.assertEqual(result.payload.content.text, source_text)
            cached = reader._cached(event.payload, result.payload.model_dump(mode="json"))
            self.assertEqual(cached.content, result.payload.content)

        with self.role_connection("matcher") as conn:
            self.processor.handle(conn, result)
            row = conn.execute(
                """SELECT j.state,j.text_body,c.content_metadata->>'quality'
                FROM current_content_jobs b JOIN codex_jobs j USING(job_id)
                JOIN codex_job_context c USING(job_id) WHERE j.content_url=%s""",
                (self.POST,),
            ).fetchone()
            self.assertEqual(row, ("pending", source_text, "fragment"))

    def test_two_post_routes_independently_fetch_original_or_record_timeout(self):
        from tests.unit.test_linkedin_discovery import html, comment, JOB
        from tests.integration.test_original_processor import Fetcher
        from job_watcher.config_content import ContentSettings
        from job_watcher.contracts.events import decode_event, encode_event
        from job_watcher.infrastructure.inbox import persist_input
        from job_watcher.infrastructure.jobs import run_job_once
        from job_watcher.web_reader.original_processor import OriginalProcessor
        from job_watcher.web_reader.safe_http import FetchError

        settings = self.settings("web_reader", retry={"max_attempts": 1, "delays_seconds": []})
        content_settings = ContentSettings(enabled=True, host_interval_seconds=0)
        for index, job_url in enumerate(["https://www.linkedin.com/jobs/view/789", JOB], 1):
            post_url = self.POST.replace(":123", ":" + str(index + 1000))
            with self.role_connection("matcher") as conn:
                self.post(
                    conn,
                    text=FULL,
                    external_id=str(index + 300),
                    application_url=post_url,
                    candidate_urls=[post_url],
                )
                request_id = conn.execute(
                    "SELECT request_id FROM description_requests WHERE target_url=%s", (post_url,)
                ).fetchone()[0]
                body = conn.execute(
                    "SELECT body FROM outbox WHERE event_id=%s", (request_id,)
                ).fetchone()[0]
                source_event = decode_event(bytes(body), "vacancy.description.requested")
            post_fetcher = Fetcher(
                body=html(comment(href=job_url))
                .replace("activity:123", "activity:" + str(index + 1000))
                .encode()
            )
            reader = OriginalProcessor(content_settings, fetcher=post_fetcher, clock=lambda: NOW)
            with self.role_connection("web_reader") as conn:
                reader.handle(conn, source_event)
                row = conn.execute(
                    "SELECT body FROM outbox WHERE routing_key=%s ORDER BY created_at DESC,event_id DESC",
                    ("vacancy.description.resolved",),
                ).fetchall()
                source_result = next(
                    decode_event(bytes(r[0]), "vacancy.description.resolved")
                    for r in row
                    if json.loads(bytes(r[0]))["payload"]["request_id"] == str(request_id)
                )
                self.assertEqual(source_result.payload.outcome, "discovery")
                self.assertIsNone(source_result.payload.content)
            with self.role_connection("matcher") as conn:
                self.processor.handle(conn, source_result)
                linked_request_id = conn.execute(
                    "SELECT request_id FROM description_requests WHERE target_url=%s", (job_url,)
                ).fetchone()[0]
                body = conn.execute(
                    "SELECT body FROM outbox WHERE event_id=%s", (linked_request_id,)
                ).fetchone()[0]
                linked_event = decode_event(bytes(body), "vacancy.description.requested")
            full_body = (
                '<script type="application/ld+json">'
                + json.dumps(
                    {
                        "@type": "JobPosting",
                        "url": job_url,
                        "title": "Synthetic networking engineer",
                        "description": "<p>Responsibilities: build networking systems.</p><p>Requirements: C++ experience.</p><p>Remote work in eligible countries only. No visa sponsorship.</p>",
                    }
                )
                + "</script>"
            ).encode()
            linked_fetcher = (
                Fetcher(error=FetchError("timeout", host="www.linkedin.com"))
                if index == 1
                else Fetcher(body=full_body)
            )
            reader = OriginalProcessor(content_settings, fetcher=linked_fetcher, clock=lambda: NOW)
            with self.role_connection("web_reader") as conn:
                persist_input(
                    conn, "web_reader", "vacancy.description.requested", encode_event(linked_event)
                )
                conn.execute("UPDATE jobs SET next_attempt_at=%s", (NOW,))
            run_job_once(settings, reader.handle, lambda: NOW, on_failure=reader.record_failure)
            with self.role_connection("web_reader") as conn:
                rows = conn.execute(
                    "SELECT body FROM outbox WHERE routing_key='vacancy.description.resolved'"
                ).fetchall()
                linked_result = next(
                    decode_event(bytes(r[0]), "vacancy.description.resolved")
                    for r in rows
                    if json.loads(bytes(r[0]))["payload"]["request_id"] == str(linked_request_id)
                )
                self.assertEqual(len(linked_fetcher.calls), 1)
            with self.role_connection("matcher") as conn:
                self.processor.handle(conn, linked_result)
                self.processor.handle(conn, linked_result)
                if index == 1:
                    self.assertEqual(linked_result.payload.error_code, "timeout")
                    self.assertIsNone(linked_result.payload.content)
                else:
                    self.assertEqual(linked_result.payload.outcome, "fetched")
                    self.assertIn("No visa sponsorship.", linked_result.payload.content.text)
                    self.assertEqual(
                        conn.execute(
                            "SELECT content_url,state FROM codex_jobs WHERE content_url=%s",
                            (job_url,),
                        ).fetchone(),
                        (job_url, "pending"),
                    )
                self.assertEqual(
                    conn.execute(
                        "SELECT count(*) FROM vacancy_descriptions WHERE content_key=%s",
                        (post_url,),
                    ).fetchone()[0],
                    0,
                )
