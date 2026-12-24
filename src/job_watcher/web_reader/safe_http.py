"""Bounded public HTTP reads, with DNS validation and address-pinned TLS.

The optional resolver has the ``socket.getaddrinfo`` interface. The optional
connection factory accepts keyword arguments ``scheme, host, port, address,
timeout`` and returns an HTTPConnection-compatible object; every factory call is
one counted socket attempt. Neither seam is intended to accept untrusted
implementations. There is no proxy, cookie jar, authentication, browser
impersonation or implicit redirect handling.

Every hop resolves afresh and validates the whole DNS answer set before any
contact. Validated addresses are tried sequentially, only after a transport
failure before response headers are accepted, within the hop's absolute
deadline and the fetch's total socket-attempt budget.
"""

from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import http.client
import ipaddress
import math
import re
import socket
import ssl
from threading import BoundedSemaphore, Condition, Event, Lock, Thread
import time
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
import zlib


@dataclass(frozen=True)
class HTTPDocument:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes
    content_type: str
    redirects: tuple[str, ...] = ()
    # Socket attempts made by the whole fetch, including address fallbacks.
    attempts: int = 1


STAGES = frozenset({"dns", "connect", "tls", "headers", "body"})


class FetchError(Exception):
    """Safe, stable outcome: never contains a full URL or underlying exception.

    ``stage`` is one of ``STAGES`` (or None before network work) and
    ``attempts`` counts socket attempts made by the whole fetch.
    """

    def __init__(
        self, code, *, host=None, http_status=None, retry_after=None, stage=None, attempts=None
    ):
        self.code = code
        self.host = host
        self.http_status = http_status
        self.retry_after = retry_after
        self.stage = stage
        self.attempts = attempts
        super().__init__(f"{code}" + (f" ({host})" if host else ""))


class _Fallback(Exception):
    """Internal: a transport failure before accepted headers on one address."""

    def __init__(self, error):
        super().__init__(error.code)
        self.error = error


_MIMES = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "text/plain",
        "application/json",
        "application/ld+json",
    }
)
# Job pages are HTML documents. Some hosts negotiate on the first listed type and
# answer a JSON-first Accept with an API 404/406 (teletype.in, pinpointhq.com),
# so HTML leads and the structured types stay acceptable at lower preference.
_ACCEPT = (
    "text/html, application/xhtml+xml, application/ld+json;q=0.9, "
    "application/json;q=0.8, text/plain;q=0.7"
)
# hh.ru answers any Accept that lists application/json with HTTP 406, even at a
# lower preference; its vacancy pages carry JSON-LD inside the HTML. (Its official
# API requires an authorized application, so pages are read instead.)
_PAGE_ACCEPT = "text/html, application/xhtml+xml, application/ld+json;q=0.9, text/plain;q=0.7"
_PAGE_ONLY_HOSTS = ("hh.ru",)


def _accept(host):
    host = host.casefold().rstrip(".")
    if any(host == h or host.endswith("." + h) for h in _PAGE_ONLY_HOSTS):
        return _PAGE_ACCEPT
    return _ACCEPT


_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# A stuck OS resolver continues to occupy its slot after its caller times out.
# This bounds both surviving threads and actual network work across all callers.
_WORK_SLOTS = BoundedSemaphore(2)
_NUMERIC_HOST = re.compile(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+))*")
_TRANSLATION_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


