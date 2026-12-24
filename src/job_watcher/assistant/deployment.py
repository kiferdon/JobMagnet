"""Recoverable configuration activation, independent of the Telegram bot process."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import time
from uuid import UUID

from job_watcher.contracts.assistant import ProjectChangeManifest
from .context import ProjectBridge
from .proposals import ProjectChangeStore, safe_path, encoded, digest


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError("Unsafe activation target")
    descriptor, name = tempfile.mkstemp(prefix=".activate-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory_fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def deployment_lock(root):
    from job_watcher.dashboard.provider import operation_lock

    with operation_lock(root):
        yield


def _current(root, logical):
    path = safe_path(root, logical)
    return digest(path.read_bytes()) if path.exists() else "absent"


def _expected(configurations):
    from job_watcher.config_live import LiveConfig

    return {
        name.split("/")[-1][:-5].replace("-", "_"): digest(
            encoded(LiveConfig.model_validate_json(content).model_dump(mode="json"))
        )
        for name, content in configurations.items()
        if name.startswith("private/live/")
    }


def deploy_project_change(
    root, operation, *, store=None, bridge=None, checkpoint=lambda _: None, drain_timeout=300
):
    root = Path(root).resolve()
    bridge = bridge or ProjectBridge(root)
    store = store or ProjectChangeStore(root)
    ident = str(UUID(operation["operation_id"]))
    directory = safe_path(root, "private/project-operations/" + ident)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    journal_path = directory / "journal.json"
    with deployment_lock(root):
        journal = (
            json.loads(journal_path.read_text())
            if journal_path.exists()
            else {"operation": operation, "phase": "new"}
        )
        if journal["operation"]["manifest_sha256"] != operation["manifest_sha256"]:
            raise ValueError("Deployment operation identity differs")
        if journal.get("result"):
            return journal["result"]
        manifest = ProjectChangeManifest.model_validate_json(json.dumps(operation["manifest"]))
        if (
            digest(encoded(manifest.model_dump(mode="json"))) != operation["manifest_sha256"]
            or str(manifest.proposal_id) != operation["proposal_id"]
            or manifest.owner_id != operation["owner_id"]
            or manifest.revision != operation["revision"]
        ):
            raise ValueError("Deployment manifest differs from accepted version")
        bundle = store.open(manifest.owner_id, manifest.proposal_id, manifest.bundle_id)
        if bundle["manifest"] != manifest.model_dump(mode="json"):
            raise ValueError("Deployment bundle differs from accepted version")

        def save(phase, result=None):
            journal["phase"] = phase
            if result is not None:
                journal["result"] = result
            atomic_write(journal_path, encoded(journal))

        def finish(state, text):
            result = {"state": state, "text": text, "operation_id": ident}
            save(state, result)
            return result

        initial = journal["phase"] == "new"
        for logical, checksum in manifest.base_hashes.items():
            allowed = (
                {checksum} if initial else {checksum, manifest.target_hashes.get(logical, checksum)}
            )
            if _current(root, logical) not in allowed:
                return finish(
                    "stale" if initial else "recovery_needed",
                    "Deployment baseline changed. No newer configuration was overwritten. Review a fresh proposal or inspect the saved deployment journal.",
                )
        if (
            not initial
            and bridge.running_images(manifest.affected_services) != manifest.running_images
        ):
            return finish(
                "recovery_needed",
                "Running application images changed during the interrupted deployment. No newer image was replaced; inspect the operation journal.",
            )
        if initial:
            # Reconfirm image identities before mutating any configuration.
            if bridge.running_images(manifest.affected_services) != manifest.running_images:
                return finish(
                    "stale",
                    "Running service images changed after this proposal. Request a fresh proposal.",
                )
            save("accepted")
        checkpoint("accepted")
        try:
            if journal.get("direction") == "rollback":
                raise RuntimeError("resume_compensation")
            if journal["phase"] not in {"verified"}:
                for service in manifest.affected_services:
                    bridge.invoke(service, "set_drain", {"operation_id": ident, "enabled": True})
                    journal.setdefault("drained_services", [])
                    if service not in journal["drained_services"]:
                        journal["drained_services"].append(service)
                    save(journal["phase"])
                save(
                    "draining" if journal["phase"] in {"accepted", "draining"} else journal["phase"]
                )
                deadline = time.monotonic() + drain_timeout
                while any(
                    bridge.invoke(service, "drain_status").get("active", 1)
                    for service in manifest.affected_services
                ):
                    if time.monotonic() >= deadline:
                        raise RuntimeError("configuration_drain_timeout")
                    time.sleep(0.25)
                save("writing")
                for logical, content in bundle["after"].items():
                    # Recheck each target just before replacing it, including after recovery.
                    if _current(root, logical) not in {
                        manifest.base_hashes[logical],
                        manifest.target_hashes[logical],
                    }:
                        raise ValueError("Configuration changed during activation")
                    if _current(root, logical) != manifest.target_hashes[logical]:
                        atomic_write(safe_path(root, logical), content)
                    checkpoint("file_written")
                save("files_written")
                checkpoint("files_written")
                expected = {
                    k: v
                    for k, v in _expected(bundle["after"]).items()
                    if k in manifest.affected_services
                }
                # A crash after recreation is resolved by inspecting loaded fingerprints first.
                if not bridge.verify(expected, manifest.running_images):
                    save("recreating")
                    bridge.recreate(manifest.affected_services, manifest.running_images, directory)
                    checkpoint("recreated")
                    if not bridge.verify(expected, manifest.running_images):
                        raise RuntimeError("loaded_configuration_not_verified")
                save("verified")
                checkpoint("verified")
            expected = {
                k: v
                for k, v in _expected(bundle["after"]).items()
                if k in manifest.affected_services
            }
            if not bridge.verify(expected, manifest.running_images):
                return finish(
                    "recovery_needed",
                    "The saved runtime verification is no longer current. Services remain drained; inspect loaded configuration, images and health before recovery.",
                )
            if any(
                _current(root, logical) != checksum
                for logical, checksum in manifest.target_hashes.items()
            ):
                raise ValueError("Configuration changed after verification")
            for service in manifest.affected_services:
                bridge.invoke(service, "set_drain", {"operation_id": ident, "enabled": False})
            return finish(
                "applied",
                "Configuration deployed. The running services loaded the exact reviewed version; application images were preserved.",
            )
        except (RuntimeError, OSError, ValueError):
            if journal["phase"] == "verified":
                return finish(
                    "recovery_needed",
                    "The reviewed configuration was activated and verified. Some services may still be paused after an uncertain resume acknowledgement; the target configuration was retained. Inspect the saved operation before resuming remaining services.",
                )
            if journal["phase"] in {"accepted", "draining"}:
                try:
                    for service in journal.get("drained_services", []):
                        bridge.invoke(
                            service, "set_drain", {"operation_id": ident, "enabled": False}
                        )
                    return finish(
                        "failed",
                        "Configuration was not changed because affected work could not drain. Existing jobs and services were preserved; request a fresh proposal after they settle.",
                    )
                except (RuntimeError, OSError, ValueError):
                    return finish(
                        "recovery_needed",
                        "No configuration was changed, but releasing the service drain needs inspection. The operation journal is preserved.",
                    )
            journal["direction"] = "rollback"
            save("restoring")
            # Compensation only writes files still equal to this operation's base or target.
            for logical, old in bundle["before"].items():
                if _current(root, logical) not in {
                    manifest.base_hashes[logical],
                    manifest.target_hashes.get(logical, manifest.base_hashes[logical]),
                }:
                    return finish(
                        "recovery_needed",
                        "Activation failed and a newer configuration prevents automatic restoration. Services remain drained; inspect the operation journal.",
                    )
            try:
                for logical, old in bundle["before"].items():
                    path = safe_path(root, logical)
                    if old is None:
                        path.unlink(missing_ok=True)
                    else:
                        atomic_write(path, old)
                old_configs = {k: v for k, v in bundle["before"].items() if v is not None}
                previous = {
                    k: v
                    for k, v in _expected(old_configs).items()
                    if k in manifest.affected_services
                }
                if set(previous) != set(manifest.affected_services):
                    raise RuntimeError("no_previous_runtime")
                if not bridge.verify(previous, manifest.running_images):
                    bridge.recreate(manifest.affected_services, manifest.running_images, directory)
                if not bridge.verify(previous, manifest.running_images):
                    raise RuntimeError("restoration_not_verified")
                for service in manifest.affected_services:
                    bridge.invoke(service, "set_drain", {"operation_id": ident, "enabled": False})
                return finish(
                    "failed",
                    "Configuration activation failed. The previous configuration was restored and verified. Request a fresh proposal before retrying.",
                )
            except (RuntimeError, OSError, ValueError):
                return finish(
                    "recovery_needed",
                    "Configuration activation failed. Previous files were restored where safe, but running service recovery needs inspection. The operation journal and previous configurations are preserved.",
                )


def recover_project_deploy(root, operation, **kwargs):
    return deploy_project_change(root, operation, **kwargs)


def pending_host_operations(root):
    directory = safe_path(Path(root).resolve(), "private/project-operations")
    if not directory.exists():
        return []
    result = []
    for path in directory.glob("*/journal.json"):
        if path.is_symlink() or path.parent.is_symlink() or path.stat().st_mode & 0o077:
            continue
        value = json.loads(path.read_text())
        if not value.get("reported"):
            result.append(value)
    return result


def mark_reported(root, operation):
    path = safe_path(
        Path(root).resolve(),
        "private/project-operations/" + str(UUID(operation["operation_id"])) + "/journal.json",
    )
    journal = json.loads(path.read_text())
    journal["reported"] = True
    atomic_write(path, encoded(journal))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Inspect or recover one exact saved configuration operation."
    )
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--operation", type=UUID, required=True)
    parser.add_argument("--recover", action="store_true")
    args = parser.parse_args(argv)
    path = safe_path(
        args.root.resolve(), "private/project-operations/" + str(args.operation) + "/journal.json"
    )
    journal = json.loads(path.read_text())
    if args.recover:
        print(json.dumps(recover_project_deploy(args.root, journal["operation"])))
    else:
        print(
            json.dumps(
                {
                    "operation_id": str(args.operation),
                    "phase": journal["phase"],
                    "result": journal.get("result"),
                }
            )
        )


if __name__ == "__main__":
    main()
