"""Durable numeric post references using the existing owner-checked reader client.

No client/session is created here. Reads are limited to configured public source
usernames and their pinned negative peers. Historical references have a separate
snapshot history and never enter ingestion, publication heads or source cursors.
The existing client filters protected/TTL messages before exposing their bodies;
an empty filtered result cannot distinguish a deleted post from restricted data.
"""

import asyncio
from datetime import timedelta
from hashlib import sha256
import json
from time import monotonic
from uuid import NAMESPACE_URL, uuid4, uuid5

from psycopg.types.json import Jsonb

from job_watcher.contracts.base import utc_timestamp
from job_watcher.contracts.content import (
    DescriptionRequest,
    DescriptionResult,
    PublicationReference,
    VacancyContent,
)
from job_watcher.contracts.events import EventEnvelope
from job_watcher.contracts.live import PublicationV2
from job_watcher.domain.job_links import canonical_job_link, telegram_post_reference
from job_watcher.domain.post_triage import MULTIPLE, triage_post
from job_watcher.infrastructure.database import transaction
from job_watcher.infrastructure.jobs import JobFailure
from job_watcher.infrastructure.outbox import enqueue_event
from job_watcher.infrastructure.runtime_control import draining

from .client import SourceError, TelegramMessage, safe_links


class _ReferenceError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _hash(value):
    return sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _ready_source(config, source_id):
    return next(
        (
            s
            for s in config.sources
            if s.id == source_id
            and s.enabled
            and s.collection_reviewed
            and s.peer_id is not None
            and s.peer_id < 0
        ),
        None,
    )


def _authorize(conn, config, request):
    if not config.reader_enabled or config.owner_user_id is None:
        raise _ReferenceError("telegram_reference_owner_unavailable")
    if (
        not config.content.enabled
        or not config.content.telegram_text
        or not config.content.follow_links
    ):
        raise _ReferenceError("telegram_reference_disabled")
    parent = request.parent or request.publication
    if (
        _ready_source(config, request.publication.source_id) is None
        or _ready_source(config, parent.source_id) is None
    ):
        raise _ReferenceError("telegram_reference_source_not_allowlisted")
    current = conn.execute(
        "SELECT p.source_revision,p.content_hash FROM publication_heads h "
        "JOIN publications p USING(source_id,external_id,source_revision) "
        "WHERE h.source_id=%s AND h.external_id=%s",
        (parent.source_id, parent.external_id),
    ).fetchone()
    if current is None or current != (parent.source_revision, parent.content_hash):
        raise _ReferenceError("telegram_reference_stale_parent")
    reference = telegram_post_reference(request.target_url)
    if reference is None:
        raise _ReferenceError("telegram_reference_invalid_target")
    username, message_id = reference
    # Telegram message IDs are signed 32-bit positive IDs, not arbitrary integers.
    if not message_id.isascii() or len(message_id) > 10 or int(message_id) > 2147483647:
        raise _ReferenceError("telegram_reference_invalid_target")
    sources = [
        s
        for s in config.sources
        if s.address[1:].casefold() == username and _ready_source(config, s.id) is not None
    ]
    if len(sources) != 1:
        raise _ReferenceError("telegram_reference_not_allowlisted")
    source = sources[0]
    state = conn.execute(
        "SELECT peer_id FROM telegram_source_state WHERE source_id=%s", (source.id,)
    ).fetchone()
    if state and state[0] != source.peer_id:
        raise _ReferenceError("telegram_reference_wrong_target")
    return source, int(message_id), canonical_job_link(request.target_url)


def _failure(request, code, *, retry_after=None):
    return DescriptionResult(
        request_id=request.request_id,
        publication=request.publication,
        target_url=request.target_url,
        outcome="failed",
        error_code=code,
        retry_after=retry_after,
        message="Telegram post: " + code.replace("_", " "),
    )


def _emit(conn, row, request, result, now, *, state, next_attempt=None):
    data = result.model_dump(mode="json")
    if row.get("result") != data:
        enqueue_event(
            conn,
            "vacancy.description.resolved",
            EventEnvelope(
                event_id=uuid5(
                    NAMESPACE_URL,
                    "telegram-reference-result:" + str(request.request_id) + ":" + _hash(data),
                ),
                schema_version=1,
                occurred_at=now,
                correlation_id=row["correlation_id"],
                payload=result,
            ),
        )
    conn.execute(
        "UPDATE telegram_reference_jobs SET state=%s,result=%s,next_attempt_at=%s,"
        "last_error_code=%s,lease_token=NULL,lease_until=NULL WHERE request_id=%s",
        (state, Jsonb(data), next_attempt or now, result.error_code, request.request_id),
    )


