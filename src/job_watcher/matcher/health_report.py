"""Weekly health figures computed from matcher-owned tables only.

Windows are half-open [start, end). Content outcomes describe the vacancies first
seen in a window, classified by their current Codex jobs; retrieval, Codex batch
and failure counts use their own timestamps. Every label is an error code, a
source ID or a host name, never vacancy text.
"""

from collections import Counter
from datetime import timedelta
from math import ceil
import re
from urllib.parse import urlsplit
from uuid import uuid4

from job_watcher.contracts.events import EventEnvelopeV2
from job_watcher.contracts.health import (
    COMPUTED_ROUTE,
    LABEL_PATTERN,
    MAX_BREAKDOWN,
    CodexStats,
    ContentOutcomes,
    HealthBacklog,
    HealthCount,
    HealthReportComputedV2,
    HealthWindow,
    HealthWindowDetails,
    RetrievalStats,
)
from job_watcher.infrastructure.outbox import enqueue_event

SHORT_TEXT_CHARACTERS = 600
STUCK_RETRY_AFTER = timedelta(hours=1)
STATEMENT_TIMEOUT = "60s"
_FULL_ORIGINS = {"original_page", "hirify_api"}
_PARTIAL_QUALITIES = {"post_fallback", "fragment"}
_ACTIVE_JOB_STATES = {"pending", "processing", "waiting_content"}
_LABEL = re.compile(LABEL_PATTERN)
_CODE = re.compile(r"^[a-z0-9_]{1,80}$")


def label(value, fallback="other"):
    value = str(value).strip() if value is not None else ""
    return value if value and _LABEL.fullmatch(value) else fallback


def domain(url):
    if not url:
        return "no_link"
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return "other"
    host = host.removeprefix("www.")
    return label(host)


def failure_key(error_code, http_status=None):
    code = error_code if isinstance(error_code, str) and _CODE.fullmatch(error_code) else None
    if code is None:
        return "unknown"
    status = str(http_status) if http_status not in (None, "") else ""
    return f"{code} {status}" if re.fullmatch(r"[1-5][0-9]{2}", status) else code


def top(counter, limit=MAX_BREAKDOWN):
    items = sorted(((k, n) for k, n in counter.items() if n > 0), key=lambda x: (-x[1], x[0]))
    return [HealthCount(key=key, count=count) for key, count in items[:limit]]


def classify_vacancy(processing_state, jobs):
    """Return (outcome, job) for one vacancy; jobs are dicts of its current Codex jobs.

    Each job has state, origin, quality, length and the unavailable failure fields.
    A vacancy assessed from any text counts as assessed even if another link of
    the same vacancy is unavailable.
    """
    if processing_state in {"locally_filtered", "screened_out"}:
        return "filtered", None
    succeeded = [j for j in jobs if j["state"] == "succeeded"]
    if succeeded:

        def rank(job):
            if job.get("quality") in _PARTIAL_QUALITIES:
                return 2
            if job.get("origin") == "telegram_post":
                return 1
            return 0

        best = min(succeeded, key=rank)
        return ("full", "telegram_post", "post_fallback")[rank(best)], best
    for outcome, states in (
        ("pending", _ACTIVE_JOB_STATES),
        ("unavailable", {"content_unavailable"}),
        ("failed", {"failed"}),
        ("filtered", {"screened_out"}),
    ):
        match = next((j for j in jobs if j["state"] in states), None)
        if match is not None:
            return outcome, match
    return "no_job", None


def summarize_content(vacancies):
    """vacancies: iterable of dicts with processing_state, source_id and jobs."""
    outcomes = Counter()
    reasons, sources, domains = Counter(), Counter(), Counter()
    for vacancy in vacancies:
        outcome, job = classify_vacancy(vacancy["processing_state"], vacancy["jobs"])
        outcomes[outcome] += 1
        if (
            outcome in {"full", "telegram_post", "post_fallback"}
            and (job["length"] or 0) < SHORT_TEXT_CHARACTERS
        ):
            outcomes["short"] += 1
        if outcome == "unavailable":
            reasons[
                failure_key(job.get("error_code"), job.get("http_status"))
                if job.get("error_code")
                else "no_request"
            ] += 1
            sources[label(vacancy.get("source_id"), "unknown")] += 1
            domains[domain(job.get("content_url"))] += 1
    return (
        ContentOutcomes(**{field: outcomes[field] for field in ContentOutcomes.model_fields}),
        top(reasons),
        top(sources),
        top(domains),
    )


