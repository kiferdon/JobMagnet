"""Prepare optional writer credentials and scoped files without rotating existing secrets."""

import argparse
import json
from pathlib import Path
import secrets
import os
import tempfile
from job_watcher.application_writer.artifacts import private_directory, private_write
from job_watcher.config_live import load_live_config
from scripts.prepare_live_runtime import scoped_configurations, write_configurations


def _replace_private(path, data):
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("private file required")
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".writer-setup-")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def prepare_writer(root, config_path, *, enable=False):
    root = Path(root).resolve()
    config_path = Path(config_path)
    if not config_path.is_absolute():
        config_path = root / config_path
    master = load_live_config(config_path)
    token_path = root / "secrets/writer-service.json"
    private_directory(token_path.parent)
    if token_path.exists():
        if token_path.is_symlink() or token_path.stat().st_mode & 0o077:
            raise ValueError("unsafe writer credentials")
        tokens = json.loads(token_path.read_bytes())
        if set(tokens) != {"reader", "worker"} or any(
            not isinstance(t, str) or len(t) < 32 for t in tokens.values()
        ):
            raise ValueError("invalid writer credentials")
    else:
        tokens = {kind: secrets.token_urlsafe(48) for kind in ("reader", "worker")}
        private_write(token_path, json.dumps(tokens).encode())
    for relative, value in [
        (
            "private/writer-worker/access.json",
            {
                "base_url": "http://application-writer:8790",
                "token": tokens["worker"],
                "transport": "docker-internal",
            },
        ),
        (
            "private/writer-bot/access.json",
            {"base_url": "http://application-writer:8790", "token": tokens["reader"]},
        ),
    ]:
        path = root / relative
        private_directory(path.parent)
        if path.exists():
            if path.is_symlink() or path.stat().st_mode & 0o077:
                raise ValueError("unsafe writer credential")
            previous = json.loads(path.read_bytes())
            if previous != value:
                legacy = {"base_url": "http://127.0.0.1:8790", "token": tokens["worker"]}
                if relative == "private/writer-worker/access.json" and previous == legacy:
                    _replace_private(path, json.dumps(value).encode())
                else:
                    raise ValueError("existing writer credential mismatch")
        else:
            private_write(path, json.dumps(value).encode())
    env_path = root / ".env"
    if env_path.is_symlink() or env_path.stat().st_mode & 0o077:
        raise ValueError("private environment required")
    content = env_path.read_text()
    lines = content.splitlines()
    for kind in ("RUNTIME", "MIGRATOR"):
        name = f"APPLICATION_WRITER_{kind}_PASSWORD"
        if not any(line.startswith(name + "=") and line.split("=", 1)[1].strip() for line in lines):
            lines = [line for line in lines if not line.startswith(name + "=")]
            lines.append(name + "=" + secrets.token_hex(24))
    _replace_private(env_path, ("\n".join(lines) + "\n").encode())
    for relative in (
        "private/writer/artifacts",
        "private/writer/templates",
        "private/backups/writer",
    ):
        private_directory(root / relative)
    if enable:
        raw = json.loads(config_path.read_bytes())
        raw["writer"] = {
            **raw.get("writer", {}),
            "enabled": True,
            "service_token_file": str(token_path),
        }
        _replace_private(config_path, json.dumps(raw, ensure_ascii=False, indent=2).encode())
        master = load_live_config(config_path)
    write_configurations(scoped_configurations(master), root / "private/live", replace=True)
    return {"configured": True, "enabled": master.writer.enabled}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--config", type=Path, default=Path("config/live.local.json"))
    parser.add_argument("--enable", action="store_true")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(prepare_writer(args.root, args.config, enable=args.enable)))
        return 0
    except Exception:
        print(json.dumps({"error_code": "writer_setup_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
