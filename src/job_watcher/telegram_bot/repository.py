"""Owner-filtered inspection of the service-owned terminal sink."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True)
class LocalMessage:
    delivery_id: UUID
    vacancy_id: UUID
    vacancy_version: int
    owner_id: str
    body: str
    committed_at: datetime


def list_local_messages(conn, owner_id: str) -> list[LocalMessage]:
    rows = conn.execute(
        """SELECT d.delivery_id,d.vacancy_id,d.vacancy_version,d.owner_id,m.body,d.committed_at
        FROM deliveries d JOIN local_messages m USING (delivery_id)
        WHERE d.owner_id=%s ORDER BY d.committed_at,d.delivery_id""",
        (owner_id,),
    ).fetchall()
    return [LocalMessage(*row) for row in rows]
