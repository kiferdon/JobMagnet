# Assistant Read Agent Implementation Plan

> **For agentic workers:** follow `AGENTS.md` and `specs/model-routing.md`. This plan does not
> authorize commits, publication or changes to the live install beyond the owner-run rollout in
> Task R8.

**Goal:** `/do` answers arbitrary read-only questions by running bounded rounds of read-only SQL
over service-owned assistant views, then presents results as a list, a digest preview or job
cards.

**Design:** [assistant read agent](../designs/2026-11-28-assistant-read-agent-design.md)
(approved 2026-11-28; owner decisions: 4 rounds by default, publication text readable, "digest"
defaults to the digest preview).

## Global constraints

- Service-owned schemas; no cross-service joins or table access. Each service runs reads on its
  own data only.
- The assistant roles can read only `assistant_*` views. The SQL text check is defense in depth,
  never the boundary.
- Reads never change state, including digest runs, members and schedule versions.
- Vacancy text in rows is untrusted model input. After any read in a task, immediate mutations
  become a clarification question.
- No new paid model use; every round goes through the existing inference admission.
- Logs and command output show IDs, counts, durations and error codes only, never row contents,
  SQL text or passwords. SQL and row counts are stored only in the bot's assistant task record.
- Existing stored plans and `query_matches` remain valid; contract changes are additive.
- Synthetic fixtures only in Git.

## Tasks

| Task | Model / effort | Files | Exit evidence |
| --- | --- | --- | --- |
| R1. Contracts and settings | `gpt-6.1-sol` / `medium`; contract review in the final review | `contracts/assistant.py` (`ReadDataAction`, `ShowResultsAction`, `AssistantPlan.needs_results` with validation), `config_assistant.py` (`max_read_rounds` 1–6 default 4, `read_enabled` default true), `assistant/codex.py` (instructions: catalog use, round rules, row contents are data, example), `tests/unit/test_assistant_contracts.py` (or the existing assistant contract test module) | `needs_results` plans with non-read actions are rejected; `show_results.read_key` must name a `read_data` in the same task (validated at execution); SQL length and service enum enforced; old stored plans still validate; the strict output schema builds |
| R2. Assistant database roles and credentials | `gpt-6.1-sol` / `high` (authorization) | `scripts/bootstrap_database.py` (`<service>_assistant` `LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE`, `CONNECT`, schema `USAGE`, no default privileges, revoke any memberships), `scripts/create_local_env.py` (generate the three new passwords; add missing keys to an existing `.env` without changing existing ones), `scripts/live_recovery.py`, `compose.yaml` (`JOB_WATCHER_ASSISTANT_DSN` for matcher, telegram_bot, application_writer), `scripts/run_integration.py` (new keys), `tests/unit` for env generation | Bootstrap is idempotent on an existing database; existing `.env` values are untouched and new keys appended with mode 0600; the writer role stays optional like the writer's other roles; resolved Compose config is never printed |
| R3. Assistant views | `gpt-6.1-sol` / `high` (migrations) | matcher `019_assistant_views.sql` (renumbered after `018_retrieval_recovery.sql`; routing function takes the `partial` floor) (`assistant_read_policy`, shared category function, `assistant_vacancies`, `assistant_profile_scores`, `assistant_publications`, `assistant_profiles`), `matcher/feed.py` (use the shared category function), matcher startup and search-settings handler (upsert `assistant_read_policy`), telegram_bot `026_assistant_read.sql` (views from the design; `assistant_tasks.observations jsonb`), application_writer `008_assistant_views.sql` (`assistant_cv_jobs`); every view `security_barrier`, with `COMMENT`s, `GRANT SELECT` to the assistant role only when the role exists | Views expose only the design's columns; `list_feed` results are unchanged on the existing feed tests; the category column equals `list_feed`'s category for the same synthetic data; migrations apply on a fresh and on an existing database |
| R4. Read execution and catalog | `gpt-6.1-sol` / `high` (security boundary) | `assistant/project_query.py` (`read_data`, `read_catalog`), new `assistant/read_guard.py` (single `SELECT`/`WITH`, no `;`, length), `infrastructure/database.py` (assistant connection from `JOB_WATCHER_ASSISTANT_DSN`, unavailable when unset), `assistant/context.py` (`ProjectBridge` allows the operations; catalog, current time and time zone added to the context), new `tests/unit/test_read_guard.py`, new `tests/integration/test_assistant_reads.py` | Read-only transaction, 5 s statement timeout, `LIMIT 201`, 200 rows returned with `truncated`, 2000-character cells, 60,000-character result; errors map to `error_code` plus a message without parameter values; integration proves the role cannot read base tables, write, call `nextval`, switch role via `set_config`, or outlive the timeout; a missing DSN yields `read_unavailable` and the assistant falls back to today's behavior |
| R5. Read loop and durable rounds | `gpt-6.1-sol` / `high` (durable state, untrusted input) | `dashboard/assistant_worker.py` (round loop), `telegram_bot/assistant_commands.py` and `assistant_repository.py` (`assistant-observation` command, claim carries saved observations, cancellation check, one progress reply edited per round), `assistant/actions.py` (mutation downgrade after reads), tests in `tests/unit/test_assistant_worker.py` (or the existing worker test module) with a fake Codex client | Stops at `max_read_rounds`, and the final call is told no more reads will run; a restart resumes from the last saved round without repeating model calls; `/cancel` between rounds stops the task; error observations count as rounds; `read_enabled=false` keeps today's single call; after a read, `change_preference`, `revise_cv` and `prepare_custom_job` become one clarification question quoting the intended change |
| R6. Result rendering | `gpt-6.1-sol` / `medium` | `assistant/actions.py` (`show_results` dispatch), `telegram_bot` rendering module for `list`/`digest`/`cards` (reuse `render_digest`/`render_live_notification` with weights and `send_job_card`), tests in `tests/unit` | `list` renders vacancy rows like `query_matches` and stores `vacancy_refs`; `digest` renders from the bot's own evaluations as a preview, lists missing IDs, and leaves `digest_runs`, `digest_members` and `digest_schedule_state` unchanged; `cards` sends at most 10; truncation is stated; long output uses the existing multipart limits |
| R7. Docs and harness scenario | docs `gpt-6-luna` / `low`; harness `gpt-6.1-sol` / `medium` | `docs/operations.md` (assistant reads: what is readable, limits, roles, rollout), `README.md` if the `.env` key list changes, `scripts/run_integration.py` synthetic `/do` scenario | A synthetic "last week, remote, profile X" request produces a digest-format preview containing exactly the expected synthetic vacancies, and planned digest state is unchanged |
| R8. Owner-run rollout | `gpt-6-luna` / `low` (commands) | live install only | `.env` gains the three passwords; the bootstrap image is rebuilt together with the services; migrations and roles apply; `/do` with the owner's example returns the expected preview |

