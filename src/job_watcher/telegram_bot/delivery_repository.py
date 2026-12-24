"""Immutable alert snapshots, transport slots, and fenced outbound part claims."""

from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from job_watcher.infrastructure.jobs import LeaseLost, assert_lease
from .control import binding_matches
from .rendering import render_live_notification
from .rich_text import split_html_notification
from job_watcher.domain.routing import route_results


@dataclass(frozen=True)
class DeliveryClaim:
    part_id: UUID
    delivery_id: UUID | None
    snapshot_id: UUID | None
    bot_update_id: int | None
    purpose: str
    part_index: int
    destination: int
    notification_bot_id: int
    body: str = field(repr=False)
    origin_event_id: UUID
    correlation_id: UUID
    token: UUID
    attempt: int
    expires_at: object
    digest_run_id: UUID | None = None
    parse_mode: str | None = None
    reply_markup: dict | None = None
    reply_to_message_id: int | None = None
    operation: str = "send"
    target_message_id: int | None = None
    artifact: dict | None = None
    session_id: UUID | None = None


def approved_profile_versions(config):
    return (
        dict(config.approved_profiles)
        if config.role == "telegram_bot"
        else {p.id: p.version for p in config.profiles if p.enabled and p.reviewed}
    )


# Both the sender and diagnostics use this predicate with p/s SQL aliases.
# Started snapshots stay immutable, while an unattempted old profile evaluation
# waits for an explicitly current evaluation before any request is made.
SNAPSHOT_APPROVED_SQL = """(p.purpose IN ('control','preparation','lifecycle','health') OR
    EXISTS(SELECT 1 FROM outbound_attempts a JOIN outbound_parts started USING(part_id)
           WHERE started.delivery_id=p.delivery_id OR started.digest_run_id=p.digest_run_id) OR
    (CASE WHEN p.purpose='digest' THEN (SELECT payload->'profiles' FROM digest_runs WHERE run_id=p.digest_run_id)
    ELSE COALESCE((SELECT jsonb_object_agg(item->>'profile_id',item->'profile_version')
        FROM jsonb_array_elements(s.payload->'profile_results') item),'{}'::jsonb) END)=%s)"""


def plan_delivery(conn, evaluation, config, *, origin_event_id=None, correlation_id=None):
    from .interaction_cleanup import interaction_lock

    interaction_lock(conn)
    root = conn.execute(
        """SELECT delivery_id FROM deliveries WHERE owner_id=%s AND vacancy_id=%s
        AND delivery_kind='urgent' AND transport='telegram' FOR UPDATE""",
        (config.owner_id, evaluation.vacancy_id),
    ).fetchone()
    from .search_settings import routing_weights

    approved = set(approved_profile_versions(config).items())
    weights = routing_weights(conn, config)
    evaluated = {(r.profile_id, r.profile_version) for r in evaluation.profile_results}
    eligible = (
        config.notifications_enabled
        and (evaluation.notify or root is not None)
        and evaluated == approved
        and route_results(
            evaluation.profile_results, config.match_thresholds, dict(approved), weights
        )
        == "chosen"
    )
    if root:
        delivery_id = root[0]
        started = conn.execute(
            "SELECT 1 FROM outbound_attempts a JOIN outbound_parts p USING(part_id) WHERE p.delivery_id=%s LIMIT 1",
            (delivery_id,),
        ).fetchone()
        if started:
            return delivery_id
        # Nothing has left the process. Preserve old text while selecting a new snapshot.
        conn.execute(
            "UPDATE live_delivery_snapshots SET selected=false WHERE delivery_id=%s", (delivery_id,)
        )
        conn.execute(
            "UPDATE outbound_parts SET state='superseded',last_error_code='superseded' WHERE delivery_id=%s AND state='pending'",
            (delivery_id,),
        )
    elif eligible:
        delivery_id = uuid4()
        conn.execute(
            """INSERT INTO deliveries(delivery_id,owner_id,vacancy_id,vacancy_version,delivery_kind,transport)
            VALUES(%s,%s,%s,%s,'urgent','telegram')""",
            (delivery_id, config.owner_id, evaluation.vacancy_id, evaluation.vacancy_version),
        )
    else:
        return None
    if not eligible:
        return None
    snapshot_id = uuid4()
    conn.execute(
        """INSERT INTO live_delivery_snapshots(snapshot_id,delivery_id,vacancy_version,payload)
        VALUES(%s,%s,%s,%s)""",
        (
            snapshot_id,
            delivery_id,
            evaluation.vacancy_version,
            Jsonb(evaluation.model_dump(mode="json")),
        ),
    )
    from .preparation_repository import preferred_url

    display_url = preferred_url(conn, evaluation.model_dump(mode="json"))
    body = render_live_notification(
        evaluation.model_copy(update={"application_url": display_url}),
        config.timezone,
        config.match_thresholds,
        weights,
    )
    chunks = split_html_notification(body, config.delivery_limits.max_utf16_units - 64)
    reference = delivery_id.hex[:12]
    origin_event_id = origin_event_id or uuid4()
    correlation_id = correlation_id or origin_event_id
    for index, chunk in enumerate(chunks):
        part = (
            chunk
            + f"\n<i>[{reference} v{evaluation.vacancy_version} {index + 1}/{len(chunks)}]</i>"
        )
        conn.execute(
            """INSERT INTO outbound_parts(part_id,delivery_id,snapshot_id,purpose,part_index,
            destination_chat_id,notification_bot_id,body,origin_event_id,correlation_id,next_attempt_at,created_at,parse_mode)
            VALUES(%s,%s,%s,'alert',%s,%s,%s,%s,%s,%s,%s,%s,'HTML')""",
            (
                (part_id := uuid4()),
                delivery_id,
                snapshot_id,
                index,
                config.destination_chat_id,
                config.notification_bot_id,
                part,
                origin_event_id,
                correlation_id,
                evaluation.evaluated_at,
                evaluation.evaluated_at,
            ),
        )
        if index == 0:
            from .preparation_repository import entry_keyboard

            markup = {
                "inline_keyboard": [
                    [
                        entry_keyboard(
                            conn,
                            config,
                            evaluation.model_dump(mode="json"),
                            part_id,
                            evaluation.evaluated_at,
                        )
                    ]
                ]
            }
            from .preparation_repository import action_button

            markup["inline_keyboard"].append(
                [
                    action_button(
                        conn,
                        config,
                        "Match feedback",
                        "select_feedback",
                        evaluation.evaluated_at,
                        origin_part_id=part_id,
                        target=evaluation.model_dump(mode="json"),
                    )
                ]
            )
            if display_url:
                from .application_links import source_button, request_link

                payload = evaluation.model_dump(mode="json")
                button = source_button(conn, config, payload, part_id, evaluation.evaluated_at)
                if button:
                    markup["inline_keyboard"].append([button])
                request_link(conn, config, payload, part_id, evaluation.evaluated_at)
            conn.execute(
                "UPDATE outbound_parts SET reply_markup=%s WHERE part_id=%s",
                (Jsonb(markup), part_id),
            )
    return delivery_id


