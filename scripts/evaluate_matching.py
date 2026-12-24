"""Freeze bot assessments and compare digest routing policies without inference."""

import argparse
from datetime import UTC, datetime
from decimal import Decimal, DecimalException
from hashlib import sha256
from html import escape
from importlib import import_module
import json
import os
from pathlib import Path
import sys
from typing import Annotated, Literal

from pydantic import Field, ValidationError, model_validator

from job_watcher.config import service_settings
from job_watcher.config_delivery import MatchThresholds
from job_watcher.config_live import load_live_config
from job_watcher.contracts.base import WireModel, utc_timestamp
from job_watcher.contracts.company import public_web_url
from job_watcher.domain.routing import best_result, route_results
from job_watcher.infrastructure.database import connect_database
from job_watcher.telegram_bot.delivery_repository import approved_profile_versions
from job_watcher.telegram_bot.search_settings import routing_weights

Verdict = Literal["apply", "review", "skip"]
UnitScore = Annotated[Decimal, Field(ge=0, le=1)]
VERDICTS = ("apply", "review", "skip")
UNRESOLVED = {"pending", "content_unavailable", "failed"}


class RoutingResult(WireModel):
    profile_id: str
    profile_version: int = Field(gt=0)
    score: UnitScore | None
    score_state: str = "scored"
    eligibility: Literal["passed", "unknown", "failed"] | None = None
    violated: bool = False
    content_quality: str | None = None


class Case(WireModel):
    id: str
    title: str
    url: str | None = None
    applied: bool = False
    results: list[RoutingResult]


class Snapshot(WireModel):
    schema_version: Literal[1]
    captured_at: datetime | None = None
    thresholds: MatchThresholds
    include_hard_matches: bool
    profiles: dict[str, int]
    weights: dict[str, UnitScore]
    cases: list[Case]

    @model_validator(mode="after")
    def unique_cases_and_active_weights(self):
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("duplicate case IDs")
        if self.weights.keys() - self.profiles.keys():
            raise ValueError("weights contain unapproved profiles")
        return self


class Labels(WireModel):
    schema_version: Literal[1]
    verdicts: dict[str, Verdict]


class Decision(WireModel):
    route: Literal[
        "chosen",
        "potential",
        "rejected",
        "pending",
        "screened_out",
        "content_unavailable",
        "failed",
    ]
    visible: bool
    profile: str | None = None
    score: UnitScore | None = None
    reason: str | None = None


class DecisionRun(WireModel):
    schema_version: Literal[1]
    name: str = Field(min_length=1, max_length=120)
    snapshot_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    thresholds: MatchThresholds
    decisions: dict[str, Decision]

    def validate_snapshot(self, snapshot):
        if self.snapshot_sha256 != _fingerprint(snapshot):
            raise ValueError("decisions were produced for a different snapshot")
        if self.decisions.keys() != {case.id for case in snapshot.cases}:
            raise ValueError("a complete run must contain a decision for every case")


