# Generic job extraction and LinkedIn hiring posts implementation plan

> Use `superpowers:executing-plans` for this single coherent task. The owner
> authorized implementation; no new routine approval gate. Follow AGENTS.md and
> preserve the existing dirty checkout. No commits, branches, production restart,
> replay, deployment or publication are part of this implementation request.

**Goal:** Recover conservative exact-job descriptions from readable HTML and
public LinkedIn hiring posts while preserving current transport/provenance/CV
contracts and reporting unrecoverable content honestly.

**Architecture:** Pure deterministic extraction and local link admission retain
existing structured/ATS and proven adapter precedence. Web-reader continues to
own every external request; matcher continues to own opportunities, current
content and requested/redirected URL provenance. No new service, paid API or
schema version is required for exact complete post descriptions.

**Stack:** Existing Python 3.11+, stdlib HTML/JSON parsing, Pydantic, PostgreSQL,
RabbitMQ, unittest, Ruff and isolated Docker harness; no new dependencies.

**Spec:** [design](../designs/2026-11-20-generic-job-extraction-design.md), plus the
existing original-retrieval and custom-URL designs linked there.

## Model routing and ledger

| Work | Model/effort | Status |
| --- | --- | --- |
| Design and this plan | `gpt-6.1-sol` / `high` | Written; actual code inspected |
| Task 1 implementation, integration, fix loops | `gpt-6.1-sol` / `medium` | Complete; focused138 and PostgreSQL96 pass |
| One broad final provenance/security/durable-path review | `gpt-6.1-sol` / `high` | Complete; scoped fixes approved |

Controller delegates with explicit model/effort and `fork_turns="none"` only
after checking the live allowlist. No nested subagents or duplicate reviews.
Keep compact implementation/check reports in
`private/implementation/generic-extraction-20261120/`; controller progress ledger
is `progress.md`. Escalate repeated evidenced failures through Sol medium then
high, never to a silently substituted pricier model.

## Global constraints

- Preserve `job-watcher-spec.md`, authoritative prior contracts, existing dirty
  custom/MY.GAMES work and all unrelated files. Baseline copies are in
  `private/implementation/generic-extraction-20261120/baseline/`.
- Maintain current configurable time, response/depth, redirect and concurrency
  bounds, DNS/TLS pinning and every-hop revalidation. No arbitrary crawling,
  browser framework, JavaScript execution, credentials or authentication bypass.
- Keep exact source revision/hash, content hash and request/owner identity,
  cache rebinding, outbox confirmations, retries, late-result fences and service
  schemas. No new wire shape, migration or incomplete-original content allowance.
- `original_page` describes fetched web origin. `adapter="linkedin_post"` plus
  the exact post URL identifies a complete direct public post; it does not claim
  employer verification. Linked external originals retain their own identities.
- Incomplete/uncertain content is not a suitability rejection or authoritative CV
  context. Do not retain a brief public post as complete just because its external
  destination is inaccessible. No new AI extraction/triage invocation.
- Private real-page fixtures/descriptions/contact details stay out of Git/logs;
  tests use synthetic text. Live checks are bounded/read-only and use safe HTTP.
- Mellow shells require explicit per-target limitation unless a supported,
  narrowly verified public endpoint can actually recover their exact job.

## Review focus

1. A LinkedIn share URL can differ from structured activity URL: prove main-card
   URN binding independently of comment exclusion and never trust canonical tags.
2. A comment/recommended card may contain the only rich description/job link:
   primary-post extraction must ignore it, even with identical CSS classes.
3. A long article/event or job listing may repeat hiring/skills words: it must
   not become one complete vacancy or replace the requested job.
4. An innocent-looking external Apply link or wrapper may redirect to a blocked
   address: candidate admission cannot bypass the transport or create aliases.
5. Cached normal/custom results can cross paths: owner/source/parent/notify and
   exact hashes must be rebound without inheriting another request's provenance.

## Task 1: Implement validated readable extraction and exact public-post routing

**Owned product files:**

- Modify `src/job_watcher/web_reader/job_pages.py`: shared readable-region
  selection/validation, exact LinkedIn primary-post handling and scoped links.
- Modify `src/job_watcher/domain/job_links.py`: filter LinkedIn profile/contact
  URLs at candidate admission while preserving canonical normalization/query IDs.
