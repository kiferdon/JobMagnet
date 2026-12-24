"""Render gateway policy proxy, strict parser and handoff (fake DNS/origins only).

Ports the renderer feasibility lab matrix to deterministic unit tests: no real
network leaves loopback and every outbound "connection" is a fake.
"""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
import http.client
import json
from pathlib import Path
import random
import shutil
import socket
import ssl
import tempfile
import threading
import time
import unittest
from unittest import mock
from uuid import uuid4

from job_watcher.contracts.rendering import PROVEN_BUDGETS, RenderRequestV1
from job_watcher.web_reader import render_gateway as gw
from job_watcher.web_reader.render_gateway import (
    Deny,
    Gateway,
    HTTPError,
    Reader,
    Request,
    Session,
    read_request,
)
from job_watcher.web_reader.render_worker import attempt_request_id

PUBLIC = "11.66.0.10"
PUBLIC_2 = "11.66.0.11"
PRIVATE = "10.251.0.10"
SECRET = b"s" * 48
BUILD = {
    "chromium_version": "140.0.7339.16",
    "playwright_version": "1.55.0",
    "driver_sha256": "b" * 64,
    "browser_sha256": "e" * 64,
}
LOCK = {
    "format": 1,
    "base_image": "python:3.12-slim-bookworm@sha256:" + "0" * 64,
    "image_id": "sha256:" + "a" * 64,
    "built_at": datetime.now(UTC).date().isoformat(),
    "max_age_days": 45,
    "playwright_version": "1.55.0",
    "chromium_version": "140.0.7339.16",
    "chromium_revision": "chromium_headless_shell-1187",
    "browser_sha256": "e" * 64,
    "driver_sha256": "b" * 64,
    "requirements_sha256": "1" * 64,
    "seccomp_profile_sha256": "c" * 64,
    "seccomp_baseline_sha256": "2" * 64,
    "package_manifest_sha256": "3" * 64,
}


class Resolver:
    def __init__(self, table):
        self.table = table
        self.calls = []

    def __call__(self, host, port, type=None):
        self.calls.append(host)
        value = self.table.get(host)
        if callable(value):
            value = value()
        if value is None:
            raise socket.gaierror("no such name")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in value]


class FakeSock:
    def __init__(self):
        self.closed = threading.Event()

    def settimeout(self, value):
        pass

    def shutdown(self, how):
        self.closed.set()


class FakeResponse:
    def __init__(self, status, headers, body, gate=None):
        self.status = status
        self.headers = headers
        self.body = body
        self.gate = gate

    def getheaders(self):
        return list(self.headers)

    def read(self, amount):
        block, self.body = self.body[:amount], self.body[amount:]
        return block


class Origins:
    """Fake connection factory: routes (host, path) to synthetic responses."""

    def __init__(self, routes=None, *, failing=(), delay=0.0):
        self.routes = routes or {}
        self.failing = set(failing)
        self.delay = delay
        self.connections = []
        self.active = {}
        self.peak = {}
        self.lock = threading.Lock()
        self.gate = threading.Event()

    def __call__(self, *, scheme, host, port, address, timeout):
        connection = FakeConnection(self, scheme, host, port, address)
        self.connections.append(connection)
        return connection


class FakeConnection:
    def __init__(self, origins, scheme, host, port, address):
        self.origins, self.scheme, self.host, self.port, self.address = (
            origins,
            scheme,
            host,
            port,
            address,
        )
        self.sock = FakeSock()
        self.sent = None
        self.auto_open = 1

    def connect(self):
        pass

    def request(self, method, path, headers):
        self.sent = (method, path, dict(headers))

    def getresponse(self):
        origins = self.origins
        if self.address in origins.failing:
            raise ConnectionRefusedError("refused")
        route = origins.routes.get((self.host, self.sent[1].split("?")[0]))
        with origins.lock:
            origins.active[self.host] = origins.active.get(self.host, 0) + 1
            total = sum(origins.active.values())
            origins.peak[self.host] = max(origins.peak.get(self.host, 0), origins.active[self.host])
            origins.peak["*"] = max(origins.peak.get("*", 0), total)
        try:
            if route == "block":
                if self.sock.closed.wait(10):
                    raise OSError("interrupted")
                raise TimeoutError
            if origins.delay:
                time.sleep(origins.delay)
            if isinstance(route, BaseException):
                raise route
            if route is None:
                return FakeResponse(404, [("Content-Type", "text/plain")], b"missing")
            status, headers, body = route
            return FakeResponse(status, headers, body)
        finally:
            with origins.lock:
                origins.active[self.host] -= 1

    def close(self):
        self.sock.closed.set()


def make_request(url="https://jobs.example/job", seconds=30, request_id=None, **budgets):
    values = dict(PROVEN_BUDGETS, per_host_concurrency=1, global_outbound=2)
    values.update(budgets)
    return RenderRequestV1(
        request_id=request_id or uuid4(),
        url=url,
        deadline_at=datetime.now(UTC) + timedelta(seconds=seconds),
        budgets=values,
    )


def html(body=b"<p>ok</p>", extra=()):
    return 200, [("Content-Type", "text/html; charset=utf-8"), *extra], body


TABLE = {
    "jobs.example": [PUBLIC],
    "cdn.example": [PUBLIC],
    "two.example": [PUBLIC, PUBLIC_2],
    "private.example": [PRIVATE],
    "mixed.example": [PUBLIC, PRIVATE],
    "loopback.example": ["127.0.0.1"],
    "meta.example": ["169.254.169.254"],
}


