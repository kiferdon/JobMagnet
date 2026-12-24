"""Immutable private configuration bundles; preparing a proposal never activates it."""

from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from uuid import UUID, uuid5, NAMESPACE_URL

from job_watcher.config_live import load_live_config
from job_watcher.contracts.assistant import ProjectChangeManifest


class ProposalPending(RuntimeError):
    """Readonly source inspection is pending on the authorized reader."""


class ProposalPrerequisite(ValueError):
    """An explicit prerequisite remains unmet; no deployable bundle was created."""


def encoded(value):
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def digest(value):
    return sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def safe_path(root, logical):
    path = root / logical
    if (
        not isinstance(logical, str)
        or Path(logical).is_absolute()
        or ".." in Path(logical).parts
        or any(p.is_symlink() for p in [path, *path.parents])
        or not path.is_relative_to(root)
    ):
        raise ValueError("Invalid private configuration location")
    return path


def private_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


class ProjectChangeStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.directory = safe_path(self.root, "private/project-changes")
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)

    def _path(self, artifact_id):
        return safe_path(self.directory, str(UUID(str(artifact_id))) + ".json")

    def put(self, bundle):
        data = encoded(bundle)
        path = self._path(bundle["manifest"]["bundle_id"])
        # Publish one complete immutable file, including across process death.
        descriptor, name = tempfile.mkstemp(prefix=".bundle-", dir=self.directory)
        try:
            with os.fdopen(descriptor, "w") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(name, path)
            except FileExistsError:
                if path.read_text() != data:
                    raise ValueError("Proposal bundle is immutable") from None
        finally:
            Path(name).unlink(missing_ok=True)
        return UUID(bundle["manifest"]["bundle_id"])

    def open(self, owner_id, proposal_id, artifact_id):
        path = self._path(artifact_id)
        if path.stat().st_mode & 0o077:
            raise ValueError("Proposal bundle permissions are unsafe")
        bundle = json.loads(path.read_text())
        manifest = ProjectChangeManifest.model_validate_json(json.dumps(bundle["manifest"]))
        if manifest.owner_id != owner_id or manifest.proposal_id != UUID(str(proposal_id)):
            raise ValueError("Proposal owner or identity differs")
        for logical, checksum in manifest.target_hashes.items():
            safe_path(self.root, logical)
            if digest(bundle["after"][logical]) != checksum:
                raise ValueError("Proposal bundle integrity failed")
        for logical, value in bundle["before"].items():
            safe_path(self.root, logical)
            if ("absent" if value is None else digest(value)) != manifest.base_hashes[logical]:
                raise ValueError("Proposal baseline integrity failed")
        return bundle

    def metadata(self, owner_id, proposal_id, artifact_id):
        bundle = self.open(owner_id, proposal_id, artifact_id)
        return {"manifest": bundle["manifest"], "diff": bundle["diff"]}


def _inputs(root, master_path, data):
    paths = {master_path.relative_to(root).as_posix()}
    for field in ["shared_policy_file", "candidate_facts_file"]:
        if data.get(field):
            path = (master_path.parent / data[field]).resolve()
            if not path.is_relative_to(root):
                raise ValueError("Configuration dependencies must be inside the project")
            paths.add(path.relative_to(root).as_posix())
    if data.get("profile_directory"):
        for ident in data["active_profiles"]:
            path = (master_path.parent / data["profile_directory"] / (ident + ".json")).resolve()
            paths.add(path.relative_to(root).as_posix())
    result = {}
    for name in paths:
        path = safe_path(root, name)
        if path.stat().st_mode & 0o077:
            raise ValueError("Configuration inputs must be private")
        result[name] = path.read_text()
    return result


def _profile_change(root, master_path, data, action, after, versions):
    selected = data.get("active_profiles")
    if selected is not None:
        profiles = [
            json.loads(
                after[
                    (master_path.parent / data["profile_directory"] / (i + ".json"))
                    .relative_to(root)
                    .as_posix()
                ]
            )
            for i in selected
        ]
    else:
        profiles = data["profiles"]
    existing = next((p for p in profiles if p["id"] == action.profile_id), None)
    if (action.operation == "create") == (existing is not None):
        raise ValueError("Profile already exists" if existing else "Profile does not exist")
    raw = action.model_dump(mode="json", exclude={"key", "kind", "operation", "profile_id"})
    raw.update(
        id=action.profile_id,
        version=max(
            existing["version"] if existing else 0,
            versions.get("profiles", {}).get(action.profile_id, 0),
        )
        + 1,
        reviewed=True,
        enabled=True,
    )
    raw["declared_fields"] = sorted(
        {r["field"] for group in ["required", "preferences", "stop_factors"] for r in raw[group]}
    )
    if selected is not None:
        name = (
            (master_path.parent / data["profile_directory"] / (action.profile_id + ".json"))
            .relative_to(root)
            .as_posix()
        )
        safe_path(root, name)
        if action.operation == "create" and (root / name).exists():
            raise ValueError("Profile file already exists")
        after[name] = encoded(raw)
        if existing is None:
            data["active_profiles"].append(action.profile_id)
    else:
        data["profiles"] = [p for p in profiles if p["id"] != action.profile_id] + [raw]


