# Operate JobMagnique

## Everyday controls

Run commands from the repository root under the installation's normal user.

| Command | Behavior |
| --- | --- |
| `./jobmagnet start` | Start services and all configured host AI workers. |
| `./jobmagnet stop` | Stop monitoring/dashboard; keep persistent data. |
| `./jobmagnet restart` | Restart application containers and host workers. |
| `./jobmagnet status` | Inspect sources, delivery and matching state. |
| `./jobmagnet` | Open and authenticate the local vacancy dashboard. |
| `./jobmagnet terminal` | Open the service console. |
| `./jobmagnet logs` | Follow application logs; Ctrl+C leaves services running. |

Closing the browser leaves monitoring running. After a host reboot, run `start`
again: container restart policies do not start host Codex workers. `--no-open`
keeps the browser closed. The dashboard is loopback-only on port 8787; use a
trusted `ssh -N -L 8787:127.0.0.1:8787 user@server` tunnel for remote access and
keep `private/dashboard/access.key` private. A browser session lasts eight hours;
reopen through the launcher to authenticate again.

## Downtime and catch-up

Each initialized Telegram source has a persistent baseline and history cursor in
PostgreSQL. After a restart, the reader fetches messages after that cursor through
a captured current message ID, oldest first, in pages. The page's messages,
revision records and outgoing events commit together with its cursor. A failed
transaction leaves the cursor unchanged, so that page is retried. Live updates
and history reads are deduplicated. No manual cursor reset is needed.

This catches up messages still available to the account; it cannot recover a
post deleted before it was read, access to a lost source, protected/self-destructing
content, or history from before a source's first baseline. Tracked-message edits
are reconciled within the configured edit window (default seven days); edits
outside that window are not guaranteed. Invalid publications are quarantined,
not silently treated as evaluated vacancies. Keep database volumes and the
Telegram session; deleting them destroys the continuity this relies on.

The reader persists the duration and retry deadline returned by Telegram for
both flood wait variants. During the cooldown it keeps the live connection open
when available, and rotates the scan order after a rate-limited request.
The daily health check runs at the configured health-report time in the owner’s
timezone. It alerts on newly detected stalled scans and on scheduled digest or
health-report deliveries that remain failed. Healthy checks and scan recovery
are silent. The reader setting `stale_scan_seconds` controls scan freshness at
the daily check, with a minimum of two configured catch-up intervals. Incident
notices retry temporary Telegram failures for up to 24 hours.

Collection, matching and notification are separate stages. Durable inbox/outbox
and job records survive outages. Network and quota retries keep pending work;
exhausted attempts remain visible as failed and may need replay. AI processing
still depends on content availability and account allowance. Sparse batches may
wait ten minutes. Catch-up is not a guarantee that every post immediately gets
an AI score or an alert.

Digests preserve their snapshots and delivery parts. With `missed_runs: "coalesce"`,
missed schedule slots produce one catch-up digest; `next_scheduled` waits for the
next slot. Late evaluations enter a later digest. `/digest` is an on-demand
preview and does not advance the planned schedule. Already delivered entries
are not rescheduled just because the system restarted.

## Configuration changes

Edit `config/live.local.json`, not the generated copies in `private/live/`.
Validate/regenerate while preserving profiles, source identities and sessions:

```bash
.venv/bin/python scripts/prepare_live_runtime.py --config config/live.local.json --replace-generated
```

The command validates before replacing existing generated files. Activation
requires container recreation because configuration files are mounted read-only;
`restart` alone can retain an old file mount. For delivery-only settings,
recreate only the output bot using the installed image, then ensure host workers
are running:

```bash
export JOB_WATCHER_UID=$(id -u)
export JOB_WATCHER_GID=$(id -g)
docker compose -p jobmagnique-live -f compose.yaml -f docker/compose.live.yaml up -d --no-deps --no-build --force-recreate --wait telegram-bot
./jobmagnet start
```

For source, profile or code changes, back up first and use a coordinated drain
and recreation of affected services; do not replace profiles under an active
inference lease. Internal deployment support is in
[assistant/deployment.py](../src/job_watcher/assistant/deployment.py). Never use
`down -v`, delete sessions or reset cursors to apply settings.

Quiet hours are disabled with `"quiet_hours": {"enabled": false}`. When enabled,
use valid `HH:MM` start/end values and an IANA timezone. Quiet hours only delay
automatic delivery; collection and matching continue. `urgent_override_quiet_hours`
can exempt strong alerts, but never overrides `/pause`.

Private profile files are selected through `profile_directory` and
`active_profiles`; their paths resolve relative to the master config. Each
profile needs a stable ID, enabled/reviewed state and declared criteria. Increment
its version when criteria, shared policy or confirmed candidate facts change (the
matcher refuses to start when a version is reused with different content).
Changes apply to new assessments only: nothing is rescored, and an assessment by
an older version of an active profile stays valid for digests, the overview
(marked `profile vN`) and the feed. Instant alerts are sent only for assessments
by the current versions. Runtime changes of `/location` or feedback rules requeue
waiting vacancies with the new setting without rescoring existing assessments.
Owner matching preferences set through `/do` are the exception: they still
recheck recent vacancies and hold stale results back from delivery.
Evaluate each search independently. Shared eligibility blockers and unknowns
apply before numeric thresholds. Keep profile/CV inputs out of Git.