def summarize_retrieval(rows):
    """rows: (state, error_code, http_status, target_url) of requests in one window."""
    stats = Counter()
    failures, domains = Counter(), Counter()
    for state, error_code, http_status, target_url in rows:
        stats["requests"] += 1
        if state in {"fetched", "cached"}:
            stats["succeeded"] += 1
        elif state in {"listing", "discovery"}:
            stats["listings"] += 1
        elif state == "failed":
            stats["failed"] += 1
            failures[failure_key(error_code, http_status)] += 1
            domains[domain(target_url)] += 1
        elif state == "superseded":
            stats["superseded"] += 1
        else:
            stats["in_flight"] += 1
    return (
        RetrievalStats(**{field: stats[field] for field in RetrievalStats.model_fields}),
        top(failures),
        top(domains),
    )


def summarize_codex(batches, job_failures):
    """batches: (error_code, item_count, input, cached, output, usage_known, completed)."""
    stats = Counter()
    errors = Counter()
    for error_code, items, input_tokens, cached, output, usage_known, completed in batches:
        stats["batches"] += 1
        stats["items"] += items or 0
        stats["input_tokens"] += input_tokens or 0
        stats["cached_input_tokens"] += cached or 0
        stats["output_tokens"] += output or 0
        if completed and not usage_known:
            stats["unknown_usage_batches"] += 1
        if error_code:
            stats["failed_batches"] += 1
            errors[failure_key(error_code)] += 1
    failures = Counter(failure_key(code) for code in job_failures)
    return (
        CodexStats(**{field: stats[field] for field in CodexStats.model_fields}),
        top(errors),
        top(failures),
    )


def _window_of(value, windows):
    for index, (start, end) in enumerate(windows):
        if start <= value < end:
            return index
    return None


def _content_rows(conn, start, end):
    return conn.execute(
        """WITH firsts AS (
          SELECT vacancy_id,min(received_at) AS first_at,
            (array_agg(source_id ORDER BY received_at,source_id))[1] AS source_id
          FROM monitor_publications WHERE vacancy_id IS NOT NULL
          GROUP BY vacancy_id HAVING min(received_at)>=%s AND min(received_at)<%s)
        SELECT f.vacancy_id,f.first_at,f.source_id,vp.state,j.state,
          c.content_metadata->>'origin',c.content_metadata->>'quality',length(j.text_body),
          j.content_url,d.error_code,d.http_status
        FROM firsts f LEFT JOIN vacancy_processing vp ON vp.vacancy_id=f.vacancy_id
        LEFT JOIN codex_jobs j ON j.vacancy_id=f.vacancy_id AND j.state<>'superseded'
        LEFT JOIN codex_job_context c ON c.job_id=j.job_id
        LEFT JOIN LATERAL (SELECT r.result->>'error_code' AS error_code,
            r.result->>'http_status' AS http_status FROM description_requests r
          WHERE j.state='content_unavailable' AND r.vacancy_id=j.vacancy_id
            AND r.target_url=j.content_url AND r.state IN ('failed','retrying')
          ORDER BY r.updated_at DESC,r.request_id LIMIT 1) d ON true""",
        (start, end),
    ).fetchall()


def _content_windows(conn, windows):
    vacancies = [{} for _ in windows]
    for (
        vacancy_id,
        first_at,
        source_id,
        processing,
        state,
        origin,
        quality,
        length,
        url,
        error_code,
        http_status,
    ) in _content_rows(conn, windows[0][0], windows[-1][1]):
        index = _window_of(first_at, windows)
        if index is None:
            continue
        entry = vacancies[index].setdefault(
            vacancy_id, {"processing_state": processing, "source_id": source_id, "jobs": []}
        )
        if state is not None:
            entry["jobs"].append(
                {
                    "state": state,
                    "origin": origin,
                    "quality": quality,
                    "length": length,
                    "content_url": url,
                    "error_code": error_code,
                    "http_status": http_status,
                }
            )
    return vacancies


