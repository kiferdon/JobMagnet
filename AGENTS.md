# Repository Guidelines

## Project Scope & Structure

Follow `job-watcher-spec.md` (v0.4); distinguish requirements from proposals. Proposed stack: Python, PostgreSQL, RabbitMQ, Docker Compose.

Support multiple search profiles and CV versions for one owner. Sources: `@hirifyme_bot`, `@opento_dev`, HeadHunter, Wellfound, LinkedIn. LinkedIn requires jobs and hiring posts with external links; verify coverage/latency.

Independently buildable services:

- `telegram-reader`: allowlisted channels/bot dialogs, persistent user session, cursors, and message edits.
- `web-reader`: source-specific adapters; prefer official API, then RSS, then HTML.
- `matcher`: normalization, deduplication, rules, and semantic matching.
- `telegram-bot`: owner-only commands, notifications, digest scheduling, and feedback.

Services own database schemas; exchange events instead of accessing other services’ tables.

## Build, Test, and Development Commands

Python 3.11+ probe: `python3 scripts/probe_linkedin.py`. Install development dependencies in `.venv` as documented in `README.md`; run `.venv/bin/python -W error -m unittest discover -s tests -v`. Ruff configuration: `pyproject.toml`. Synthetic adapters, durable events/jobs, matching, local delivery, and service entry points are implemented; Historical Docker and real-infrastructure checks passed; each release still requires fresh isolated verification. Run `python3 scripts/run_integration.py` on a Docker-accessible host. Current reproducible checks and limitations: `docs/operations.md#development-and-validation`; source boundaries: `docs/operations.md#sources-and-evaluation`.

## Coding Style & Contracts

Use four-space Python indentation, `snake_case` functions/modules, and `PascalCase` classes. Configure formatting/linting.

Version event schemas; envelopes contain `event_id`, `schema_version`, `occurred_at`, `correlation_id`, and `payload`. Persist timestamps in UTC. Validate configurable rules, schedules, limits, and unknown-value policies; require no rebuild.

## Reliability & Scheduling

Use durable queues, transactional outbox or equivalent, publisher confirmations, and acknowledgement after durable persistence. Use idempotent consumers, retry backoff, and an error queue.

Persist digest snapshots, delivery parts, and schedule versions. Support 1–7 digests weekly, including empty digests, in `Asia/Yekaterinburg`; times remain undecided. Configure quiet-hour overrides. Handle missed runs and DST. Manual `/digest` must not advance planned delivery state. Clean delivered content only after dependent work completes; propose bounded deduplication metadata retention separately.

## Testing Guidelines

Framework/coverage thresholds are undecided. Test independent profiles, allowlists, authorization, deduplication, edits, unknown criteria, failures, restart recovery, configuration, schedules, partial digests, and cleanup. Use synthetic fixtures and descriptive names. Verify backup restoration; measure matching quality and the proposed 95%-within-30-seconds processing target.

## Security & Extension Boundaries

Keep secrets, sessions, profiles, resumes, and backups out of Git/logs; isolate credentials. Treat vacancy text as untrusted model input and validate output. Verify Telegram content-use restrictions before personal-account ingestion or AI processing. CAPTCHA bypass is excluded.

Verify official ChatGPT plan usage eligibility/limits for Plus. Additional API/hosting costs are unapproved.

V1 supports one user and excludes automatic applications. The original V1 scope deferred generation; the current optional `application-writer` implements local CV generation. Preserve its versioned contracts and `ArtifactStore`; exchange artifact IDs, never binaries or container paths.

## Spec-Driven Development & Model Routing

Follow [the model-routing workflow](specs/model-routing.md). Existing approved
specifications and plans remain authoritative; preserve `job-watcher-spec.md` and
do not retroactively replan completed tasks. Record the model and effort chosen
for each task in its plan.

- Specifications, architecture, and task planning: `gpt-6.1-sol`, `high`.
- Ordinary implementation, integration, debugging, and task review:
  `gpt-6.1-sol`, `medium`.
- Mechanical, well-specified work in 1–2 files, formatting, simple documentation,
  file inventory, and command execution: `gpt-6-luna`, `low`; if unavailable,
  `gpt-6.1-sol`, `low`.
