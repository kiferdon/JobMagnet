"""Signed Hirify deliveries enter a durable inbox before acknowledgement."""

from datetime import UTC, datetime
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
from uuid import UUID

from job_watcher.contracts.events import EventEnvelopeV2, encode_event
from job_watcher.contracts.hirify import HirifyWebhookJob
from job_watcher.infrastructure.database import transaction
from job_watcher.infrastructure.inbox import persist_input

MAX_WEBHOOK_BYTES = 128 * 1024


def accept_webhook(conn, headers, raw, secret, now):
    if len(raw) > MAX_WEBHOOK_BYTES or not secret:
        raise ValueError("invalid webhook")
    timestamp = headers.get("X-Hirify-Timestamp", "")
    if not re.fullmatch(r"\d{1,12}", timestamp) or abs(now.timestamp() - int(timestamp)) > 300:
        raise ValueError("expired webhook")
    expected = (
        "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + raw, sha256).hexdigest()
    )
    if not hmac.compare_digest(headers.get("X-Hirify-Signature", ""), expected):
        raise ValueError("invalid webhook signature")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("invalid webhook payload")
    ident = UUID(value.get("delivery_id", ""))
    event = value.get("event")
    if str(ident) != headers.get("X-Hirify-Delivery") or event != headers.get("X-Hirify-Event"):
        raise ValueError("webhook identity mismatch")
    if event not in {"vacancy.matched", "webhook.test"}:
        raise ValueError("unsupported webhook")
    job = None
    if event == "vacancy.matched":
        job = HirifyWebhookJob.model_validate_json(
            json.dumps(
                {
                    "slug": value.get("vacancy", {}).get("slug"),
                    "feed_ids": [feed.get("id") for feed in value.get("feeds", [])],
                    "is_reopen": value.get("is_reopen"),
                    "delivered_at": value.get("delivered_at"),
                }
            )
        )
    elif not isinstance(value.get("endpoint"), dict):
        raise ValueError("invalid webhook test")
    body_hash = sha256(raw).hexdigest()
    inserted = conn.execute(
        "INSERT INTO hirify_webhook_deliveries VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING delivery_id",
        (ident, body_hash, event, now),
    ).fetchone()
    if inserted is None:
        old_hash = conn.execute(
            "SELECT body_hash FROM hirify_webhook_deliveries WHERE delivery_id=%s", (ident,)
        ).fetchone()[0]
        if old_hash != body_hash:
            raise ValueError("conflicting webhook delivery")
        return False
    if job is not None:
        envelope = EventEnvelopeV2(
            event_id=ident, schema_version=2, occurred_at=now, correlation_id=ident, payload=job
        )
        persist_input(conn, "web_reader", "hirify.webhook", encode_event(envelope))
    return True


def serve_webhooks(settings, stop):
    path = settings.config.hirify_webhook_secret_file
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise ValueError("webhook secret file must be private")
    secret = path.read_text().strip()
    if not secret:
        raise ValueError("empty webhook secret")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            status = 400
            try:
                if self.path != "/hirify/webhook":
                    self.send_error(404)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_WEBHOOK_BYTES or self.headers.get("Transfer-Encoding"):
                    raise ValueError("invalid webhook size")
                self.connection.settimeout(5)
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("incomplete webhook")
                with transaction(settings.database) as conn:
                    accept_webhook(conn, self.headers, raw, secret, datetime.now(UTC))
                status = 202
            except (ValueError, TypeError, AttributeError):
                status = 400
            except Exception:
                status = 503
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

    with ThreadingHTTPServer(("0.0.0.0", settings.config.hirify_webhook_port), Handler) as server:
        server.timeout = 0.5
        while not stop.is_set():
            server.handle_request()
