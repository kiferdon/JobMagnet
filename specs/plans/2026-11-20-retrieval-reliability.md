# Retrieval Reliability Implementation Plan

> **For agentic workers:** after implementation is separately authorized, use
> `superpowers:executing-plans` task by task, or explicitly scoped delegation
> under `specs/model-routing.md`. This document is a proposal, not permission
> to implement, install, deploy, replay production work, commit or publish.

**Goal:** recover supported exact jobs across regional links, primary-author
comments, varied headings and unreliable public addresses; identify remaining
JavaScript/access failures honestly.

**Architecture:** preserve pure extraction and web-reader's exclusive safe-fetch
boundary. Version discovery evidence and replace matcher-owned scope snapshots;
retain existing content, application, owner and delivery fences. Optional local
rendering follows exact public data recovery and a separate feasibility exit.

**Tech stack:** current Python 3.11+, Pydantic, PostgreSQL, RabbitMQ, unittest,
Ruff and Docker Compose. Core tasks add no dependency. Renderer dependencies and
deployment topology are deliverables of Task F, not assumptions.

**Spec:** [proposal](../designs/2026-11-20-retrieval-reliability-design.md).

**Execution authorization:** owner approved ordered implementation on 2026-11-20 ("Okay, go with the order"). Runtime work follows this plan; production deployment/replay and publication remain separate. Execution ledger: `private/implementation/retrieval-reliability-20261120/progress.md`.

## Global constraints

- Preserve prior approved specifications, completed local work, dirty checkout
  and current branch. Follow `job-watcher-spec.md` and `AGENTS.md`; no retroactive
  rewriting of the generic extraction plan or new publication authority.
- Service-owned schemas/events; UTC timestamps; durable outbox, confirmations,
  idempotency and acknowledgement after persistence remain mandatory.
- No new paid API/hosting, login automation, CAPTCHA bypass, private session or
  credential forwarding, arbitrary crawling, AI extraction or automatic applies.
- Keep complete exact content/hash/provenance and all restrictions. Discovery,
  HTTP 200 and a shell are not successful description retrieval.
- Keep current 15-second hop/30-second total, three-redirect, 2 MiB response and
  two-global/one-per-host request bounds; new recommended sub-budgets appear below.
- Task models: implementation/fix loops `gpt-6.1-sol` / `medium`; architecture,
  Task F and final security/durable judgment `gpt-6.1-sol` / `high`. Mechanical
  1–2-file work may use `gpt-6-luna` / `low`, fallback Sol / `low`. Check the live
  allowlist; explicit model/effort and `fork_turns="none"`; no nested agents.

## Review focus

| Risk | Owning acceptance test |
| --- | --- |
| Same-name/lookalike commenter or unrelated primary card supplies a link | Task 2: exact author/post keys only; ambiguous keys fail closed |
| Unchanged source revision, edited/deleted comment, or out-of-order refresh revives an old job | Task 2: generation/scope replacement, empty/partial snapshots, late result fences |
| A second DNS address or browser subrequest bypasses private-network/TLS limits | Task 3 all-answer/attempt tests; Task F adversarial egress matrix |
| Unicode/title fixes merge roles or omit outer residence/salary restrictions | Task 1 positive/negative corpus with exact retained-text assertions |
| Replay/contract rollout duplicates alerts or crosses owner-service boundaries | Tasks 5–6: source-only selection/apply, custom-reference rejection, v1/v2 restart and delivery invariants |

## Priorities and execution ledger

Execute Tasks 1 → 2 → 3 → 4 → 5 → 6. Shared-file edits are serialized; Task F
may follow Task 4 and does not block shipping the safe core. Every task records
changed files, acceptance outcomes, commands/skips and unresolved evidence in
`private/implementation/retrieval-reliability-<date>/`; reuse its implementer for
fixes. One broad Sol/high review at Task 6, including Task F only if completed;
no repeated unchanged reviews. Escalate repeated evidenced failures through Sol
medium then high.

