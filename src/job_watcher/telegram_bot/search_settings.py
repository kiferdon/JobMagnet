"""Owner search settings edited from the phone: profile activity and weight, location.

Every change stores one snapshot, publishes it to the matcher and redraws the
panel in place. Weights scale stored scores when vacancies are routed; the
location setting applies to vacancies evaluated after the change. Nothing is
rescored.
"""

from decimal import Decimal
import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from job_watcher.contracts.events import EventEnvelope
from job_watcher.contracts.search_settings import (
    WEIGHT_STEP,
    LocationSetting,
    OwnerSearchSettingsChanged,
    ProfileSetting,
    SearchSettings,
    country_name,
)
from job_watcher.infrastructure.outbox import enqueue_event

ROUTING_KEY = "owner.search-settings.changed"


def load_settings(conn, config, *, lock=False):
    row = conn.execute(
        "SELECT revision,payload FROM owner_search_settings WHERE owner_id=%s"
        + (" FOR UPDATE" if lock else ""),
        (config.owner_id,),
    ).fetchone()
    if row is None:
        return 0, SearchSettings()
    return row[0], SearchSettings.model_validate_json(json.dumps(row[1]))


def routing_weights(conn, config):
    """Weights of approved profiles the owner keeps active, for routing and display."""
    from .delivery_repository import approved_profile_versions

    _, settings = load_settings(conn, config)
    return settings.weights(list(approved_profile_versions(config)))


def save_settings(conn, config, settings, now):
    revision, _ = load_settings(conn, config, lock=True)
    revision += 1
    conn.execute(
        """INSERT INTO owner_search_settings(owner_id,revision,payload,updated_at)
        VALUES(%s,%s,%s,%s) ON CONFLICT(owner_id) DO UPDATE SET revision=EXCLUDED.revision,
        payload=EXCLUDED.payload,updated_at=EXCLUDED.updated_at""",
        (config.owner_id, revision, Jsonb(settings.model_dump(mode="json")), now),
    )
    change = OwnerSearchSettingsChanged(
        owner_id=config.owner_id, revision=revision, settings=settings, occurred_at=now
    )
    event_id = uuid4()
    enqueue_event(
        conn,
        ROUTING_KEY,
        EventEnvelope(
            event_id=event_id,
            schema_version=1,
            occurred_at=now,
            correlation_id=event_id,
            payload=change,
        ),
    )
    return revision


def profile_labels(conn, profile_ids):
    """Profile names as reported by recent assessments; profile contents stay in the
    matcher, so a profile without an assessment yet shows its ID."""
    rows = conn.execute(
        """SELECT r->>'profile_id',r->>'profile_name' FROM (SELECT payload FROM evaluations
        ORDER BY payload->>'discovered_at' DESC LIMIT 200) e,
        jsonb_array_elements(e.payload->'profile_results') r"""
    ).fetchall()
    labels = {}
    for ident, name in rows:
        if ident in profile_ids and name and ident not in labels:
            labels[ident] = " ".join(name.split())[:60]
    return {ident: labels.get(ident, ident) for ident in profile_ids}


def profiles_panel(conn, config):
    from .delivery_repository import approved_profile_versions

    _, settings = load_settings(conn, config)
    profiles = list(approved_profile_versions(config))
    labels = profile_labels(conn, profiles)
    lines = ["Search profiles", ""]
    rows = []
    for ident in profiles:
        setting = settings.profile(ident)
        state = f"weight {setting.weight:.1f}" if setting.active else "off"
        lines.append(("✅ " if setting.active else "⏸ ") + f"{labels[ident]} — {state}")
        rows.append(
            [
                {
                    "text": ("✅ " if setting.active else "⏸ ") + labels[ident],
                    "callback_data": f"s:pt:{ident}",
                }
            ]
        )
        if setting.active:
            rows.append(
                [
                    {"text": "−0.1", "callback_data": f"s:pw:{ident}:-"},
                    {"text": f"{setting.weight:.1f}", "callback_data": "s:noop"},
                    {"text": "+0.1", "callback_data": f"s:pw:{ident}:+"},
                ]
            )
    if not profiles:
        lines.append("No approved profiles are configured.")
    lines += [
        "",
        "Score used for alerts, digests and the dashboard = profile score × weight.",
        "A paused profile is ignored. Changes apply immediately; nothing is rescored.",
    ]
    return "\n".join(lines), {"inline_keyboard": [r for r in rows if _fits(r)]}


