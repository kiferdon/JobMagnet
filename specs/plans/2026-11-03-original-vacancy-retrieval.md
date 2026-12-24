# Telegram-first triage and original retrieval implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans for controller-owned integration and superpowers:dispatching-parallel-agents for the independent HTTP/extraction tasks. Continue from this plan's ledger; do not repeat completed tasks.

**Goal:** Make enabled Telegram sources usable for text-first matching, linked full descriptions and link-deduplicated digests, with descriptive outcomes.

**Architecture:** Matcher owns triage/derived opportunities/link identity and matching; web-reader owns bounded original retrieval and caches; Telegram-reader keeps its exclusive session. Versioned content/provenance contracts preserve legacy Hirify and application-writer behavior. Known results are reused before new fetch/model work.

**Tech Stack:** Existing Python 3.11+, Pydantic, PostgreSQL, RabbitMQ, unittest, stdlib HTTP/HTML parsing, Docker Compose; no new paid service.

**Spec:** [agreed design](../designs/2026-11-03-original-vacancy-retrieval-design.md), and [brief](../designs/2026-11-03-original-vacancy-retrieval-brief.md).

## Global Constraints

- Latest owner decisions supersede earlier local-only Telegram behavior: enabled-source text may be classified/evaluated; no fabricated publisher-consent claim.
- Triage: single, multiple/digest, ad/other, linked, uncertain. Incomplete/uncertain posts pass; blockers stay conservative. No missing-keyword rejection.
- Deduplicate canonical original vacancy and numeric Telegram-post links before HTTP/AI. Digests reuse current results unless content/profile policy changed; retain source links.
- Prioritize InGameJob, LinkedIn, Telegram and WantApply. Live proof and actual fallback/error provenance are required; blocked requests are not successful support.
- Preserve profiles, candidate facts, model/budgets, source IDs/cursors, ArtifactStore and old wire versions. No automatic applications/purchases/joins/bot commands/CAPTCHA bypass.
- Schemas remain service-owned. Durable idempotent events/jobs, fenced leases, transactional outboxes, acknowledgements after persistence, backoff and error queues.
- Configurable fetch defaults: 15s request timeout, 30s total fetch budget, 3 redirects, 2 MiB decoded response, one in flight per host/two globally, 2s host interval, 86400s cache TTL.
- Public HTTP(S), standard ports, pinned public DNS/TLS, every-hop validation, no credentials/cookies forwarded, bounded compressed and decoded bodies.
- Incomplete linked-post fallbacks remain potential/uncertain and cannot fabricate authoritative CV contexts. Local text sufficiency is routing metadata, never a rejection threshold.
- Historical audit samples stay private and are not imported. Retained backfill is paged/no urgent old alerts. Preserve unrelated limit-watcher files and all worktrees.
- Existing checkout is used per AGENTS.md; no new branch/worktree merely for a generic skill. Implementation authorization is owner points 1–5; no further design approval round.

## Model routing and owners

Planning, contracts, migrations, integration and final risk judgment: existing primary controller, prescribed `gpt-6.1-sol/high` role; primary session itself is not reconfigured. Independent safe HTTP task: explicit Sol/high (security). Independent extraction/adapters task: explicit Sol/medium. New agents use `fork_turns=none`, narrow file briefs and no nested agents. One final fresh Sol/high whole-change reviewer after integration; reuse implementers for fixes.

## Review Focus

- A later digest must not replace a complete individual description with its shorter summary or trigger another AI batch for the same current link/profile.
- Telegram numeric post links are references; username/contact and bot-start links must not open chats, send commands or become fake jobs.
- A stale fetch/removed digest child must not revive alerts/CV context, while another current source for the same vacancy remains usable.
- Redirects, compressed responses, related JobPosting markup and mutable canonical tags must not redirect private-network requests or poison another job's identity.
- Retrieval failures/partial fallback and a digest's raw parent must not inflate settled quality, become rejection decisions, or yield an authoritative CV context.

## Task 1: Local triage, link identities and configuration (controller)

**Files:** create `src/job_watcher/domain/job_links.py`, `domain/post_triage.py`, `config_content.py`, `tests/unit/test_post_triage.py`; modify `config_live.py`, `scripts/prepare_live_runtime.py`.

**Interfaces:** `canonical_job_link(url: str) -> str | None`; `telegram_post_reference(url: str) -> tuple[str,str] | None`; `triage_post(text: str, urls: list[str]) -> PostTriage`, with kind, candidate links, exact text spans, completeness metadata and conservative blocker hints; `ContentSettings` under `LiveConfig.content`.