| Task | Owner/model/effort | Status | Exit evidence |
| --- | --- | --- | --- |
| This proposal and plan | planner, Sol/high | Written | Current code + private four-URL diagnostics; no new live probes |
| 1. Shared extraction/admission | implementer, Sol/medium | Proposed | Deterministic corpus green |
| 2. Discovery lifecycle | implementer, Sol/medium | Proposed | v1/v2, cache and graph integration green |
| 3. Transport reliability | implementer, Sol/medium | Proposed | Adversarial DNS/TLS/deadline tests green |
| 4. Exact shell data recovery | implementer, Sol/medium | Proposed | Evidenced adapter or named unsupported outcome |
| F. Renderer feasibility | planner/security worker, Sol/high | Proposed, optional | Containment/resource proof or explicit stop |
| 5. Visibility and selective replay | implementer, Sol/medium | Proposed | Safe status and dry-run replay tests green |
| 6. Evaluation/release gate | verifier, Sol/high; routine commands Luna/low or Sol/low | Proposed | Fresh isolated checks, measurements and one review |

## Task 1: Generalize link admission and single-role structure

**Files:** modify `src/job_watcher/domain/job_links.py`,
`src/job_watcher/web_reader/{job_pages.py,readable_pages.py}`;
extend `tests/unit/{test_readable_job_pages.py,test_job_pages.py,test_post_triage.py}`;
create `tests/fixtures/retrieval_reliability/` with synthetic HTML and
`manifest.json` containing role/identity/retained-restriction labels and a held-out
split. New names are proposed.

**Interfaces:** keep `canonical_job_link()`, `candidate_job_link()` and
`extract_job_page(url, body, content_type) -> JobPage`. Add pure
`readable_pages.detection_text(value: str) -> str`; use it only for classification.
`post_links()` recognizes/deduplicates admitted canonical candidates while the
later discovery scanner retains raw hrefs.

- [ ] Write and run failing tests: regional/slugged/query LinkedIn job links,
  wrappers, path/query ID conflicts, duplicate conflicting query IDs, shortlink
  handoff, lookalike hosts and unknown query isolation. Canonical job `4484866552`
  must be discovered from a synthetic regional anchor, without claiming a fetch.
- [ ] Add structure tests: one title plus 4+ `h1` sections; English/Russian
  section synonyms; mathematical-bold headings/emoji bullets; nested coherent
  description with outer residency/compensation restrictions. Assert original
  Unicode survives extracted text/hash. Negative pairs cover independent roles,
  editorials, listings, contact pages, previews, login and recommendations.
- [ ] Implement semantic title/section handling without weakening negative
  evidence or structured adapter identity. Evaluate the held-out split without
  tuning its labels; any false identity/role acceptance blocks completion.
- [ ] Run `.venv/bin/python -W error -m unittest tests.unit.test_readable_job_pages tests.unit.test_job_pages tests.unit.test_post_triage tests.unit.test_original_refusals -v`.
  Exit: all pass; the synthetic Supercell-shaped page produces one whole job;
  prior ATS/MY.GAMES/generic cases remain unchanged. No new live probe in planning.

## Task 2: Discover author links with versioned replacement semantics

**Files:** modify `src/job_watcher/contracts/{content.py,events.py}`,
`src/job_watcher/config_content.py`,
`src/job_watcher/web_reader/{job_pages.py,original_processor.py}`,
`src/job_watcher/matcher/{content_repository.py,opportunities.py,content_jobs.py,live_processor.py}`;
create `src/job_watcher/web_reader/linkedin_discovery.py`,
`src/job_watcher/matcher/discovery_repository.py`,
`src/job_watcher/web_reader/migrations/007_retrieval_versions.sql`,
`src/job_watcher/matcher/migrations/013_link_discovery.sql`.
Extend `tests/unit/{test_content_contracts.py,test_contracts.py,test_live_config.py}`,
`tests/integration/{test_original_processor.py,test_opportunities.py,test_custom_preparation.py,test_application_writer.py}`;
create `tests/unit/test_linkedin_discovery.py`. Confirm migration ordinals before
implementation if other local work added newer files.

**Interfaces:** propose `ParsedDiscovery` in `linkedin_discovery.py` and optional
`JobPage.discovery`; pure `discover_post_links(post_url, card, author_key)` returns
bounded observations without network/timestamps. Processor supplies verified
document provenance/time. Define `DescriptionRequestV2`, `DescriptionResultV2`,
`LinkDiscoverySnapshot` and `DiscoveredJobLink` with the fields/invariants in the
design. Register only `vacancy.description.requested` and
`vacancy.description.resolved` at envelope version 2; keep version 1 and
Telegram-reference/custom routes unchanged. Custom v1 has
no generation field or new bot storage; preserve the existing immutable
request-ID, pending/owner/target/cancellation fences. V2 content results may also
carry the post snapshot.
`discovery_repository.apply_snapshot(conn, result, now) -> set[UUID]` atomically
updates only its scope and returns affected vacancies; no external I/O.