class SessionPolicyTests(unittest.TestCase):
    def session(self, routes=None, table=None, request=None, **options):
        self.resolver = Resolver(table or TABLE)
        self.origins = Origins(routes, **options)
        return Session(
            request or make_request(),
            resolver=self.resolver,
            connection_factory=self.origins,
        )

    def exchange(self, session, url, method="GET", forward=None):
        session.admit()
        return session.exchange(method, url, forward or {})

    def assertDenied(self, session, url, code, status=None):
        with self.assertRaises(Deny) as caught:
            self.exchange(session, url)
        self.assertEqual(caught.exception.code, code)
        if status is not None:
            self.assertEqual(caught.exception.status, status)

    def test_private_mixed_loopback_metadata_answers_never_connect(self):
        session = self.session()
        for name in ("private", "mixed", "loopback", "meta"):
            with self.subTest(name=name):
                self.assertDenied(session, f"https://{name}.example/x", "blocked_address", 403)
        self.assertEqual(self.origins.connections, [])

    def test_literal_userinfo_port_and_scheme_rules(self):
        session = self.session()
        for url, code in (
            (f"http://{PRIVATE}/secret", "blocked_address"),
            ("http://127.0.0.1/", "blocked_address"),
            ("http://169.254.169.254/latest/meta-data/", "blocked_address"),
            ("http://186253322/", "blocked_address"),
            ("http://localhost/", "blocked_address"),
            ("http://user:pw@jobs.example/", "invalid_url"),
            ("http://jobs.example:8080/", "invalid_url"),
            ("ftp://jobs.example/", "invalid_url"),
            ("file:///etc/passwd", "invalid_url"),
        ):
            with self.subTest(url=url):
                self.assertDenied(session, url, code, 403)
        self.assertEqual(self.origins.connections, [])

    def test_rebinding_resolves_per_request_and_pins_public_answer(self):
        answers = iter([[PUBLIC], [PRIVATE], [PUBLIC]])
        session = self.session(
            {("rebind.example", "/api"): html()}, table={"rebind.example": lambda: next(answers)}
        )
        status, _, _ = self.exchange(session, "https://rebind.example/api")
        self.assertEqual(status, 200)
        self.assertDenied(session, "https://rebind.example/api", "blocked_address")
        self.exchange(session, "https://rebind.example/api")
        self.assertEqual([c.address for c in self.origins.connections], [PUBLIC, PUBLIC])
        self.assertEqual(self.resolver.calls.count("rebind.example"), 3)
        # Host and TLS identity stay the original name while the IP is pinned.
        connection = self.origins.connections[0]
        self.assertEqual((connection.host, connection.sent[2]["Host"]), ("rebind.example",) * 2)

    def test_request_headers_are_allowlisted_and_set_cookie_stripped(self):
        session = self.session(
            {("jobs.example", "/api"): html(extra=[("Set-Cookie", "sid=x"), ("X-Secret", "1")])}
        )
        status, headers, body = self.exchange(
            session,
            "https://jobs.example/api",
            forward={"Accept": "text/html", "Accept-Language": "en"},
        )
        sent = self.origins.connections[0].sent[2]
        self.assertEqual(
            set(sent),
            {"Host", "User-Agent", "Accept-Encoding", "Connection", "Accept", "Accept-Language"},
        )
        names = {key.lower() for key, _ in headers}
        self.assertNotIn("set-cookie", names)
        self.assertNotIn("x-secret", names)
        self.assertEqual(body, b"<p>ok</p>")

    def test_cors_headers_pass_through(self):
        session = self.session(
            {
                ("cdn.example", "/chunk"): (
                    200,
                    [("Content-Type", "application/json"), ("Access-Control-Allow-Origin", "*")],
                    b"{}",
                )
            }
        )
        _, headers, _ = self.exchange(session, "https://cdn.example/chunk?i=1")
        self.assertIn(("Access-Control-Allow-Origin", "*"), headers)

    def test_mime_allowlist_blocks_downloads(self):
        session = self.session(
            {
                ("jobs.example", "/download"): (
                    200,
                    [("Content-Type", "application/octet-stream")],
                    b"\0" * 10,
                ),
                ("jobs.example", "/app.css"): (200, [("Content-Type", "text/css")], b"a{}"),
                ("jobs.example", "/app.js"): (
                    200,
                    [("Content-Type", "application/javascript")],
                    b"1",
                ),
            }
        )
        self.assertDenied(session, "https://jobs.example/download", "unsupported_content_type", 415)
        self.assertEqual(self.exchange(session, "https://jobs.example/app.css")[0], 200)
        self.assertEqual(self.exchange(session, "https://jobs.example/app.js")[0], 200)

    def test_error_status_passes_through_without_reading_body(self):
        session = self.session({("jobs.example", "/gone"): (404, [], b"secret body")})
        status, _, body = self.exchange(session, "https://jobs.example/gone")
        self.assertEqual((status, body), (404, b""))

    def test_redirect_budget_is_per_session_and_targets_are_validated(self):
        routes = {
            ("jobs.example", f"/r{i}"): (302, [("Location", f"/r{i + 1}")], b"") for i in range(6)
        }
        routes[("jobs.example", "/private")] = (302, [("Location", f"http://{PRIVATE}/s")], b"")
        routes[("jobs.example", "/userinfo")] = (
            302,
            [("Location", "http://u:p@jobs.example/")],
            b"",
        )
        session = self.session(routes)
        self.assertDenied(session, "https://jobs.example/private", "redirect_blocked_address")
        self.assertDenied(session, "https://jobs.example/userinfo", "redirect_invalid_url")
        session = self.session(routes)
        for index in range(3):
            status, headers, _ = self.exchange(session, f"https://jobs.example/r{index}")
            self.assertEqual(status, 302)
            self.assertEqual(headers, [("Location", f"https://jobs.example/r{index + 1}")])
        # A fresh chain in the same session still shares the budget.
        self.assertDenied(session, "https://jobs.example/r5", "redirect_limit", 508)

    def test_per_host_concurrency_one_and_global_two(self):
        routes = {(host, "/x"): html() for host in ("jobs.example", "cdn.example", "a.example")}
        table = dict(TABLE, **{"a.example": [PUBLIC]})
        session = self.session(routes, table=table, delay=0.15)
        threads = [
            threading.Thread(target=self.exchange, args=(session, f"https://{host}/x"))
            for host in ("jobs.example", "jobs.example", "cdn.example", "a.example", "a.example")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.origins.peak["jobs.example"], 1)
        self.assertEqual(self.origins.peak["a.example"], 1)
        self.assertLessEqual(self.origins.peak["*"], 2)
        self.assertEqual(session.counters["outbound"], 5)

    def test_cooldown_from_429_denies_without_outbound(self):
        session = self.session(
            {
                ("jobs.example", "/limited"): (429, [("Retry-After", "120")], b""),
                ("jobs.example", "/api"): html(),
            }
        )
        status, _, _ = self.exchange(session, "https://jobs.example/limited")
        self.assertEqual(status, 429)
        self.assertDenied(session, "https://jobs.example/api", "host_cooldown", 503)
        self.assertEqual(len(self.origins.connections), 1)
        [cooldown] = session.cooldown_list()
        self.assertEqual(cooldown["host"], "jobs.example")
        seconds = (cooldown["retry_at"] - datetime.now(UTC)).total_seconds()
        self.assertTrue(100 < seconds <= 120)

    def test_request_byte_and_response_budgets(self):
        big = b"x" * 3000
        routes = {("jobs.example", f"/b{i}"): html(big) for i in range(5)}
        routes[("jobs.example", "/huge")] = html(b"y" * 5000)
        session = self.session(routes, request=make_request(max_requests=2))
        self.exchange(session, "https://jobs.example/b0")
        self.exchange(session, "https://jobs.example/b1")
        with self.assertRaises(Deny) as caught:
            session.admit()
        self.assertEqual(caught.exception.code, "request_budget")
        session = self.session(
            routes, request=make_request(max_bytes=8000, max_response_bytes=4096)
        )
        self.assertDenied(session, "https://jobs.example/huge", "response_too_large")
        session = self.session(
            routes, request=make_request(max_bytes=8000, max_response_bytes=4096)
        )
        self.exchange(session, "https://jobs.example/b0")
        self.exchange(session, "https://jobs.example/b1")
        # 2000 bytes left: a 3000-byte response exceeds the aggregate budget.
        self.assertDenied(session, "https://jobs.example/b2", "byte_budget")
        # safe_http._body reads at most one byte past a limit to detect overflow.
        self.assertLessEqual(session.counters["wire_bytes"], 8001)
        self.assertEqual(session.counters["decoded_bytes"], 6000)
        with self.assertRaises(Deny) as caught:
            session.admit()
        self.assertEqual(caught.exception.code, "byte_budget")

    def test_tls_errors_fail_closed_without_address_fallback(self):
        session = self.session(
            {("two.example", "/"): ssl.SSLCertVerificationError("bad certificate")}
        )
        self.assertDenied(session, "https://two.example/", "tls_error", 502)
        self.assertEqual(len(self.origins.connections), 1)

    def test_transport_failure_falls_back_to_next_validated_address(self):
        session = self.session({("two.example", "/"): html()}, failing={PUBLIC})
        self.assertEqual(self.exchange(session, "https://two.example/")[0], 200)
        self.assertEqual([c.address for c in self.origins.connections], [PUBLIC, PUBLIC_2])

    def test_close_interrupts_inflight_sockets_and_denies_later_requests(self):
        session = self.session({("jobs.example", "/hang"): "block"})
        outcome = {}

        def run():
            try:
                self.exchange(session, "https://jobs.example/hang")
            except Deny as error:
                outcome["code"] = error.code

        thread = threading.Thread(target=run)
        thread.start()
        for _ in range(100):
            if self.origins.connections:
                break
            time.sleep(0.01)
        session.close()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcome["code"], "timeout")
        self.assertTrue(self.origins.connections[0].sock.closed.is_set())
        self.assertEqual(session.sockets, set())
        with self.assertRaises(Deny) as caught:
            session.admit()
        self.assertEqual(caught.exception.code, "session_deadline")

    def test_connect_counts_toward_the_request_budget(self):
        session = self.session(request=make_request(max_requests=2))
        tunnel = Request("CONNECT", "jobs.example:443", {"host": "jobs.example:443"}, b"")
        self.assertEqual(Gateway._connect(session, tunnel), "jobs.example")
        self.assertEqual(Gateway._connect(session, tunnel), "jobs.example")
        with self.assertRaises(Deny) as caught:
            Gateway._connect(session, tunnel)
        self.assertEqual(caught.exception.code, "request_budget")
        self.assertEqual(session.counters["requests"], 2)
        self.assertEqual(self.resolver.calls, ["jobs.example", "jobs.example"])

    def test_stuck_dns_is_bounded_by_the_session_deadline(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def stuck():
            release.wait(10)
            return [PUBLIC]

        table = dict(TABLE, **{"stuck.example": stuck})
        tunnel = Request("CONNECT", "stuck.example:443", {"host": "stuck.example:443"}, b"")
        for name, call in (
            ("connect", lambda session: Gateway._connect(session, tunnel)),
            ("exchange", lambda session: self.exchange(session, "https://stuck.example/")),
        ):
            with self.subTest(name=name):
                session = self.session(table=table, request=make_request(seconds=1))
                started = time.monotonic()
                with self.assertRaises(Deny) as caught:
                    call(session)
                self.assertEqual(caught.exception.code, "timeout")
                self.assertLess(time.monotonic() - started, 3)
                self.assertEqual(self.origins.connections, [])

    def test_close_before_the_request_starts_never_reaches_the_origin(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(8)
        server.settimeout(0.2)
        self.addCleanup(server.close)
        seen = []

        def accept():
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                try:
                    client, _ = server.accept()
                except OSError:
                    continue
                client.settimeout(0.5)
                try:
                    seen.append(client.recv(4096))
                except OSError:
                    seen.append(b"")
                finally:
                    client.close()

        listener = threading.Thread(target=accept, daemon=True)
        listener.start()

        def factory(*, scheme, host, port, address, timeout):
            return http.client.HTTPConnection("127.0.0.1", server_port, timeout=timeout)

        server_port = server.getsockname()[1]
        for race in ("after_register", "after_connect"):
            with self.subTest(race=race):
                session = Session(
                    make_request(), resolver=Resolver(TABLE), connection_factory=factory
                )
                register = session.register

                def racing(item, session=session, register=register, race=race):
                    register(item)
                    if race == "after_register":
                        session.close()
                    else:
                        connect = item.connect

                        def connect_then_close():
                            connect()
                            session.close()

                        item.connect = connect_then_close

                session.register = racing
                with self.assertRaises(Deny):
                    session.exchange("GET", "http://jobs.example/job", {})
        listener.join(5)
        # No HTTP request byte ever left after the session closed.
        self.assertTrue(all(data == b"" for data in seen), seen)

    def test_session_deadline_follows_request_deadline(self):
        session = self.session(request=make_request(seconds=1))
        self.assertLessEqual(session.remaining(), 1.0)
        time.sleep(1.05)
        with self.assertRaises(Deny) as caught:
            session.admit()
        self.assertEqual(caught.exception.code, "session_deadline")


class FakeSocketReader:
    def __init__(self, data, chunk=7):
        self.data = data
        self.chunk = chunk

    def recv(self, size):
        block, self.data = self.data[: min(size, self.chunk)], self.data[min(size, self.chunk) :]
        return block


def parse(data, max_body=0):
    return read_request(Reader(FakeSocketReader(data)), max_body=max_body)


class StrictParserTests(unittest.TestCase):
    VALID = b"GET http://jobs.example/ HTTP/1.1\r\nHost: jobs.example\r\nAccept: */*\r\n\r\n"

    def test_valid_and_pipelined_requests(self):
        request = parse(self.VALID)
        self.assertEqual((request.method, request.target), ("GET", "http://jobs.example/"))
        self.assertEqual(request.headers["accept"], "*/*")
        reader = Reader(FakeSocketReader(self.VALID + self.VALID.replace(b"GET", b"HEAD")))
        self.assertEqual(read_request(reader).method, "GET")
        self.assertEqual(read_request(reader).method, "HEAD")
        self.assertIsNone(read_request(reader))
        self.assertIsNone(parse(b""))

    def test_rejection_corpus(self):
        long_value = b"a" * (gw.MAX_LINE + 10)
        corpus = {
            b"GET / HTTP/1.1\nHost: a\n\n": "bare_line_ending",
            b"GET / HTTP/1.1\r\nHost: a\nX: b\r\n\r\n": "bare_line_ending",
            b"GET / HTTP/1.1\r\nHost: a\r\nX: b\rc\r\n\r\n": "bare_line_ending",
            b"GET / HTTP/1.1\r\nHost: a\r\nX: b\r\n continued\r\n\r\n": "obsolete_line_folding",
            b"GET / HTTP/1.1\r\nHost: a\r\nContent-Length: 0\r\nContent-Length: 0\r\n\r\n": "duplicate_header",
            b"GET / HTTP/1.1\r\nHost: a\r\nHost: b\r\n\r\n": "duplicate_header",
            b"POST / HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n": "transfer_encoding",
            b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 3\r\nTransfer-Encoding: chunked\r\n\r\n": "transfer_encoding",
            b"GET / HTTP/1.1\r\nHost: a\r\nTransfer-Encoding : chunked\r\n\r\n": "invalid_header",
            b"GET / HTTP/1.1\r\nHost: a\r\nContent-Length: +5\r\n\r\n": "invalid_length",
            b"GET / HTTP/1.1\r\nHost: a\r\nContent-Length: 0x10\r\n\r\n": "invalid_length",
            b"GET / HTTP/1.1\r\nHost: a\r\nContent-Length: 1 1\r\n\r\n": "invalid_length",
            b"GET / HTTP/1.1\r\nHost: a\r\nContent-Length: 5\r\n\r\nGET /x": "body_too_large",
            b"GET / HTTP/1.0\r\nHost: a\r\n\r\n": "http_version",
            b"GET / HTTP/2\r\nHost: a\r\n\r\n": "http_version",
            b"get / HTTP/1.1\r\nHost: a\r\n\r\n": "invalid_method",
            b"GET  / HTTP/1.1\r\nHost: a\r\n\r\n": "invalid_request_line",
            b"GET\t/ HTTP/1.1\r\nHost: a\r\n\r\n": "invalid_request_line",
            b"GET /\xff HTTP/1.1\r\nHost: a\r\n\r\n": "invalid_target",
            b"GET / HTTP/1.1\r\nHost: a\r\nX: a\x00b\r\n\r\n": "invalid_header",
            b"GET / HTTP/1.1\r\nHost: a\r\nBad Header: x\r\n\r\n": "invalid_header",
            b"GET / HTTP/1.1\r\nHost: a\r\nNoColon\r\n\r\n": "invalid_header",
            b"GET / HTTP/1.1\r\nAccept: x\r\n\r\n": "missing_host",
            b"POST / HTTP/1.1\r\nHost: a\r\nExpect: 100-continue\r\n\r\n": "expect_unsupported",
            b"GET / HTTP/1.1\r\nHost: a\r\nX: " + long_value + b"\r\n\r\n": "line_too_long",
            b"GET / HTTP/1.1\r\nHost: a\r\n"
            + b"".join(b"X-%d: v\r\n" % i for i in range(70))
            + b"\r\n": "headers_too_large",
            b"GET / HTTP/1.1\r\nHost: a\r\n": "incomplete_request",
            b"POST / HTTP/1.1\r\nHost: a\r\nContent-Length: 10\r\n\r\nabc": "incomplete_body",
        }
        for data, code in corpus.items():
            with self.subTest(data=data[:60]), self.assertRaises(HTTPError) as caught:
                parse(data, max_body=10 if code == "incomplete_body" else 0)
            self.assertEqual(caught.exception.code, code)

    def test_bounded_body(self):
        data = b"POST /v1/result HTTP/1.1\r\nHost: a\r\nContent-Length: 4\r\n\r\nbody"
        self.assertEqual(parse(data, max_body=4).body, b"body")
        with self.assertRaises(HTTPError):
            parse(data, max_body=3)

    def test_random_mutations_never_escape_http_errors(self):
        rng = random.Random(20261123)
        seeds = [
            self.VALID,
            b"CONNECT jobs.example:443 HTTP/1.1\r\nHost: jobs.example:443\r\n\r\n",
            b"POST /v1/result HTTP/1.1\r\nHost: g\r\nContent-Length: 2\r\n\r\n{}",
        ]
        alphabet = b"\r\n :\t\x00\x7f\xffAa0-/"
        for _ in range(3000):
            data = bytearray(rng.choice(seeds))
            for _ in range(rng.randint(1, 6)):
                position = rng.randrange(len(data) + 1)
                action = rng.random()
                if action < 0.4:
                    data[position:position] = bytes([rng.choice(alphabet)])
                elif action < 0.7 and data:
                    del data[min(position, len(data) - 1)]
                elif data:
                    data[min(position, len(data) - 1)] = rng.choice(alphabet)
            try:
                parse(bytes(data), max_body=8)
            except HTTPError:
                pass


def front_context():
    if shutil.which("openssl") is None:
        raise unittest.SkipTest("openssl CLI unavailable")
    return gw._front_context()


class Probes:
    def __init__(self, isolated=True, forward_off=True):
        self.isolated = isolated
        self.forward_off = forward_off

    def network_isolated(self):
        return self.isolated

    def ip_forward_disabled(self):
        return self.forward_off


class HTTPClient:
    """Raw loopback client: sends exact bytes, returns (status, headers, body)."""

    @staticmethod
    def exchange(address, data, sock=None):
        own = sock is None
        sock = sock or socket.create_connection(address, timeout=10)
        try:
            sock.sendall(data)
            return HTTPClient.read(sock)
        finally:
            if own:
                sock.close()

    @staticmethod
    def read(sock):
        reader = Reader(sock)
        line = reader.readline(65536)
        if not line:
            return None, {}, b""
        status = int(line.split()[1])
        headers = {}
        while True:
            line = reader.readline(65536)
            if line in (b"\r\n", b""):
                break
            key, _, value = line.decode("latin-1").partition(":")
            headers[key.strip().lower()] = value.strip()
        length = int(headers.get("content-length", "0"))
        return status, headers, reader.read(length) if length else b""

    @staticmethod
    def request(address, method, target, body=b"", headers=()):
        lines = [f"{method} {target} HTTP/1.1", "Host: gateway"]
        lines += [f"{k}: {v}" for k, v in headers]
        if body:
            lines.append(f"Content-Length: {len(body)}")
        return HTTPClient.exchange(address, ("\r\n".join(lines) + "\r\n\r\n").encode() + body)


class GatewayServiceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.lock_path = Path(self.directory.name) / "renderer.lock.json"
        self.lock_path.write_text(json.dumps(LOCK))
        self.stop = threading.Event()
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.stop.set)

    def start(self, routes=None, probes=None, front=None, pickup=2.0, request_seconds=None):
        self.origins = Origins(routes or {})
        options = {} if request_seconds is None else {"request_seconds": request_seconds}
        self.gateway = Gateway(
            secret=SECRET,
            lock=self.lock_path,
            probes=probes or Probes(),
            resolver=Resolver(TABLE),
            connection_factory=self.origins,
            front_context=front,
            pickup_seconds=pickup,
            poll_seconds=1.0,
            **options,
        )
        self.gateway.stop = self.stop
        listeners = {}
        for name, handler in (
            ("control", self.gateway.handle_control),
            ("handoff", self.gateway.handle_handoff),
            ("proxy", self.gateway.handle_proxy),
        ):
            listener = gw.Listener(("127.0.0.1", 0), handler, self.stop, max_connections=16)
            listener.start()
            listeners[name] = listener.address
        self.addresses = listeners
        return self.gateway

    def control(self, method, target, body=b"", secret=SECRET):
        headers = [("Authorization", "Bearer " + secret.decode())] if secret else []
        return HTTPClient.request(self.addresses["control"], method, target, body, headers)

    def selftest(self, instance, passed=True, build=BUILD):
        checks = dict.fromkeys(
            (
                "no_default_route",
                "network_gateway_unreachable",
                "internet_unreachable",
                "ipv6_isolated",
            ),
            True,
        )
        checks["sandbox_verified"] = passed
        body = json.dumps(
            {"instance_id": instance, "passed": passed, "checks": checks, "identity": build}
        ).encode()
        return HTTPClient.request(self.addresses["handoff"], "POST", "/v1/selftest", body)

    def render_async(self, request):
        outcome = {}

        def run():
            status, _, body = self.control("POST", "/v1/render", request.model_dump_json().encode())
            outcome["status"] = status
            outcome["result"] = json.loads(body)

        thread = threading.Thread(target=run)
        thread.start()
        return thread, outcome

    def poll(self, instance):
        status, _, body = HTTPClient.request(
            self.addresses["handoff"], "GET", f"/v1/job?instance={instance}"
        )
        return status, json.loads(body) if status == 200 else None

    def post_result(self, job, instance, headers=None, **values):
        data = {
            "session_id": job["session_id"],
            "instance_id": instance,
            "status": "rendered",
            "final_url": job["url"],
            "http_status": 200,
            "dom": "<html><body><h1>Synthetic</h1></body></html>",
            "settled": "quiet",
            "failed_requests": 0,
            "error_responses": 0,
            "policy_denials": [],
            "sandbox_verified": True,
        }
        data.update(values)
        if headers is None:
            headers = [("X-Render-Session", job["session_id"]), ("X-Render-Instance", instance)]
        return HTTPClient.request(
            self.addresses["handoff"], "POST", "/v1/result", json.dumps(data).encode(), headers
        )

    def test_control_requires_bearer_secret(self):
        self.start()
        for secret in (None, b"w" * 48):
            status, headers, _ = self.control("GET", "/v1/health", secret=secret)
            self.assertEqual((status, headers.get("x-policy")), (401, "unauthorized"))
        status, _, body = self.control("GET", "/v1/health")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["ready"])  # no renderer self-test yet

    def test_health_fails_closed_on_each_missing_condition(self):
        instance = uuid4().hex
        cases = [
            ({"probes": Probes(isolated=False)}, "render_network_isolated"),
            ({"probes": Probes(forward_off=False)}, "ip_forward_disabled"),
        ]
        for options, failure in cases:
            with self.subTest(failure=failure):
                gateway = self.start(**options)
                self.selftest(instance)
                health = gateway.health()
                self.assertFalse(health.ready)
                self.assertEqual(health.failures, [failure])
                result = gateway.render(make_request())
                self.assertEqual(result.status, "renderer_unavailable")
                self.stop.set()
                self.stop = threading.Event()
        gateway = self.start()
        self.selftest(instance, passed=False)
        self.assertEqual(gateway.health().failures, ["renderer_self_test"])
        self.selftest(instance, build=dict(BUILD, driver_sha256="f" * 64))
        self.assertEqual(gateway.health().failures, ["renderer_locked"])
        self.selftest(instance)
        self.assertTrue(gateway.health().ready)
        self.lock_path.write_text(json.dumps(dict(LOCK, built_at="2020-01-01")))
        self.assertEqual(gateway.health().failures, ["lock_fresh"])
        self.lock_path.write_text("{}")
        self.assertEqual(set(gateway.health().failures), {"renderer_locked", "lock_fresh"})

    def test_end_to_end_render_through_proxy_and_tunnel(self):
        routes = {
            ("jobs.example", "/job"): html(b"<div id=root></div>"),
            ("jobs.example", "/api/job.json"): (200, [("Content-Type", "application/json")], b"{}"),
        }
        self.start(routes, front=front_context())
        instance = uuid4().hex
        self.selftest(instance)
        request = make_request("http://jobs.example/job")
        thread, outcome = self.render_async(request)
        status, job = self.poll(instance)
        self.assertEqual(status, 200)
        self.assertEqual(job["url"], "http://jobs.example/job")
        self.assertLessEqual(job["render_seconds"], 15)
        proxy = self.addresses["proxy"]
        status, _, body = HTTPClient.exchange(
            proxy,
            b"GET http://jobs.example/job HTTP/1.1\r\nHost: jobs.example\r\n"
            b"Cookie: sid=1\r\nAuthorization: Bearer x\r\n\r\n",
        )
        self.assertEqual((status, body), (200, b"<div id=root></div>"))
        sock = socket.create_connection(proxy, timeout=10)
        sock.sendall(b"CONNECT jobs.example:443 HTTP/1.1\r\nHost: jobs.example:443\r\n\r\n")
        self.assertEqual(sock.recv(64), b"HTTP/1.1 200 Connection Established\r\n\r\n")
        client = ssl._create_unverified_context().wrap_socket(sock, server_hostname="jobs.example")
        status, headers, body = HTTPClient.exchange(
            proxy, b"GET /api/job.json HTTP/1.1\r\nHost: jobs.example\r\n\r\n", sock=client
        )
        self.assertEqual((status, body), (200, b"{}"))
        # The tunnel keeps alive for the next request on the same connection.
        status, _, _ = HTTPClient.exchange(
            proxy, b"GET /api/job.json HTTP/1.1\r\nHost: jobs.example\r\n\r\n", sock=client
        )
        self.assertEqual(status, 200)
        client.close()
        sent = [c.sent[2] for c in self.origins.connections]
        self.assertTrue(all("Cookie" not in s and "Authorization" not in s for s in sent))
        self.assertEqual(self.post_result(job, instance)[0], 200)
        thread.join(10)
        result = outcome["result"]
        self.assertEqual(result["status"], "rendered")
        # Plain GET, the CONNECT tunnel and two tunnelled GETs.
        self.assertEqual(result["counters"]["requests"], 4)
        self.assertEqual(result["counters"]["denied"], 0)
        self.assertEqual(result["dom_sha256"], sha256(result["dom"].encode()).hexdigest())
        self.assertEqual(result["renderer"]["image_digest"], LOCK["image_id"])
        self.assertTrue(result["sandbox_verified"])
        # Idempotent request id; the used instance never gets another job.
        self.assertEqual(self.gateway.render(request).dom_sha256, result["dom_sha256"])
        self.assertEqual(self.poll(instance)[0], 403)

    def test_proxy_protocol_abuse_is_denied_with_codes(self):
        self.start({("jobs.example", "/x"): html()}, front=front_context())
        instance = uuid4().hex
        self.selftest(instance)
        thread, outcome = self.render_async(make_request())
        _, job = self.poll(instance)
        proxy = self.addresses["proxy"]
        cases = [
            (b"CONNECT 10.251.0.10:443 HTTP/1.1\r\nHost: x\r\n\r\n", 403, "blocked_address"),
            (b"CONNECT private.example:443 HTTP/1.1\r\nHost: x\r\n\r\n", 403, "blocked_address"),
            (b"CONNECT jobs.example:22 HTTP/1.1\r\nHost: x\r\n\r\n", 403, "connect_port"),
            (b"CONNECT jobs.example:80 HTTP/1.1\r\nHost: x\r\n\r\n", 403, "connect_port"),
            (b"GET http://private.example/s HTTP/1.1\r\nHost: x\r\n\r\n", 403, "blocked_address"),
            (b"GET http://10.251.0.10/s HTTP/1.1\r\nHost: x\r\n\r\n", 403, "blocked_address"),
            (b"GET http://u:p@jobs.example/ HTTP/1.1\r\nHost: x\r\n\r\n", 403, "invalid_url"),
            (b"GET / HTTP/1.1\r\nHost: 10.250.1.2:3128\r\n\r\n", 400, "not_a_proxy_request"),
            (b"GET file:///etc/passwd HTTP/1.1\r\nHost: x\r\n\r\n", 400, "not_a_proxy_request"),
            (b"GET https://jobs.example/x HTTP/1.1\r\nHost: x\r\n\r\n", 400, "not_a_proxy_request"),
            (b"POST http://jobs.example/x HTTP/1.1\r\nHost: x\r\n\r\n", 405, "method_not_allowed"),
            (
                b"OPTIONS http://jobs.example/x HTTP/1.1\r\nHost: x\r\n\r\n",
                405,
                "method_not_allowed",
            ),
            (
                b"POST http://a_b.example/x HTTP/1.1\r\nHost: x\r\n\r\n",
                405,
                "method_not_allowed",
            ),
            (
                b"GET http://jobs.example/ws HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\n"
                b"Upgrade: websocket\r\n\r\n",
                403,
                "upgrade_blocked",
            ),
            (
                b"POST http://jobs.example/x HTTP/1.1\r\nHost: x\r\nContent-Length: 8\r\n\r\nsecret=1",
                413,
                "body_too_large",
            ),
        ]
        for data, status, code in cases:
            with self.subTest(data=data[:50]):
                got, headers, _ = HTTPClient.exchange(proxy, data)
                self.assertEqual((got, headers.get("x-policy")), (status, code))
        for inner, status, code in (
            (b"GET /secret HTTP/1.1\r\nHost: private.example\r\n\r\n", 421, "host_mismatch"),
            (
                b"GET http://10.251.0.10/ HTTP/1.1\r\nHost: jobs.example\r\n\r\n",
                400,
                "tunnel_absolute_form",
            ),
            (
                b"CONNECT jobs.example:443 HTTP/1.1\r\nHost: jobs.example\r\n\r\n",
                400,
                "nested_connect",
            ),
        ):
            with self.subTest(inner=inner[:40]):
                sock = socket.create_connection(proxy, timeout=10)
                sock.sendall(b"CONNECT jobs.example:443 HTTP/1.1\r\nHost: jobs.example:443\r\n\r\n")
                sock.recv(64)
                client = ssl._create_unverified_context().wrap_socket(sock)
                got, headers, _ = HTTPClient.exchange(proxy, inner, sock=client)
                self.assertEqual((got, headers.get("x-policy")), (status, code))
                client.close()
        self.assertEqual(self.origins.connections, [])
        self.post_result(job, instance)
        thread.join(10)
        # Any proxy denial makes the render incomplete (complete-content rule).
        self.assertEqual(outcome["result"]["status"], "render_incomplete")
        self.assertIsNone(outcome["result"]["dom"])
        self.assertIn(
            {"code": "blocked_address", "host": "private.example"}, outcome["result"]["denials"]
        )

    def test_busy_timeout_and_sockets_closed_after_session(self):
        self.start({("jobs.example", "/hang"): "block"})
        instance = uuid4().hex
        self.selftest(instance)
        thread, outcome = self.render_async(
            make_request(seconds=2, total_seconds=2, render_seconds=1)
        )
        _, job = self.poll(instance)
        busy = self.gateway.render(make_request())
        self.assertEqual(busy.status, "render_busy")
        proxy_sock = socket.create_connection(self.addresses["proxy"], timeout=10)
        proxy_sock.sendall(b"GET http://jobs.example/hang HTTP/1.1\r\nHost: jobs.example\r\n\r\n")
        thread.join(10)
        self.assertEqual(outcome["result"]["status"], "renderer_timeout")
        # The session closed the in-flight client and origin sockets.
        status, headers, _ = HTTPClient.read(proxy_sock)
        self.assertIn(status, (None, 504))
        self.assertTrue(self.origins.connections[0].sock.closed.is_set())
        proxy_sock.close()
        # Without a session the proxy has no egress at all.
        status, headers, _ = HTTPClient.exchange(
            self.addresses["proxy"], b"GET http://jobs.example/x HTTP/1.1\r\nHost: x\r\n\r\n"
        )
        self.assertEqual((status, headers.get("x-policy")), (503, "no_session"))
        self.assertEqual(self.post_result(job, instance)[0], 409)

    def test_pickup_timeout_and_unverified_instances(self):
        self.start(pickup=0.3)
        instance = uuid4().hex
        self.selftest(instance)
        self.assertEqual(self.gateway.render(make_request()).status, "renderer_unavailable")
        self.assertEqual(self.poll(uuid4().hex)[0], 403)
        failing = uuid4().hex
        self.selftest(failing, passed=False)
        self.assertEqual(self.poll(failing)[0], 403)

    def test_driver_failure_signals_fail_closed(self):
        for values, expected in (
            ({"failed_requests": 1}, "render_incomplete"),
            ({"settled": "timeout"}, "render_incomplete"),
            ({"policy_denials": ["byte_budget"]}, "render_incomplete"),
            ({"sandbox_verified": False}, "renderer_unavailable"),
            ({"http_status": 404}, "render_failed"),
            ({"final_url": "http://127.0.0.1/"}, "render_failed"),
            ({"dom": "x" * 2000}, "dom_too_large"),
            ({"status": "renderer_crashed", "dom": None}, "renderer_crashed"),
        ):
            with self.subTest(values=values):
                self.start()
                instance = uuid4().hex
                self.selftest(instance)
                thread, outcome = self.render_async(make_request(max_dom_bytes=1024))
                _, job = self.poll(instance)
                self.post_result(job, instance, **values)
                thread.join(10)
                self.assertEqual(outcome["result"]["status"], expected)
                self.assertIsNone(outcome["result"]["dom"])
                self.stop.set()
                self.stop = threading.Event()

    def test_each_attempt_re_renders_but_a_replayed_call_is_idempotent(self):
        self.start(pickup=1.0)
        render_id = uuid4()
        first, second = (attempt_request_id(render_id, n) for n in (1, 2))
        self.assertNotEqual(first, second)
        self.assertEqual(first, attempt_request_id(render_id, 1))
        instance = uuid4().hex
        self.selftest(instance)
        request = make_request(seconds=3, total_seconds=3, render_seconds=2, request_id=first)
        thread, outcome = self.render_async(request)
        self.assertEqual(self.poll(instance)[0], 200)  # the renderer never answers
        thread.join(15)
        self.assertEqual(outcome["result"]["status"], "renderer_timeout")
        # A replayed HTTP call of the same attempt gets the same answer, no new render.
        self.assertEqual(self.gateway.render(request).status, "renderer_timeout")
        # The next attempt really renders on a fresh renderer.
        fresh = uuid4().hex
        self.selftest(fresh)
        thread, outcome = self.render_async(make_request(request_id=second))
        status, job = self.poll(fresh)
        self.assertEqual(status, 200)
        self.assertEqual(self.post_result(job, fresh)[0], 200)
        thread.join(10)
        self.assertEqual(outcome["result"]["status"], "rendered")

    def raw(self, name, data, timeout=5):
        sock = socket.create_connection(self.addresses[name], timeout=timeout)
        self.addCleanup(sock.close)
        sock.sendall(data)
        return sock

    def test_result_session_is_checked_before_the_body_is_read(self):
        self.start()
        huge = b"POST /v1/result HTTP/1.1\r\nHost: g\r\nContent-Length: 13000000\r\n"
        # No session at all: refused from the headers, the body is never awaited.
        sock = self.raw("handoff", huge + b"\r\n", timeout=3)
        status, headers, _ = HTTPClient.read(sock)
        self.assertEqual((status, headers.get("x-policy")), (409, "stale_session"))
        instance = uuid4().hex
        self.selftest(instance)
        thread, outcome = self.render_async(make_request())
        _, job = self.poll(instance)
        for extra in (
            b"",
            b"X-Render-Session: " + job["session_id"].encode() + b"\r\n",
            b"X-Render-Session: "
            + job["session_id"].encode()
            + b"\r\nX-Render-Instance: "
            + uuid4().hex.encode()
            + b"\r\n",
            b"X-Render-Session: "
            + str(uuid4()).encode()
            + b"\r\nX-Render-Instance: "
            + instance.encode()
            + b"\r\n",
        ):
            with self.subTest(extra=extra):
                status, headers, _ = HTTPClient.read(self.raw("handoff", huge + extra + b"\r\n", 3))
                self.assertEqual((status, headers.get("x-policy")), (409, "stale_session"))
        # The picking instance: the body cap is the DOM budget plus a small overhead.
        valid = (
            b"X-Render-Session: " + job["session_id"].encode()
            + b"\r\nX-Render-Instance: " + instance.encode() + b"\r\n\r\n"
        )  # fmt: skip
        status, headers, _ = HTTPClient.read(self.raw("handoff", huge + valid, 3))
        self.assertEqual((status, headers.get("x-policy")), (413, "result_too_large"))
        thread.join(10)
        self.assertEqual(outcome["result"]["status"], "dom_too_large")
        self.assertIsNone(outcome["result"]["dom"])

    def test_result_json_shape_is_bounded_before_parsing(self):
        self.start()
        instance = uuid4().hex
        self.selftest(instance)
        thread, outcome = self.render_async(make_request())
        _, job = self.poll(instance)
        session = job["session_id"]
        prefix = '{"session_id":"%s","instance_id":"%s","status":"rendered",' % (session, instance)
        bodies = [
            prefix + '"dom":[' + "0," * 200000 + "0]}",
            prefix + '"zz":' + "[" * 5000 + "]" * 5000 + "}",
            prefix + '"zz":[' + "[]," * 100000 + "[]]}",
            prefix + '"dom":"unterminated' + "x" * 10000 + "}",
        ]
        with mock.patch.object(gw, "DriverResultV1", side_effect=AssertionError("parsed")) as model:
            for body in bodies:
                with self.subTest(body=body[:120]):
                    status, headers, _ = HTTPClient.request(
                        self.addresses["handoff"],
                        "POST",
                        "/v1/result",
                        body.encode(),
                        [("X-Render-Session", session), ("X-Render-Instance", instance)],
                    )
                    self.assertEqual((status, headers.get("x-policy")), (400, "invalid_result"))
            model.model_validate_json.assert_not_called()
        self.assertEqual(self.post_result(job, instance)[0], 200)
        thread.join(10)
        self.assertEqual(outcome["result"]["status"], "rendered")
        self.assertTrue(gw._bounded_json(json.dumps({"a": ["b", 1], "c": None}).encode()))

    def test_idle_and_trickling_clients_cannot_hold_connection_slots(self):
        self.start(request_seconds=1.0)
        for name, partial in (
            ("handoff", b"POST /v1/selftest HTTP/1.1\r\nHost: g\r\n"),
            ("proxy", b"GET http://jobs.example/ HTTP/1.1\r\nHost: g\r\n"),
            ("control", b"GET /v1/health HTTP/1.1\r\n"),
        ):
            with self.subTest(name=name, kind="trickle"):
                sock = self.raw(name, partial, timeout=5)
                started = time.monotonic()
                data = b""
                try:
                    for _ in range(40):  # one byte every 0.2 s keeps every recv busy
                        time.sleep(0.2)
                        sock.sendall(b"X")
                except OSError:
                    pass
                try:
                    data = sock.recv(4096)
                except OSError:
                    pass
                self.assertLess(time.monotonic() - started, 4)
                self.assertTrue(data == b"" or b" 408 " in data.split(b"\r\n")[0], data)
            with self.subTest(name=name, kind="idle"):
                sock = socket.create_connection(self.addresses[name], timeout=5)
                self.addCleanup(sock.close)
                started = time.monotonic()
                self.assertEqual(sock.recv(4096), b"")  # closed quietly, no error reply
                self.assertLess(time.monotonic() - started, 3)

    def test_handoff_rejects_malformed_bodies(self):
        self.start()
        status, headers, _ = HTTPClient.request(
            self.addresses["handoff"], "POST", "/v1/selftest", b'{"instance_id":"x"}'
        )
        self.assertEqual((status, headers.get("x-policy")), (400, "invalid_selftest"))
        status, _, _ = HTTPClient.request(self.addresses["handoff"], "GET", "/v1/job?instance=..")
        self.assertEqual(status, 400)
        status, _, _ = self.control("POST", "/v1/render", b'{"schema_version":1}')
        self.assertEqual(status, 400)


