"""Owner-bound proposal previews and durable exact-version deployment requests."""

from datetime import timedelta
import json
import secrets
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from job_watcher.contracts.assistant import AssistantPlan, ProjectChangeManifest
from .assistant_repository import AssistantTaskClaim, _lease, queue_task_reply


def register_proposal(conn, config, arguments, now):
    from job_watcher.assistant.proposals import digest, encoded

    claim = AssistantTaskClaim.model_validate_json(json.dumps(arguments["claim"]))
    _lease(conn, claim, now)
    manifest = ProjectChangeManifest.model_validate_json(json.dumps(arguments["manifest"]))
    plan = AssistantPlan.model_validate_json(
        json.dumps(
            conn.execute(
                "SELECT plan FROM assistant_tasks WHERE task_id=%s", (claim.task_id,)
            ).fetchone()[0]
        )
    )
    matches = [a for a in plan.actions if a.key == arguments["key"]]
    if (
        claim.owner_id != config.owner_id
        or manifest.owner_id != config.owner_id
        or manifest.task_id != claim.task_id
        or len(matches) != 1
        or matches[0] != manifest.action
    ):
        raise ValueError("Proposal differs from accepted owner action")
    checksum = digest(encoded(manifest.model_dump(mode="json")))
    conn.execute(
        """INSERT INTO assistant_proposals(proposal_id,owner_id,task_id,action_key,revision,manifest,manifest_sha256,redacted_diff,created_at)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(proposal_id) DO NOTHING""",
        (
            manifest.proposal_id,
            manifest.owner_id,
            claim.task_id,
            arguments["key"],
            manifest.revision,
            Jsonb(manifest.model_dump(mode="json")),
            checksum,
            arguments["diff"][:20000],
            now,
        ),
    )
    saved = conn.execute(
        "SELECT manifest_sha256 FROM assistant_proposals WHERE proposal_id=%s",
        (manifest.proposal_id,),
    ).fetchone()
    if saved[0] != checksum:
        raise ValueError("Proposal is immutable")
    buttons = []
    for action, label in [("show", "Show changes"), ("deploy", "Deploy")]:
        old = conn.execute(
            "SELECT token FROM assistant_tokens WHERE owner_id=%s AND action=%s AND target->>'proposal_id'=%s AND target->>'manifest_sha256'=%s LIMIT 1",
            (config.owner_id, action, str(manifest.proposal_id), checksum),
        ).fetchone()
        token = old[0] if old else secrets.token_urlsafe(18)
        conn.execute(
            "INSERT INTO assistant_tokens VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (
                token,
                config.owner_id,
                config.destination_chat_id,
                config.notification_bot_id,
                action,
                Jsonb(
                    dict(
                        proposal_id=str(manifest.proposal_id),
                        revision=manifest.revision,
                        manifest_sha256=checksum,
                    )
                ),
                now,
            ),
        )
        buttons.append({"text": label, "callback_data": "c:" + token})
    return {
        "state": "ready_to_deploy",
        "text": manifest.summary
        + "\nValidated proposal saved. Use Show changes to inspect it, or Deploy to activate this exact version.",
        "proposal_id": str(manifest.proposal_id),
        "reply_markup": {"inline_keyboard": [buttons]},
    }


def request_project_deploy(conn, config, proposal_id, revision, manifest_sha256, now):
    row = conn.execute(
        "SELECT owner_id,revision,manifest_sha256,state FROM assistant_proposals WHERE proposal_id=%s FOR UPDATE",
        (proposal_id,),
    ).fetchone()
    if (
        not row
        or row[0] != config.owner_id
        or row[1] != revision
        or row[2] != manifest_sha256
        or row[3] not in {"ready_to_deploy", "deploying", "applied"}
    ):
        raise ValueError("This proposal button is stale or unavailable")
    ident = uuid4()
    conn.execute(
        """INSERT INTO assistant_operations(operation_id,proposal_id,owner_id,revision,manifest_sha256,created_at,updated_at)
        VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(proposal_id) DO NOTHING""",
        (ident, proposal_id, config.owner_id, revision, manifest_sha256, now, now),
    )
    ident, state = conn.execute(
        "SELECT operation_id,state FROM assistant_operations WHERE proposal_id=%s", (proposal_id,)
    ).fetchone()
    if state in {"queued", "running"}:
        conn.execute(
            "UPDATE assistant_proposals SET state='deploying' WHERE proposal_id=%s", (proposal_id,)
        )
    return ident, state


