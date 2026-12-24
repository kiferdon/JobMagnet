"""Typed deterministic live predicates with conservative three-valued results."""

import re

from job_watcher.contracts.live import MatchResultV2
from .eligibility import eligibility_truth


def normalized(value):
    return value.strip().casefold()


def language_compatible(required, candidates):
    match = re.fullmatch(r"(.*?)\s+([ABC][12]|fluent|native)", required, re.I)
    required_name = normalized(match[1] if match else required)
    levels = {"A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6}
    unknown = False
    for candidate in candidates:
        available = re.fullmatch(r"(.*?)\s+([ABC][12]|fluent|native)", candidate, re.I)
        if normalized(available[1] if available else candidate) != required_name:
            continue
        if not match:
            return True
        if available:
            required_level, candidate_level = match[2].upper(), available[2].upper()
            if required_level in levels and candidate_level in levels:
                if levels[candidate_level] >= levels[required_level]:
                    return True
            elif required_level == candidate_level or (
                required_level == "FLUENT" and candidate_level == "NATIVE"
            ):
                return True
            else:
                unknown = True
            continue
        unknown = True
    return None if unknown else False


def criterion_truth(facts, criterion):
    if criterion.field == "work_options":
        # Complete alternatives require semantic source evidence. Never flatten them.
        return None
    if criterion.field == "work_eligibility":
        return eligibility_truth(facts, criterion.operand)[0]
    value = getattr(facts, criterion.field)
    if value is None:
        return None
    expected = criterion.operand
    if criterion.field == "compensation":
        minimum = expected.minimum_in(value.currency)
        if minimum is None or (value.period, value.basis) != (expected.period, expected.basis):
            return None
        if value.minimum is not None and value.minimum >= minimum:
            return True
        if value.maximum is not None and value.maximum < minimum:
            return False
        return None
    if criterion.operator == "at_most":
        return value <= expected
    if criterion.operator == "one_of":
        return normalized(value) in {normalized(v) for v in expected}
    actual = {normalized(item) for item in value}
    wanted = {normalized(item) for item in expected}
    if criterion.operator == "all_of":
        return wanted <= actual
    if criterion.operator == "subset_of":
        if criterion.field == "working_languages":
            results = [language_compatible(item, expected) for item in value]
            if False in results:
                return False
            return None if None in results else True
        return actual <= wanted
    if criterion.operator in {"intersects", "contains_any"}:
        return bool(actual & wanted) or (criterion.field == "hiring_countries" and "*" in actual)
    raise ValueError("unsupported live criterion")


def evaluate_live(facts, profile):
    satisfied, violated, unknown = [], [], []
    unresolved_hard = False
    reject_unknown = False
    for kind, rules in (("required", profile.required), ("stop", profile.stop_factors)):
        for rule in rules:
            truth = criterion_truth(facts, rule)
            label = f"{kind}: {rule.field} {rule.operator}"
            if rule.field == "work_eligibility":
                _, reason = eligibility_truth(facts, rule.operand)
                if reason:
                    label += "; " + reason
            if truth is None:
                policy = rule.when_unknown or profile.unknown_policy
                allowed_absence = policy == "allow_absent" and facts.compensation is None
                unknown.append(
                    label + ("; salary absent, allowed by profile" if allowed_absence else "")
                )
                if not allowed_absence:
                    unresolved_hard = True
                    reject_unknown |= policy == "reject"
            elif truth == (kind == "required"):
                satisfied.append(label)
            else:
                violated.append(label)
    category = (
        "rejected" if violated or reject_unknown else ("potential" if unresolved_hard else "strong")
    )
    return MatchResultV2(
        profile_id=profile.id,
        profile_name=profile.name,
        profile_version=profile.version,
        category=category,
        satisfied=satisfied,
        violated=violated,
        unknown=unknown,
        preference_observations=[
            f"{r.field}: {criterion_truth(facts, r)}" for r in profile.preferences
        ],
    )
