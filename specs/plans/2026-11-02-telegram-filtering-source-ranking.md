# Telegram Filtering and Source Ranking Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** Reduce unnecessary inference while preserving plausible jobs and provide advisory source usefulness statistics and a safe onboarding catalog.

**Architecture:** Matcher owns publication admission, exact-content AI screening, statistics and usage attribution. Existing durable events invalidate stale unsent delivery without cross-schema reads. Collection and AI content eligibility stay separate.

**Tech Stack:** Python 3.11+, Pydantic, PostgreSQL, RabbitMQ, unittest, existing Docker harness.

**Spec:** `specs/designs/2026-11-02-telegram-filtering-source-ranking-design.md`

## Global Constraints

- Unknown/ambiguous vacancies pass local admission; raw Telegram content remains ineligible for AI.
- Preserve approved profiles, quota settings, current identity deduplication, cursors and artifact contracts.
- No new dependencies, source-bot interactions, live source activation or publication.
- Ranking window 30 UTC days; minimum settled sample 20; pending/failed/stale content excluded from usefulness denominator.
- Execute in the existing checkout; preserve other worktrees and existing commits per AGENTS.md.

## Model routing and execution

Tasks 1–4 were implemented inline before the new repository routing policy was
added; preserve their existing plan and evidence. Remaining integration/debugging
uses the existing primary session (the prescribed role is `gpt-6.1-sol`, `medium`;
the active primary model cannot be changed by project configuration). The broad
final review is explicitly delegated to `gpt-6.1-sol`, `high`, with a clean context.
Mechanical verification follows the prescribed Luna/low or Sol/low role when
delegated; existing inline commands remain with this executor. No nested agents.

## Review Focus

- Mixed advertisements and job posts must pass even when an administrative regex matches.
- One locally skipped source must not suppress another admitted source for the same vacancy.
- Late AI results cannot reinstall evaluation after admission/content/policy changed.
- A prompt upgrade must reuse existing validated results without automatically reevaluating all saved jobs.
- Missing token attribution and blocked content must be labelled unknown, never represented as zero-cost or useless.

### Task 1: Conservative admission configuration and domain rules

**Files:** create `config_filtering.py`, `domain/admission.py`, `tests/unit/test_admission.py` under existing package/test roots; modify `config_live.py` and runtime scoping.

**Interfaces:** `AdmissionSettings`; `admit_publication(publication, settings) -> AdmissionResult`; `admission_fingerprint(settings, profiles) -> str`.

- [x] Write preservation tests for short/link-only/mixed ads/jobs, Unreal/systems/HFT without C++, empty structural input, observation-only templates, invalid/unsafe regex configuration and fail-open errors.
- [x] Run `.venv/bin/python -W error -m unittest tests.unit.test_admission -v`; expect missing-feature failure.
- [x] Implement bounded validated templates with full matching, job/link vetoes and default observation mode; add settings only to matcher scope.
- [x] Run admission and live-config unit tests; expect PASS.

### Task 2: Durable publication decisions, reprocessing and delivery fences

**Files:** create `matcher/admission_repository.py`, matcher migration `009_filtering.sql`, `contracts/filtering.py`, `telegram_bot/filtering.py`, bot migration `026_processing_decisions.sql` (choose next free ordinal); modify live processor/runtime, semantic enqueue, events, inbox/topology, bot processor/delivery checks and feed; create `tests/integration/test_filtering.py`.

**Interfaces:** `refresh_admission(conn, publications, settings, profiles, now)`; `admitted_publications(conn, publications)`; `reprocess_publication(conn, config, source_id, external_id, revision, now)`; version-one `vacancy.processing.changed` decisions consumed by bot using monotonic vacancy version.

- [x] Write DB tests for local skips avoiding AI, admitted shared sources surviving another skip, all-skipped invalidation, edits skipped→valid, duplicate deliveries, bounded backfill and exact-revision manual bypass.
- [x] Run targeted isolated DB tests; expect missing-feature failure.
- [x] Persist decisions alongside observations; apply to semantic/nonsemantic paths; invalidate old unsent delivery using event fences, never fabricate rejected evaluations.
- [x] Add CLI preview/reprocess/backfill commands; distinguish filtered/screened/waiting states in feed/status; run unit and isolated DB tests; expect PASS.

### Task 3: Compact combined inference contract and legacy result reuse