class ProbeParsingTests(unittest.TestCase):
    def test_arp_and_route_tables(self):
        with tempfile.TemporaryDirectory() as directory:
            arp = Path(directory) / "arp"
            arp.write_text(
                "IP address       HW type     Flags       HW address            Mask     Device\n"
                "10.250.1.1       0x1         0x0         00:00:00:00:00:00     *        eth0\n"
                "10.250.2.1       0x1         0x2         02:42:0a:fa:02:01     *        eth1\n"
            )
            self.assertFalse(gw._arp_complete("10.250.1.1", arp))
            self.assertTrue(gw._arp_complete("10.250.2.1", arp))
            route = Path(directory) / "route"
            route.write_text(
                "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\n"
                "eth0\t0001FA0A\t00000000\t0001\t0\t0\t0\t00FFFFFF\n"
                "eth2\t00000000\t0100A8C0\t0003\t0\t0\t0\t00000000\n"
            )
            self.assertEqual(gw._default_route_interfaces(route), {"eth2"})

    def test_ipv6_global_or_ula_address_or_default_route_is_exposure(self):
        lines = {
            "link": "fe80000000000000004200fffe0a0102 05 40 20 80 eth0\n",
            "loopback": "00000000000000000000000000000001 01 80 10 80 lo\n",
            "ula": "fd000000000000000000000000000002 05 40 00 80 eth0\n",
            "global": "20010db8000000000000000000000002 05 40 00 80 eth0\n",
            "other_if": "20010db8000000000000000000000002 07 40 00 80 eth9\n",
        }
        zero = "0" * 32
        lo_reject = f"{zero} 00 {zero} 00 {zero} ffffffff 00000001 00000001 00200200 lo\n"
        via = "fd000000000000000000000000000001"
        default = f"{zero} 00 {zero} 00 {via} 00000400 00000001 00000000 00000003 eth0\n"
        with tempfile.TemporaryDirectory() as directory:
            inet6, routes = Path(directory) / "if_inet6", Path(directory) / "ipv6_route"

            def exposed(addresses, route_lines=lo_reject):
                inet6.write_text("".join(lines[name] for name in addresses))
                routes.write_text(route_lines)
                return gw._ipv6_exposed({"eth0"}, inet6, routes)

            self.assertFalse(exposed(["link", "loopback", "other_if"]))
            self.assertTrue(exposed(["link", "ula"]))
            self.assertTrue(exposed(["global"]))
            self.assertTrue(exposed(["link"], lo_reject + default))
            # IPv6 absent from the kernel: no files, nothing exposed.
            missing = Path(directory) / "missing"
            self.assertFalse(gw._ipv6_exposed({"eth0"}, missing, missing))
            # Unparseable tables fail closed.
            inet6.write_text("garbage eth0\n")
            self.assertTrue(gw._ipv6_exposed({"eth0"}, inet6, routes))

    def test_isolation_probe_fails_closed_on_ipv6_exposure(self):
        probes = gw.HostProbes("10.250.1.2", "10.250.1.1")
        with (
            mock.patch.object(gw, "_interface_addresses", return_value={"eth0": "10.250.1.2"}),
            mock.patch.object(gw, "_default_route_interfaces", return_value=set()),
            mock.patch.object(gw, "_arp_complete", return_value=False),
            mock.patch.object(gw.socket.socket, "connect", side_effect=TimeoutError),
            mock.patch.object(gw, "_ipv6_exposed", return_value=True) as ipv6,
        ):
            self.assertFalse(probes.network_isolated())
            ipv6.assert_called_once_with({"eth0"})
            ipv6.return_value = False
            self.assertTrue(probes.network_isolated())