Put rules that apply to every search into the shared policy
(`config/profile_support/shared-policy.json`, bump its `version`) rather than
into owner feedback: a violated required criterion or a matched stop factor
rejects the vacancy but keeps its fit score, while a hard feedback rule forces
score 0. For pay in other currencies, give the `compensation` criterion
`equivalents` such as `{"RUB": "270000", "EUR": "2800"}` (same period and basis):
pay is compared only with the minimum in its own currency and never converted,
and a currency without a listed minimum stays unknown. Example stop factor:
`{"field": "exclusions", "operator": "contains_any", "operand": ["..."]}`.

`match_thresholds.partial` (default `0.40`, at most `soft`) is the floor for
vacancies scored only from a source post or fragment because the full page was
unavailable: at or above it they stay `potential` even below `soft`, below it
they are rejected, and they are never `chosen`.

Two vacancy-level rules under `admission` keep vacancies out of automatic AI
evaluation, alerts and scheduled digests (state `locally_filtered`):

- `max_vacancy_age_days` (default `21`, `null` disables): the newest source post
  (`published_at`, else `discovered_at`) is older than the limit. The matcher
  re-checks every vacancy on each Codex claim, so a queued or already assessed
  vacancy is withdrawn once it ages out. A newer post makes it current again.
  Reason `vacancy_stale`.
- `exclude_unavailable` (default `true`): every job link's latest retrieval
  confirmed removal: HTTP 404/410 (`not_found`, `job_not_found`), an archived
  Habr Career page (`job_archived`) or a Hirify API 404 for an archived vacancy
  (`hirify_not_found`). Such a vacancy is not assessed from its source post.
  Denied, sign-in and transport failures still fall back to the post. Reason
  `vacancy_unavailable`.

Filtered vacancies stay readable through `/do` and custom job requests;
`reprocess-publication` overrides both rules for that exact publication
revision. Manual `/digest` follows the automatic rules. A Hirify description
is cached for `hirify_cache_seconds`, so an archive within that window is
noticed only on the next read.

Digests require numeric `match_thresholds`; configure 1–7 weekdays, time,
timezone, empty-digest behavior and limits under `digest_schedule`. Increment
its version when changing those settings. Pagination/overflow remains available
for later runs rather than being marked delivered early.

### Weekly health report

`health_report` schedules a compact Russian report on pipeline health, by default
`{"enabled": true, "weekdays": [1], "time": "10:00", "missed_runs": "coalesce"}`
(Monday 10:00 in the configured `timezone`; `enabled` defaults to `false`).
Validation matches digests (ISO weekdays 1–7, `HH:MM`); a changed schedule takes
effect after the bot is recreated, without a rebuild. It covers the last 7 days and
compares them with the 7 days before (⚠️ marks what got worse): new posts and
vacancies, Codex assessments, alerts and digests; how new vacancies were assessed
(full page/API text, post fallback, Telegram post without a link, texts under 600
characters, *Content unavailable* by cause, source and domain); description
requests and failures by error code/HTTP status and domain; Codex batches, errors,
failed jobs and tokens; and the current retrieval/Codex backlog, including retries
more than an hour past their time and the oldest pending Codex job.

The bot owns the schedule (`telegram_bot/027_health_reports.sql`) and sends
`health.report.requested`; the matcher computes the figures from its own tables and
answers `health.report.computed`; the bot adds its own delivery counts, keeps the
snapshot in `health_reports` and sends it through durable outbound parts. Health
reports are system messages: `/pause` and quiet hours do not hold them. A missed
slot produces one catch-up report for the week that ended at that slot
(`"next_scheduled"` skips it). `/health` never moves the planned slot; a second
`/health` within 10 minutes reuses the pending request. If the matcher is down the
request waits in its queue; the report notes when it was computed late. Replay a
failed send with `telegram-bot replay-delivery <request_id>`.

### Jev pre-filter

`jev` runs the TypeSafe Jev classifier beside Codex, for example
`{"enabled": true, "mode": "filter", "cutoff": 0.33}` (defaults: mode `shadow`,
model `jev-1.14.0`, `cutoff` 0.35, `filter_wait_minutes` 30, `batch_size` 5,
`daily_vacancy_limit` 500, `lookback_hours` 24). It needs `codex.enabled` and is
rendered into the matcher configuration only.

The host Jev worker (`private/jev-worker/`, started with the dashboard like the
Codex worker) claims each recent Codex job through `matcher jev-claim`, asks Jev
two requests per vacancy (job questions without candidate facts, then readiness
with them) and returns the raw answers through `matcher jev-complete`. The
matcher validates them against questions built from its own profiles and stores,
in `jev_shadow` (`matcher/022_jev_shadow.sql`, one row per Codex job since
`023_jev_filter.sql`), the answers, per-profile results and two decisions:
strict, and lenient where a location mismatch alone never filters a vacancy out.

- `shadow`: nothing is applied; every vacancy goes to Codex.
- `filter`: a fresh Codex job waits for Jev's strict decision. A drop screens the
  job out before Codex: the dashboard shows the vacancy as **Jev filtered** with
  its reason (`jev_criteria`, `jev_low_score`, `jev_not_vacancy`) under **AI
  screened out**. A send, a Jev failure, or no decision within
  `filter_wait_minutes` lets Codex assess it as before, so a Jev outage only
  delays matching. Jobs Codex already attempted and owner-forced jobs never
  wait; `matcher reprocess-publication <source> <external id> <revision>` forces
  a full Codex assessment of a Jev-filtered publication. Jev serves waiting jobs
  before shadow-only work. To roll back, set `mode` to `shadow`, regenerate the
  configuration and recreate the matcher.