def _public_address(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if (
        not address.is_global
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or address.is_loopback
        or address.is_link_local
    ):
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if (
            address.ipv4_mapped is not None
            or address.sixtofour is not None
            or address.teredo is not None
            or address.scope_id is not None
            or any(address in network for network in _TRANSLATION_NETWORKS)
        ):
            return None
    return str(address)


def _url(url):
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 16384
        or any(ord(char) <= 32 or ord(char) == 127 for char in url)
        or "\\" in url
    ):
        raise FetchError("invalid_url")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (
            parts.scheme not in {"http", "https"}
            or not host
            or parts.username is not None
            or parts.password is not None
            or "%" in host
            or host.endswith(".")
        ):
            raise ValueError
        port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
        if port != (443 if parts.scheme == "https" else 80):
            raise ValueError
        host = host.encode("idna").decode("ascii").lower()
        literal = ipaddress.ip_address(host) if ":" in host else None
        if literal is None:
            try:
                literal = ipaddress.ip_address(host)
            except ValueError:
                if (
                    not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host)
                    or any(
                        not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
                        for label in host.split(".")
                    )
                    or len(host) > 253
                ):
                    raise ValueError from None
        if literal is not None:
            if not _public_address(host):
                raise FetchError("blocked_address", host=host)
        elif (
            _NUMERIC_HOST.fullmatch(host)
            or host == "localhost"
            or host.endswith((".localhost", ".local", ".internal", ".lan", ".home"))
        ):
            raise FetchError("blocked_address", host=host)
        authority = f"[{host}]" if ":" in host else host
        # Explicit standard ports are redundant; stripping them also detects cycles.
        path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = quote(parts.query, safe="/%?:@!$&'()*+,;=-._~")
        normalized = urlunsplit((parts.scheme, authority, path, query, ""))
        return normalized, parts.scheme, host, port, path + (f"?{query}" if query else "")
    except (ValueError, UnicodeError):
        raise FetchError("invalid_url") from None


class _PinnedConnection(http.client.HTTPConnection):
    def __init__(self, *, scheme, host, port, address, timeout):
        super().__init__(host, port=port, timeout=timeout)
        self.scheme = scheme
        self.address = address
        self.stage = "connect"

    def connect(self):
        family = socket.AF_INET6 if ":" in self.address else socket.AF_INET
        transport = socket.socket(family, socket.SOCK_STREAM)
        # Publish the socket before connect so the deadline watchdog can interrupt it.
        self.sock = transport
        try:
            transport.settimeout(self.timeout)
            target = (
                (self.address, self.port, 0, 0)
                if family == socket.AF_INET6
                else (self.address, self.port)
            )
            self.stage = "connect"
            transport.connect(target)
            if self.scheme == "https":
                # The pinned IP is contacted, but SNI and certificate checks
                # always use the original hostname.
                self.stage = "tls"
                self.sock = ssl.create_default_context().wrap_socket(
                    transport, server_hostname=self.host
                )
            self.stage = "headers"
        except BaseException:
            transport.close()
            self.sock = None
            raise


def _interrupt(connection):
    # Shutdown interrupts a concurrent connect/TLS/header/body operation before close.
    transport = getattr(connection, "sock", None)
    if transport is not None:
        try:
            transport.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    connection.close()


class _Budget:
    """Socket attempts shared by every hop of one fetch."""

    def __init__(self, total):
        self.total = total
        self.used = 0