def claim_part(conn, now, config, allow_alerts=True, allow_digests=None, *, part_id=None):
    from job_watcher.infrastructure.runtime_control import draining

    if draining(conn) and (
        part_id is None
        or not conn.execute(
            "SELECT 1 FROM outbound_parts WHERE part_id=%s AND purpose='lifecycle'", (part_id,)
        ).fetchone()
    ):
        return None
    from .digests import policy_fingerprint

    from .interaction_cleanup import interaction_lock

    interaction_lock(conn)
    if not binding_matches(conn, config):
        return None
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('job_watcher_digest_scheduler'))")
    from .owner_preferences import reconcile_preference_receipts

    reconcile_preference_receipts(conn, config, now)
    if allow_digests is None:
        allow_digests = allow_alerts
    conditions = """p.state IN ('pending','uncertain') AND p.next_attempt_at<=%s
        AND p.destination_chat_id=%s AND p.notification_bot_id=%s
        AND (p.purpose IN ('control','preparation','lifecycle','health') OR (p.purpose='alert' AND %s AND s.selected)
            OR (p.purpose='digest' AND %s AND EXISTS(SELECT 1 FROM digest_runs d
                WHERE d.run_id=p.digest_run_id AND d.state='ready' AND (d.policy_fingerprint=%s
                    OR EXISTS(SELECT 1 FROM outbound_parts started JOIN outbound_attempts a USING(part_id)
                        WHERE started.digest_run_id=d.run_id)))))
        AND NOT EXISTS(SELECT 1 FROM outbound_parts prior
            WHERE prior.part_index<p.part_index AND prior.state!='sent'
            AND ((p.snapshot_id IS NOT NULL AND prior.snapshot_id=p.snapshot_id)
                OR (p.bot_update_id IS NOT NULL AND prior.bot_update_id=p.bot_update_id)
                OR (p.digest_run_id IS NOT NULL AND prior.digest_run_id=p.digest_run_id)
                OR (p.health_report_id IS NOT NULL AND prior.health_report_id=p.health_report_id)))"""
    conditions += """ AND (p.cleanup_requested_at IS NULL OR p.operation='delete')
    AND (p.target_part_id IS NULL OR EXISTS(SELECT 1 FROM outbound_parts t WHERE t.part_id=p.target_part_id AND (t.state='sent' OR (p.operation='delete' AND p.cleanup_message_id IS NOT NULL))))
    AND (p.reply_part_id IS NULL OR EXISTS(SELECT 1 FROM outbound_parts r WHERE r.part_id=p.reply_part_id AND r.state IN ('sent','failed','superseded')))"""
    conditions += """ AND (p.purpose IN ('control','preparation','lifecycle','health')
        OR (p.purpose='alert' AND assistant_rules_current(s.payload,%s))
        OR (p.purpose='digest' AND NOT EXISTS(SELECT 1 FROM digest_runs dr,
            LATERAL jsonb_array_elements(dr.payload->'members') member WHERE dr.run_id=p.digest_run_id
            AND NOT assistant_rules_current(member,%s))))"""
    conditions += " AND " + SNAPSHOT_APPROVED_SQL
    conditions += """ AND (p.purpose IN ('control','preparation','lifecycle','health') OR p.state='uncertain'
        OR (p.purpose='alert' AND processing_current(s.payload))
        OR (p.purpose='digest' AND NOT EXISTS(SELECT 1 FROM digest_runs dr,
            LATERAL jsonb_array_elements(dr.payload->'members') member
            WHERE dr.run_id=p.digest_run_id AND NOT processing_current(member))))"""
    params = (
        now,
        config.destination_chat_id,
        config.notification_bot_id,
        allow_alerts,
        allow_digests and config.digest_schedule.enabled,
        policy_fingerprint(config),
        config.owner_id,
        config.owner_id,
        Jsonb(approved_profile_versions(config)),
    )
    if config.match_thresholds is not None:
        conditions += """ AND (p.purpose!='alert' OR EXISTS(SELECT 1 FROM outbound_attempts a
            JOIN outbound_parts started USING(part_id) WHERE started.delivery_id=p.delivery_id)
            OR (SELECT max((r->>'score')::numeric) FROM jsonb_array_elements(s.payload->'profile_results') r
                WHERE COALESCE(r->>'score_state','scored')='scored'
                AND (r->>'eligibility' IS NULL OR r->>'eligibility'='passed'))>%s)"""
        params += (config.match_thresholds.hard,)
    if part_id is not None:
        conditions += " AND p.part_id=%s"
        params += (part_id,)
    row = conn.execute(
        """SELECT p.part_id,p.delivery_id FROM outbound_parts p
        LEFT JOIN live_delivery_snapshots s ON s.snapshot_id=p.snapshot_id WHERE """
        + conditions
        + " ORDER BY (p.purpose IN ('control','lifecycle')) DESC,p.created_at,p.part_index,p.part_id LIMIT 1",
        params,
    ).fetchone()
    if row is None:
        return None
    if row[1] is not None:
        # Same order as snapshot replacement: root first, then the selected part.
        conn.execute(
            "SELECT delivery_id FROM deliveries WHERE delivery_id=%s FOR UPDATE", (row[1],)
        )
    part = conn.execute(
        """SELECT p.part_id,p.delivery_id,p.snapshot_id,p.bot_update_id,p.purpose,p.part_index,
        p.destination_chat_id,p.notification_bot_id,p.body,p.origin_event_id,p.correlation_id,p.attempt_count,p.digest_run_id,p.parse_mode
        FROM outbound_parts p LEFT JOIN live_delivery_snapshots s ON s.snapshot_id=p.snapshot_id
        WHERE p.part_id=%s AND """
        + conditions
        + " FOR UPDATE OF p SKIP LOCKED",
        (row[0], *params),
    ).fetchone()
    if part is None:
        return None
    token = uuid4()
    attempt = part[-3] + 1
    timeout_budget = 4 * config.delivery_limits.request_timeout_seconds + 5
    expires = now + timedelta(
        seconds=max(config.delivery_limits.lease_seconds, timeout_budget)
        if part[4] == "preparation"
        else config.delivery_limits.lease_seconds
    )
    conn.execute(
        """UPDATE outbound_parts SET state='sending',attempt_count=%s,lease_token=%s,
        lease_expires_at=%s,request_started_at=%s WHERE part_id=%s""",
        (attempt, token, expires, now, part[0]),
    )
    conn.execute(
        "INSERT INTO outbound_attempts(part_id,attempt,token,started_at) VALUES(%s,%s,%s,%s)",
        (part[0], attempt, token, now),
    )
    extra = conn.execute(
        """SELECT CASE WHEN p.operation='delete' THEN t.reply_markup ELSE p.reply_markup END,
        COALESCE(rs.anchor_message_id,r.telegram_message_id),p.operation,
        CASE WHEN p.operation='delete' THEN COALESCE(p.cleanup_message_id,
            CASE WHEN t.part_id=ps.anchor_part_id THEN ps.anchor_message_id END,t.telegram_message_id)
            ELSE COALESCE(ps.anchor_message_id,t.telegram_message_id) END,p.artifact,p.session_id
        FROM outbound_parts p LEFT JOIN outbound_parts r ON r.part_id=p.reply_part_id
        LEFT JOIN preparation_sessions rs ON rs.anchor_part_id=r.part_id
        LEFT JOIN preparation_sessions ps ON ps.session_id=p.session_id
        LEFT JOIN outbound_parts t ON t.part_id=p.target_part_id WHERE p.part_id=%s""",
        (part[0],),
    ).fetchone()
    return DeliveryClaim(
        *part[:-3],
        token,
        attempt,
        expires,
        digest_run_id=part[-2],
        parse_mode=part[-1],
        reply_markup=extra[0],
        reply_to_message_id=extra[1],
        operation=extra[2],
        target_message_id=extra[3],
        artifact=extra[4],
        session_id=extra[5],
    )