The API key is read from `secrets/jev-key.txt` (mode 600) and never logged; the
worker log holds counts, tokens and error codes only. Jev costs about $0.042 per
million input tokens; `matcher jev-status` shows the mode, 7-day usage and how
many jobs it filtered. An authentication or missing-key error pauses the worker
for an hour (in filter mode Codex then takes jobs after the wait).

`PYTHONPATH=src .venv/bin/python scripts/jev_shadow_report.py --days 14` writes
`my/reports/jev-shadow-<date>.html`: how many vacancies each variant sends to
Codex and which ones Codex kept that Jev drops. In filter mode Codex no longer
sees dropped vacancies, so the report covers only what Jev sent or failed on.

## Sources and evaluation

`config/live.local.json` is the actual source catalog. Each source has a unique
ID, username, pinned peer ID, enabled state and collection review. The reader
uses only explicitly enabled sources; it does not join channels or send commands
to input bots. Review applicable source restrictions before collection/AI use.

With `content.enabled`, conservative local text analysis identifies jobs, links,
explicit sections and uncertain posts. Linked jobs retrieve fuller descriptions;
informative Telegram-only posts can be evaluated directly. Ambiguous posts and
missing information remain visible rather than being aggressively rejected.
Unavailable originals expose a reason such as access denied, timeout, login
required or missing description. Post fallbacks retain their partial provenance.

Canonical job links let reposts and later digests reuse existing jobs/judgments.
Hirify URL slug aliases use the exact numeric job ID. The dashboard's **Source
quality** compares raw posts, unique jobs, settled useful results and attributed
AI usage. Small samples and incomplete evaluations are labeled; source removal
is advisory and manual. **Vacancies** includes pending/failed items as well as
chosen, potential and rejected outcomes. Open an item for source links, evidence,
blockers, unknowns and retrieval errors. A score is profile fit, not hiring odds.

Hirify uses your API key and API quotas. Public-description adapters support
InGameJob, LinkedIn guest jobs, Greenhouse, Ashby and Lever, plus bounded
HTML/JobPosting extraction. Conservative readable HTML extraction also supports
scoped main/article/detail regions in English and Russian when one job has a
clear title and substantive duties, skills or employment conditions. It excludes
navigation, forms, hidden text, comments and recommendations; arbitrary page
bodies, metadata snippets, articles, roundups and incomplete announcements do not
become complete job descriptions. The scoped Work With Indies detail markup has
successful private captured-page extraction; malformed JSON-LD does not prevent
otherwise valid readable extraction. A JobPosting description shorter than 600
characters is treated as a teaser: when the page's own description (microdata,
a site selector such as getmatch's, or readable extraction) is longer, that text
is used instead. hh.ru vacancy pages are read as HTML with JSON-LD; the web reader
does not offer `application/json` to hh.ru, which answers such requests with
HTTP 406 (its official API needs a registered, authorized application). A post
whose only external link is a page (including teletype.in and telegra.ph
articles) treats that link as its job link even without job words in the text.

LinkedIn public post extraction binds the requested activity/share identifier to
the primary card and its structured activity identity. It prefers scoped external
Apply/job links, which are retrieved separately under the existing safe HTTP
policy. Without an external original, a substantive complete single-job post may
be retained as `original_page` with adapter `linkedin_post` and the exact post URL.
A public post with one clear role and sparse details enters matching as a
`fragment` using the shared post triage rules. It uses the partial-content
threshold and is ineligible for CV generation. Contact,
profile and recommendation links, and comments by anyone other than the post
author, do not provide originals (see *Retrieval reliability* below). Brief posts
remain unavailable when their external destination fails; their text is not
promoted into complete CV context. Direct-post completeness and employer-link
routing have synthetic coverage; sampled live posts remain conservative refusals,
so broad live LinkedIn hiring-post coverage is unverified. HTTP 999 refusals are
terminal descriptive access errors without an out-of-range wire status.

Sampled Mellow Radar, AI Scout and Playrix targets return JavaScript shells
without a readable or verified embedded description; each is `render_required`.
No speculative endpoint or browser rendering is used. WantApply samples returned
HTTP 403; sampled Teletype pages were unavailable. HeadHunter, Wellfound and
continuous LinkedIn source discovery remain unimplemented. No all-source latency,
matching-recall or percentage token-saving target has been established.

### Retrieval reliability

- **Links in posts.** Regional LinkedIn job links (for example
  `ee.linkedin.com/jobs/view/...`) are recognized by their canonical job ID.
  Links that the post author leaves in their own top-level public comment are
  discovered too. Authorship is a stable author ID or exact profile reference,
  never a display name. Other commenters, nested replies and recommended posts
  are ignored, and comment text never becomes a description. Each scan reads at
  most 100 comments and keeps at most 20 links; hitting a limit makes the
  observation *partial*.
- **Refresh.** Discovered link sets are cached for
  `content.discovery_cache_ttl_seconds` (default 900). A complete new observation
  replaces that post's link set, including an empty one. A partial or failed
  observation keeps the previous links. An expired observation is refreshed at
  most once, the next time the item is needed; there is no polling. A forced
  replay uses a new generation and bypasses the cache.
- **Address fallback.** Every DNS answer must be public before any connection.
  If an address fails before response headers, the reader may try the next
  validated address: `content.max_address_attempts` (default 2) per hop and
  `content.max_total_attempts` (default 6) per retrieval. While another address
  remains, establishment is capped at `content.address_timeout_seconds`
  (default 5). The 15-second hop and 30-second total deadlines still apply.
  Certificate errors, HTTP responses (403, 999, challenges) and partial bodies
  are never retried on another address. A single-address host gets no fallback.
