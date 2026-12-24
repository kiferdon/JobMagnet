"""Writer-owned presentation defaults; never add or alter candidate evidence."""

from job_watcher.domain.owner_preferences import apply_preference_snapshot


def apply_cv_preference(conn, change, config, now):
    return apply_preference_snapshot(conn, change, config.owner_id, "cv", now)


def cv_preference_snapshot(conn, owner_id, template_id, request_id):
    keys = ["cv:global", "cv:template:" + template_id, "cv:request:" + str(request_id)]
    rows = dict(
        (key, (revision, payload))
        for key, revision, payload in conn.execute(
            "SELECT scope_key,revision,payload FROM owner_preference_heads WHERE owner_id=%s AND scope_key=ANY(%s)",
            (owner_id, keys),
        ).fetchall()
    )
    revisions = {}
    rules = []
    for key in keys:
        if key not in rows:
            continue
        revision, payload = rows[key]
        revisions[key] = revision
        rules.extend(
            {"id": rule["action_id"], "scope": payload["preference"]["scope"], "text": rule["text"]}
            for rule in payload["rules"]
        )
    return {"revisions": revisions, "rules": rules}
