"""Transparent source yield from retained data; costs are batch apportions."""

from collections import Counter, defaultdict
from datetime import UTC, timedelta
from decimal import Decimal
import math

from job_watcher.domain.admission import admission_fingerprint
from job_watcher.domain.extraction import select_application_url
from job_watcher.domain.routing import route_results


def statistics_parameters(*, days=30, minimum_sample=20):
    if (
        type(days) is not int
        or not 1 <= days <= 365
        or type(minimum_sample) is not int
        or not 1 <= minimum_sample <= 10000
    ):
        raise ValueError("invalid source statistics window/sample")
    return {"days": days, "minimum_sample": minimum_sample}


def wilson_lower_bound(useful, settled):
    if type(useful) is not int or type(settled) is not int or not 0 <= useful <= settled:
        raise ValueError("invalid source sample")
    if not settled:
        return None
    if not useful:
        return 0.0
    z = 1.959963984540054
    p = useful / settled
    return max(
        0,
        (
            p
            + z * z / (2 * settled)
            - z * math.sqrt(p * (1 - p) / settled + z * z / (4 * settled * settled))
        )
        / (1 + z * z / settled),
    )


def record_batch_sources(conn, token, items):
    for item in items:
        sources = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT b.source_id FROM publication_content_bindings b "
                "JOIN observation_heads h USING(source_id,external_id,source_revision) "
                "JOIN publication_admission a USING(source_id,external_id,source_revision) "
                "WHERE b.job_id=%s AND a.state='admitted' ORDER BY b.source_id",
                (item["id"],),
            ).fetchall()
        ]
        for source in sources:
            conn.execute(
                "INSERT INTO codex_batch_sources VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (
                    token,
                    item["id"],
                    source,
                    Decimal(1) / Decimal(len(items)) / Decimal(len(sources)),
                ),
            )


def matching_usage(conn, start, end):
    rows = conn.execute(
        """SELECT s.source_id,sum(b.input_tokens*s.weight),sum(b.cached_input_tokens*s.weight),
        sum(b.output_tokens*s.weight),count(DISTINCT b.token),
        bool_or(NOT b.usage_known),
        COALESCE(sum((b.input_tokens+b.output_tokens)*s.weight) FILTER(WHERE b.usage_known),0)
        FROM codex_batch_sources s JOIN codex_batches b USING(token)
        WHERE b.started_at>=%s AND b.started_at<%s AND b.purpose IN ('matching','post_triage')
        GROUP BY s.source_id""",
        (start, end),
    ).fetchall()
    by_source = {
        s: {
            "estimated_input_tokens": None if incomplete else float(i),
            "estimated_cached_input_tokens": None if incomplete else float(c),
            "estimated_output_tokens": None if incomplete else float(o),
            "estimated_tokens": None if incomplete else float(i + o),
            "known_attributed_tokens": float(known),
            "incomplete": incomplete,
            "attributed_batches": batches,
        }
        for s, i, c, o, batches, incomplete, known in rows
    }
    total = conn.execute(
        """SELECT count(*),COALESCE(sum(input_tokens+output_tokens),0),
        count(*) FILTER(WHERE NOT EXISTS(SELECT 1 FROM codex_batch_sources s WHERE s.token=b.token)),
        count(*) FILTER(WHERE completed_at IS NULL),
        count(*) FILTER(WHERE NOT usage_known),
        COALESCE(sum(input_tokens+output_tokens) FILTER(WHERE usage_known),0)
        FROM codex_batches b WHERE started_at>=%s AND started_at<%s AND purpose IN ('matching','post_triage')""",
        (start, end),
    ).fetchone()
    attributed = sum(x["known_attributed_tokens"] for x in by_source.values())
    return by_source, {
        "batches": total[0],
        "actual_tokens": total[1] if not total[4] else None,
        "known_actual_tokens": total[5],
        "attributed_tokens": round(attributed, 8),
        "unattributed_tokens": round(total[5] - attributed, 8),
        "batches_without_attribution": total[2],
        "in_flight_batches": total[3],
        "unknown_usage_batches": total[4],
        "attribution": "equal_per_item_then_per_source_estimate",
    }