class ReferenceProcessor:
    def __init__(self, config):
        self.config = config

    def handle(self, conn, event):
        request = event.payload
        if not isinstance(request, DescriptionRequest):
            raise ValueError("Telegram reference requires DescriptionRequest")
        request = DescriptionRequest.model_validate_json(request.model_dump_json())
        now = utc_timestamp(event.occurred_at)
        data = request.model_dump(mode="json")
        digest = _hash(data)
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            ("telegram-reference:" + str(request.request_id),),
        )
        existing = conn.execute(
            "SELECT request_hash FROM telegram_reference_jobs WHERE request_id=%s",
            (request.request_id,),
        ).fetchone()
        if existing:
            if existing[0] != digest:
                raise JobFailure("telegram_reference_request_conflict", terminal=True)
            return False
        conn.execute(
            "INSERT INTO telegram_reference_jobs(request_id,request_hash,payload,correlation_id,"
            "requested_at,next_attempt_at,state) VALUES(%s,%s,%s,%s,%s,%s,'pending')",
            (request.request_id, digest, Jsonb(data), event.correlation_id, now, now),
        )
        try:
            _authorize(conn, self.config, request)
        except _ReferenceError as error:
            _emit(
                conn,
                {"correlation_id": event.correlation_id},
                request,
                _failure(request, error.code),
                now,
                state="failed",
            )
        return True


def _claim(conn, config, now):
    if draining(conn):
        return None
    rows = conn.execute(
        "SELECT request_id,payload,correlation_id,attempts,result FROM telegram_reference_jobs "
        "WHERE (state='pending' AND next_attempt_at<=%s) OR (state='processing' AND lease_until<=%s) "
        "ORDER BY requested_at,request_id LIMIT 100 FOR UPDATE SKIP LOCKED",
        (now, now),
    ).fetchall()
    for ident, payload, correlation, attempts, result in rows:
        request = DescriptionRequest.model_validate_json(json.dumps(payload))
        row = {
            "request_id": ident,
            "correlation_id": correlation,
            "attempts": attempts,
            "result": result,
        }
        try:
            source, message_id, url = _authorize(conn, config, request)
        except _ReferenceError as error:
            _emit(conn, row, request, _failure(request, error.code), now, state="failed")
            continue
        if attempts >= config.retry.max_attempts:
            _emit(
                conn,
                row,
                request,
                _failure(request, "telegram_reference_attempts_exhausted"),
                now,
                state="failed",
            )
            continue
        gate = conn.execute(
            "SELECT next_retry_at FROM telegram_source_state WHERE source_id=%s", (source.id,)
        ).fetchone()
        if gate and gate[0] and gate[0] > now:
            conn.execute(
                "UPDATE telegram_reference_jobs SET state='pending',next_attempt_at=%s,lease_token=NULL,lease_until=NULL WHERE request_id=%s",
                (gate[0], ident),
            )
            continue
        token = uuid4()
        lease_seconds = max(
            config.lease_seconds, 2 * config.reader_limits.request_timeout_seconds + 10
        )
        conn.execute(
            "UPDATE telegram_reference_jobs SET state='processing',attempts=attempts+1,"
            "lease_token=%s,lease_until=%s WHERE request_id=%s",
            (token, now + timedelta(seconds=lease_seconds), ident),
        )
        row.update(
            token=token,
            attempts=attempts + 1,
            request=request,
            source=source,
            message_id=message_id,
            url=url,
        )
        return row
    return None


def _retained(conn, source_id, message_id):
    # Hirify enrichment may replace the publication head with an API body.
    # The message state's hash still pins the actual retained Telegram body.
    row = conn.execute(
        "SELECT p.payload FROM telegram_message_state m JOIN LATERAL "
        "(SELECT payload FROM publications p WHERE p.source_id=m.source_id "
        "AND p.external_id=m.external_id AND p.content_hash=m.content_hash "
        "ORDER BY source_revision DESC LIMIT 1) p ON true "
        "WHERE m.source_id=%s AND m.external_id=%s AND NOT m.unavailable",
        (source_id, str(message_id)),
    ).fetchone()
    return PublicationV2.model_validate_json(json.dumps(row[0])) if row else None