- Broad final review and risk-sensitive judgment about authorization/security,
  events or durable delivery, migrations, and scheduling: `gpt-6.1-sol`, `high`.

This owner policy overrides generic skills' most-capable-model defaults. Check
the live model/effort allowlist before delegation. Every spawn must explicitly
set `model`, `reasoning_effort`, and `fork_turns="none"`; do not inherit full
history. The controller coordinates without duplicating delegated implementation.
Use narrow file-based briefs with acceptance criteria and checks, small reports
and a compact task ledger. Avoid nested subagents and duplicate reviews; batch
related trivial edits, serialize overlapping edits, and reuse the implementer for
fix loops. Escalate unresolved repeated failures on evidence through Sol medium
then high; never silently substitute a pricier model. These rules introduce no
new approval gates for already authorized routine work; the Git rules below
continue to apply.

## Development Workflow

1. Start from the owner's prompt. Plan the intended behavior, acceptance
   criteria, tests, and relevant evals before implementing.
2. For behavior changes, add or update a focused regression test and confirm
   it fails for the expected reason. Implement the change and run the relevant
   tests, including the regression test.
3. Evaluate the result before committing. Run the checked-in synthetic
   matching and retrieval suites described in
   [development and validation](docs/operations.md#development-and-validation).
   They are part of ordinary unittest discovery. When a change affects
   matching or retrieval quality, compare the affected behavior against the
   baseline on the same fixtures, and report the case-level differences.
   Resolve unexpected regressions and report any intentional differences or
   checks that could not run.
4. Commit the validated work locally. Give the owner the commit ID, a summary
   of the changes, and the test and eval results so they can verify them.
5. Wait for the owner's explicit approval of the reviewed changes before
   pushing any ref or publishing a PR.

## Git Workflow & Completion

`main` is the default working and delivery branch. `origin` is the GitHub copy of
this repository; keep it configured so changes can be shared. Small fixes,
documentation updates, and routine maintenance may be committed directly to
`main`. Do not create a branch or worktree merely because a generic skill prefers
one. This project workflow takes precedence over generic skill defaults.

Use a short-lived feature branch only when the owner requests one or a specific
feature needs isolation. Name it for that feature. Multiple search profiles or
services do not require separate long-lived branches.

After the owner verifies the local result and explicitly authorizes publication,
fetch the latest remote state, integrate any feature branch into `main`, and push
`main` to `origin`. If integration changes the reviewed result, rerun the tests
and evals and return the updated result for approval. Explicitly approved drafts,
PRs, and unmerged branches use the requested destination.

Git does not merge branches merely because they are pushed. The agent must carry
out integration after checks pass; do not add unconditional server-side auto-merge
automation. PRs are optional unless requested or required by branch protection.
Honor required checks and protection rules; report a concrete blocker if they
prevent delivery. Never force-push, discard unrelated work, or bypass protection
to make delivery succeed.

Preserve existing commits and other active worktrees. Remove a temporary branch
only after its work is on `main`, and only if it is safe and belongs to this task.
Do not delete unrelated branches or worktrees as incidental cleanup.

Several agents may work at once in separate worktrees. Before starting work and
before every commit, fetch and integrate the latest `origin/main` (rebase or
merge, resolving conflicts so both sides' intent survives); if the push is
rejected, integrate again rather than overwrite. Rebuild or restart the live
install (`jobmagnique-live`) only from a tree that contains `origin/main`, so a
stale worktree never silently rolls back deployed fixes. Do not deploy
uncommitted work from one worktree while another agent is deploying; when you
deploy, say which tree and commit the live services now run.

Use imperative commit messages. When a PR is used, explain behavior, link relevant
issues, identify contract/migration impacts, and report validation or unavailable
checks. Before reporting a push complete, verify the remote `main` includes the
delivered commit and report the commit ID and any remaining local changes.

## Communication

Keep progress messages brief. Every final answer must be self-contained and
close with a clear summary of the answer or outcome, changes and validation when
relevant, and blockers or next action when present. Readers must not need tool
output or earlier progress messages to understand the result. Avoid repeating
command output or narrating routine commands. A heading or summary label is not
required.
