"""Transport boundary tests: fake network only, real URL/HTTP policy."""

import gzip
import http.client
import io
import socket
import ssl
import threading
import time
import unittest
from unittest.mock import patch
import zlib

from job_watcher.web_reader.safe_http import FetchError, fetch_url


PUBLIC = "93.184.216.34"


def addresses(host, port, *, type):
    return [(socket.AF_INET, type, 6, "", (PUBLIC, port))]


class Response:
    def __init__(self, body=b"<html>Job</html>", status=200, headers=None):
        self.status = status
        self.headers = [("Content-Type", "text/html; charset=utf-8")]
        if headers is not None:
            self.headers = list(headers.items())
        self.stream = io.BytesIO(body)

    def getheaders(self):
        return self.headers

    def read(self, size):
        return self.stream.read(size)


class Connection:
    def __init__(self, response):
        self.response = response
        self.requests = []
        self.closed = False

    def request(self, method, path, *, headers):
        self.requests.append((method, path, headers))

    def getresponse(self):
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    def close(self):
        self.closed = True


class Transport:
    def __init__(self, *responses):
        self.responses = list(responses) or [Response()]
        self.calls = []
        self.connections = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        connection = Connection(self.responses.pop(0))
        self.connections.append(connection)
        return connection


class SafeHTTPTests(unittest.TestCase):
    def fetch(self, url="https://jobs.example/job?id=2#fragment", **kwargs):
        self.transport = kwargs.pop("connection_factory", Transport())
        return fetch_url(
            url,
            resolver=kwargs.pop("resolver", addresses),
            connection_factory=self.transport,
            **kwargs,
        )

    def assert_error(self, code, url="https://jobs.example/job", **kwargs):
        with self.assertRaises(FetchError) as raised:
            self.fetch(url, **kwargs)
        self.assertEqual(raised.exception.code, code)
        return raised.exception

    def test_public_page_retains_bytes_mime_and_final_url(self):
        document = self.fetch()
        self.assertEqual(document.url, "https://jobs.example/job?id=2")
        self.assertEqual(document.status, 200)
        self.assertEqual(document.content_type, "text/html")
        self.assertEqual(document.body, b"<html>Job</html>")
        self.assertEqual(document.headers["content-type"], "text/html; charset=utf-8")
        self.assertEqual(document.redirects, ())
        self.assertTrue(self.transport.connections[0].closed)

    def test_request_uses_validated_address_and_original_hostname(self):
        self.fetch()
        call = self.transport.calls[0]
        self.assertEqual(
            (call["scheme"], call["host"], call["port"]), ("https", "jobs.example", 443)
        )
        self.assertEqual(call["address"], PUBLIC)
        method, path, headers = self.transport.connections[0].requests[0]
        self.assertEqual((method, path), ("GET", "/job?id=2"))
        self.assertEqual(headers["Host"], "jobs.example")
        self.assertEqual(headers["User-Agent"], "JobMagnique/0.1")
        # Content negotiation must prefer the HTML page over a JSON API answer.
        self.assertTrue(headers["Accept"].startswith("text/html, application/xhtml+xml,"))
        self.assertIn("application/json;q=0.8", headers["Accept"])
        self.assertNotIn("Cookie", headers)
        self.assertNotIn("Authorization", headers)
        self.assertNotIn("Referer", headers)

    def test_html_only_hosts_are_not_offered_json(self):
        # hh.ru answers 406 to any Accept that lists application/json.
        self.fetch("https://city.hh.ru/vacancy/1")
        headers = self.transport.connections[0].requests[0][2]
        self.assertTrue(headers["Accept"].startswith("text/html, application/xhtml+xml,"))
        self.assertNotIn("application/json", headers["Accept"])

    def test_rejects_credentials_schemes_ports_and_ambiguous_hosts_before_dns(self):
        for url in [
            "file:///etc/passwd",
            "ftp://jobs.example/a",
            "https://u:p@jobs.example/a",
            "https://jobs.example:8443/a",
            "https://jobs.example:0/a",
            "https://jobs.example:80/a",
            "http://jobs.example:443/a",
            "https://jobs.example\\@evil.example/a",
            "https://jobs.example/\r\nX:secret",
            "https://%31%32%37.0.0.1/",
            "https://jobs.example./",
            "https://[fe80::1%25eth0]/",
        ]:
            with self.subTest(url=url):
                with patch("job_watcher.web_reader.safe_http.socket.getaddrinfo") as dns:
                    self.assert_error("invalid_url", url)
                    dns.assert_not_called()

    def test_private_special_and_numeric_host_forms_are_blocked(self):
        for host in [
            "127.0.0.1",
            "10.1.1.1",
            "192.168.1.1",
            "169.254.169.254",
            "0.0.0.0",
            "100.64.0.1",
            "224.0.0.1",
            "240.0.0.1",
            "127.1",
            "2130706433",
            "0177.0.0.1",
            "0x7f000001",
            "0x7f.0.0.1",
            "[::1]",
            "[::]",
            "[fc00::1]",
            "[fe80::1]",
            "[ff02::1]",
            "[::ffff:127.0.0.1]",
            "[::ffff:93.184.216.34]",
            "[64:ff9b::7f00:1]",
            "[2002:7f00:1::]",
            "localhost",
        ]:
            with self.subTest(host=host):
                self.assert_error("blocked_address", f"http://{host}/")

    def test_all_dns_answers_must_be_public_including_ipv6_and_mapped(self):
        for bad in ["127.0.0.1", "::1", "::ffff:127.0.0.1", "ff02::1", "192.168.0.2"]:

            def mixed(host, port, *, type):
                return addresses(host, port, type=type) + [
                    (socket.AF_INET6 if ":" in bad else socket.AF_INET, type, 6, "", (bad, port))
                ]

            with self.subTest(address=bad):
                self.assert_error("blocked_address", resolver=mixed)
                self.assertEqual(self.transport.calls, [])

    def test_public_literal_ipv4_and_ipv6_need_no_dns_lookup(self):
        for host, address in [(PUBLIC, PUBLIC), ("[2606:4700:4700::1111]", "2606:4700:4700::1111")]:
            with self.subTest(host=host):

                def no_dns(*args, **kwargs):
                    self.fail("literal address should not be resolved")

                self.fetch(f"https://{host}/", resolver=no_dns)
                self.assertEqual(self.transport.calls[0]["address"], address)

    def test_redirect_revalidates_each_host_and_strips_secret_headers(self):
        transport = Transport(
            Response(
                status=302,
                headers={"Location": "https://other.example/next", "Set-Cookie": "secret=value"},
            ),
            Response(),
        )
        document = self.fetch(connection_factory=transport)
        self.assertEqual(document.url, "https://other.example/next")
        self.assertEqual(document.redirects, ("https://other.example/next",))
        self.assertEqual([x["host"] for x in transport.calls], ["jobs.example", "other.example"])
        self.assertNotIn("set-cookie", document.headers)
        self.assertEqual(transport.connections[1].requests[0][2]["Host"], "other.example")
        self.assertNotIn("Cookie", transport.connections[1].requests[0][2])

    def test_redirect_to_private_host_never_opens_connection(self):
        transport = Transport(Response(status=302, headers={"Location": "http://127.0.0.1/"}))
        self.assert_error("blocked_address", connection_factory=transport)
        self.assertEqual(len(transport.calls), 1)

    def test_same_host_redirect_resolves_again_and_rejects_rebinding(self):
        replies = iter([PUBLIC, "127.0.0.1"])

        def resolver(host, port, *, type):
            return [(socket.AF_INET, type, 6, "", (next(replies), port))]

        transport = Transport(Response(status=302, headers={"Location": "/next"}))
        self.assert_error("blocked_address", resolver=resolver, connection_factory=transport)
        self.assertEqual(len(transport.calls), 1)

    def test_redirect_cycles_and_caps_stop_before_additional_request(self):
        transport = Transport(Response(status=301, headers={"Location": "/job"}))
        self.assert_error("redirect_cycle", connection_factory=transport)
        transport = Transport(Response(status=302, headers={"Location": "/next"}))
        self.assert_error("redirect_limit", max_redirects=0, connection_factory=transport)
        self.assertEqual(len(transport.calls), 1)

    def test_relative_redirect_is_supported(self):
        transport = Transport(Response(status=307, headers={"Location": "../next"}), Response())
        self.assertEqual(
            self.fetch("https://jobs.example/a/job", connection_factory=transport).url,
            "https://jobs.example/next",
        )

    def test_redirect_without_location_is_invalid(self):
        self.assert_error("invalid_response", connection_factory=Transport(Response(status=302)))

    def test_gzip_and_deflate_decode_without_exceeding_limit(self):
        body = b"A job description" * 12
        for encoding, encoded in [("gzip", gzip.compress(body)), ("deflate", zlib.compress(body))]:
            with self.subTest(encoding=encoding):
                document = self.fetch(
                    connection_factory=Transport(
                        Response(
                            encoded,
                            headers={"Content-Type": "text/plain", "Content-Encoding": encoding},
                        )
                    )
                )
                self.assertEqual(document.body, body)

    def test_compressed_bomb_is_rejected(self):
        self.assert_error(
            "response_too_large",
            max_response_bytes=1000,
            connection_factory=Transport(
                Response(
                    gzip.compress(b"x" * 100000),
                    headers={"Content-Type": "text/html", "Content-Encoding": "gzip"},
                )
            ),
        )

    def test_wire_body_and_declared_length_have_independent_caps(self):
        self.assert_error(
            "response_too_large",
            max_response_bytes=10,
            connection_factory=Transport(Response(b"x" * 11)),
        )
        self.assert_error(
            "response_too_large",
            max_response_bytes=10,
            connection_factory=Transport(
                Response(b"", headers={"Content-Type": "text/html", "Content-Length": "11"})
            ),
        )

    def test_invalid_or_truncated_compression_is_not_success(self):
        for body in [
            b"garbage",
            gzip.compress(b"job")[:-4],
            gzip.compress(b"a") + gzip.compress(b"b"),
        ]:
            with self.subTest(body=body):
                self.assert_error(
                    "invalid_response",
                    connection_factory=Transport(
                        Response(
                            body, headers={"Content-Type": "text/html", "Content-Encoding": "gzip"}
                        )
                    ),
                )

    def test_mime_and_encoding_allowlists_are_enforced(self):
        for mime in ["application/octet-stream", "image/svg+xml", "application/pdf", ""]:
            with self.subTest(mime=mime):
                self.assert_error(
                    "unsupported_content_type",
                    connection_factory=Transport(Response(headers={"Content-Type": mime})),
                )
        self.assert_error(
            "unsupported_encoding",
            connection_factory=Transport(
                Response(headers={"Content-Type": "text/html", "Content-Encoding": "br"})
            ),
        )

    def test_json_and_xhtml_are_permitted(self):
        for mime in ["application/json", "application/ld+json", "application/xhtml+xml"]:
            with self.subTest(mime=mime):
                self.assertEqual(
                    self.fetch(
                        connection_factory=Transport(
                            Response(b"{}", headers={"Content-Type": mime})
                        )
                    ).body,
                    b"{}",
                )

    def test_status_and_retry_after_survive_without_body_or_url_secrets(self):
        error = self.assert_error(
            "http_error",
            "https://jobs.example/job?token=secret",
            connection_factory=Transport(
                Response(b"private body", status=429, headers={"Retry-After": "60"})
            ),
        )
        self.assertEqual(error.host, "jobs.example")
        self.assertEqual(error.http_status, 429)
        self.assertEqual(error.retry_after, "60")
        self.assertNotIn("secret", str(error))
        self.assertNotIn("private body", str(error))

    def test_network_failures_have_stable_safe_codes(self):
        for exception, code in [
            (socket.timeout("secret"), "timeout"),
            (ssl.SSLError("secret"), "tls_error"),
            (ConnectionError("secret"), "connection_error"),
        ]:
            with self.subTest(code=code):
                error = self.assert_error(code, connection_factory=Transport(exception))
                self.assertNotIn("secret", str(error))
                self.assertTrue(self.transport.connections[0].closed)

    def test_dns_failure_and_empty_answers_are_descriptive(self):
        def failed(*args, **kwargs):
            raise socket.gaierror("secret")

        self.assert_error("dns_error", resolver=failed)
        self.assert_error("dns_error", resolver=lambda *args, **kwargs: [])

    def test_slow_dns_is_bounded_and_cannot_start_late_connection(self):
        released = threading.Event()
        completed = threading.Event()

        def blocked(*args, **kwargs):
            released.wait(1)
            completed.set()
            return addresses(*args, **kwargs)

        started = time.monotonic()
        try:
            self.assert_error("timeout", total_timeout_seconds=0.03, resolver=blocked)
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(self.transport.calls, [])
        finally:
            released.set()
            self.assertTrue(completed.wait(1))
        self.assertEqual(self.transport.calls, [])

    def test_slow_headers_are_bounded_by_request_timeout(self):
        release = threading.Event()

        class SlowConnection(Connection):
            def getresponse(self):
                release.wait(1)
                return self.response

        connection = SlowConnection(Response())
        try:
            self.assert_error(
                "timeout",
                timeout_seconds=0.03,
                total_timeout_seconds=1,
                connection_factory=lambda **kwargs: connection,
            )
            self.assertTrue(connection.closed)
        finally:
            release.set()

    def test_real_socket_connects_to_validated_ip_with_verified_tls_hostname(self):
        transport_socket = unittest.mock.MagicMock()
        tls_socket = unittest.mock.MagicMock()
        tls_socket.makefile.return_value = io.BytesIO(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 3\r\n\r\njob"
        )
        context = unittest.mock.MagicMock()
        context.wrap_socket.return_value = tls_socket
        with (
            patch("job_watcher.web_reader.safe_http.socket.socket", return_value=transport_socket),
            patch(
                "job_watcher.web_reader.safe_http.ssl.create_default_context", return_value=context
            ),
            patch(
                "job_watcher.web_reader.safe_http.socket.getaddrinfo", side_effect=addresses
            ) as dns,
        ):
            document = fetch_url("https://jobs.example/job")
        self.assertEqual(document.body, b"job")
        transport_socket.connect.assert_called_once_with((PUBLIC, 443))
        context.wrap_socket.assert_called_once_with(
            transport_socket, server_hostname="jobs.example"
        )
        self.assertEqual(dns.call_count, 1)

    def test_limits_reject_zero_negative_nan_and_invalid_types(self):
        for key, value in [
            ("timeout_seconds", 0),
            ("total_timeout_seconds", float("nan")),
            ("max_response_bytes", -1),
            ("max_redirects", -1),
            ("max_response_bytes", True),
            ("max_redirects", 1.5),
        ]:
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    self.fetch(**{key: value})

    def test_overall_budget_is_shared_across_redirects(self):
        release = threading.Event()

        class DelayedConnection(Connection):
            def getresponse(self):
                if self.response.status == 302:
                    time.sleep(0.03)
                else:
                    release.wait(1)
                return self.response

        responses = iter([Response(status=302, headers={"Location": "/next"}), Response()])

        def factory(**kwargs):
            return DelayedConnection(next(responses))

        start = time.monotonic()
        try:
            self.assert_error(
                "timeout", total_timeout_seconds=0.06, timeout_seconds=1, connection_factory=factory
            )
            self.assertLess(time.monotonic() - start, 0.4)
        finally:
            release.set()

    def test_slow_body_read_is_bounded(self):
        release = threading.Event()

        class SlowResponse(Response):
            def read(self, size):
                release.wait(1)
                return super().read(size)

        connection = Connection(SlowResponse())
        try:
            self.assert_error(
                "timeout",
                total_timeout_seconds=0.03,
                connection_factory=lambda **kwargs: connection,
            )
            self.assertTrue(connection.closed)
        finally:
            release.set()

    def test_ambiguous_and_invalid_http_lengths_are_rejected(self):
        response = Response()
        response.headers += [("Content-Length", "3"), ("Content-Length", "4")]
        self.assert_error("invalid_response", connection_factory=Transport(response))
        for length in ["-1", "invalid", "9999999999999999999999999999999", "2"]:
            with self.subTest(length=length):
                self.assert_error(
                    "invalid_response",
                    connection_factory=Transport(
                        Response(
                            b"job", headers={"Content-Type": "text/plain", "Content-Length": length}
                        )
                    ),
                )

    def test_returned_headers_exclude_server_cookies(self):
        document = self.fetch(
            connection_factory=Transport(
                Response(headers={"Content-Type": "text/html", "Set-Cookie": "session=secret"})
            )
        )
        self.assertNotIn("set-cookie", document.headers)

    def test_status_failures_preserve_status_for_auth_missing_rate_and_server_errors(self):
        for status in [401, 403, 404, 410, 429, 500, 503]:
            with self.subTest(status=status):
                error = self.assert_error(
                    "http_error",
                    connection_factory=Transport(
                        Response(status=status, headers={"Retry-After": "unsafe-secret"})
                    ),
                )
                self.assertEqual(error.http_status, status)
                self.assertEqual(error.host, "jobs.example")
                self.assertIsNone(error.retry_after)

    def test_resolver_timeout_is_a_timeout_outcome(self):
        def resolver(*args, **kwargs):
            raise socket.timeout("private resolver details")

        self.assert_error("timeout", resolver=resolver)

    def test_stalled_dns_workers_remain_bounded_after_callers_time_out(self):
        releases = [threading.Event(), threading.Event()]
        starts = []
        lock = threading.Lock()

        def resolver(host, port, *, type):
            with lock:
                starts.append(host)
                index = len(starts) - 1
            if index < 2:
                releases[index].wait(2)
            return addresses(host, port, type=type)

        try:
            with patch(
                "job_watcher.web_reader.safe_http.Thread", wraps=threading.Thread
            ) as workers:
                for _ in range(4):
                    self.assert_error("timeout", total_timeout_seconds=0.03, resolver=resolver)
                self.assertEqual(len(starts), 2)
                self.assertEqual(workers.call_count, 2)
                releases[0].set()
                self.assertEqual(
                    self.fetch(total_timeout_seconds=0.5, resolver=resolver).status, 200
                )
                self.assertEqual(len(starts), 3)
                self.assertEqual(workers.call_count, 3)
        finally:
            for release in releases:
                release.set()

    def test_before_request_runs_before_each_normalized_redirect_hop(self):
        transport = Transport(
            Response(status=302, headers={"Location": "/next#section"}),
            Response(status=302, headers={"Location": "https://other.example/job"}),
            Response(),
        )
        hops = []

        def before_request(url):
            self.assertEqual(len(transport.calls), len(hops))
            hops.append(url)

        self.fetch(
            "https://jobs.example:443/job#fragment",
            connection_factory=transport,
            before_request=before_request,
        )
        self.assertEqual(
            hops,
            [
                "https://jobs.example/job",
                "https://jobs.example/next",
                "https://other.example/job",
            ],
        )
        self.assertEqual(len(transport.calls), 3)

    def test_unsafe_literal_is_rejected_before_before_request_hook(self):
        hops = []
        transport = Transport()
        self.assert_error(
            "blocked_address",
            "http://127.0.0.1/job",
            connection_factory=transport,
            before_request=hops.append,
        )
        self.assertEqual(hops, [])
        self.assertEqual(transport.calls, [])

    def test_unsafe_redirect_is_rejected_before_its_hook(self):
        hops = []
        transport = Transport(Response(status=302, headers={"Location": "http://127.0.0.1/job"}))
        self.assert_error(
            "blocked_address", connection_factory=transport, before_request=hops.append
        )
        self.assertEqual(hops, ["https://jobs.example/job"])
        self.assertEqual(len(transport.calls), 1)

    def test_before_request_preserves_caller_job_failure(self):
        from job_watcher.infrastructure.jobs import JobFailure

        failure = JobFailure("host_cooldown", retry_after=2, defer=True)
        transport = Transport()

        def before_request(url):
            raise failure

        with self.assertRaises(JobFailure) as raised:
            self.fetch(connection_factory=transport, before_request=before_request)
        self.assertIs(raised.exception, failure)
        self.assertEqual(transport.calls, [])

    def test_deadline_expired_before_hook_prevents_hook_and_network(self):
        hops = []
        transport = Transport()
        with patch("job_watcher.web_reader.safe_http.time.monotonic", side_effect=[0, 2]):
            self.assert_error(
                "timeout",
                total_timeout_seconds=1,
                connection_factory=transport,
                before_request=hops.append,
            )
        self.assertEqual(hops, [])
        self.assertEqual(transport.calls, [])

    def test_deadline_exhausted_by_hook_prevents_network(self):
        clock = [0]
        hops = []
        transport = Transport()

        def before_request(url):
            hops.append(url)
            clock[0] = 2

        with patch("job_watcher.web_reader.safe_http.time.monotonic", side_effect=lambda: clock[0]):
            self.assert_error(
                "timeout",
                total_timeout_seconds=1,
                connection_factory=transport,
                before_request=before_request,
            )
        self.assertEqual(hops, ["https://jobs.example/job"])
        self.assertEqual(transport.calls, [])

    def test_public_mapped_dns_answers_are_normalized_without_ignoring_any_answer(self):
        mapped = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:8.8.8.8", 443, 0, 0))
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 443))
        for rows, expected in [([public, mapped], PUBLIC), ([mapped, public], "8.8.8.8")]:
            with self.subTest(rows=rows):
                self.assertEqual(self.fetch(resolver=lambda *args, **kwargs: rows).status, 200)
                self.assertEqual(self.transport.calls[0]["address"], expected)

    def test_only_public_mapped_dns_uses_an_actual_ipv4_socket_and_original_tls_hostname(self):
        transport_socket = unittest.mock.MagicMock()
        tls_socket = unittest.mock.MagicMock()
        tls_socket.makefile.return_value = io.BytesIO(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 3\r\n\r\njob"
        )
        context = unittest.mock.MagicMock()
        context.wrap_socket.return_value = tls_socket

        def resolver(*args, **kwargs):
            return [
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:93.184.216.34", 443, 0, 0))
            ]

        with (
            patch(
                "job_watcher.web_reader.safe_http.socket.socket", return_value=transport_socket
            ) as sockets,
            patch(
                "job_watcher.web_reader.safe_http.ssl.create_default_context", return_value=context
            ),
        ):
            document = fetch_url("https://jobs.example/job", resolver=resolver)
        self.assertEqual(document.body, b"job")
        sockets.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM)
        transport_socket.connect.assert_called_once_with((PUBLIC, 443))
        context.wrap_socket.assert_called_once_with(
            transport_socket, server_hostname="jobs.example"
        )

    def test_mapped_nonpublic_dns_and_transition_answers_still_block_the_entire_host(self):
        for address in [
            "::ffff:127.0.0.1",
            "::ffff:10.0.0.1",
            "::ffff:169.254.169.254",
            "::ffff:0.0.0.0",
            "::ffff:100.64.0.1",
            "::ffff:224.0.0.1",
            "::ffff:240.0.0.1",
            "::ffff:255.255.255.255",
            "64:ff9b::808:808",
            "2002:0808:0808::",
            "2001:0:4136:e378:8000:63bf:3fff:fdd2",
        ]:
            rows = [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 443)),
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 443, 0, 0)),
            ]
            with self.subTest(address=address):
                self.assert_error("blocked_address", resolver=lambda *args, **kwargs: rows)
                self.assertEqual(self.transport.calls, [])

    def test_mapped_dns_still_requires_the_matching_resolver_address_family_and_no_scope(self):
        for row in [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("::ffff:93.184.216.34", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:93.184.216.34%eth0", 443, 0, 0)),
        ]:
            with self.subTest(row=row):
                self.assert_error("blocked_address", resolver=lambda *args, **kwargs: [row])
                self.assertEqual(self.transport.calls, [])


SECOND = "93.184.216.35"
THIRD = "93.184.216.36"
V6 = "2606:4700:4700::1111"
V6_SECOND = "2001:4860:4860::8888"
# Synthetic loading shell: structure only (mount node + bundle), no job content.
JS_SHELL = (
    b"<!doctype html><html><head><title>Studio</title>"
    b'<meta property="og:title" content="Let us play"></head>'
    b'<body><div id="app"></div><noscript>Enable JavaScript</noscript>'
    b'<script src="/static/app.js"></script></body></html>'
)


def answers(*ips):
    def resolver(host, port, *, type):
        return [
            (socket.AF_INET6, type, 6, "", (ip, port, 0, 0))
            if ":" in ip
            else (socket.AF_INET, type, 6, "", (ip, port))
            for ip in ips
        ]

    return resolver


class Refused(Connection):
    """Fails while establishing, before any response headers exist."""

    def __init__(self, error=None):
        super().__init__(Response())
        self.error = error or ConnectionRefusedError("private detail")

    def request(self, method, path, *, headers):
        raise self.error


class Stalled(Connection):
    """Blocks in one phase until the watchdog closes it, like a stalled socket."""

    def __init__(self, phase="headers", response=None):
        super().__init__(response or Response())
        self.phase = phase
        self.released = threading.Event()

    def request(self, method, path, *, headers):
        if self.phase == "connect":
            self.released.wait(5)
            raise OSError("socket closed by watchdog")
        super().request(method, path, headers=headers)

    def getresponse(self):
        if self.phase == "headers":
            self.released.wait(5)
            raise OSError("socket closed by watchdog")
        return super().getresponse()

    def close(self):
        self.closed = True
        self.released.set()


class Network:
    """Connection factory keyed by pinned address; records every socket attempt."""

    def __init__(self, plan):
        self.plan = {address: list(items) for address, items in plan.items()}
        self.calls = []
        self.connections = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        item = self.plan[kwargs["address"]].pop(0)
        connection = item if isinstance(item, Connection) else Connection(item)
        self.connections.append(connection)
        return connection

    @property
    def addresses(self):
        return [call["address"] for call in self.calls]


class AddressFallbackTests(unittest.TestCase):
    def fetch(self, network, resolver, url="https://jobs.example/job", **kwargs):
        return fetch_url(url, resolver=resolver, connection_factory=network, **kwargs)

    def failure(self, network, resolver, code, **kwargs):
        with self.assertRaises(FetchError) as raised:
            self.fetch(network, resolver, **kwargs)
        self.assertEqual(raised.exception.code, code)
        return raised.exception

    def test_resolve_returns_deduplicated_validated_tuple_with_family_diversity(self):
        from job_watcher.web_reader.safe_http import _resolve

        resolver = answers(PUBLIC, PUBLIC, SECOND, "::ffff:" + PUBLIC, V6, V6, V6_SECOND)
        self.assertEqual(_resolve("jobs.example", 443, resolver), (PUBLIC, V6, SECOND, V6_SECOND))
        self.assertEqual(
            _resolve("jobs.example", 443, answers(V6, PUBLIC, V6_SECOND)),
            (V6, PUBLIC, V6_SECOND),
        )
        self.assertEqual(_resolve(PUBLIC, 443, answers()), (PUBLIC,))
        # Deterministic: the same answer set always yields the same order.
        self.assertEqual(
            _resolve("jobs.example", 443, resolver), _resolve("jobs.example", 443, resolver)
        )

    def test_first_address_connect_failure_falls_back_to_second_address(self):
        network = Network({PUBLIC: [Refused()], SECOND: [Response()]})
        with patch("job_watcher.web_reader.safe_http.Thread", wraps=threading.Thread) as workers:
            document = self.fetch(network, answers(PUBLIC, SECOND))
        self.assertEqual(document.body, b"<html>Job</html>")
        self.assertEqual(document.attempts, 2)
        self.assertEqual(network.addresses, [PUBLIC, SECOND])
        self.assertEqual({call["host"] for call in network.calls}, {"jobs.example"})
        self.assertEqual(network.connections[1].requests[0][2]["Host"], "jobs.example")
        self.assertTrue(all(connection.closed for connection in network.connections))
        # Fallback stays inside the single bounded worker for this hop.
        self.assertEqual(workers.call_count, 1)

    def test_first_address_header_stall_is_capped_then_second_address_succeeds(self):
        stalled = Stalled("headers")
        network = Network({PUBLIC: [stalled], SECOND: [Response()]})
        started = time.monotonic()
        document = self.fetch(
            network,
            answers(PUBLIC, SECOND),
            timeout_seconds=3,
            total_timeout_seconds=5,
            address_timeout_seconds=0.05,
        )
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(document.status, 200)
        self.assertEqual(document.attempts, 2)
        self.assertTrue(stalled.closed)
        self.assertEqual(network.addresses, [PUBLIC, SECOND])

    def test_first_address_connect_stall_is_capped_then_second_address_succeeds(self):
        network = Network({PUBLIC: [Stalled("connect")], SECOND: [Response()]})
        document = self.fetch(
            network, answers(PUBLIC, SECOND), timeout_seconds=3, address_timeout_seconds=0.05
        )
        self.assertEqual((document.status, document.attempts), (200, 2))

    def test_ipv6_failure_falls_back_to_ipv4_alternative(self):
        unreachable = OSError(101, "Network is unreachable")
        network = Network({V6: [Refused(unreachable)], PUBLIC: [Response()]})
        document = self.fetch(network, answers(V6, V6, V6_SECOND, PUBLIC))
        self.assertEqual(document.status, 200)
        self.assertEqual(network.addresses, [V6, PUBLIC])

    def test_at_most_two_addresses_per_hop_and_all_failures_are_safe(self):
        network = Network({PUBLIC: [Refused()], SECOND: [Refused()], THIRD: [Response()]})
        error = self.failure(network, answers(PUBLIC, SECOND, THIRD), "connection_error")
        self.assertEqual(network.addresses, [PUBLIC, SECOND])
        self.assertEqual((error.stage, error.attempts, error.host), ("connect", 2, "jobs.example"))
        self.assertNotIn("private detail", str(error))
        self.assertNotIn(PUBLIC, str(error))

    def test_max_address_attempts_one_disables_fallback(self):
        network = Network({PUBLIC: [Refused()], SECOND: [Response()]})
        error = self.failure(
            network, answers(PUBLIC, SECOND), "connection_error", max_address_attempts=1
        )
        self.assertEqual((network.addresses, error.attempts), ([PUBLIC], 1))

    def test_total_socket_attempts_are_capped_across_redirect_hops(self):
        def redirect(path):
            return Response(status=302, headers={"Location": path})

        network = Network(
            {
                PUBLIC: [Refused(), Refused(), Refused(), Refused()],
                SECOND: [redirect("/a"), redirect("/b"), redirect("/c"), Response()],
            }
        )
        error = self.failure(network, answers(PUBLIC, SECOND), "attempt_limit")
        self.assertEqual(len(network.calls), 6)
        self.assertEqual(error.attempts, 6)
        network = Network({PUBLIC: [Refused(), Refused()], SECOND: [redirect("/a"), Response()]})
        error = self.failure(
            network, answers(PUBLIC, SECOND), "connection_error", max_total_attempts=3
        )
        self.assertEqual(network.addresses, [PUBLIC, SECOND, PUBLIC])
        self.assertEqual((error.stage, error.attempts), ("connect", 3))

    def test_mixed_private_answer_blocks_every_public_alternative_with_zero_sockets(self):
        for bad in ["10.0.0.7", "::1", "fd00::1", "::ffff:127.0.0.1", "169.254.169.254"]:
            with self.subTest(bad=bad):
                network = Network({})
                error = self.failure(
                    network, answers(PUBLIC, SECOND, V6, bad, THIRD), "blocked_address"
                )
                self.assertEqual(network.calls, [])
                self.assertEqual((error.stage, error.attempts), ("dns", 0))

    def test_malformed_answer_blocks_whole_set_before_contact(self):
        rows = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 443)),
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", (SECOND, 443)),
        ]
        network = Network({})
        self.failure(network, lambda *args, **kwargs: rows, "blocked_address")
        self.assertEqual(network.calls, [])

    def test_redirect_rebinding_to_private_answer_opens_no_new_socket(self):
        replies = iter([(PUBLIC, SECOND), (SECOND, "192.168.1.5")])

        def resolver(host, port, *, type):
            return answers(*next(replies))(host, port, type=type)

        network = Network({PUBLIC: [Response(status=302, headers={"Location": "/next"})]})
        error = self.failure(network, resolver, "blocked_address")
        self.assertEqual(network.addresses, [PUBLIC])
        self.assertEqual((error.stage, error.attempts), ("dns", 1))

    def test_certificate_error_fails_closed_without_alternate_address(self):
        error = ssl.SSLCertVerificationError("hostname mismatch secret")
        network = Network({PUBLIC: [Refused(error)], SECOND: [Response()]})
        failure = self.failure(network, answers(PUBLIC, SECOND), "tls_error")
        self.assertEqual(network.addresses, [PUBLIC])
        self.assertEqual(failure.attempts, 1)
        self.assertNotIn("secret", str(failure))

    def test_access_refusals_challenges_and_valid_responses_are_never_retried_elsewhere(self):
        for response, code in [
            (Response(b"denied", status=403), "http_error"),
            (Response(b"denied", status=999), "http_error"),
            (Response(b"challenge", status=429, headers={"Retry-After": "30"}), "http_error"),
            (
                Response(b"challenge", status=503, headers={"Content-Type": "text/html"}),
                "http_error",
            ),
            (Response(headers={"Content-Type": "image/png"}), "unsupported_content_type"),
            (Response(status=302), "invalid_response"),
        ]:
            with self.subTest(status=response.status, code=code):
                network = Network({PUBLIC: [response], SECOND: [Response()]})
                error = self.failure(network, answers(PUBLIC, SECOND), code)
                self.assertEqual(network.addresses, [PUBLIC])
                self.assertEqual(error.attempts, 1)

    def test_partial_bodies_are_discarded_surfaced_and_never_retried(self):
        class Reset(Response):
            def read(self, size):
                if self.stream.tell():
                    raise ConnectionResetError("private detail")
                return self.stream.read(4)

        class Incomplete(Response):
            def read(self, size):
                raise http.client.IncompleteRead(b"<html>", 20)

        for response in [
            Reset(b"<html>Job</html>"),
            Incomplete(),
            Response(b"<html>", headers={"Content-Type": "text/html", "Content-Length": "40"}),
        ]:
            with self.subTest(response=type(response).__name__):
                network = Network({PUBLIC: [response], SECOND: [Response()]})
                error = self.failure(network, answers(PUBLIC, SECOND), "partial_response")
                self.assertEqual(network.addresses, [PUBLIC])
                self.assertEqual((error.stage, error.attempts), ("body", 1))
                self.assertNotIn("private detail", str(error))
                self.assertNotIn("html", str(error))

    def test_accepted_body_reads_use_remaining_hop_budget_not_address_cap(self):
        class SlowBody(Response):
            def read(self, size):
                time.sleep(0.03)
                return super().read(size)

        network = Network({PUBLIC: [SlowBody()], SECOND: [Response()]})
        document = self.fetch(
            network, answers(PUBLIC, SECOND), timeout_seconds=2, address_timeout_seconds=0.02
        )
        self.assertEqual((document.body, document.attempts), (b"<html>Job</html>", 1))

    def test_body_timeout_reports_body_stage_without_fallback(self):
        release = threading.Event()

        class StuckBody(Response):
            def read(self, size):
                release.wait(2)
                return b""

        network = Network({PUBLIC: [StuckBody()], SECOND: [Response()]})
        try:
            error = self.failure(
                network,
                answers(PUBLIC, SECOND),
                "timeout",
                timeout_seconds=0.1,
                address_timeout_seconds=0.02,
            )
        finally:
            release.set()
        self.assertEqual((error.stage, network.addresses), ("body", [PUBLIC]))

    def test_final_candidate_keeps_remaining_hop_budget_for_slow_headers(self):
        class SlowHeaders(Connection):
            def getresponse(self):
                time.sleep(0.1)
                return self.response

        network = Network({PUBLIC: [SlowHeaders(Response())]})
        document = self.fetch(
            network, answers(PUBLIC), timeout_seconds=2, address_timeout_seconds=0.02
        )
        self.assertEqual((document.status, document.attempts), (200, 1))

    def test_fallback_never_extends_hop_or_total_deadline(self):
        for options in [
            dict(timeout_seconds=0.12, total_timeout_seconds=5),
            dict(timeout_seconds=5, total_timeout_seconds=0.12),
        ]:
            with self.subTest(options=options):
                first, second = Stalled("headers"), Stalled("headers")
                network = Network({PUBLIC: [first], SECOND: [second]})
                started = time.monotonic()
                error = self.failure(
                    network,
                    answers(PUBLIC, SECOND),
                    "timeout",
                    address_timeout_seconds=0.08,
                    **options,
                )
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertTrue(first.closed and second.closed)
                self.assertEqual((error.stage, error.attempts), ("headers", 2))

    def test_stage_metadata_for_dns_connect_tls_and_headers(self):
        def failed(*args, **kwargs):
            raise socket.gaierror("secret")

        self.assertEqual(self.failure(Network({}), failed, "dns_error").stage, "dns")
        error = self.failure(Network({PUBLIC: [Refused()]}), answers(PUBLIC), "connection_error")
        self.assertEqual(error.stage, "connect")
        error = self.failure(
            Network({PUBLIC: [Refused(ssl.SSLError("secret"))]}), answers(PUBLIC), "tls_error"
        )
        self.assertEqual(error.stage, "tls")
        error = self.failure(
            Network({PUBLIC: [Connection(socket.timeout("x"))]}),
            answers(PUBLIC),
            "timeout",
        )
        self.assertEqual((error.stage, error.attempts), ("headers", 1))

    def test_fallback_limits_are_validated(self):
        for key, value in [
            ("max_address_attempts", 0),
            ("max_address_attempts", True),
            ("max_total_attempts", 0),
            ("max_total_attempts", 1.5),
            ("address_timeout_seconds", 0),
            ("address_timeout_seconds", float("inf")),
        ]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.fetch(Network({}), answers(PUBLIC), **{key: value})

    def test_pinned_sockets_use_each_validated_ip_and_original_tls_hostname(self):
        refused, accepted = unittest.mock.MagicMock(), unittest.mock.MagicMock()
        refused.connect.side_effect = ConnectionRefusedError("private")
        tls_socket = unittest.mock.MagicMock()
        tls_socket.makefile.return_value = io.BytesIO(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 3\r\n\r\njob"
        )
        context = unittest.mock.MagicMock()
        context.wrap_socket.return_value = tls_socket
        with (
            patch(
                "job_watcher.web_reader.safe_http.socket.socket", side_effect=[refused, accepted]
            ) as sockets,
            patch(
                "job_watcher.web_reader.safe_http.ssl.create_default_context", return_value=context
            ),
        ):
            document = fetch_url("https://jobs.example/job", resolver=answers(V6, PUBLIC))
        self.assertEqual((document.body, document.attempts), (b"job", 2))
        self.assertEqual(
            sockets.call_args_list,
            [
                unittest.mock.call(socket.AF_INET6, socket.SOCK_STREAM),
                unittest.mock.call(socket.AF_INET, socket.SOCK_STREAM),
            ],
        )
        refused.connect.assert_called_once_with((V6, 443, 0, 0))
        accepted.connect.assert_called_once_with((PUBLIC, 443))
        refused.close.assert_called()
        context.wrap_socket.assert_called_once_with(accepted, server_hostname="jobs.example")

    def test_real_certificate_failure_on_first_ip_never_contacts_second(self):
        first, second = unittest.mock.MagicMock(), unittest.mock.MagicMock()
        context = unittest.mock.MagicMock()
        context.wrap_socket.side_effect = ssl.SSLCertVerificationError("mismatch")
        with (
            patch(
                "job_watcher.web_reader.safe_http.socket.socket", side_effect=[first, second]
            ) as sockets,
            patch(
                "job_watcher.web_reader.safe_http.ssl.create_default_context", return_value=context
            ),
        ):
            with self.assertRaises(FetchError) as raised:
                fetch_url("https://jobs.example/job", resolver=answers(PUBLIC, SECOND))
        self.assertEqual(
            (raised.exception.code, raised.exception.stage, raised.exception.attempts),
            ("tls_error", "tls", 1),
        )
        self.assertEqual(sockets.call_count, 1)
        second.connect.assert_not_called()

    def test_real_tls_handshake_timeout_is_tls_stage_and_may_use_second_ip(self):
        first, second = unittest.mock.MagicMock(), unittest.mock.MagicMock()
        tls_socket = unittest.mock.MagicMock()
        tls_socket.makefile.return_value = io.BytesIO(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 3\r\n\r\njob"
        )
        context = unittest.mock.MagicMock()
        context.wrap_socket.side_effect = [TimeoutError("handshake"), tls_socket]
        with (
            patch("job_watcher.web_reader.safe_http.socket.socket", side_effect=[first, second]),
            patch(
                "job_watcher.web_reader.safe_http.ssl.create_default_context", return_value=context
            ),
        ):
            document = fetch_url("https://jobs.example/job", resolver=answers(PUBLIC, SECOND))
        self.assertEqual((document.body, document.attempts), (b"job", 2))
        second.connect.assert_called_once_with((SECOND, 443))
        with (
            patch("job_watcher.web_reader.safe_http.socket.socket", return_value=first),
            patch(
                "job_watcher.web_reader.safe_http.ssl.create_default_context", return_value=context
            ),
        ):
            context.wrap_socket.side_effect = TimeoutError("handshake")
            with self.assertRaises(FetchError) as raised:
                fetch_url("https://jobs.example/job", resolver=answers(PUBLIC))
        self.assertEqual((raised.exception.code, raised.exception.stage), ("timeout", "tls"))

    def test_playrix_like_shell_reaches_transport_success_but_no_complete_content(self):
        from job_watcher.web_reader.job_pages import PageError, extract_job_page

        network = Network({PUBLIC: [Stalled("connect")], SECOND: [Response(JS_SHELL)]})
        url = "https://studio.example/job/open/dev/engineer-games"
        document = self.fetch(
            network, answers(PUBLIC, SECOND), url=url, address_timeout_seconds=0.05
        )
        self.assertEqual((document.status, document.attempts), (200, 2))
        try:
            page = extract_job_page(document.url, document.body, document.content_type)
        except PageError as error:
            self.assertEqual(error.code, "render_required")
        else:
            self.assertEqual((page.jobs, page.candidate_links, page.discovery), ((), (), None))
