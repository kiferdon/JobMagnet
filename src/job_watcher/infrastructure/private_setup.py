"""Private setup artifacts are created explicitly and never overwrite other files."""

import json
import os
from pathlib import Path


def save_setup_metadata(path: Path, kind: str, data: dict):
    value = {"kind": kind, "schema_version": 1, **data}
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists() or path.is_symlink():
        try:
            if (
                path.is_symlink()
                or path.stat().st_mode & 0o077
                or json.loads(path.read_bytes()) != value
            ):
                raise ValueError("existing setup metadata differs")
        except (OSError, ValueError):
            raise ValueError(
                "private setup output already exists; choose a new output path"
            ) from None
        return
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")