def _fingerprint(snapshot):
    data = json.dumps(snapshot.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return sha256(data.encode()).hexdigest()


def _decision(case, snapshot, thresholds):
    route = route_results(case.results, thresholds, snapshot.profiles, snapshot.weights)
    best = best_result(
        case.results, snapshot.profiles, thresholds=thresholds, weights=snapshot.weights
    )
    visible = route == "potential" or (route == "chosen" and snapshot.include_hard_matches)
    return Decision(
        route=route,
        visible=visible,
        profile=best["profile_id"] if best else None,
        score=Decimal(str(best["score"])) if best else None,
    )


def decide(snapshot, name, *, policy=_decision, thresholds=None):
    """Run a local policy on every case and bind the results to the frozen inputs."""
    thresholds = thresholds or snapshot.thresholds
    decisions = {}
    for case in snapshot.cases:
        result = policy(case, snapshot, thresholds)
        if isinstance(result, WireModel):
            result = result.model_dump()
        decisions[case.id] = Decision.model_validate(result)
    return DecisionRun(
        schema_version=1,
        name=name,
        snapshot_sha256=_fingerprint(snapshot),
        thresholds=thresholds,
        decisions=decisions,
    )


def compare(snapshot, labels, *, baseline_run=None, candidate_run=None, **overrides):
    if not labels.verdicts:
        raise ValueError("the comparison requires at least one owner label")
    if labels.verdicts.keys() - {case.id for case in snapshot.cases}:
        raise ValueError("labels reference cases absent from the snapshot")
    if candidate_run is not None and overrides:
        raise ValueError("threshold overrides cannot change the decisions in a saved run")
    if baseline_run is None:
        baseline_run = decide(snapshot, "production")
    if candidate_run is None:
        candidate = MatchThresholds.model_validate(
            {
                **snapshot.thresholds.model_dump(),
                **{name: Decimal(value) for name, value in overrides.items()},
            }
        )
        candidate_run = decide(snapshot, "threshold experiment", thresholds=candidate)
    for run in (baseline_run, candidate_run):
        run.validate_snapshot(snapshot)
    report = {
        "baseline_name": baseline_run.name,
        "candidate_name": candidate_run.name,
        "baseline_thresholds": baseline_run.thresholds.model_dump(mode="json"),
        "candidate_thresholds": candidate_run.thresholds.model_dump(mode="json"),
        "labeled": len(labels.verdicts),
        "unlabeled": len(snapshot.cases) - len(labels.verdicts),
        "label_totals": dict.fromkeys(VERDICTS, 0),
        "baseline_visible": dict.fromkeys(VERDICTS, 0),
        "candidate_visible": dict.fromkeys(VERDICTS, 0),
        "baseline_unresolved": 0,
        "candidate_unresolved": 0,
        "lost_apply": [],
        "gained_review": [],
        "suppressed_skip": [],
        "other_changes": [],
        "same_visibility_changes": [],
    }
    for case in snapshot.cases:
        if case.id not in labels.verdicts:
            continue
        verdict = labels.verdicts[case.id]
        before = baseline_run.decisions[case.id]
        after = candidate_run.decisions[case.id]
        report["label_totals"][verdict] += 1
        report["baseline_visible"][verdict] += before.visible
        report["candidate_visible"][verdict] += after.visible
        report["baseline_unresolved"] += before.route in UNRESOLVED
        report["candidate_unresolved"] += after.route in UNRESOLVED
        if before == after:
            continue
        change = {
            "id": case.id,
            "title": case.title,
            "url": case.url,
            "verdict": verdict,
            "before": before.model_dump(mode="json"),
            "after": after.model_dump(mode="json"),
        }
        if before.visible == after.visible:
            report["same_visibility_changes"].append(change)
            continue
        category = {
            ("apply", False): "lost_apply",
            ("review", True): "gained_review",
            ("skip", False): "suppressed_skip",
        }.get((verdict, after.visible), "other_changes")
        report[category].append(change)
    return report


def capture(config_path, start, end, include_applied):
    config = load_live_config(config_path)
    if config.match_thresholds is None:
        raise ValueError("numeric match thresholds are required")
    if start >= end:
        raise ValueError("capture must end after it starts")
    settings = service_settings(config, "telegram_bot", os.environ)
    with connect_database(settings.database) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        weights = routing_weights(conn, config)
        cases = []
        rows = conn.execute(
            """SELECT e.payload, a.applied_at
            FROM evaluation_heads h JOIN evaluations e USING(vacancy_id,vacancy_version)
            LEFT JOIN manual_applications a ON a.vacancy_id=h.vacancy_id
              AND a.owner_id=%s AND a.applied
              AND a.applied_at >= (e.payload->>'evaluated_at')::timestamptz
            WHERE processing_current(e.payload) AND assistant_rules_current(e.payload,%s)
              AND ((
                COALESCE(e.payload->>'published_at',e.payload->>'discovered_at')::timestamptz
                  >= %s AND
                COALESCE(e.payload->>'published_at',e.payload->>'discovered_at')::timestamptz
                  < %s
              ) OR (%s AND a.applied_at IS NOT NULL))
            ORDER BY h.vacancy_id""",
            (config.owner_id, config.owner_id, start, end, include_applied),
        )
        for payload, applied_at in rows:
            role = payload.get("facts", {}).get("role")
            title = role.get("value") if isinstance(role, dict) else role
            cases.append(
                Case(
                    id=f"{payload['vacancy_id']}:{payload['vacancy_version']}",
                    title=title or "Untitled vacancy",
                    url=payload.get("application_url")
                    or next(iter(payload.get("publication_urls", [])), None),
                    applied=applied_at is not None,
                    results=[
                        RoutingResult(
                            profile_id=result["profile_id"],
                            profile_version=result["profile_version"],
                            score=Decimal(str(result["score"]))
                            if result.get("score") is not None
                            else None,
                            score_state=result.get("score_state") or "scored",
                            eligibility=result.get("eligibility"),
                            violated=bool(result.get("violated")),
                            content_quality=result.get("content_quality"),
                        )
                        for result in payload["profile_results"]
                    ],
                )
            )
    return Snapshot(
        schema_version=1,
        captured_at=datetime.now(UTC),
        thresholds=config.match_thresholds,
        include_hard_matches=config.digest_schedule.include_hard_matches,
        profiles=approved_profile_versions(config),
        weights=weights,
        cases=cases,
    )


def render(report):
    before_policy = ", ".join(
        f"{key}={value}" for key, value in report["baseline_thresholds"].items()
    )
    after_policy = ", ".join(
        f"{key}={value}" for key, value in report["candidate_thresholds"].items()
    )
    lines = [
        "# Digest routing evaluation",
        "",
        f"Baseline {report['baseline_name']} ({before_policy}). "
        f"Candidate {report['candidate_name']} ({after_policy}).",
        "",
        f"Cases with owner labels: {report['labeled']}. Without labels: {report['unlabeled']}.",
        f"Unresolved labeled cases: {report['baseline_unresolved']} → {report['candidate_unresolved']}.",
        "",
        "| Owner verdict | Total | Baseline shown | Candidate shown |",
        "|---|---:|---:|---:|",
    ]
    for verdict in VERDICTS:
        lines.append(
            f"| {verdict} | {report['label_totals'][verdict]} | "
            f"{report['baseline_visible'][verdict]} | {report['candidate_visible'][verdict]} |"
        )
    for key, title in (
        ("lost_apply", "Applications lost"),
        ("gained_review", "Review cases recovered"),
        ("suppressed_skip", "Unwanted vacancies removed"),
        ("other_changes", "Other visibility changes"),
        ("same_visibility_changes", "Changed decisions with unchanged visibility"),
    ):
        lines.extend(("", f"## {title}", ""))
        if not report[key]:
            lines.append("None.")
        for row in report[key]:
            before, after = row["before"], row["after"]
            lines.append(
                f"- {' '.join(row['title'].split())} ({row['id']}, {row['verdict']}) "
                f"{before['route']} → {after['route']}. "
                f"Profile {after['profile'] or before['profile']}, "
                f"score {before['score']} → {after['score']}."
            )
            if after["reason"]:
                lines.append(f"  Candidate reason: {after['reason']}")
            if row["url"]:
                lines.append(f"  {row['url']}")
    return "\n".join(lines)


def render_html(report):
    def policy(key):
        return escape(", ".join(f"{name}={value}" for name, value in report[key].items()))

    labels = {"apply": "Откликнулся бы", "review": "Нужно уточнить", "skip": "Пропустил бы"}
    parts = [
        '<!doctype html><html lang="ru"><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>Проверка правил подбора вакансий</title>",
        "<style>body{font:16px/1.5 system-ui,sans-serif;max-width:780px;margin:auto;"
        "padding:1.5rem;color:#172135;background:#f7f9fc}"
        "table{width:100%;border-collapse:collapse;background:white}th,td{text-align:left;"
        "padding:.55rem;border-bottom:1px solid #d5deeb}h2{font-size:1.2rem}"
        "li{margin-block:.5rem}a{color:#174a96}code{overflow-wrap:anywhere}</style><main>",
        "<h1>Проверка правил подбора вакансий</h1>",
        f"<p>Исходный алгоритм <strong>{escape(report['baseline_name'])}</strong> "
        f"<code>{policy('baseline_thresholds')}</code><br>"
        f"Новый алгоритм <strong>{escape(report['candidate_name'])}</strong> "
        f"<code>{policy('candidate_thresholds')}</code></p>",
        f"<p>Размечено {report['labeled']} вакансий. Ещё {report['unlabeled']} без разметки.</p>",
        f"<p>Из размеченных ждут решения или завершились ошибкой "
        f"{report['baseline_unresolved']} → {report['candidate_unresolved']}.</p>",
        "<table><thead><tr><th>Твоя оценка</th><th>Всего</th><th>Показано раньше</th>"
        "<th>Показано новым алгоритмом</th></tr></thead><tbody>",
    ]
    for verdict, label in labels.items():
        parts.append(
            f"<tr><th scope='row'>{label}</th><td>{report['label_totals'][verdict]}</td>"
            f"<td>{report['baseline_visible'][verdict]}</td>"
            f"<td>{report['candidate_visible'][verdict]}</td></tr>"
        )
    parts.append("</tbody></table>")
    route_names = {
        "chosen": "strong",
        "potential": "soft",
        "rejected": "скрыта",
        "pending": "ждёт оценки",
        "screened_out": "отсеяна до оценки",
        "content_unavailable": "нет описания",
        "failed": "ошибка оценки",
    }
    for key, title in (
        ("lost_apply", "Потерянные вакансии для отклика"),
        ("gained_review", "Вернувшиеся пограничные вакансии"),
        ("suppressed_skip", "Убранные неподходящие вакансии"),
        ("other_changes", "Другие изменения в показе"),
        ("same_visibility_changes", "Изменения решения без изменения показа"),
    ):
        parts.append(f"<h2>{title}</h2>")
        if not report[key]:
            parts.append("<p>Нет.</p>")
            continue
        parts.append("<ul>")
        for row in report[key]:
            before, after = row["before"], row["after"]
            name = escape(" ".join(row["title"].split()))
            if url := public_web_url(row["url"]):
                name = f'<a href="{escape(url, quote=True)}" rel="noreferrer">{name}</a>'
            profile = after["profile"] or before["profile"] or "—"
            reason = f" Причина <code>{escape(after['reason'])}</code>." if after["reason"] else ""
            parts.append(
                f"<li>{name}. {labels[row['verdict']]}. "
                f"{route_names[before['route']]} → {route_names[after['route']]}. "
                f"Профиль {escape(profile)}, балл {escape(before['score'] or '—')} → "
                f"{escape(after['score'] or '—')}.{reason}</li>"
            )
        parts.append("</ul>")
    parts.append("</main></html>")
    return "\n".join(parts)


def _load_policy(spec):
    module, separator, function = spec.partition(":")
    if not separator or not module or not function:
        raise ValueError("use --policy MODULE:FUNCTION for a trusted local policy")
    policy = getattr(import_module(module), function, None)
    if not callable(policy):
        raise ValueError("policy function is unavailable")
    return policy


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    save = commands.add_parser("capture", help="read the current assessments from the bot database")
    save.add_argument("--config", type=Path, default=Path("/app/config/live.json"))
    save.add_argument("--from", dest="start", type=datetime.fromisoformat, required=True)
    save.add_argument("--until", type=datetime.fromisoformat, required=True)
    save.add_argument("--include-applied", action="store_true")
    scoring = commands.add_parser("decide", help="run a local policy on a frozen snapshot")
    scoring.add_argument("snapshot", type=Path)
    scoring.add_argument("--name", required=True)
    scoring.add_argument("--policy", help="trusted local policy as MODULE:FUNCTION")
    run = commands.add_parser("compare", help="compare two policies offline")
    run.add_argument("snapshot", type=Path)
    run.add_argument("labels", type=Path)
    run.add_argument("--baseline-decisions", type=Path)
    run.add_argument("--candidate-decisions", type=Path)
    for threshold in ("soft", "hard", "partial"):
        run.add_argument(f"--{threshold}", default=argparse.SUPPRESS)
    output = run.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true")
    output.add_argument("--html", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            snapshot = capture(
                args.config,
                utc_timestamp(args.start),
                utc_timestamp(args.until),
                args.include_applied,
            )
            print(snapshot.model_dump_json(indent=2))
        elif args.command == "decide":
            snapshot = Snapshot.model_validate_json(args.snapshot.read_bytes())
            policy = _load_policy(args.policy) if args.policy else _decision
            print(decide(snapshot, args.name, policy=policy).model_dump_json(indent=2))
        else:
            snapshot = Snapshot.model_validate_json(args.snapshot.read_bytes())
            labels = Labels.model_validate_json(args.labels.read_bytes())
            overrides = {
                name: getattr(args, name)
                for name in ("soft", "hard", "partial")
                if hasattr(args, name)
            }
            runs = {
                name: DecisionRun.model_validate_json(path.read_bytes())
                for name, path in (
                    ("baseline_run", args.baseline_decisions),
                    ("candidate_run", args.candidate_decisions),
                )
                if path is not None
            }
            report = compare(snapshot, labels, **runs, **overrides)
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(render_html(report) if args.html else render(report))
    except (ValidationError, DecimalException):
        parser.exit(2, "Invalid snapshot, label or threshold fields. Check the versioned format.\n")
    except (ImportError, OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
