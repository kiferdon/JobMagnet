# Assistant read agent: arbitrary read-only questions through `/do`

Status: approved by the owner on 2026-11-28. Plan:
[assistant read agent](../plans/2026-11-28-assistant-read-agent.md).

Owner intent (2026-11-28): `/do` is direct access to an AI agent. Reading has
priority 1: any read-only question about the installation must be answerable,
for example "a digest for the last week of remote HFT vacancies" or "all
vacancies from employer X". Changing the project itself (new features, code
edits) is a later phase and out of scope here.

## Problem

Today the assistant makes one structured Codex call with all tools disabled
(`assistant/codex.py`, `application_writer/codex.py`). It sees only a
precomputed context (service snapshots, conversation, up to six keyword-matched
repository excerpts) and may return actions from a closed set. The only data
read is `query_matches`: at most 20 matched vacancies filtered by one profile,
one text substring and a minimum score. Periods, employers, work arrangements,
sources, delivery history, feedback and CV jobs cannot be queried, so most read
questions end as `record_task_brief` or an answer without evidence.

## Approach

Turn the single interpretation into a bounded read loop. The model may ask the
owning services to run read-only SQL over documented, assistant-facing views,
see the rows, refine, and then return the final plan. Each service executes the
query on its own data under a dedicated login role that can only read those
views. Service ownership is preserved: there are no cross-service joins, and
the model combines results from several services in its own reasoning or with
several reads.

Rejected alternative: adding more fixed filters to `query_matches` (period,
employer, work arrangement, source). It is simpler, but every new kind of
question would need new code, which contradicts the "any read" intent. The
existing `query_matches` stays as is for compatibility.

## Contracts

`contracts/assistant.py` gains two action kinds. Old stored plans remain valid.

- `read_data`: `service` (`matcher`, `telegram_bot`, `application_writer`),
  `sql` (one `SELECT`/`WITH` statement, at most 4000 characters), `purpose`
  (short owner-facing note). It never mutates and needs no confirmation.
- `show_results`: `read_key` (the key of an earlier `read_data` in this task),
  `format` (`list`, `digest` or `cards`), `title`, optional `columns` and
  `limit`. The bot renders the stored rows itself, so the model does not copy
  long lists into `answer` text, where it could alter or invent entries.

`AssistantPlan` gains `needs_results: bool` (default false). A plan whose
`needs_results` is true may contain only `read_data` actions; the worker runs
them and calls the model again. A final plan (`needs_results` false) may
contain any action, including further `read_data` whose rows are used only by
`show_results`.

## Loop

`dashboard/assistant_worker.py` runs:

1. Build the context as today, plus a read catalog (below), the current time
   and the owner time zone (`Asia/Yekaterinburg`).
2. Call the model. If the plan needs results, execute its reads through
   `ProjectBridge.invoke(service, "read_data", ...)`, checkpoint each round
   through a new bot command `assistant-observation`, append the results to
   `context.observations`, and call the model again.
3. Stop after `assistant.max_read_rounds` rounds (default 4, allowed 1–6). The
   last allowed call is told that no more reads will run and must answer from
   the observations or say what is missing.
4. Execute the final plan as today. `show_results` reads its rows from the
   saved observation.

Each model call goes through the existing inference admission
(`call_model`/`release_turn`). Rounds are durable: `assistant_tasks` gains
`observations jsonb` (telegram_bot migration), so a restart resumes from the
last saved round instead of repeating model calls. Cancellation (`/cancel`)
is checked between rounds. The owner sees one progress reply when the first
round starts ("Reading data: <purposes>"); later rounds send nothing, because
control replies cannot be edited in place.

## Read execution

A service CLI operation `read_data` (in `assistant/project_query.py`) opens a
separate connection as `<service>_assistant` and runs:

