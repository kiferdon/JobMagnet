"""Private authenticated artifact access; no public URLs or filesystem paths."""

from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from urllib.parse import quote, unquote
from uuid import UUID

from .artifacts import ArtifactStore


def artifact_server(
    address, store: ArtifactStore, reader_token: str, worker_token: str | None = None
):
    if not reader_token or (worker_token is not None and not worker_token):
        raise ValueError("artifact access requires service credentials")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def credentials(self):
            value = self.headers.get("Authorization", "").encode("utf-8")
            worker = bool(
                worker_token and compare_digest(value, ("Bearer " + worker_token).encode())
            )
            if not worker and not compare_digest(value, ("Bearer " + reader_token).encode()):
                raise PermissionError()
            owner = self.headers.get("X-Owner-ID", "")
            job = UUID(self.headers.get("X-Job-ID", ""))
            if not owner or len(owner) > 100:
                raise ValueError("invalid owner")
            return owner, job, worker

        def do_GET(self):
            try:
                owner, job, worker = self.credentials()
                prefix = "/artifacts/"
                if not self.path.startswith(prefix):
                    raise ValueError("invalid route")
                ident = UUID(self.path[len(prefix) :])
                item = store.metadata(owner, job, ident)
                if not worker and item.kind not in {"pdf", "latex"}:
                    raise ValueError("artifact unavailable")
                with store.open(owner, job, ident) as content:
                    self.send_response(200)
                    self.send_header(
                        "Content-Type",
                        "application/pdf"
                        if item.kind == "pdf"
                        else "application/zip"
                        if item.kind in {"latex", "template"}
                        else "application/octet-stream",
                    )
                    self.send_header("Content-Length", str(item.size_bytes))
                    self.send_header("X-Content-SHA256", item.sha256)
                    self.send_header(
                        "Content-Disposition",
                        "attachment; filename*=UTF-8''" + quote(item.filename, safe=""),
                    )
                    self.end_headers()
                    while chunk := content.read(65536):
                        self.wfile.write(chunk)
            except PermissionError:
                self.send_error(401, "Unauthorized")
            except (ValueError, OSError):
                self.send_error(404, "Artifact unavailable")

        def do_POST(self):
            try:
                owner, job, worker = self.credentials()
                if not worker:
                    raise PermissionError()
                if self.path != "/artifacts":
                    raise ValueError("invalid route")
                size = int(self.headers.get("Content-Length", "0"))
                kind = self.headers.get("X-Artifact-Kind", "")
                if not 0 < size <= store.max_bytes or kind not in {"pdf", "latex", "diagnostics"}:
                    raise ValueError("invalid artifact")
                data = self.rfile.read(size)
                if len(data) != size:
                    raise ValueError("incomplete upload")
                filename = self.headers.get("X-Artifact-Filename")
                item = store.put(
                    owner, job, kind, data, filename=unquote(filename) if filename else None
                )
                result = item.model_dump_json().encode()
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                self.wfile.write(result)
            except PermissionError:
                self.send_error(401, "Unauthorized")
            except (ValueError, OSError):
                self.send_error(400, "Invalid artifact")

    return ThreadingHTTPServer(address, Handler)


def serve_artifacts(settings, stop):
    options = settings.config.writer
    path = options.service_token_file
    if path is None or path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("private artifact credentials required")
    tokens = json.loads(path.read_bytes())
    if set(tokens) != {"reader", "worker"} or any(
        not isinstance(v, str) or len(v) < 32 for v in tokens.values()
    ):
        raise ValueError("invalid artifact credentials")
    server = artifact_server(
        ("0.0.0.0", options.port),
        ArtifactStore(options.artifact_directory, options.artifact_max_bytes),
        tokens["reader"],
        tokens["worker"],
    )
    server.timeout = 0.5
    try:
        while not stop.is_set():
            server.handle_request()
    finally:
        server.server_close()
