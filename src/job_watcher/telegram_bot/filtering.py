"""Consume matcher decisions without fabricating assessments or resetting schedules."""

from psycopg.types.json import Jsonb


def accept_processing_decision(conn, decision):
    from .interaction_cleanup import interaction_lock

    interaction_lock(conn)
    row = conn.execute(
        """INSERT INTO processing_decisions(vacancy_id,sequence,through_version,state,payload,invalidated_through)
        VALUES(%s,%s,%s,%s,%s,%s)
        ON CONFLICT(vacancy_id) DO UPDATE SET sequence=EXCLUDED.sequence,
        through_version=EXCLUDED.through_version,state=EXCLUDED.state,payload=EXCLUDED.payload
        ,invalidated_through=GREATEST(processing_decisions.invalidated_through,EXCLUDED.invalidated_through)
        WHERE processing_decisions.sequence<EXCLUDED.sequence RETURNING vacancy_id""",
        (
            decision.vacancy_id,
            decision.sequence,
            decision.through_version,
            decision.state,
            Jsonb(decision.model_dump(mode="json")),
            max(
                decision.invalidated_through,
                decision.through_version if decision.state != "ready" else -1,
            ),
        ),
    ).fetchone()
    if not row or decision.state == "ready":
        return
    conn.execute(
        """UPDATE outbound_parts p SET state='superseded',last_error_code='processing_filtered'
        FROM live_delivery_snapshots s WHERE p.snapshot_id=s.snapshot_id
        AND s.payload->>'vacancy_id'=%s AND (s.payload->>'vacancy_version')::bigint<=%s
        AND p.purpose='alert' AND p.state IN ('pending','failed')""",
        (str(decision.vacancy_id), decision.through_version),
    )
    runs = conn.execute(
        """SELECT run_id FROM digest_runs r WHERE state='ready' AND EXISTS(
        SELECT 1 FROM jsonb_array_elements(r.payload->'members') member
        WHERE NOT processing_current(member)) FOR UPDATE""",
    ).fetchall()
    for (run_id,) in runs:
        conn.execute(
            "UPDATE outbound_parts SET state='superseded',last_error_code='processing_filtered' "
            "WHERE digest_run_id=%s AND state IN ('pending','failed')",
            (run_id,),
        )
        conn.execute(
            "UPDATE digest_runs SET state='superseded' WHERE run_id=%s AND NOT EXISTS("
            "SELECT 1 FROM outbound_parts WHERE digest_run_id=%s AND state IN ('sending','uncertain'))",
            (run_id, run_id),
        )
        conn.execute(
            """DELETE FROM digest_members m WHERE m.run_id=%s AND NOT EXISTS(
            SELECT 1 FROM outbound_parts p CROSS JOIN LATERAL
            jsonb_array_elements(COALESCE(p.entry_map,'[]'::jsonb)) e
            WHERE p.digest_run_id=m.run_id AND p.state IN ('sent','sending','uncertain')
            AND e->>'vacancy_id'=m.vacancy_id::text)""",
            (run_id,),
        )