- **Shell pages.** `render_required` means the page is a JavaScript application
  shell with no description. `unsupported_extraction` means the page delivered
  job data in a format with no supported exact extractor. Both are final named
  failures. An HTTP 200 shell is not a retrieved job.
- **Renderer.** Browser rendering is not available and is disabled. Shell
  pages stay `render_required` until a separately approved renderer exists.

Run `python3 scripts/evaluate_retrieval.py` to check the synthetic corpus offline.
Pass `--captures DIR` to also check private captures listed in
`DIR/retrieval-labels.json`. Results go to a private `evaluation.json`. The
command exits non-zero on any wrong-identity, merged-role, wrong-scope or
missing-restriction acceptance. Synthetic results do not measure live coverage
or latency.

### Evaluate changes to digest matching

Run two implementations on the same frozen vacancy assessments. This example
changes the eligibility rule while keeping the scores and thresholds fixed.
The experimental rule excludes results whose eligibility is unknown.

```bash
umask 077
mkdir -p my/matching-eval
sample=tests/fixtures/matching_evaluation
output=my/matching-eval
.venv/bin/python -m scripts.evaluate_matching decide "$sample/snapshot.json" \
  --name production > "$output/baseline.json"
.venv/bin/python -m scripts.evaluate_matching decide "$sample/snapshot.json" \
  --name require-known \
  --policy tests.fixtures.matching_evaluation.policy:require_known_eligibility \
  > "$output/candidate.json"
.venv/bin/python -m scripts.evaluate_matching compare \
  "$sample/snapshot.json" "$sample/labels.json" \
  --baseline-decisions "$output/baseline.json" \
  --candidate-decisions "$output/candidate.json" --html > "$output/logic.html"
```

The HTML shows that Synthetic API Engineer disappears even though its score
and thresholds are unchanged. `--policy` loads a trusted local function that
receives `(case, snapshot, thresholds)` and returns a `Decision`. Another
scorer or an isolated pipeline run can emit the same versioned `DecisionRun`
format. It must supply a decision for every case and the same snapshot hash.
Use explicit states such as `screened_out`, `pending`, `content_unavailable`
or `failed` when an item never reached scoring.

Use `--json` in place of `--html` for the report as data. For a threshold-only
experiment, omit the saved candidate run and pass `--soft`, `--hard` or
`--partial`. The report shows digest eligibility before scheduling,
pagination or delivery.

To run it on your own history, stream the evaluator into the bot container so
the capture can use the owning service's read-only database transaction.

```bash
umask 077
mkdir -p my/matching-eval
docker exec -i jobmagnique-live-telegram-bot-1 python - capture \
  --from '2026-12-16T00:00:00+05:00' --until '2026-12-18T00:00:00+05:00' \
  --include-applied < scripts/evaluate_matching.py > my/matching-eval/snapshot.json
```

The window uses publication time, with discovery time as a fallback. The end
is exclusive. `--include-applied` includes current assessments outside the
window where the owner marked the vacancy applied after that assessment.
The capture carries an `applied` hint. The labels file supplies the verdicts.
Use `{"schema_version":1,"verdicts":{"VACANCY_ID:VERSION":"apply"}}` and copy
case IDs from the snapshot. Supported verdicts are `apply`, `review`, and
`skip`. Leave undecided cases out of the label map. The report counts them
separately. Keep snapshots, labels and personal reports in an ignored directory
such as `my/`. The comparison runs offline. To evaluate a changed model or
prompt, collect its decisions in a separate run over the same frozen cases.

## Telegram commands and optional features

Use the output bot's private owner chat, separate from input sources.

| Command/action | Behavior |
| --- | --- |
| `/start` | Bind the configured owner chat on first setup. |
| `/status` | Show uptime (when known), polling and sending state, last successful poll/delivery, queues, errors, quiet hours, and digest/live overview settings. |
| `/health` | Ask for the system health report for the last 7 days now; it arrives as a separate message. Does not change the planned weekly report. |
| `/overview` | Latest evaluations across categories. |
| `/monitor` / `/cancel` | Start/stop automatic overview edits. |
| `/pause` / `/resume` | Pause/resume automatic delivery; collection continues. |
| `/digest` | Preview currently available digest candidates. |
| `/profiles` | Turn search profiles on or off and set each weight (0–1, step 0.1). The score used for alerts, digests, `/overview` and the dashboard is the profile score × weight; a paused profile is ignored. Applies immediately; nothing is rescored. |
| `/location` | Choose remote only, or remote plus on-site/hybrid work in selected allowed countries and employer relocation. The choice narrows the shared `work_options` criterion (`onsite_countries`, `remote_only`, `employer_relocation`), so location is judged once, for vacancies assessed after the change. A mismatch rejects the vacancy (eligibility failed) but keeps its fit score; when the text leaves the location unclear, eligibility is unknown and the vacancy can reach digests but not instant alerts. |
| `/menu` / `/help` | List all commands, including `/prepare <id>` and assistant cancellation when enabled. |
| Match feedback | Record/correct feedback for the selected vacancy/profile versions. |
| Prepare CV | Choose a registered template/language and explicitly generate a draft. |

Changing a profile version (for example after updating `experience.md`) does
not rescore earlier vacancies. The dashboard keeps showing their score with an
"earlier profile version" marker; alerts use only assessments by the current
profile set. The matcher's startup recheck only reconciles work: it keeps an
existing assessment of unchanged content and queues Codex work only for new,
changed or never-assessed vacancies. An owner matching rule (`/do`) still
rechecks every vacancy. Between rechecks the same reconcile-only pass runs
continuously, 100 vacancies per Codex claim, so queued work, admission and the
vacancy-age limit catch up within one pass instead of on every claim.

