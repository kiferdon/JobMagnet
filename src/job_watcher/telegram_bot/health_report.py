"""Bot-owned health report schedule, matcher requests, snapshots and rendering.

The bot plans the weekly report (like digests: missed runs, DST, persisted
schedule state) and asks the matcher through ``health.report.requested``. The
matcher answers with ``health.report.computed``; the bot stores that snapshot with
its own delivery counts and sends it as durable outbound parts. ``/health`` asks
for an extra report now and never touches the planned schedule state.
"""

from datetime import timedelta
from hashlib import sha256
import json
import math
from uuid import uuid4
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from job_watcher.contracts.events import EventEnvelope
from job_watcher.contracts.health import REQUESTED_ROUTE, HealthReportRequested
from job_watcher.infrastructure.outbox import enqueue_event

WINDOW_DAYS = 7
MANUAL_REUSE = timedelta(minutes=10)
OLD_PENDING = timedelta(hours=2)
WEEKDAYS_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WARN = " ⚠️"
SPECIAL_LABELS = {
    "no_link": "без ссылки",
    "no_request": "нет запроса",
    "unknown": "неизвестно",
    "other": "прочее",
}


def schedule_fingerprint(config):
    value = dict(schedule=config.health_report.model_dump(mode="json"), timezone=config.timezone)
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def request_health_report(
    conn, config, now, *, trigger, window_end, scheduled_at=None, bot_update_id=None
):
    request_id = uuid4()
    inserted = conn.execute(
        """INSERT INTO health_reports(request_id,owner_id,trigger,scheduled_at,requested_at,
        window_end,window_days,bot_update_id) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING request_id""",
        (
            request_id,
            config.owner_id,
            trigger,
            scheduled_at,
            now,
            window_end,
            WINDOW_DAYS,
            bot_update_id,
        ),
    ).fetchone()
    if inserted is None:
        return None
    event_id = uuid4()
    enqueue_event(
        conn,
        REQUESTED_ROUTE,
        EventEnvelope(
            event_id=event_id,
            schema_version=1,
            occurred_at=now,
            correlation_id=request_id,
            payload=HealthReportRequested(
                request_id=request_id,
                owner_id=config.owner_id,
                trigger=trigger,
                window_end=window_end,
                window_days=WINDOW_DAYS,
                requested_at=now,
            ),
        ),
    )
    return request_id


def plan_due_health_report(conn, config, now):
    """Request at most one planned report per due slot; returns its request ID."""
    from job_watcher.infrastructure.runtime_control import draining
    from .control import binding_matches
    from .digests import next_digest_at

    schedule = config.health_report
    if not schedule.enabled or draining(conn) or not binding_matches(conn, config):
        return None
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('job_watcher_health_report'))")
    fingerprint = schedule_fingerprint(config)
    state = conn.execute(
        "SELECT fingerprint,next_run_at FROM health_report_schedule_state WHERE singleton FOR UPDATE"
    ).fetchone()
    if state is None or state[0] != fingerprint:
        due = next_digest_at(schedule, config.timezone, now - timedelta(microseconds=1))
        conn.execute(
            """INSERT INTO health_report_schedule_state VALUES(true,%s,%s)
            ON CONFLICT(singleton) DO UPDATE SET fingerprint=EXCLUDED.fingerprint,
            next_run_at=EXCLUDED.next_run_at""",
            (fingerprint, due),
        )
    else:
        due = state[1]
    if due > now:
        return None
    conn.execute(
        "UPDATE health_report_schedule_state SET next_run_at=%s WHERE singleton",
        (next_digest_at(schedule, config.timezone, now),),
    )
    if schedule.missed_runs == "next_scheduled" and due < now - timedelta(minutes=1):
        return None
    # A catch-up run reports the week that ended at the missed slot.
    return request_health_report(
        conn, config, now, trigger="scheduled", window_end=due, scheduled_at=due
    )


def next_planned_report(conn, config):
    if not config.health_report.enabled:
        return None
    row = conn.execute(
        "SELECT fingerprint,next_run_at FROM health_report_schedule_state WHERE singleton"
    ).fetchone()
    return row[1] if row and row[0] == schedule_fingerprint(config) else None


def describe_schedule(config):
    schedule = config.health_report
    days = ", ".join(WEEKDAYS_EN[day - 1] for day in sorted(schedule.weekdays))
    return f"{days} at {schedule.time} {config.timezone}"