def handle_proposal_callback(conn, update, config, action, target, now):
    proposal_id = UUID(target["proposal_id"])
    row = conn.execute(
        "SELECT task_id,revision,manifest_sha256,redacted_diff FROM assistant_proposals WHERE proposal_id=%s AND owner_id=%s",
        (proposal_id, config.owner_id),
    ).fetchone()
    if not row or row[1] != target["revision"] or row[2] != target["manifest_sha256"]:
        return False
    if action not in {"show", "deploy"}:
        return False
    accepted = conn.execute(
        "INSERT INTO bot_updates VALUES(%s,'assistant-proposal',%s) ON CONFLICT DO NOTHING RETURNING update_id",
        (update.update_id, now),
    ).fetchone()
    if not accepted:
        return False
    if action == "show":
        queue_task_reply(conn, config, row[0], f"show-{update.update_id}", row[3], now)
    else:
        try:
            operation_id, state = request_project_deploy(
                conn, config, proposal_id, row[1], row[2], now
            )
        except ValueError:
            queue_task_reply(
                conn,
                config,
                row[0],
                f"stale-deploy-{update.update_id}",
                "This proposal is no longer deployable. Request a fresh proposal; the existing operation was preserved.",
                now,
            )
            return True
        queue_task_reply(
            conn,
            config,
            row[0],
            f"deploy-queued-{operation_id}",
            f"Deployment {operation_id}: {state}. It will verify the saved baseline before changing configuration.",
            now,
        )
    return True


def claim_project_deploy(conn, config, now):
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('assistant-deployment'))")
    if conn.execute(
        "SELECT 1 FROM assistant_operations WHERE state='running' AND lease_until>%s", (now,)
    ).fetchone():
        return None
    row = conn.execute(
        """SELECT o.operation_id,o.proposal_id,o.owner_id,o.revision,o.manifest_sha256,p.manifest
        FROM assistant_operations o JOIN assistant_proposals p USING(proposal_id)
        WHERE o.owner_id=%s AND (o.state='queued' OR (o.state='running' AND o.lease_until<=%s))
        ORDER BY o.created_at FOR UPDATE OF o SKIP LOCKED LIMIT 1""",
        (config.owner_id, now),
    ).fetchone()
    if not row:
        return None
    token = uuid4()
    conn.execute(
        "UPDATE assistant_operations SET state='running',lease_token=%s,lease_until=%s,attempt_count=attempt_count+1,updated_at=%s WHERE operation_id=%s",
        (token, now + timedelta(seconds=900), now, row[0]),
    )
    return dict(
        zip(
            ["operation_id", "proposal_id", "owner_id", "revision", "manifest_sha256", "manifest"],
            [str(v) if isinstance(v, UUID) else v for v in row],
        )
    ) | {"token": str(token)}


def complete_project_deploy(conn, config, incoming, now):
    operation, result = incoming["operation"], incoming["result"]
    row = conn.execute(
        """SELECT o.lease_token,o.owner_id,p.task_id,o.proposal_id,o.result,o.manifest_sha256 FROM assistant_operations o
        JOIN assistant_proposals p USING(proposal_id) WHERE o.operation_id=%s FOR UPDATE OF o""",
        (UUID(operation["operation_id"]),),
    ).fetchone()
    if not row or row[1] != config.owner_id or row[5] != operation["manifest_sha256"]:
        raise ValueError("Deployment identity differs")
    if row[4] is not None:
        if row[4] != result:
            raise ValueError("Deployment outcome is already settled")
        return {"accepted": True}
    if str(row[0]) != operation["token"]:
        raise ValueError("Deployment lease lost")
    state = result["state"]
    if state not in {"applied", "failed", "partially_failed", "recovery_needed", "stale"}:
        raise ValueError("Invalid deployment outcome")
    conn.execute(
        "UPDATE assistant_operations SET state=%s,result=%s,lease_token=NULL,lease_until=NULL,updated_at=%s WHERE operation_id=%s",
        (state, Jsonb(result), now, UUID(operation["operation_id"])),
    )
    conn.execute("UPDATE assistant_proposals SET state=%s WHERE proposal_id=%s", (state, row[3]))
    queue_task_reply(
        conn, config, row[2], "deploy-result-" + operation["operation_id"], result["text"], now
    )
    return {"accepted": True}