**Files:** create `matcher/screening.py` and `matcher/content_jobs.py`; modify semantic prompt/validation, Codex client, semantic repository/cache; extend unit semantic and integration filtering tests.

**Interfaces:** `build_compact_prompt(items, profiles)`; `validate_combined_results(response, items, profiles, options)`; immutable criterion dictionary with scoped evidence expansion; screened-out records keyed by exact content and policy.

- [x] Write tests for compact nonvacancy decisions, missing/false evidence, ambiguous fallback, shared criteria, profile-scoped feedback isolation, legacy full replies and cache compatibility.
- [x] Run unit tests to establish RED.
- [x] Implement union output contract and one-call screening/evaluation; preserve full result validation, prompt requirements and old result-cache lookup; record screening separately from valid-job eligibility.
- [x] Test partial successes, retries, quota deferrals, stale leases/content and conflicting shared-source outcomes; expect PASS. Compare synthetic baseline/new prompt bytes without provider calls.

### Task 4: Source statistics and batch-time cost attribution

**Files:** create `matcher/source_statistics.py`, `tests/unit/test_source_statistics.py`, `tests/integration/test_source_statistics.py`; modify claim/complete accounting, CLI, assistant project-query, dashboard provider/server.

**Interfaces:** `source_statistics(conn, config, now, *, days=30, minimum_sample=20) -> dict`; `wilson_lower_bound(useful, settled) -> float`; source-stats CLI and read-only query/API.

- [x] Write tests for window boundaries, no/low sample, high-volume junk, multi-profile usefulness counted once, waiting/blocked/stale exclusion and exact total reconciliation of estimated batch-source token splits.
- [x] Run tests for RED; implement matcher-owned queries and claim-time attribution, including failed/stale batches; never invent historic attribution.
- [x] Expose read-only CLI/service/dashboard API; test invalid queries and source names with shell metacharacters; expect PASS.

### Task 5: Catalog, usage documentation and acceptance

**Files:** create `config/telegram-sources.example.json`, `docs/telegram-sources.md`, synthetic preservation fixtures; modify source/Codex/operations docs and validation instructions.

**Interfaces:** catalog uses valid disabled/unreviewed `LiveSource` entries with stable distinct IDs; documentation gives metadata-only inspection, activation constraints, status/statistics and reprocessing procedures.

- [x] Test all 18 catalog entries validate and remain inactive, including distinct Gamedevjobs/gamedevjob and passive g_jobbot.
- [x] Document current evaluation gap, restricted content path, optional freelance scope and ranking definitions/coverage limits; no claimed live activation.
- [x] Run `.venv/bin/python -W error -m unittest discover -s tests -v`, Ruff check/format, `git diff --check` and `python3 scripts/run_integration.py`; expect PASS with ordinary infrastructure skips distinguished from isolated acceptance.
- [x] Request one fresh whole-change review; fix material findings with regression tests; report verified changes and concrete remaining source-access/content blockers. Do not push or merge.

### Authorized rollout follow-up

The owner requested the next steps and confirmed that none of the new sources
had been reviewed. Deploy the implementation while keeping those sources
disabled. This follow-up preserves the approved design and does not authorize
Git publication, new collection permissions or additional AI-content adapters.
Operational migration/recovery judgment remains with the existing primary
session under the Sol/high policy.

- [x] Resolve the 18 peers using metadata-only inspection; stage pinned,
  disabled, unreviewed private entries and preserve existing source cursors.
- [x] Drain actors and create coordinated database, role, queue and private-file
  backups; verify full database restoration and schema ACLs with no network.
- [x] Apply the two additive migrations and activate pinned service images and
  validated scoped configurations.
- [x] Fix the discovered web-reader heartbeat gap during a persisted Hirify
  block/cooldown. Establish the regression failure before adding the waiting
  heartbeat; preserve the provider restriction and existing failed jobs.
- [x] Restore the previous matching-recheck state, prepare content bindings
  without inference, release owned drains, and restart configured host workers
  and the local dashboard. Verify authenticated source statistics.
- [x] Correct shared criterion references inside concerns after live evidence
  exposed validation retries. Preserve profile-scoped authority checks, test
  blocker/unknown routing and cross-profile rejection, and revalidate the three
  captured replies under their original batch without additional inference or
  token accounting changes.
- [x] Finish fresh isolated acceptance for the heartbeat follow-up and record
  rollout evidence and remaining source/account-access prerequisites.
