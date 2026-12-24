"""Export shared private search settings into immutable matcher snapshots."""

from hashlib import sha256
import json
from pathlib import Path

from pydantic import Field

from .contracts.base import WireModel
from .contracts.live import LiveCriterion, LiveProfile
from .contracts.search_policy import WorkOptionsPolicy, CandidateSnapshot


class SharedSearchPolicy(WireModel):
    version: int = Field(gt=0)
    work_options: WorkOptionsPolicy
    required: list[LiveCriterion] = Field(default_factory=list)
    preferences: list[LiveCriterion] = Field(default_factory=list)
    stop_factors: list[LiveCriterion] = Field(default_factory=list)


def private_input(base: Path, name: str) -> Path:
    if not isinstance(name, str) or not name:
        raise ValueError("private input path is required")
    path = base / name
    if any(p.is_symlink() for p in [path, *path.parents]) or not path.is_file():
        raise ValueError("private input must be a regular file")
    if path.stat().st_mode & 0o077:
        raise ValueError("private input requires mode 0600")
    return path


def matcher_facts(confirmed):
    """Confirmed facts for matching, one per role or project.

    A template-only fact that shares its scope with an unrestricted fact is a
    template-specific addendum to it (for example Unreal frameworks used in a role
    that the gamedev CV names). Matching sees every template's view at once, so the
    addendum is folded into its base fact instead of repeating the role.
    """
    facts, bases = [], {}
    for fact in confirmed:
        if fact.templates is None and fact.scope_id and fact.scope_id not in bases:
            bases[fact.scope_id] = fact
    merged = {}
    for fact in confirmed:
        base = bases.get(fact.scope_id) if fact.templates is not None else None
        if base is not None:
            merged.setdefault(base.fact_id, []).append(fact)
    for fact in confirmed:
        if fact.templates is not None and bases.get(fact.scope_id) is not None:
            continue
        data = fact.model_dump(mode="json", exclude={"status", "templates"})
        for extra in merged.get(fact.fact_id, []):
            data["text"] += "\n" + extra.text
            data["sources"] += [s for s in extra.sources if s not in data["sources"]]
        data["sources"] = data["sources"][:20]
        facts.append(data)
    return facts


def resolve_search_profiles(data: dict, base: Path) -> dict:
    policy_file = data.pop("shared_policy_file", None)
    candidate_file = data.pop("candidate_facts_file", None)
    if policy_file is None and candidate_file is None:
        return data
    if data.get("role", "all") != "all" or not policy_file or not candidate_file:
        raise ValueError("shared search inputs require both files in the master")
    policy = SharedSearchPolicy.model_validate_json(private_input(base, policy_file).read_bytes())
    from .application_writer.experience import load_experience

    inventory = load_experience(private_input(base, candidate_file))
    facts = matcher_facts(inventory.confirmed_facts)
    snapshot = CandidateSnapshot.model_validate_json(
        json.dumps(
            dict(
                sha256=sha256(
                    json.dumps(facts, sort_keys=True, ensure_ascii=False).encode()
                ).hexdigest(),
                facts=facts,
            )
        )
    )
    profiles = []
    for raw in data["profiles"]:
        if any(k in raw for k in ("candidate", "policy_version")):
            raise ValueError("professional files cannot contain resolved shared snapshots")
        profile = dict(raw)
        seen = set()
        for group in ("required", "preferences", "stop_factors"):
            rules = profile.get(group, []) + [
                r.model_dump(mode="json") for r in getattr(policy, group)
            ]
            for rule in rules:
                if rule["field"] in seen or rule["field"] in {
                    "work_options",
                    "work_arrangement",
                    "hiring_countries",
                    "work_eligibility",
                    "work_authorization",
                }:
                    raise ValueError("duplicate or conflicting shared/professional criterion")
                seen.add(rule["field"])
            profile[group] = rules
        profile["required"].append(
            dict(
                field="work_options",
                operator="any_of",
                operand=policy.work_options.model_dump(mode="json"),
                weight="0",
            )
        )
        profile["declared_fields"] = sorted(
            set(profile.get("declared_fields", [])) | seen | {"work_options"}
        )
        profile.update(candidate=snapshot.model_dump(mode="json"), policy_version=policy.version)
        profiles.append(
            LiveProfile.model_validate_json(json.dumps(profile)).model_dump(mode="json")
        )
    data["profiles"] = profiles
    return data
