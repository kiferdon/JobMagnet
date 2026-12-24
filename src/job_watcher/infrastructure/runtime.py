"""Separate connections/processes for consumption, jobs, and publication."""

import multiprocessing
import signal
from datetime import UTC, datetime
from time import monotonic, sleep
import psycopg

from job_watcher.matcher.processor import MatcherProcessor
from job_watcher.telegram_bot.processor import NotificationProcessor

from .amqp import Publisher, declare_topology, open_broker
from .consumer import accept_message
from .database import transaction
from .reporting import ActivityReporter, report_failure
from .jobs import run_job_once
from .outbox import relay_once


class StopSignal:
    """A cross-process stop flag whose timed waits follow the monotonic clock.

    multiprocessing.Event.wait(timeout) ends at a wall-clock deadline (sem_timedwait), so a
    wait begun while a dual-boot host still runs hours ahead of NTP lasts those hours after the
    correction. Short monotonic sleeps between flag checks keep every pause its real length.
    """

    STEP_SECONDS = 0.25

    def __init__(self, event):
        self._event = event

    def set(self):
        self._event.set()

    def is_set(self):
        return self._event.is_set()

    def wait(self, timeout=None):
        if timeout is None:
            return self._event.wait()
        deadline = monotonic() + timeout
        while not self._event.is_set():
            left = deadline - monotonic()
            if left <= 0:
                return False
            sleep(min(left, self.STEP_SECONDS))
        return True


def wait_after_failure(stop, failures):
    return stop.wait(min(30, 2 ** min(failures, 5)))


def _clock():
    return datetime.now(UTC)


def _report(settings, kind, error):
    report_failure(settings.service, kind, error)


def _relay(settings, stop):
    failures = 0
    health = ActivityReporter(settings.service, "relay")
    while not stop.is_set():
        try:
            with Publisher(settings.broker) as publisher:
                while not stop.is_set():
                    publisher.connection.process_data_events(time_limit=0)
                    count = relay_once(settings, publisher, _clock())
                    health.success(relayed=count)
                    failures = 0
                    if not count:
                        stop.wait(settings.config.poll_interval_seconds)
        except Exception as error:
            health.failure(error)
            failures += 1
            wait_after_failure(stop, failures)


def _consume(settings, stop):
    queue = {
        "application_writer": "application_writer.inputs",
        "matcher": "matcher.publications",
        "telegram_bot": "telegram_bot.evaluations",
        "web_reader": "web_reader.enrichment",
        "telegram_reader": "telegram_reader.enriched",
    }[settings.service]
    failures = 0
    health = ActivityReporter(settings.service, "consumer")
    while not stop.is_set():
        connection = None
        try:
            connection = open_broker(settings.broker)
            channel = connection.channel()
            declare_topology(channel)
            channel.basic_qos(prefetch_count=1)
            while not stop.is_set():
                method, _, body = channel.basic_get(queue=queue, auto_ack=False)
                if method:
                    accept_message(
                        settings,
                        method.routing_key,
                        body,
                        lambda: channel.basic_ack(method.delivery_tag),
                    )
                else:
                    connection.process_data_events(time_limit=0)
                    stop.wait(settings.config.poll_interval_seconds)
                health.success(messages=int(method is not None))
                failures = 0
        except Exception as error:
            health.failure(error)
            failures += 1
            wait_after_failure(stop, failures)
        finally:
            if connection is not None and connection.is_open:
                connection.close()


def _work(settings, stop):
    handler = make_handler(settings)
    on_failure = None
    if settings.service == "web_reader":
        on_failure = handler.__self__.record_failure
    failures = 0
    health = ActivityReporter(settings.service, "worker")
    while not stop.is_set():
        try:
            if settings.service == "web_reader" and not getattr(
                getattr(getattr(settings, "config", None), "content", None), "enabled", False
            ):
                from job_watcher.web_reader.hirify_processor import ready_delay

                delay = ready_delay(settings, _clock())
                if delay:
                    health.waiting()
                    stop.wait(min(30, delay))
                    continue
            worked = run_job_once(settings, handler, _clock, on_failure=on_failure)
            health.success(jobs_processed=int(worked))
            failures = 0
            if not worked:
                stop.wait(settings.config.poll_interval_seconds)
        except Exception as error:
            health.failure(error)
            failures += 1
            wait_after_failure(stop, failures)


