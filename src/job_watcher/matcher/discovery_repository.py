"""Immutable discovery evidence and fenced current scope membership. No external I/O."""

from hashlib import sha256
import json
from uuid import NAMESPACE_URL, uuid5

from psycopg.types.json import Jsonb

from job_watcher.contracts.content import DescriptionResultV2
from job_watcher.contracts.live import PublicationV2


def current_generation(conn, result):
    from .content_repository import current_reference

    if not isinstance(result, DescriptionResultV2):
        return False
    row = conn.execute(
        """SELECT h.generation,h.request_id,r.source_id,r.external_id,r.source_revision,
        r.source_hash,r.target_url,r.payload->>'extraction_version'
        FROM link_discovery_heads h JOIN description_requests r ON r.request_id=h.request_id
        WHERE h.request_id=%s FOR UPDATE OF h""",
        (result.request_id,),
    ).fetchone()
    ref = result.publication
    return bool(
        row
        and row
        == (
            result.retrieval_generation,
            result.request_id,
            ref.source_id,
            ref.external_id,
            ref.source_revision,
            ref.content_hash,
            result.target_url,
            result.extraction_version,
        )
        and current_reference(conn, ref)
    )


def apply_snapshot(conn, result, now):
    """Replace only one current complete scope; partial results add, failures cannot remove."""
    if not isinstance(result, DescriptionResultV2) or not current_generation(conn, result):
        return set()
    head = conn.execute(
        "SELECT source_id,parent_external_id,scope_url,parent_revision,parent_hash,snapshot_id FROM link_discovery_heads WHERE request_id=%s FOR UPDATE",
        (result.request_id,),
    ).fetchone()
    source, parent, scope, revision, content_hash, _ = head
    parent_row = conn.execute(
        "SELECT source_revision,content_hash,payload FROM source_post_heads WHERE source_id=%s AND external_id=%s FOR UPDATE",
        (source, parent),
    ).fetchone()
    if not parent_row or parent_row[:2] != (revision, content_hash):
        return set()
    # The binding that requested this scope: the post itself, or the post-link child
    # of a multi-link digest whose container state already belongs to local triage.
    binding = result.publication.external_id
    post_link_child = binding != parent
    if result.content is not None:
        # A current post with its own job content is a vacancy again. Only the
        # container state set by an earlier links-only observation is reverted.
        if post_link_child:
            conn.execute(
                "UPDATE opportunity_links SET discovery_container=false,updated_at=%s WHERE source_id=%s AND external_id=%s AND discovery_container",
                (now, source, binding),
            )
        else:
            conn.execute(
                "UPDATE source_post_heads SET container=false,discovery_container=false,updated_at=%s WHERE source_id=%s AND external_id=%s AND discovery_container",
                (now, source, parent),
            )
    snapshot = result.discovery
    if snapshot is None:
        if result.outcome == "failed":
            conn.execute(
                "UPDATE link_discovery_heads SET status='failed',updated_at=%s WHERE request_id=%s",
                (now, result.request_id),
            )
        return set()
    ident = uuid5(NAMESPACE_URL, "link-discovery:" + str(result.request_id))
    inserted = conn.execute(
        "INSERT INTO link_discovery_snapshots VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING snapshot_id",
        (
            ident,
            result.request_id,
            source,
            parent,
            scope,
            result.retrieval_generation,
            Jsonb(snapshot.model_dump(mode="json")),
            now,
        ),
    ).fetchone()
    if not inserted:
        return set()
    status = "complete" if snapshot.complete else "partial"
    if not snapshot.complete and not snapshot.links:
        conn.execute(
            "UPDATE link_discovery_heads SET status='partial',updated_at=%s WHERE request_id=%s",
            (now, result.request_id),
        )
        return set()
    from .repository import observe
    from .opportunities import url_identity, register_alias
    from .feed import capture_receipt, associate_receipts
    from types import SimpleNamespace

    affected = set()
    # A post with links (or an empty links-only observation) is a container, never
    # a fabricated description. Keep the retrieval binding for future refreshes.
    if result.content is None:
        if post_link_child:
            conn.execute(
                "UPDATE opportunity_links SET discovery_container=true,updated_at=%s WHERE source_id=%s AND external_id=%s",
                (now, source, binding),
            )
        else:
            conn.execute(
                "UPDATE source_post_heads SET discovery_container=discovery_container OR NOT container,container=true,updated_at=%s WHERE source_id=%s AND external_id=%s",
                (now, source, parent),
            )
    rows = conn.execute(
        "SELECT DISTINCT o.vacancy_id FROM opportunity_links l JOIN observation_heads h USING(source_id,external_id) JOIN observations o USING(source_id,external_id,source_revision) WHERE l.source_id=%s AND l.parent_external_id=%s AND l.active",
        (source, parent),
    ).fetchall()
    affected.update(r[0] for r in rows)
    active_bindings = {
        r[0]
        for r in conn.execute(
            "SELECT external_id FROM opportunity_links WHERE source_id=%s AND parent_external_id=%s AND active",
            (source, parent),
        ).fetchall()
    }
    if snapshot.complete:
        # Replace the whole scope: every binding any earlier snapshot of this scope
        # created, not only the previous head's (partial snapshots add without retiring).
        conn.execute(
            """UPDATE opportunity_links l SET active=false,updated_at=%s FROM link_discovery_edges e
            JOIN link_discovery_snapshots s USING(snapshot_id) WHERE s.source_id=%s
            AND s.parent_external_id=%s AND s.scope_url=%s AND s.snapshot_id<>%s
            AND e.source_id=l.source_id AND e.external_id=l.external_id""",
            (now, source, parent, scope, ident),
        )
    pub = PublicationV2.model_validate_json(json.dumps(parent_row[2]))
    grouped = {}
    for evidence in snapshot.links:
        grouped.setdefault(evidence.candidate_url, []).append(evidence.model_dump(mode="json"))
    for url, evidence in sorted(grouped.items()):
        # Scope is part of the binding identity: another post/surface can retain
        # this same underlying vacancy when a comment disappears here.
        external = parent[:410] + ":discovery:" + sha256((scope + "\0" + url).encode()).hexdigest()
        prior = conn.execute(
            "SELECT o.source_revision,l.active,o.vacancy_id FROM observation_heads h JOIN observations o USING(source_id,external_id,source_revision) JOIN opportunity_links l USING(source_id,external_id) WHERE h.source_id=%s AND h.external_id=%s",
            (source, external),
        ).fetchone()
        # This observation is a link, not the post/comment prose.
        data = pub.model_dump(mode="json", exclude={"content_hash"})
        data.update(
            external_id=external,
            source_revision=max(
                pub.source_revision, prior[0] + (external not in active_bindings) if prior else 1
            ),
            text="Discovered original vacancy link",
            application_url=url,
            candidate_urls=[url],
        )
        child = PublicationV2.model_validate_json(json.dumps(data))
        conn.execute(
            """INSERT INTO opportunity_links VALUES(%s,%s,%s,%s,%s,%s,true,'discovery',%s)
                     ON CONFLICT(source_id,external_id) DO UPDATE SET parent_revision=EXCLUDED.parent_revision,
                     parent_hash=EXCLUDED.parent_hash,content_key=EXCLUDED.content_key,active=true,updated_at=EXCLUDED.updated_at""",
            (source, external, parent, revision, content_hash, url, now),
        )
        observed = observe(conn, child, identity_key=url_identity(url))
        vacancy_id = observed[0] if observed else prior[2]
        register_alias(conn, url, vacancy_id)
        capture_receipt(conn, SimpleNamespace(payload=child, event_id=None))
        associate_receipts(conn, child, vacancy_id)
        conn.execute(
            "INSERT INTO link_discovery_edges VALUES(%s,%s,%s,%s,%s,%s)",
            (ident, url, source, external, vacancy_id, Jsonb(evidence)),
        )
        affected.add(vacancy_id)
    conn.execute(
        "UPDATE link_discovery_heads SET snapshot_id=%s,status=%s,updated_at=%s WHERE request_id=%s",
        (ident, status, now, result.request_id),
    )
    return affected
