"""Render gateway: the renderer's only network peer and the worker's control endpoint.

It holds only the shared control secret: no database or broker credentials.
Three listeners, each bound to one network address:

* control (render-control network): ``POST /v1/render`` and ``GET /v1/health``,
  bearer secret, one request per connection;
* handoff (render network): ``POST /v1/selftest``, ``GET /v1/job`` (long poll) and
  ``POST /v1/result`` for the renderer driver, which holds no secret;
* proxy (render network): the per-session policy proxy for every browser request.

HTTP parsing is a strict minimal HTTP/1.1 subset (no ``http.server``): CRLF only,
no obs-fold, no Transfer-Encoding or Expect, one Content-Length, bounded request
lines, header blocks and bodies. Every outbound request reuses the unchanged
``safe_http`` primitives (``_url``, ``_resolve``, ``_PinnedConnection``,
``_headers``, ``_body``). Exactly one render session exists at a time; closing it
closes every client and outbound socket it touched. Logs carry counters and
policy codes only: never URLs, page bodies, DOM or the secret.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
import fcntl
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urljoin, urlsplit
from uuid import UUID, uuid4

from pydantic import ValidationError

from job_watcher.contracts.rendering import (
    RESULT_OVERHEAD_BYTES,
    DriverResultV1,
    HealthChecks,
    RenderCounters,
    RenderHealthV1,
    RenderJobV1,
    RenderRequestV1,
    RenderResultV1,
    RendererLock,
    RendererSelfTestV1,
)
from . import safe_http

MAX_LINE = 8192
MAX_HEADER_BYTES = 16384
MAX_HEADERS = 64
CONTROL_BODY = 65536
SELFTEST_BODY = 16384
# Every request (line, headers and body) must arrive within this many seconds,
# however slowly its bytes trickle in; an idle connection closes quietly.
REQUEST_SECONDS = 10.0
# A driver result has one JSON object and one short list around its strings.
RESULT_SKELETON_BYTES = 4096
RESULT_CONTAINERS = 4
_JSON_STRING = re.compile(rb'"[^"\\]*(?:\\.[^"\\]*)*"', re.DOTALL)
# A stuck OS resolver keeps its slot until it really exits (as in safe_http), so
# lookups that timed out for their caller cannot accumulate threads.
DNS_SLOTS = threading.BoundedSemaphore(2)
ALLOWED_MIMES = safe_http._MIMES | {
    "text/javascript",
    "application/javascript",
    "application/x-javascript",
    "text/css",
}
FORWARD_HEADERS = ("accept", "accept-language")
USER_AGENT = "JobMagnique-Renderer/1"
COOLDOWN_DEFAULT = 60
COOLDOWN_MAX = 3600
# A fresh renderer container may still be starting (one render per container).
PICKUP_SECONDS = 20.0
POLL_SECONDS = 20.0
SELFTEST_MAX_AGE = 600.0
ISOLATION_CACHE = 60.0
MAX_DENIALS = 64
MAX_LOG = 512
_SAFE_HOST = re.compile(r"[a-z0-9.:-]{1,253}")
_TOKEN = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_METHOD = re.compile(rb"[A-Z]{1,16}")
_TARGET = re.compile(rb"[\x21-\x7e]{1,8192}")
_SINGLETON = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
        "authorization",
        "proxy-authorization",
        "content-type",
        "expect",
    }
)
_REASONS = {
    200: "OK",
    204: "No Content",
    301: "Moved Permanently",
    302: "Found",
    303: "See Other",
    307: "Temporary Redirect",
    308: "Permanent Redirect",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    409: "Conflict",
    413: "Content Too Large",
    415: "Unsupported Media Type",
    417: "Expectation Failed",
    421: "Misdirected Request",
    429: "Too Many Requests",
    431: "Request Header Fields Too Large",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
    505: "HTTP Version Not Supported",
    508: "Loop Detected",
}


def _utcnow():
    return datetime.now(UTC)


def log(**fields):
    sys.stdout.write(json.dumps({"svc": "render-gateway", **fields}, sort_keys=True) + "\n")
    sys.stdout.flush()


# --- strict HTTP/1.1 subset -------------------------------------------------


class HTTPError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class Request:
    method: str
    target: str
    headers: dict
    body: bytes


class Reader:
    """Socket reader with an explicit buffer, so leftovers are detectable.

    With ``seconds`` every request has an absolute deadline (not a per-recv
    timeout), so a client trickling bytes cannot hold a connection slot.
    """

    def __init__(self, sock, seconds=None):
        self.sock = sock
        self.buffer = b""
        self.deadline = None
        self.fresh = True
        if seconds is not None:
            self.expire_in(seconds)

    def expire_in(self, seconds):
        """Start the deadline of the next request on this connection."""
        self.deadline = time.monotonic() + seconds
        self.fresh = not self.buffer

    def _expired(self):
        # No byte of a new request: an idle connection simply closes.
        if self.fresh and not self.buffer:
            return False
        raise HTTPError(408, "request_timeout")

    def _fill(self):
        if self.deadline is None:
            block = self.sock.recv(65536)
        else:
            left = self.deadline - time.monotonic()
            if left <= 0:
                return self._expired()
            idle = self.sock.gettimeout()
            self.sock.settimeout(left if idle is None else min(idle, left))
            try:
                block = self.sock.recv(65536)
            except TimeoutError:
                if time.monotonic() < self.deadline:
                    raise
                return self._expired()
            finally:
                self.sock.settimeout(idle)
        if not block:
            return False
        self.buffer += block
        self.fresh = False
        return True

    def readline(self, limit):
        while True:
            index = self.buffer.find(b"\n", 0, limit + 1)
            if index >= 0:
                line, self.buffer = self.buffer[: index + 1], self.buffer[index + 1 :]
                return line
            if len(self.buffer) > limit:
                raise HTTPError(431, "line_too_long")
            if not self._fill():
                if self.buffer:
                    raise HTTPError(400, "incomplete_request")
                return b""

    def read(self, size):
        while len(self.buffer) < size:
            if not self._fill():
                raise HTTPError(400, "incomplete_body")
        block, self.buffer = self.buffer[:size], self.buffer[size:]
        return block

    def pending(self):
        return bool(self.buffer)


def _line(reader):
    line = reader.readline(MAX_LINE)
    if not line:
        raise HTTPError(400, "incomplete_request")
    if not line.endswith(b"\r\n") or b"\r" in line[:-2] or b"\n" in line[:-2]:
        raise HTTPError(400, "bare_line_ending")
    return line[:-2]


def read_request(reader, *, max_body=0):
    """Parse one request, or return None on a clean close before any byte."""
    head = read_head(reader)
    if head is None:
        return None
    return read_body(reader, *head, max_body=max_body)


def read_body(reader, request, size, *, max_body):
    if size > max_body:
        raise HTTPError(413, "body_too_large")
    body = reader.read(size) if size else b""
    return Request(request.method, request.target, request.headers, body)


def read_head(reader):
    """Parse a request line and header block; returns (request, body size) or None."""
    first = reader.readline(MAX_LINE)
    if not first:
        return None
    if not first.endswith(b"\r\n") or b"\r" in first[:-2]:
        raise HTTPError(400, "bare_line_ending")
    parts = first[:-2].split(b" ")
    if len(parts) != 3:
        raise HTTPError(400, "invalid_request_line")
    method, target, version = parts
    if not _METHOD.fullmatch(method):
        raise HTTPError(400, "invalid_method")
    if version != b"HTTP/1.1":
        raise HTTPError(505, "http_version")
    if not _TARGET.fullmatch(target):
        raise HTTPError(400, "invalid_target")
    headers = {}
    total = count = 0
    while True:
        line = _line(reader)
        if line == b"":
            break
        total += len(line) + 2
        count += 1
        if total > MAX_HEADER_BYTES or count > MAX_HEADERS:
            raise HTTPError(431, "headers_too_large")
        if line[:1] in (b" ", b"\t"):
            raise HTTPError(400, "obsolete_line_folding")
        name, separator, value = line.partition(b":")
        if not separator or not _TOKEN.fullmatch(name):
            raise HTTPError(400, "invalid_header")
        value = value.strip(b" \t")
        if any((byte < 0x20 and byte != 0x09) or byte == 0x7F for byte in value):
            raise HTTPError(400, "invalid_header")
        key = name.decode("ascii").lower()
        text = value.decode("latin-1")
        if key in headers:
            if key in _SINGLETON:
                raise HTTPError(400, "duplicate_header")
            headers[key] += ", " + text
        else:
            headers[key] = text
    if "transfer-encoding" in headers:
        raise HTTPError(400, "transfer_encoding")
    if "expect" in headers:
        raise HTTPError(417, "expect_unsupported")
    if "host" not in headers:
        raise HTTPError(400, "missing_host")
    size = 0
    if "content-length" in headers:
        length = headers["content-length"]
        if not re.fullmatch(r"[0-9]{1,10}", length):
            raise HTTPError(400, "invalid_length")
        size = int(length)
    return Request(method.decode("ascii"), target.decode("ascii"), headers, b""), size


def _bounded_json(body):
    """Cheap shape check before any JSON parse: outside its strings, a driver
    result is one small object with at most a short list in it."""
    skeleton = _JSON_STRING.sub(b'""', body)
    return (
        len(skeleton) <= RESULT_SKELETON_BYTES
        and skeleton.count(b"[") + skeleton.count(b"{") <= RESULT_CONTAINERS
    )


def _safe_header(value):
    return isinstance(value, str) and not any(c in value for c in "\r\n\0") and len(value) < 1024


def write_response(sock, status, body=b"", headers=(), *, close=False, head=False):
    lines = [f"HTTP/1.1 {status} {_REASONS.get(status, 'Status')}"]
    for key, value in headers:
        if _safe_header(key) and _safe_header(value):
            lines.append(f"{key}: {value}")
    lines += [f"Content-Length: {len(body)}", "Cache-Control: no-store"]
    if close:
        lines.append("Connection: close")
    data = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    sock.sendall(data if head else data + body)


def _json(sock, status, value, *, close=True):
    body = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()
    write_response(sock, status, body, [("Content-Type", "application/json")], close=close)


def _error(sock, status, code, *, head=False):
    write_response(
        sock,
        status,
        code.encode(),
        [("Content-Type", "text/plain"), ("X-Policy", code)],
        close=True,
        head=head,
    )


# --- per-session policy proxy -----------------------------------------------


class Deny(Exception):
    def __init__(self, status, code, host=None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.host = host


class _Counting:
    """Counts wire bytes read by safe_http._body against the session budget."""

    def __init__(self, response):
        self.response = response
        self.wire = 0

    def read(self, amount):
        block = self.response.read(amount)
        self.wire += len(block)
        return block


class _Hop:
    """The safe_http._body attempt interface, bounded by the session."""

    def __init__(self, host, deadline, session):
        self.host = host
        self.deadline = deadline
        self.session = session

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0 or self.session.closed.is_set():
            raise safe_http.FetchError("timeout", host=self.host)
        return left


def _cooldown_seconds(value, now):
    value = safe_http._retry_after(value)
    if value is None:
        return COOLDOWN_DEFAULT
    if value.isdigit():
        return min(int(value), COOLDOWN_MAX)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            return COOLDOWN_DEFAULT
        return max(0, min((when - now).total_seconds(), COOLDOWN_MAX))
    except (ValueError, TypeError, OverflowError):
        return COOLDOWN_DEFAULT


class Session:
    """One render: budgets, slots, cooldowns, counters and every socket it opened."""

    def __init__(self, request, *, resolver, connection_factory, wall=_utcnow):
        budgets = request.budgets
        self.id = uuid4()
        self.request = request
        self.budgets = budgets
        self.resolver = resolver
        self.factory = connection_factory
        self.wall = wall
        self.started_at = wall()
        allowed = (request.deadline_at - self.started_at).total_seconds()
        self.deadline = time.monotonic() + max(0.0, min(budgets.total_seconds, allowed))
        self.lock = threading.Lock()
        self.counters = dict(requests=0, wire_bytes=0, decoded_bytes=0, denied=0, outbound=0)
        self.reserved = 0
        self.redirects = 0
        self.denials = []
        self.cooldowns = {}
        self.host_locks = {}
        self.global_slots = threading.BoundedSemaphore(budgets.global_outbound)
        self.sockets = set()
        self.log = []
        self.closed = threading.Event()
        self.picked = threading.Event()
        self.done = threading.Event()
        self.picked_by = None
        self.driver_result = None

    def remaining(self):
        return max(0.0, self.deadline - time.monotonic())

    def _record(self, **entry):
        if len(self.log) < MAX_LOG:
            self.log.append(entry)

    def register(self, item):
        with self.lock:
            if self.closed.is_set():
                raise Deny(503, "session_closed")
            self.sockets.add(item)

    def unregister(self, item):
        with self.lock:
            self.sockets.discard(item)

    def close(self):
        with self.lock:
            self.closed.set()
            items, self.sockets = list(self.sockets), set()
        for item in items:
            transport = getattr(item, "sock", item)
            try:
                if transport is not None:
                    transport.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                item.close()
            except OSError:
                pass

    def admit(self):
        """Count a request before any DNS or socket work."""
        with self.lock:
            if self.closed.is_set() or time.monotonic() >= self.deadline:
                raise Deny(504, "session_deadline")
            if self.counters["requests"] >= self.budgets.max_requests:
                raise Deny(429, "request_budget")
            used = max(self.counters["decoded_bytes"], self.counters["wire_bytes"])
            if used + self.reserved >= self.budgets.max_bytes:
                raise Deny(429, "byte_budget")
            self.counters["requests"] += 1

    def resolve(self, host, port, deadline):
        """Validated DNS answers, bounded by the hop deadline and the session."""
        if self.closed.is_set() or not DNS_SLOTS.acquire(
            timeout=max(0.0, deadline - time.monotonic())
        ):
            raise Deny(504, "timeout", host)
        outcome = {}
        done = threading.Event()

        def run():
            try:
                outcome["value"] = safe_http._resolve(host, port, self.resolver)
            except safe_http.FetchError as error:
                outcome["error"] = error
            except Exception:
                outcome["error"] = safe_http.FetchError("dns_error", host=host)
            finally:
                DNS_SLOTS.release()
                done.set()

        try:
            threading.Thread(target=run, daemon=True, name="render-dns").start()
        except BaseException:
            DNS_SLOTS.release()
            raise
        while not done.wait(min(0.25, max(0.0, deadline - time.monotonic()))):
            if self.closed.is_set() or time.monotonic() >= deadline:
                raise Deny(504, "timeout", host)
        if self.closed.is_set():
            raise Deny(504, "timeout", host)
        if "error" in outcome:
            error = outcome["error"]
            status = 403 if error.code == "blocked_address" else 502
            raise Deny(status, error.code, error.host or host)
        return outcome["value"]

    def deny(self, denial):
        host = denial.host if isinstance(denial.host, str) else None
        if host is not None and not _SAFE_HOST.fullmatch(host):
            host = None  # never let a page-chosen name break the result contract
        with self.lock:
            self.counters["denied"] += 1
            entry = {"code": denial.code, "host": host}
            if len(self.denials) < MAX_DENIALS and entry not in self.denials:
                self.denials.append(entry)
            self._record(event="deny", code=denial.code, host=host, status=denial.status)

    def allow(self, host, method, status, size):
        with self.lock:
            self._record(event="allow", host=host, method=method, status=status, bytes=size)

    def cooldown_list(self):
        with self.lock:
            return [
                {"host": host, "retry_at": at[1]} for host, at in sorted(self.cooldowns.items())
            ]

    def exchange(self, method, url, forward):
        try:
            parts = safe_http._url(url)
        except safe_http.FetchError as error:
            raise Deny(403, error.code, error.host) from None
        host = parts[2]
        with self.lock:
            until = self.cooldowns.get(host)
            if until and time.monotonic() < until[0]:
                raise Deny(503, "host_cooldown", host)
            host_lock = self.host_locks.setdefault(host, threading.Lock())
        deadline = min(self.deadline, time.monotonic() + self.budgets.render_seconds)
        if not host_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise Deny(504, "host_slot_timeout", host)
        try:
            if not self.global_slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
                raise Deny(504, "global_slot_timeout", host)
            try:
                return self._exchange(method, parts, deadline, forward)
            finally:
                self.global_slots.release()
        finally:
            host_lock.release()

    def _exchange(self, method, parts, deadline, forward):
        normalized, scheme, host, port, path = parts
        hop = _Hop(host, deadline, self)
        addresses = self.resolve(host, port, deadline)[:2]
        try:
            hop.remaining()
        except safe_http.FetchError as error:
            raise Deny(504, error.code, host) from None
        last = None
        for address in addresses:
            connection = None
            try:
                connection = self.factory(
                    scheme=scheme,
                    host=host,
                    port=port,
                    address=address,
                    timeout=min(hop.remaining(), 5),
                )
                # Never let http.client re-open a socket the session closed.
                connection.auto_open = 0
                self.register(connection)
                connection.connect()
                with self.lock:
                    if self.closed.is_set():
                        raise Deny(504, "session_closed", host)
                    self.counters["outbound"] += 1
                    self._record(event="outbound", host=host, method=method)
                headers = {
                    "Host": host,
                    "User-Agent": USER_AGENT,
                    "Accept-Encoding": "gzip, deflate",
                    "Connection": "close",
                }
                headers.update(forward)
                connection.request(method, path, headers=headers)
                transport = getattr(connection, "sock", None)
                if transport is not None:
                    transport.settimeout(hop.remaining())
                response = connection.getresponse()
            except Deny:
                self._drop(connection)
                raise
            except ssl.SSLError:
                self._drop(connection)
                raise Deny(502, "tls_error", host) from None
            except safe_http.FetchError as error:
                self._drop(connection)
                raise Deny(504, error.code, host) from None
            except http.client.HTTPException:
                self._drop(connection)
                raise Deny(502, "invalid_response", host) from None
            except OSError as error:
                self._drop(connection)
                if self.closed.is_set() or time.monotonic() >= deadline:
                    raise Deny(504, "timeout", host) from None
                last = error
                continue
            try:
                return self._response(method, normalized, host, response, hop)
            finally:
                self._drop(connection)
        raise Deny(502, "connection_error" if last else "no_address", host)

    def _drop(self, connection):
        if connection is not None:
            self.unregister(connection)
            connection.close()

    def _response(self, method, normalized, host, response, hop):
        try:
            headers = safe_http._headers(response, host)
        except safe_http.FetchError as error:
            raise Deny(502, error.code, host) from None
        status = response.status
        if status in (429, 503):
            seconds = _cooldown_seconds(headers.get("retry-after"), self.wall())
            with self.lock:
                self.cooldowns[host] = (
                    time.monotonic() + seconds,
                    self.wall() + timedelta(seconds=seconds),
                )
        if status in safe_http._REDIRECTS:
            location = headers.get("location")
            if not location:
                raise Deny(502, "invalid_response", host)
            with self.lock:
                if self.redirects >= self.budgets.max_redirects:
                    raise Deny(508, "redirect_limit", host)
                self.redirects += 1
            try:
                target = safe_http._url(urljoin(normalized, location))[0]
            except safe_http.FetchError as error:
                raise Deny(403, "redirect_" + error.code, error.host or host) from None
            return status, [("Location", target)], b""
        mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if not 200 <= status < 300:
            # Error bodies are never read or forwarded.
            return status, [("Content-Type", "text/plain")], b""
        if mime not in ALLOWED_MIMES:
            raise Deny(415, "unsupported_content_type", host)
        with self.lock:
            used = max(self.counters["decoded_bytes"], self.counters["wire_bytes"])
            limit = max(
                0,
                min(self.budgets.max_response_bytes, self.budgets.max_bytes - used - self.reserved),
            )
            self.reserved += limit
        counting = _Counting(response)
        body = b""
        try:
            if method != "HEAD":
                body = safe_http._body(counting, headers, limit, hop)
        except safe_http.FetchError as error:
            code = error.code
            if code == "response_too_large" and limit < self.budgets.max_response_bytes:
                code = "byte_budget"
            raise Deny(504 if code == "timeout" else 502, code, host) from None
        finally:
            with self.lock:
                self.reserved -= limit
                self.counters["wire_bytes"] += counting.wire
                self.counters["decoded_bytes"] += len(body)
        out = [("Content-Type", headers.get("content-type", "application/octet-stream")[:200])]
        # CORS response headers pass through; credentials never flow.
        for key in ("access-control-allow-origin", "access-control-expose-headers"):
            if key in headers and len(headers[key]) < 256:
                out.append((key.title(), headers[key]))
        return status, out, body


# --- containment probes -------------------------------------------------------


def _interface_addresses():
    found = {}
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _, name in socket.if_nameindex():
            try:
                raw = fcntl.ioctl(probe.fileno(), 0x8915, struct.pack("256s", name[:15].encode()))
            except OSError:
                continue
            found[name] = socket.inet_ntoa(raw[20:24])
    finally:
        probe.close()
    return found


def _default_route_interfaces(route_file="/proc/net/route"):
    with open(route_file) as handle:
        rows = [line.split() for line in handle.read().splitlines()[1:]]
    return {row[0] for row in rows if len(row) > 2 and row[1] == "00000000"}


def _ipv6_exposed(interfaces, inet6_file="/proc/net/if_inet6", route_file="/proc/net/ipv6_route"):
    """A global or ULA IPv6 address, or an IPv6 default route, on these interfaces.

    Missing tables mean IPv6 is absent from the kernel; unparseable ones fail closed.
    """

    def table(path):
        try:
            with open(path) as handle:
                return [line.split() for line in handle.read().splitlines() if line.strip()]
        except FileNotFoundError:
            return []

    try:
        for fields in table(inet6_file):
            if len(fields) != 6:
                return True
            address = ipaddress.IPv6Address(bytes.fromhex(fields[0]))
            if fields[5] in interfaces and not address.is_link_local:
                return True
        for fields in table(route_file):
            if len(fields) != 10:
                return True
            if fields[0] == "0" * 32 and int(fields[1], 16) == 0 and fields[9] in interfaces:
                return True
    except ValueError:
        return True
    return False


def _arp_complete(address, arp_file="/proc/net/arp"):
    with open(arp_file) as handle:
        for line in handle.read().splitlines()[1:]:
            fields = line.split()
            if len(fields) >= 4 and fields[0] == address and fields[2] == "0x2":
                return True
    return False


class HostProbes:
    """Facts about this container's network namespace (fakeable in tests)."""

    def __init__(self, render_address, network_gateway):
        self.render_address = render_address
        self.network_gateway = network_gateway

    def ip_forward_disabled(self):
        try:
            return Path("/proc/sys/net/ipv4/ip_forward").read_text().strip() == "0"
        except OSError:
            return False

    def network_isolated(self):
        """The render bridge has no host address and no route leaves through it,
        over IPv4 or IPv6."""
        try:
            interfaces = _interface_addresses()
            render_interfaces = {n for n, a in interfaces.items() if a == self.render_address}
            if not render_interfaces or render_interfaces & _default_route_interfaces():
                return False
            if _ipv6_exposed(render_interfaces):
                return False
            for port in (22, 80, 443):
                probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                probe.settimeout(1.0)
                try:
                    probe.connect((self.network_gateway, port))
                    return False
                except ConnectionRefusedError:
                    return False
                except OSError:
                    pass
                finally:
                    probe.close()
            # A present host address answers ARP even when its firewall drops TCP.
            return not _arp_complete(self.network_gateway)
        except OSError:
            return False


