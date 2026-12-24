"""Own and clean only a fresh, uniquely named integration Compose project.

Optional: --renderer adds the isolated renderer stage; --renderer-only runs just it.
"""

import os
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
APPS = ["telegram-reader", "web-reader", "matcher", "telegram-bot", "application-writer"]


def validate_project_name(name):
    if not re.fullmatch(r"jwtest-[0-9a-f]{12}", name):
        raise ValueError("refusing an unrelated Compose project")
    return name


def cleanup_project_networks(project, *, runner=subprocess.run):
    """Remove only empty networks carrying this owned test project's exact label."""
    validate_project_name(project)
    result = runner(
        [
            "docker",
            "network",
            "ls",
            "--filter",
            "label=com.docker.compose.project=" + project,
            "--format",
            "{{.ID}}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError("owned network listing failed")
    removed = 0
    for ident in result.stdout.split():
        if not re.fullmatch(r"[a-f0-9]{12,64}", ident):
            raise RuntimeError("unexpected owned network identifier")
        inspected = runner(
            ["docker", "network", "inspect", ident], capture_output=True, text=True, timeout=30
        )
        if inspected.returncode:
            continue
        value = json.loads(inspected.stdout)[0]
        if (value.get("Labels") or {}).get("com.docker.compose.project") != project or value.get(
            "Containers"
        ):
            continue
        deleted = runner(
            ["docker", "network", "rm", ident], capture_output=True, text=True, timeout=30
        )
        if deleted.returncode:
            raise RuntimeError("owned empty network removal failed")
        removed += 1
    return removed


def build_compiler_image(project, log, *, runner=subprocess.run):
    image = validate_project_name(project) + "-latex:local"
    result = runner(
        ["docker", "build", "-q", "-f", "docker/latex.Dockerfile", "-t", image, "."],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=900,
    )
    log.write(result.stdout + result.stderr)
    log.flush()
    if result.returncode:
        raise RuntimeError("compiler image build failed")
    return image


def synthetic_live_overlay(directory, generated):
    overlay_services = {}
    for service in ["telegram-reader", "matcher", "telegram-bot"]:
        private_config = Path(directory) / (service + ".json")
        private_config.write_text(json.dumps(generated[service.replace("-", "_")]))
        private_config.chmod(0o600)
        mounts = [f"{private_config}:/app/config/live.json:ro"]
        if service != "matcher":
            credential = Path(directory) / (service + "-credential.json")
            credential.write_text("{}")  # disabled roles must never load this
            credential.chmod(0o600)
            mounts.append(f"{credential}:/run/secrets/{service}.json:ro")
        if service == "telegram-reader":
            session = Path(directory) / "synthetic-session"
            session.mkdir(mode=0o700)
            mounts.append(f"{session}:/app/private/telegram-session")
        if service == "telegram-bot":
            reader_directory = Path(directory) / "synthetic-writer-reader"
            reader_directory.mkdir(mode=0o700, exist_ok=True)
            mounts.append(f"{reader_directory}:/run/writer-reader:ro")
        overlay_services[service] = {"volumes": mounts}
    return overlay_services


def renderer_stage(project, directory, env_path, log, log_dir):
    """Optional sandboxed-renderer stage; evidence carries no page bodies or secrets."""
    if __package__:
        from .check_rendering import run_stage
    else:
        from check_rendering import run_stage
    evidence = {}
    try:
        evidence = run_stage(project, directory, env_path, log)
    except Exception as error:
        evidence = getattr(error, "evidence", evidence)
        log.write(f"renderer stage failed: {error}\n")
        raise RuntimeError("renderer stage failed") from None
    finally:
        path = log_dir / f"{project}-renderer.json"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(evidence, stream, indent=1, sort_keys=True)
    return evidence


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    stage = parser.add_mutually_exclusive_group()
    stage.add_argument("--renderer", action="store_true", help="add the renderer stage")
    stage.add_argument("--renderer-only", action="store_true", help="run only that stage")
    options = parser.parse_args(argv)
    project = validate_project_name("jwtest-" + uuid4().hex[:12])
    try:
        probe = subprocess.run(["docker", "info"], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        print(
            "Docker daemon unavailable; verify docker info in this execution environment.",
            file=sys.stderr,
        )
        return 1
    if probe.returncode:
        print(
            "Docker daemon unavailable; verify docker info in this execution environment.",
            file=sys.stderr,
        )
        return 1
    log_dir = ROOT / "private" / "integration"
    log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    log_path = log_dir / f"{project}.log"
    descriptor = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with (
        tempfile.TemporaryDirectory(prefix=project + "-") as directory,
        os.fdopen(descriptor, "w") as log,
    ):
        env_path = Path(directory) / ".env"
        keys = (
            ["POSTGRES_PASSWORD", "RABBITMQ_PASSWORD"]
            + [
                f"{service.replace('-', '_').upper()}_{kind}_PASSWORD"
                for service in APPS
                for kind in ["RUNTIME", "MIGRATOR"]
            ]
            + [
                f"{service}_ASSISTANT_PASSWORD"
                for service in ["MATCHER", "TELEGRAM_BOT", "APPLICATION_WRITER"]
            ]
        )
        descriptor = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as environment:
            environment.write("".join(f"{key}={secrets.token_hex(24)}\n" for key in keys))
        prefix = [
            "docker",
            "compose",
            "--project-directory",
            str(ROOT),
            "--file",
            str(ROOT / "compose.yaml"),
            "--env-file",
            str(env_path),
            "-p",
            project,
        ]
        owned = False

        def compose(args, timeout=600):
            validate_project_name(project)
            result = subprocess.run(
                prefix + args, cwd=ROOT, capture_output=True, text=True, timeout=timeout
            )
            log.write(result.stdout + result.stderr)
            log.flush()
            if result.returncode:
                raise RuntimeError("Compose command failed; see private integration log")
            return result.stdout

        try:
            for kind in ["container", "volume", "network"]:
                command = [
                    "docker",
                    kind,
                    "ls",
                    "-q",
                    "--filter",
                    f"label=com.docker.compose.project={project}",
                ]
                if kind == "container":
                    command.insert(3, "-a")
                existing = subprocess.run(
                    command, capture_output=True, text=True, check=True, timeout=20
                )
                if existing.stdout.strip():
                    raise RuntimeError("generated project already has resources")
            owned = True
            print(f"Running isolated integration project {project}", flush=True)
            if options.renderer_only:
                renderer_stage(project, directory, env_path, log, log_dir)
                print("Isolated renderer containment and fail-closed checks passed.")
                return 0
            if __package__:
                from .build_privacy import verify_build_privacy
            else:
                from build_privacy import verify_build_privacy
            verify_build_privacy(ROOT, log)
            compiler_image = build_compiler_image(project, log)
            python = ROOT / ".venv/bin/python"
            compiler_tests = subprocess.run(
                [
                    str(python) if python.exists() else sys.executable,
                    "-W",
                    "error",
                    "-m",
                    "unittest",
                    "tests.integration.test_resume_compilation",
                    "-v",
                ],
                cwd=ROOT,
                env={
                    **os.environ,
                    "PYTHONPATH": str(ROOT / "src"),
                    "JOB_WATCHER_COMPILER_IMAGE": compiler_image,
                },
                capture_output=True,
                text=True,
                timeout=300,
            )
            log.write(compiler_tests.stdout + compiler_tests.stderr)
            log.flush()
            if compiler_tests.returncode or "skipped=" in compiler_tests.stderr:
                raise RuntimeError("host compiler acceptance failed")
            compose(["config", "--quiet"])
            compose(["up", "-d", "--wait", "postgres", "rabbitmq"])
            compose(["run", "--build", "--rm", "bootstrap"])
            compose(
                [
                    "--profile",
                    "test",
                    "run",
                    "--build",
                    "--rm",
                    "tests",
                    "python",
                    "-W",
                    "error",
                    "scripts/integration_tests.py",
                ]
            )
            # Build each application target and run all services independently.
            for service in APPS:
                compose(["build", service])
            compose(["up", "-d", "--wait", *APPS])
            if __package__:
                from .check_local_pipeline import check_pipeline, service_status
            else:
                from check_local_pipeline import check_pipeline, service_status
            before = check_pipeline(compose)
            categories = service_status(compose, "matcher")["categories"]
            if any(
                categories.get(category, 0) == 0 for category in ["strong", "potential", "rejected"]
            ):
                raise RuntimeError("acceptance categories were not all observed")
            compose(["stop", *APPS])
            compose(
                [
                    "run",
                    "--rm",
                    "--no-deps",
                    "telegram-reader",
                    "submit",
                    "fixtures/recovery_publication.json",
                ]
            )
            pending = json.loads(compose(["run", "--rm", "--no-deps", "telegram-reader", "status"]))
            if pending["pending_outbox"] != 1:
                raise RuntimeError("recovery precondition lacks unfinished accepted work")
            compose(["restart", "postgres", "rabbitmq", *APPS])
            compose(["up", "-d", "--wait", *APPS])
            after = check_pipeline(compose, submit=False, expected_messages=5)
            if not {row["delivery_id"] for row in before} < {row["delivery_id"] for row in after}:
                raise RuntimeError("restart did not preserve old deliveries and finish new work")
            # Replay fixtures after persistent infrastructure/process restarts.
            replayed = check_pipeline(compose, expected_messages=5)
            if {row["delivery_id"] for row in after} != {row["delivery_id"] for row in replayed}:
                raise RuntimeError("fixture replay duplicated notifications")
            compose(
                [
                    "--profile",
                    "test",
                    "run",
                    "--rm",
                    "tests",
                    "python",
                    "-W",
                    "error",
                    "-m",
                    "unittest",
                    "discover",
                    "-s",
                    "tests/unit",
                    "-v",
                ]
            )
            # Stop ordinary actors before the synthetic live recovery driver uses the queues.
            compose(["stop", *APPS])
            live_prefix = [
                "--profile",
                "test",
                "run",
                "--rm",
                "tests",
                "python",
                "-W",
                "error",
                "scripts/check_live_pipeline.py",
            ]
            compose(live_prefix)
            run_id = project.removeprefix("jwtest-")
            setup = json.loads(compose(live_prefix + ["--recovery-setup", run_id]))
            if setup["pending_source_events"] != 1:
                raise RuntimeError("live restart precondition lacks unfinished accepted work")
            compose(["restart", "postgres", "rabbitmq"])
            compose(["up", "-d", "--wait", "postgres", "rabbitmq"])
            recovered = json.loads(compose(live_prefix + ["--recovery-finish", run_id]))
            if (
                recovered["preserved_delivery_id"] != setup["delivery_id"]
                or recovered["confirmed_alerts"] != 2
            ):
                raise RuntimeError("live restart lost delivery identity or unfinished work")
            # Exercise the actual live overlay with synthetic private mounts and
            # both network-producing roles disabled. Never mount local secrets.
            generated = json.loads(
                compose(
                    [
                        "--profile",
                        "test",
                        "run",
                        "--rm",
                        "tests",
                        "python",
                        "-c",
                        "import json; from tests.live_helpers import live_config_data; "
                        "from job_watcher.config_live import LiveConfig; "
                        "from scripts.prepare_live_runtime import scoped_configurations; "
                        "print(json.dumps(scoped_configurations(LiveConfig.model_validate_json(json.dumps("
                        "live_config_data(owner_user_id=None,destination_chat_id=None,notification_bot_id=None))))))",
                    ]
                )
            )
            overlay_services = synthetic_live_overlay(directory, generated)
            live_overlay = Path(directory) / "live-test.json"
            # docker/compose.live.yaml pins the egress bridge name for the host firewall; a fixed
            # name would collide with a running live install, so use a per-run name.
            live_overlay.write_text(
                json.dumps(
                    {
                        "services": overlay_services,
                        "networks": {
                            "telegram-egress": {
                                "driver_opts": {
                                    "com.docker.network.bridge.name": "jwe" + run_id[:12]
                                }
                            }
                        },
                    }
                )
            )
            live_prefix_args = prefix + [
                "-f",
                str(ROOT / "docker" / "compose.live.yaml"),
                "-f",
                str(live_overlay),
            ]

            def live_compose(args):
                result = subprocess.run(
                    live_prefix_args + args,
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=120,
                    env={
                        **os.environ,
                        "JOB_WATCHER_UID": str(os.getuid()),
                        "JOB_WATCHER_GID": str(os.getgid()),
                    },
                )
                if args[:1] != ["config"]:
                    log.write(result.stdout + result.stderr)
                    log.flush()
                if result.returncode:
                    raise RuntimeError("synthetic live overlay failed")
                return result.stdout

            effective = json.loads(live_compose(["config", "--format", "json"]))
            if not effective["networks"]["internal"]["internal"]:
                raise RuntimeError("live overlay opened the infrastructure network")
            for service in ["telegram-reader", "matcher", "telegram-bot"]:
                definition = effective["services"][service]
                if ("telegram-egress" in definition["networks"]) != (service != "matcher"):
                    raise RuntimeError("live network access leaked to another service")
                targets = {mount["target"] for mount in definition["volumes"]}
                expected_secrets = (
                    set() if service == "matcher" else {f"/run/secrets/{service}.json"}
                )
                if {
                    target for target in targets if target.startswith("/run/secrets/")
                } != expected_secrets:
                    raise RuntimeError("live credential mount ownership differs")
            live_compose(["up", "-d", "--wait", "telegram-reader", "matcher", "telegram-bot"])
            for service in ["telegram-reader", "matcher", "telegram-bot"]:
                status = json.loads(
                    live_compose(
                        ["exec", "-T", service, "python", "-m", "job_watcher", service, "status"]
                    )
                )
                if status.get("mode") != "live":
                    raise RuntimeError("live overlay did not select the live runtime")
            assistant_check = subprocess.run(
                [
                    str(ROOT / ".venv/bin/python"),
                    str(ROOT / "scripts/check_assistant_deployment.py"),
                    "--root",
                    str(ROOT),
                    "--project",
                    project,
                    "--directory",
                    directory,
                    "--env-file",
                    str(env_path),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=600,
            )
            log.write(assistant_check.stdout + assistant_check.stderr)
            log.flush()
            if assistant_check.returncode:
                raise RuntimeError("synthetic assistant deployment acceptance failed")
            live_compose(["stop", "telegram-reader", "matcher", "telegram-bot"])
            if options.renderer:
                renderer_stage(project, directory, env_path, log, log_dir)
            print(
                "Real integration, local/live synthetic acceptance, privacy, and restart checks passed."
            )
            return 0
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            print(f"Integration acceptance failed; details: {log_path}", file=sys.stderr)
            return 1
        finally:
            if owned:
                try:
                    compose(["down", "--volumes", "--remove-orphans"], timeout=120)
                    cleanup_project_networks(project)
                    if options.renderer or options.renderer_only:
                        subprocess.run(
                            ["docker", "image", "rm", "jobmagnique-renderer-dev:" + project],
                            capture_output=True,
                            timeout=120,
                        )
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    print(
                        f"Cleanup failed for {project}; remove only this project manually.",
                        file=sys.stderr,
                    )


if __name__ == "__main__":
    raise SystemExit(main())