- Modify `src/job_watcher/web_reader/original_processor.py` only where metadata,
  named error handling or exact cache provenance requires it. Keep its network,
  durable request/result and retry algorithms unchanged.
- Modify `src/job_watcher/web_reader/job_adapters.py` only if an actually verified
  narrow public endpoint is needed; no speculative Mellow API or broad JSON scan.
- Modify `docs/operations.md`: supported extraction boundaries and honest gaps.
  Preserve its existing unrelated dirty sections.

**Tests:** extend `tests/unit/test_job_pages.py`,
`tests/unit/test_post_triage.py`, `tests/integration/test_original_processor.py`,
`tests/integration/test_opportunities.py` and
`tests/integration/test_custom_preparation.py`. Existing safety/content contract
and retrieval-dispatch suites are mandatory regressions; modify their fixtures
only if an acceptance case needs it. Avoid matcher or contract product edits
unless a demonstrated integration failure requires a narrow compatible fix.

**Interfaces:** preserve `ParsedJob`, `JobPage`, `PageError`,
`extract_job_page(url: str, body: str | bytes, content_type: str = "text/html")
-> JobPage`, `public_api_request(job_url: str) -> str | None`,
`extract_public_api(job_url: str, payload) -> JobPage`,
`candidate_job_link(url: str, *, job_context: bool = True) -> str | None`.
New parsing helpers remain private/pure. New successful adapter identifiers are
`generic_html` and `linkedin_post`; existing identifiers remain stable.

- [x] **Establish regression RED.** Add synthetic named cases and run the focused
  command below before implementation. Existing features should still pass;
  new readable/direct-post cases should fail as `missing_description` or expose
  incorrect link selection. Record the actual failures, not hypothetical RED.

  | Cases | Required assertions |
  | --- | --- |
  | Main/article/role-main/description detail in English and Russian; arbitrary role vocabulary | One exact job; all duties, skills, conditions and final restrictions; `generic_html`; no navigation, cookie/form/hidden/recommendation text |
  | Nested main/article and duplicate rendering | One coherent description, no repeated text or false ambiguity; distinct conflicting descriptions fail |
  | Long news, event, about/contact/profile, listing, teaser and login/challenge shell | No fabricated complete job; named `missing_description`, `ambiguous_job`, login/access/challenge outcome or verified listing links as appropriate |
  | Wrong-job structured data and identity-bearing query mismatch | No generic bypass of conflicting identity and no unrelated-job replacement |
  | LinkedIn complete single job without external URL; brief/contact-only/multiple-role post | Complete exact post uses `linkedin_post`; announcement/roundup fails; optional sign-in widget does not hide full public text |
  | LinkedIn share/activity identity binding | Requested share matches attributed URN and structured activity matches main-card activity; mismatch/conflicting cards fail; canonical tag creates no alias |
  | LinkedIn comments/recommendations with same text class | Actual selected post only; rich text or links found solely in comments never supply the job |
  | LinkedIn meaningful text plus employer links, plain Apply link, lnkd.in | Links scoped to post, no merged content; exact public job destinations passed into existing listing routing |
  | Redirect wrappers, duplicates, email/phone/profile/contact/news links | One public destination per wrapper; malformed/duplicate-target wrappers fail admission; contacts/unrelated links excluded |
  | Existing MY.GAMES/ATS/JSON-LD and malformed metadata with readable HTML | Exact old outputs retained; malformed block can recover through valid HTML, conflicting identified job cannot |

  Reuse descriptive `unittest` style. Put synthetic markup in these tests or a
  synthetic test fixture, not retained page copies. Use existing 150000-character
  content/depth bounds and test untrusted markup remains plain data.

- [x] **Implement the pure extractor and admission.** Preserve existing
  structured/ATS/site-specific selection order; add generic final fallback and
  its validator. Require scoped title/hiring subject, meaningful prose and at
  least two independent duties/skills/conditions evidence groups. Exclude contact
  as a sufficiency group, negative page types, multiple roles and unavailable
  continuation. Use tested deterministic signals; do not reuse the narrow
  profession regex as a universal role list. Treat a missing classifier signal
  as unavailable/uncertain extraction, never a match rejection.

  For LinkedIn, explicitly recognize post URL shapes, bind share/activity IDs to
  main-card attributes and matched structured data, scope text/links there, then
  prefer verified external job candidates. Without such a link, return the
  validated whole direct description under its actual post identity. Do not
  relabel an unrelated structured activity/canonical URL as a redirect. Filter
  profile/contact paths before matcher triage; ordinary canonical normalization
  must not erase meaningful unknown query parameters.

