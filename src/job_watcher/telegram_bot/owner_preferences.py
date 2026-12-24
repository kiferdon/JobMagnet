"""Bot-owned preference requests, activation receipts and delivery revision gates."""

from uuid import uuid4
from psycopg.types.json import Jsonb

from job_watcher.contracts.assistant import OwnerPreferenceChanged, OwnerPreferenceRule
from job_watcher.contracts.events import EventEnvelope
from job_watcher.domain.owner_preferences import scope_key
from job_watcher.infrastructure.outbox import enqueue_event
from .assistant_repository import queue_task_reply


def preferences_current(conn, payload, config):
    return conn.execute(
        "SELECT assistant_rules_current(%s,%s)", (Jsonb(payload), config.owner_id)
    ).fetchone()[0]


def request_preference(conn, claim, action, ident, config, now):
    from .assistant_repository import _lease

    _lease(conn, claim, now)
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))", ("assistant-preferences:" + config.owner_id,)
    )
    old = conn.execute(
        "SELECT action_id FROM assistant_preferences WHERE task_id=%s AND action_key=%s",
        (claim.task_id, action.key),
    ).fetchone()
    if old:
        return preference_outcome(conn, old[0], config, now)
    if action.operation == "remove" and not action.supersedes:
        raise ValueError("Choose the saved preference to remove; no rules were changed.")
    if action.domain == "matching" and action.scope == "profile":
        from .delivery_repository import approved_profile_versions

        if action.target not in approved_profile_versions(config):
            raise ValueError("Unknown profile; no preference was installed.")
    key = scope_key(action)
    for old_id in action.supersedes:
        previous = conn.execute(
            "SELECT scope_key,desired_active FROM assistant_preferences WHERE action_id=%s AND owner_id=%s FOR UPDATE",
            (old_id, config.owner_id),
        ).fetchone()
        if not previous or previous[0] != key or not previous[1]:
            raise ValueError(
                "That preference was already superseded or belongs to another scope; newer changes were preserved."
            )
    revision = conn.execute(
        "SELECT COALESCE(max(revision),0)+1 FROM assistant_preferences WHERE owner_id=%s AND scope_key=%s",
        (config.owner_id, key),
    ).fetchone()[0]
    for old_id in action.supersedes:
        conn.execute(
            "UPDATE assistant_preferences SET desired_active=false WHERE action_id=%s", (old_id,)
        )
    conn.execute(
        "INSERT INTO assistant_preferences(action_id,owner_id,task_id,action_key,scope_key,revision,payload,desired_active,created_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            ident,
            config.owner_id,
            claim.task_id,
            action.key,
            key,
            revision,
            Jsonb(action.model_dump(mode="json")),
            action.operation == "upsert",
            now,
        ),
    )
    rows = conn.execute(
        "SELECT action_id,payload FROM assistant_preferences WHERE owner_id=%s AND scope_key=%s AND desired_active ORDER BY revision",
        (config.owner_id, key),
    ).fetchall()
    change = OwnerPreferenceChanged(
        action_id=ident,
        owner_id=config.owner_id,
        revision=revision,
        preference=action,
        rules=[
            OwnerPreferenceRule(action_id=rid, text=p["text"], mode=p["mode"]) for rid, p in rows
        ],
        origin_update_id=claim.update_id,
        occurred_at=now,
    )
    enqueue_event(
        conn,
        "owner.preference.changed",
        EventEnvelope(
            event_id=uuid4(),
            schema_version=1,
            occurred_at=now,
            correlation_id=ident,
            payload=change,
        ),
    )
    return preference_outcome(conn, ident, config, now)


def preference_outcome(conn, ident, config, now):
    row = conn.execute(
        "SELECT state,scope_key,payload,desired_active FROM assistant_preferences WHERE action_id=%s AND owner_id=%s",
        (ident, config.owner_id),
    ).fetchone()
    if not row:
        raise ValueError("unknown preference")
    state, key, payload, active = row
    label = state if state in {"applied", "rejected", "superseded"} else "queued for activation"
    outcome = {
        "state": "failed"
        if state == "rejected"
        else "applied"
        if state in {"applied", "superseded"}
        else "pending",
        "text": f"Preference {label} ({key}): {payload['text']}",
        "action_id": str(ident),
    }
    if state == "applied" and active:
        token = uuid4().hex
        conn.execute(
            "INSERT INTO assistant_tokens VALUES(%s,%s,%s,%s,%s,%s,%s)",
            (
                token,
                config.owner_id,
                config.destination_chat_id,
                config.notification_bot_id,
                "undo",
                Jsonb({"action_id": str(ident)}),
                now,
            ),
        )
        outcome["reply_markup"] = {
            "inline_keyboard": [[{"text": "Undo", "callback_data": "c:" + token}]]
        }
    return outcome


