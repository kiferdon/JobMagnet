"""Telegram documents use bounded multipart bodies and safe reply fallbacks."""

from io import BytesIO
import json
import unittest
from job_watcher.telegram_bot.api import BotApiClient


class DocumentApiTests(unittest.TestCase):
    def test_document_is_multipart_with_filename_reply_and_keyboard(self):
        calls = []

        def transport(request, timeout):
            calls.append(request)
            return BytesIO(
                json.dumps(
                    {"ok": True, "result": {"message_id": 7, "chat": {"id": 42, "type": "private"}}}
                ).encode()
            )

        client = BotApiClient("synthetic", transport=transport)
        result = client.send_document(
            42,
            b"%PDF-test",
            "CV_en_v1.pdf",
            caption="Company — C++ / en / revision 1",
            reply_to_message_id=5,
            reply_markup={"inline_keyboard": []},
        )
        self.assertEqual(result.message_id, 7)
        request = calls[0]
        self.assertIn("multipart/form-data", request.get_header("Content-type"))
        self.assertIn(b'filename="CV_en_v1.pdf"', request.data)
        self.assertIn(b"%PDF-test", request.data)
        self.assertIn(b"allow_sending_without_reply", request.data)
        for unsafe in ("../private.pdf", 'a".pdf', "a\r\nb.pdf", ".hidden.pdf", " a.pdf"):
            with self.subTest(filename=unsafe), self.assertRaises(ValueError):
                client.send_document(42, b"a", unsafe)
        client.send_document(42, b"%PDF-test", "Алекс Пример Senior C# & Go Developer.pdf")
        self.assertIn(
            'filename="Алекс Пример Senior C# & Go Developer.pdf"'.encode(), calls[-1].data
        )

    def test_deleted_edit_anchor_falls_back_and_missing_reply_reuses_same_bytes(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from job_watcher.telegram_bot.api import BotApiError, SendResult
        from job_watcher.telegram_bot.delivery import perform_outbound

        client = Mock()
        client.edit_message.side_effect = BotApiError("message_uneditable", "permanent")
        client.send_message.return_value = SendResult(8)
        claim = SimpleNamespace(
            parse_mode=None,
            reply_markup=None,
            operation="edit",
            target_message_id=5,
            destination=42,
            body="Company — role",
        )
        self.assertEqual(perform_outbound(claim, client, None).message_id, 8)
        client.send_message.assert_called_once_with(42, "Company — role")

    def test_multipart_socket_send_retries_only_explicit_missing_reply_rejection(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        from urllib.request import Request, urlopen
        from types import SimpleNamespace
        from uuid import uuid4
        from hashlib import sha256
        from unittest.mock import Mock
        from datetime import UTC, datetime
        from job_watcher.contracts.applications import ArtifactMetadata
        from job_watcher.telegram_bot.delivery import perform_outbound

        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                received.append(data)
                value = (
                    {
                        "ok": False,
                        "error_code": 400,
                        "description": "Bad Request: reply message not found",
                    }
                    if len(received) == 1
                    else {
                        "ok": True,
                        "result": {"message_id": 99, "chat": {"id": 42, "type": "private"}},
                    }
                )
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(value).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def transport(request, timeout):
            return urlopen(
                Request(
                    f"http://127.0.0.1:{server.server_port}/sendDocument",
                    data=request.data,
                    headers=dict(request.header_items()),
                ),
                timeout=timeout,
            )

        client = BotApiClient("synthetic", transport=transport)
        item = ArtifactMetadata(
            artifact_id=uuid4(),
            owner_id="42",
            job_id=uuid4(),
            kind="pdf",
            sha256=sha256(b"%PDF-test").hexdigest(),
            size_bytes=9,
            filename="CV.pdf",
            created_at=datetime.now(UTC),
        )
        claim = SimpleNamespace(
            parse_mode=None,
            reply_markup=None,
            operation="document",
            reply_to_message_id=5,
            destination=42,
            body="Company — C++",
            artifact=item.model_dump(mode="json"),
        )
        artifacts = Mock()
        artifacts.download.return_value = b"%PDF-test"
        self.assertEqual(
            perform_outbound(
                claim, client, SimpleNamespace(owner_id="42"), artifacts=artifacts
            ).message_id,
            99,
        )
        self.assertEqual(len(received), 2)
        self.assertTrue(all(b"%PDF-test" in data for data in received))
        self.assertNotIn(b"reply_parameters", received[1])
        artifacts.download.assert_called_once()
