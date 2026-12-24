"""Bounded, dry-run-first replay of current matcher-owned source retrieval.

Only exact matcher-owned source references are eligible: ``description_requests``
rows bound to the current observation head. Custom/owner retrieval is bot-owned,
never stored here, and is rejected by shape before any query; this module never
reads another service's tables. ``apply_retrieval_replay`` rechecks every entry
under the same slot lock as ``request_description`` and enqueues through it with
``force=True`` and ``notify=False``: a new request ID, a new generation for
discovery scopes, the normal durable outbox and no urgent alert. Cursors,
history, digests and custom requests are never touched. Custom replay is deferred.
"""

from datetime import datetime
import json
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from job_watcher.contracts.content import PublicationReference
from job_watcher.domain.job_links import canonical_job_link, telegram_post_reference

KIND = "matcher_source_retrieval_replay"
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
SOURCE_ROUTE = "vacancy.description.requested"
# Successful links-only observations that a newer extractor may improve.
DISCOVERY_CLASSES = frozenset({"discovery_empty", "discovery_partial"})
# Policy refusals that replay cannot change.
NON_REPLAYABLE = frozenset({"blocked_address", "invalid_url", "telegram_reference_required"})
# Access refusals: web_reader maps HTTP 401 to login_required, 403/999 to
# access_denied, and challenge/CAPTCHA pages to challenge_required. Replaying only
# re-contacts a refusing site (no login automation or bypass), so plan skips them
# and apply rejects the manifest. rate_limited (429) stays selectable.
ACCESS_BLOCKED = frozenset(
    {
        "access_denied",
        "login_required",
        "challenge_required",
        "captcha_required",
        "forbidden",
        "blocked",
    }
)
BLOCKED_HTTP = frozenset({401, 403, 999})
_CODE = r"^[a-z][a-z0-9_]{0,99}$"
_VERSION = r"^[a-zA-Z0-9_.:-]+$"
_CUSTOM = re.compile(r"(?i)^\s*(custom|owner)\b")
_CLASS_SQL = """CASE WHEN d.state='failed' THEN d.result->>'error_code'
  WHEN d.state='discovery' AND d.result->'discovery'->>'complete'='false' THEN 'discovery_partial'
  WHEN d.state='discovery' AND jsonb_array_length(d.result->'discovery'->'links')=0
  THEN 'discovery_empty' END"""


def access_blocked(code, http_status=None):
    """Access/blocked-class failure that replay must never re-request."""
    if http_status in BLOCKED_HTTP:
        return True
    if not isinstance(code, str):
        return False
    return (
        code in ACCESS_BLOCKED
        or code.startswith(("access_", "login_", "challenge_", "captcha_"))
        or code.endswith(("_denied", "_blocked"))
    )


def _not_custom(value):
    if _CUSTOM.match(value):
        raise ValueError("custom/owner references cannot be replayed here")
    return value