def complete_part(conn, claim, message_id, now, *, cleanup_outcome=None):
    from .interaction_cleanup import interaction_lock

    interaction_lock(conn)
    row = conn.execute(
        "SELECT lease_token,lease_expires_at,state FROM outbound_parts WHERE part_id=%s FOR UPDATE",
        (claim.part_id,),
    ).fetchone()
    if row is None or row[2] != "sending":
        raise LeaseLost("outbound claim lost")
    assert_lease(row[0], row[1], claim.token, now)
    conn.execute(
        """UPDATE outbound_parts SET state='sent',telegram_message_id=%s,sent_at=%s,
        lease_token=NULL,lease_expires_at=NULL,last_error_code=NULL WHERE part_id=%s""",
        (message_id, now, claim.part_id),
    )
    conn.execute(
        "UPDATE outbound_attempts SET outcome='sent',completed_at=%s WHERE part_id=%s AND attempt=%s AND token=%s",
        (now, claim.part_id, claim.attempt, claim.token),
    )
    extra = conn.execute(
        "SELECT session_id,preparation_role,operation,generation_job_id,artifact FROM outbound_parts WHERE part_id=%s",
        (claim.part_id,),
    ).fetchone()
    if extra[2] == "delete":
        outcome = cleanup_outcome or "deleted"
        if outcome not in {"deleted", "cleared"}:
            raise ValueError("invalid cleanup outcome")
        conn.execute(
            "UPDATE outbound_parts SET cleanup_completed_at=%s,cleanup_outcome=%s WHERE part_id=(SELECT target_part_id FROM outbound_parts WHERE part_id=%s)",
            (now, outcome, claim.part_id),
        )
    if extra[0] and extra[1] in {"anchor", "status"}:
        panel_id = conn.execute(
            "SELECT CASE WHEN operation='edit' THEN target_part_id ELSE part_id END FROM outbound_parts WHERE part_id=%s",
            (claim.part_id,),
        ).fetchone()[0]
        # A fallback send replaces the panel physically. Keep that identity on its
        # logical part even if the owner has since opened another panel.
        conn.execute(
            "UPDATE outbound_parts SET telegram_message_id=%s WHERE part_id=%s",
            (message_id, panel_id),
        )
        conn.execute(
            "UPDATE preparation_sessions SET anchor_message_id=%s WHERE session_id=%s AND anchor_part_id=%s",
            (message_id, extra[0], panel_id),
        )
        conn.execute(
            "UPDATE outbound_parts SET cleanup_message_id=%s WHERE operation='delete' AND target_part_id=%s AND state IN ('pending','uncertain')",
            (message_id, panel_id),
        )
    if extra[2] == "document" and extra[3] and extra[4].get("kind") == "pdf":
        conn.execute(
            "UPDATE preparation_jobs SET delivered_at=COALESCE(delivered_at,%s) WHERE job_id=%s",
            (now, extra[3]),
        )
    conn.execute(
        """UPDATE health_reports h SET state='sent' FROM outbound_parts p
        WHERE p.part_id=%s AND h.request_id=p.health_report_id AND h.state='ready'
        AND NOT EXISTS(SELECT 1 FROM outbound_parts o
            WHERE o.health_report_id=h.request_id AND o.state!='sent')""",
        (claim.part_id,),
    )
    if claim.digest_run_id:
        conn.execute(
            """UPDATE digest_runs SET state='sent' WHERE run_id=%s
            AND NOT EXISTS(SELECT 1 FROM outbound_parts WHERE digest_run_id=%s AND state!='sent')""",
            (claim.digest_run_id, claim.digest_run_id),
        )