class _Attempt:
    """One hop: shared state between its worker thread and the watchdog.

    ``lock`` is a Condition: the worker notifies it when it publishes a result
    or a new per-address establishment deadline, so the watchdog never sleeps
    past a deadline it has not yet seen.
    """

    def __init__(self, host, deadline, budget):
        self.host = host
        self.deadline = deadline
        self.budget = budget
        self.cancelled = Event()
        self.lock = Condition(Lock())
        self.connection = None
        self.stage = "dns"
        self.generation = 0
        self.address_deadline = None
        self.expired_generation = None
        self.result = None

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if self.cancelled.is_set() or remaining <= 0:
            raise FetchError("timeout", host=self.host, stage=self.current_stage())
        return remaining

    def current_stage(self):
        connection = self.connection
        stage = getattr(connection, "stage", None) if connection is not None else None
        if self.stage == "connect" and isinstance(stage, str) and stage in STAGES:
            return stage
        return self.stage

    def begin_address(self, address_timeout):
        """Reserve one socket attempt; returns its generation and cap (or None)."""
        with self.lock:
            if self.cancelled.is_set() or time.monotonic() >= self.deadline:
                raise FetchError("timeout", host=self.host, stage=self.current_stage())
            self.budget.used += 1
            self.generation += 1
            self.stage = "connect"
            self.connection = None
            self.address_deadline = (
                min(self.deadline, time.monotonic() + address_timeout)
                if address_timeout is not None
                else None
            )
            self.lock.notify_all()
            return self.generation, self.address_deadline

    def publish(self, connection, generation):
        with self.lock:
            if self.cancelled.is_set() or self.expired_generation == generation:
                connection.close()
                raise _AddressExpired
            self.connection = connection

    def accept_headers(self):
        """Headers arrived: no fallback from here; reads use the hop deadline."""
        with self.lock:
            self.address_deadline = None
            self.lock.notify_all()

    def release(self, connection):
        with self.lock:
            if self.connection is connection:
                self.connection = None

    def expired(self, generation, address_deadline):
        return self.expired_generation == generation or (
            address_deadline is not None and time.monotonic() >= address_deadline
        )

    def abort(self):
        """Hop deadline: cancel everything, including any later address."""
        with self.lock:
            self.cancelled.set()
            connection = self.connection
        if connection is not None:
            _interrupt(connection)

    def expire_address(self, generation):
        """Per-address cap: interrupt only that generation's connection attempt."""
        with self.lock:
            if self.generation != generation:
                return
            self.expired_generation = generation
            self.address_deadline = None
            connection = self.connection
        if connection is not None:
            _interrupt(connection)


class _AddressExpired(Exception):
    pass


def _resolve(host, port, resolver):
    """Return every validated address, deduplicated, in deterministic order.

    The whole answer set is validated before any candidate may be contacted:
    one private, mixed, malformed or invalid answer blocks the host. Order keeps
    the resolver's preference but alternates A/AAAA families, so a bounded
    prefix still contains both families when both were answered.
    """
    literal = _public_address(host)
    if literal:
        return (literal,)
    try:
        rows = resolver(host, port, type=socket.SOCK_STREAM)
    except TimeoutError:
        raise FetchError("timeout", host=host, stage="dns") from None
    except (OSError, ValueError, UnicodeError):
        raise FetchError("dns_error", host=host, stage="dns") from None
    if not rows:
        raise FetchError("dns_error", host=host, stage="dns")
    addresses = []
    for row in rows:
        try:
            family, socktype, _, _, target = row
            resolved = ipaddress.ip_address(target[0])
            if (
                family not in {socket.AF_INET, socket.AF_INET6}
                or socktype != socket.SOCK_STREAM
                or (family == socket.AF_INET6) != isinstance(resolved, ipaddress.IPv6Address)
            ):
                raise ValueError
            # Some system resolvers represent a public IPv4 answer as IPv6.
            # Validate every original answer, but pin its underlying IPv4 socket
            # address. Direct mapped URL literals remain forbidden by _url.
            if (
                isinstance(resolved, ipaddress.IPv6Address)
                and resolved.ipv4_mapped is not None
                and resolved.scope_id is None
            ):
                resolved = resolved.ipv4_mapped
            address = _public_address(str(resolved))
            if not address:
                raise ValueError
        except (ValueError, IndexError, TypeError):
            raise FetchError("blocked_address", host=host, stage="dns") from None
        addresses.append(address)
    unique = list(dict.fromkeys(addresses))
    first_v6 = ":" in unique[0]
    preferred = [a for a in unique if (":" in a) == first_v6]
    other = [a for a in unique if (":" in a) != first_v6]
    ordered = []
    for index in range(max(len(preferred), len(other))):
        ordered.extend(group[index] for group in (preferred, other) if index < len(group))
    return tuple(ordered)


