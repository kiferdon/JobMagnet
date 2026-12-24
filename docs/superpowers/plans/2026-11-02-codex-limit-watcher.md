# Codex Limit Watcher Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Continue every non-archived CLI session whose latest turn failed because its usage limit was exhausted, once quota is available.

**Architecture:** A Python process connects to the existing local Codex daemon over its Unix WebSocket. It reads quota and paginated session metadata, rechecks candidates before dispatching `codex queue --resume`, and records dispatch attempts in its own SQLite database. A user systemd service runs an installed copy independently of the repository.

**Tech Stack:** Python 3.11+, websockets 15.0.1, SQLite, systemd user services, Codex CLI 0.166.0.

**Spec:** User approved the proposed background watcher for all sessions stopped by quota; manually stopped, completed, active, and approval-waiting sessions remain excluded. Preserve existing session settings. No paid API or hosting.

## Global Constraints

- Use the existing daemon and its credentials; never read or log authentication tokens or conversation text.
- Work on main; preserve unrelated in-progress changes. Do not publish.
- Only failed turns with `codexErrorInfo == usageLimitExceeded` qualify.
- Fail closed on missing quota data. Refresh quota after reset; do not infer available quota from the clock alone.
- Persist an attempt before dispatch; an ambiguous crash or CLI failure must not duplicate a continuation.

## Review Focus

- Multiple quota windows: an exhausted weekly window must block a shorter-window reset.
- User resumes or stops a session between scans: recheck latest turn and runtime status.
- Crash after queueing: durable attempt suppresses resending the same turn.
- CLI reports success with a resume warning: record queue success without queueing a duplicate.
- Daemon unavailable or changes protocol: log a bounded error and reconnect later.

### Task 1: Watcher and tests

**Files:** `scripts/codex_limit_watcher.py`, `tests/unit/test_codex_limit_watcher.py`, `scripts/codex-limit-watcher-requirements.txt`.

**Interfaces:** `quota_available(response: dict) -> bool`; `Watcher(rpc, state_path, dispatch, dry_run=False).scan(now: float) -> int`; RPC callback `(method, params) -> dict`; dispatch callback `(thread: dict) -> None`.

- [x] Write tests for quota windows, missing quota, session eligibility, pagination, rechecks, restart deduplication, ambiguous failures, cooldown, and dry run; observe failure before implementation.
- [x] Implement bounded RPC calls, eligibility, persistent claims, queue dispatch, CLI options, single-instance locking, and reconnect loop.
- [x] Run focused unittest and Ruff checks; use a local WebSocket fixture to exercise transport without executing real tasks.

### Task 2: Install and verify

**Files:** `scripts/install_codex_limit_watcher.sh`, `docs/codex-limit-watcher.md`.

**Interfaces:** Installer deploys private copies and virtual environment under `~/.local/share/codex-limit-watcher`, service `codex-limit-watcher.service`, and command `~/.local/bin/codex-limit-watcher`.

- [x] Document use, stop/start, limitations, diagnostics, and the conservative ambiguous-attempt policy.
- [x] Run read-only live scan and project test suite; report unavailable checks or existing failures.
- [x] Install, enable and start the user service; verify service status and logs. No real limit exhaustion is induced.

## Execution record

- User's instruction to do this authorizes implementation and local activation; no further design gate is needed.
- Direct JSON lines were rejected by the daemon socket. A read-only HTTP handshake confirmed WebSocket framing; use a maintained client rather than custom framing.
- No commits or publication are needed for this implementation request.
- Live discovery: current terminal sessions are stored as source `vscode`, originator `codex-tui`. Include these and legacy `cli`; exclude actual editor and exec sessions because the user requested terminal tabs.
- Review reproduced a session becoming active during the final quota refresh. Regression observed failing, then moved quota refresh ahead of final turn/runtime checks.
- Project suite before final review fix: 725 tests, OK, 298 infrastructure/optional tests skipped; dedicated watcher venv runs the real WebSocket test.
- Live dispatch found Codex rejects `--cd` together with `--remote` before queueing. Removed the unnecessary directory argument, observed the argument regression fail then pass, and verified the target input queue was empty before retrying this known rejected attempt.
- Final verification: all 19 dedicated watcher tests pass, including real Unix WebSocket and subprocess tests. Repository suite: 726 tests, OK, 298 optional/infrastructure skips. Ruff and shell syntax checks pass.
- Installed script hash matches repository source. User service is enabled and active. Live dispatch queued exactly one continuation for the eligible quota-stopped session; a subsequent read confirmed a new in-progress turn and active runtime status.