def _source_change(data, action, bridge, claim):
    existing = next(
        (s for s in data["sources"] if s["address"].casefold() == action.address.casefold()), None
    )
    reviewed = existing and existing.get("collection_reviewed")
    if action.enabled and not reviewed:
        if action.review_confirmation_id is None:
            raise ProposalPrerequisite(
                "Explicit source collection and AI-processing review is required before source activation."
            )
        proof = bridge.invoke(
            "telegram_bot",
            "source_review_proof",
            {"claim": claim.model_dump(mode="json"), "action": action.model_dump(mode="json")},
        )
        if not proof.get("confirmed"):
            raise ProposalPrerequisite(
                "Source review confirmation is missing or belongs to another request."
            )
    if action.enabled:
        if not data.get("reader_enabled"):
            raise ProposalPrerequisite(
                "The Telegram reader is disabled. Review reader activation and its allowlist before enabling this source."
            )
        evidence = bridge.invoke("telegram_reader", "inspect_source", {"address": action.address})
        if evidence.get("pending"):
            raise ProposalPending("source_inspection_pending")
        if (
            evidence.get("address", "").casefold() != action.address.casefold()
            or not evidence.get("accessible")
            or not evidence.get("peer_id")
        ):
            raise ProposalPrerequisite(
                "The Telegram source is inaccessible or protected. No channel was joined or history read."
            )
        if existing and existing.get("peer_id") not in {None, evidence["peer_id"]}:
            raise ProposalPrerequisite("The source identity changed. Review it before activation.")
        if existing is None:
            existing = dict(
                id="telegram-" + action.address[1:].casefold(),
                type="telegram",
                address=action.address,
                enabled=True,
            )
            if any(s["id"] == existing["id"] for s in data["sources"]):
                raise ProposalPrerequisite("Source ID conflicts with an existing source.")
            data["sources"].append(existing)
        existing.update(peer_id=evidence["peer_id"], collection_reviewed=True)
    if existing is None:
        raise ProposalPrerequisite("The requested source is not configured.")
    existing["enabled"] = action.enabled