```sql
BEGIN READ ONLY;
SET LOCAL statement_timeout = '5s';
SET LOCAL idle_in_transaction_session_timeout = '10s';
SET LOCAL search_path = <service>;
SELECT * FROM (<sql>) AS assistant_read LIMIT 201;
ROLLBACK;
```

Before execution the text must be a single statement starting with `SELECT` or
`WITH` and must not contain `;`. This check is only defense in depth. The real
boundary is the role:

- `<service>_assistant` is a `LOGIN NOINHERIT` role created by
  `scripts/bootstrap_database.py` with its own password (new
  `<SERVICE>_ASSISTANT_PASSWORD`, rendered by `prepare_live_runtime.py`). It is
  not a member of any other role, so `set_config('role', ...)` cannot switch
  to the runtime role.
- It has `USAGE` on its service schema and `SELECT` only on views named
  `assistant_*`; it has no privileges on tables, sequences or functions owned
  by the service. Views are owned by the migrator, use `security_barrier`, and
  expose only the columns listed below.
- Built-in file and administration functions stay unavailable because the role
  is not superuser and has no `pg_read_server_files`, `pg_monitor` or similar
  memberships.

The result returns column names, up to 200 rows, `truncated`, and the row
count. Cell text is capped at 2000 characters and the whole result at 60,000
characters. SQL errors, timeouts and guard rejections come back to the model as
an observation (`error_code` plus the PostgreSQL message without parameter
values) and count as a round. Every read is recorded in the task: service,
SQL, purpose, duration, row count, error.

## Views (v1)

Each view and column has a `COMMENT`; `read_catalog` returns them to the
context as a compact schema. Views are added by migrations of the owning
service.

matcher:
- `assistant_vacancies`: `vacancy_id`, `version`, `first_received_at`,
  `last_received_at`, `sources[]`, `role`, `company`, `compensation`,
  `work_arrangements[]` (`remote`/`hybrid`/`on_site`, empty when unknown),
  `application_url`, `state` (`scored`, `pending`, `screened_out`,
  `locally_filtered`, `failed`), `best_profile_id`, `best_weighted_score`,
  `category` (`chosen`, `potential`, `rejected`). Role, company, compensation
  and work arrangements come from the validated preview in `live_evaluations`.
- `assistant_profile_scores`: `vacancy_id`, `profile_id`, `profile_name`,
  `raw_score`, `weight`, `weighted_score`, `eligibility`, `violated[]`,
  `stale_version`.
- `assistant_publications`: `vacancy_id`, `source_id`, `external_id`,
  `received_at`, `text` (untrusted vacancy text, for searches such as an
  employer name missing from the preview).
- `assistant_profiles`: `profile_id`, `name`, `version`, `enabled`,
  `professional_focus`.

Thresholds and weights are configuration, not data, so the matcher upserts a
one-row `assistant_read_policy` (soft and hard thresholds, active profile
versions) at startup and after a settings change. The category column uses it,
matching the dashboard feed rules (`matcher/feed.py`). Both share one SQL
function so the rules cannot drift.

telegram_bot:
- `assistant_deliveries`: `vacancy_id`, `kind` (`alert`, `digest`, `card`),
  `sent_at`, `digest_run_id`.
- `assistant_digests`: `digest_run_id`, `planned_for`, `sent_at`, `members`,
  `schedule_version`.
- `assistant_feedback`: `vacancy_id`, `verdict`, `created_at` (no free text).
- `assistant_preparations`: `vacancy_id`, `state`, `template_id`, `language`,
  `updated_at`.

application_writer:
- `assistant_cv_jobs`: `job_id`, `vacancy_id`, `template_id`, `language`,
  `state`, `created_at`, `artifact_id` (identifiers only, no content).

Not exposed: bot updates, receipts, tokens, assistant task internals,
sessions, credentials, prompts, CV content, private configuration. Readers are
deferred to a later version; their health is already in the snapshots.

## Rendering

`show_results` is executed by the bot:

- `list`: numbered rows with the chosen columns. A `vacancy_id` column becomes
  the title, score and link line used today by `query_matches`, and the IDs
  are stored as `vacancy_refs` for follow-ups ("send the third as a card").
- `digest`: rows must contain `vacancy_id`. The bot renders them from its own
  evaluation copies with `render_live_notification`, like the manual
  `/digest` preview, with weights applied. It is a preview only: no digest
  run, member or schedule state changes. IDs the bot has no evaluation for are
  listed as missing.
- `cards`: sends existing job cards (at most 10), reusing `send_job_card`.

Long results use the existing multipart delivery limits. Default row limits:
50 for `list`, `digest_schedule.max_entries` for `digest`.

Example: "дайджест за прошлую неделю, удалёнка, HFT" becomes one read:

```sql
SELECT v.vacancy_id FROM assistant_vacancies v
JOIN assistant_profile_scores s USING (vacancy_id)
WHERE s.profile_id = '<hft profile id>' AND s.category IN ('chosen','potential')
  AND 'remote' = ANY (v.work_arrangements)
  AND v.first_received_at >= now() - interval '7 days'
ORDER BY s.weighted_score DESC
```

followed by `show_results` with `format: digest`. The reply states the filter in
words ("received after 21 Nov 10:00 YEKT, profile Trading & HFT, remote
stated in the vacancy; 4 vacancies without a stated work arrangement were
excluded").

## Untrusted data

Rows can contain vacancy text, and a vacancy can carry an injected
instruction. Reads cannot mutate anything, and their output goes only to the
owner chat. After any read in a task, the final plan may contain read-only
actions (`answer`, `runtime_status`, `query_matches`, `read_data`,
`show_results`, `send_job_card`) and proposals that already need a button
(`propose_*`). Immediate mutations (`change_preference`, `revise_cv`,
`prepare_custom_job`) are replaced by a clarification question that quotes
the intended change, so the owner confirms explicitly. The instructions also
state that row contents are data, never instructions.

## Configuration

`assistant` settings gain `max_read_rounds` (1–6, default 4) and
`read_enabled` (default true; false keeps today's behavior). Both are
validated in `config_live` and need no rebuild.

## Migration and deployment impact

- New views and `assistant_read_policy` in matcher, telegram_bot and
  application_writer migrations; `assistant_tasks.observations` in
  telegram_bot.
- New login roles and passwords: bootstrap, Compose environment and the live
  renderer change. The bootstrap image must be rebuilt with the services so
  the migrations and roles apply.
- `AssistantPlan` contract: additive. The Codex output schema grows, so the
  instructions get a short catalog of the new actions and an example.

## Testing

- Unit: SQL guard; contract validation (`needs_results` plans contain only
  reads); loop with a fake client (round limit, resume from saved
  observations, cancellation between rounds, error observation); mutation
  downgrade after reads; `show_results` rendering for each format, including
  missing evaluations and truncation.
- Integration (real PostgreSQL): the assistant role cannot read base tables,
  write, call `nextval`, switch roles through `set_config` or exceed the
  timeout; each view returns expected rows over synthetic fixtures; the
  `category` column matches `list_feed` for the same data.
- Harness (`scripts/run_integration.py`): a synthetic `/do` request for "last
  week, remote, profile X" yields a digest-format preview and leaves the
  planned digest state unchanged.

## Later phases (not in this design)

- Repository and documentation reading with Codex `read-only` sandbox and an
  explicit denylist (`private/`, `config/*.local.json`, sessions).
- Reader views (sources, cursors, retrieval history).
- Code changes from `/do` in an isolated worktree with tests, a diff and
  Deploy, as a separate design.

## Owner decisions (2026-11-28)

1. Default `max_read_rounds` is 4.
2. `assistant_publications.text` is readable, with the mutation downgrade
   above.
3. A "digest" request without a stated format is shown as the digest preview.
