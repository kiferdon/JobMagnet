# Continue Codex after a usage-limit reset

The watcher checks the shared local Codex daemon every 60 seconds. It continues
all non-archived terminal sessions whose **latest turn failed with
`usageLimitExceeded`**, once quota is available. This includes saved terminal
sessions across projects, even if their Warp tabs have closed. A continuation
uses the existing thread and model through `codex queue --resume`; it does not
create a new conversation or change the session's permission settings.

Completed sessions, manual interruptions, active sessions, approval waits,
editor sessions, and subagents are excluded. Current Codex terminal sessions can
be recorded with source `vscode` and originator `codex-tui`; the watcher handles
that combination as well as older `cli` sessions.

## Installation and controls

Requires Linux, Python 3.11+, an active systemd user manager, and Codex CLI with
`queue --resume` and a shared local daemon. Verified against Codex 0.166.0. The
installer downloads `websockets==15.0.1` into a dedicated virtual environment;
there are no API keys, paid APIs, or hosting services to configure.

```bash
bash scripts/install_codex_limit_watcher.sh
systemctl --user status codex-limit-watcher
journalctl --user -u codex-limit-watcher -n 30 --no-pager
```

Installation copies the program into `~/.local/share/codex-limit-watcher`, writes
`~/.local/bin/codex-limit-watcher`, and enables a systemd user service. It starts
again on login and recovers when the existing Codex daemon becomes available.
It does not start or restart the Codex daemon. Run the installer again to deploy
script updates. `--no-start` installs without activating or restarting the service.

To stop automatic continuation, including after future logins:

```bash
systemctl --user disable --now codex-limit-watcher
```

To enable it again:

```bash
systemctl --user enable --now codex-limit-watcher
```

For a read-only check, use a separate state file so it can run alongside the
service:

```bash
~/.local/bin/codex-limit-watcher --once --dry-run --state /tmp/codex-watcher-check.sqlite3
```

## Behavior and limits

- All reported primary and secondary quota windows must show available capacity.
  The script rereads quota after resets; a reset timestamp alone does not allow
  continuation. Missing quota information, account denial, or spend controls
  block it. It conservatively waits for all reported model buckets to recover.
- It checks each candidate's runtime status and latest turn again immediately
  before queueing. There is still a small race if you send input at precisely the
  same time. Codex's own input queue serializes messages; it does not type into
  Warp or send shell keystrokes.
- Each failed turn receives at most one dispatch attempt. A five-minute cooldown
  per session limits repeated attempts if the next turn also exhausts quota.
- Attempts are persisted before dispatch in
  `~/.local/state/codex-limit-watcher/state.sqlite3` (or under `XDG_STATE_HOME`).
  If dispatch fails ambiguously or the process crashes during dispatch, the same
  turn is **not retried automatically**, to avoid duplicate queued work. Check
  its tab and continue manually. A new failed turn can be handled normally.
- Codex can queue successfully but warn that resumption failed. The watcher logs
  this distinction and does not enqueue a duplicate. Open that session with
  `codex resume SESSION_ID` if it does not start.
- Existing approval prompts still require you. Suspended/offline machines cannot
  work; the next check after waking reconnects and rechecks the quota.
- The watcher uses the current local daemon/account. Sessions in a separate
  `CODEX_HOME` or a remote daemon need their own watcher and state file, using
  `--socket`, `--state`, and optionally `--codex`.
- The journal contains session IDs and operational status, not conversation text,
  credentials, or task output. Its database contains only attempt identifiers,
  timestamps, and dispatch status. Records are retained to preserve deduplication.
- The watcher neither spends reset credits nor buys additional usage. Continuing
  work uses whatever plan/model settings the existing session already has.

Useful overrides: `--interval 120`, `--once`, `--dry-run`, `--socket PATH`,
`--state PATH`, and `--codex /absolute/path/to/codex`. `--interval` must be at
least 10 seconds. Run `~/.local/bin/codex-limit-watcher --help` for defaults.

References: [Codex developer commands](https://learn.chatgpt.com/docs/developer-commands?surface=cli),
[Codex App Server protocol](https://learn.chatgpt.com/docs/app-server),
and [websockets Unix client](https://websockets.readthedocs.io/en/15.0/reference/sync/client.html).