class _Model(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class ReplayEntry(_Model):
    """One exact current source reference, target, failure class and old version."""

    request_id: UUID
    source_id: str = Field(min_length=1, max_length=200)
    external_id: str = Field(min_length=1, max_length=500)
    source_revision: int = Field(ge=1)
    source_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    target_url: str = Field(max_length=2048)
    failure_class: str = Field(pattern=_CODE)
    old_extraction_version: str | None = Field(max_length=100, pattern=_VERSION)
    retrieval_generation: int = Field(ge=0)
    route: Literal["vacancy.description.requested"] = SOURCE_ROUTE

    _custom = field_validator("source_id", "external_id")(_not_custom)

    @field_validator("target_url")
    @classmethod
    def source_target(cls, value):
        if canonical_job_link(value) != value or telegram_post_reference(value):
            raise ValueError("replay targets are canonical public web retrieval slots")
        return value

    def reference(self):
        return PublicationReference(
            source_id=self.source_id,
            external_id=self.external_id,
            source_revision=self.source_revision,
            content_hash=self.source_hash,
        )

    def wire(self):
        return dict(
            request_id=str(self.request_id),
            source_id=self.source_id,
            external_id=self.external_id,
            source_revision=self.source_revision,
            source_hash=self.source_hash,
            target_url=self.target_url,
            failure_class=self.failure_class,
            old_extraction_version=self.old_extraction_version,
            retrieval_generation=self.retrieval_generation,
        )


class ReplayManifest(_Model):
    kind: Literal["matcher_source_retrieval_replay"]
    version: Literal[1]
    desired_extraction_version: str = Field(min_length=1, max_length=100, pattern=_VERSION)
    failure_classes: list[str] = Field(min_length=1, max_length=20)
    source_ids: list[str] | None = Field(default=None, max_length=50)
    entries: list[ReplayEntry] | None = Field(default=None, max_length=MAX_LIMIT)
    # Informational dry-run output; ignored by apply.
    mode: Literal["dry_run"] | None = None
    generated_at: datetime | None = None
    limit: int | None = None
    truncated: bool | None = None
    skipped: list[dict] | None = Field(default=None, max_length=2 * MAX_LIMIT)

    @field_validator("failure_classes")
    @classmethod
    def replayable_classes(cls, values):
        if any(not re.fullmatch(_CODE, v) or v in NON_REPLAYABLE for v in values):
            raise ValueError("failure class is unknown or not replayable")
        return values

    @field_validator("source_ids")
    @classmethod
    def source_references(cls, values):
        for value in values or []:
            if not 1 <= len(value) <= 200:
                raise ValueError("invalid source id")
            _not_custom(value)
        return values

    @model_validator(mode="after")
    def consistent_entries(self):
        if self.entries and any(e.failure_class not in self.failure_classes for e in self.entries):
            raise ValueError("entry failure class is outside the reviewed selection")
        return self


def _manifest(value):
    if isinstance(value, ReplayManifest):
        return value
    if not isinstance(value, dict):
        raise ValueError("replay manifest must be an object")
    return ReplayManifest.model_validate_json(json.dumps(value))


def _limit(limit):
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"replay limit must be 1..{MAX_LIMIT}")
    return limit


def _check(conn, entry, *, lock=False):
    """Why this entry is not replayable now (None if eligible), plus its vacancy."""
    from .content_repository import current_reference

    row = conn.execute(
        "SELECT d.request_id,d.vacancy_id,d.state,d.source_hash,d.payload->>'extraction_version',"
        "d.retrieval_generation," + _CLASS_SQL + ",d.result->>'error_code',"
        "d.result->'http_status' FROM description_requests d "
        "WHERE d.source_id=%s AND d.external_id=%s AND d.source_revision=%s AND d.target_url=%s"
        + (" FOR UPDATE" if lock else ""),
        (entry.source_id, entry.external_id, entry.source_revision, entry.target_url),
    ).fetchone()
    if row is None or row[3] != entry.source_hash:
        return "unknown_reference", None
    request_id, vacancy_id, state, _, version, generation, failure_class, code, http = row
    if request_id != entry.request_id:
        return "request_changed", None
    if access_blocked(entry.failure_class) or access_blocked(code, http):
        return "access_blocked", None
    if state == "retrying":
        return "retry_scheduled", None
    if state == "pending":
        return "already_pending", None
    if state == "superseded" or not current_reference(conn, entry.reference()):
        return "not_current", None
    if failure_class != entry.failure_class:
        return "class_changed", None
    if version != entry.old_extraction_version:
        return "version_changed", None
    if generation != entry.retrieval_generation:
        return "generation_changed", None
    # One current source owns an in-flight fetch of the same target; its completion
    # wakes every current association, so a second fetch would only duplicate it.
    for other in conn.execute(
        """SELECT source_id,external_id,source_revision,source_hash FROM description_requests
        WHERE target_url=%s AND state IN ('pending','retrying')
        AND (source_id,external_id,source_revision)<>(%s,%s,%s)""",
        (entry.target_url, entry.source_id, entry.external_id, entry.source_revision),
    ).fetchall():
        if current_reference(
            conn,
            PublicationReference(
                source_id=other[0],
                external_id=other[1],
                source_revision=other[2],
                content_hash=other[3],
            ),
        ):
            return "active_elsewhere", None
    return None, vacancy_id