def _cached(conn, row, config, now):
    if row["request"].force:
        return None
    unavailable = conn.execute(
        "SELECT unavailable FROM telegram_message_state WHERE source_id=%s AND external_id=%s",
        (row["source"].id, str(row["message_id"])),
    ).fetchone()
    if unavailable and unavailable[0]:
        return None
    publication = _retained(conn, row["source"].id, row["message_id"])
    snapshot = conn.execute(
        "SELECT payload,fetched_at FROM telegram_reference_snapshots WHERE source_id=%s "
        "AND external_id=%s ORDER BY source_revision DESC LIMIT 1",
        (row["source"].id, str(row["message_id"])),
    ).fetchone()
    if snapshot:
        saved = PublicationV2.model_validate_json(json.dumps(snapshot[0]))
        saved_edit = saved.source_edited_at or saved.published_at
        retained_edit = (
            (publication.source_edited_at or publication.published_at) if publication else None
        )
        newer = (
            publication is None
            or (saved_edit is not None and (retained_edit is None or saved_edit > retained_edit))
            or (saved_edit == retained_edit and snapshot[1] >= publication.discovered_at)
        )
        if newer:
            # An expired newer snapshot must be refreshed, never replaced with
            # older retained prose merely because its cache lifetime elapsed.
            if snapshot[1] + timedelta(seconds=config.content.cache_ttl_seconds) <= now:
                return None
            return saved, snapshot[1]
    return (publication, publication.discovered_at) if publication is not None else None


def _from_message(row, messages, now):
    if not messages:
        raise _ReferenceError("telegram_reference_unavailable_or_restricted")
    if len(messages) != 1:
        raise _ReferenceError("telegram_reference_wrong_target")
    message = messages[0]
    if getattr(message, "noforwards", False) or getattr(message, "ttl_period", None):
        raise _ReferenceError("telegram_reference_restricted")
    if message.id != row["message_id"] or message.peer_id != row["source"].peer_id:
        raise _ReferenceError("telegram_reference_wrong_target")
    if not isinstance(message, TelegramMessage):
        raise _ReferenceError("telegram_reference_invalid_response")
    if not message.text.strip():
        raise _ReferenceError("telegram_reference_empty")
    if len(message.text) > 150000:
        raise _ReferenceError("telegram_reference_too_large")
    return PublicationV2(
        source_id=row["source"].id,
        external_id=str(message.id),
        source_revision=1,
        text=message.text,
        publication_url=row["url"],
        candidate_urls=message.links,
        published_at=message.published_at,
        source_edited_at=message.edited_at,
        discovered_at=now,
    )


def _snapshot(conn, publication, now):
    key = (publication.source_id, publication.external_id)
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        ("telegram-reference-snapshot:" + json.dumps(key),),
    )
    old = conn.execute(
        "SELECT source_revision,content_hash,payload FROM telegram_reference_snapshots "
        "WHERE source_id=%s AND external_id=%s ORDER BY source_revision DESC LIMIT 1",
        key,
    ).fetchone()
    if old and old[1] == publication.content_hash:
        conn.execute(
            "UPDATE telegram_reference_snapshots SET fetched_at=%s WHERE source_id=%s AND external_id=%s AND source_revision=%s",
            (now, *key, old[0]),
        )
        return PublicationV2.model_validate_json(json.dumps(old[2]))
    retained = _retained(conn, *key)
    revision = max(old[0] if old else 0, retained.source_revision if retained else 0)
    if old is not None or retained is None or retained.content_hash != publication.content_hash:
        revision += 1
    publication = publication.model_copy(update={"source_revision": max(1, revision)})
    conn.execute(
        "INSERT INTO telegram_reference_snapshots(source_id,external_id,source_revision,content_hash,payload,fetched_at) VALUES(%s,%s,%s,%s,%s,%s)",
        (
            *key,
            publication.source_revision,
            publication.content_hash,
            Jsonb(publication.model_dump(mode="json")),
            now,
        ),
    )
    return publication


def _result(row, publication, fetched_at, *, cached):
    request = row["request"]
    if not publication.text.strip():
        raise _ReferenceError("telegram_reference_empty")
    if len(publication.text) > 150000:
        raise _ReferenceError("telegram_reference_too_large")
    triage = triage_post(
        publication.text, publication.candidate_urls + safe_links(publication.text, None)
    )
    links = [link for link in triage.links if link != row["url"]]
    if len(links) > 1000:
        raise _ReferenceError("telegram_reference_too_many_links")
    if links:
        return DescriptionResult(
            request_id=request.request_id,
            publication=request.publication,
            target_url=request.target_url,
            outcome="listing",
            links=links,
        )
    if triage.kind == "multiple" or MULTIPLE.search(publication.text):
        raise _ReferenceError("telegram_reference_multiple_text_uncertain")
    if triage.kind == "other":
        raise _ReferenceError("telegram_reference_not_vacancy")
    content = VacancyContent(
        origin="telegram_post",
        key=row["url"],
        text=publication.text,
        fetched_at=fetched_at,
        source=PublicationReference.of(publication),
        parent=request.parent or request.publication,
        source_url=row["url"],
        quality="complete" if triage.informative else "fragment",
        adapter="telegram_reference",
        notify=request.notify,
    )
    return DescriptionResult(
        request_id=request.request_id,
        publication=request.publication,
        target_url=request.target_url,
        outcome="cached" if cached else "fetched",
        content=content,
    )


