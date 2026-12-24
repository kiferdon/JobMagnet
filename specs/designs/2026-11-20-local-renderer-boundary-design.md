# Local renderer boundary (optional JavaScript rendering)

**Status:** proposal produced by the Task F feasibility study. Implementation, image build,
deployment and enabling are **not** authorized by this document. `rendering.enabled=false`
remains the default. **Planning:** Task F security worker.

This extends the [retrieval reliability design](2026-11-20-retrieval-reliability-design.md),
section "JavaScript shells and optional rendering". Evidence:
`private/implementation/retrieval-reliability-20261120/renderer-feasibility.md` and
`renderer-adversarial-results.json` (synthetic lab, Docker 29.9.2). The
[implementation plan](../plans/2026-11-20-local-renderer-boundary.md) names tasks and checks.

## Scope and non-goals

- Render only after the existing pipeline classifies a page as `render_required`, through its
  explicit shell signature. Discovery, arbitrary extraction failures and login/blocked pages never
  trigger rendering.
- The renderer handles one job URL at a time with a fresh browser context. There are no
  persistent profiles, cookies, logins, consent automation, CAPTCHA handling, POST/GraphQL replay,
  crawling or AI extraction.
- No new paid service or hosting. All dependencies are local, pinned and open source.

## Components

| Component | Runs as | Networks | Secrets/data | Owns |
| --- | --- | --- | --- | --- |
| `web_reader` worker (existing) | existing container | `internal` (DB/broker) + `render-control` | DB credentials (as today) | the durable render queue, leases, retries, the global slot, host cooldown state, extraction, provenance and outbox |
| `render-gateway` (new command in the web-reader image: `python -m job_watcher web_reader render-gateway`) | uid 65534, `cap_drop: [ALL]`, read-only, `sysctls: net.ipv4.ip_forward=0`, 256 MiB / 1 CPU | `render-control`, `render`, `render-egress` | the shared control secret only; **no DB or broker credentials** | per-session policy proxy, in-session budgets, the job handoff to the renderer, and the session request log |
| `renderer` (new image) | uid 10001, `cap_drop: [ALL]`, `no-new-privileges`, read-only, seccomp delta profile, AppArmor `docker-default`, `cpus: 1`, `mem_limit: 512m`, `memswap_limit: 512m`, `pids_limit: 256`, 256 MiB `nosuid,nodev` tmpfs `/tmp`, `restart: always` | `render` **only** | none | one render, then exit (each job gets a fresh container) |

Networks:

- `render`: `internal: true` plus
  `driver_opts: {com.docker.network.bridge.gateway_mode_ipv4: isolated}`.
- `render-control`: `internal: true`, isolated.
- `render-egress`: an ordinary bridge with NAT, used only by `render-gateway`.

The renderer's only reachable peer is the gateway, at the gateway's `render` address. All three
services sit behind the Compose profile `rendering`, so a default `up` starts none of them.

A plain `internal: true` network is **insufficient**: the host's bridge address exposes host
services bound to `0.0.0.0` (feasibility finding F1). Start-up must verify isolated mode, and fail
closed otherwise.

## Versioned interfaces

These are internal to the web-reader service, but versioned and validated like wire models
(`contracts/rendering.py`, pydantic, `extra=forbid`).

`RenderRequestV1` (worker → gateway, `POST /v1/render` on `render-control`, bearer secret,
synchronous with a 30 s limit):

```
schema_version: 1
request_id: UUID              # idempotency key = durable render job id
url: str                      # validated by safe_http._url; https/http, standard port
deadline_at: datetime (UTC)   # session start + total_seconds (queue wait excluded)
budgets: {render_seconds<=15, total_seconds<=30, max_requests<=50,
          max_bytes<=8388608, max_response_bytes<=2097152, max_dom_bytes<=2097152,
          max_redirects<=3, per_host_concurrency=1, global_outbound=2}
```

`RenderResultV1` (gateway → worker):

```
schema_version: 1
request_id: UUID
status: rendered | render_incomplete | render_failed | dom_too_large | renderer_timeout
        | renderer_crashed | renderer_cancelled | renderer_unavailable | render_busy
final_url: str | None; http_status: int | None
dom: str | None              # present only when status == rendered; <= max_dom_bytes UTF-8
dom_sha256: str | None
counters: {requests, wire_bytes, decoded_bytes, denied, outbound}
denials: [{code, host}] (bounded, sanitized; no query strings)
host_cooldowns: [{host, retry_at (UTC)}]
sandbox_verified: bool
renderer: {image_digest, chromium_version, driver_version, seccomp_profile_sha256}
started_at, finished_at: datetime (UTC)
```

The gateway ↔ renderer handoff on the `render` network:

- `GET /v1/job`: long poll. Returns `{session_id, url, render_seconds}` only while a session is
  open.
- `POST /v1/result`: the driver posts its outcome.

The gateway accepts the result only for the open `session_id`. The renderer never sees the
control secret or budgets beyond its own deadline.

## Behaviour

1. **Trigger.** `OriginalProcessor` produces `render_required`. If `rendering.enabled` is true and
   the host passes the optional allowlist, the worker enqueues a durable render job in the same
   transaction that records the failure (web-reader schema, `infrastructure/jobs.py` retry and
   backoff). Otherwise the existing `render_required` failure is final for that attempt. When the
   gateway is unhealthy, it becomes `renderer_unavailable`.
