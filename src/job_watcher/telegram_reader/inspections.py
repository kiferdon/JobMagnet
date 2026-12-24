"""Metadata-only source inspection performed by the existing authorized reader."""

from datetime import timedelta
from psycopg.types.json import Jsonb


def request_inspection(conn, address, now):
    from job_watcher.config_live import LiveSource

    LiveSource(id="inspect", address=address)
    row = conn.execute(
        "SELECT checked_at,result FROM source_inspections WHERE address=%s", (address,)
    ).fetchone()
    if row and row[0] and row[0] > now - timedelta(minutes=5):
        return row[1]
    conn.execute(
        "INSERT INTO source_inspections(address,requested_at) VALUES(%s,%s) ON CONFLICT(address) DO UPDATE SET requested_at=EXCLUDED.requested_at,checked_at=NULL,result=NULL",
        (address, now),
    )
    return {"pending": True, "address": address}


async def inspect_pending(settings, client, now):
    from job_watcher.infrastructure.database import transaction
    from .client import SourceError

    with transaction(settings.database) as conn:
        row = conn.execute(
            "SELECT address,requested_at FROM source_inspections WHERE checked_at IS NULL ORDER BY requested_at LIMIT 1"
        ).fetchone()
    if not row:
        return
    address, requested = row
    try:
        peer = await client.inspect_source(address)
        result = {"address": address, "accessible": True, "peer_id": peer, "metadata_only": True}
    except SourceError as error:
        result = {
            "address": address,
            "accessible": False,
            "error_code": error.code,
            "metadata_only": True,
        }
    with transaction(settings.database) as conn:
        conn.execute(
            "UPDATE source_inspections SET checked_at=%s,result=%s WHERE address=%s AND requested_at=%s",
            (now, Jsonb(result), address, requested),
        )