- [ ] Pin v1 round trips and strict v2 validation, including empty discovery,
  payload-size limit, public URLs, UTC, missing/conflicting attribution and no
  comment content masquerading as `VacancyContent`. Add consumer-first v2 source
  result decode support to matcher before enabling source-v2 producers. Custom
  requests/results stay v1; shared processor maps nonempty internal discovery to
  v1 `listing`, empty discovery to a named `failed` result. Existing bot/writer
  consumers need no custom-v2 migration or replay feature. Pin their existing
  non-CV listing behavior and cancelled/duplicate/late immutable request checks.
- [ ] Pin primary-author top-level comments: stable ID or exact canonical profile
  reference succeeds; same display name, mismatched metadata, nested reply,
  unrelated post/recommendation and missing identity fail. Scan only delivered
  HTML, at most 100 comments/20 admitted links; limit/truncation yields partial.
- [ ] Persist matcher generation in the current request slot and immutable
  scope snapshots/edges. Replace that scope's set, including empty; preserve
  direct-parent and other-scope/source edges. Test edited/absent comments at an
  unchanged publication revision, two refreshes arriving backwards, duplicate
  results, partial/failed refresh, late linked content and source removal. No
  obsolete binding may re-enter current AI/CV context; underlying jobs are not
  globally marked removed merely because a public comment disappeared.
- [ ] Add extraction/config fingerprint to web cache identity and a validated
  `discovery_cache_ttl_seconds=900` setting. Old cache is a miss for v2 discovery;
  hits preserve observed time and rebind source/owner/request fields only. Force
  refresh gets a new generation and bypasses its cache; the existing terminal
  request-ID short circuit cannot suppress it. Test source-v2↔custom-v1 complete
  cache reuse: strip v2-only wire fields for custom, and treat legacy entries as
  misses for source discovery. Custom requests never allocate a source generation
  or reuse a terminal ID for replay. Pin restart/outbox redelivery and no duplicate
  alerts or evaluations.
- [ ] Run `.venv/bin/python -W error -m unittest tests.unit.test_linkedin_discovery tests.unit.test_content_contracts tests.unit.test_contracts tests.unit.test_live_config -v`;
  run the named integration modules through the fresh isolated harness at Task 6
  (ordinary skipped discovery is insufficient). Exit: second LinkedIn-shaped
  fixture reaches its independently fetched complete original; first reaches a
  separate timeout result without a fabricated post description.

## Task 3: Fall back among validated public addresses within one budget

**Files:** modify `src/job_watcher/web_reader/{safe_http.py,original_processor.py}`,
`src/job_watcher/config_content.py`, `tests/unit/{test_safe_http.py,test_live_config.py}`,
`tests/integration/test_original_processor.py`. Extend Task 2 typed diagnostics.

**Interfaces:** `_resolve()` returns a deduplicated validated tuple of addresses.
Add backward-compatible `fetch_url()` keywords `max_address_attempts=2`,
`max_total_attempts=6`, `address_timeout_seconds=5`. Preserve existing factory,
resolver and cancellation seams. Stage/attempt metadata belongs on `FetchError`
and safe result diagnostics, not raw exceptions. Keep `before_request(url)`
compatible and account for every actual socket attempt/cooldown in the processor.

- [ ] Write failing tests for first-address connect/header timeout then success,
  IPv6/IPv4 alternatives, duplicate answers, all failures and exhaustion. Assert
  every original DNS answer is validated before any contact, private/mixed and
  rebinding hosts open zero sockets, and every connection uses pinned IP plus
  original TLS hostname. Certificate errors, HTTP 403/999/challenge, and partial
  bodies never trigger blind address retries or successful parsing.
- [ ] Implement sequential fallback only before accepted headers, capped at two
  addresses/hop and six sockets/fetch. Five seconds caps address establishment/
  headers; accepted body reads use the remaining hop/total budget. DNS, hooks,
  cooldowns, retries, redirects and reads share the original absolute deadline;
  response sizes and stuck resolver thread bounds remain intact.
- [ ] Pin connect/TLS/header/body diagnostics, body discard, six-attempt cap,
  per-host reservations and retry-after/backoff behavior with fake-clock/factory
  tests; ensure no total budget is multiplied by address count or worker retries.
- [ ] Run `.venv/bin/python -W error -m unittest tests.unit.test_safe_http tests.unit.test_live_config tests.unit.test_original_refusals -v`.
  Exit: safety and bounds pass; Playrix-like transport can reach a shell fixture,
  which still cannot produce complete content. Alternate-address success on one
  observed CDN response is not proof the live network issue is solved.

