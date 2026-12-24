"""Exact general-origin source pins, independent of candidate facts/artifacts."""

from hashlib import sha256
import json

from job_watcher.infrastructure.jobs import JobFailure


def _source(reference):
    if reference is None:
        return "", 0, ""
    identity = json.dumps([reference.source_id, reference.external_id], separators=(",", ":"))
    return sha256(identity.encode()).hexdigest(), reference.source_revision, reference.content_hash


def store_general_content(conn, content):
    key, revision, source_hash = _source(content.source)
    if (
        key
        and conn.execute(
            """SELECT 1 FROM source_content_provenance
        WHERE origin=%s AND source_key=%s AND source_revision=%s AND source_hash<>%s LIMIT 1""",
            (content.origin, key, revision, source_hash),
        ).fetchone()
    ):
        raise JobFailure("application_source_conflict", terminal=True)
    conn.execute(
        """INSERT INTO source_contents VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (content.key, content.content_sha256, content.text, content.fetched_at),
    )
    conn.execute(
        """INSERT INTO source_content_provenance
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT
        (canonical_url,content_sha256,origin,source_key,source_revision,source_hash)
        DO UPDATE SET fetched_at=GREATEST(source_content_provenance.fetched_at,EXCLUDED.fetched_at),
        quality=CASE WHEN source_content_provenance.quality='complete' THEN 'complete' ELSE EXCLUDED.quality END""",
        (
            content.key,
            content.content_sha256,
            content.origin,
            key,
            revision,
            source_hash,
            content.quality,
            content.fetched_at,
        ),
    )


def general_content_error(conn, reference, text):
    """Return pending/invalid status before private snapshots or model work."""
    if sha256(text.encode()).hexdigest() != reference.sha256:
        return "application_content_hash_mismatch"
    if reference.origin == "hirify_api":
        return None
    key, revision, source_hash = _source(reference.source)
    exact = conn.execute(
        """SELECT quality,fetched_at FROM source_content_provenance
        WHERE canonical_url=%s AND content_sha256=%s AND origin=%s
        AND source_key=%s AND source_revision=%s AND source_hash=%s""",
        (reference.canonical_url, reference.sha256, reference.origin, key, revision, source_hash),
    ).fetchone()
    if exact is None:
        return "vacancy_content_pending"
    if exact[0] != "complete" or reference.quality != "complete":
        return "application_content_incomplete"
    if (
        key
        and conn.execute(
            """SELECT 1 FROM source_content_provenance
        WHERE origin=%s AND source_key=%s AND source_revision>%s LIMIT 1""",
            (reference.origin, key, revision),
        ).fetchone()
    ):
        return "application_content_stale"
    if conn.execute(
        """SELECT 1 FROM source_content_provenance WHERE canonical_url=%s
        AND origin=%s AND source_key=%s AND source_revision=%s AND quality='complete'
        AND content_sha256<>%s AND fetched_at>%s LIMIT 1""",
        (reference.canonical_url, reference.origin, key, revision, reference.sha256, exact[1]),
    ).fetchone():
        return "application_content_stale"
    return None
