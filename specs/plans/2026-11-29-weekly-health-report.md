# Weekly System Health Report

> **For agentic workers:** follow `AGENTS.md` and `specs/model-routing.md`. The owner
> authorized implementation, commit to `main`, push and live redeploy for this plan
> (2026-11-29).

**Goal:** once a week (default Monday 10:00 Asia/Yekaterinburg, configurable without
a rebuild) the owner's bot sends a compact Russian plain-text report on pipeline
health for the last 7 days with the delta against the previous 7 days, marking what
got worse. `/health` asks for the same report on demand without touching the planned
schedule.

## Design

Chosen for the smallest change that keeps service boundaries and reuses existing
patterns:

- **The bot owns the schedule**, exactly like digests: `health_report_schedule_state`
  (schedule fingerprint, next run), `next_digest_at` for weekday/time/DST resolution,
  `missed_runs` `coalesce` (one catch-up for the week that ended at the missed slot)
  or `next_scheduled`. Planning runs in the sender loop next to `plan_due_digest`,
  skips while draining or unbound and is serialized by an advisory lock.
- **Request/answer events** (both schema v1, `contracts/health.py`):
  - `health.report.requested` (bot → matcher): request ID, owner, trigger
    (`scheduled`/`manual`), window end, window length (7 days).
  - `health.report.computed` (matcher → bot): two adjacent windows of aggregate
    counts plus the current backlog. Labels are error codes, source IDs or host names
    (validated pattern, at most 8 per breakdown); never vacancy text.
  - Routed through the transactional outbox, `INPUT_ROUTES` and queue bindings
    (`matcher.publications`, `telegram_bot.evaluations`).
- **The matcher computes from its own schema only** (`matcher/health_report.py`):
  content outcome of vacancies first seen in each window (classified by their current
  Codex jobs: full page/API text, Telegram post without link, post fallback, short
  text < 600 characters, `content_unavailable` with cause/source/domain, pending,
  failed, filtered, no Codex job); description requests last (re)requested in each
  window by state and error code/HTTP status and failing domain; Codex batches,
  batch error codes, failed jobs, items and tokens; distinct assessed vacancies via
  batch attribution; current backlog (pending/retrying requests, retries more than an
  hour past `retry_after`, Codex pending/processing/waiting and the oldest pending
  job, Codex pause). Stateless: no matcher migration; queries run under a 60 s
  statement timeout.
- **The bot stores and delivers** (`telegram_bot/health_report.py`, migration
  `telegram_bot/027_health_reports.sql`): `health_reports` keeps each request, the
  immutable matcher snapshot, the bot's own counts for the same windows (alerts,
  digests and their vacancies, failed sends) and the rendered body. Delivery uses
  `outbound_parts` with the new purpose `health` (ordered parts, leases, retries,
  `replay-delivery`). Health parts are system messages and bypass `/pause` and quiet
  hours like lifecycle notices. A repeated answer is ignored; the scheduled slot is
  unique per owner.
- **Regression marks:** counts are worse when they move by at least max(3, 20 %);
  shares (full text, fallback, unavailable, retrieval failures) when they move by at
  least 5 percentage points with at least 10 items in both windows. Stuck retrievals,
  a Codex pause and a pending Codex job older than 2 h are always marked.

## Tasks

Model routing for this run: every task was executed by Claude Opus 5.5, effort high
(owner-assigned controller session, no delegation).

| # | Task | Files | Model / effort |
|---|------|-------|----------------|
| 1 | Event contracts and routing | `contracts/health.py`, `contracts/events.py`, `infrastructure/inbox.py`, `infrastructure/amqp.py` | Claude Opus 5.5 / high |
| 2 | Validated `health_report` schedule config | `config_delivery.py`, `config_live.py` | Claude Opus 5.5 / high |
| 3 | Matcher snapshot computation and answer | `matcher/health_report.py`, `matcher/live_processor.py` | Claude Opus 5.5 / high |
| 4 | Bot schedule, `/health`, snapshot storage, rendering, delivery purpose | `telegram_bot/health_report.py`, `telegram_bot/migrations/027_health_reports.sql`, `telegram_bot/{delivery,delivery_repository,control,commands,processor,status}.py` | Claude Opus 5.5 / high |
| 5 | Unit and integration tests | `tests/unit/test_health_report.py`, `tests/integration/test_health_report.py`, `tests/unit/test_bot_commands.py` | Claude Opus 5.5 / high |
| 6 | Documentation | `docs/operations.md`, this plan | Claude Opus 5.5 / high |
| 7 | Deploy: rebuild every image including `bootstrap`, enable `health_report` in the master config, re-render, verify profile versions unchanged, `/health` delivery | private config, live install | Claude Opus 5.5 / high |

## Acceptance checks

- Unit: classification priorities, summaries, label sanitization, contract round
  trip and validation, schedule defaults/validation/DST, regression rules, Russian
  plain-text rendering.
- Integration: matcher figures for both windows and the backlog from synthetic
  pipeline data; weekly schedule requests once and coalesces missed runs;
  `next_scheduled` skips; `/health` requests without moving the schedule and reuses a
  pending request; end-to-end request → matcher → bot delivers once, even while
  paused, and marks the report sent.
