"""Create private local passwords once; later runs only add `/do` read-role passwords."""

import os
from pathlib import Path
import re
import secrets
import stat

SERVICES = ("TELEGRAM_READER", "WEB_READER", "MATCHER", "TELEGRAM_BOT", "APPLICATION_WRITER")
# Owner `/do` read roles; added to an existing .env without touching other values.
ASSISTANT_SERVICES = ("MATCHER", "TELEGRAM_BOT", "APPLICATION_WRITER")


def required_names():
    names = ["POSTGRES_PASSWORD", "RABBITMQ_PASSWORD"]
    for service in SERVICES:
        for kind in ("RUNTIME", "MIGRATOR"):
            names.append(f"{service}_{kind}_PASSWORD")
    names.extend(f"{service}_ASSISTANT_PASSWORD" for service in ASSISTANT_SERVICES)
    return names


def add_missing(path):
    """Append generated values for absent names; return how many were added."""
    descriptor = os.open(path, os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "r+") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(".env is not a regular file")
        content = stream.read()
        present = set(re.findall(r"(?m)^\s*([A-Z0-9_]+)\s*=", content))
        # Optional services stay off: only services with a runtime role get a read role.
        missing = [
            f"{service}_ASSISTANT_PASSWORD"
            for service in ASSISTANT_SERVICES
            if f"{service}_RUNTIME_PASSWORD" in present
            and f"{service}_ASSISTANT_PASSWORD" not in present
        ]
        if missing:
            if content and not content.endswith("\n"):
                stream.write("\n")
            stream.write("".join(f"{name}={secrets.token_hex(24)}\n" for name in missing))
    return len(missing)


def main() -> int:
    path = Path(".env")
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        added = add_missing(path)
        print(
            f".env already exists; added {added} assistant read password(s); existing values were not changed."
        )
        return 0
    with os.fdopen(descriptor, "w") as output:
        for name in required_names():
            output.write(f"{name}={secrets.token_hex(24)}\n")
    print("Created private .env with mode 0600; values were not printed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
