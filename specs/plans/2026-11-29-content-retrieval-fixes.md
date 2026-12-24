# Content Retrieval Fixes and Matcher Fact Dedupe

> **For agentic workers:** follow `AGENTS.md` and `specs/model-routing.md`. The owner
> authorized implementation, commit to `main`, push and live redeploy for this plan
> (2026-11-29). No mass re-request of already-failed retrievals: at most five
> verification re-requests, only for vacancies newer than 21 days.

**Goal:** the feed's *Waiting for content* reflects retrievals that can still deliver;
final failures become a terminal, explained state; hh.ru, getmatch-style JSON-LD teasers
and single-link posts are read correctly; abandoned web-reader jobs report a final
outcome; Codex does not assess a post-only fallback while its page is re-requested.

**Inputs:** read-only investigation at 3b4593e (owner session, 2026-11-29). Each finding
was re-verified against the code and live data before changing it.

## Global constraints

- Services own their schemas and exchange events; the matcher never reads web-reader
  jobs, and the web reader never reads matcher requests.
- Event contracts are unchanged (no new fields; existing `DescriptionResult` failure
  outcomes carry the final state).
- Migrations are additive and apply through the rebuilt `bootstrap` image.
- Synthetic fixtures only; the web reader identifies itself as `JobMagnique/0.1` and
  never imitates a browser.
- Profile versions must be bumped whenever the candidate snapshot or shared policy
  changes (otherwise the matcher refuses to start).

## Tasks

Model routing for this run: every task was executed by Claude Opus 5.5, effort high
(owner-assigned controller session, no delegation).

| # | Task | Files | Model / effort |
|---|------|-------|----------------|
| A | Fold template-only facts into the unrestricted fact with the same scope for the matcher candidate snapshot (21 → 17 live facts) | `config_search.py`, `tests/unit/test_search_policy.py` | Claude Opus 5.5 / high |
| B1 | Waiting only with a live request (pending, retry still scheduled, or automatic recovery still due); otherwise Codex job state `content_unavailable` (migration 020, existing rows converted), feed/dashboard state and filter *Content unavailable* with the retrieval cause | `matcher/feed.py`, `matcher/content_jobs.py`, `matcher/content_repository.py`, `matcher/retrieval_recovery.py`, `matcher/admission_repository.py`, `matcher/opportunities.py`, `matcher/source_statistics.py`, `matcher/migrations/020_content_unavailable.sql`, `dashboard/static/*` | Claude Opus 5.5 / high |
| B2 | hh.ru: the official API answers 403 without an authorized application, while the vacancy pages answer 406 only because the reader's Accept lists `application/json`; send an HTML-only Accept to hh.ru and read the page's JSON-LD | `web_reader/safe_http.py` | Claude Opus 5.5 / high |
| B3 | A post's only external link is its job link; teletype.in/telegra.ph article paths are job page candidates (relocats 5634). Relocats 5637 had no link at the source: it was deleted and reposted as 5638 with its link | `domain/post_triage.py`, `domain/job_links.py`, `web_reader/job_pages.py` | Claude Opus 5.5 / high |
| B4 | JSON-LD descriptions under 600 characters yield to a longer visible description; getmatch description selector | `web_reader/job_pages.py` | Claude Opus 5.5 / high |
| B5 | Web reader finalizer sends a final failed result for failed jobs without one; matcher finalizes `retrying` requests more than an hour past their retry (recovery attempts marked used, no re-request) | `web_reader/original_processor.py`, `infrastructure/runtime.py`, `matcher/retrieval_recovery.py` | Claude Opus 5.5 / high |
| B6 | Codex claims skip post-fallback jobs whose page has an in-flight request | `matcher/semantic_repository.py` | Claude Opus 5.5 / high |
| B7 | Recovery TRANSIENT list unchanged | — | — |
| C | Bump every profile version past the registered maximum, re-render live config, confirm matcher health | `config/job_profiles/*.json` (private, untracked) | Claude Opus 5.5 / high |
| D | Unit tests, ruff, isolated integration harness, deploy with `bootstrap` rebuild | — | Claude Opus 5.5 / high |
| E | Verify: waiting count equals vacancies with live requests; ≤ 5 verification re-requests (hh.ru, getmatch, relocats teletype); no `retrying` older than an hour; services healthy | — | Claude Opus 5.5 / high |

## Acceptance checks

- Unit: triage single link and article hosts, short JSON-LD fallback, hh.ru Accept,
  runtime targets, matcher fact folding.
- Integration: final failure without post text is `content_unavailable` in the feed and
  filter; a transient failure waits for recovery; a stale retry is finalized once with
  no re-request; post fallback is not claimable while its page is re-requested; an
  abandoned web-reader job gets exactly one final failure.