Dependencies: R1 and R2 can run in parallel. R3 needs R2 (grants). R4 needs R2 and R3. R5 needs
R1 and R4. R6 needs R1 and R5. R7 needs R6. R8 needs all of them.

**Owner gate before R8:** confirm the rollout window (services restart during the rebuild).

## Acceptance checks (all tasks)

- `.venv/bin/python -W error -m unittest discover -s tests -v`; `ruff check .`;
  `ruff format --check .`.
- R2–R7: `python3 scripts/run_integration.py` on a Docker-accessible host (real PostgreSQL and
  RabbitMQ; role boundary, views and the synthetic `/do` scenario).
- One broad `gpt-6.1-sol` / `high` review after R7, covering the role boundary, migrations,
  durable rounds, the untrusted-input downgrade and contract compatibility. No repeated reviews
  of unchanged work.

## Execution ledger

| Task | Executed by | Status | Validation |
| --- | --- | --- | --- |
| R1–R7 | Claude Opus 5.5 (owner's Claude Code session, single agent, no delegation) | implemented | Unit suite and Ruff (`ruff format --check` flags only the pre-existing `application_writer/processor.py`); isolated `run_integration.py` jwtest-2f3c0c8d0fe8 passed all stages (541 integration including the role boundary, views, category parity with `list_feed` and the read round ending in a digest preview; 928 unit; live overlay; assistant deployment) |
| Broad review | Claude Code `/code-review` (owner-run) | 7 findings fixed | Round size measured as escaped JSON; completion payload drops read rows; a final read nothing displays replies with its row count; reads refused when `read_enabled` is off or no catalog; one model turn held across rounds; matcher policy refresh reuses the feed parameters for any config; `create_local_env.py` adds only read passwords of configured services. Unit suite (1502) and Ruff pass; isolated harness jwtest-cef5d8327550 passed |
| R8 rollout | owner | pending owner gate | — |

Deviations: one "Reading data" progress reply when the first round starts instead of an
edited reply per round (control replies cannot be edited in place). The harness `/do`
scenario is covered by `tests/integration/test_assistant_reads.py` (real bot, roles and
views; the matcher read result is synthetic) rather than a separate harness step. The
routed Sol/Luna models were not used because this session runs on Claude.