def request_manual_report(conn, config, now, update_id):
    zone = ZoneInfo(config.timezone)
    recent = conn.execute(
        """SELECT requested_at FROM health_reports WHERE owner_id=%s AND state='requested'
        AND requested_at>%s ORDER BY requested_at DESC LIMIT 1""",
        (config.owner_id, now - MANUAL_REUSE),
    ).fetchone()
    if recent:
        reply = [
            "A health report requested at "
            + recent[0].astimezone(zone).strftime("%H:%M")
            + " is still being prepared; it arrives as a separate message."
        ]
    else:
        request_health_report(
            conn, config, now, trigger="manual", window_end=now, bot_update_id=update_id
        )
        reply = [
            "Health report requested for the last 7 days. It arrives as a separate "
            "message once the matcher has computed it.",
            "The planned weekly report is unchanged.",
        ]
    planned = next_planned_report(conn, config)
    if planned:
        reply.append(
            "Next planned report: " + planned.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z") + "."
        )
    elif not config.health_report.enabled:
        reply.append("Planned health reports are disabled.")
    return "\n".join(reply)


def bot_counts(conn, start, end):
    alerts = conn.execute(
        """SELECT count(DISTINCT delivery_id) FROM outbound_parts WHERE purpose='alert'
        AND part_index=0 AND state='sent' AND sent_at>=%s AND sent_at<%s""",
        (start, end),
    ).fetchone()[0]
    digests, members = conn.execute(
        """WITH runs AS (
            SELECT d.run_id FROM digest_runs d JOIN outbound_parts p ON p.digest_run_id=d.run_id
            WHERE d.state='sent' GROUP BY d.run_id HAVING max(p.sent_at)>=%s AND max(p.sent_at)<%s)
        SELECT (SELECT count(*) FROM runs),
          (SELECT count(*) FROM digest_members WHERE run_id IN (SELECT run_id FROM runs))""",
        (start, end),
    ).fetchone()
    failures, failed_parts = conn.execute(
        """SELECT count(*),count(DISTINCT a.part_id)
        FROM outbound_attempts a JOIN outbound_parts p USING(part_id)
        WHERE a.completed_at>=%s AND a.completed_at<%s
          AND a.outcome<>'sent' AND p.operation<>'delete'""",
        (start, end),
    ).fetchone()
    alert_samples, confirmed_samples, alert_within_30s, p95 = conn.execute(
        """WITH candidates AS (
            SELECT p.delivery_id,p.sent_at,p.part_id,
                (s.payload->>'discovered_at')::timestamptz AS discovered_at
            FROM outbound_parts p JOIN live_delivery_snapshots s USING(snapshot_id)
            WHERE p.purpose='alert' AND p.part_index=0 AND p.operation='send'
                AND (p.state='sent' OR (s.selected AND p.state<>'superseded'))
                AND p.created_at<%s AND s.payload->>'discovered_at' IS NOT NULL),
        samples AS (
            SELECT DISTINCT ON(delivery_id) discovered_at,extract(epoch FROM
               CASE WHEN sent_at<%s AND sent_at>=discovered_at THEN sent_at-discovered_at END) AS delay
            FROM candidates
            WHERE discovered_at>=%s AND discovered_at<%s
            ORDER BY delivery_id,sent_at NULLS LAST,part_id)
        SELECT count(*),count(delay),count(*) FILTER(WHERE delay<=30),
            ceil(percentile_cont(.95) WITHIN GROUP (ORDER BY delay))::bigint
        FROM samples""",
        (end, end, start, end),
    ).fetchone()
    return {
        "alerts": alerts,
        "digests": digests,
        "digest_vacancies": members,
        "send_failures": failures,
        "send_failed_parts": failed_parts,
        "alert_latency_samples": alert_samples,
        "alert_latency_confirmed": confirmed_samples,
        "alert_within_30s": alert_within_30s,
        "alert_latency_p95_seconds": p95,
    }