- [x] **Prove focused GREEN.** Run:

  ```bash
  .venv/bin/python -W error -m unittest tests.unit.test_job_pages tests.unit.test_post_triage tests.unit.test_content_contracts tests.unit.test_safe_http -v
  ```

  Expected: all pass, no network-dependent tests, current MY.GAMES and public API
  assertions unchanged. Fix regressions with the same implementer.

- [x] **Keep nonstandard refusal responses descriptive.** The observed LinkedIn
  HTTP 999 currently cannot fit DescriptionResult.http_status (100–599). Add a
  regression proving it becomes a terminal named access-refusal outcome without
  a validation crash. Preserve wire bounds; keep the raw nonstandard status only
  in the bounded safe explanation, and do not expand retries or bypass access.

- [x] **Pin end-to-end provenance and compatibility.** Add integration cases for
  direct complete LinkedIn content through fetch/cache/matcher with exact URL,
  `linkedin_post`, exact text/hash and no comment text; an external-link post
  expands to its own job original without treating the post and employer as
  verified redirect aliases. Test raw employer-link fetch failure leaves a
  descriptive outcome and never manufactures LinkedIn fallback/CV context.
  Reuse current removal/revision fencing cases and assert repeated results are
  idempotent. Exercise both normal→custom and custom→normal cache rebinding for
  newly extracted generic content, preserving separate custom result routes,
  owner/source/parent/notify identity and exact content hash.

  Add/extend a synthetic unsafe external redirect case using existing safe HTTP
  fixtures: no second private-network request, cache entry or accepted alias.
  Run isolated integration (step below); ordinary discovery skips do not count
  as proving these database/broker assertions.

- [x] **Verify representative content privately.** Read captured `live-pages.json`
  and four HTML files under the task's private directory without printing bodies.
  Run before/after parsing against the same captures, then one bounded safe-HTTP
  live probe per representative public target where useful. Record status,
  selected identity, source kind, text length and manually checked scope/content
  sufficiency privately. Work With Indies must demonstrate safe complete recovery.
  For LinkedIn, choose a direct substantive sample and an external-link sample;
  the current captured sample may be a brief announcement and is not forced to
  pass. Report that refusal honestly and prove direct success on a representative
  substantive public sample where accessible; synthetic success alone is not
  live coverage. Mellow Radar and AI Scout each need exact recovery proof or an
  explicit JS-shell limitation. Do not launch a browser-rendering project or
  increase global transport limits to make a probe pass.

- [x] **Complete checks and review.** Run and inspect:

  ```bash
  .venv/bin/python -W error -m unittest discover -s tests -v
  .venv/bin/ruff check .
  .venv/bin/ruff format --check .
  .venv/bin/python -m pip check
  python3 scripts/run_integration.py
  git diff --check
  ```

  Use the fresh isolated `jwtest-` harness only, never the live broker/database.
  It is required if worker/cache/event semantics are touched and is the preferred
  verification of new retrieval-path integration tests here. Record unavailable
  Docker/infrastructure as a concrete validation limitation; historical results
  and skipped DB tests are insufficient. Compare task diffs against dirty
  baselines, update operations support boundaries, and request one Sol/high final
  review focused on the five risks above. Review fixes use regression red/green;
  no duplicate unchanged review. Report changed files, actual checks and skips,
  per-target successes/limitations and remaining dirty work. Stop at implementation;
  production recovery/replay and publication need a separate owner request.

## Execution outcome — 2026-11-20

Implemented and reviewed locally, preserving existing dirty work and branch.
Focused138 tests pass; full warning-as-error discovery1156 OK475 infrastructure
skips; fresh focused PostgreSQL96 OK0skips; final full isolated integration475
OK plus compiler/service/local/live/restart/privacy and deployment checks. Full
Ruff lint, dependency consistency, changed-file formatting and diff checks pass.
Global formatting retains2 pre-existing unrelated deviations. Work With Indies
capture recovers1559 characters; Mellow shells and successful live LinkedIn
complete/direct or external-original recovery remain explicitly unverified or
unavailable as documented. No production deployment/replay or Git publication.
Evidence: `private/implementation/generic-extraction-20261120/outcome.md`.
