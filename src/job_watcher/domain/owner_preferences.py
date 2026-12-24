"""Common immutable full-scope rule snapshots, stored by each owning service."""

from uuid import uuid5, NAMESPACE_URL
from psycopg.types.json import Jsonb

from job_watcher.contracts.assistant import OwnerPreferenceApplied
from job_watcher.contracts.events import EventEnvelope
from job_watcher.infrastructure.outbox import enqueue_event


def scope_key(preference):
    return f"{preference.domain}:{preference.scope}" + (
        f":{preference.target}" if preference.target is not None else ""
    )


def apply_preference_snapshot(conn, change, owner_id, domain, now, *, reject=None):
    if change.owner_id != owner_id or change.preference.domain != domain:
        raise ValueError("preference owner/domain mismatch")
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))", ("owner-preferences:" + domain + owner_id,)
    )
    data = change.model_dump(mode="json")
    previous = conn.execute(
        "SELECT payload FROM owner_preference_actions WHERE action_id=%s", (change.action_id,)
    ).fetchone()
    if previous:
        if previous[0] != data:
            raise ValueError("preference action identity conflict")
        return False
    conn.execute(
        "INSERT INTO owner_preference_actions VALUES(%s,%s,%s)",
        (change.action_id, change.owner_id, Jsonb(data)),
    )
    key = scope_key(change.preference)
    head = conn.execute(
        "SELECT revision,payload FROM owner_preference_heads WHERE owner_id=%s AND scope_key=%s FOR UPDATE",
        (owner_id, key),
    ).fetchone()
    state = "rejected" if reject else "applied"
    revision = change.revision
    changed = False
    if not reject:
        if head and head[0] == change.revision and head[1] != data:
            raise ValueError("preference scope revision conflict")
        if head is None or head[0] < change.revision:
            conn.execute(
                "INSERT INTO owner_preference_heads VALUES(%s,%s,%s,%s) ON CONFLICT(owner_id,scope_key) DO UPDATE SET revision=EXCLUDED.revision,payload=EXCLUDED.payload",
                (owner_id, key, change.revision, Jsonb(data)),
            )
            changed = True
        elif head[0] > change.revision:
            revision = head[0]
            if change.preference.operation == "upsert" and str(change.action_id) not in {
                r["action_id"] for r in head[1]["rules"]
            }:
                state = "superseded"
    result = OwnerPreferenceApplied(
        action_id=change.action_id,
        owner_id=owner_id,
        domain=domain,
        scope=key,
        revision=revision,
        state=state,
        error_code=reject,
    )
    enqueue_event(
        conn,
        "owner.preference.applied",
        EventEnvelope(
            event_id=uuid5(NAMESPACE_URL, f"owner-pref:{domain}:{change.action_id}"),
            schema_version=1,
            occurred_at=now,
            correlation_id=change.action_id,
            payload=result,
        ),
    )
    return changed
