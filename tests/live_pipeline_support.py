"""Acceptance driver uses production consumers/workers and isolated infrastructure."""

import time

from job_watcher.infrastructure.amqp import Publisher, open_broker
from job_watcher.infrastructure.consumer import accept_message
from job_watcher.infrastructure.database import transaction
from job_watcher.infrastructure.jobs import run_job_once
from job_watcher.infrastructure.outbox import relay_once


class LivePipelineDriver:
    def __init__(self, settings, clock):
        self.settings = settings
        self.clock = clock

    def consume(self, service, queue):
        settings = self.settings[service]
        with open_broker(settings.broker) as connection:
            channel = connection.channel()
            method, _, body = channel.basic_get(queue, auto_ack=False)
            if method is None:
                return False
            accept_message(
                settings, method.routing_key, body, lambda: channel.basic_ack(method.delivery_tag)
            )
            return True

    def pump(self, client=None):
        from job_watcher.infrastructure.runtime import make_handler
        from job_watcher.telegram_bot.delivery import send_once

        worked = 0
        broker = self.settings["matcher"].broker
        with Publisher(broker) as publisher:
            for settings in self.settings.values():
                worked += relay_once(settings, publisher, self.clock())
        worked += self.consume("matcher", "matcher.publications")
        worked += run_job_once(
            self.settings["matcher"], make_handler(self.settings["matcher"]), self.clock
        )
        worked += self.consume("telegram_bot", "telegram_bot.evaluations")
        worked += run_job_once(
            self.settings["telegram_bot"], make_handler(self.settings["telegram_bot"]), self.clock
        )
        if client is not None:
            worked += send_once(self.settings["telegram_bot"], client, self.clock)
        return worked

    def unfinished(self, client):
        count = 0
        for service, settings in self.settings.items():
            with transaction(settings.database) as conn:
                count += conn.execute(
                    "SELECT count(*) FROM outbox WHERE published_at IS NULL"
                ).fetchone()[0]
                count += conn.execute(
                    "SELECT count(*) FROM jobs WHERE state IN ('pending','processing')"
                ).fetchone()[0]
                if conn.execute("SELECT count(*) FROM jobs WHERE state='failed'").fetchone()[0]:
                    raise RuntimeError("acceptance contains failed durable jobs")
                if service == "telegram_bot" and client is not None:
                    count += conn.execute(
                        "SELECT count(*) FROM outbound_parts WHERE state IN ('pending','sending','uncertain')"
                    ).fetchone()[0]
        return count

    def drain(self, client=None):
        idle = 0
        for _ in range(200):
            worked = self.pump(client)
            if not worked and not self.unfinished(client):
                idle += 1
                if idle == 3:
                    return
            else:
                idle = 0
            time.sleep(0.01)
        raise RuntimeError("live acceptance did not converge")
