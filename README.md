# JobMagnet

A personal job monitor with Telegram sources, multiple search profiles, AI
matching, a local dashboard and scheduled digests. Optional CV preparation uses
local LaTeX templates. Applications are submitted manually.

## Try it with synthetic data

On Linux with Python 3.11+ and Docker Engine with Compose/Buildx, run from the
repository root:

```bash
git clone https://github.com/kiferdon/JobMagnet.git
cd JobMagnet
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements/requirements-dev.lock
.venv/bin/python -m pip install --no-build-isolation --no-deps -e .
.venv/bin/python -m pip check
.venv/bin/python scripts/run_integration.py
```

The harness creates a temporary Compose project and exercises the path from sample
publications through matching to locally captured notifications. It also checks
restarts, backup restoration, and private configuration boundaries, then cleans up
the test project. This uses synthetic data and needs no Telegram, Codex, or paid
provider account. Docker may download images and dependencies on the first run.

## Source coverage

- Telegram collection uses an explicit allowlist of channels or bot dialogs.
- Linked job pages can be retrieved through supported APIs, adapters, or public
  HTML. HeadHunter vacancy links can be read as HTML. HeadHunter and Wellfound
  source discovery are unimplemented.
- LinkedIn guest jobs and individual public hiring-post links have retrieval
  paths. Continuous LinkedIn discovery is unimplemented, and broad live
  hiring-post coverage is unverified.

See [source coverage and access limits](docs/operations.md#sources-and-evaluation)
before configuring a live source.

## Run this installation

```bash
./jobmagnet start
./jobmagnet status
./jobmagnet stop
```

`status` shows service issues, the latest scheduled digest and its next run,
Telegram source errors, and outstanding work. The web-reader line counts records
created in the past seven days. Use `./jobmagnet status --json` for the full
diagnostic snapshot.

`start` restores Docker services and the host AI workers. Run it after a host
reboot: Docker can restart containers by itself, but it does not start those
workers. Closing the dashboard leaves monitoring running. Stopping preserves
messages, queues, Telegram sessions and progress.

The dashboard is at `http://127.0.0.1:8787`. Open it through `./jobmagnet` to
sign in locally. Use `./jobmagnet terminal` for service status and errors.
For a headless host, use `./jobmagnet start --no-open` and a trusted SSH tunnel.
Never expose the dashboard or Docker socket publicly.

The [operations guide](docs/operations.md) covers missed messages, configuration,
profiles, sources, commands, failures, backups and validation. Approved
engineering designs/plans and agent model instructions
live under [specs](specs/), alongside the original
[requirements](job-watcher-spec.md).

## Private configuration

| Path | Purpose |
| --- | --- |
| `config/live.local.json` | Master source, delivery, matching and optional-feature settings. |
| `config/job_profiles/` | Selected private search profiles. |
| `config/profile_support/` | Shared policy and supporting private profile inputs. |
| `private/live/` | Generated service-specific configuration; regenerate from the master. |
| `secrets/` | Your Telegram/Hirify credentials and internal service credentials. |
| `private/telegram-session/` | Persistent Telegram account session; preserve it. |
| `my/` | Yours to read and edit: `experience.md`, `phrasebook.json`, template sources `templates/<id>/main.tex`, your original CVs and reports. Nothing else goes here. |
| `private/` | Program and agent state only (generated configs, sessions, registered templates, CV artifacts, backups); do not edit by hand. |
| `.env` | Generated database and broker passwords. |

These files are excluded from Git and Docker build contexts. Keep existing files;
changing credentials or deleting sessions is not a network recovery procedure.
Bundled synthetic configuration belongs under `tests/fixtures/` and is only for
tests; it is not an installation configuration.

## New installation

Install the Python dependencies as in the synthetic quickstart. Install the
Codex CLI under the same user that runs the launcher. Each live installation
requires its own Telegram account/API application, output bot and eligible
Codex account. Host workers use ChatGPT-authenticated Codex.
One live installation is supported per Docker daemon. The Compose project
name remains `jobmagnique-live` so existing volumes and containers retain
their project identity.

```bash
python3 scripts/create_local_env.py
codex login
codex login status
```

The environment generator creates private passwords. On an existing `.env` it
only appends the `/do` read-role passwords of services that already have a
runtime password and never changes existing values. Do not run it to recover an
existing installation.

Start from the [disabled live configuration example](config/live.example.json):

```bash
test -e config/live.local.json || install -m 600 config/live.example.json config/live.local.json
```

Set your own source addresses, profile rules, credential-file paths, timezone and
quiet hours. The example leaves the sample source and all live activity disabled.
Keep `reader_enabled`, `notifications_enabled`, assistant and writer disabled
until identities and inputs are reviewed. Configuration fields are defined by
[LiveConfig](src/job_watcher/config_live.py); profile fields are defined by
[LiveProfile](src/job_watcher/contracts/live.py). Credential files contain
only your own values: reader JSON has `api_id` and `api_hash`; output-bot JSON
has `token`; an optional Hirify key is a separate text file. Use mode `0600` for
private files and `0700` for their directories.

Set `enabled: true` on each source entry you want to resolve. Keep the global
`reader_enabled` and `notifications_enabled` settings false during setup.
Authorize and verify locally, keeping credentials and login codes out of Git
and command history:

```bash
JOB_WATCHER_CONFIG=config/live.local.json .venv/bin/python -m job_watcher telegram-reader authorize
JOB_WATCHER_CONFIG=config/live.local.json .venv/bin/python -m job_watcher telegram-bot verify
JOB_WATCHER_CONFIG=config/live.local.json .venv/bin/python -m job_watcher telegram-reader resolve-sources
```

Copy the verified owner/bot/source IDs from the private metadata files into the
master. Set the private destination to the owner ID. Set each resolved source's
`peer_id`, mark permitted sources as `collection_reviewed`, and mark the
profiles you reviewed as `reviewed`. Then enable collection and notifications. A source's
first scan starts at its current message ID; it does not import earlier history.
See the operations guide before enabling content matching, assistant or writer.

```bash
.venv/bin/python scripts/prepare_live_runtime.py --config config/live.local.json
export JOB_WATCHER_UID=$(id -u)
export JOB_WATCHER_GID=$(id -g)
docker compose -p jobmagnique-live -f compose.yaml -f docker/compose.live.yaml up -d --wait postgres rabbitmq
docker compose -p jobmagnique-live -f compose.yaml -f docker/compose.live.yaml run --build --rm bootstrap
docker compose -p jobmagnique-live -f compose.yaml -f docker/compose.live.yaml build telegram-reader web-reader matcher telegram-bot
./jobmagnet start
```

Send `/start` to your output bot, then `/status` and `/overview`. Bootstrap is
only for this application's dedicated database cluster. Never print resolved
Compose configuration: it includes passwords.

## Provider terms and limits

Review the [Telegram API terms](https://core.telegram.org/api/terms) and its
[content licensing and AI scraping terms](https://telegram.org/tos/content-licensing)
before collecting or processing messages. Leave Telegram-fed AI processing
disabled unless the use is permitted under those terms. Enable automated
retrieval only for sources that permit it. LinkedIn restricts unauthorized
automation under its [User Agreement](https://www.linkedin.com/legal/user-agreement).

Codex CLI access depends on your account and plan. Before enabling host AI
workers, check [Codex plan eligibility and usage limits](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan)
and make sure you can share the configured inputs with the provider.

Licensed under [MIT](LICENSE). Third-party services, content and templates retain
their own licenses and access conditions. No account, hosting or model credits
are purchased automatically.
