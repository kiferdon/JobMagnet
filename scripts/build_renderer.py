"""Build or verify the renderer image against config/renderer.lock.json.

    build_renderer.py --tag IMAGE            build, then refuse any drift from the lock
    build_renderer.py --tag IMAGE --verify   verify an existing image only
    build_renderer.py --tag IMAGE --update-lock
                                             build and record a reviewed new lock

The browser download is pinned by digest at build time; Debian packages pulled
by ``playwright install --with-deps`` are recorded as a manifest digest, so a
security rebuild that changes them needs a reviewed ``--update-lock``.
"""

import argparse
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "config" / "renderer.lock.json"
SECCOMP = ROOT / "src" / "job_watcher" / "infrastructure" / "seccomp"
DEFAULT_BASE = (
    "python:3.12-slim-bookworm@sha256:"
    "935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df"
)
MAX_AGE_DAYS = 30


def _digest(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def source_facts():
    return {
        "driver_sha256": _digest(ROOT / "renderer" / "driver.py"),
        "requirements_sha256": _digest(ROOT / "renderer" / "requirements.lock"),
        "seccomp_profile_sha256": _digest(SECCOMP / "renderer.json"),
        "seccomp_baseline_sha256": _digest(SECCOMP / "docker-default.json"),
    }


def _run(args, timeout=1800):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        sys.stderr.write(result.stderr[-4000:])
        raise RuntimeError("command failed: " + " ".join(args[:3]))
    return result.stdout


def image_facts(tag):
    image_id = _run(["docker", "image", "inspect", "--format", "{{.Id}}", tag], 60).strip()
    info = json.loads(
        _run(["docker", "run", "--rm", "--entrypoint", "cat", tag, "/opt/renderer/build-info.json"])
    )
    packages = _run(
        ["docker", "run", "--rm", "--entrypoint", "cat", tag, "/opt/renderer/packages.txt"]
    )
    size = int(_run(["docker", "image", "inspect", "--format", "{{.Size}}", tag], 60))
    return {
        "image_id": image_id,
        "package_manifest_sha256": sha256(packages.encode()).hexdigest(),
        "size_bytes": size,
        **info,
    }


def build(tag, lock):
    if not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+", tag):
        raise ValueError("invalid image tag")
    args = [
        "docker",
        "build",
        "-q",
        "-f",
        str(ROOT / "docker" / "renderer.Dockerfile"),
        "--build-arg",
        "BASE_IMAGE=" + (lock["base_image"] if lock else DEFAULT_BASE),
        "--build-arg",
        "EXPECTED_BROWSER_SHA256=" + (lock["browser_sha256"] if lock else ""),
        "--label",
        "jobmagnique.component=renderer",
        "-t",
        tag,
        str(ROOT / "renderer"),
    ]
    _run(args, 3600)


def drift(lock, facts, *, image_id=True):
    keys = [
        "chromium_version",
        "chromium_revision",
        "playwright_version",
        "browser_sha256",
        "driver_sha256",
        "requirements_sha256",
        "seccomp_profile_sha256",
        "seccomp_baseline_sha256",
        "package_manifest_sha256",
    ]
    if image_id:
        keys.append("image_id")
    return sorted(key for key in keys if lock.get(key) != facts.get(key))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true")
    mode.add_argument("--update-lock", action="store_true")
    parser.add_argument(
        "--ignore-image-id",
        action="store_true",
        help="compare contents only (an isolated harness rebuild has its own image ID)",
    )
    args = parser.parse_args(argv)
    lock = json.loads(LOCK.read_text()) if LOCK.exists() else None
    if lock is None and not args.update_lock:
        print("renderer lock missing; refusing an unlocked image", file=sys.stderr)
        return 2
    if not args.verify:
        build(args.tag, None if args.update_lock else lock)
    facts = {**source_facts(), **image_facts(args.tag)}
    if facts["driver_sha256"] != _digest(ROOT / "renderer" / "driver.py"):
        print("image driver differs from the source driver", file=sys.stderr)
        return 2
    if args.update_lock:
        lock = {
            "format": 1,
            "base_image": DEFAULT_BASE,
            "image_id": facts["image_id"],
            "built_at": datetime.now(UTC).date().isoformat(),
            "max_age_days": MAX_AGE_DAYS,
            **{
                key: facts[key]
                for key in (
                    "playwright_version",
                    "chromium_version",
                    "chromium_revision",
                    "browser_sha256",
                    "driver_sha256",
                    "requirements_sha256",
                    "seccomp_profile_sha256",
                    "seccomp_baseline_sha256",
                    "package_manifest_sha256",
                )
            },
        }
        LOCK.write_text(json.dumps(lock, indent=2) + "\n")
    differences = drift(lock, facts, image_id=not args.ignore_image_id)
    print(
        json.dumps(
            {
                "image_id": facts["image_id"],
                "size_bytes": facts["size_bytes"],
                "chromium_version": facts["chromium_version"],
                "drift": differences,
            }
        )
    )
    return 1 if differences else 0


if __name__ == "__main__":
    raise SystemExit(main())
