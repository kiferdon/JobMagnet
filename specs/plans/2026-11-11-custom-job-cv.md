# Custom job URL CV preparation implementation plan

> **For agentic workers:** Use `superpowers:executing-plans` for the assigned
> implementation unit; no nested subagents. Checkboxes track execution.

**Goal:** Let the owner prepare and explicitly generate a CV from an unsaved
public job URL through `/do`.

**Architecture:** Add explicit custom-preparation intent and owner-provenance
durable retrieval events. Reuse web-reader safety and existing application
context, preparation UI, writer contracts and ArtifactStore.

**Tech Stack:** Existing Python 3.11+, PostgreSQL, RabbitMQ and unittest stack;
no additional paid services or dependencies proposed.

**Spec:** `specs/designs/2026-11-11-custom-job-cv-design.md`; existing original
retrieval design remains authoritative for safety and source boundaries.

## Global constraints

- Preserve `job-watcher-spec.md`, legacy contracts, service-owned schemas and
  versioned durable events with UTC timestamps.
- Owner-only requests/callbacks; exact complete content/hash; no fake Telegram
  publication, scored evaluation, source admission, alerts or digest mutation.
- Keep template/language choice and explicit Generate PDF; exchange artifact
  IDs, never binaries/container paths; no automatic applications.
- No live DB mutations, deployment, commit/push, unrelated untracked changes,
  `docs/superpowers` edits or `codex_limit_watcher` work in this assignment.
- Stay on current project branch unless isolation is specifically needed; do
  not introduce a generic worktree/approval gate.

## Review focus

1. Terminal async outcome racing an assistant checkpoint remains terminal.
2. Restart/duplicate delivery emits one effective manual card and draft.
3. Stale/cancelled and wrong-owner results/callbacks cannot revive work.
4. Draft request before writer content delivery retries without using wrong text.
5. Saved URL reuse, listing rejection and exact content preservation do not
   silently change ordinary card lookup or matching/digest behavior.

## Task ledger and routing

| Task | Owner | Model / effort | Status / evidence |
| --- | --- | --- | --- |
| Design and plan | planning agent | `gpt-6.1-sol` / `high` | Complete; defaults documented |
| MY.GAMES adapter | parser implementer | `gpt-6.1-sol` / `medium` | Complete; 38 parser tests and exact-page HTTP 200 smoke |
| End-to-end custom preparation | one workflow implementer | `gpt-6.1-sol` / `medium` | Complete; isolated custom/backup regression checks passed |
| Broad final risk review | one fresh reviewer | `gpt-6.1-sol` / `high` | Complete; both P2 findings fixed and scoped re-review approved |

Check the live allowlist before each spawn and explicitly set model, effort,
`fork_turns="none"`. Parser and workflow scopes are disjoint; serialize any
shared-file adjustments. Reuse implementers for fixes.

## Task 1: MY.GAMES parser support

**Files:** Modify `src/job_watcher/web_reader/job_pages.py` and
`tests/unit/test_job_pages.py`; synthetic fixture only if existing test style
needs it. No other scope without coordination.

**Interfaces:** Existing job-page extraction entry point and output shape remain
unchanged. Recognize `careers.my.games/<locale>/<numeric-id>` and return the
unique scoped title and full detail article.

- [x] Add failing synthetic tests for the sampled structure, full section and
  remote/geography text retention, unrelated forms/footer exclusion, missing or
  duplicate headers/articles, locale variation, wrong host/path and listing.
- [x] Run the focused test module and record the expected extraction failure.
- [x] Implement a narrowly scoped adapter using existing extraction helpers;
  preserve existing structured-data/API preference and failure taxonomy.
- [x] Run `.venv/bin/python -W error -m unittest discover -s tests/unit -p
  'test_job_pages.py' -v` and Ruff on touched files; verify the exact supplied URL
  read-only and report title, extraction status and completeness, not page body.

## Task 2: One end-to-end custom preparation implementation unit

**Files and responsibilities:**

- `src/job_watcher/contracts/assistant.py`, `assistant/codex.py`,
  `assistant/actions.py`: `prepare_custom_job` action, interpretation/schema,
  dispatch and durable pending/final summaries.
- `src/job_watcher/contracts/content.py`, `contracts/events.py`,
  `contracts/json_schema.py` where registered: versioned custom request/result
  payloads and honest owner-request provenance; preserve old schema behavior.
- `src/job_watcher/web_reader/original_processor.py` and web-reader event
  dispatch/repository registration: share safe retrieval via hooks/subclass.
- `src/job_watcher/telegram_bot/assistant_cards.py`, `assistant_repository.py`,
  `application_events.py`, `preparation_repository.py` and current runtime event
  dispatch: durable custom request/result handling, manual target/context,
  card/preparation reuse, settlement and owner/cancellation fences. Add a focused
  custom-preparation module if needed rather than enlarging unrelated modules.
- New next-numbered `telegram_bot/migrations/*_custom_job_preparation.sql`:
  bot-owned durable request/manual target state and uniqueness constraints;
  web-reader/writer migrations only if existing stores cannot safely represent
  new keyed content. Never edit a previously applied migration.