# --- gateway -----------------------------------------------------------------


def _front_context():
    """Throwaway self-signed certificate for the browser leg only.

    The browser ignores errors on this leg (it can reach nothing but the
    gateway); origin TLS is always verified by safe_http's pinned connection.
    """
    with tempfile.TemporaryDirectory(prefix="render-front-") as directory:
        cert, key = Path(directory) / "front.pem", Path(directory) / "front.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-nodes",
                "-days",
                "2",
                "-subj",
                "/CN=render-front",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
    context.set_alpn_protocols(["http/1.1"])
    return context


def _unavailable(request, status, wall, identity=None):
    now = wall()
    return RenderResultV1(
        request_id=request.request_id,
        status=status,
        counters=RenderCounters(requests=0, wire_bytes=0, decoded_bytes=0, denied=0, outbound=0),
        renderer=identity,
        started_at=now,
        finished_at=now,
    )


class Gateway:
    def __init__(
        self,
        *,
        secret,
        lock,
        probes,
        resolver=socket.getaddrinfo,
        connection_factory=safe_http._PinnedConnection,
        front_context=None,
        wall=_utcnow,
        pickup_seconds=PICKUP_SECONDS,
        poll_seconds=POLL_SECONDS,
        request_seconds=REQUEST_SECONDS,
    ):
        if not isinstance(secret, bytes) or len(secret) < 32:
            raise ValueError("render control secret must have at least 32 bytes")
        self.secret = secret
        self.lock_file = lock
        self.probes = probes
        self.resolver = resolver
        self.factory = connection_factory
        self.front = front_context
        self.wall = wall
        self.pickup_seconds = pickup_seconds
        self.poll_seconds = poll_seconds
        self.request_seconds = request_seconds
        self.cond = threading.Condition()
        self.session = None
        self.instances = {}
        self.idle = set()
        self.latest_instance = None
        self.last = None
        self._isolation = (None, 0.0)
        self.stop = threading.Event()

    # Health -------------------------------------------------------------------

    def _lock(self):
        try:
            return RendererLock.model_validate_json(Path(self.lock_file).read_bytes())
        except (OSError, ValueError):
            return None

    def _isolated(self):
        value, at = self._isolation
        if value is None or time.monotonic() - at > ISOLATION_CACHE:
            value = bool(self.probes.network_isolated())
            self._isolation = (value, time.monotonic())
        return value

    def health(self):
        lock = self._lock()
        with self.cond:
            record = self.instances.get(self.latest_instance)
        # The most recently started renderer container passed its self-test;
        # next_job additionally hands each job only to a fresh, verified instance.
        selftest = bool(
            record and record[0].passed and time.monotonic() - record[1] <= SELFTEST_MAX_AGE
        )
        checks = HealthChecks(
            render_network_isolated=self._isolated(),
            ip_forward_disabled=bool(self.probes.ip_forward_disabled()),
            renderer_self_test=selftest,
            renderer_locked=bool(
                lock and record and record[0].identity and lock.matches(record[0].identity)
            ),
            lock_fresh=bool(lock and lock.fresh(self.wall().date())),
        )
        values = checks.model_dump()
        return RenderHealthV1(
            ready=all(values.values()),
            checks=checks,
            failures=[name for name, ok in values.items() if not ok],
            renderer=lock.identity() if lock else None,
        )

    # Render -------------------------------------------------------------------

    def render(self, request):
        with self.cond:
            if self.last and self.last[0] == request.request_id:
                return self.last[1]
            if self.session is not None:
                return _unavailable(request, "render_busy", self.wall)
        health = self.health()
        if not health.ready:
            log(event="render_refused", failures=health.failures)
            return _unavailable(request, "renderer_unavailable", self.wall, health.renderer)
        with self.cond:
            # Open the session only once a verified, unused renderer is polling,
            # so waiting for a container restart never eats the render budget.
            until = time.monotonic() + self.pickup_seconds
            while not self._renderer_waiting() and not self.stop.is_set():
                left = min(until, self._deadline(request)) - time.monotonic()
                if left <= 0:
                    return _unavailable(request, "renderer_unavailable", self.wall, health.renderer)
                self.cond.wait(left)
            if self.session is not None:
                return _unavailable(request, "render_busy", self.wall)
            session = Session(
                request, resolver=self.resolver, connection_factory=self.factory, wall=self.wall
            )
            self.session = session
            self.cond.notify_all()
        timer = threading.Timer(session.remaining(), session.close)
        timer.daemon = True
        timer.start()
        try:
            if not session.picked.wait(min(5.0, session.remaining())):
                status = "renderer_unavailable"
            elif not session.done.wait(session.remaining()) or session.driver_result is None:
                status = "renderer_cancelled" if self.stop.is_set() else "renderer_timeout"
            else:
                status = None
        finally:
            timer.cancel()
            session.close()
            with self.cond:
                self.session = None
                self.cond.notify_all()
        result = self._result(session, status, health)
        log(
            event="session",
            status=result.status,
            counters=result.counters.model_dump(),
            denials=sorted({d.code for d in result.denials}),
            seconds=round((result.finished_at - result.started_at).total_seconds(), 2),
        )
        with self.cond:
            self.last = (request.request_id, result)
        return result

    def _renderer_waiting(self):
        return any(
            self.instances.get(name)
            and self.instances[name][0].passed
            and not self.instances[name][2]
            for name in self.idle
        )

    def _deadline(self, request):
        return time.monotonic() + (request.deadline_at - self.wall()).total_seconds()

    def _result(self, session, status, health):
        driver = session.driver_result
        dom = final_url = http_status = None
        sandbox = False
        if status is None:
            status = driver.status
            sandbox = driver.sandbox_verified
            http_status = driver.http_status
            if driver.final_url is not None:
                try:
                    final_url = safe_http._url(driver.final_url)[0]
                except safe_http.FetchError:
                    final_url = None
                if final_url is not None and len(final_url) > 2048:
                    final_url = None
            if status == "rendered":
                # Complete-content rule: any denial, failed request or missing
                # settle signal leaves the page unaccepted.
                if (
                    session.counters["denied"]
                    or driver.policy_denials
                    or driver.failed_requests
                    or driver.settled not in {"quiet", "ready"}
                ):
                    status = "render_incomplete"
                elif not sandbox:
                    status = "renderer_unavailable"
                elif driver.dom is None or final_url is None:
                    status = "render_failed"
                elif http_status is None or not 200 <= http_status < 300:
                    status = "render_failed"
                elif len(driver.dom.encode("utf-8")) > session.budgets.max_dom_bytes:
                    status = "dom_too_large"
                else:
                    dom = driver.dom
        log_digest = hashlib.sha256(
            json.dumps(session.log, sort_keys=True, default=str).encode()
        ).hexdigest()
        with session.lock:
            counters = dict(session.counters)
            denials = list(session.denials)
        return RenderResultV1(
            request_id=session.request.request_id,
            status=status,
            final_url=final_url,
            http_status=http_status,
            dom=dom,
            dom_sha256=hashlib.sha256(dom.encode("utf-8")).hexdigest() if dom else None,
            counters=RenderCounters(**counters),
            denials=denials,
            host_cooldowns=session.cooldown_list(),
            sandbox_verified=sandbox,
            renderer=health.renderer,
            request_log_sha256=log_digest,
            started_at=session.started_at,
            finished_at=max(self.wall(), session.started_at),
        )

    # Handoff ------------------------------------------------------------------

    def record_selftest(self, selftest):
        with self.cond:
            self.instances[selftest.instance_id] = [selftest, time.monotonic(), False]
            self.latest_instance = selftest.instance_id
            while len(self.instances) > 32:
                self.instances.pop(next(iter(self.instances)))
        log(event="selftest", passed=selftest.passed, checks=selftest.checks.model_dump())

    def next_job(self, instance):
        deadline = time.monotonic() + self.poll_seconds
        with self.cond:
            record = self.instances.get(instance)
            if not record or not record[0].passed or record[2]:
                raise HTTPError(403, "renderer_not_verified")
            self.idle.add(instance)
            self.cond.notify_all()
            try:
                return self._wait_job(instance, record, deadline)
            finally:
                self.idle.discard(instance)

    def _wait_job(self, instance, record, deadline):
        """Called with the condition held; hands at most one job to this instance."""
        while not self.stop.is_set():
            session = self.session
            if session and not session.picked.is_set() and not session.closed.is_set():
                left = session.remaining()
                if left < 1:
                    return None
                session.picked_by = instance
                session.picked.set()
                record[2] = True  # one render per container instance
                return RenderJobV1(
                    session_id=session.id,
                    url=session.request.url,
                    render_seconds=max(1, min(session.budgets.render_seconds, int(left) - 1)),
                    max_dom_bytes=session.budgets.max_dom_bytes,
                    max_result_bytes=session.budgets.max_dom_bytes + RESULT_OVERHEAD_BYTES,
                )
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            self.cond.wait(left)
        return None

    def _open_session(self, session_id, instance):
        """The open session picked by this instance; called with the condition held."""
        session = self.session
        if (
            session is None
            or session.id != session_id
            or session.picked_by != instance
            or session.done.is_set()
            or session.closed.is_set()
        ):
            raise HTTPError(409, "stale_session")
        return session

    def accept_result(self, result):
        with self.cond:
            session = self._open_session(result.session_id, result.instance_id)
            session.driver_result = result
            session.done.set()

    def result_session(self, headers):
        """Check the result's session from its headers, before any body byte is read."""
        try:
            session_id = UUID(headers.get("x-render-session", ""))
        except ValueError:
            raise HTTPError(409, "stale_session") from None
        instance = headers.get("x-render-instance", "")
        if not re.fullmatch(r"[0-9a-f]{32}", instance):
            raise HTTPError(409, "stale_session")
        with self.cond:
            return self._open_session(session_id, instance), instance

    def receive_result(self, reader, request, size):
        session, instance = self.result_session(request.headers)
        if size > session.budgets.max_dom_bytes + RESULT_OVERHEAD_BYTES:
            # Never read or parse it; the render ends as too large, not as a timeout.
            self.accept_result(
                DriverResultV1(
                    session_id=session.id,
                    instance_id=instance,
                    status="dom_too_large",
                    detail="result_too_large",
                )
            )
            raise HTTPError(413, "result_too_large")
        body = read_body(reader, request, size, max_body=size).body
        if not _bounded_json(body):
            raise HTTPError(400, "invalid_result")
        try:
            result = DriverResultV1.model_validate_json(body)
        except ValidationError:
            raise HTTPError(400, "invalid_result") from None
        if result.session_id != session.id or result.instance_id != instance:
            raise HTTPError(409, "stale_session")
        self.accept_result(result)

    # Connections --------------------------------------------------------------

    def _authorized(self, request):
        supplied = request.headers.get("authorization", "")
        if not supplied.startswith("Bearer "):
            return False
        return hmac.compare_digest(supplied[7:].encode("latin-1"), self.secret)

    def handle_control(self, sock):
        sock.settimeout(10)
        try:
            request = read_request(Reader(sock, self.request_seconds), max_body=CONTROL_BODY)
            if request is None:
                return
            if not self._authorized(request):
                return _error(sock, 401, "unauthorized")
            if request.method == "GET" and request.target == "/v1/health":
                return _json(sock, 200, self.health().model_dump(mode="json"))
            if request.method == "POST" and request.target == "/v1/render":
                try:
                    render = RenderRequestV1.model_validate_json(request.body)
                except ValidationError:
                    return _error(sock, 400, "invalid_render_request")
                sock.settimeout(render.budgets.total_seconds + self.pickup_seconds + 15)
                return _json(sock, 200, self.render(render).model_dump(mode="json"))
            return _error(sock, 404, "not_found")
        except HTTPError as error:
            _error(sock, error.status, error.code)
        except OSError:
            pass

    def handle_handoff(self, sock):
        sock.settimeout(self.poll_seconds + 10)
        try:
            reader = Reader(sock, self.request_seconds)
            head = read_head(reader)
            if head is None:
                return
            request, size = head
            if request.method == "POST" and request.target == "/v1/result":
                self.receive_result(reader, request, size)
                return _json(sock, 200, {"accepted": True})
            request = read_body(reader, request, size, max_body=SELFTEST_BODY)
            target = urlsplit(request.target)
            if request.method == "POST" and request.target == "/v1/selftest":
                try:
                    self.record_selftest(RendererSelfTestV1.model_validate_json(request.body))
                except ValidationError:
                    return _error(sock, 400, "invalid_selftest")
                return _json(sock, 200, {"accepted": True})
            if request.method == "GET" and target.path == "/v1/job":
                instance = parse_qs(target.query).get("instance", [""])
                if len(instance) != 1 or not re.fullmatch(r"[0-9a-f]{32}", instance[0]):
                    return _error(sock, 400, "invalid_instance")
                job = self.next_job(instance[0])
                if job is None:
                    return write_response(sock, 204, close=True)
                return _json(sock, 200, job.model_dump(mode="json"))
            return _error(sock, 404, "not_found")
        except HTTPError as error:
            _error(sock, error.status, error.code)
        except OSError:
            pass

    def handle_proxy(self, sock):
        sock.settimeout(30)
        reader = Reader(sock)
        tunnel_host = None
        session = None
        transport = sock
        try:
            while not self.stop.is_set():
                head = False
                try:
                    reader.expire_in(self.request_seconds)
                    request = read_request(reader, max_body=0)
                    if request is None:
                        return
                    head = request.method == "HEAD"
                    with self.cond:
                        current = self.session
                    if current is None or current.closed.is_set():
                        raise Deny(503, "no_session")
                    if session is None:
                        session = current
                        session.register(sock)
                    elif session is not current:
                        raise Deny(503, "session_closed")
                    if request.method == "CONNECT":
                        if tunnel_host is not None:
                            raise Deny(400, "nested_connect")
                        tunnel_host = self._connect(session, request)
                        if reader.pending():
                            raise Deny(400, "connect_pipelining")
                        # No Content-Length on a 2xx CONNECT response (RFC 9110).
                        sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                        if self.front is None:
                            return
                        # The handshake shares one bounded deadline, like a request.
                        sock.settimeout(
                            max(0.01, min(30, self.request_seconds, session.remaining()))
                        )
                        transport = self.front.wrap_socket(sock, server_side=True)
                        transport.settimeout(30)
                        session.register(transport)
                        reader = Reader(transport)
                        continue
                    url = self._target(request, tunnel_host)
                    if request.method not in {"GET", "HEAD"}:
                        raise Deny(405, "method_not_allowed", urlsplit(url).hostname)
                    if "upgrade" in request.headers or "upgrade" in {
                        token.strip().lower()
                        for token in request.headers.get("connection", "").split(",")
                    }:
                        raise Deny(403, "upgrade_blocked", urlsplit(url).hostname)
                    session.admit()
                    forward = {
                        key.title(): request.headers[key][:512]
                        for key in FORWARD_HEADERS
                        if key in request.headers
                    }
                    status, headers, body = session.exchange(request.method, url, forward)
                    write_response(transport, status, body, headers, head=head)
                    session.allow(urlsplit(url).hostname, request.method, status, len(body))
                except HTTPError as error:
                    if session is not None:
                        session.deny(Deny(error.status, error.code))
                    return _error(transport, error.status, error.code)
                except Deny as denial:
                    if session is not None and denial.code != "no_session":
                        session.deny(denial)
                    return _error(transport, denial.status, denial.code, head=head)
        except (OSError, ssl.SSLError):
            return
        finally:
            if session is not None:
                session.unregister(sock)
                if transport is not sock:
                    session.unregister(transport)
            for item in {transport, sock}:
                try:
                    item.close()
                except OSError:
                    pass

    @staticmethod
    def _connect(session, request):
        host, _, port = request.target.rpartition(":")
        if port != "443":
            raise Deny(403, "connect_port")
        # A tunnel is a request: counted before any DNS work.
        session.admit()
        try:
            parts = safe_http._url(f"https://{host}/")
        except safe_http.FetchError as error:
            raise Deny(403 if error.code == "blocked_address" else 502, error.code, error.host)
        # Validate the name at CONNECT time as well (fail early, open nothing),
        # bounded by the same deadline as any proxied request.
        deadline = min(session.deadline, time.monotonic() + session.budgets.render_seconds)
        session.resolve(parts[2], 443, deadline)
        if session.closed.is_set():
            raise Deny(503, "session_closed")
        return parts[2]

    @staticmethod
    def _target(request, tunnel_host):
        if tunnel_host is not None:
            if not request.target.startswith("/"):
                raise Deny(400, "tunnel_absolute_form", tunnel_host)
            if request.headers["host"].lower() not in {tunnel_host, tunnel_host + ":443"}:
                raise Deny(421, "host_mismatch", tunnel_host)
            return f"https://{tunnel_host}{request.target}"
        if not request.target.lower().startswith("http://"):
            raise Deny(400, "not_a_proxy_request")
        return request.target


