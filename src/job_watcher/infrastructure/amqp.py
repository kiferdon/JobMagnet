"""Durable event topology and a process-local confirmed publisher."""

from uuid import UUID

import pika

from job_watcher.config import BrokerSettings

EXCHANGE = "job_watcher.events"
QUEUES = {
    "job_watcher.feedback": "match.feedback.recorded",
    "application_writer.inputs": "application.draft.requested",
    "web_reader.enrichment": "publication.enrichment.requested",
    "telegram_reader.enriched": "publication.enriched",
    "matcher.publications": "publication.observed",
    "telegram_bot.evaluations": "vacancy.evaluated",
    "job_watcher.errors": "processing.failed",
}


def open_broker(settings: BrokerSettings):
    params = pika.URLParameters(settings.url.get_secret_value())
    params.socket_timeout = settings.connect_timeout_seconds
    params.stack_timeout = settings.connect_timeout_seconds + 5
    params.blocked_connection_timeout = settings.connect_timeout_seconds
    params.heartbeat = 30
    return pika.BlockingConnection(params)


def declare_topology(channel):
    channel.exchange_declare(exchange=EXCHANGE, exchange_type="topic", durable=True)
    for queue, route in QUEUES.items():
        channel.queue_declare(queue=queue, durable=True)
        channel.queue_bind(queue=queue, exchange=EXCHANGE, routing_key=route)
    channel.queue_bind(
        queue="matcher.publications", exchange=EXCHANGE, routing_key="vacancy.content.ready"
    )
    channel.queue_bind(
        queue="job_watcher.feedback",
        exchange=EXCHANGE,
        routing_key="vacancy.match-feedback.recorded",
    )
    channel.queue_bind(
        queue="matcher.publications",
        exchange=EXCHANGE,
        routing_key="vacancy.match-feedback.recorded",
    )
    for queue in ["matcher.publications", "application_writer.inputs"]:
        channel.queue_bind(queue=queue, exchange=EXCHANGE, routing_key="owner.preference.changed")
    channel.queue_bind(
        queue="matcher.publications", exchange=EXCHANGE, routing_key="owner.search-settings.changed"
    )
    channel.queue_bind(
        queue="telegram_bot.evaluations", exchange=EXCHANGE, routing_key="owner.preference.applied"
    )
    for queue, routes in {
        "web_reader.enrichment": [
            "vacancy.application-link.requested",
            "vacancy.description.requested",
            "custom.description.requested",
        ],
        "matcher.publications": ["vacancy.description.resolved", "health.report.requested"],
        "telegram_reader.enriched": ["telegram.reference.requested"],
        "application_writer.inputs": [
            "vacancy.content.ready",
            "vacancy.application-context.ready",
            "vacancy.processing.changed",
            "custom.description.resolved",
        ],
        "telegram_bot.evaluations": [
            "vacancy.processing.changed",
            "custom.description.resolved",
            "vacancy.feedback.interpreted",
            "vacancy.application-link.resolved",
            "vacancy.application-context.ready",
            "application.templates.ready",
            "application.draft.progress",
            "application.draft.completed",
            "application.draft.failed",
            "health.report.computed",
            "incident.telegram-scans.changed",
        ],
    }.items():
        for route in routes:
            channel.queue_bind(queue=queue, exchange=EXCHANGE, routing_key=route)


class Publisher:
    def __init__(self, settings: BrokerSettings):
        self.connection = open_broker(settings)
        self.channel = self.connection.channel()
        declare_topology(self.channel)
        self.channel.confirm_delivery()

    def publish(self, routing_key: str, body: bytes, message_id: UUID) -> None:
        self.channel.basic_publish(
            exchange=EXCHANGE,
            routing_key=routing_key,
            body=body,
            mandatory=True,
            properties=pika.BasicProperties(
                delivery_mode=2, content_type="application/json", message_id=str(message_id)
            ),
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self.connection.is_open:
            self.connection.close()
