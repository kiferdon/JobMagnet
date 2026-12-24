"""Host worker for the Jev shadow pre-filter; persistence goes through the matcher CLI.

The API key is read from ``secrets/jev-key.txt`` and never printed. The log holds
counts, token usage and error codes only: no vacancy text, facts or answers.
"""

import argparse
from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
import signal
from threading import Event

from job_watcher.contracts.live import LiveProfile
from job_watcher.matcher import jev

from .codex_worker import service_command

KEY_FILE = Path("secrets/jev-key.txt")
IDLE_SECONDS = 60
BLOCKED_SECONDS = 3600


def read_key(root):
    path = Path(root) / KEY_FILE
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise jev.JevError("jev_key_unavailable")
    return path.read_text().strip()


def ask_item(client, profiles, item):
    """One vacancy: the job request plus the readiness request, answers merged."""
    rules = item.get("feedback_rules") or []
    state = jev.build_state(item["text"], profiles)
    questions = jev.build_questions(profiles, rules)
    answers, usage, model = {}, {"input_tokens": 0, "output_tokens": 0}, None
    for request_state, request_questions in jev.split_requests(state, questions):
        part, part_usage, model = client.ask(request_state, request_questions)
        answers.update(part)
        for key in usage:
            usage[key] += part_usage[key]
    return dict(id=item["id"], answers=answers, usage=usage, model=model)


def _log(**fields):
    print(
        json.dumps(dict(component="jev_shadow", at=datetime.now(UTC).isoformat(), **fields)),
        flush=True,
    )


def run_once(root, *, command=service_command, client_factory=None, key=None):
    """Process one claimed batch. Returns seconds to wait before the next claim."""
    batch = command(root, "jev-claim")
    if not batch:
        return IDLE_SECONDS
    profiles = [LiveProfile.model_validate_json(json.dumps(p)) for p in batch["profiles"]]
    results, batch_error, tokens = [], None, 0
    try:
        client = (client_factory or jev.JevClient)(
            key if key is not None else read_key(root),
            model=batch["model"],
            timeout=batch["timeout_seconds"],
        )
    except jev.JevError as failure:
        batch_error = failure.code
    if batch_error is None:
        for item in batch["items"]:
            try:
                result = ask_item(client, profiles, item)
                tokens += result["usage"]["input_tokens"]
            except jev.JevError as failure:
                result = dict(id=item["id"], error=failure.code)
                if failure.code == "jev_auth":
                    batch_error = failure.code
                    break
            results.append(result)
    outcome = command(
        root,
        "jev-complete",
        dict(token=batch["token"], items=results, error=batch_error),
    )
    errors = sorted({r["error"] for r in results if "error" in r})
    _log(
        items=len(batch["items"]),
        completed=outcome.get("completed"),
        failed=outcome.get("failed"),
        input_tokens=tokens,
        error_code=batch_error,
        item_errors=errors,
    )
    if batch_error in {"jev_auth", "jev_key_unavailable", "jev_key_invalid"}:
        return BLOCKED_SECONDS
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--instance", required=True)
    args = parser.parse_args()
    directory = args.root / "private/jev-worker"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(directory / "run.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 1
        while not stop.is_set():
            try:
                wait = run_once(args.root)
            except Exception:
                _log(error_code="jev_worker_unavailable")
                wait = 120
            if wait:
                stop.wait(wait)
    finally:
        os.close(descriptor)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
