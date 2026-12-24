"""Acknowledge broker messages only after the inbox transaction commits."""

from .database import transaction
from .inbox import persist_input


def accept_message(settings, routing_key: str, body: bytes, ack) -> None:
    with transaction(settings.database) as conn:
        persist_input(conn, settings.service, routing_key, body)
    ack()