if __name__ == "__main__":
    unittest.main()


class GatewayEntryTests(unittest.TestCase):
    def test_cli_needs_no_service_config_and_fails_closed_without_addresses(self):
        from contextlib import redirect_stderr
        import io
        import os
        from unittest import mock

        from job_watcher.cli import main

        environment = {"JOB_WATCHER_CONFIG": "/nonexistent/config.json"}
        with (
            mock.patch.dict(os.environ, environment),
            mock.patch("signal.signal"),
            redirect_stderr(io.StringIO()),
        ):
            for name in ("RENDER_CONTROL_LISTEN", "RENDER_PROXY_LISTEN"):
                os.environ.pop(name, None)
            self.assertEqual(main(["web-reader", "render-gateway"]), 2)

    def test_environment_separates_control_from_render_network(self):
        base = {
            "RENDER_CONTROL_LISTEN": "10.250.3.2:8790",
            "RENDER_PROXY_LISTEN": "10.250.1.2:3128",
            "RENDER_HANDOFF_LISTEN": "10.250.1.2:8791",
            "RENDER_NETWORK_GATEWAY": "10.250.1.1",
            "RENDER_SECRET_FILE": "/nonexistent",
        }
        for changes in (
            {"RENDER_CONTROL_LISTEN": "10.250.1.2:8790"},
            {"RENDER_HANDOFF_LISTEN": "10.250.4.2:8791"},
            {"RENDER_PROXY_LISTEN": "render-gateway:3128"},
            {"RENDER_NETWORK_GATEWAY": "gateway"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                gw.serve_from_environment(dict(base, **changes))
        with self.assertRaises(ValueError):
            Gateway(secret=b"short", lock="/nonexistent", probes=Probes())
