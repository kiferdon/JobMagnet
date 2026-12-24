"""History catch-up independent of transient library update positions."""

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta

from job_watcher.infrastructure.database import transaction
from .client import SourceError, allowed_source
from .live_repository import (
    initialize_source,
    persist_history_page,
    NeedsRefetch,
    persist_message_or_quarantine,
)


def source_config(settings, source_id):
    source = next((s for s in settings.config.sources if s.id == source_id), None)
    if (
        source is None
        or not source.enabled
        or not source.collection_reviewed
        or source.peer_id is None
    ):
        raise ValueError("source is not ready for collection")
    return source


async def scan_source(settings, client, source_id, now):
    source = source_config(settings, source_id)
    with transaction(settings.database) as conn:
        # A placeholder allows a first-connection FloodWait to remain durable.
        conn.execute(
            """INSERT INTO telegram_source_state
            (source_id,peer_id,baseline_id,history_cursor,initialized) VALUES (%s,%s,0,0,false)
            ON CONFLICT (source_id) DO NOTHING""",
            (source.id, source.peer_id),
        )
        state = conn.execute(
            """SELECT peer_id,history_cursor,next_retry_at,initialized
            FROM telegram_source_state WHERE source_id=%s""",
            (source_id,),
        ).fetchone()
    if state[0] != source.peer_id:
        raise SourceError("peer_changed", terminal=True)
    if state[2] is not None and state[2] > now:
        return 0
    upper = await client.latest_message_id(source.peer_id)
    if not state[3]:
        with transaction(settings.database) as conn:
            initialize_source(conn, source, upper, now)
        return 0
    created = 0
    if upper > state[1]:
        async for page in client.iter_history(
            source.peer_id, state[1], upper, settings.config.reader_limits.page_size
        ):
            if not page:
                continue
            with transaction(settings.database) as conn:
                created += persist_history_page(
                    conn, source_id, page, max(m.id for m in page), now, authoritative=True
                )
    with transaction(settings.database) as conn:
        persist_history_page(conn, source_id, [], max(upper, state[1]), now)
    return created


async def reconcile_edits(settings, client, source_id, now):
    source = source_config(settings, source_id)
    limits = settings.config.reader_limits
    with transaction(settings.database) as conn:
        state = conn.execute(
            """SELECT last_edit_scan_at,next_retry_at FROM telegram_source_state
            WHERE source_id=%s""",
            (source_id,),
        ).fetchone()
        if state is None or (state[1] is not None and state[1] > now):
            return
        if state[0] and (now - state[0]).total_seconds() < limits.edit_scan_interval_seconds:
            return
        ids = [
            int(row[0])
            for row in conn.execute(
                """SELECT external_id FROM telegram_message_state
            WHERE source_id=%s AND (published_at IS NULL OR published_at >= %s)
            ORDER BY external_id""",
                (source_id, now - timedelta(hours=limits.edit_window_hours)),
            ).fetchall()
        ]
    for offset in range(0, len(ids), limits.page_size):
        messages = await client.get_messages(
            source.peer_id, ids[offset : offset + limits.page_size]
        )
        with transaction(settings.database) as conn:
            requested = set(ids[offset : offset + limits.page_size])
            if any(m.id not in requested or m.peer_id != source.peer_id for m in messages):
                raise SourceError("unexpected_edit_target", terminal=True)
            missing = requested - {m.id for m in messages}
            if missing:
                conn.execute(
                    "UPDATE telegram_message_state SET unavailable=true,last_checked_at=%s WHERE source_id=%s AND external_id=ANY(%s)",
                    (now, source_id, [str(i) for i in missing]),
                )
            for message in messages:
                persist_message_or_quarantine(conn, source_id, message, now, authoritative=True)
    with transaction(settings.database) as conn:
        conn.execute(
            "UPDATE telegram_source_state SET last_edit_scan_at=%s WHERE source_id=%s",
            (now, source_id),
        )


def persist_cooldown(settings, error, now):
    with transaction(settings.database) as conn:
        conn.execute(
            """INSERT INTO reader_cooldown(retry_at,wait_seconds,premium) VALUES (%s,%s,%s)
            ON CONFLICT(singleton) DO UPDATE SET retry_at=EXCLUDED.retry_at,
                wait_seconds=EXCLUDED.wait_seconds,premium=EXCLUDED.premium
            WHERE EXCLUDED.retry_at >= reader_cooldown.retry_at""",
            (now + timedelta(seconds=error.retry_after), error.retry_after, error.premium),
        )


