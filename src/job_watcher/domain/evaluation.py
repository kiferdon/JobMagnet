"""Pure deterministic predicates; unknown facts never silently become matches."""

from collections.abc import Sequence

from job_watcher.contracts.matching import Criterion, MatchResult, Profile
from job_watcher.contracts.publications import Facts


def _normalize(value: str) -> str:
    return value.strip().casefold()


def criterion_truth(facts: Facts, criterion: Criterion) -> bool | None:
    value = getattr(facts, criterion.field)
    if value is None:
        return None
    if criterion.field == "skills":
        return {_normalize(item) for item in criterion.operand}.issubset(
            {_normalize(item) for item in value}
        )
    if criterion.field == "work_arrangement":
        return value == criterion.operand
    if criterion.field == "hiring_countries":
        return bool(
            {_normalize(item) for item in value} & {_normalize(item) for item in criterion.operand}
        )
    minimum = criterion.operand
    if (value.currency, value.period, value.basis) != (
        minimum.currency,
        minimum.period,
        minimum.basis,
    ):
        return None
    return value.amount >= minimum.amount


def _description(kind: str, criterion: Criterion) -> str:
    operand = criterion.operand
    if hasattr(operand, "model_dump_json"):
        operand = operand.model_dump_json()
    return f"{kind}: {criterion.field} {criterion.operator} {operand}"


def evaluate(facts: Facts, profile: Profile) -> MatchResult:
    satisfied, violated, unknown = [], [], []
    for kind, criteria in [("required", profile.required), ("stop", profile.stop_factors)]:
        for criterion in criteria:
            truth = criterion_truth(facts, criterion)
            description = _description(kind, criterion)
            if truth is None:
                unknown.append(description)
            elif truth == (kind == "required"):
                satisfied.append(description)
            else:
                violated.append(description)
    if violated or (unknown and profile.unknown_policy == "reject"):
        category = "rejected"
    elif unknown:
        category = "potential"
    else:
        category = "strong"
    preferences = [
        f"{_description('preference', criterion)}: {criterion_truth(facts, criterion)}"
        for criterion in profile.preferences
    ]
    return MatchResult(
        profile_id=profile.id,
        profile_name=profile.name,
        profile_version=profile.version,
        category=category,
        satisfied=satisfied,
        violated=violated,
        unknown=unknown,
        preference_observations=preferences,
    )


def evaluate_profiles(facts: Facts, profiles: Sequence[Profile]) -> list[MatchResult]:
    return [evaluate(facts, profile) for profile in profiles if profile.enabled]