def plan_retrieval_replay(conn, selection, limit=DEFAULT_LIMIT, now=None):
    """Read-only, finite preview. Returns a reviewable manifest of eligible entries."""
    manifest = _manifest(selection)
    _limit(limit)
    eligible, skipped, truncated = [], [], False
    if manifest.entries is not None:
        if len(manifest.entries) > limit:
            raise ValueError("manifest exceeds the replay limit")
        candidates = list(manifest.entries)
    else:
        rows = conn.execute(
            "SELECT * FROM (SELECT d.request_id,d.source_id,d.external_id,d.source_revision,"
            "d.source_hash,d.target_url,d.payload->>'extraction_version',d.retrieval_generation,"
            + _CLASS_SQL
            + """ AS failure_class,d.updated_at FROM description_requests d
            JOIN observation_heads h USING(source_id,external_id,source_revision)
            WHERE d.state IN ('failed','discovery')
              AND (%(sources)s::text[] IS NULL OR d.source_id=ANY(%(sources)s))) c
            WHERE failure_class=ANY(%(classes)s) ORDER BY updated_at,request_id LIMIT %(rows)s""",
            dict(sources=manifest.source_ids, classes=manifest.failure_classes, rows=limit + 1),
        ).fetchall()
        truncated = len(rows) > limit
        candidates = []
        for row in rows[:limit]:
            try:
                candidates.append(
                    ReplayEntry(
                        request_id=row[0],
                        source_id=row[1],
                        external_id=row[2],
                        source_revision=row[3],
                        source_hash=row[4],
                        target_url=row[5],
                        old_extraction_version=row[6],
                        retrieval_generation=row[7],
                        failure_class=row[8],
                    )
                )
            except ValueError:
                skipped.append(dict(request_id=str(row[0]), reason="unsupported_reference"))
    for entry in candidates:
        reason, _ = _check(conn, entry)
        if reason:
            skipped.append(dict(entry=entry.wire(), reason=reason))
        else:
            eligible.append(entry.wire())
    return dict(
        kind=KIND,
        version=1,
        mode="dry_run",
        generated_at=now.isoformat() if now else None,
        desired_extraction_version=manifest.desired_extraction_version,
        failure_classes=manifest.failure_classes,
        source_ids=manifest.source_ids,
        limit=limit,
        truncated=truncated,
        entries=eligible,
        skipped=skipped,
    )


def apply_retrieval_replay(conn, manifest, now, *, current_extraction_version, limit=DEFAULT_LIMIT):
    """Recheck reviewed exact entries and enqueue normal forced, silent source requests."""
    from .content_repository import discovery_scope, lock_description_slot, request_description
    from .opportunities import parent_reference

    manifest = _manifest(manifest)
    _limit(limit)
    if not manifest.entries:
        raise ValueError("apply requires reviewed exact entries from a dry run")
    if len(manifest.entries) > limit:
        raise ValueError("manifest exceeds the replay limit")
    if manifest.desired_extraction_version != current_extraction_version:
        raise ValueError("desired extractor version is not the deployed version")
    # Read-only pre-pass: an access/blocked entry, even relabelled, rejects the whole
    # manifest before any mutation. The locked recheck below still skips a race.
    for entry in manifest.entries:
        if access_blocked(entry.failure_class) or _check(conn, entry)[0] == "access_blocked":
            raise ValueError("access-blocked failures cannot be replayed")
    applied, skipped = [], []
    for entry in manifest.entries:
        reference = entry.reference()
        lock_description_slot(conn, reference, entry.target_url)
        reason, vacancy_id = _check(conn, entry, lock=True)
        if reason:
            skipped.append(dict(entry=entry.wire(), reason=reason))
            continue
        request_id = request_description(
            conn,
            reference,
            vacancy_id,
            entry.target_url,
            now,
            notify=False,
            force=True,
            parent=parent_reference(conn, reference),
            extraction_version=manifest.desired_extraction_version,
        )
        generation = conn.execute(
            "SELECT retrieval_generation FROM description_requests WHERE request_id=%s",
            (request_id,),
        ).fetchone()[0]
        applied.append(
            dict(
                entry=entry.wire(),
                new_request_id=str(request_id),
                retrieval_generation=generation,
                discovery_scope=discovery_scope(entry.target_url),
            )
        )
    return dict(
        kind=KIND,
        version=1,
        mode="apply",
        applied_at=now.isoformat(),
        desired_extraction_version=manifest.desired_extraction_version,
        applied=applied,
        skipped=skipped,
    )
