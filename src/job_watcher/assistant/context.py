"""Bounded public repository evidence and service-owned runtime snapshots."""

import json
import os
from pathlib import Path
import re
import subprocess


class ProjectBridge:
    def __init__(
        self,
        root,
        *,
        runner=subprocess.run,
        project="jobmagnique-live",
        compose_files=None,
        env_file=None,
    ):
        self.root = Path(root).resolve()
        self.runner = runner
        if project != "jobmagnique-live" and not re.fullmatch(r"jwtest-[0-9a-f]{12}", project):
            raise ValueError("Unsupported installation identity")
        self.env_file = env_file
        self.project = project
        self.compose_files = list(
            compose_files
            or [self.root / "compose.yaml", self.root / "docker" / "compose.live.yaml"]
        )

    def compose_prefix(self):
        prefix = ["docker", "compose", "-p", self.project]
        if self.env_file is not None:
            prefix += ["--env-file", str(self.env_file)]
        for path in self.compose_files:
            prefix += ["-f", str(path)]
        return prefix

    def command(self, command, payload=None):
        allowed = {
            "assistant-ready",
            "assistant-claim",
            "assistant-context",
            "assistant-plan",
            "assistant-observation",
            "assistant-action",
            "assistant-complete",
            "assistant-defer",
            "assistant-query",
            "assistant-proposal",
            "assistant-deploy-claim",
            "assistant-deploy-result",
        }
        if command not in allowed:
            raise ValueError("unsupported assistant command")
        return self._call("telegram_bot", command, payload)

    def _call(self, service, command, payload):
        if service not in {
            "telegram_bot",
            "matcher",
            "application_writer",
            "telegram_reader",
            "web_reader",
        }:
            raise ValueError("unsupported project service")
        prefix = self.compose_prefix()
        if self.runner is subprocess.run:
            from job_watcher.exec_session import compose_command

            try:
                data = compose_command(
                    prefix, self.root, service.replace("_", "-"), command, payload
                )
            except RuntimeError:
                raise RuntimeError("project_service_unavailable") from None
            if isinstance(data, dict) and data.get("action_error"):
                raise ValueError(data["action_error"])
            return data
        result = self.runner(
            prefix
            + [
                "exec",
                "-T",
                service.replace("_", "-"),
                "python",
                "-m",
                "job_watcher",
                service.replace("_", "-"),
                command,
            ],
            cwd=self.root,
            env={
                **os.environ,
                "JOB_WATCHER_UID": str(os.getuid()),
                "JOB_WATCHER_GID": str(os.getgid()),
            },
            input=json.dumps(payload) if payload is not None else None,
            text=True,
            capture_output=True,
            timeout=30,
        )
        if result.returncode:
            raise RuntimeError("project_service_unavailable")
        data = json.loads(result.stdout)
        if isinstance(data, dict) and data.get("action_error"):
            raise ValueError(data["action_error"])
        return data

    def running_images(self, services):
        result = {}
        for service in services:
            found = self.runner(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{.Image}}",
                    self.project + "-" + service.replace("_", "-") + "-1",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if found.returncode:
                raise ValueError("Running image identity unavailable")
            result[service] = found.stdout.strip()
        return result

    def invoke(self, service, operation, payload=None):
        return self._call(
            service, "assistant-query", {"operation": operation, "arguments": payload or {}}
        )

    def recreate(self, services, images, operation_directory):
        from .deployment import atomic_write
        from .proposals import encoded

        override = operation_directory / "images.json"
        atomic_write(
            override,
            encoded(
                {
                    "services": {
                        s.replace("_", "-"): {"image": images[s], "pull_policy": "never"}
                        for s in services
                    }
                }
            ),
        )
        prefix = self.compose_prefix()
        result = self.runner(
            prefix
            + [
                "-f",
                str(override),
                "up",
                "-d",
                "--no-deps",
                "--no-build",
                "--pull",
                "never",
                "--force-recreate",
                *[s.replace("_", "-") for s in services],
            ],
            cwd=self.root,
            env={
                **os.environ,
                "JOB_WATCHER_UID": str(os.getuid()),
                "JOB_WATCHER_GID": str(os.getgid()),
            },
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode:
            raise RuntimeError("configuration_recreation_failed")

    def _verified_snapshot(self, service, checksum):
        snapshot = self.invoke(service, "snapshot")
        return (
            snapshot.get("loaded_config_sha256") == checksum
            and snapshot.get("runtime_health", {}).get("healthy") is True
            and self.invoke(service, "activation_health").get("healthy") is True
        )

    def verify(self, expected, images):
        import time

        deadline = time.monotonic() + 30
        while True:
            try:
                if self.running_images(expected) == images and all(
                    self._verified_snapshot(service, checksum)
                    for service, checksum in expected.items()
                ):
                    return True
            except (RuntimeError, ValueError, OSError):
                pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)