def _grouped(rows, windows, *, at=0):
    grouped = [[] for _ in windows]
    for row in rows:
        index = _window_of(row[at], windows)
        if index is not None:
            grouped[index].append(row[:at] + row[at + 1 :])
    return grouped


def compute_window_figures(conn, windows):
    """windows: consecutive (start, end) pairs, oldest first."""
    start, end = windows[0][0], windows[-1][1]
    content = _content_windows(conn, windows)
    posts = _grouped(
        conn.execute(
            """SELECT min(received_at) FROM monitor_publications GROUP BY source_id,external_id
            HAVING min(received_at)>=%s AND min(received_at)<%s""",
            (start, end),
        ).fetchall(),
        windows,
    )
    retrieval = _grouped(
        conn.execute(
            """SELECT requested_at,state,result->>'error_code',result->>'http_status',target_url
            FROM description_requests WHERE requested_at>=%s AND requested_at<%s""",
            (start, end),
        ).fetchall(),
        windows,
    )
    batches = _grouped(
        conn.execute(
            """SELECT completed_at,error_code,item_count,input_tokens,cached_input_tokens,
            output_tokens,usage_known,true
            FROM codex_batches WHERE completed_at>=%s AND completed_at<%s""",
            (start, end),
        ).fetchall(),
        windows,
    )
    assessed = _grouped(
        conn.execute(
            """SELECT DISTINCT ON (j.job_id) b.completed_at,j.vacancy_id,
              extract(epoch FROM b.started_at-j.created_at),
              extract(epoch FROM b.completed_at-j.created_at)
            FROM codex_batch_sources s
            JOIN codex_batches b USING(token) JOIN codex_jobs j ON j.job_id=s.job_id
            WHERE b.purpose='matching' AND b.error_code IS NULL
            AND b.completed_at>=%s AND b.completed_at<%s
            ORDER BY j.job_id,b.completed_at""",
            (start, end),
        ).fetchall(),
        windows,
    )
    failures = _grouped(
        conn.execute(
            """SELECT created_at,last_error_code FROM codex_jobs
            WHERE state='failed' AND created_at>=%s AND created_at<%s""",
            (start, end),
        ).fetchall(),
        windows,
    )
    result = []
    for index, (window_start, window_end) in enumerate(windows):
        outcomes, reasons, sources, domains = summarize_content(content[index].values())
        retrieval_stats, retrieval_failures, failing_domains = summarize_retrieval(retrieval[index])
        codex, batch_errors, job_failures = summarize_codex(
            batches[index], [row[0] for row in failures[index]]
        )
        result.append(
            HealthWindow(
                start=window_start,
                end=window_end,
                posts_received=len(posts[index]),
                new_vacancies=len(content[index]),
                assessed_vacancies=len({row[0] for row in assessed[index]}),
                content=outcomes,
                unavailable_reasons=reasons,
                unavailable_sources=sources,
                unavailable_domains=domains,
                retrieval=retrieval_stats,
                retrieval_failures=retrieval_failures,
                retrieval_failing_domains=failing_domains,
                codex=codex,
                codex_batch_errors=batch_errors,
                codex_job_failures=job_failures,
            )
        )
    source_mix = [
        Counter(label(v["source_id"], "unknown") for v in group.values()) for group in content
    ]
    details = []
    for index, counts in enumerate(source_mix):
        other = source_mix[1 - index]
        valid_samples = [
            (wait, elapsed) for _, wait, elapsed in assessed[index] if 0 <= wait <= elapsed
        ]
        details.append(
            HealthWindowDetails(
                source_mix=top(counts),
                vacancies_from_other_sources=sum(
                    n for source, n in counts.items() if not other[source]
                ),
                retrieval_cooldown_timeouts=sum(
                    state == "failed"
                    and code in {"original_host_cooldown", "retrieval_deferred_timeout"}
                    for state, code, _, _ in retrieval[index]
                ),
                codex_failed_jobs=len(failures[index]),
                codex_latency_samples=len(valid_samples),
                codex_p50_queue_seconds=_percentile((wait for wait, _ in valid_samples), 0.50),
                codex_p95_job_seconds=_percentile((elapsed for _, elapsed in valid_samples), 0.95),
            )
        )
    return result, details, _comparable_mix(source_mix, result)