def _headers(response, host):
    headers = {}
    for key, value in response.getheaders():
        key = key.lower()
        if key in headers and key in {
            "content-length",
            "content-encoding",
            "content-type",
            "location",
        }:
            raise FetchError("invalid_response", host=host)
        if key not in {"set-cookie", "set-cookie2", "authorization", "proxy-authorization"}:
            headers[key] = value.strip()
    return headers


def _retry_after(value):
    if not value or len(value) > 128:
        return None
    if re.fullmatch(r"[0-9]{1,10}", value):
        return value
    try:
        parsedate_to_datetime(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return value if value.isascii() and not any(ord(char) < 32 for char in value) else None


def _body(response, headers, limit, attempt):
    host = attempt.host
    length = headers.get("content-length")
    if length is not None:
        if not re.fullmatch(r"[0-9]+", length) or len(length) > 20:
            raise FetchError("invalid_response", host=host)
        if int(length) > limit:
            raise FetchError("response_too_large", host=host)
    encoding = headers.get("content-encoding", "identity").lower()
    if encoding not in {"identity", "gzip", "deflate"}:
        raise FetchError("unsupported_encoding", host=host)
    decoder = (
        zlib.decompressobj(16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS)
        if encoding != "identity"
        else None
    )
    chunks = []
    wire_size = decoded_size = 0
    while True:
        attempt.remaining()
        try:
            block = response.read(min(65536, limit - wire_size + 1))
        except (TimeoutError, socket.timeout):
            raise FetchError("timeout", host=host) from None
        except (http.client.HTTPException, OSError):
            # Received bytes are discarded: a truncated page is never parsed.
            raise FetchError("partial_response", host=host) from None
        attempt.remaining()
        if not block:
            break
        wire_size += len(block)
        if wire_size > limit:
            raise FetchError("response_too_large", host=host)
        try:
            decoded = decoder.decompress(block, limit - decoded_size + 1) if decoder else block
        except zlib.error:
            raise FetchError("invalid_response", host=host) from None
        decoded_size += len(decoded)
        if decoded_size > limit or (decoder and decoder.unconsumed_tail):
            raise FetchError("response_too_large", host=host)
        chunks.append(decoded)
    if length is not None and wire_size < int(length):
        raise FetchError("partial_response", host=host)
    if length is not None and wire_size != int(length):
        raise FetchError("invalid_response", host=host)
    if decoder and (not decoder.eof or decoder.unused_data):
        # Refuse truncated or concatenated members rather than accepting hidden content.
        raise FetchError("invalid_response", host=host)
    return b"".join(chunks)


def _exchange(parts, address, limit, factory, attempt, address_timeout):
    """One pinned socket attempt. Raises _Fallback only before accepted headers."""
    _, scheme, host, port, path = parts
    generation, address_deadline = attempt.begin_address(address_timeout)

    def establishing():
        remaining = attempt.remaining()
        if attempt.expired(generation, address_deadline):
            raise _AddressExpired
        return (
            remaining
            if address_deadline is None
            else min(remaining, address_deadline - time.monotonic())
        )

    connection = None
    try:
        try:
            connection = factory(
                scheme=scheme, host=host, port=port, address=address, timeout=establishing()
            )
            attempt.publish(connection, generation)
            establishing()
            connection.request(
                "GET",
                path,
                headers={
                    "Host": f"[{host}]" if ":" in host else host,
                    "User-Agent": "JobMagnique/0.1",
                    "Accept": _accept(host),
                    "Accept-Encoding": "gzip, deflate",
                    "Connection": "close",
                },
            )
            attempt.stage = "headers"
            establishing()
            response = connection.getresponse()
        except FetchError:
            raise
        except _AddressExpired:
            raise _Fallback(FetchError("timeout", host=host, stage=attempt.current_stage()))
        except Exception as error:
            stage = attempt.current_stage()
            if attempt.cancelled.is_set():
                raise FetchError("timeout", host=host, stage=stage) from None
            if attempt.expired(generation, address_deadline):
                raise _Fallback(FetchError("timeout", host=host, stage=stage)) from None
            if isinstance(error, ssl.SSLError):
                # Certificate identity/validation and TLS protocol errors fail
                # closed: another address cannot fix the server's identity.
                raise FetchError(
                    "tls_error", host=host, stage="tls" if stage == "connect" else stage
                ) from None
            if isinstance(error, (TimeoutError, socket.timeout)):
                raise _Fallback(FetchError("timeout", host=host, stage=stage)) from None
            if isinstance(error, OSError):
                raise _Fallback(FetchError("connection_error", host=host, stage=stage)) from None
            if isinstance(error, http.client.HTTPException):
                raise FetchError("connection_error", host=host, stage=stage) from None
            raise
        # Response headers exist: never try another address for this hop, even
        # if the address cap expired concurrently (a body read then fails closed).
        attempt.accept_headers()
        attempt.remaining()
        headers = _headers(response, host)
        status = response.status
        if status in _REDIRECTS:
            if not headers.get("location"):
                raise FetchError("invalid_response", host=host, http_status=status)
            return status, headers, b"", ""
        if not 200 <= status < 300:
            raise FetchError(
                "http_error",
                host=host,
                http_status=status,
                retry_after=_retry_after(headers.get("retry-after")),
            )
        mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if mime not in _MIMES:
            raise FetchError("unsupported_content_type", host=host, http_status=status)
        attempt.stage = "body"
        transport = getattr(connection, "sock", None)
        if transport is not None:
            # Accepted body reads use the remaining hop budget, not the address cap.
            transport.settimeout(attempt.remaining())
        return status, headers, _body(response, headers, limit, attempt), mime
    except FetchError as error:
        if error.stage is None:
            error.stage = attempt.current_stage()
        raise
    finally:
        if connection is not None:
            attempt.release(connection)
            connection.close()


def _hop(parts, limit, resolver, factory, attempt, max_addresses, address_timeout):
    host, port = parts[2], parts[3]
    candidates = _resolve(host, port, resolver)[:max_addresses]
    attempt.remaining()
    failure = None
    for index, address in enumerate(candidates):
        if attempt.budget.used >= attempt.budget.total:
            if failure is not None:
                raise failure
            raise FetchError("attempt_limit", host=host, stage="connect")
        # Only cap establishment when another address could still follow.
        can_fall_back = (
            index + 1 < len(candidates) and attempt.budget.used + 1 < attempt.budget.total
        )
        try:
            return _exchange(
                parts, address, limit, factory, attempt, address_timeout if can_fall_back else None
            )
        except _Fallback as fallback:
            failure = fallback.error
    raise failure


def _run_hop(parts, *, deadline, limit, resolver, factory, budget, max_addresses, address_timeout):
    attempt = _Attempt(parts[2], deadline, budget)

    def run():
        try:
            value = (
                True,
                _hop(parts, limit, resolver, factory, attempt, max_addresses, address_timeout),
            )
        except Exception as error:
            value = (False, error)
        try:
            with attempt.lock:
                attempt.result = value
                attempt.lock.notify_all()
        finally:
            _WORK_SLOTS.release()

    # A resolver cannot be interrupted by Python. Keep its slot occupied until
    # it actually exits, so repeated timed-out calls cannot accumulate threads.
    if not _WORK_SLOTS.acquire(timeout=attempt.remaining()):
        raise FetchError("timeout", host=attempt.host, stage="dns")
    try:
        attempt.remaining()
        Thread(target=run, daemon=True, name="public-http").start()
    except BaseException:
        _WORK_SLOTS.release()
        raise
    # Watchdog: enforce the absolute hop deadline and each address cap, even if
    # the worker is blocked inside connect, TLS, header or body I/O.
    while True:
        with attempt.lock:
            if attempt.result is not None:
                break
            now = time.monotonic()
            if attempt.cancelled.is_set() or now >= attempt.deadline:
                stage = attempt.current_stage()
                expired = None
            elif attempt.address_deadline is not None and now >= attempt.address_deadline:
                expired = attempt.generation
            else:
                limit_at = min(attempt.deadline, attempt.address_deadline or attempt.deadline)
                attempt.lock.wait(limit_at - now)
                continue
        if expired is None:
            attempt.abort()
            raise FetchError("timeout", host=attempt.host, stage=stage)
        attempt.expire_address(expired)
    success, value = attempt.result
    if not success:
        if isinstance(value, FetchError) and value.stage is None:
            value.stage = attempt.stage
        raise value
    return value


def fetch_url(
    url,
    *,
    timeout_seconds=15,
    total_timeout_seconds=30,
    max_response_bytes=2097152,
    max_redirects=3,
    resolver=None,
    connection_factory=None,
    before_request=None,
    max_address_attempts=2,
    max_total_attempts=6,
    address_timeout_seconds=5,
) -> HTTPDocument:
    """Fetch a public document within per-hop and overall wall-clock deadlines.

    Both compressed wire bytes and decoded bytes are capped by
    ``max_response_bytes``. Redirect response bodies are never read. Each hop
    performs a fresh all-addresses-public lookup and connects only to its
    validated addresses, preserving the original hostname for Host and TLS.
    After a transport failure before response headers, the next validated
    address may be tried: at most ``max_address_attempts`` per hop and
    ``max_total_attempts`` sockets per fetch. While another address could still
    follow, connect/TLS/header establishment is capped at
    ``address_timeout_seconds``; accepted bodies use the remaining hop budget.
    Certificate/TLS errors, any HTTP response and partial bodies never fall back.
    DNS, hooks, fallbacks, redirects and reads share one absolute deadline.
    ``FetchError.retry_after`` is a validated Retry-After header string or None;
    ``FetchError.stage``/``attempts`` and ``HTTPDocument.attempts`` are safe
    diagnostics. The trusted optional ``before_request(url)`` hook receives each
    validated, normalized hop URL before that hop's DNS or socket work (once per
    hop, not per address). Its errors propagate unchanged and its elapsed time
    counts toward the overall deadline.
    """
    for timeout in (timeout_seconds, total_timeout_seconds, address_timeout_seconds):
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeouts must be positive finite numbers")
    for limit, minimum in (
        (max_response_bytes, 1),
        (max_redirects, 0),
        (max_address_attempts, 1),
        (max_total_attempts, 1),
    ):
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < minimum:
            raise ValueError("invalid fetch limit")
    deadline = time.monotonic() + total_timeout_seconds
    budget = _Budget(max_total_attempts)
    parts = _url(url)
    seen = {parts[0]}
    redirects = []
    try:
        while True:
            if time.monotonic() >= deadline:
                raise FetchError("timeout", host=parts[2])
            if before_request is not None:
                before_request(parts[0])
                if time.monotonic() >= deadline:
                    raise FetchError("timeout", host=parts[2])
            status, headers, body, mime = _run_hop(
                parts,
                deadline=min(deadline, time.monotonic() + timeout_seconds),
                limit=max_response_bytes,
                resolver=resolver or socket.getaddrinfo,
                factory=connection_factory or _PinnedConnection,
                budget=budget,
                max_addresses=max_address_attempts,
                address_timeout=address_timeout_seconds,
            )
            if status not in _REDIRECTS:
                return HTTPDocument(
                    parts[0], status, headers, body, mime, tuple(redirects), budget.used
                )
            if len(redirects) >= max_redirects:
                raise FetchError("redirect_limit", host=parts[2], http_status=status)
            next_parts = _url(urljoin(parts[0], headers["location"]))
            if next_parts[0] in seen:
                raise FetchError("redirect_cycle", host=next_parts[2], http_status=status)
            seen.add(next_parts[0])
            redirects.append(next_parts[0])
            parts = next_parts
    except FetchError as error:
        if error.attempts is None:
            error.attempts = budget.used
        raise