- [ ] Write failing cases for single/short/uncertain text, mixed ads/jobs, duplicate links/digests, LinkedIn aliases/tracking, meaningful query IDs, Telegram references versus contacts/start buttons, ambiguous text-only multiple roles and validated limits.
- [ ] Run `.venv/bin/python -W error -m unittest tests.unit.test_post_triage -v`; expect missing-feature failure. Implement pure routing/identity helpers and settings, without final fit rejection.
- [ ] Run triage/admission/live-config tests and Ruff; expect PASS. Commit only this task's files and ledger the result.

## Task 2: Safe public HTTP transport (parallel security agent)

**Files:** create `src/job_watcher/web_reader/safe_http.py`, `tests/unit/test_safe_http.py` only.

**Interfaces:** `fetch_url(url, *, timeout_seconds=15, total_timeout_seconds=30, max_response_bytes=2097152, max_redirects=3, resolver=None, connection_factory=None) -> HTTPDocument`; document has final `url`, `status`, `headers`, `body`, `content_type`, `redirects`. `FetchError` has stable `code`, optional `http_status`, `retry_after`, safe `host`. No dependency on Task 1 settings.

- [ ] Write and run failing tests covering public success, every-hop validation, IPv4/IPv6/mapped/mixed DNS answers, numeric host tricks, actual address pinning and TLS hostname, credentials/ports, redirect cycles/caps, gzip/decompression caps, MIME/HTTP status, timeout/TLS/DNS errors and no secret-header forwarding.
- [ ] Implement stdlib HTTP/TLS connections pinned to the one validated lookup; no browser impersonation, automatic auth or live network in unit tests.
- [ ] Run `.venv/bin/python -W error -m unittest tests.unit.test_safe_http -v` and Ruff; expect PASS. Report files, RED/GREEN evidence, interfaces and limitations; do not commit or touch other files/live services.

## Task 3: Job-page extraction and priority adapters (parallel implementation agent)

**Files:** create `src/job_watcher/web_reader/job_pages.py`, `web_reader/job_adapters.py`, `tests/unit/test_job_pages.py` only.

**Interfaces:** `ParsedJob(url, text, title=None, company=None, application_url=None, source_kind='jsonld')`; `JobPage(jobs: tuple[ParsedJob,...], candidate_links: tuple[str,...]=())`; `PageError(code)`; `extract_job_page(url, body, content_type='text/html') -> JobPage`; `public_api_request(job_url) -> str | None`; `extract_public_api(job_url, payload) -> JobPage`. No transport/config dependency; caller performs fetch safety and canonical identity handling.

- [ ] Establish RED tests for exact/graph/duplicate/multiple/related JobPosting selection, single-job HTML, Teletype article/digest, login/challenge pages, escaped HTML, missing fields and malicious instructions remaining plain data.
- [ ] Add synthetic priority cases: InGameJob URL/canonical/description, LinkedIn public guest-job and hiring-post employer links, WantApply page/data shape and explicit denial; Greenhouse global/EU, Ashby and Lever public API descriptor/parser cases. Never claim a blocked live probe succeeds.
- [ ] Implement only pure parsing/descriptors; no GETs, secret/session access, new dependencies or product files outside scope. Bounded read-only public probes may inspect the private representative URL inventory; never dump vacancy bodies into logs or copy them into Git.
- [ ] Run `.venv/bin/python -W error -m unittest tests.unit.test_job_pages -v` and Ruff; expect PASS. Report RED/GREEN evidence, public APIs and live limitations, without committing.

## Task 4: Versioned general content and durable retrieval storage (controller)

**Files:** create `contracts/content.py`, `matcher/content_repository.py`, matcher migration `010_content_retrieval.sql`, web-reader migration `006_original_retrieval.sql`; modify `contracts/events.py`, infrastructure inbox/topology, `semantic_repository.py`, `content_jobs.py`; tests `tests/unit/test_content_contracts.py`, `tests/integration/test_content_retrieval.py`.

**Interfaces:** `PublicationReference` with exact source/id/revision/hash; `VacancyContent` explicit `telegram_post`/`original_page` origins, key/text/hash/time/provenance/quality; `DescriptionRequest` and `DescriptionResult` version-one envelopes on new routes. Legacy API events remain unchanged. `record_content`, `request_description`, `accept_description_result`, `content_for_publication` are matcher-owned operations; web-reader owns fetch cache/outcomes.

- [ ] RED contract cases for legacy roundtrips, origin/provenance/hash validation, opaque bot content keys versus public links, mismatched refs and unknown output fields. RED DB cases for durable/idempotent requests, stale results, source fallback versus full content priority and cache reuse.
- [ ] Add owning migrations; use shared exact content/job result cache compatibility instead of duplicating semantic results. Preserve matching/feedback profile fences and independent sources.
- [ ] Run unit contract and isolated DB cases; expect PASS including existing semantic/filtering suites. Commit task-owned changes only.

## Task 5: Opportunities, digest reuse and text-first matching (controller)

