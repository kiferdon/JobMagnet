"""Matcher-owned global/profile rules and evaluation revision vectors."""

from job_watcher.domain.owner_preferences import apply_preference_snapshot


def apply_matching_preference(conn, change, config, now):
    from .semantic_repository import _lock, schedule_recheck

    _lock(conn)
    reject = None
    if not config.codex or not config.codex.enabled:
        reject = "semantic_matching_required"
    if change.preference.scope == "profile" and change.preference.target not in {
        p.id for p in config.profiles if p.enabled
    }:
        reject = "unknown_profile"
    changed = apply_preference_snapshot(
        conn, change, config.owner_id, "matching", now, reject=reject
    )
    if changed:
        schedule_recheck(conn)
    return changed


def matching_preference_snapshot(conn, profiles):
    ids = {p.id for p in profiles if p.enabled}
    rows = conn.execute(
        "SELECT scope_key,revision FROM owner_preference_heads ORDER BY scope_key"
    ).fetchall()
    return {
        key: revision
        for key, revision in rows
        if key == "matching:global" or key.removeprefix("matching:profile:") in ids
    }


def matching_rules(conn, profiles):
    ids = {p.id for p in profiles if p.enabled}
    rows = conn.execute(
        "SELECT scope_key,revision,payload FROM owner_preference_heads ORDER BY scope_key"
    ).fetchall()
    values = []
    for key, revision, payload in rows:
        allowed = ids if key == "matching:global" else ids & {payload["preference"]["target"]}
        if not allowed:
            continue
        values.extend(
            dict(
                rule_id="owner:" + rule["action_id"],
                revision=revision,
                mode=rule["mode"],
                condition=rule["text"],
                profile_ids=sorted(allowed),
            )
            for rule in payload["rules"]
        )
    return values