def persist_source_failure(settings, source, error, now):
    with transaction(settings.database) as conn:
        conn.execute(
            """INSERT INTO telegram_source_state
            (source_id,peer_id,baseline_id,history_cursor,initialized) VALUES (%s,%s,0,0,false)
            ON CONFLICT (source_id) DO NOTHING""",
            (source.id, source.peer_id),
        )
        failures = (
            conn.execute(
                """SELECT consecutive_failures FROM telegram_source_state
            WHERE source_id=%s FOR UPDATE""",
                (source.id,),
            ).fetchone()[0]
            + 1
        )
        delay = (
            error.retry_after
            if error.code == "flood_wait"
            else max(error.retry_after, min(300, 2 ** min(failures, 8)))
        )
        conn.execute(
            """UPDATE telegram_source_state SET consecutive_failures=%s,
            next_retry_at=%s,last_error_code=%s WHERE source_id=%s""",
            (failures, now + timedelta(seconds=delay), error.code, source.id),
        )


async def ingest_update(settings, client, message, now):
    source = allowed_source(settings.config, message.peer_id)
    if source is None:
        return
    with transaction(settings.database) as conn:
        initialized = conn.execute(
            "SELECT initialized FROM telegram_source_state WHERE source_id=%s", (source.id,)
        ).fetchone()
        if not initialized or not initialized[0]:
            return
        try:
            with conn.transaction():
                persist_message_or_quarantine(conn, source.id, message, now)
            return
        except NeedsRefetch:
            pass
    try:
        authoritative = await client.get_messages(source.peer_id, [message.id])
    except SourceError as error:
        if error.code != "flood_wait":
            raise
        # The periodic edit scan will refetch this ambiguous revision.
        return
    with transaction(settings.database) as conn:
        for current in authoritative:
            persist_message_or_quarantine(conn, source.id, current, now, authoritative=True)


async def run_reader(settings, client, stop):
    if not settings.config.reader_enabled:
        return
    await client.connect()
    sources = deque(source for source in settings.config.sources if source.enabled)
    for source in sources:
        source_config(settings, source.id)

    async def receive():
        async for message in client.incoming_updates():
            if stop.is_set():
                return
            await ingest_update(settings, client, message, datetime.now(UTC))

    receiver = asyncio.create_task(receive())
    from job_watcher.infrastructure.reporting import ActivityReporter

    due = {}
    resolved = set()
    health = {source.id: ActivityReporter(settings.service, "source_scan") for source in sources}
    source_indices = {source.id: index for index, source in enumerate(sources, start=1)}
    try:
        while not stop.is_set():
            if receiver.done():
                await receiver
                raise SourceError("update_stream_stopped")
            now = datetime.now(UTC)
            if remaining := client.cooldown_seconds():
                await asyncio.sleep(min(1, remaining))
                continue
            from .inspections import inspect_pending
            from .references import resolve_pending

            for _ in range(len(sources)):
                source = sources[0]
                sources.rotate(-1)
                if due.get(source.id, now) > now:
                    continue
                with transaction(settings.database) as conn:
                    retry = conn.execute(
                        "SELECT next_retry_at FROM telegram_source_state WHERE source_id=%s",
                        (source.id,),
                    ).fetchone()
                if retry and retry[0] and retry[0] > now:
                    continue
                try:
                    if source.id not in resolved:
                        await client.resolve_source(source.address)
                        resolved.add(source.id)
                    scan_started = datetime.now(UTC)
                    await scan_source(settings, client, source.id, scan_started)
                    await reconcile_edits(settings, client, source.id, scan_started)
                    health[source.id].success(
                        sources_scanned=1, source_index=source_indices[source.id]
                    )
                except SourceError as error:
                    health[source.id].failure(error)
                    if error.terminal:
                        raise
                    if not error.cooling_down:
                        persist_source_failure(settings, source, error, datetime.now(UTC))
                    if error.code == "flood_wait":
                        break
                due[source.id] = datetime.now(UTC) + timedelta(
                    seconds=settings.config.reader_limits.catchup_interval_seconds
                )
            if not client.cooldown_seconds():
                await inspect_pending(settings, client, datetime.now(UTC))
            if not client.cooldown_seconds():
                await resolve_pending(settings, client, datetime.now(UTC))
            await asyncio.sleep(0.2)
    finally:
        receiver.cancel()
        try:
            await receiver
        except asyncio.CancelledError:
            pass
