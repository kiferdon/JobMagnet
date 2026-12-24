"""Retained, verified Bot API HTTPS connection; no hidden write retries."""

from http.client import HTTPSConnection
from io import BytesIO
from time import monotonic
from urllib.parse import urlsplit

MAX_RESPONSE = 1024 * 1024


class BufferedResponse(BytesIO):
    def __init__(self, body, status):
        super().__init__(body)
        self.status = status


class PersistentHttpTransport:
    def __init__(self, connection_factory=HTTPSConnection, clock=monotonic):
        self.factory = connection_factory
        self.clock = clock
        self.connection = None
        self.last_used = 0
        self.requests = 0
        self.connections = 0
        self.failures = 0

    def close(self):
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def statistics(self):
        return dict(requests=self.requests, connections=self.connections, failures=self.failures)

    def __call__(self, request, timeout):
        target = urlsplit(request.full_url)
        if (
            target.scheme != "https"
            or target.hostname != "api.telegram.org"
            or target.port not in (None, 443)
            or target.username
            or target.password
        ):
            raise ValueError("Only the verified Telegram HTTPS origin is allowed")
        if self.connection is not None and self.clock() - self.last_used >= 20:
            self.close()
        if self.connection is None:
            # HTTPSConnection retains the standard certificate and hostname checks.
            self.connection = self.factory("api.telegram.org", timeout=timeout)
            self.connections += 1
        self.requests += 1
        try:
            self.connection.timeout = timeout
            if self.connection.sock is not None:
                self.connection.sock.settimeout(timeout)
            path = target.path + ("?" + target.query if target.query else "")
            self.connection.request(
                request.get_method(), path, body=request.data, headers=dict(request.header_items())
            )
            response = self.connection.getresponse()
            try:
                body = response.read(MAX_RESPONSE + 1)
                status = response.status
                close = response.will_close or len(body) > MAX_RESPONSE
            finally:
                response.close()
            self.last_used = self.clock()
            if close:
                self.close()
            return BufferedResponse(body, status)
        except Exception:
            self.failures += 1
            self.close()
            raise