2. **Slot.** Exactly one render is in flight globally. The slot is a durable lease row in the
   worker plus a single-session lock in the gateway, which answers `render_busy`. Existing per-host
   scheduling (`_host_state`) is consulted before leasing. Cooldowns returned by the gateway are
   written back to that state.
3. **Session.** The gateway opens a session, resets its budgets and hands the URL to the next
   fresh renderer. For every browser request, the proxy applies the unchanged `safe_http`
   primitives:
   - `_url`;
   - `_resolve`: fresh DNS per request, all answers public;
   - `_PinnedConnection`: connects to the validated IP; SNI and certificate verification use the
     original host;
   - `_headers` / `_body`: wire and decoded caps.

   It then adds the lab-proven rules:
   - GET/HEAD only, no Upgrade, `CONNECT` to port 443 only, with the host also validated by DNS at
     `CONNECT` time;
   - request-header allowlist, `Set-Cookie` stripped, CORS response headers passed through;
   - MIME allowlist: HTML/JSON/text/JS/CSS;
   - per-host concurrency 1, global 2, cooldown from 429/503 and Retry-After;
   - a per-session redirect *budget* rather than URL-keyed depth;
   - the session deadline.

   When a session closes, all sockets are closed, so cancellation extends across the proxy.
4. **Completion rule.** Only `rendered` is accepted. Any of these makes the result
   `render_incomplete` and fails it closed:
   - a proxy denial,
   - a failed or aborted request,
   - a non-2xx main document,
   - a missing quiet-network/DOM-stable signal within the cap.

   The driver refuses output (`renderer_unavailable`) unless it verified Chromium's sandbox: every
   renderer process has Seccomp 2 and separate user, pid and net namespaces.
5. **Extraction.** The worker runs the existing `extract_job_page(final_url, dom, "text/html")`
   unchanged, applying all identity and requested-job checks and the complete-content rule. A
   rendered page is admitted only as one exact job. Comments, recommendations and listings stay
   excluded exactly as for fetched HTML.

   Provenance records:
   - `retrieval_method=rendered`,
   - `dom_sha256`,
   - the renderer image digest and Chromium version,
   - the request-log digest,
   - counters.

   The extracted text hash is computed as today. Results continue through the existing original
   result and outbox path, with consumer-first contract compatibility if a field is added.
6. **Failure names.** The existing `render_required` and `renderer_unavailable` are kept. New
   internal statuses map to the existing visibility classes (`render`) with safe metadata only.
   Page bodies, DOM, query secrets and stack traces never appear in logs or notifications.

## Configuration (validated, no rebuild needed)

`rendering` block in the web-reader content settings, rendered from `config/live.local.json`:

```
rendering:
  enabled: false                 # default; validated
  gateway_url: "http://render-gateway:8790"   # render-control address
  secret_file: "/run/secrets/render_control"
  allowed_hosts: []              # optional canary allowlist; empty = all render_required hosts
  budgets: {render_seconds: 15, total_seconds: 30, max_requests: 50,
            max_bytes: 8388608, max_response_bytes: 2097152, max_dom_bytes: 2097152,
            max_redirects: 3}
  max_attempts: 2
```

Validation rules:

- Budgets may only be at or below the proven values. Raising any of them requires a new
  feasibility run.
- `enabled: true` requires `gateway_url` and a readable `secret_file`.
- The worker's preflight calls `GET /v1/health`. The response must report:
  - the isolated `render` network verified (the gateway has no route beyond its interfaces, and
    the host gateway address is absent);
  - `ip_forward=0`;
  - renderer self-test passed for the current container, meaning no default route, direct
    connects to the gateway address and to `1.1.1.1` fail, and the sandbox is verified on
    `about:blank`;
  - the expected image digest.

  If any of these fails, the result is `renderer_unavailable`.

## Build and deployment

- `docker/renderer.Dockerfile`: `python:3.12-slim-bookworm@sha256:<pinned>`,
  `pip install --require-hashes` for `playwright==1.55.0` (or a newer pin after review), and
  `playwright install --with-deps --only-shell chromium`. Measured image size is about 1.28 GB.
- `config/renderer.lock.json`, analogous to `latex-toolchain.lock.json`, records:
  - base and image digests,
  - the Chromium version and revision,
  - the seccomp profile hash.

  A start-up check refuses an unlocked image.
- `infrastructure/seccomp/renderer.json` is the Docker default profile plus exactly
  `clone`, `unshare` and `chroot`. A unit test asserts the delta. This trade-off (it exposes
  user-namespace kernel surface) needs explicit owner acceptance. If it is not accepted, rendering
  stays disabled; `--no-sandbox` is not an alternative.
- Patch policy: rebuild for Chromium security releases on a fixed cadence. A stale lock beyond the
  agreed age reports `renderer_unavailable`.

## Known limits (documented, not worked around)

These pages do not fit the policy or budgets:

- responses over 2 MiB decoded, over 8 MiB total, over 50 requests, or a DOM over 2 MiB;
- POST, GraphQL, preflight, WebSocket or service-worker data paths;
- cookie, consent or login dependence;
- HTTP/2-only origins.

Same-host serialization without connection reuse may exceed 15 s at real round-trip times. Any
connection pool, or per-host concurrency above 1, needs a separate security review. Real-page fit
and latency are unmeasured and gate enabling.