def source_statistics(conn, config, now, *, days=30, minimum_sample=20):
    from .feedback_learning import active_rules
    from .semantic import semantic_key

    statistics_parameters(days=days, minimum_sample=minimum_sample)
    if now.tzinfo is None:
        raise ValueError("statistics require an aware UTC time")
    end = now.astimezone(UTC)
    start = end - timedelta(days=days)
    approved = {p.id: p.version for p in config.profiles if p.enabled and p.reviewed}
    policy = admission_fingerprint(config.admission, config.profiles)
    feedback = active_rules(conn, config.profiles)
    from .search_settings import profile_weights

    weights = profile_weights(conn, config.profiles)
    rows = conn.execute(
        """WITH heads AS (SELECT DISTINCT ON(source_id,external_id) p.*,
          min(received_at) OVER(PARTITION BY source_id,external_id) AS first_received
          FROM monitor_publications p ORDER BY source_id,external_id,source_revision DESC)
        SELECT h.source_id,h.first_received,h.payload->>'application_url',h.payload->'candidate_urls',
          a.state,a.reason,a.template_hits,a.policy_fingerprint,j.state,j.cache_key,j.text_body,
          COALESCE(b.content_url,c.canonical_url),j.cache_hit,
          COALESCE(own.results,cache.results,e.payload->'profile_results'),
          COALESCE(h.vacancy_id::text,h.pending_key),c.content_metadata->>'quality'
        FROM heads h LEFT JOIN publication_admission a USING(source_id,external_id,source_revision)
        LEFT JOIN vacancies v ON v.vacancy_id=h.vacancy_id
        LEFT JOIN live_evaluations e ON e.vacancy_id=v.vacancy_id AND e.vacancy_version=v.current_version
        LEFT JOIN publication_content_bindings b USING(source_id,external_id,source_revision)
        LEFT JOIN codex_jobs j ON j.job_id=b.job_id
        LEFT JOIN codex_job_results own ON own.job_id=j.job_id
        LEFT JOIN codex_cache cache ON cache.cache_key=j.cache_key
        LEFT JOIN codex_job_context c ON c.job_id=j.job_id
        LEFT JOIN opportunity_links ol ON ol.source_id=h.source_id AND ol.external_id=h.external_id
        LEFT JOIN source_post_heads sp ON sp.source_id=h.source_id AND sp.external_id=h.external_id
        WHERE h.first_received>=%s AND h.first_received<%s
        AND (ol.active IS NULL OR ol.active) AND NOT COALESCE(sp.container,false)
        AND NOT COALESCE(ol.discovery_container,false)""",
        (start, end),
    ).fetchall()
    sources = defaultdict(
        lambda: {
            "counts": Counter(),
            "reasons": Counter(),
            "template_hits": Counter(),
            "profiles": defaultdict(Counter),
        }
    )
    current_keys = {}
    seen = set()
    for (
        source,
        first,
        url,
        candidates,
        local,
        reason,
        hits,
        fp,
        state,
        key,
        text,
        content_url,
        cached,
        evaluation,
        vacancy,
        quality,
    ) in rows:
        if (source, vacancy) in seen:
            continue
        seen.add((source, vacancy))
        data = sources[source]
        counts = data["counts"]
        counts["received"] += 1
        counts["unique_jobs"] += 1
        if local == "admitted":
            counts["first_stage_passed"] += 1
        data["template_hits"].update(hits or [])
        if fp != policy:
            counts["stale_policy"] += 1
            continue
        if local == "locally_filtered":
            counts["locally_filtered"] += 1
            counts["settled"] += 1
            data["reasons"][reason] += 1
            continue
        if quality in {"post_fallback", "fragment"} and state != "screened_out":
            counts["partial_content"] += 1
            counts["evaluated"] += state == "succeeded"
            counts["pending"] += state != "succeeded"
            continue
        if state in {"failed", "pending", "processing", "waiting_content"}:
            counts["pending" if state == "processing" else state] += 1
            continue
        if state == "content_unavailable":
            # Retrieval is final: no text to assess, but not a useless vacancy.
            counts["content_unavailable"] += 1
            continue
        selected_url = select_application_url([url] if url else candidates or [])
        if config.codex.enabled and (
            not content_url or (not config.content.enabled and selected_url != content_url)
        ):
            counts["waiting_content"] += 1
            continue
        if config.codex.enabled and key:
            if key not in current_keys:
                current_keys[key] = key in {
                    semantic_key(text, config.profiles, config.codex, feedback_rules=feedback),
                    semantic_key(
                        text,
                        config.profiles,
                        config.codex,
                        feedback_rules=feedback,
                        _version="semantic-v2",
                    ),
                }
            if not current_keys[key]:
                counts["stale_policy"] += 1
                continue
        if state == "screened_out":
            counts["screened_out"] += 1
            counts["settled"] += 1
        elif evaluation:
            results = evaluation
            if {r["profile_id"]: r["profile_version"] for r in results} != approved:
                counts["stale_policy"] += 1
                continue
            route = route_results(results, config.match_thresholds, approved, weights)
            if route == "pending":
                counts["evaluated"] += 1
                counts["evaluated_unknown"] += 1
                continue
            counts["evaluated"] += 1
            counts["settled"] += 1
            counts[route] += 1
            counts["useful"] += route in {"chosen", "potential"}
            for result in results:
                r = route_results(
                    [result],
                    config.match_thresholds,
                    {result["profile_id"]: approved[result["profile_id"]]},
                )
                data["profiles"][result["profile_id"]][r] += 1
        else:
            counts["pending"] += 1
        counts["cache_hits"] += bool(cached)
    raw_counts = dict(
        conn.execute(
            """WITH heads AS (SELECT DISTINCT ON(source_id,external_id) p.*,
        min(received_at) OVER(PARTITION BY source_id,external_id) AS first_received FROM monitor_publications p
        ORDER BY source_id,external_id,source_revision DESC)
        SELECT h.source_id,count(*) FROM heads h LEFT JOIN opportunity_links l USING(source_id,external_id)
        WHERE (l.external_id IS NULL OR l.external_id=l.parent_external_id) AND h.first_received>=%s AND h.first_received<%s GROUP BY h.source_id""",
            (start, end),
        ).fetchall()
    )
    for source, total in raw_counts.items():
        sources[source]["counts"]["received"] = total
    for source, kind, error, url in conn.execute(
        "SELECT source_id,kind,processing_error,payload->>'publication_url' FROM source_post_heads WHERE container AND kind IN ('uncertain','other') AND updated_at>=%s AND updated_at<%s",
        (start, end),
    ).fetchall():
        data = sources[source]
        data["counts"]["triage_uncertain" if error else "triage_pending"] += 1
        if error:
            data["reasons"][error] += 1
            data.setdefault("issues", [])
            if len(data["issues"]) < 10:
                data["issues"].append(dict(code=error, source_url=url))
    usage, totals = matching_usage(conn, start, end)
    # Include configured sources with no data and sources with historical costs.
    for source in set(config.source_labels) | set(usage):
        sources[source]
    values = []
    count_names = (
        "received",
        "unique_jobs",
        "partial_content",
        "triage_pending",
        "triage_uncertain",
        "first_stage_passed",
        "locally_filtered",
        "screened_out",
        "evaluated",
        "evaluated_unknown",
        "waiting_content",
        "content_unavailable",
        "failed",
        "pending",
        "stale_policy",
        "chosen",
        "potential",
        "rejected",
        "settled",
        "useful",
        "cache_hits",
    )
    for source, data in sources.items():
        counts = data["counts"]
        cost = usage.get(source)
        value = {
            "source_id": source,
            "label": config.source_labels.get(source, source),
            **{name: counts[name] for name in count_names},
            "raw_posts": counts["received"],
            "issues": data.get("issues", []),
            "permission_blocked": None,
            "permission_status": "not_established_by_matcher",
            "reasons": dict(data["reasons"]),
            "template_hits": dict(data["template_hits"]),
            "profiles": {p: dict(c) for p, c in data["profiles"].items()},
            "useful_yield": counts["useful"] / counts["settled"] if counts["settled"] else None,
            "processing_coverage": counts["settled"] / counts["unique_jobs"]
            if counts["unique_jobs"]
            else None,
            "wilson_lower_bound": wilson_lower_bound(counts["useful"], counts["settled"]),
            "rank_state": "ranked"
            if counts["settled"] >= minimum_sample
            else "insufficient_sample",
            "estimated_tokens": cost["estimated_tokens"] if cost else None,
            "usage": cost,
            "useful_per_1000_estimated_tokens": counts["useful"] * 1000 / cost["estimated_tokens"]
            if cost and cost["estimated_tokens"] is not None and cost["estimated_tokens"] > 0
            else None,
        }
        values.append(value)
    values.sort(
        key=lambda s: (
            s["rank_state"] != "ranked",
            -(s["wilson_lower_bound"] or 0),
            -s["useful"],
            s["source_id"],
        )
    )
    rank = 0
    for value in values:
        if value["rank_state"] == "ranked":
            rank += 1
        value["rank"] = rank if value["rank_state"] == "ranked" else None
    earliest = conn.execute("SELECT min(received_at) FROM monitor_publications").fetchone()[0]
    return {
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "minimum_sample": minimum_sample,
        "history_basis": "retained_records_only",
        "historical_coverage_complete": None,
        "available_observations_since": earliest.isoformat() if earliest else None,
        "matching_usage": totals,
        "sources": values,
    }
