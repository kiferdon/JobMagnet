"""Matcher copy of the owner's search settings published by the bot.

Profile activity and weights only rank stored scores (dashboard feed, statistics).
The location setting narrows each profile's shared work_options criterion for
vacancies assessed after the change; existing assessments are kept and nothing
is rescored. Location is therefore judged once: a mismatch rejects the vacancy
(eligibility failed) but keeps its professional-fit score, and an unclear
location makes eligibility unknown (digest only, no instant alert).
"""

import json

from psycopg.types.json import Jsonb

from job_watcher.contracts.search_settings import SearchSettings, location_narrowing

LOCATION_RULE_ID = "owner:location"
LOCATION_MODE = "work_options"


def store_search_settings(conn, change, owner_id):
    if owner_id is not None and change.owner_id != owner_id:
        return False
    row = conn.execute(
        """INSERT INTO owner_search_settings(owner_id,revision,payload,received_at)
        VALUES(%s,%s,%s,%s) ON CONFLICT(owner_id) DO UPDATE SET revision=EXCLUDED.revision,
        payload=EXCLUDED.payload,received_at=EXCLUDED.received_at
        WHERE owner_search_settings.revision<EXCLUDED.revision RETURNING owner_id""",
        (
            change.owner_id,
            change.revision,
            Jsonb(change.settings.model_dump(mode="json")),
            change.occurred_at,
        ),
    ).fetchone()
    if row is not None:
        _reconcile(conn)
    return row is not None


def _reconcile(conn):
    """Queued jobs keyed to the old setting are superseded at claim; requeue such
    vacancies with the new setting without rescoring existing assessments."""
    from .semantic_repository import schedule_recheck

    schedule_recheck(conn, refresh_policy=False)


def current_search_settings(conn):
    """The single owner's newest settings and revision; defaults before any change."""
    row = conn.execute(
        "SELECT revision,payload FROM owner_search_settings ORDER BY revision DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return 0, SearchSettings()
    return row[0], SearchSettings.model_validate_json(json.dumps(row[1]))


def profile_weights(conn, profiles):
    """Weights for enabled profiles the owner keeps active."""
    _, settings = current_search_settings(conn)
    return settings.weights([p.id for p in profiles if p.enabled])


def location_rules(conn, profiles):
    """The owner's location setting as work_options narrowings per profile group.

    They travel with the feedback rules so cache keys and prompts see the current
    revision, but the semantic layer folds them into each profile's work_options
    criterion: location is judged once, never as a separate rule.
    """
    revision, settings = current_search_settings(conn)
    scoped = {}
    for profile in profiles:
        if not profile.enabled:
            continue
        work = next((r for r in profile.required if r.field == "work_options"), None)
        if work is None:
            continue
        narrowing = location_narrowing(settings.location, work.operand.allowed_countries)
        if narrowing:
            key = json.dumps(narrowing, sort_keys=True)
            scoped.setdefault(key, []).append(profile.id)
    return [
        dict(
            rule_id=LOCATION_RULE_ID if len(scoped) == 1 else f"{LOCATION_RULE_ID}:{index}",
            revision=revision,
            mode=LOCATION_MODE,
            work_options=json.loads(key),
            profile_ids=sorted(ids),
        )
        for index, (key, ids) in enumerate(sorted(scoped.items()))
    ]