Stopping containers prevents bot commands from being handled. `/resume` cannot
start stopped services. Explicit commands and CV requests can reply during quiet
hours. Feedback affects future evaluations; it does not automatically rescore
all completed jobs. Manual reprocessing is available in the dashboard.

The bot registers slash-command suggestions and the **Menu** button in the
configured owner's private chat after successful polling. Commands are registered
for the default language and the owner's language when an owner message is
received. Registration failures retry without blocking polling. If a Telegram
client still shows a cached menu, send `/menu` or `/start`, then reopen the chat.
API registration uses [`setMyCommands`](https://core.telegram.org/bots/api#setmycommands)
and [`setChatMenuButton`](https://core.telegram.org/bots/api#setchatmenubutton).

After owner binding and a successful poll, each sender run queues **Bot online**.
A graceful service stop queues **Bot stopping** and attempts that specific
message during the supervisor's grace period. These notices use durable outbound
parts and bypass vacancy pause/quiet hours, while preserving sender identity,
binding checks, cooldowns and uncertain-send handling. Stale unsent notices are
superseded on the next run. Shutdown delivery is best effort: a cooldown, broken
connection, missing database, forced kill, sleep or PC outage can prevent it.
`/status` reports bot-owned state; it does not assert health of other services.
Apply the new `telegram_bot/024_bot_lifecycle.sql` migration with the normal
bootstrap/migration workflow before restarting the updated bot. The command
menu and hints appear after that updated process starts; editing code alone
does not change an already running container.

Codex matching uses the existing host account and configured batching/budget;
there is no alternate paid provider. Login/quota failures preserve queued work.

The matcher packs each batch by the size of the serialized prompt, including
profile and policy data. The `batch_size` setting also caps the number of jobs.
Use `codex.max_single_input_characters` to allow a larger budget for one vacancy
without growing multi-vacancy batches. For the audited prompts, use 50,000 for
`max_input_characters` and 55,000 for `max_single_input_characters`. Work above
both budgets stays queued with its full text and resumes when the budget fits.
`./jobmagnet status` shows how many current Codex jobs are held for this reason.

Check `codex login status` under the same user as the launcher. Keep worker logs
and credentials private. Account eligibility and limits must be checked for the
owner's account; successful login alone does not establish unlimited usage.
Host workers and the dashboard reach service commands through warm sessions:
one `docker compose exec <service> python -m job_watcher <service> exec-session`
process per busy caller, reused for up to 500 commands, 15 minutes, or until
2 minutes idle. An idle poll then costs a database query, not a new interpreter.
Rebuild and recreate the service containers before restarting host workers on a
release that introduces this command; a failed session call fails like a failed
exec and is never retried.
Container healthchecks probe every 2 s while a container starts (up to 120 s)
and then once a minute: a RabbitMQ ping boots an Erlang VM and an app `health`
starts an interpreter, so frequent probes kept an idle install at several cores.
An unhealthy state is therefore reported after about three minutes; Docker does
not restart containers on health, so delivery is unaffected.
The same Codex answer also names the vacancy title and employer for the card.
Each name must be an exact one-line quote from the assessed text; anything else
is dropped, and the template extractor is used instead. Quotes are stored per
description hash in `matcher/015_codex_display.sql`, so apply that migration
before restarting the matcher. Vacancies assessed before the update keep their
template-derived names. A card whose employer is not named omits that line.

The output schema of each matching call is pinned to its batch: every claimed
vacancy exactly once and, for an evaluated vacancy, every enabled profile exactly
once and every criterion of the batch's catalog judged once in `shared_criteria`
(refs are already unique per policy context, so profiles carry no local criteria).
Before this, a clearly unrelated post (career webinar, artist, marketing or PR
role) that the model did not screen out with a quote came back as `evaluated` with
`profiles: []` or with every profile rejected and no criterion judged. Mass
rechecks after profile changes contain many such posts, and each one was retried
up to `max_attempts`: that is what the 27–29.11.2026 `codex_invalid_result`
bursts were (about 90% `missing_or_duplicated_semantic_profile`), not a load or
profile-version mismatch. A profile change during an in-flight batch only
supersedes its jobs. Rejections of the answer's shape (`missing_or_duplicated_*`,
`unused_shared_judgment`, `incomplete_semantic_criteria`, `schema_mismatch`, ...)
are not retried up to `max_attempts`: the second identical one for the same job
fails it. Content rejections such as unverified evidence keep the normal retry
policy. The raw answer of every batch with a rejected item is kept for diagnosis
in `matcher.codex_rejected_responses` (`matcher/021_codex_rejected_responses.sql`):
at most 100 kB per answer, 14 days and the newest 100 rows, with per-job rejection
slugs and the profile versions it was validated against. It may quote vacancy text
and resume facts: read it with `psql` only, never copy it into logs or issues.

The optional conversational assistant handles owner messages and stages concrete
configuration changes before approval. Its proposals/backups live under
`private/project-changes/` and `private/project-operations/`. It must not receive
public access or another user's credentials.

The optional writer needs confirmed `my/experience.md`, registered
templates and a locally built `docker/latex.Dockerfile` image. Use
`.venv/bin/python -m scripts.prepare_writer --help` for setup and
`.venv/bin/python -m scripts.backup_writer --help` for scoped backup/restore.
Generate PDF explicitly, review claims/layout and submit applications yourself.

#### Owner files

Everything you read or edit lives in `my/` (never in Git or build contexts):

| Path | Purpose |
| --- | --- |
| `my/experience.md` | Confirmed candidate facts used by matching and CV writing. |
| `my/phrasebook.json` | Fixed template text in every language. |
| `my/templates/<id>/main.tex` | Source of each current master template (`cpp`, `gamedev`, `hft`). |
| `my/templates/<id>/ru-bindings.json` | Your own Russian text for the bound fragments, if any. |
| `my/originals/` | Your original CVs. |
| `my/reports/` | Market research and other reports for you. |

Editing `main.tex` does not change the bot's template by itself: register a new
version from it (below). The registered snapshots in `private/writer/templates/`
belong to the writer. Everything else under `private/` is program or agent state.

#### Templates in several languages

Each template (`cpp`, `gamedev`, `hft`) has one master. Other languages are
derived from it without AI, using the private phrasebook
`my/phrasebook.json`
([design](../specs/designs/2026-11-26-resume-language-variants-design.md)). The
phrasebook holds:

- the language preamble and compiler for each language;
- en/ru pairs for fixed text: headings, job titles, locations, the name and skill labels;
- `keep`, a list of terms that stay as written, such as companies, technologies and
  handles.

A phrase with `"scope": "header"` applies only above the first section. For example, it
can turn the header location into "РФ" while an employer's city stays translated as usual.
The English side of a phrase must match the template text exactly.

The master marks its language preamble with `% jm:language-preamble:begin` and
`% jm:language-preamble:end` lines. Give the other language a preamble with the same
font as the master. For Computer Modern masters, Russian uses `pdflatex` with
`\usepackage[T2A]{fontenc}`, `\usepackage[utf8]{inputenc}` and
`\usepackage[english,russian]{babel}`. A different font, such as DejaVu under XeLaTeX,
changes line widths: lines overflow and a one-page CV can spill onto a second page.

Template files and the inventory are read-only inside the live writer container. Run
the file commands on the host, from the repository root, with the prefix
`JOB_WATCHER_CONFIG=config/live.local.json .venv/bin/python -m job_watcher application-writer`.
They need no database credentials.

| Host command | Effect |
| --- | --- |
| `register-template <bundle> <manifest>` | Register a master version as `<id>/<version>.<language>.json`. |
| `localize-template <id> <version> <language> [--bindings FILE]` | Derive or re-derive the other language. On `untranslated_fixed_text` it lists the words to add to the phrasebook (phrase or `keep`); nothing is written. `FILE` is a private JSON file `{"bindings": {"summary": "...", ...}}` with your own text for every bound fragment in that language. With it, the variant reads correctly as is and its baseline PDF is a finished CV. Without it, the bound fragments keep the master's wording and the writer must rewrite all of them. |
| `writer-baseline <id> <version> <language>` | Compile with the locked image (`config/latex-toolchain.lock.json`) and record the baseline. Re-run it after re-deriving. |
| `templates` | List variants, whether each is derived and whether it has a baseline. |
| `experience-rescope [--apply]` | Move inventory `Scope: role:…` lines to start-year IDs. Without `--apply` it only prints the mapping; with it, a private copy goes to `private/backups/resumes/` first. |

The live writer mounts `experience.md` as a single file. It sees a rewritten inventory
only after `./jobmagnet restart`.

Publishing needs the database, so it runs inside the live writer:

```bash
JOB_WATCHER_UID=$(id -u) JOB_WATCHER_GID=$(id -g) docker compose -p jobmagnique-live \
  -f compose.yaml -f docker/compose.live.yaml exec -T application-writer \
  python -m job_watcher application-writer publish-templates
```

It publishes every variant that has a baseline to the bot. To withdraw a template
from the bot, create an empty file named `retired` in its folder (for example
`private/writer/templates/cpp-en/retired`) and publish again. Keep its snapshots:
requests that already use it still load them.

Role IDs are `role:<company>-<start year>`, for example `role:social-quantum-2024`.
An ended role keeps its ID, and so does a translated date such as "Present"/"н.в.".
If two roles share a company and start year, or a company name is not in Latin
script, put `% jm:role-id: <slug>-<year>` on the line before that `\customcventry`.
The header role line is marked with a `% jm:headline` line before its
`\textbf{...}`; the text inside is the standard title (for example "C++ Software
Engineer", translated by the phrasebook). For each CV the writer puts the vacancy's
own role title there when it has at most 5 words and 40 characters and no slashes,
commas or colons (an English CV also needs a Latin-script title). A qualifier in
parentheses is dropped first: "Senior C++ Developer (Fintech)" becomes "Senior C++
Developer". A comma rejects the title, because it often reorders the words
("Senior Engineer, Gameplay"). Otherwise the standard title stays.
The generated PDF (and its LaTeX bundle) is named after the header, as
"First Last Role.pdf" from `\name{First}{Last}` and that role line; a template
without `\name` keeps the neutral `CV_<language>_v<revision>.pdf`.

A bullet list outside any role, such as a selected project, needs a
`% jm:project-id: <id>` line before it. Its facts then use `Scope: project:<id>`
in `experience.md`. Without the marker the writer rejects every result for that
template with `writer_invalid_result`.

A fact in `experience.md` that only makes sense for some templates lists them in a
`Templates:` line, for example `Templates: gamedev` for engine-internal technologies
such as CommonUI, Mutable or GAS. Other templates never see that fact: it is left out
of the prompt, and a draft citing it is rejected. A fact without the line serves every
template, and a new template sees no restricted fact until you add its ID. Keep the
transferable part of an achievement in an unrestricted fact and the engine-specific
naming in a restricted one with the same `Scope:`.

The preparation panel shows one button per template and the English/Русский buttons;
together they pick the language variant, and both current choices are marked with ✓.
Standing CV presentation rules apply globally, to one template ID, or to one request.

The writer keeps programming languages in their dedicated skills category and
removes standalone repeats from Core/Разработка. This rule applies without saved
preferences; ambiguous repeats require correction, and duplicates in a fixed
Core row require a template repair. An empty AI review or cached approval cannot
override this check. Language mentions in Summary and Experience remain valid. Generated text is never bold: the writer drops all emphasis.
Revisions preserve the last successful PDF. Only confirmed facts support claims;
missing qualifications are gaps, not permission to invent experience. Neither
generating a CV nor opening an application link records an application; **Mark
applied** records the owner's explicit assertion.

## Diagnose and recover

Check `./jobmagnet status` and current timestamps in the terminal. Container
health alone does not prove Telegram or model connectivity. Historical error
lines remain after successful recovery. A successful source scan clears its
current error. Sender `waiting` means no completed send, not a confirmed delivery.

- Sources stalled: inspect `last_success_at`, cursor and `last_error_code`.
  Restore network/access and let catch-up run; preserve the original baseline.
- Sources advance but scores stall: check that host workers run, Codex is logged
  in, quotas permit work, and content retrieval has completed.
- Scores exist but alerts stop: inspect `/status`, pause/quiet settings, pending
  parts and bot poller/sender errors. Do not rotate credentials for a timeout.
- Failed durable job: fix the cause, then run the owning service's
  `replay-failed EVENT_ID`. Successful jobs cannot be replayed with this command.
- Failed digest/delivery: use `telegram-bot replay-delivery DELIVERY_ID` after
  resolving the transport problem. Confirmed parts are preserved.
- Description retrieval: vacancy details show the actual cause. This can be a
  network stage (DNS, connect, TLS, headers or body), a partial response, the
  attempt limit, access or sign-in refusal, a missing description, unsupported
  extraction, a page that needs rendering, a scheduled retry, links-only, partial
  or stale discovery, or a removed binding. Details also show the sanitized
  host/path, attempt count and extractor version. *AI scoring* appears only while
  the scorer is actually working.
- Selective retrieval replay (`matcher replay-retrieval --manifest PATH`) applies
  only to current matcher-owned source requests.
  1. Write a selection file:
     `{"kind": "matcher_source_retrieval_replay", "version": 1,
     "desired_extraction_version": "<deployed fingerprint>",
     "failure_classes": ["missing_description"]}`.
     The classes are error codes, plus `discovery_empty` and `discovery_partial`.
  2. Run the command without `--apply`. This is a read-only dry run. It prints a
     manifest of exact entries: source reference, target, failure class, old
     version and request ID. The default limit is 50 per run; `--limit` accepts
     1–200.
  3. Review the manifest, save it, then rerun with `--apply`. Apply rechecks
     each entry and enqueues forced requests with `notify=false`. Discovery
     scopes get a new generation.
  4. Read the skip reasons. An entry is skipped when it was edited, removed,
     pending, retrying, already replaced or owned by another active source.
     Applying the same manifest again does nothing.

  Custom/owner references are rejected, and custom replay is deferred. Replay
  never resets cursors, imports history, changes digests or sends urgent alerts.
- Automatic retrieval recovery. The web reader's own retries span minutes, so a
  network or host outage would otherwise leave every vacancy fetched during it
  with only its source post. Every 10 minutes the matcher re-requests current
  source retrievals that finally failed with `timeout`, `dns_error`,
  `connection_error`, `tls_error`, `partial_response` or
  `hirify_transport_failure`: 1 h, 6 h and 24 h after the latest failure, at most
  three times per slot and only for requests younger than 30 days. It goes
  through the same rechecked replay path (`notify=false`, no urgent alerts);
  access/blocked and permanent failures are never selected. Attempts are counted
  in matcher `retrieval_recovery`. `matcher recover-retrieval --dry-run` lists
  what is due; without `--dry-run` it runs one sweep now (`--limit`, default 20).
- Final retrieval outcomes. When a web-reader job gives up without a final result
  (its last lease expired, or an unexpected error), the web reader's finalizer
  sends one within 5 minutes: the last error code, or `retrieval_abandoned`. The
  matcher also finalizes any `retrying` request whose scheduled retry is more than
  an hour past, marks that slot's recovery attempts as used (no re-request) and
  applies the normal post fallback.
- *Waiting for content* means a description request is pending, a retry is still
  scheduled, or an automatic recovery attempt is still to come. A vacancy whose
  retrieval is final and left no usable text is *Content unavailable* (Codex job
  state `content_unavailable`), with the retrieval cause shown on the card. A
  later request (recovery, replay or owner retry) re-enqueues it as usual. While
  a page is being (re)requested, Codex does not assess the vacancy's post-only
  fallback; it runs once the page result arrives.

Invoke service commands through the live Compose project, for example:

```bash
docker compose -p jobmagnique-live -f compose.yaml -f docker/compose.live.yaml exec -T telegram-bot python -m job_watcher telegram-bot status
```

A backlog of retry/status events is not a backlog of distinct vacancies. Repeated
unchanged cooldown progress must not generate a new event on every timer tick.
Preserve final results and original publications when reconciling duplicate
progress records; never clear queues indiscriminately.

## Backups

Before migrations or coordinated changes, quiesce workers and preserve PostgreSQL
and RabbitMQ state together with `.env`, `secrets/`, `config/live.local.json`,
selected profile/support files, Telegram session, private artifacts/templates
and the host Codex credential store. Keep archives private. Validate restoration
in isolated infrastructure, including owning roles and schema migrations. A
writer-only or assistant-only export is not a full installation backup.

Do not test restore over live state. Never run a global Docker prune or delete
volumes to resolve a timeout. Removing a message from Telegram before collection
cannot be repaired by restoring the application's backup.

## Development and validation

Python dependencies are locked in `requirements/requirements.lock` and `requirements/requirements-dev.lock`.
Install development dependencies as described in README. Services own their
schemas and exchange versioned durable events; do not read another service's
tables from application code. Preserve the writer's `ArtifactStore` and exchange
artifact IDs, not binaries or container paths.

```bash
.venv/bin/python -W error -m unittest discover -s tests -v
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/python -m pip check
.venv/bin/python scripts/run_integration.py
```

Ordinary discovery skips database/broker cases when infrastructure variables
are absent. The isolated Docker harness runs actual PostgreSQL/RabbitMQ tests,
service builds, synthetic source-to-delivery, restart, restore and privacy checks.
It uses a random `jwtest-` project, keeps private logs under `private/integration/`
and must not use real accounts or paid providers. Never run broker tests against
the live broker because isolated tests purge their queues. Synthetic config and
source catalogs live under `tests/fixtures/` and are required by these checks.

The compiler image pins its own dependencies; existing template baselines need
revalidation after compiler changes. `config/latex-toolchain.lock.json` is a
required compiler pin, not a spare application config. Historical passing tests
do not establish the current release's validity or real provider availability.

### Evaluate changes before the local commit

Use the development workflow in `AGENTS.md`. Plan the expected eval outcomes
alongside the tests. After implementation and testing, check the synthetic
matching and retrieval results before creating the local review commit. Ordinary
unittest discovery already runs both suites. For a focused run from the repo root:

```bash
.venv/bin/python -W error -m unittest -v \
  tests.unit.test_matching_evaluation \
  tests.unit.test_retrieval_evaluation
```

These suites use checked-in fixtures offline. A failing assertion identifies
an unexpected outcome against those fixtures. For matching or retrieval changes,
also report which cases improved or regressed on the same inputs. Share the
local commit ID and results with the owner for verification before publishing.

### Read-only questions through `/do`

`/do` can answer read questions about the installation's own data, for example
`/do digest of remote HFT vacancies from the last week` or
`/do all vacancies from Example Corp`. The host worker lets the model run up to
`assistant.max_read_rounds` rounds (default 4, 1–6) of read-only SQL, then shows
the rows as a list, a digest preview or job cards. A digest preview never
changes planned digests or their schedule. `assistant.read_enabled: false`
turns reads off and keeps single-call answers.

Reads run inside the owning service as `<service>_assistant`, a login role that
can select only the `assistant_*` views of its own schema (matcher: vacancies,
profile scores, publications, profiles; bot: deliveries, digests, feedback, CV
preparations; writer: CV jobs). Each query runs in a read-only transaction with
a 5-second timeout and returns at most 200 rows. The roles need
`MATCHER_ASSISTANT_PASSWORD`, `TELEGRAM_BOT_ASSISTANT_PASSWORD` and
`APPLICATION_WRITER_ASSISTANT_PASSWORD` in `.env`; `python3 scripts/create_local_env.py`
adds them to an existing `.env` for services that already have a runtime
password (an optional writer stays off) without changing other values. Without
them, the services publish no read catalog, the model is not offered reads, and
the assistant works as before.

Rows can contain vacancy text, which is untrusted. After a request has read
data, changes that would apply immediately (matching or CV preferences, CV
revisions, CV preparation from a link) are not applied; the reply quotes the
change and asks for confirmation. Proposals with Show changes/Deploy are
unaffected.

To enable reads on an existing installation: run
`python3 scripts/create_local_env.py`, rebuild `bootstrap` together with the
services (new migrations and roles apply only from a rebuilt bootstrap image),
run bootstrap, then restart the services:

```bash
docker compose -p jobmagnique-live -f compose.yaml -f docker/compose.live.yaml build bootstrap matcher telegram-bot application-writer
docker compose -p jobmagnique-live -f compose.yaml -f docker/compose.live.yaml run --rm bootstrap
./jobmagnet stop && ./jobmagnet start
```

### Preparing a CV from an owner-supplied job link

An owner request such as `/do generate cv for this job https://careers.example.test/jobs/42`
or `/do preparecv(https://example.com/jobs/42)` uses `prepare_custom_job`. A saved
job with a complete current application context reuses its card; an unsaved
public URL creates a durable `custom.description.requested` request. Web-reader
uses the existing bounded public retrieval, redirect/DNS policy, cache, retries
and host scheduling. Bot and application-writer receive independent durable
`custom.description.resolved` deliveries. Custom jobs have owner provenance,
no scored evaluation, and do not enter matching, alerts or digests.

The resulting **Prepare CV** button opens the existing template/language panel.
The owner must select **Generate PDF**; a first request does not automatically
invoke generation. Content and context are pinned to the exact complete
retrieved hash through the existing V4 draft contract and ArtifactStore.
Listing pages, ambiguous jobs, missing descriptions, authentication/CAPTCHA and
blocked/unavailable pages report failures instead of synthesizing vacancy text.
Plain saved-card lookup and existing-draft revision remain separate actions.