# --- listeners and entry point ------------------------------------------------


def _address(value):
    host, _, port = value.rpartition(":")
    ipaddress.ip_address(host)
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError("invalid listen address")
    return host, int(port)


class Listener:
    def __init__(self, address, handler, stop, *, max_connections):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(address)
        self.server.listen(32)
        self.server.settimeout(0.5)
        self.address = self.server.getsockname()
        self.handler = handler
        self.stop = stop
        self.slots = threading.BoundedSemaphore(max_connections)

    def serve(self):
        try:
            while not self.stop.is_set():
                try:
                    client, _ = self.server.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if self.stop.is_set():
                        return
                    continue
                if not self.slots.acquire(blocking=False):
                    client.close()
                    continue
                threading.Thread(target=self._run, args=(client,), daemon=True).start()
        finally:
            self.server.close()

    def _run(self, client):
        try:
            self.handler(client)
        finally:
            try:
                client.close()
            except OSError:
                pass
            self.slots.release()

    def start(self):
        thread = threading.Thread(target=self.serve, daemon=True)
        thread.start()
        return thread


def serve_from_environment(environ, stop=None):
    """``python -m job_watcher web-reader render-gateway``; configuration via env only."""
    stop = stop or threading.Event()
    names = (
        "RENDER_CONTROL_LISTEN",
        "RENDER_PROXY_LISTEN",
        "RENDER_HANDOFF_LISTEN",
        "RENDER_NETWORK_GATEWAY",
    )
    if any(not environ.get(name) for name in names):
        raise ValueError("render gateway listen addresses are required")
    control = _address(environ["RENDER_CONTROL_LISTEN"])
    proxy = _address(environ["RENDER_PROXY_LISTEN"])
    handoff = _address(environ["RENDER_HANDOFF_LISTEN"])
    if proxy[0] != handoff[0] or control[0] == proxy[0]:
        raise ValueError("proxy/handoff share the render address; control is separate")
    network_gateway = environ["RENDER_NETWORK_GATEWAY"]
    ipaddress.ip_address(network_gateway)
    secret = Path(environ.get("RENDER_SECRET_FILE", "/run/secrets/render_control")).read_bytes()
    gateway = Gateway(
        secret=secret.strip(),
        lock=environ.get("RENDER_LOCK_FILE", "/app/config/renderer.lock.json"),
        probes=HostProbes(proxy[0], network_gateway),
        front_context=_front_context(),
    )
    gateway.stop = stop
    threads = [
        Listener(control, gateway.handle_control, stop, max_connections=4).start(),
        Listener(handoff, gateway.handle_handoff, stop, max_connections=8).start(),
        Listener(proxy, gateway.handle_proxy, stop, max_connections=64).start(),
    ]
    log(event="listening", health=gateway.health().failures)
    while not stop.wait(1):
        pass
    with gateway.cond:
        gateway.cond.notify_all()
        if gateway.session is not None:
            gateway.session.close()
    for thread in threads:
        thread.join(5)
    return 0


def main(environ=None):
    import signal

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    return serve_from_environment(os.environ if environ is None else environ, stop)