- `src/job_watcher/application_writer/content.py`, `processor.py`,
  `repository.py` and relevant service subscriptions/topology: consume custom
  content result independently and retain exact key/hash; existing V4 draft flow.
- Tests: assistant contract/interpretation/card unit tests, new focused custom
  preparation unit/integration tests, original processor and writer integration
  tests; update `docs/operations.md` for capability and honest unsupported cases.

**Interfaces:** Define `PrepareCustomJobAction(kind="prepare_custom_job", url)`
with existing action identity conventions. Add separate version-1 custom
description request/result payloads with opaque request ID, owner ID, URL and
success/failure content metadata. Choose consistent event names at registration
and test producer/consumer compatibility. Reuse `ApplicationContextV2`,
`ContentReferenceV2`, `DraftRequestV4` and `ArtifactStore` unchanged where their
validated invariants permit; add compatibility-preserving explicit types only
when necessary. No invented publication identity.

- [x] Add failing contract/interpretation tests for English first-CV URL,
  `preparecv(URL)` and ordinary lookup/revise regressions; validate URL, unknown
  fields and owner checks using existing conventions.
- [x] Add failing isolated end-to-end tests: unsaved URL pending → successful
  retrieval → manual Prepare CV card → template/language → explicit Generate PDF
  → V4 exact-hash request → artifact delivery; saved complete URL reuses context.
- [x] Add failures/recovery assertions for every Review focus item plus unsafe
  redirects/private DNS, failed/listing/ambiguous retrieval, retry exhaustion,
  result redelivery, queue isolation and no matcher/digest/alert admission.
- [x] Run focused tests to demonstrate missing action/flow failures, then
  implement contracts, transactional persistence/outboxes, shared retrieval,
  independent writer consumption, manual card and outcome settlement as one
  coherent change. Follow existing `save_assistant_action` terminal-state and
  `complete_assistant_task` reread patterns; never overwrite a settled result.
- [x] Run focused new tests and related original/card/writer regressions. Run
  `.venv/bin/python -W error -m unittest discover -s tests -v` and
  `.venv/bin/python -m ruff check .` (or documented installed Ruff entry point).
- [x] Run fresh isolated PostgreSQL/RabbitMQ migration/integration checks using
  the controller's private test setup and `python3 scripts/run_integration.py`
  where Docker is available. Verify restart/replay and migration backup restore;
  report unavailable infrastructure explicitly. Never use production schemas.
- [x] Update capability documentation and ledger with exact checks/results;
  report files, acceptance outcomes and remaining limitations without claiming
  a live deployment or automatic first-request PDF generation.

## Task 3: Single broad final review

**Routing:** `gpt-6.1-sol`, `high`; read-only review by a fresh agent, no nested
delegation. Review the integrated implementation once after tests, concentrating
on authorization, SSRF policy reuse, cross-service contracts/queue durability,
migrations/restore, async races, content hashes, and exclusion from matching and
planned delivery. Check both task deliverables against the design. Return
concrete findings with file references; send fixes back to their implementer.

- [x] Resolve findings and rerun checks affected by the fixes.
- [x] Controller verifies final working-tree scope and reports behavior, checks,
  blockers and remaining local changes. Publication requires the owner's
  separate delivery instruction; this plan does not authorize it.

## Final validation and local activation

Implemented on `main`; no commit or push requested/performed. Existing unrelated
untracked watcher work was preserved. Both review findings are fixed: saved
context reuse respects invalidation, and asynchronous results preserve only
outstanding questions without reviving child-resolved clarifications.

- Final ordinary discovery passed: 1,094 tests run, 454 infrastructure skips; Ruff
  and whitespace checks passed. Scoped custom/backup checks: 15 passed.
- Full isolated acceptance `jwtest-6ce9f6af4d01`: 454 integration tests passed,
  623 unit tests run with two intentional skips; suite passed, compiler/privacy/local/live
  synthetic/restart/replay checks passed. The normal test-image build twice
  encountered a package-index outage. The successful run reused the unchanged
  pinned dependency image and overlaid verified final application code, tests
  and scripts; acceptance stages and tests were not bypassed.
- A private full database archive was saved and validated; new custom request,
  context and session restoration was separately tested in isolated PostgreSQL.
- Local activation applied only the additive bot migration and recreated bot,
  web-reader and writer. Loaded configuration fingerprints were preserved; all
  three services and host workers are healthy. Rollback image tags are retained,
  and the four standard project aliases point to verified images for later starts.
- Live web-reader smoke for the supplied MY.GAMES URL: HTTP 200, one UI Engineer
  job, complete 2,777-character description. Independent custom event bindings
  are installed only for web-reader, bot and writer. No old request was replayed
  and no actual owner CV/model call was triggered during verification.

Owner can retry `/do generate cv for this job <URL>`, then select Prepare CV,
template/language and Generate PDF. Unsupported public page layouts or access
restrictions return retrieval failures.
