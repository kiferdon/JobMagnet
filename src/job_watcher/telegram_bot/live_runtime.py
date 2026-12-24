"""One-shot owner update polling with durable cooldown and explicit recovery."""

from dataclasses import dataclass
from datetime import timedelta

from job_watcher.infrastructure.database import transaction
from .api import BotApiClient, BotApiError, load_bot_token
from .control import binding_matches, persist_bot_update
from .policy import MAX_SERVER_WAIT_SECONDS, wait_is_stale


@dataclass(frozen=True)
class PollResult:
    processed: int = 0
    error_code: str | None = None
    error_reason: str | None = None
    error_operation: str | None = None
    polled: bool = False
    blocked: bool = False
    owner_language_codes: tuple[str, ...] = ()


def create_bot_client(config):
    if config.bot_credentials_file is None:
        raise ValueError("bot credential file required")
    return BotApiClient(
        load_bot_token(config.bot_credentials_file),
        timeout=config.delivery_limits.request_timeout_seconds,
    )


def poll_once(settings, client, clock):
    config = settings.config
    if (
        config.owner_user_id is None
        or config.destination_chat_id != config.owner_user_id
        or config.notification_bot_id is None
    ):
        return PollResult(blocked=True)
    now = clock()
    with transaction(settings.database) as conn:
        conn.execute(
            "INSERT INTO bot_poll_state(singleton,next_update_id) VALUES(true,0) ON CONFLICT DO NOTHING"
        )
        row = conn.execute(
            "SELECT next_update_id,next_retry_at,last_error_code,consecutive_failures FROM bot_poll_state WHERE singleton"
        ).fetchone()
    if row[2] in {
        "unauthorized",
        "destination_forbidden",
        "bot_identity_mismatch",
        "webhook_conflict",
        "endpoint_not_found",
        "bad_request",
        "invalid_identity",
    }:
        return PollResult(blocked=True)
    delays = config.retry.delays_seconds
    longest = max(delays, default=30)
    if row[1] is not None and row[1] > now and not wait_is_stale(row[1], now, longest):
        return PollResult()
    try:
        if client.get_me().id != config.notification_bot_id:
            raise BotApiError("bot_identity_mismatch", "permanent")
        updates = client.get_updates(row[0])
    except BotApiError as error:
        failures = row[3] + 1
        delay = max(
            min(error.retry_after, MAX_SERVER_WAIT_SECONDS),
            delays[min(failures - 1, len(delays) - 1)] if delays else 30,
        )
        with transaction(settings.database) as conn:
            conn.execute(
                """UPDATE bot_poll_state SET last_error_code=%s,next_retry_at=%s,
                consecutive_failures=%s WHERE singleton""",
                (
                    error.code,
                    None if error.kind == "permanent" else now + timedelta(seconds=delay),
                    failures,
                ),
            )
        return PollResult(
            error_code=error.code,
            error_reason=error.reason,
            error_operation=error.operation,
            blocked=error.kind == "permanent",
        )
    with transaction(settings.database) as conn:
        conn.execute(
            "UPDATE bot_poll_state SET last_error_code=NULL,next_retry_at=NULL,consecutive_failures=0,last_success_at=%s WHERE singleton",
            (clock(),),
        )
    for update in updates:
        with transaction(settings.database) as conn:
            persist_bot_update(conn, update, config, clock())
        if update.callback_id:
            try:
                client.answer_callback(update.callback_id)
            except BotApiError:
                pass
    languages = tuple(
        sorted(
            {
                u.language_code
                for u in updates
                if u.language_code
                and u.sender_id == config.owner_user_id
                and u.chat_id == config.owner_user_id
                and u.chat_type == "private"
            }
        )
    )
    return PollResult(processed=len(updates), polled=True, owner_language_codes=languages)


def reset_bot_connection(settings, client, now):
    if client.get_me().id != settings.config.notification_bot_id:
        raise ValueError("bot identity differs from reviewed configuration")
    with transaction(settings.database) as conn:
        binding_matches(conn, settings.config, require_bound=False)
        conn.execute(
            "UPDATE bot_poll_state SET last_error_code=NULL,next_retry_at=NULL,consecutive_failures=0 WHERE singleton"
        )
        conn.execute(
            "UPDATE bot_send_state SET blocked_code=NULL,next_send_at=%s WHERE singleton", (now,)
        )
