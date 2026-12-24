"""Revision ordering shared by independent reader repositories."""

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class RevisionDecision:
    created: bool
    advance_head: bool


@dataclass(frozen=True)
class SubmissionResult:
    publication_id: str
    current_revision: int
    created: bool
    emitted_event_id: UUID | None


def decide_revision(existing_hash, incoming_hash, revision, current_revision):
    if existing_hash is not None:
        if existing_hash != incoming_hash:
            raise ValueError("conflicting publication revision")
        return RevisionDecision(False, False)
    return RevisionDecision(True, current_revision is None or revision > current_revision)
