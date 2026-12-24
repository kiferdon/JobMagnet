"""Real local HTTP boundaries for retained Bot API connections; synthetic only."""

from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from threading import Thread
import unittest


class TransportTests(unittest.TestCase):
    def setUp(self):
        owner = self
        self.connections = set()
        self.accepted = []
        self.drop = False
        self.close_response = False
        self.large = False
        self.status = 200

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                owner.connections.add(self.client_address)
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.endswith("/sendMessage"):
                    owner.accepted.append(json.loads(body))
                    if owner.drop:
                        self.connection.shutdown(socket.SHUT_RDWR)
                        self.connection.close()
                        return
                    value = {"message_id": 42, "chat": {"id": 123456, "type": "private"}}
                else:
                    value = {"id": 987654, "is_bot": True}
                data = (
                    (b"x" * (1024 * 1024 + 2))
                    if owner.large
                    else json.dumps(
                        {"ok": owner.status == 200, "result": value, "error_code": owner.status}
                    ).encode()
                )
                self.send_response(owner.status)
                self.send_header("Content-Length", str(len(data)))
                if owner.close_response:
                    self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.server.shutdown)

    def client(self, **kwargs):
        from job_watcher.telegram_bot.api import BotApiClient
        from job_watcher.telegram_bot.http_transport import PersistentHttpTransport

        transport = PersistentHttpTransport(
            connection_factory=lambda host, timeout: HTTPConnection(
                "127.0.0.1", self.server.server_port, timeout=timeout
            ),
            **kwargs,
        )
        self.addCleanup(transport.close)
        return BotApiClient("987654:synthetic-secret-not-real", transport=transport), transport

    def test_sequential_identity_and_send_use_one_connection(self):
        client, transport = self.client()
        for _ in range(6):
            self.assertEqual(client.get_me().id, 987654)
        self.assertEqual(client.send_message(123456, "synthetic").message_id, 42)
        self.assertEqual(len(self.connections), 1)
        self.assertEqual(transport.statistics()["requests"], 7)
        self.assertEqual(transport.statistics()["connections"], 1)

    def test_accepted_then_dropped_send_is_not_silently_repeated(self):
        from job_watcher.telegram_bot.api import BotApiError

        client, _ = self.client()
        client.get_me()
        self.drop = True
        with self.assertRaises(BotApiError) as raised:
            client.send_message(123456, "synthetic")
        self.assertEqual(raised.exception.kind, "uncertain")
        self.assertEqual(len(self.accepted), 1)
        self.drop = False
        self.assertEqual(client.get_me().id, 987654)
        self.assertEqual(len(self.connections), 2)

    def test_server_close_and_idle_expiry_create_fresh_connections(self):
        tick = [0]
        client, _ = self.client(clock=lambda: tick[0])
        self.close_response = True
        client.get_me()
        self.close_response = False
        client.get_me()
        self.assertEqual(len(self.connections), 2)
        tick[0] = 30
        client.get_me()
        self.assertEqual(len(self.connections), 3)

    def test_large_response_is_bounded_and_connection_discarded(self):
        from job_watcher.telegram_bot.api import BotApiError

        client, _ = self.client()
        self.large = True
        with self.assertRaises(BotApiError) as raised:
            client.get_me()
        self.assertEqual(raised.exception.code, "oversize_response")
        self.large = False
        client.get_me()
        self.assertEqual(len(self.connections), 2)

    def test_http_error_status_remains_an_api_failure(self):
        from job_watcher.telegram_bot.api import BotApiError

        client, _ = self.client()
        self.status = 401
        with self.assertRaises(BotApiError) as raised:
            client.get_me()
        self.assertEqual(raised.exception.code, "unauthorized")

    def test_tls_handshake_failure_has_safe_reason_and_uncertain_write(self):
        from job_watcher.telegram_bot.api import BotApiClient, BotApiError

        def fail(*args, **kwargs):
            raise TimeoutError("TLS handshake timed out secret synthetic-string")

        client = BotApiClient("987654:synthetic-secret-not-real", transport=fail)
        with self.assertRaises(BotApiError) as raised:
            client.send_message(123456, "synthetic")
        self.assertEqual(raised.exception.reason, "tls_handshake_timeout")
        self.assertNotIn("synthetic", str(raised.exception))
        self.assertEqual(raised.exception.kind, "uncertain")
