"""Authenticated loopback UI; no arbitrary commands, file serving or request logs."""

from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import signal
from threading import Thread
import time
from urllib.parse import parse_qs, urlsplit
import re

from job_watcher.matcher.feed import _parameters
from .provider import APPS

SERVICES = set(APPS) | {"postgres", "rabbitmq"}
ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}


def create_server(address, provider, key):
    if address[0] not in {"127.0.0.1", "localhost"} or len(key) < 20:
        raise ValueError("dashboard requires loopback and a private key")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def reply(self, status, data, content_type="application/json", cookie=None):
            body = (
                data
                if isinstance(data, bytes)
                else json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
            )
            if len(body) > 4 * 1024 * 1024:
                status, body = 413, b'{"error":"Response too large"}'
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'",
            )
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def guards(self):
            host = self.headers.get("Host", "")
            if host not in {
                f"127.0.0.1:{self.server.server_port}",
                f"localhost:{self.server.server_port}",
            }:
                self.reply(403, {"error": "Local host required"})
                return False
            if self.headers.get("Origin") not in {None, "http://" + host}:
                self.reply(403, {"error": "Same origin required"})
                return False
            if len(self.path) > 4096:
                self.reply(414, {"error": "Request too large"})
                return False
            return True

        def authenticated(self):
            try:
                cookies = SimpleCookie(self.headers.get("Cookie", ""))
                value = cookies["jm_session"].value
                expiry, nonce, signature = value.split(".")
                expected = hmac.new(
                    key.encode(), (expiry + "." + nonce).encode(), hashlib.sha256
                ).hexdigest()
                return float(expiry) > time.time() and hmac.compare_digest(expected, signature)
            except (KeyError, ValueError):
                return False

        def do_GET(self):
            if not self.guards():
                return
            target = urlsplit(self.path)
            if target.path == "/health":
                return self.reply(
                    200,
                    {
                        "application": "JobMagnique",
                        "instance": getattr(self.server, "instance", None),
                    },
                )
            if target.path in ASSETS:
                filename, mime = ASSETS[target.path]
                return self.reply(
                    200, (Path(__file__).with_name("static") / filename).read_bytes(), mime
                )
            if not target.path.startswith("/api/"):
                return self.reply(404, {"error": "Not found"})
            if not self.authenticated():
                return self.reply(401, {"error": "Sign in locally"})
            try:
                query = {k: v[0] for k, v in parse_qs(target.query, keep_blank_values=True).items()}
                if target.path == "/api/feed":
                    if set(query) - {
                        "limit",
                        "page",
                        "sort",
                        "q",
                        "source",
                        "category",
                        "profile",
                        "min_score",
                        "snapshot",
                    }:
                        raise ValueError("Unsupported filter")
                    for name in ("limit", "page"):
                        if name in query:
                            query[name] = int(query[name])
                    _parameters(**query)
                    data = provider.feed(query)
                elif target.path == "/api/item":
                    if set(query) - {"id", "publication"}:
                        raise ValueError("Unsupported field")
                    ident = query.get("id", "")
                    if not re.fullmatch(r"[0-9a-f-]{36}|p_[0-9a-f]{32}", ident):
                        raise ValueError("Invalid item")
                    publication = int(query.get("publication", "0"))
                    if not 0 <= publication <= 10000:
                        raise ValueError("Invalid revision")
                    data = provider.item(ident, publication)
                    if data is None:
                        return self.reply(404, {"error": "Item not found"})
                elif target.path == "/api/status":
                    if query:
                        raise ValueError("Unsupported field")
                    data = provider.status()
                elif target.path == "/api/source-stats":
                    from job_watcher.matcher.source_statistics import statistics_parameters

                    if set(query) - {"days", "minimum_sample"}:
                        raise ValueError("unsupported source statistics argument")
                    parameters = {k: int(v) for k, v in query.items()}
                    statistics_parameters(**parameters)
                    data = provider.source_stats(**parameters)
                elif target.path == "/api/logs":
                    if set(query) - {"services", "tail"}:
                        raise ValueError("Unsupported field")
                    services = query.get("services", ",".join(APPS)).split(",")
                    tail = int(query.get("tail", "150"))
                    if not set(services) <= SERVICES or not 1 <= tail <= 500:
                        raise ValueError("Invalid log request")
                    data = provider.logs(services, tail)
                else:
                    return self.reply(404, {"error": "Not found"})
                self.reply(200, data)
            except (ValueError, TypeError):
                self.reply(400, {"error": "Invalid request"})
            except Exception:
                self.reply(
                    503, {"error": "Monitor unavailable; inspect service status and live output"}
                )

        def do_POST(self):
            if not self.guards():
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096:
                    self.close_connection = True
                    return self.reply(413, {"error": "Request body too large"})
                if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                    raise ValueError("JSON required")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("Object required")
                path = urlsplit(self.path).path
                if path == "/api/session":
                    candidate = data.get("key", "")
                    if not isinstance(candidate, str) or not hmac.compare_digest(candidate, key):
                        return self.reply(401, {"error": "Invalid local key"})
                    expiry = str(int(time.time() + 8 * 3600))
                    nonce = secrets.token_hex(12)
                    payload = expiry + "." + nonce
                    signature = hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()
                    return self.reply(
                        200,
                        {"authenticated": True},
                        cookie=f"jm_session={payload}.{signature}; HttpOnly; SameSite=Strict; Path=/; Max-Age=28800",
                    )
                if not self.authenticated():
                    return self.reply(401, {"error": "Sign in locally"})
                if path == "/api/logout":
                    return self.reply(
                        200,
                        {"authenticated": False},
                        cookie="jm_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0",
                    )
                if path != "/api/control":
                    return self.reply(404, {"error": "Not found"})
                if set(data) != {"action"} or data["action"] not in {"start", "stop", "restart"}:
                    raise ValueError("Invalid operation")
                self.reply(200, provider.control(data["action"]))
            except (ValueError, TypeError):
                self.reply(400, {"error": "Invalid request"})
            except Exception:
                self.reply(503, {"error": "Operation unavailable"})

    server = ThreadingHTTPServer(address, Handler)
    server.daemon_threads = True
    return server


def serve_dashboard(root, port, key_file, stop=None, instance=None):
    from .provider import ComposeProvider

    key_file = Path(key_file)
    if key_file.is_symlink() or key_file.stat().st_mode & 0o077:
        raise ValueError("Unsafe dashboard key")
    server = create_server(
        ("127.0.0.1", port), ComposeProvider(Path(root)), key_file.read_text().strip()
    )
    server.instance = instance

    def shutdown(*_):
        Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    if stop is not None:
        Thread(target=lambda: (stop.wait(), server.shutdown()), daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--instance", required=True)
    args = parser.parse_args()
    serve_dashboard(args.root, args.port, args.key_file, instance=args.instance)


if __name__ == "__main__":
    main()
