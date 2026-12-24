# Bot Controls Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans inline, with test-driven development.

**Goal:** Discoverable Telegram commands, useful owner status, and durable startup/shutdown notifications.

**Architecture:** A shared command catalog drives help and owner-scoped Telegram metadata. Status reads bot-owned state. The sender queues lifecycle parts and uses the existing fenced delivery transport, including a targeted shutdown attempt.

**Tech Stack:** Python 3.11+, PostgreSQL, Telegram Bot API, unittest, Ruff.

**Spec:** `specs/designs/2026-11-17-bot-controls-design.md` and `job-watcher-spec.md` v0.4.

## Global Constraints

- Preserve unrelated working-tree changes and the current branch; no publication requested.
- Keep commands and metadata restricted to the configured private owner chat.
- Persist UTC times and use existing retry, sender lock, binding and identity checks.
- Services own their database schemas; no foreign table reads.
- Additional API/hosting costs are unapproved.

## Review Focus

- Metadata registration failure must not stop polling or turn a healthy poll into a permanent failure.
- Existing language-specific Telegram menus must not hide the catalog from the owner.
- Shutdown must target its own message, respect cooldowns, and remain bounded by supervisor grace.
- Unbound/wrong-owner/wrong-bot configurations must never send private lifecycle content.
- Restart must not deliver stale offline/online messages as current availability.

## Task 1: Commands and status

Model/effort: `gpt-6.1-sol`, medium for implementation; high for authorization review.

Files: create `telegram_bot/commands.py`, `telegram_bot/status.py`; modify
`telegram_bot/api.py`, `control.py`, `live_runtime.py`; add unit/integration tests.

Interfaces: `command_catalog(config)` returns Telegram command metadata;
`render_help(config)` supplies text; `render_status(conn, config, now)` reads owned state.

- [x] Add failing tests for owner-scoped menu/hints, registration retry without polling failure, `/menu` dispatch, status error/backlog/schedule fields, authorization, replay.
- [x] Run the new tests and confirm missing behavior.
- [x] Implement shared catalog, API metadata calls, retrying runtime registration, and status rendering.
- [x] Run focused unit and real PostgreSQL integration tests; expect PASS.

## Task 2: Lifecycle delivery and validation

Model/effort: `gpt-6.1-sol`, medium for implementation; high for delivery/migration/final review.

Files: create `telegram_bot/lifecycle.py` and migration `024_bot_lifecycle.sql`;
modify `infrastructure/runtime.py`, `telegram_bot/delivery.py`,
`delivery_repository.py`, `live_runtime.py`; add lifecycle tests and update operations docs.

Interfaces: lifecycle planner returns an idempotent outbound part ID; `send_once`
and `claim_part` accept an optional specific `part_id` for the shutdown send.

- [x] Add failing tests for durable startup after successful polling, shutdown delivery during quiet/pause, correct identity/binding, stale supersession, replay/restart, uncertain delivery, and targeted sending.
- [x] Run them and confirm missing behavior.
- [x] Add owned schema migration and sender lifecycle hooks; preserve normal alert/digest rules.
- [x] Run focused tests, full warnings-as-errors unittest suite, Ruff and isolated Docker integration; record failures or unavailable checks.
- [x] Review final diff and record verification. Leave changes uncommitted for the owner.

## Ledger

Controller implements inline; no delegated implementation. Current session supplies
planning/review judgment; task routing above records the required roles.
Task 1 consumes the poll timestamp added by Task 2; migration is implemented with
Task 1 so status and polling tests can run, and lifecycle columns are added in Task 2.

Validation: full local unittest suite passed (1112 tests, 466 infrastructure
skips); all 12 current controls tests passed against isolated PostgreSQL. A
supplemental Python 3.11 container tested the latest source: 24 controls,
command and activity cases passed. Ruff, formatting and diff checks passed.
The isolated Docker gate passed compiler, 465 integration and 628 unit cases,
local/live synthetic acceptance, privacy, restart and assistant deployment
checks. Its first attempt hit a dependency-download timeout; the retry passed
and removed its owned project resources. Independent Sol/high review reported
no remaining critical/important findings. No live Telegram/account check,
deployment, commit or push was performed.