def accept_preference_applied(conn, result, config, now):
    from .interaction_cleanup import interaction_lock

    interaction_lock(conn)
    if result.owner_id != config.owner_id:
        raise ValueError("preference receipt owner mismatch")
    row = conn.execute(
        "SELECT scope_key,payload FROM assistant_preferences WHERE action_id=%s AND owner_id=%s",
        (result.action_id, config.owner_id),
    ).fetchone()
    if not row or row[0] != result.scope or row[1]["domain"] != result.domain:
        raise ValueError("unknown preference receipt scope")
    old = conn.execute(
        "SELECT payload FROM assistant_rule_receipts WHERE action_id=%s", (result.action_id,)
    ).fetchone()
    data = result.model_dump(mode="json")
    if old:
        if old[0] != data:
            raise ValueError("preference receipt conflict")
        return
    conn.execute(
        "INSERT INTO assistant_rule_receipts(action_id,payload) VALUES(%s,%s)",
        (result.action_id, Jsonb(data)),
    )
    if result.state in {"applied", "superseded"}:
        action = row[1]
        conn.execute(
            "INSERT INTO assistant_rule_heads VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(owner_id,scope_key) DO UPDATE SET revision=GREATEST(assistant_rule_heads.revision,EXCLUDED.revision)",
            (
                config.owner_id,
                result.scope,
                result.domain,
                action["scope"],
                action["target"],
                result.revision,
            ),
        )
    reconcile_preference_receipts(conn, config, now)


def reconcile_preference_receipts(conn, config, now):
    # Install the revision gate before confirmation; already started sends cannot
    # be unsent retroactively and must settle before claiming activation.
    if conn.execute(
        "SELECT 1 FROM outbound_parts WHERE state='sending' AND purpose IN ('alert','digest') LIMIT 1"
    ).fetchone():
        return
    from job_watcher.assistant.actions import summarize_outcomes

    rows = conn.execute(
        "SELECT r.action_id,r.payload,p.task_id,p.action_key FROM assistant_rule_receipts r JOIN assistant_preferences p USING(action_id) WHERE NOT r.confirmed AND p.owner_id=%s FOR UPDATE OF r",
        (config.owner_id,),
    ).fetchall()
    for ident, payload, task_id, key in rows:
        conn.execute(
            "UPDATE assistant_preferences SET state=%s WHERE action_id=%s",
            (payload["state"], ident),
        )
        outcome = preference_outcome(conn, ident, config, now)
        conn.execute(
            "UPDATE assistant_actions SET state=%s,outcome=%s WHERE task_id=%s AND action_key=%s",
            (outcome["state"], Jsonb(outcome), task_id, key),
        )
        conn.execute(
            "UPDATE assistant_rule_receipts SET confirmed=true WHERE action_id=%s", (ident,)
        )
        from .assistant_cv import resume_deferred_revisions

        resume_deferred_revisions(conn, task_id, config, now)
        state, question = conn.execute(
            "SELECT state,question FROM assistant_tasks WHERE task_id=%s", (task_id,)
        ).fetchone()
        if state not in {"interpreting", "preparing"}:
            outcomes = dict(
                conn.execute(
                    "SELECT action_key,outcome FROM assistant_actions WHERE task_id=%s AND outcome IS NOT NULL",
                    (task_id,),
                ).fetchall()
            )
            result = summarize_outcomes(outcomes, question)
            conn.execute(
                "UPDATE assistant_tasks SET state=%s,result=%s,updated_at=%s WHERE task_id=%s",
                (result["state"], Jsonb(result), now, task_id),
            )
            queue_task_reply(
                conn,
                config,
                task_id,
                "preference-" + str(ident),
                outcome["text"],
                now,
                markup=outcome.get("reply_markup"),
            )
    if not rows:
        return
    stale = conn.execute(
        """SELECT run_id FROM digest_runs r WHERE r.state='ready' AND r.owner_id=%s
        AND EXISTS(SELECT 1 FROM jsonb_array_elements(r.payload->'members') m WHERE NOT assistant_rules_current(m,%s)) FOR UPDATE""",
        (config.owner_id, config.owner_id),
    ).fetchall()
    for (run_id,) in stale:
        conn.execute("UPDATE digest_runs SET state='superseded' WHERE run_id=%s", (run_id,))
        conn.execute(
            "UPDATE outbound_parts SET state='superseded',last_error_code='stale_owner_preference' WHERE digest_run_id=%s AND state IN ('pending','failed')",
            (run_id,),
        )
        conn.execute(
            """DELETE FROM digest_members m WHERE m.run_id=%s AND NOT EXISTS(
            SELECT 1 FROM outbound_parts p CROSS JOIN LATERAL jsonb_array_elements(COALESCE(p.entry_map,'[]'::jsonb)) e
            WHERE p.digest_run_id=m.run_id AND p.state IN ('sent','uncertain') AND e->>'vacancy_id'=m.vacancy_id::text)""",
            (run_id,),
        )
