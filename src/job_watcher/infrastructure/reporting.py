"""Secret-free failures and activity from actual completed service operations."""

from datetime import datetime, UTC
import json
import sys
from time import monotonic
from .diagnostics import safe_error_code

REASONS = {
    "tls_handshake_timeout",
    "request_timeout",
    "dns_failure",
    "tls_verification_failed",
    "tls_error",
    "connection_reset",
    "connection_closed",
    "connection_refused",
    "network_unreachable",
    "http_protocol_error",
    "transport_error",
}
OPERATIONS = {"getMe", "getUpdates", "sendMessage", "editMessageText"}
METRICS = {
    "requests",
    "connections",
    "failures",
    "relayed",
    "messages",
    "jobs_processed",
    "work_attempted",
    "sources_scanned",
    "source_index",
    "processed",
}


def report_failure(service, component, error):
    data = dict(
        service=service, component=component, state="retrying", error_code=safe_error_code(error)
    )
    reason = getattr(error, "reason", None)
    operation = getattr(error, "operation", None)
    if isinstance(reason, str) and reason in REASONS:
        data["reason"] = reason
    if isinstance(operation, str) and operation in OPERATIONS:
        data["operation"] = operation
    print(json.dumps(data), file=sys.stderr, flush=True)


class ActivityReporter:
    def __init__(self, service, component, clock=monotonic):
        self.service, self.component, self.clock = service, component, clock
        self.last_report = None
        self.failed = False
        self.successes = 0
        self.last_wait_report = None
        self.last_health_report = None

    def failure(self, error):
        self._health("failed", force=True)
        self.failed = True
        report_failure(self.service, self.component, error)

    def waiting(self, **metrics):
        self._health("failed" if self.failed else "waiting")
        now = self.clock()
        if self.last_wait_report is not None and now - self.last_wait_report < 60:
            return
        data = dict(
            service=self.service,
            component=self.component,
            state="waiting",
            reason="no_completed_delivery",
            successful_cycles=self.successes,
        )
        data.update(
            {k: v for k, v in metrics.items() if k in METRICS and type(v) in (int, float, bool)}
        )
        print(json.dumps(data), file=sys.stderr, flush=True)
        self.last_wait_report = now

    def success(self, **metrics):
        self._health("ready", force=self.failed)
        self.successes += 1
        now = self.clock()
        if self.last_report is not None and not self.failed and now - self.last_report < 60:
            return
        state = "recovered" if self.failed else ("ready" if self.last_report is None else "healthy")
        data = dict(
            service=self.service,
            component=self.component,
            state=state,
            successful_cycles=self.successes,
            last_success_at=datetime.now(UTC).isoformat(),
        )
        data.update(
            {k: v for k, v in metrics.items() if k in METRICS and type(v) in (int, float, bool)}
        )
        print(json.dumps(data), file=sys.stderr, flush=True)
        self.last_report = now
        self.failed = False

    def _health(self, state, *, force=False):
        now = self.clock()
        if force or self.last_health_report is None or now - self.last_health_report >= 20:
            from .runtime_health import write_activity

            write_activity(self.service, self.component, state)
            self.last_health_report = now