def _percentile(samples, fraction):
    ordered = sorted(samples)
    return int(ordered[ceil(len(ordered) * fraction) - 1]) if ordered else None


def _comparable_mix(source_mix, figures):
    old, new = source_mix
    old_total, new_total = sum(old.values()), sum(new.values())
    if not old_total or not new_total:
        return False
    mix_shift = (
        sum(abs(old[s] / old_total - new[s] / new_total) for s in old.keys() | new.keys()) / 2
    )
    old_filtered, new_filtered = (window.content.filtered for window in figures)
    return mix_shift < 0.10 and abs(old_filtered / old_total - new_filtered / new_total) < 0.10


def compute_backlog(conn, now):
    retrieval = conn.execute(
        """SELECT count(*) FILTER(WHERE state='pending'),count(*) FILTER(WHERE state='retrying'),
        count(*) FILTER(WHERE state='retrying'
          AND COALESCE((result->>'retry_after')::timestamptz,updated_at)<%s)
        FROM description_requests WHERE state IN ('pending','retrying')""",
        (now - STUCK_RETRY_AFTER,),
    ).fetchone()
    codex = conn.execute(
        """SELECT count(*) FILTER(WHERE state='pending'),count(*) FILTER(WHERE state='processing'),
        count(*) FILTER(WHERE state='waiting_content'),min(created_at) FILTER(WHERE state='pending')
        FROM codex_jobs WHERE state IN ('pending','processing','waiting_content')"""
    ).fetchone()
    state = conn.execute(
        "SELECT last_error_code,next_attempt_at FROM codex_state WHERE singleton"
    ).fetchone()
    last_error, paused_until = state if state else (None, None)
    return HealthBacklog(
        retrieval_pending=retrieval[0],
        retrieval_retrying=retrieval[1],
        retrieval_stuck=retrieval[2],
        codex_pending=codex[0],
        codex_processing=codex[1],
        codex_waiting_content=codex[2],
        codex_oldest_pending_at=codex[3],
        codex_paused_until=paused_until if paused_until and paused_until > now else None,
        codex_last_error_code=last_error if last_error and _CODE.fullmatch(last_error) else None,
    )


def compute_health_report(conn, request, now):
    end = request.window_end
    length = timedelta(days=request.window_days)
    windows = [(end - 2 * length, end - length), (end - length, end)]
    previous_timeout = conn.execute("SELECT current_setting('statement_timeout')").fetchone()[0]
    conn.execute("SELECT set_config('statement_timeout',%s,true)", (STATEMENT_TIMEOUT,))
    try:
        (previous, current), (previous_details, current_details), comparable_mix = (
            compute_window_figures(conn, windows)
        )
        backlog = compute_backlog(conn, now)
        oldest_retrieval = conn.execute(
            "SELECT min(requested_at) FROM description_requests WHERE state='pending'"
        ).fetchone()[0]
        oldest_waiting = conn.execute(
            "SELECT min(created_at) FROM codex_jobs WHERE state='waiting_content'"
        ).fetchone()[0]
    finally:
        conn.execute("SELECT set_config('statement_timeout',%s,true)", (previous_timeout,))
    return HealthReportComputedV2(
        request_id=request.request_id,
        owner_id=request.owner_id,
        computed_at=now,
        current=current,
        previous=previous,
        backlog=backlog,
        current_details=current_details,
        previous_details=previous_details,
        comparable_content_mix=comparable_mix,
        oldest_retrieval_pending_at=oldest_retrieval,
        oldest_codex_waiting_at=oldest_waiting,
    )


def answer_health_request(conn, event, now):
    report = compute_health_report(conn, event.payload, now)
    enqueue_event(
        conn,
        COMPUTED_ROUTE,
        EventEnvelopeV2(
            event_id=uuid4(),
            schema_version=2,
            occurred_at=now,
            correlation_id=event.correlation_id,
            payload=report,
        ),
    )
    return report


__all__ = [
    "answer_health_request",
    "classify_vacancy",
    "compute_health_report",
    "summarize_codex",
    "summarize_content",
    "summarize_retrieval",
]
