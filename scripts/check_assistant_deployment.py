"""Host-only synthetic exact-version activation in an owned jwtest Compose project."""

import json
import os
from pathlib import Path
import subprocess
import sys


def check_assistant_deployment(root, project, directory, env_file, generated, log):
    import importlib.util

    if importlib.util.find_spec("pydantic") is None:
        result = subprocess.run(
            [
                str(root / ".venv/bin/python"),
                str(root / "scripts/check_assistant_deployment.py"),
                "--root",
                str(root),
                "--project",
                project,
                "--directory",
                str(directory),
                "--env-file",
                str(env_file),
            ],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=600,
        )
        log.write(result.stdout + result.stderr)
        log.flush()
        if result.returncode:
            raise RuntimeError("synthetic assistant deployment acceptance failed")
        return
    sys.path.insert(0, str(root / "src"))
    from job_watcher.assistant.context import ProjectBridge
    from job_watcher.assistant.proposals import prepare_project_change, encoded
    from job_watcher.assistant.deployment import deploy_project_change
    from job_watcher.contracts.assistant import SettingAction
    from job_watcher.telegram_bot.assistant_repository import AssistantTaskClaim

    directory = Path(directory) / "assistant"
    (directory / "private/live").mkdir(parents=True, mode=0o700)
    (directory / "config").mkdir(mode=0o700)
    # Synthetic master only; no real owner files or credentials are mounted.
    from tests.live_helpers import live_config_data
    from scripts.prepare_live_runtime import scoped_configurations
    from job_watcher.config_live import LiveConfig

    master = live_config_data(assistant={"enabled": True})
    (directory / "config/live.local.json").write_text(encoded(master))
    (directory / "config/live.local.json").chmod(0o600)
    configs = scoped_configurations(LiveConfig.model_validate_json(json.dumps(master)))
    services = {}
    for role, config in configs.items():
        service = role.replace("_", "-")
        path = directory / "private/live" / (service + ".json")
        path.write_text(encoded(config))
        path.chmod(0o600)
        mounts = [f"{path}:/app/config/live.json:ro"]
        if role in {"telegram_reader", "telegram_bot"}:
            credential = directory / (service + "-credential.json")
            credential.write_text("{}")
            credential.chmod(0o600)
            mounts.append(f"{credential}:/run/secrets/{service}.json:ro")
        if role == "telegram_reader":
            session = directory / "synthetic-telegram-session"
            session.mkdir(mode=0o700)
            mounts.append(f"{session}:/app/private/telegram-session")
        if role == "telegram_bot":
            access = directory / "synthetic-writer-reader"
            access.mkdir(mode=0o700)
            mounts.append(f"{access}:/run/writer-reader:ro")
        services[service] = {"volumes": mounts}
    # Same per-run egress bridge name as run_integration.py: docker/compose.live.yaml pins a fixed
    # name for the host firewall, which would collide with a running live install.
    networks = {
        "telegram-egress": {
            "driver_opts": {
                "com.docker.network.bridge.name": "jwe" + project.removeprefix("jwtest-")[:12]
            }
        }
    }
    overlay = directory / "overlay.json"
    overlay.write_text(json.dumps({"services": services, "networks": networks}))
    reset = directory / "no-public-ports.yaml"
    reset.write_text("services:\n  web-reader:\n    ports: !reset []\n")
    bridge = ProjectBridge(
        directory,
        project=project,
        compose_files=[
            root / "compose.yaml",
            root / "docker" / "compose.live.yaml",
            overlay,
            reset,
        ],
        env_file=env_file,
    )
    # Keep optional Hirify disabled and do not mount a real Hirify key.
    (directory / "disabled-hirify").write_text("unused-synthetic-key")
    services["web-reader"]["volumes"].append(
        f"{directory / 'disabled-hirify'}:/run/secrets/hirify-key.txt:ro"
    )
    services["web-reader"]["volumes"].append(f"{directory}:/app/private/hirify:ro")
    overlay.write_text(json.dumps({"services": services, "networks": networks}))
    prefix = bridge.compose_prefix()
    environment = {
        **os.environ,
        "JOB_WATCHER_UID": str(os.getuid()),
        "JOB_WATCHER_GID": str(os.getgid()),
    }
    effective = subprocess.run(
        prefix + ["--profile", "hirify", "config", "--format", "json"],
        cwd=directory,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if effective.returncode:
        raise RuntimeError("synthetic assistant overlay is invalid")
    definitions = json.loads(effective.stdout)["services"]
    for role in configs:
        for mount in definitions[role.replace("_", "-")].get("volumes", []):
            if mount["type"] != "bind":
                continue
            source = Path(mount["source"]).resolve()
            if (
                source.is_relative_to(root / "private") or source.is_relative_to(root / "secrets")
            ) and not source.is_relative_to(directory):
                raise RuntimeError("synthetic assistant overlay inherited a real private mount")
    started = subprocess.run(
        prefix
        + [
            "up",
            "-d",
            "--no-build",
            "--no-deps",
            "--force-recreate",
            *[s.replace("_", "-") for s in configs],
        ],
        cwd=directory,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )
    log.write(started.stdout + started.stderr)
    log.flush()
    if started.returncode:
        raise RuntimeError("synthetic assistant runtime could not start")
    images = bridge.running_images(configs)
    # Wait for genuine parent startup evidence, not a fresh CLI's parsed disk config.
    expected = {
        s: __import__(
            "job_watcher.infrastructure.runtime_control", fromlist=["config_fingerprint"]
        ).config_fingerprint(LiveConfig.model_validate_json(json.dumps(c)))
        for s, c in configs.items()
    }
    if not bridge.verify(expected, images):
        raise RuntimeError("synthetic assistant runtime fingerprints unavailable")
    action = SettingAction(
        kind="propose_setting", key="time", setting="digest_schedule.time", value="10:30"
    )
    code = """import json,sys,os
from pathlib import Path
from datetime import UTC,datetime
from job_watcher.config import load_config,service_settings
from job_watcher.infrastructure.database import transaction
from job_watcher.telegram_bot.api import BotUpdate
from job_watcher.telegram_bot.control import persist_bot_update
from job_watcher.telegram_bot.assistant_repository import claim_assistant_task,save_assistant_plan
from job_watcher.contracts.assistant import AssistantPlan
v=json.load(sys.stdin); c=load_config(Path(os.environ['JOB_WATCHER_CONFIG']),os.environ); s=service_settings(c,'telegram_bot',os.environ); now=datetime.now(UTC)
with transaction(s.database) as db:
 for uid,text in [(999998,'/start'),(999999,'/do change the synthetic digest time')]:
  persist_bot_update(db,BotUpdate(update_id=uid,sender_id=123456,chat_id=123456,chat_type='private',text=text),c,now)
 claim=claim_assistant_task(db,c,now)
 plan=AssistantPlan.model_validate_json(json.dumps({'actions':[v['action']]}))
 save_assistant_plan(db,claim,plan.model_dump(mode='json'),{},now)
 print(claim.model_dump_json())
"""

    def owned(code, payload):
        result = subprocess.run(
            prefix + ["exec", "-T", "telegram-bot", "python", "-c", code],
            cwd=directory,
            env=environment,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode:
            log.write(result.stdout + result.stderr)
            log.flush()
            raise RuntimeError("synthetic assistant owner operation failed")
        return json.loads(result.stdout)

    claim = AssistantTaskClaim.model_validate_json(
        json.dumps(owned(code, {"action": action.model_dump(mode="json")}))
    )
    before = {p: p.read_bytes() for p in (directory / "config").rglob("*") if p.is_file()}
    manifest, diff = prepare_project_change(directory, claim, action, bridge)
    if "Candidate experience" in diff or not all(
        p.read_bytes() == content for p, content in before.items()
    ):
        raise RuntimeError("proposal preparation mutated or exposed private inputs")
    code = """import json,sys,os
from pathlib import Path
from datetime import UTC,datetime
from job_watcher.config import load_config,service_settings
from job_watcher.infrastructure.database import transaction
from job_watcher.telegram_bot.assistant_repository import AssistantTaskClaim,complete_assistant_task
from job_watcher.telegram_bot.assistant_proposals import register_proposal,request_project_deploy
v=json.load(sys.stdin); c=load_config(Path(os.environ['JOB_WATCHER_CONFIG']),os.environ); s=service_settings(c,'telegram_bot',os.environ); now=datetime.now(UTC)
claim=AssistantTaskClaim.model_validate_json(json.dumps(v['claim']))
with transaction(s.database) as db:
 outcome=register_proposal(db,c,{'claim':v['claim'],'key':'time','manifest':v['manifest'],'diff':v['diff']},now)
 complete_assistant_task(db,claim,outcome,{},now,c)
 row=db.execute('SELECT proposal_id,revision,manifest_sha256 FROM assistant_proposals WHERE task_id=%s',(claim.task_id,)).fetchone()
 request_project_deploy(db,c,*row,now)
print(json.dumps({'queued':True}))
"""
    owned(
        code,
        {
            "claim": claim.model_dump(mode="json"),
            "manifest": manifest.model_dump(mode="json"),
            "diff": diff,
        },
    )
    operation = bridge.command("assistant-deploy-claim")
    if not operation:
        raise RuntimeError("synthetic operation was not durable")
    outcome = deploy_project_change(directory, operation, bridge=bridge)
    if outcome["state"] != "applied":
        log.write(json.dumps(outcome))
        raise RuntimeError("synthetic exact-version deployment failed")
    bridge.command("assistant-deploy-result", {"operation": operation, "result": outcome})
    if bridge.running_images(configs) != images:
        raise RuntimeError("config-only deployment replaced an application image")
    log.write(
        "Synthetic assistant proposal, durable Deploy, bot recreation and loaded configuration verification passed.\n"
    )
    log.flush()


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    args = parser.parse_args()
    sys.path.insert(0, str(args.root))
    probe_log = args.root / "private/integration" / (args.project + "-assistant.log")
    descriptor = os.open(probe_log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as log:
        try:
            check_assistant_deployment(
                args.root, args.project, args.directory, args.env_file, None, log
            )
        except Exception:
            import traceback

            log.write(traceback.format_exc())
            print("Assistant deployment acceptance failed; inspect its private integration log.")
            return 1
    print("Synthetic assistant durable deployment and runtime verification passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