def supervise(processes, stop, grace_seconds=10):
    failed = False
    try:
        while not stop.is_set():
            if any(process.exitcode is not None for process in processes):
                failed = True
                break
            stop.wait(0.2)
    finally:
        stop.set()
        deadline = monotonic() + grace_seconds
        for process in processes:
            process.join(max(0, deadline - monotonic()))
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join()
    if failed:
        raise RuntimeError("service child stopped unexpectedly")


def register_on_startup(settings, stop):
    from job_watcher.matcher.repository import register_profiles

    failures = 0
    while not stop.is_set():
        try:
            with transaction(settings.database) as conn:
                register_profiles(conn, settings.config.profiles)
                if getattr(settings.config, "codex", None) and settings.config.codex.enabled:
                    from job_watcher.matcher.semantic_repository import schedule_recheck

                    # Reconcile only: a profile or rule change applies to new and
                    # changed vacancies and never rescores existing assessments.
                    schedule_recheck(conn, refresh_policy=False)
            return True
        except (RuntimeError, psycopg.OperationalError, psycopg.InterfaceError) as error:
            _report(settings, "startup", error)
            failures += 1
            wait_after_failure(stop, failures)
    return False


def run_service(settings):
    from .runtime_control import record_loaded

    context = multiprocessing.get_context("spawn")
    stop = StopSignal(context.Event())
    previous = {
        sig: signal.signal(sig, lambda *_: stop.set()) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    targets = process_targets(settings)
    record_loaded(settings, targets)
    processes = []
    try:
        if settings.service == "matcher" and not register_on_startup(settings, stop):
            return
        for target in targets:
            process = context.Process(target=target, args=(settings, stop), name=target.__name__)
            process.start()
            processes.append(process)
        supervise(processes, stop)
    finally:
        stop.set()
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join()
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def check_health(settings):
    with transaction(settings.database) as conn:
        for table in [
            "jobs",
            "outbox",
            {
                "application_writer": "draft_jobs",
                "telegram_reader": "publications",
                "web_reader": "publications",
                "matcher": "results",
                "telegram_bot": "local_messages",
            }[settings.service],
        ]:
            conn.execute(f"SELECT 1 FROM {table} LIMIT 0")
    with Publisher(settings.broker):
        pass


def make_handler(settings):
    from job_watcher.config_live import LiveConfig

    if settings.service == "application_writer":
        from job_watcher.application_writer.processor import WriterProcessor

        return WriterProcessor(settings).handle
    if isinstance(settings.config, LiveConfig):
        from job_watcher.matcher.live_processor import LiveMatcherProcessor
        from job_watcher.telegram_bot.processor import LiveNotificationProcessor

        if settings.service == "matcher":
            return LiveMatcherProcessor(
                settings.config.profiles,
                settings.config.aliases,
                scored=settings.config.scored_monitoring,
                codex=settings.config.codex,
                owner_id=settings.config.owner_id,
                admission=settings.config.admission,
                content=settings.config.content,
            ).handle
        if settings.service == "telegram_bot":
            return LiveNotificationProcessor(settings.config).handle
        if settings.service == "telegram_reader":
            from job_watcher.telegram_reader.dispatch import ReaderProcessor

            return ReaderProcessor(settings.config).handle
        if settings.service == "web_reader" and (
            settings.config.hirify_enabled or settings.config.content.enabled
        ):
            from job_watcher.web_reader.dispatch import WebProcessor

            return WebProcessor(settings).handle
    if settings.service == "matcher":
        return MatcherProcessor(settings.config.profiles).handle
    if settings.service == "telegram_bot":
        return NotificationProcessor(settings.config.owner_id).handle
    raise ValueError("this service does not consume jobs")


def process_targets(settings):
    from job_watcher.config_live import LiveConfig

    targets = [_relay]
    if settings.service in {"matcher", "telegram_bot", "application_writer"}:
        targets += [_consume] + [_work] * settings.config.concurrency
    if (
        settings.service == "application_writer"
        and getattr(settings.config, "writer", None)
        and settings.config.writer.enabled
    ):
        targets.append(_writer_artifacts)
    if isinstance(settings.config, LiveConfig):
        if settings.service == "telegram_reader" and settings.config.reader_enabled:
            targets += [_live_reader, _monitor_reader, _consume, _work]
        if settings.service == "web_reader" and (
            settings.config.hirify_enabled or settings.config.content.enabled
        ):
            targets += [_consume, _work]
            if settings.config.hirify_webhook_enabled:
                targets.append(_hirify_webhooks)
            if settings.config.content.enabled and settings.config.content.rendering.enabled:
                targets.append(_render_worker)
            if settings.config.content.enabled:
                targets.append(_retrieval_finalizer)
        if settings.service == "matcher" and settings.config.content.enabled:
            targets.append(_retrieval_recovery)
        if settings.service == "telegram_bot" and settings.config.bot_credentials_file is not None:
            if (
                settings.config.owner_user_id
                and settings.config.destination_chat_id
                and settings.config.notification_bot_id
            ):
                targets += [_live_poller, _live_sender]
    return targets


def _writer_artifacts(settings, stop):
    from job_watcher.application_writer.artifact_http import serve_artifacts

    serve_artifacts(settings, stop)


def _render_worker(settings, stop):
    from job_watcher.web_reader.render_worker import RenderWorker

    worker = RenderWorker(settings)
    failures = 0
    health = ActivityReporter(settings.service, "renderer")
    while not stop.is_set():
        try:
            worked = worker.run_once()
            health.success(jobs_processed=int(worked))
            failures = 0
            if not worked:
                stop.wait(settings.config.poll_interval_seconds)
        except Exception as error:
            health.failure(error)
            failures += 1
            wait_after_failure(stop, failures)


def _retrieval_finalizer(settings, stop):
    from job_watcher.web_reader.original_processor import (
        FINALIZE_INTERVAL_SECONDS,
        finalize_exhausted,
    )

    web = make_handler(settings).__self__
    processors = {p.request_route: p for p in (web.original, web.custom)}
    failures = 0
    health = ActivityReporter(settings.service, "retrieval_finalizer")
    while not stop.is_set():
        try:
            with transaction(settings.database) as conn:
                sent = finalize_exhausted(conn, processors, _clock())
            health.success(jobs_processed=sent)
            failures = 0
            stop.wait(FINALIZE_INTERVAL_SECONDS)
        except Exception as error:
            health.failure(error)
            failures += 1
            wait_after_failure(stop, failures)


def _retrieval_recovery(settings, stop):
    from job_watcher.matcher.retrieval_recovery import (
        INTERVAL_SECONDS,
        finalize_stale_retries,
        recover_retrievals,
    )

    processor = make_handler(settings).__self__
    failures = 0
    health = ActivityReporter(settings.service, "retrieval_recovery")
    while not stop.is_set():
        try:
            with transaction(settings.database) as conn:
                finalize_stale_retries(conn, processor, _clock())
            with transaction(settings.database) as conn:
                result = recover_retrievals(
                    conn,
                    _clock(),
                    current_extraction_version=settings.config.content.extraction_fingerprint,
                )
            health.success(jobs_processed=len(result["applied"]))
            failures = 0
            stop.wait(INTERVAL_SECONDS)
        except Exception as error:
            health.failure(error)
            failures += 1
            wait_after_failure(stop, failures)


def _hirify_webhooks(settings, stop):
    from job_watcher.web_reader.webhooks import serve_webhooks

    serve_webhooks(settings, stop)


async def reader_attempt(settings, client, stop):
    from job_watcher.telegram_reader.live import run_reader

    try:
        await run_reader(settings, client, stop)
    finally:
        await client.close()


def reader_startup_delay(settings, now):
    sources = {s.id: s for s in settings.config.sources if s.enabled}
    with transaction(settings.database) as conn:
        cooldown = conn.execute("SELECT retry_at FROM reader_cooldown WHERE singleton").fetchone()
        rows = conn.execute(
            """SELECT source_id,peer_id,next_retry_at,last_error_code
            FROM telegram_source_state WHERE source_id=ANY(%s)""",
            (list(sources),),
        ).fetchall()
    waits = [(cooldown[0] - now).total_seconds()] if cooldown and cooldown[0] > now else []
    for source_id, peer, retry, code in rows:
        if peer != sources[source_id].peer_id:
            return 30, "peer_changed"
        if code in {
            "auth_required",
            "wrong_account",
            "peer_changed",
            "user_account_required",
            "source_type_unsupported",
            "unexpected_edit_target",
            "source_not_configured",
        }:
            return 30, code
        if code == "flood_wait" and retry and retry > now:
            waits.append((retry - now).total_seconds())
    return (min(30, max(waits)), "flood_wait") if waits else (0, None)


def _live_reader(settings, stop):
    import asyncio
    from job_watcher.telegram_reader.auth import create_client, session_lock
    from job_watcher.telegram_reader.client import SourceError
    from job_watcher.telegram_reader.live import persist_cooldown, persist_source_failure

    if settings.service != "telegram_reader":
        raise ValueError("wrong reader service")
    failures = 0
    with session_lock(settings.config.session_directory):
        while not stop.is_set():
            try:
                delay, code = reader_startup_delay(settings, _clock())
                if delay:
                    stop.wait(delay)
                    continue

                async def attempt():
                    client = create_client(
                        settings.config,
                        on_flood_wait=lambda error: persist_cooldown(settings, error, _clock()),
                    )
                    await reader_attempt(settings, client, stop)

                asyncio.run(attempt())
                failures = 0
                if not stop.is_set():
                    raise SourceError("reader_stopped")
            except SourceError as error:
                if error.code != "flood_wait":
                    for source in settings.config.sources:
                        if source.enabled and source.peer_id is not None:
                            persist_source_failure(settings, source, error, _clock())
                _report(settings, "reader", error)
                if error.code == "flood_wait":
                    stop.wait(0.2)
                    continue
                failures += 1
                wait_after_failure(stop, failures)
            except Exception as error:
                _report(settings, "reader", error)
                failures += 1
                wait_after_failure(stop, failures)


def _monitor_reader(settings, stop):
    from job_watcher.telegram_reader.incidents import check_scan_health

    while not stop.is_set():
        try:
            with transaction(settings.database) as conn:
                check_scan_health(conn, settings.config, _clock())
        except Exception as error:
            _report(settings, "scan_health", error)
        stop.wait(30)


def _live_poller(settings, stop):
    from job_watcher.telegram_bot.live_runtime import create_bot_client, poll_once
    from job_watcher.telegram_bot.api import BotApiError
    from job_watcher.telegram_bot.commands import CommandMenu

    client = create_bot_client(settings.config)
    health = ActivityReporter(settings.service, "bot_poller")
    menu = CommandMenu(settings.config)
    failures = 0
    try:
        while not stop.is_set():
            try:
                result = poll_once(settings, client, _clock)
                if result.error_code:
                    health.failure(
                        BotApiError(
                            result.error_code,
                            reason=result.error_reason,
                            operation=result.error_operation,
                        )
                    )
                elif result.polled:
                    health.success(processed=result.processed, **client.transport_statistics())
                    menu_error = menu.sync(client, _clock(), result.owner_language_codes)
                    if menu_error:
                        _report(settings, "bot_menu", menu_error)
                failures = 0
                if not result.processed:
                    stop.wait(settings.config.poll_interval_seconds)
            except Exception as error:
                health.failure(error)
                failures += 1
                wait_after_failure(stop, failures)
    finally:
        client.close()


def _live_sender(settings, stop):
    from job_watcher.telegram_bot.delivery import send_once
    from job_watcher.telegram_bot.monitor import send_monitor_once
    from job_watcher.telegram_bot.live_runtime import create_bot_client
    from job_watcher.telegram_bot.lifecycle import BotLifecycle

    client = create_bot_client(settings.config)
    health = ActivityReporter(settings.service, "bot_sender")
    lifecycle = BotLifecycle(settings, started_at=_clock())
    failures = 0
    try:
        while not stop.is_set():
            try:
                lifecycle.startup(_clock())
                completed = False

                def observe(error):
                    nonlocal completed
                    completed = True
                    if error is not None:
                        health.failure(error)
                    else:
                        health.success(**client.transport_statistics())

                worked = send_once(settings, client, _clock, on_outcome=observe)
                if not worked:
                    worked = send_monitor_once(settings, client, _clock, on_outcome=observe)
                if not completed:
                    health.waiting(**client.transport_statistics())
                failures = 0
                if not worked:
                    stop.wait(settings.config.poll_interval_seconds)
            except Exception as error:
                health.failure(error)
                failures += 1
                wait_after_failure(stop, failures)
    finally:
        try:
            if stop.is_set():
                lifecycle.send_shutdown(client, _clock)
        except Exception as error:
            _report(settings, "bot_shutdown", error)
        finally:
            client.close()