def repository_evidence(root, text, *, max_characters=16000):
    root = Path(root).resolve()
    tokens = {v.casefold() for v in re.findall(r"[\w+]{3,}", text)}
    candidates = []
    for prefix, pattern in [(root / "docs", "*.md"), (root / "src/job_watcher", "*.py")]:
        if not prefix.exists():
            continue
        for path in prefix.rglob(pattern):
            if (
                path.is_symlink()
                or any(part.is_symlink() for part in path.parents)
                or path.stat().st_size > 150000
            ):
                continue
            if "superpowers" in path.parts:
                continue
            content = path.read_text(errors="replace")
            score = sum(content.casefold().count(token) for token in tokens)
            if score:
                candidates.append((score, path.relative_to(root).as_posix(), content))
    output = {}
    remaining = max_characters
    for _, name, content in sorted(candidates, key=lambda v: (-v[0], v[1]))[:6]:
        if remaining <= 0:
            break
        excerpt = content[: min(2800, remaining)]
        output[name] = excerpt
        remaining -= len(excerpt)
    return output


def build_assistant_context(root, claim, bridge):
    if claim.context is not None:
        return claim.context
    runtime = {}
    for service in [
        "telegram_bot",
        "matcher",
        "application_writer",
        "telegram_reader",
        "web_reader",
    ]:
        try:
            runtime[service] = bridge.invoke(service, "snapshot")
        except (RuntimeError, ValueError):
            runtime[service] = {"unavailable": True}
    conversation = bridge.invoke(
        "telegram_bot", "conversation", {"claim": claim.model_dump(mode="json")}
    )
    anchor = conversation.get("reply_anchor") or {}
    if anchor.get("job_id"):
        try:
            capabilities = bridge.invoke(
                "application_writer",
                "template_capabilities",
                {"job_id": anchor["job_id"], "owner_id": claim.owner_id},
            )
            conversation["template_capabilities"] = (
                capabilities if capabilities.get("template_id") else {"unavailable": True}
            )
        except (RuntimeError, ValueError):
            conversation["template_capabilities"] = {"unavailable": True}
    references = repository_evidence(root, claim.text)
    reads = read_evidence(claim, bridge, runtime)
    context = {
        "runtime": runtime,
        "shared_search_policy": shared_policy_evidence(root),
        "conversation": conversation,
        "references": references,
        "invocation": {
            "requested_model": claim.settings.model,
            "reasoning": claim.settings.reasoning,
        },
        "capabilities": [
            "questions",
            "matches",
            "job_cards",
            "matching_preferences",
            "cv_preferences",
            "cv_revisions",
            "configuration_proposals",
            "task_briefs",
        ]
        + (["read_data"] if reads else []),
    }
    if reads:
        context["read"] = reads
    ceiling = claim.settings.max_input_characters - len(claim.text) - 2000
    if len(json.dumps(context, ensure_ascii=False)) > ceiling:
        context["references"] = {}
    history = context["conversation"].get("history", [])
    removed = []
    while history and len(json.dumps(context, ensure_ascii=False)) > ceiling:
        entry = history.pop(0)
        removed.append(entry.get("task_id"))
    if removed:
        context["conversation"]["summary"] = {
            "version": 1,
            "omitted_turns": len(removed),
            "note": "Older turns were omitted to fit the context limit; ask for a specific saved task when needed.",
        }
    if len(json.dumps(context, ensure_ascii=False)) > ceiling:
        raise ValueError("linked assistant context exceeds input limit")
    return context


def read_evidence(claim, bridge, runtime):
    """The read catalog and clock for read_data; absent when reads are off or unavailable."""
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    from job_watcher.contracts.assistant import READ_SERVICES

    if not claim.settings.read_enabled:
        return None
    catalog = {}
    for service in READ_SERVICES:
        if runtime.get(service, {}).get("unavailable"):
            continue
        try:
            value = bridge.invoke(service, "read_catalog")
        except (RuntimeError, ValueError):
            continue
        if value.get("views"):
            catalog[service] = value["views"]
    if not catalog:
        return None
    now = datetime.now(UTC)
    zone = runtime.get("telegram_bot", {}).get("timezone") or "Asia/Yekaterinburg"
    return {
        "now_utc": now.isoformat(timespec="seconds"),
        "owner_time_zone": zone,
        "now_local": now.astimezone(ZoneInfo(zone)).isoformat(timespec="seconds"),
        "catalog": catalog,
        "limits": {
            "rows": 200,
            "statement_timeout_seconds": 5,
            "max_rounds": claim.settings.max_read_rounds,
        },
    }


def shared_policy_evidence(root):
    from job_watcher.config_search import SharedSearchPolicy
    from .proposals import safe_path

    try:
        root = Path(root).resolve()
        path = safe_path(root, "config/live.local.json")
        raw = json.loads(path.read_text())
        name = (path.parent / raw["shared_policy_file"]).resolve().relative_to(root).as_posix()
        source = safe_path(root, name)
        if source.stat().st_mode & 0o077:
            return None
        return SharedSearchPolicy.model_validate_json(source.read_bytes()).model_dump(mode="json")
    except (ValueError, OSError, KeyError):
        return None
