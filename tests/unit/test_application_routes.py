import unittest
from unittest.mock import Mock
from job_watcher.infrastructure.amqp import declare_topology


class ApplicationRouteTests(unittest.TestCase):
    def test_feedback_has_a_durable_destination_before_confirmed_publication(self):
        channel = Mock()
        declare_topology(channel)
        feedback = [
            call.kwargs["queue"]
            for call in channel.queue_bind.call_args_list
            if call.kwargs["routing_key"] == "match.feedback.recorded"
        ]
        self.assertEqual(len(feedback), 1)
        self.assertTrue(
            any(
                call.kwargs.get("queue") == feedback[0] and call.kwargs.get("durable")
                for call in channel.queue_declare.call_args_list
            )
        )