**Files:** create `matcher/opportunities.py`; modify live processor, feed, repository/identity and content jobs; add `tests/integration/test_opportunities.py` and triage ambiguity tests.

**Interfaces:** `prepare_opportunities(conn, publication, settings, now) -> current opportunities`; matcher-owned root/child/link associations and removal fences. Child identity derives from parent plus canonical job link; normal single-job posts retain existing identities. Current matching links are canonical URL aliases, not Telegram digest body fingerprints.

- [ ] RED integration cases for individual job then repeated digest: one vacancy/current result, preserved source links, zero extra HTTP/AI jobs; tracking/Telegram reference aliases; new digest jobs; no silent first-N loss; mixed ads and post fallback; edits/removals/out-of-order children; unrelated sources surviving removal.
- [ ] Generate eligible post content only for enabled sources under owner content settings. Defer linked jobs until full retrieval or explicit fallback. Preserve rich cached content and future-only feedback when a digest repeats a URL.
- [ ] Uncertain text-only multiple-job segmentation uses exact validated spans through a bounded optional structural-triage job; normal single/link cases add no separate AI call. Never silently select the first role.
- [ ] Run opportunity, filtering, semantic and source identity suites; expect PASS. Commit completed behavior and ledger any necessary interface ruling.

## Task 6: Web worker, source references and end-to-end retrieval (controller)

**Files:** create `web_reader/original_processor.py`; modify runtime dispatch/gates, Telegram reference resolution, content event consumers and CLI; extend integration retrieval tests.

**Interfaces:** web-reader handler consumes new description requests, uses safe transport/parsers and commits cache plus result outbox. Per-host cooldown/cache state is independent of Hirify. Reader resolves only numeric post references in its configured allowlist using its existing exclusive session and dedicated durable requests.

- [ ] RED tests for cached URL fanout, host/Hirify cooldown independence, HTTP status/retry outcomes, current-reference fencing, linked-source fallback and Telegram references without joins/commands/cursor reset.
- [ ] Integrate Tasks 2/3 interfaces. Cache successful requested/final URL aliases only after verified retrieval; no arbitrary canonical-tag cross-site identity poisoning. Paginate resulting jobs and preserve all candidate continuation state.
- [ ] Add bounded retained discovery/retrieval commands with explicit no-urgent backfill; source errors include safe site/actionable reason and never secrets/raw stack traces.
- [ ] Run retrieval/runtime/restart suites; expect PASS. Commit integration after inspecting agent changes and their tests.

## Task 7: Application context, feed and source statistics (controller)

**Files:** modify application contracts/context, writer processor/request parsing, bot application handling, feed/statistics, dashboard assets/provider; add unit/integration context/status cases.

**Interfaces:** new reference/context/draft-request wire versions for general origins; old versions remain strict and readable. Source references pin exact text hash and provenance. Feed separates retrieval error/partial fallback from match rejection. Raw posts, unique jobs and settled outcomes are distinct counters.

- [ ] RED cases for new-origin content/context/request roundtrips through matcher/bot/writer, legacy compatibility, stale/partial context refusal, digest not doubling source yield/token counts, user-visible error and source-link detail.
- [ ] Extend contracts and consumer routes without changing ArtifactStore or existing profile facts. Preserve manual reprocess, delivery/schedule fences and public/private credential boundaries.
- [ ] Run context/writer/bot/feed/stats/dashboard suites and JS/lint checks; expect PASS. Commit task changes and document remaining technical limitations.

## Task 8: Priority evidence, acceptance and live activation (controller + final reviewer)

**Files:** docs/source feasibility, Telegram/Hirify operation, validation and priority proof report; configuration example; final regression fixtures.

- [ ] Exercise current InGameJob, LinkedIn, Telegram-reference/text and WantApply samples. Record canonical identity, usable description/fallback provenance and precise failures. A denial is a named limitation, not an extraction pass.
- [ ] Run `.venv/bin/python -W error -m unittest discover -s tests -v`, Ruff check/format, pip/JS/diff checks and `python3 scripts/run_integration.py`; record expected infrastructure skips separately from real isolated acceptance.
- [ ] Verify new owning migrations and backup restoration on isolated infrastructure. Request one fresh final Sol/high review using the full plan/spec and review focus. Fix important findings through regression RED/GREEN; no duplicate whole-change reviews.
- [ ] Prepare private content settings for all 20 explicitly enabled sources. Backup/stage/drain, apply verified migrations and pinned images, preserve recheck state/cursors, activate and verify workers, duplicate reuse, descriptive errors and all priority coverage. No manual Telegram test messages or automatic historical audit import.
- [ ] Report implemented behavior, actual source coverage and material limitations. Leave unrelated files/worktrees intact; follow repository delivery rules if publication is requested.
