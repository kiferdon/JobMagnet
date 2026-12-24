"""Private artifact HTTP serves authorized files and never arbitrary paths."""

from pathlib import Path
import tempfile
from threading import Thread
import unittest
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from uuid import uuid4

from job_watcher.application_writer.artifacts import ArtifactStore
from job_watcher.application_writer.artifact_http import artifact_server


class ArtifactHttpTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = ArtifactStore(Path(self.directory.name) / "objects")
        self.job = uuid4()
        self.item = self.store.put("42", self.job, "pdf", b"%PDF-test", filename="resume.pdf")
        self.server = artifact_server(("127.0.0.1", 0), self.store, "reader-token", "worker-token")
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/artifacts/{self.item.artifact_id}"

    def request(self, token="reader-token", owner="42", job=None, **kwargs):
        return Request(
            self.url,
            headers={
                "Authorization": "Bearer " + token,
                "X-Owner-ID": owner,
                "X-Job-ID": str(job or self.job),
            },
            **kwargs,
        )

    def test_authorized_document_is_returned_with_its_checksum(self):
        with urlopen(self.request(), timeout=2) as response:
            self.assertEqual(response.read(), b"%PDF-test")
            self.assertEqual(response.headers["X-Content-SHA256"], self.item.sha256)
            self.assertEqual(response.headers["Content-Type"], "application/pdf")

    def test_bad_auth_wrong_owner_and_path_traversal_are_rejected(self):
        for request in (
            self.request(token="wrong"),
            self.request(owner="43"),
            self.request(job=uuid4()),
            Request(
                self.url + "/../../etc/passwd", headers={"Authorization": "Bearer reader-token"}
            ),
        ):
            with self.subTest(request=request.full_url), self.assertRaises(HTTPError) as caught:
                urlopen(request, timeout=2)
            caught.exception.close()

    def test_bot_credential_cannot_read_template_sources_or_upload_artifacts(self):
        item = self.store.put(
            "42", self.job, "template", b"private-template", filename="template.zip"
        )
        original = self.url
        self.url = original.rsplit("/", 1)[0] + "/" + str(item.artifact_id)
        with self.assertRaises(HTTPError) as caught:
            urlopen(self.request(), timeout=2)
        caught.exception.close()
        with self.assertRaises(HTTPError) as caught:
            urlopen(self.request(method="POST", data=b"forged"), timeout=2)
        caught.exception.close()

    def test_non_ascii_authentication_is_rejected_cleanly(self):
        with self.assertRaises(HTTPError) as caught:
            urlopen(self.request(token="tóken"), timeout=2)
        self.assertEqual(caught.exception.code, 401)
        caught.exception.close()

    def test_client_verifies_size_hash_and_service_authorization(self):
        from job_watcher.application_writer.artifact_client import ArtifactClient, ArtifactError

        base = self.url.split("/artifacts/")[0]
        client = ArtifactClient(base, "reader-token")
        self.assertEqual(client.download(self.item), b"%PDF-test")
        for item in [
            self.item.model_copy(update={"owner_id": "43"}),
            self.item.model_copy(update={"sha256": "0" * 64}),
            self.item.model_copy(update={"size_bytes": 999}),
        ]:
            with self.assertRaises(ArtifactError):
                client.download(item)
        with self.assertRaises(ArtifactError):
            ArtifactClient(base, "wrong").download(self.item)
        with self.assertRaises(ArtifactError):
            ArtifactClient(base, "reader-token", max_bytes=1).download(self.item)

    def test_worker_upload_keeps_a_non_ascii_filename(self):
        from job_watcher.application_writer.artifact_client import ArtifactClient

        base = self.url.split("/artifacts/")[0]
        name = "Алекс Пример C++ Разработчик.pdf"
        item = ArtifactClient(base, "worker-token").upload("42", self.job, "pdf", name, b"%PDF-1")
        self.assertEqual(item.filename, name)
        self.assertEqual(self.store.metadata("42", self.job, item.artifact_id).filename, name)
