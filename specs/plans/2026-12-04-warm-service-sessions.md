# Warm Service CLI Sessions for Host Workers

> **For agentic workers:** follow `AGENTS.md` and `specs/model-routing.md`. The owner
> asked for this change on a new branch (2026-12-04); publication and live redeploy
> need a separate request.

**Problem:** host workers poll service CLI commands while idle: the assistant
worker checks two claims every 3 s, the writer every 5 s, Codex every 15 s, Jev every
60 s, and the dashboard reads every service's `status` while it is open. Each call
started `docker compose exec ... python -m job_watcher`: a Compose client plus a cold
interpreter that imports the package, about a second of a full core. Measured on
2026-12-04 at night with no work: about one core sustained in the container cgroups
(telegram-bot 38 %, postgres 27 %, application-writer 19 %, matcher 15 %), CPU package
at 94 °C, fans audible in the power-saver profile.

**Goal:** an idle poll costs one database round trip instead of a process start,
without changing what any command does.

## Design

- `job_watcher.exec_session.serve` (container side, `<service> exec-session`): one
  long-lived interpreter per session reads one JSON request per line
  (`id`, `args`, `stdin`), runs the ordinary CLI `main` with that stdin and a
  captured stdout, and answers one line (`id`, `code`, `stdout`). Commands keep their
  transactions, validation and exit codes. `run`, `authorize`, `render-gateway` and
  `exec-session` are refused. The protocol uses private copies of fds 0/1; stray
  writes to fd 1 go to stderr. The session ends when its stdin closes (host close,
  or the Compose client dying, which Docker turns into EOF: checked on the live
  matcher container).
- `SessionPool` (host side): idle sessions per service in each host process; a busy
  session never serves a second caller (the writer heartbeat thread gets its own).
  Sessions are recycled after 500 requests, 15 min of age or 2 min idle.
- **No retry after a request is written**: the host cannot know whether the command
  ran, so a broken session fails that call as a failed one-shot exec did. Only a
  session already dead before sending is replaced. A timeout kills the session; the
  command still finishes in the container, as before.
- Callers switched: `codex_worker.service_command` (also Jev),
  `writer_worker.service_command`, `ProjectBridge._call` (assistant) and
  `ComposeProvider.cli` (dashboard). Error codes and timeouts are unchanged; injected
  test runners keep the one-shot path.

No event, schema, migration or configuration change. Containers need the new image
(the `exec-session` command) before host workers restart on the new code.

## Acceptance

- Repeated calls reuse one container process; responses match requests by `id`.
- Nonzero exits, timeouts, dead sessions and concurrent callers behave as above.
- Full unit suite, ruff and the isolated Docker harness pass.
- After redeploy, idle container CPU drops well below the measured baseline.

## Files and checks

`src/job_watcher/exec_session.py`, `src/job_watcher/cli.py`,
`src/job_watcher/dashboard/{codex_worker,writer_worker,provider}.py`,
`src/job_watcher/assistant/context.py`, `tests/unit/test_exec_session.py`.
Checks: `.venv/bin/python -W error -m unittest discover -s tests -v`, `ruff check`,
`ruff format --check`, `scripts/run_integration.py`.

Model and effort: Claude Opus 5.5 (Claude Code session), single implementer.