def accept_health_report(conn, event, config, now):
    """Store one computed report and queue its parts; repeats are ignored."""
    report = event.payload
    row = conn.execute(
        "SELECT state,owner_id FROM health_reports WHERE request_id=%s FOR UPDATE",
        (report.request_id,),
    ).fetchone()
    if row is None or row[0] != "requested" or row[1] != report.owner_id:
        return False
    counts = {
        "current": bot_counts(conn, report.current.start, report.current.end),
        "previous": bot_counts(conn, report.previous.start, report.previous.end),
    }
    body = render_health_report(report, counts, config)
    conn.execute(
        """UPDATE health_reports SET state='ready',received_at=%s,snapshot=%s,bot_counts=%s,body=%s
        WHERE request_id=%s""",
        (now, Jsonb(report.model_dump(mode="json")), Jsonb(counts), body, report.request_id),
    )
    queue_health_parts(
        conn, config, now, report.request_id, event.event_id, event.correlation_id, body
    )
    return True


def queue_health_parts(conn, config, now, request_id, event_id, correlation_id, body):
    from .rendering import split_notification

    if config.destination_chat_id is None or config.notification_bot_id is None:
        return
    for index, part in enumerate(split_notification(body, config.delivery_limits.max_utf16_units)):
        conn.execute(
            """INSERT INTO outbound_parts(part_id,purpose,part_index,destination_chat_id,
            notification_bot_id,body,origin_event_id,correlation_id,next_attempt_at,created_at,
            health_report_id) VALUES(%s,'health',%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                uuid4(),
                index,
                config.destination_chat_id,
                config.notification_bot_id,
                part,
                event_id,
                correlation_id,
                now,
                now,
                request_id,
            ),
        )


# --- rendering -------------------------------------------------------------


def worse_up(current, previous):
    return current - previous >= max(3, math.ceil(previous * 0.2))


def worse_down(current, previous):
    return previous - current >= max(3, math.ceil(previous * 0.2))


def share_worse(current, current_base, previous, previous_base, *, higher_is_worse=True):
    """Compare shares when both windows have a sample; otherwise compare counts."""
    if current_base >= 10 and previous_base >= 10:
        delta = current / current_base - previous / previous_base
        return delta >= 0.05 if higher_is_worse else delta <= -0.05
    return (worse_up if higher_is_worse else worse_down)(current, previous)


def number(value):
    if value < 10000:
        return str(value)
    if value < 1_000_000:
        return f"{value / 1000:.1f}".replace(".", ",") + " тыс"
    return f"{value / 1_000_000:.1f}".replace(".", ",") + " млн"


def age(delta):
    minutes = max(0, int(delta.total_seconds() // 60))
    if minutes < 120:
        return f"{minutes} мин"
    if minutes < 48 * 60:
        return f"{minutes // 60} ч"
    return f"{minutes // 1440} дн"


def content_base(content):
    return (
        content.full
        + content.telegram_post
        + content.post_fallback
        + content.unavailable
        + content.pending
        + content.failed
    )


def _share(value, base):
    return f"{round(100 * value / base)}%" if base else "—"


def _breakdown(items, config=None, *, sources=False):
    rendered = []
    for item in items[:5]:
        name = SPECIAL_LABELS.get(item.key, item.key)
        if sources and config is not None:
            name = config.source_labels.get(item.key, name)
        rendered.append(f"{name} — {item.count}")
    return ", ".join(rendered)


def render_health_report(report, counts, config):
    zone = ZoneInfo(config.timezone)
    cur, prev, backlog = report.current, report.previous, report.backlog
    bot, bot_prev = counts["current"], counts["previous"]
    worse = []
    details = getattr(report, "current_details", None)
    prev_details = getattr(report, "previous_details", None)
    comparable = getattr(report, "comparable_content_mix", True)

    def flag(condition, name):
        if condition:
            worse.append(name)
            return WARN
        return ""

    def stamp(value):
        return value.astimezone(zone).strftime("%d.%m %H:%M")

    lines = [
        "🩺 Состояние системы за 7 дней",
        f"{stamp(cur.start)} — {stamp(cur.end)} ({config.timezone})",
        "В скобках — предыдущие 7 дней; ⚠️ — хуже, чем неделей раньше.",
        "",
        "📥 Поток",
        f"Постов: {cur.posts_received} ({prev.posts_received}) · "
        f"новых вакансий: {cur.new_vacancies} ({prev.new_vacancies})",
        f"Оценено Codex: {cur.assessed_vacancies} ({prev.assessed_vacancies})"
        + flag(
            comparable and worse_down(cur.assessed_vacancies, prev.assessed_vacancies),
            "оценено Codex",
        ),
        f"Алертов: {bot['alerts']} ({bot_prev['alerts']}) · дайджестов: {bot['digests']} "
        f"({bot_prev['digests']}), вакансий в них: {bot['digest_vacancies']} "
        f"({bot_prev['digest_vacancies']})",
    ]
    if bot["send_failures"] or bot_prev["send_failures"]:
        lines.append(
            f"Неудачных попыток отправки: {bot['send_failures']} ({bot_prev['send_failures']})"
            + (
                f" · частей затронуто: {bot['send_failed_parts']}"
                if "send_failed_parts" in bot
                else ""
            )
            + flag(worse_up(bot["send_failures"], bot_prev["send_failures"]), "сбои отправки")
        )

    samples = bot.get("alert_latency_samples", 0)
    if samples:
        lines.append(
            f"Обнаружение → отправка алерта: ≤30 с {bot['alert_within_30s']}/{samples}"
            f" · доставлено {bot['alert_latency_confirmed']}/{samples}"
            + (
                f" · p95 {bot['alert_latency_p95_seconds']} с среди доставленных"
                if bot["alert_latency_confirmed"]
                else ""
            )
        )
    if details:
        lines.append(
            f"Из источников без вакансий в прошлой неделе: "
            f"{details.vacancies_from_other_sources}/{cur.new_vacancies}."
        )
        if details.source_mix:
            lines.append(
                "Источники новых вакансий: " + _breakdown(details.source_mix, config, sources=True)
            )
        if not comparable:
            lines.append(
                "Изменился состав источников или доля фильтрации. Сравнения покрытия справочные."
            )
    c, p = cur.content, prev.content
    base, prev_base = content_base(c), content_base(p)
    lines += [
        "",
        "📄 Текст новых вакансий",
        f"В расчёте {base}/{cur.new_vacancies} ({prev_base}/{prev.new_vacancies}). Показаны текущие состояния.",
        f"Полный текст (страница/API): {c.full} · {_share(c.full, base)} "
        f"({_share(p.full, prev_base)})"
        + flag(
            comparable and share_worse(c.full, base, p.full, prev_base, higher_is_worse=False),
            "полный текст",
        ),
        f"Только пост (fallback): {c.post_fallback} · {_share(c.post_fallback, base)} "
        f"({_share(p.post_fallback, prev_base)})"
        + flag(
            comparable and share_worse(c.post_fallback, base, p.post_fallback, prev_base),
            "fallback на пост",
        ),
        f"Пост без ссылки: {c.telegram_post} · {_share(c.telegram_post, base)} "
        f"({_share(p.telegram_post, prev_base)})",
        f"Короткий текст (<600 симв.): {c.short} ({p.short})"
        + flag(comparable and share_worse(c.short, base, p.short, prev_base), "короткие тексты"),
        f"Content unavailable: {c.unavailable} · {_share(c.unavailable, base)} "
        f"({_share(p.unavailable, prev_base)})"
        + flag(
            comparable and share_worse(c.unavailable, base, p.unavailable, prev_base),
            "Content unavailable",
        ),
    ]
    if cur.unavailable_reasons:
        lines.append("  причины: " + _breakdown(cur.unavailable_reasons))
    if cur.unavailable_sources:
        lines.append("  источники: " + _breakdown(cur.unavailable_sources, config, sources=True))
    if cur.unavailable_domains:
        lines.append("  домены: " + _breakdown(cur.unavailable_domains))
    lines.append(
        f"Ждут текст/оценку: {c.pending} · ошибка оценки: {c.failed}"
        + flag(worse_up(c.failed, p.failed), "ошибки оценки")
        + f" · отфильтровано: {c.filtered} · без задания Codex: {c.no_job}"
    )

    r, rp = cur.retrieval, prev.retrieval
    done, prev_done = r.succeeded + r.listings + r.failed, rp.succeeded + rp.listings + rp.failed
    lines += [
        "",
        "🌐 Загрузка описаний",
        f"Запросов: {r.requests} ({rp.requests}) · успешно: {r.succeeded} ({rp.succeeded}) · "
        f"страниц-списков: {r.listings}",
        f"Ошибок: {r.failed} · {_share(r.failed, done)} ({rp.failed} · "
        f"{_share(rp.failed, prev_done)})"
        + flag(comparable and share_worse(r.failed, done, rp.failed, prev_done), "ошибки загрузки"),
    ]
    lines.append(
        f"Итоговых {done} ({prev_done}) · в работе {r.in_flight} · заменено {r.superseded}."
    )
    if details and details.retrieval_cooldown_timeouts:
        lines.append(
            f"Из ошибок: истекло ожидание/пауза хоста {details.retrieval_cooldown_timeouts}."
        )
    if details and report.oldest_retrieval_pending_at:
        waited = report.computed_at - report.oldest_retrieval_pending_at
        lines.append(f"Самый старый запрос в очереди: {age(waited)}.")
    if cur.retrieval_failures:
        lines.append("  " + _breakdown(cur.retrieval_failures))
    if cur.retrieval_failing_domains:
        lines.append("  домены: " + _breakdown(cur.retrieval_failing_domains))
    lines.append(
        f"Сейчас в matcher: в очереди {backlog.retrieval_pending} · повтор {backlog.retrieval_retrying}"
        f" · зависло >1 ч: {backlog.retrieval_stuck}"
        + flag(backlog.retrieval_stuck > 0, "зависшие загрузки")
    )

    x, xp = cur.codex, prev.codex
    lines += [
        "",
        "🤖 Codex",
        f"Пакетов: {x.batches} ({xp.batches}) · с ошибкой: {x.failed_batches} "
        f"· {_share(x.failed_batches, x.batches)} ({xp.failed_batches} · {_share(xp.failed_batches, xp.batches)})"
        + flag(
            share_worse(x.failed_batches, x.batches, xp.failed_batches, xp.batches),
            "ошибки пакетов Codex",
        )
        + f" · заданий: {x.items} ({xp.items})",
    ]
    if cur.codex_batch_errors:
        lines.append("  " + _breakdown(cur.codex_batch_errors))
    failed_jobs = (
        details.codex_failed_jobs if details else sum(item.count for item in cur.codex_job_failures)
    )
    failed_jobs_prev = (
        prev_details.codex_failed_jobs
        if prev_details
        else sum(item.count for item in prev.codex_job_failures)
    )
    if details and details.codex_latency_samples:
        lines.append(
            f"Задания Codex, n={details.codex_latency_samples}: "
            f"ожидание p50 {details.codex_p50_queue_seconds} с · завершение p95 {details.codex_p95_job_seconds} с."
        )
    if details and report.oldest_codex_waiting_at:
        waited = report.computed_at - report.oldest_codex_waiting_at
        lines.append(f"Старейшее ожидание текста: {age(waited)}.")
    if failed_jobs or failed_jobs_prev:
        lines.append(
            f"Отказы заданий: {failed_jobs} ({failed_jobs_prev})"
            + flag(worse_up(failed_jobs, failed_jobs_prev), "отказы заданий Codex")
            + (": " + _breakdown(cur.codex_job_failures) if cur.codex_job_failures else "")
        )
    lines.append(
        f"Токены: вход {number(x.input_tokens)} (кэш {number(x.cached_input_tokens)}) · "
        f"выход {number(x.output_tokens)}; неделей раньше: вход {number(xp.input_tokens)}, "
        f"выход {number(xp.output_tokens)}"
        + (f" · без учёта: {x.unknown_usage_batches}" if x.unknown_usage_batches else "")
    )
    oldest = ""
    if backlog.codex_oldest_pending_at is not None:
        waited = report.computed_at - backlog.codex_oldest_pending_at
        oldest = f" · старейшее ожидание {age(waited)}" + flag(
            waited > OLD_PENDING, "очередь Codex"
        )
    lines.append(
        f"Сейчас: ждут {backlog.codex_pending} · в работе {backlog.codex_processing} · "
        f"ждут текст {backlog.codex_waiting_content}" + oldest
    )
    if backlog.codex_paused_until is not None:
        lines.append(
            f"Codex на паузе до {stamp(backlog.codex_paused_until)}"
            + (f" ({backlog.codex_last_error_code})" if backlog.codex_last_error_code else "")
            + flag(True, "пауза Codex")
        )
    lines += [
        "",
        "Итог: " + ("хуже — " + ", ".join(worse) + "." if worse else "ухудшений нет ✅"),
    ]
    if report.computed_at - cur.end > timedelta(hours=1):
        lines.append(f"Посчитано {stamp(report.computed_at)} (отчёт запоздал).")
    return "\n".join(lines)