def prepare_project_change(root, claim, action, bridge):
    from scripts.prepare_live_runtime import scoped_configurations

    root = Path(root).resolve()
    store = ProjectChangeStore(root)
    ident = uuid5(NAMESPACE_URL, f"project-change:{claim.owner_id}:{claim.task_id}:{action.key}")
    bundle_id = uuid5(ident, "bundle-v1")
    if store._path(bundle_id).exists():
        previous = store.open(claim.owner_id, ident, bundle_id)
        if previous["manifest"]["action"] != action.model_dump(mode="json"):
            raise ValueError("Proposal action differs from saved bundle")
        return ProjectChangeManifest.model_validate_json(
            json.dumps(previous["manifest"])
        ), previous["diff"]
    master_path = safe_path(root, "config/live.local.json")
    data = json.loads(master_path.read_text())
    before = _inputs(root, master_path, data)
    after = dict(before)
    if action.kind == "propose_profile":
        versions = bridge.invoke(
            "matcher", "configuration_versions", {"profile_ids": [action.profile_id]}
        )
        _profile_change(root, master_path, data, action, after, versions)
    elif action.kind == "propose_search_policy":
        if not data.get("shared_policy_file"):
            raise ProposalPrerequisite(
                "A shared search-policy file must be configured before changing shared restrictions."
            )
        name = (
            (master_path.parent / data["shared_policy_file"])
            .resolve()
            .resolve()
            .relative_to(root)
            .as_posix()
        )
        previous_policy = json.loads(after[name])
        ids = data.get("active_profiles") or [p["id"] for p in data["profiles"]]
        versions = bridge.invoke("matcher", "configuration_versions", {"profile_ids": ids})
        after[name] = encoded(
            dict(
                version=max(previous_policy["version"], versions.get("policy_version", 0)) + 1,
                **action.model_dump(mode="json", exclude={"kind", "key"}),
            )
        )
        if data.get("profile_directory"):
            for profile_id in data["active_profiles"]:
                profile_name = (
                    (master_path.parent / data["profile_directory"] / (profile_id + ".json"))
                    .relative_to(root)
                    .as_posix()
                )
                profile = json.loads(after[profile_name])
                profile["version"] = (
                    max(profile["version"], versions.get("profiles", {}).get(profile["id"], 0)) + 1
                )
                after[profile_name] = encoded(profile)
        else:
            for profile in data["profiles"]:
                profile["version"] = (
                    max(profile["version"], versions.get("profiles", {}).get(profile["id"], 0)) + 1
                )
    elif action.kind == "propose_source":
        _source_change(data, action, bridge, claim)
    elif action.kind == "propose_setting":
        parts = action.setting.split(".")
        target = data
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = action.value
        if parts[0] == "digest_schedule":
            versions = bridge.invoke("telegram_bot", "configuration_versions")
            target["version"] = max(target.get("version", 1), versions.get("digest_version", 0)) + 1
    else:
        raise ValueError("Only structured configuration changes can be deployed")
    after["config/live.local.json"] = encoded(data)
    try:
        with tempfile.TemporaryDirectory(prefix=".validate-", dir=store.directory) as name:
            staging = Path(name)
            for logical, content in after.items():
                private_write(safe_path(staging, logical), content)
            scoped = scoped_configurations(load_live_config(staging / "config/live.local.json"))
    except ValueError:
        raise ValueError(
            "The proposed configuration failed complete configuration validation"
        ) from None
    affected = []
    for role, config in scoped.items():
        logical = "private/live/" + role.replace("_", "-") + ".json"
        path = safe_path(root, logical)
        old = path.read_text() if path.exists() else None
        new = encoded(config)
        before[logical] = old
        after[logical] = new
        if old is None or json.loads(old) != config:
            affected.append(role)
    # An immutable baseline covers unchanged private dependencies as well as edited files.
    for name in after:
        before.setdefault(name, None)
    if not affected:
        raise ValueError("This configuration is already loaded on disk; no activation is needed")
    images = bridge.running_images(affected)
    if set(images) != set(affected) or any(
        not value.startswith("sha256:") or len(value) != 71 for value in images.values()
    ):
        raise ProposalPrerequisite(
            "Running service image identities could not be verified; no Deploy button is available."
        )
    summary = (
        "Create or update search profile " + action.profile_id
        if action.kind == "propose_profile"
        else "Change source " + action.address
        if action.kind == "propose_source"
        else "Change shared search policy"
        if action.kind == "propose_search_policy"
        else "Change " + action.setting
    )
    manifest = ProjectChangeManifest(
        proposal_id=ident,
        task_id=claim.task_id,
        owner_id=claim.owner_id,
        revision=1,
        action=action,
        bundle_id=bundle_id,
        base_hashes={
            name: "absent" if value is None else digest(value) for name, value in before.items()
        },
        target_hashes={name: digest(value) for name, value in after.items()},
        affected_services=affected,
        running_images=images,
        checks=[
            "complete private master validation",
            "all scoped configurations validated",
            "pinned running application images",
            "no live activation during preparation",
        ],
        summary=summary,
    )
    # Display only the requested typed operands; never expanded candidate facts or credentials.
    diff = render_project_change(
        manifest, editable_view(root, before, action), editable_view(root, after, action)
    )
    store.put(
        {
            "manifest": manifest.model_dump(mode="json"),
            "before": before,
            "after": after,
            "diff": diff,
        }
    )
    return manifest, diff


def render_project_change(manifest, before_values=None, after_values=None):
    return (
        manifest.summary
        + "\nProposal: "
        + str(manifest.proposal_id)
        + f" / revision {manifest.revision}"
        + "\nBefore (explicit settings):\n"
        + encoded(before_values)
        + "\nAfter:\n"
        + encoded(
            after_values
            if after_values is not None
            else manifest.action.model_dump(mode="json", exclude={"key", "kind"})
        )
        + "\nAffected services: "
        + ", ".join(manifest.affected_services)
        + "\nChecks: "
        + "; ".join(manifest.checks)
        + "\nDeploy applies this exact version. Candidate facts and credentials are excluded from this preview."
    )


def editable_view(root, files, action):
    """Only owner-editable fields enter previews; expanded facts and secrets never do."""
    master = json.loads(files["config/live.local.json"])
    if action.kind == "propose_setting":
        value = master
        for part in action.setting.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        return {action.setting: value}
    if action.kind == "propose_search_policy":
        name = (
            (root / "config" / master["shared_policy_file"]).resolve().relative_to(root).as_posix()
        )
        policy = json.loads(files[name])
        return {
            k: policy[k]
            for k in ["version", "work_options", "required", "preferences", "stop_factors"]
            if k in policy
        }
    if action.kind == "propose_source":
        source = next(
            (v for v in master["sources"] if v["address"].casefold() == action.address.casefold()),
            None,
        )
        return (
            {k: source[k] for k in ["address", "enabled", "collection_reviewed"] if k in source}
            if source
            else None
        )
    profile = next((v for v in master.get("profiles", []) if v["id"] == action.profile_id), None)
    if profile is None:
        for name, content in files.items():
            if content is not None and Path(name).name == action.profile_id + ".json":
                value = json.loads(content)
                if value.get("id") == action.profile_id:
                    profile = value
                    break
    if profile is None:
        return None
    return {
        k: profile[k]
        for k in [
            "id",
            "name",
            "version",
            "enabled",
            "reviewed",
            "professional_focus",
            "required",
            "preferences",
            "stop_factors",
            "unknown_policy",
            "cv_references",
            "informational_fields",
        ]
        if k in profile
    }
