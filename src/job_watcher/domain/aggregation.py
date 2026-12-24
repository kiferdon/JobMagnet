"""Aggregate agreeing observations and expose conflicting known fields."""

from collections.abc import Sequence
from dataclasses import dataclass

from job_watcher.contracts.publications import Facts, PublicationInput


@dataclass(frozen=True)
class AggregatedFacts:
    facts: Facts
    provenance: dict[str, list[str]]
    conflicts: list[str]


def _normalized(field, value):
    if field in {"skills", "hiring_countries"}:
        return sorted({item.strip().casefold() for item in value})
    if isinstance(value, str):
        return value.strip()
    return value


def _equivalent(first, second):
    if isinstance(first, str) and isinstance(second, str):
        return first.casefold() == second.casefold()
    return first == second


def aggregate_facts(current: Sequence[PublicationInput]) -> AggregatedFacts:
    ordered = sorted(current, key=lambda pub: (pub.source_id, pub.external_id))
    values, provenance, conflicts = {}, {}, []
    for field in Facts.model_fields:
        known = [
            (f"{pub.source_id}/{pub.external_id}", _normalized(field, getattr(pub.facts, field)))
            for pub in ordered
            if getattr(pub.facts, field) is not None
        ]
        provenance[field] = sorted({source for source, _ in known})
        if not known:
            values[field] = None
        elif all(_equivalent(known[0][1], value) for _, value in known):
            values[field] = known[0][1]
        else:
            values[field] = None
            conflicts.append(field)
    return AggregatedFacts(Facts.model_validate(values), provenance, sorted(conflicts))
