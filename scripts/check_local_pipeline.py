"""Exercise the public owning-service commands in an isolated Compose project."""

import json
import time


def work_complete(statuses):
    return all(
        status[field] == 0
        for status in statuses
        for field in ["pending_outbox", "unfinished_jobs", "failed_jobs"]
    )


def service_status(compose, service):
    return json.loads(
        compose(["exec", "-T", service, "python", "-m", "job_watcher", service, "status"])
    )


def check_pipeline(compose, *, submit=True, deadline_seconds=90, expected_messages=4):
    if submit:
        for service, fixture in [
            ("telegram-reader", "telegram_publications.json"),
            ("web-reader", "web_publications.json"),
        ]:
            compose(
                [
                    "exec",
                    "-T",
                    service,
                    "python",
                    "-m",
                    "job_watcher",
                    service,
                    "submit",
                    f"fixtures/{fixture}",
                ]
            )
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        output = compose(
            [
                "exec",
                "-T",
                "telegram-bot",
                "python",
                "-m",
                "job_watcher",
                "telegram-bot",
                "messages",
            ]
        )
        messages = json.loads(output)
        if len(messages) == expected_messages:
            if len({row["vacancy_id"] for row in messages}) != expected_messages:
                raise RuntimeError("duplicate canonical notifications")
            if not any(
                "Remote C++" in row["body"] and "Systems C++" in row["body"] for row in messages
            ):
                raise RuntimeError("overlapping profile explanation missing")
            statuses = [
                service_status(compose, service)
                for service in ["telegram-reader", "web-reader", "matcher", "telegram-bot"]
            ]
            if work_complete(statuses):
                return messages
        if len(messages) > expected_messages:
            raise RuntimeError("too many ordinary urgent notifications")
        time.sleep(0.5)
    raise RuntimeError("local notification acceptance deadline expired")