def location_panel(conn, config):
    _, settings = load_settings(conn, config)
    location = settings.location
    countries = list(config.location_countries)
    chosen = set(countries if location.onsite_countries is None else location.onsite_countries)
    lines = [
        "Location",
        "",
        "Mode: " + ("remote only" if location.remote_only else "remote + on-site/hybrid locations"),
    ]
    if not location.remote_only:
        lines.append(
            "On-site/hybrid: "
            + (", ".join(country_name(c) for c in countries if c in chosen) or "none")
        )
        lines.append(
            "Employer relocation elsewhere: " + ("yes" if location.employer_relocation else "no")
        )
    lines += [
        "",
        "Remote work stays limited by the shared work policy (allowed countries and regions).",
        "Applies to vacancies assessed from now on; earlier scores stay as they are.",
    ]
    rows = [
        [
            {
                "text": ("✓ " if location.remote_only else "") + "Remote only",
                "callback_data": "s:lm:r",
            },
            {
                "text": ("" if location.remote_only else "✓ ") + "Remote + locations",
                "callback_data": "s:lm:l",
            },
        ]
    ]
    if not location.remote_only:
        buttons = [
            {
                "text": ("✓ " if code in chosen else "") + country_name(code),
                "callback_data": f"s:lc:{code}",
            }
            for code in countries
        ]
        rows += [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
        rows.append(
            [
                {
                    "text": ("✓ " if location.employer_relocation else "") + "Employer relocation",
                    "callback_data": "s:lr",
                }
            ]
        )
    return "\n".join(lines), {"inline_keyboard": rows}


def _fits(row):
    return all(len(button["callback_data"].encode()) <= 64 for button in row)


def apply_callback(settings, data, config):
    """The changed settings and the panel to redraw, or (None, panel) for no change."""
    from .delivery_repository import approved_profile_versions

    parts = data.split(":")
    kind = parts[1] if len(parts) > 1 else ""
    profiles = dict(settings.profiles)
    location = settings.location
    if kind in {"pt", "pw"}:
        ident = parts[2] if len(parts) > 2 else ""
        if ident not in approved_profile_versions(config):
            return None, "profiles"
        current = settings.profile(ident)
        if kind == "pt":
            profiles[ident] = current.model_copy(update={"active": not current.active})
        elif len(parts) == 4 and parts[3] in {"-", "+"}:
            step = WEIGHT_STEP if parts[3] == "+" else -WEIGHT_STEP
            weight = min(Decimal("1"), max(Decimal("0"), current.weight + step))
            if weight == current.weight:
                return None, "profiles"
            profiles[ident] = ProfileSetting(active=current.active, weight=str(weight))
        else:
            return None, "profiles"
        changed = SearchSettings(profiles=profiles, location=location)
        return (changed if changed != settings else None), "profiles"
    if kind in {"lm", "lc", "lr"}:
        allowed = list(config.location_countries)
        if kind == "lm" and len(parts) == 3 and parts[2] in {"r", "l"}:
            location = location.model_copy(update={"remote_only": parts[2] == "r"})
        elif kind == "lc" and len(parts) == 3 and parts[2] in allowed:
            chosen = set(
                allowed if location.onsite_countries is None else location.onsite_countries
            )
            chosen ^= {parts[2]}
            location = LocationSetting(
                remote_only=location.remote_only,
                onsite_countries=None if chosen >= set(allowed) else sorted(chosen),
                employer_relocation=location.employer_relocation,
            )
        elif kind == "lr":
            location = location.model_copy(
                update={"employer_relocation": not location.employer_relocation}
            )
        else:
            return None, "location"
        changed = SearchSettings(profiles=profiles, location=location)
        return (changed if changed != settings else None), "location"
    return None, None


def handle_settings_callback(conn, update, config, now):
    from .control import binding_matches
    from .interaction_cleanup import interaction_lock

    data = update.callback_data or ""
    if not data.startswith("s:") or len(data.encode()) > 64:
        return False
    interaction_lock(conn)
    if not binding_matches(conn, config):
        return False
    accepted = conn.execute(
        "INSERT INTO bot_updates VALUES(%s,'callback',%s) ON CONFLICT DO NOTHING RETURNING update_id",
        (update.update_id, now),
    ).fetchone()
    if not accepted:
        return False
    _, settings = load_settings(conn, config, lock=True)
    changed, panel = apply_callback(settings, data, config)
    if changed is not None:
        save_settings(conn, config, changed, now)
    if panel is None:
        return True
    body, markup = (profiles_panel if panel == "profiles" else location_panel)(conn, config)
    target = (
        conn.execute(
            """SELECT part_id FROM outbound_parts WHERE telegram_message_id=%s
            AND destination_chat_id=%s AND notification_bot_id=%s AND purpose='control'
            AND operation='send' ORDER BY created_at DESC LIMIT 1""",
            (update.message_id, update.chat_id, config.notification_bot_id),
        ).fetchone()
        if update.message_id
        else None
    )
    conn.execute(
        """INSERT INTO outbound_parts(part_id,bot_update_id,purpose,part_index,destination_chat_id,
        notification_bot_id,body,origin_event_id,correlation_id,next_attempt_at,created_at,
        reply_markup,operation,target_part_id)
        VALUES(%s,%s,'control',0,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            uuid4(),
            update.update_id,
            update.chat_id,
            config.notification_bot_id,
            body,
            (origin := uuid4()),
            origin,
            now,
            now,
            Jsonb(markup),
            "edit" if target else "send",
            target[0] if target else None,
        ),
    )
    return True
