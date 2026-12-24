# Local Renderer Boundary Implementation Plan

> **For agentic workers:** this is a proposal. Implementation, image builds, deployment and
> enabling need separate owner authorization under `AGENTS.md` and `specs/model-routing.md`. It
> does not permit commits, publication or production changes.

**Goal:** render explicit `render_required` shells inside a proven egress and sandbox boundary,
keeping `rendering.enabled=false` until real-page evaluation passes.

**Design:** [local renderer boundary](../designs/2026-11-20-local-renderer-boundary-design.md).

**Evidence:**
- `private/implementation/retrieval-reliability-20261120/renderer-feasibility.md`
- `renderer-adversarial-results.json`
- the lab under `renderer-lab/`

**Owner gates before Task R1:**
- accept the seccomp delta (`clone`, `unshare`, `chroot`);
- accept an image of about 1.3 GB and the Chromium rebuild cadence;
- accept isolated-gateway networks.

If any gate is declined, stop. Rendering stays disabled.

## Global constraints

- Core retrieval tasks 1–6 do not depend on this plan.
- No cross-service table access. UTC timestamps. Durable jobs and the outbox, with
  acknowledgement after persistence.
- `safe_http` primitives are reused unchanged. Any change to them is a separate reviewed task.
- Budgets never exceed the proven values. Synthetic fixtures only in Git.
- No real-page bodies in Git.

## Tasks

| Task | Model / effort | Files | Exit evidence |
| --- | --- | --- | --- |
| R1. Contracts and config | `gpt-6.1-sol` / `medium` | `contracts/rendering.py`; rendering block in content settings / `config_live.py`; `tests/unit/test_rendering_config.py` | `enabled=false` default; budget upper bounds; `enabled=true` requires gateway URL and secret; v1 request/result round-trip and rejection tests |
| R2. Render gateway and policy proxy | `gpt-6.1-sol` / `high` | `web_reader/render_gateway.py` (strict minimal HTTP/1.1 parser, no `http.server`); `tests/unit/test_render_gateway.py` | Unit tests with fake resolver/connection port the lab matrix: private/mixed/rebinding DNS, redirects (per-session budget), CONNECT validation, method/Upgrade/MIME/header rules, cookies stripped, per-host and global slots, cooldown, all budgets, deadline/cancellation closes sockets, TLS errors fail closed; parser fuzz corpus (smuggling, oversized headers, pipelining) |
| R3. Renderer image and driver | `gpt-6.1-sol` / `medium` | `docker/renderer.Dockerfile`; `renderer/driver.py`; `infrastructure/seccomp/renderer.json`; `config/renderer.lock.json`; tests | Hash-pinned build; seccomp delta test; self-test mode; sandbox verification; completeness rule; immediate return on non-2xx; `timeout --signal=KILL` wrapper; one job then exit |
| R4. Worker integration and durable queue | `gpt-6.1-sol` / `medium` | `web_reader/original_processor.py`, `web_reader/repository.py`, a web-reader migration; integration tests | Enqueue on `render_required` only; one global lease; host-state cooldown write-back; idempotent `request_id`; restart/lease expiry recovery; unchanged `extract_job_page`; provenance fields; named failures; no DOM in logs |
| R5. Compose profile and isolated harness | `gpt-6.1-sol` / `high` | `compose.yaml` profile `rendering`; `scripts/run_integration.py` optional renderer stage; synthetic origin/DNS/trap fixtures | Fresh isolated run reproduces the containment matrix (0 trap hits, gateway-isolation probe, `ip_forward=0`); preflight fails closed when isolated mode, sandbox or lock is missing |
| R6. Evaluation and canary decision | `gpt-6.1-sol` / `high` (routine commands `gpt-6-luna` / `low`) | private evaluation report | Owner-approved list of public job URLs flagged `render_required`. Report fit rate, precision against manual labels, p50/p95 latency, attempts, bytes, renderer CPU/RAM, and pages that cannot fit. Enable a host allowlist canary only on explicit owner approval. |

## Acceptance checks (all tasks)

- `.venv/bin/python -W error -m unittest discover -s tests -v`; Ruff check and format.
- R5: `python3 scripts/run_integration.py` with the renderer stage on a Docker-accessible host.
- Every result except `rendered` leaves the job unaccepted. With `rendering.enabled=false`,
  behaviour is byte-identical to today.
- One broad `gpt-6.1-sol` / `high` security review after R5. No repeated unchanged reviews.