## Task 4: Recover evidenced exact public data, classify shells

**Files:** modify `src/job_watcher/web_reader/{job_adapters.py,job_pages.py,original_processor.py}`,
`tests/unit/test_job_pages.py`, `tests/unit/test_readable_job_pages.py`,
`tests/integration/test_original_processor.py`; create
`tests/unit/test_shell_recovery.py`. Record endpoint evidence in the private task
directory; add a targeted adapter only if the evidence below supports it.

**Interfaces:** retain `public_api_request(job_url)` and
`extract_public_api(job_url, payload) -> JobPage`. Any new embedded selector has
explicit field paths and requested-job identity. Use typed diagnostics for
`render_required` versus `unsupported_extraction`; existing `missing_description`
remains valid when the reason is unknown.

- [ ] During authorized implementation, inspect already captured shell/asset
  references and documented public sources. A candidate endpoint requires
  evidence of unauthenticated intended use, exact identity/locale mapping and
  bounded safe retrieval; do not guess endpoint families. If absent, record the
  concrete gap and proceed with shell classification only.
- [ ] Test exact payload recovery versus another ID, ambiguous jobs, unknown
  description fields, malformed metadata, language/query mismatch, login/challenge
  shell and missing restrictions. A 200 shell is never complete. Implement only
  the evidenced selector, preserving existing structured/API/HTML precedence.
- [ ] Run `.venv/bin/python -W error -m unittest tests.unit.test_shell_recovery tests.unit.test_job_pages tests.unit.test_readable_job_pages -v`.
  Exit: exact adapter recovery is proven or the target has an honest unsupported/
  render-required result. Lack of a Playrix endpoint does not block safe core work.

## Task F: Optional local renderer feasibility and exit decision

**Model:** Sol/high. **Dependency:** Task 4. **Deliverables, no production API
assumed:** private `renderer-feasibility.md`, `renderer-adversarial-results.json`,
dependency/build-size and CPU/RAM measurements, and proposed
`specs/designs/<date>-local-renderer-boundary-design.md` plus its small implementation
plan only if feasible. This phase is optional; inclusion was selected by the owner.

- [ ] In an isolated disposable environment during authorized execution, prove a
  fresh unprivileged renderer can have **only** policy-proxy/pinned egress with
  default-deny non-proxy egress; show
  namespace/firewall/network topology, TLS hostname handling and failure behavior
  on the supported Docker host. Inventory exact browser/library versions,
  licensing, download/image size, OS sandbox and deployment dependencies. No
  additional hosting/API purchase or login session.
- [ ] Attempt private/mixed DNS, rebinding, redirect and nested navigation escape,
  scripts/images/iframes, XHR/fetch, WebSocket, WebRTC/STUN/TURN, direct UDP/QUIC,
  serviceworker, downloads, local-file schemes and inherited proxy/cookies.
  Test cancellation/crash, certificate error,
  queue restart and sandbox-unavailable fail closed. A route callback without
  demonstrated OS/egress containment fails this exit.
- [ ] Measure one context/page and one global renderer, 15-second render cap
  inside 30 seconds total, 50 requests, 8 MiB aggregate wire/decoded, 2 MiB DOM,
  one CPU/512 MiB. Verify proxy host cooldowns and all requests/bytes count; report
  which legitimate pages cannot fit. Run exact-job validation on rendered output
  without mixing comments/recommendations or weakening the complete-content rule.
- [ ] **Exit:** if proof passes, define a concrete versioned request/result or
  local-process interface, queue/budget ownership, pinned egress implementation,
  renderer build/compose/profile, and validated `rendering.enabled=false`
  configuration in the follow-on plan before implementation. If any boundary or
  resource claim cannot be proved, stop renderer work, retain disabled state and
  expose `renderer_unavailable`/`render_required`. No speculative runtime API is
  prescribed by this plan; core Tasks 1–6 remain independently deliverable.

## Task 5: Expose actual causes and provide bounded current-only replay

**Files:** modify `src/job_watcher/cli.py`,
`src/job_watcher/matcher/{feed.py,content_repository.py}`,
`src/job_watcher/dashboard/static/{app.js,index.html}`, `docs/operations.md`,
`tests/integration/test_monitor_feed.py`, `tests/unit/{test_dashboard.py,test_cli.py}`;
create `src/job_watcher/matcher/retrieval_replay.py`,
`tests/integration/test_retrieval_replay.py`.