def _retry(conn, config, row, error, now):
    source, request = row["source"], row["request"]
    code = (
        "telegram_reference_restricted"
        if error.code in {"source_protected", "message_protected"}
        else "telegram_reference_auth_required"
        if error.code in {"auth_required", "wrong_account"}
        else "telegram_reference_wrong_target"
        if error.code == "peer_changed"
        else "telegram_reference_flood_wait"
        if error.code == "flood_wait"
        else "telegram_reference_unavailable"
    )
    terminal = error.terminal or row["attempts"] >= config.retry.max_attempts
    delay = max(0, error.retry_after)
    if not terminal:
        delay = max(delay, config.retry.delays_seconds[row["attempts"] - 1])
    retry_at = now + timedelta(seconds=delay) if not terminal else None
    if error.code == "flood_wait":
        # Share the gate with normal scans without changing an existing baseline
        # or cursor. A never-initialized source gets only a placeholder.
        conn.execute(
            "INSERT INTO telegram_source_state(source_id,peer_id,baseline_id,history_cursor,initialized) "
            "VALUES(%s,%s,0,0,false) ON CONFLICT(source_id) DO NOTHING",
            (source.id, source.peer_id),
        )
        conn.execute(
            "UPDATE telegram_source_state SET next_retry_at=GREATEST(next_retry_at,%s),"
            "last_error_code='flood_wait' WHERE source_id=%s",
            (now + timedelta(seconds=error.retry_after), source.id),
        )
    _emit(
        conn,
        row,
        request,
        _failure(request, code, retry_after=retry_at),
        now,
        state="failed" if terminal else "pending",
        next_attempt=retry_at,
    )


async def resolve_pending(settings, client, now):
    """Resolve at most one due reference with the already exclusive reader client."""
    now = utc_timestamp(now)
    started = monotonic()
    with transaction(settings.database) as conn:
        row = _claim(conn, settings.config, now)
    if row is None:
        return 0
    publication, fetched_at = None, now
    cached = False
    source_error = None
    reference_error = None
    try:
        # Existing client metadata checks pin username/peer and source protection.
        peer = await asyncio.wait_for(
            client.resolve_source(row["source"].address),
            settings.config.reader_limits.request_timeout_seconds,
        )
        if peer != row["source"].peer_id:
            raise _ReferenceError("telegram_reference_wrong_target")
        with transaction(settings.database) as conn:
            value = _cached(conn, row, settings.config, now)
        if value is not None:
            publication, fetched_at = value
            cached = True
        else:
            messages = await asyncio.wait_for(
                client.get_messages(row["source"].peer_id, [row["message_id"]]),
                settings.config.reader_limits.request_timeout_seconds,
            )
            publication = _from_message(row, messages, now)
    except SourceError as error:
        source_error = error
    except (TimeoutError, OSError):
        source_error = SourceError("source_unavailable")
    except _ReferenceError as error:
        reference_error = error
    now += timedelta(seconds=max(0, monotonic() - started))
    if not cached:
        fetched_at = now
    with transaction(settings.database) as conn:
        current = conn.execute(
            "SELECT result FROM telegram_reference_jobs WHERE request_id=%s AND lease_token=%s "
            "AND state='processing' AND lease_until>%s FOR UPDATE",
            (row["request_id"], row["token"], now),
        ).fetchone()
        if current is None:
            return 0
        row["result"] = current[0]
        try:
            _authorize(conn, settings.config, row["request"])
        except _ReferenceError as error:
            reference_error = error
        if reference_error is not None:
            _emit(
                conn,
                row,
                row["request"],
                _failure(row["request"], reference_error.code),
                now,
                state="failed",
            )
            return 1
        if source_error is not None:
            _retry(conn, settings.config, row, source_error, now)
            return 0
        try:
            result = _result(row, publication, fetched_at, cached=cached)
            if not cached:
                publication = _snapshot(conn, publication, now)
                result = _result(row, publication, fetched_at, cached=False)
        except _ReferenceError as error:
            _emit(
                conn, row, row["request"], _failure(row["request"], error.code), now, state="failed"
            )
            return 1
        _emit(conn, row, row["request"], result, now, state="succeeded")
        return 1
