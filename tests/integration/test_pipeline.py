import json
import os
import time
from datetime import UTC, datetime

from job_watcher.config import BrokerSettings
from job_watcher.infrastructure.amqp import Publisher, declare_topology, open_broker
from job_watcher.infrastructure.consumer import accept_message
from job_watcher.infrastructure.jobs import run_job_once
from job_watcher.infrastructure.outbox import relay_once
from job_watcher.matcher.processor import MatcherProcessor
from job_watcher.telegram_bot.processor import NotificationProcessor
from job_watcher.telegram_bot.repository import list_local_messages
from job_watcher.telegram_reader.adapter import submit_fixture
from tests.helpers import make_publication
from tests.integration.support import ServiceCase


class BrokerCase(ServiceCase):
    def setUp(self):
        super().setUp()
        url = os.environ.get("JOB_WATCHER_TEST_BROKER_URL")
        if not url or os.environ.get("JOB_WATCHER_TEST_ISOLATED") != "1":
            self.skipTest("requires an explicitly isolated real RabbitMQ test instance")
        self.broker = BrokerSettings(url=url)
        with open_broker(self.broker) as connection:
            channel = connection.channel()
            declare_topology(channel)
            for queue in ["matcher.publications", "telegram_bot.evaluations", "job_watcher.errors"]:
                channel.queue_purge(queue)
        self.matcher_settings = self.settings("matcher")
        self.bot_settings = self.settings("telegram_bot")

    def clock(self):
        return datetime.now(UTC)

    def consume_one(self, service, queue, ack=None):
        settings = self.settings(service)
        with open_broker(self.broker) as connection:
            channel = connection.channel()
            method, _, body = channel.basic_get(queue, auto_ack=False)
            if method is None:
                return False
            accept_message(
                settings,
                method.routing_key,
                body,
                ack or (lambda: channel.basic_ack(method.delivery_tag)),
            )
        return True

    def pump(self):
        worked = 0
        with Publisher(self.broker) as publisher:
            for service in ["telegram_reader", "web_reader", "matcher"]:
                worked += relay_once(self.settings(service), publisher, self.clock())
        worked += self.consume_one("matcher", "matcher.publications")
        worked += run_job_once(
            self.matcher_settings,
            MatcherProcessor(self.matcher_settings.config.profiles).handle,
            self.clock,
        )
        worked += self.consume_one("telegram_bot", "telegram_bot.evaluations")
        worked += run_job_once(
            self.bot_settings, NotificationProcessor("synthetic-owner").handle, self.clock
        )
        return worked

    def wait_for_idle(self, deadline_seconds=20):
        deadline = time.monotonic() + deadline_seconds
        idle = 0
        while time.monotonic() < deadline:
            if self.pump():
                idle = 0
            else:
                idle += 1
                if idle == 3:
                    return
                time.sleep(0.05)
        self.fail("pipeline did not drain within the deadline")


class PipelineTests(BrokerCase):
    def test_synthetic_publication_reaches_one_explained_local_message(self):
        settings = self.settings("telegram_reader")
        submit_fixture(settings, make_publication())
        submit_fixture(settings, make_publication())
        self.wait_for_idle()
        with self.role_connection("telegram_bot") as conn:
            messages = list_local_messages(conn, "synthetic-owner")
            self.assertEqual(len(messages), 1)
            self.assertIn("Remote C++", messages[0].body)
            self.assertIn("skills", messages[0].body)
        with self.role_connection("matcher") as conn:
            result = conn.execute("SELECT result FROM results").fetchone()[0]
            self.assertEqual(result["category"], "strong")
            self.assertEqual(result["profile_version"], 1)
        for service in ["telegram_reader", "matcher", "telegram_bot"]:
            with self.role_connection(service) as conn:
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM jobs WHERE state='failed'").fetchone()[0], 0
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT count(*) FROM outbox WHERE published_at IS NULL"
                    ).fetchone()[0],
                    0,
                )

    def test_cross_source_duplicate_and_potential_edit(self):
        from job_watcher.web_reader.adapter import submit_fixture as submit_web

        settings = self.settings("telegram_reader")
        submit_fixture(settings, make_publication(facts={"skills": ["C++"]}))
        self.wait_for_idle()
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(len(list_local_messages(conn, "synthetic-owner")), 0)
        submit_fixture(settings, make_publication(source_revision=2))
        submit_web(self.settings("web_reader"), make_publication(source_id="sample-web"))
        self.wait_for_idle()
        with self.role_connection("telegram_bot") as conn:
            self.assertEqual(len(list_local_messages(conn, "synthetic-owner")), 1)
        with self.role_connection("matcher") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM vacancies").fetchone()[0], 1)
            categories = [
                json.loads(row[0])["category"] if isinstance(row[0], str) else row[0]["category"]
                for row in conn.execute("SELECT result FROM results ORDER BY vacancy_version")
            ]
            self.assertEqual(categories, ["potential", "strong"])