**Interfaces:** `retrieval_states()` adds stage, safe target, code, retry
eligibility/date, version and bounded attempt count. New
`plan_retrieval_replay(conn, selection, limit, now)` is read-only;
`apply_retrieval_replay(conn, manifest, now)` rechecks matcher-owned current source
references and enqueues through normal durable source requests with new
generations and `notify=false`. Both functions reject custom/owner-request
references; neither reads bot tables. Custom replay is deferred; no bot replay
command/event or generation persistence is part of this plan.
Proposed CLI `matcher replay-retrieval --manifest PATH --dry-run` defaults to
dry-run; `--apply` is explicit, limit 50/run, accepted range 1–200, no unbounded loop.
Register the command in `src/job_watcher/cli.py`; the existing matcher
`__main__.py` only forwards to that shared CLI.

- [ ] Test visible missing/unsupported/render-required/access-denied/network
  stages, pending/scheduled retry, stale/removed scope and actual AI scoring.
  Keep exact public links available to the owner but sanitize operational query
  strings, credentials and paths; escape untrusted message text in the dashboard.
- [ ] Manifest selects only an exact current matcher-owned source reference,
  target, failure
  class, old version and desired extractor version. Test source edits/deletion
  between preview/apply, concurrent retries, duplicate manifest, another active
  source and late outcomes. Test custom IDs, owner references and custom routes
  are rejected at selection **and** apply, including a tampered manifest, without
  any bot-schema query. No historical/cursor reset,
  global history import, duplicate urgent alert, digest schedule/snapshot change
  or custom-request mutation. Custom replay remains deferred.
- [ ] Run `.venv/bin/python -W error -m unittest tests.unit.test_dashboard -v`;
  add isolated replay/feed tests to Task 6. Exit: finite reviewable dry-run output
  and idempotent synthetic apply; **do not run production replay** for this task.

## Task 6: Evaluate, review once and prepare a release runbook

**Files:** update `docs/operations.md`; create
`scripts/evaluate_retrieval.py`, `tests/unit/test_retrieval_evaluation.py` and
private `evaluation.json`/`release-checklist.md`. Preserve held-out manifest labels.

- [ ] Evaluate synthetic train/held-out positive/negative corpus and privately
  label captured markup. Report precision/recall denominators, exact identity,
  role completeness and every seeded restriction. No scope/identity false
  acceptance or omitted seeded restrictions is acceptable. Distinguish discovery,
  transport and complete extraction rather than a single “success” counter.
- [ ] During separately authorized implementation verification, perform bounded
  current safe live checks of the four inputs and similar held-out layouts,
  recording blocked outcomes honestly. Measure p50/p95 per-stage/end-to-end time,
  bytes, attempts and optional rendering resources. Report selection/sample size;
  the proposed 95% within 30 seconds is not a proven target. A timeout and 200 shell
  stay in the failure denominator for complete-recovery coverage.
- [ ] Run `.venv/bin/python -W error -m unittest discover -s tests -v`,
  `.venv/bin/ruff check .`, changed-file `.venv/bin/ruff format --check <files>`,
  `.venv/bin/python -m pip check`, `python3 scripts/run_integration.py`, and
  `git diff --check`. Require fresh isolated DB/broker/migration/restart/backup
  restoration acceptance, v1/v2 routing and normal/custom ownership; record skips
  and unavailable infrastructure rather than reusing historical success.
- [ ] Obtain one broad Sol/high builder/security/durable review of the final
  delta and evidence. Fix defects with the implementer; repeat only affected
  checks. Stop on unresolved authorization, identity, SSRF, stale-result or
  delivery risks; no new approval gate for already authorized routine fixes.
- [ ] Prepare the later-deployment runbook: protected full backup + isolated
  restore, coordinated drain, consumer-first compatible migrations/recreate,
  extractor/cache version change, small core canary, optional renderer canary
  disabled until Task F passes, dry-run current-only replay, finite apply and
  observation. Rollback keeps additive history and drains v2 before old code;
  disable new producers/renderer first. Deployment/replay/publication require
  their own owner instruction and are not execution steps in this plan.

**Final acceptance:** independently report the four stage-by-stage outcomes in
the design, generalization/negative-corpus results, actual checks and remaining
blocked sources. Do not equate discovery, a timeout retry, transport recovery,
shell rendering, or synthetic success with a fresh complete live vacancy.
