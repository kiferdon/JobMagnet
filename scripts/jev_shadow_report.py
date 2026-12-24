#!/usr/bin/env python3
"""Owner report: what the Jev shadow pre-filter would have dropped that Codex kept.

Reads the matcher schema read-only through ``psql`` in the live Postgres container
and compares each Jev shadow decision with the Codex outcome for the same vacancy
text. Writes only ``my/reports/jev-shadow-<date>.html``. Spends nothing.

    PYTHONPATH=src .venv/bin/python scripts/jev_shadow_report.py --days 14
"""

import argparse
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
import html
import json
from pathlib import Path
import subprocess
import sys
import uuid

from job_watcher.config_delivery import MatchThresholds
from job_watcher.contracts.live import LiveProfile
from job_watcher.domain.routing import result_route
from job_watcher.matcher import jev

ROOT = Path(__file__).resolve().parents[1]
CONTAINER = "jobmagnique-live-postgres-1"
ORDER = {"rejected": 0, "potential": 1, "chosen": 2}
LABELS = {"rejected": "отклонить", "potential": "под вопросом", "chosen": "уведомить"}
REASONS = {
    "score": "оценка выше порога",
    "location_unsure": "прошла только из-за мягкого правила локации",
    "multiple_positions": "несколько вакансий в тексте",
    "unscored": "нет оценки",
    "not_vacancy": "не вакансия",
    "criteria": "не прошла критерии",
    "low_score": "оценка ниже порога",
}
ROWS = """
SELECT json_build_object(
  'job_id', s.job_id, 'vacancy_id', s.vacancy_id, 'completed_at', s.completed_at,
  'send', s.send, 'reason', s.reason, 'send_lenient', s.send_lenient,
  'reason_lenient', s.reason_lenient, 'best_score', s.best_score,
  'input_tokens', s.input_tokens, 'jev', s.results,
  'unity', s.answers->'extra.unity_csharp_only'->'noul',
  'text', j.text_body,
  'codex', (SELECT json_build_object('state', c.state, 'results', r.results)
    FROM matcher.codex_jobs c LEFT JOIN matcher.codex_job_results r USING (job_id)
    WHERE c.vacancy_id = s.vacancy_id AND c.state IN ('succeeded', 'screened_out')
      AND encode(sha256(convert_to(c.text_body, 'UTF8')), 'hex') = s.text_sha256
      -- In filter mode a Jev drop is screened out without Codex: not a Codex outcome.
      AND NOT EXISTS(SELECT 1 FROM matcher.jev_shadow x WHERE x.job_id = c.job_id
        AND c.state = 'screened_out' AND x.state = 'succeeded' AND NOT x.send)
    ORDER BY c.created_at DESC LIMIT 1))::text
FROM matcher.jev_shadow s JOIN matcher.codex_jobs j USING (job_id)
WHERE s.state = 'succeeded' AND s.completed_at >= now() - make_interval(days => {days})
ORDER BY s.completed_at;
"""
STATES = """
SELECT json_build_object('state', state, 'error', last_error_code, 'n', count(*))::text
FROM matcher.jev_shadow WHERE created_at >= now() - make_interval(days => {days})
GROUP BY state, last_error_code;
"""
LINKS = """
SELECT json_build_object(
  'vacancy_id', v.vacancy_id,
  'application_url', (SELECT vv.application_url FROM matcher.vacancy_versions vv
    WHERE vv.vacancy_id = v.vacancy_id ORDER BY vv.vacancy_version DESC LIMIT 1),
  'publications', (SELECT COALESCE(json_agg(DISTINCT jsonb_build_object(
      'source', o.source_id, 'url', o.payload->>'publication_url')), '[]'::json)
    FROM matcher.observation_heads h JOIN matcher.observations o
      USING (source_id, external_id, source_revision)
    WHERE o.vacancy_id = v.vacancy_id))::text
FROM matcher.vacancies v WHERE v.vacancy_id = ANY(ARRAY[{ids}]::uuid[]);
"""


def psql(query):
    run = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            CONTAINER,
            "sh",
            "-c",
            'psql -U "$POSTGRES_USER" -d job_watcher -At -v ON_ERROR_STOP=1',
        ],
        input=query,
        text=True,
        capture_output=True,
        timeout=300,
    )
    if run.returncode:
        raise SystemExit("matcher export failed (psql exit %d)" % run.returncode)
    return [json.loads(line) for line in run.stdout.splitlines() if line.strip()]


def live():
    config = json.loads((ROOT / "private/live/matcher.json").read_text())
    profiles = [LiveProfile.model_validate_json(json.dumps(p)) for p in config["profiles"]]
    thresholds = MatchThresholds.model_validate_json(json.dumps(config["match_thresholds"]))
    return profiles, thresholds


def codex_view(row, thresholds):
    """(route, best result) of the Codex outcome, or (None, None) while pending."""
    codex = row.get("codex")
    if not codex:
        return None, None
    if codex["state"] == "screened_out" or not isinstance(codex.get("results"), list):
        return "rejected", None
    scored = [r for r in codex["results"] if r.get("score") is not None]
    if not scored:
        return "rejected", None
    best = max(scored, key=lambda r: (ORDER[result_route(r, thresholds)], Decimal(r["score"])))
    return result_route(best, thresholds), best


def title(text):
    for line in (text or "").splitlines():
        line = " ".join(line.split()).strip("*_#•-–— ")
        if len(line) >= 4:
            return line[:110]
    return "(без текста)"


def summarize(rows, mode):
    key = "send" if mode == "strict" else "send_lenient"
    judged = [r for r in rows if r["codex_route"] is not None]
    relevant = [r for r in judged if r["codex_route"] != "rejected"]
    return dict(
        judged=len(judged),
        sent=sum(r[key] for r in judged),
        relevant=len(relevant),
        kept=sum(r[key] for r in relevant),
        lost=[r for r in relevant if not r[key]],
        lost_chosen=sum(not r[key] for r in relevant if r["codex_route"] == "chosen"),
    )


def pct(part, whole):
    return f"{100 * part / whole:.0f}%" if whole else "—"


CSS = """
:root{--bg:#fbfaf7;--fg:#1d1d1b;--muted:#6b6a66;--line:#e3e1da;--panel:#fff;--bad:#b3261e;
--good:#1f7a4d;--warn:#8a5a00;--chip:#efede7;--link:#2952cc}
@media(prefers-color-scheme:dark){:root{--bg:#171716;--fg:#ecebe6;--muted:#a19f98;--line:#33322f;
--panel:#1f1f1d;--bad:#ff8a80;--good:#7fd1a6;--warn:#f0c062;--chip:#2a2a27;--link:#8aa8ff}}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:24px 16px 60px}
h1{font-size:24px;margin:0 0 6px}h2{font-size:18px;margin:30px 0 10px}
.m{color:var(--muted);font-size:13px}a{color:var(--link)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:10px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.card b{display:block;font-size:22px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}
td,th{border-bottom:1px solid var(--line);padding:7px 6px;text-align:left;vertical-align:top}
th{color:var(--muted);font-weight:500}
.chip{display:inline-block;background:var(--chip);border-radius:6px;padding:0 6px;font-size:12.5px}
.bad{color:var(--bad);font-weight:600}.good{color:var(--good)}.warn{color:var(--warn)}
"""


def links_cell(links):
    out = []
    if links.get("application_url"):
        out.append(f"<a href='{html.escape(links['application_url'])}'>вакансия</a>")
    for pub in links.get("publications") or []:
        if pub.get("url"):
            out.append(
                f"<a href='{html.escape(pub['url'])}'>пост {html.escape(pub['source'] or '')}</a>"
            )
    return " · ".join(out) or "<span class='m'>нет ссылки</span>"


def render(rows, states, days, names):
    esc = html.escape
    strict, lenient = summarize(rows, "strict"), summarize(rows, "lenient")
    tokens = sum(r["input_tokens"] or 0 for r in rows)
    pending = sum(r["codex_route"] is None for r in rows)
    failed = sum(s["n"] for s in states if s["state"] == "failed")
    errors = Counter()
    for s in states:
        if s["error"]:
            errors[s["error"]] += s["n"]
    out = [
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<title>Jev теневой режим</title><style>{CSS}</style></head><body><main>",
        "<h1>Jev в теневом режиме</h1>",
        f"<p class='m'>За последние {days} дн. · построено "
        f"{datetime.now(UTC):%Y-%m-%d %H:%M} UTC. Jev ничего не решает: все вакансии по-прежнему "
        "идут в Codex. Здесь — что Jev отсеял бы, если бы стоял фильтром перед Codex. Сравнение "
        "по тому же тексту вакансии, что оценил Codex.</p>",
        "<div class='cards'>",
        f"<div class='card'><b>{len(rows)}</b>оценено Jev "
        f"<span class='m'>(без оценки Codex — ждут или отсеяны Jev: {pending}; ошибок Jev: {failed})</span></div>",
        f"<div class='card'><b>{strict['relevant']}</b>Codex не отклонил "
        f"<span class='m'>из {strict['judged']}</span></div>",
        f"<div class='card'><b>${jev.cost_usd(tokens)}</b>расход Jev "
        f"<span class='m'>{tokens:,} входных токенов</span></div>",
        "</div><h2>Два варианта фильтра</h2><div class='scroll'><table>",
        "<tr><th>Вариант</th><th>Ушло бы в Codex</th><th>Codex-подходящих сохранено</th>"
        "<th>Потеряно</th><th>Из них «уведомить»</th></tr>",
    ]
    for name, s in (
        ("Строгий (как в замерах 29.11)", strict),
        ("Мягкий: локация сама не отсеивает", lenient),
    ):
        cls = "bad" if s["lost"] else "good"
        out.append(
            f"<tr><td>{name}</td><td>{s['sent']} из {s['judged']} ({pct(s['sent'], s['judged'])})"
            f"</td><td>{s['kept']} из {s['relevant']} ({pct(s['kept'], s['relevant'])})</td>"
            f"<td class='{cls}'>{len(s['lost'])}</td>"
            f"<td class='{'bad' if s['lost_chosen'] else 'good'}'>{s['lost_chosen']}</td></tr>"
        )
    out.append("</table></div>")
    lost = sorted(
        {r["job_id"]: r for r in strict["lost"] + lenient["lost"]}.values(),
        key=lambda r: (-ORDER[r["codex_route"]], r["completed_at"]),
    )
    out.append(
        f"<h2>Отсеял бы Jev, хотя Codex пропустил ({len(lost)})</h2>"
        "<p class='m'>Посмотрите, нужны ли вам эти вакансии. Если нужны — фильтр в таком виде "
        "включать нельзя.</p><div class='scroll'><table><tr><th>Вакансия</th><th>Codex</th>"
        "<th>Jev строгий</th><th>Jev мягкий</th><th>Оценка Jev</th></tr>"
    )
    for r in lost:
        best = r["codex_best"] or {}
        unity = r.get("unity")
        flags = []
        if isinstance(unity, (int, float)) and unity >= jev.YES:
            flags.append("<span class='chip'>Unity/C#</span>")
        if len(r["text"] or "") < 600:
            flags.append(f"<span class='chip'>короткий текст {len(r['text'] or '')}</span>")
        out.append(
            f"<tr><td>{esc(title(r['text']))} {' '.join(flags)}<div class='m'>"
            f"{links_cell(r['links'])} · {esc(r['vacancy_id'][:8])}</div></td>"
            f"<td>{LABELS[r['codex_route']]} {esc(str(best.get('score', '')))}<div class='m'>"
            f"{esc(names.get(best.get('profile_id'), best.get('profile_id') or ''))}</div></td>"
            f"<td class='{'good' if r['send'] else 'bad'}'>"
            f"{'пропустил' if r['send'] else 'отсеял'}<div class='m'>"
            f"{esc(REASONS.get(r['reason'], r['reason']))}</div></td>"
            f"<td class='{'good' if r['send_lenient'] else 'bad'}'>"
            f"{'пропустил' if r['send_lenient'] else 'отсеял'}<div class='m'>"
            f"{esc(REASONS.get(r['reason_lenient'], r['reason_lenient']))}</div></td>"
            f"<td>{esc(str(r['best_score'] if r['best_score'] is not None else '—'))}</td></tr>"
        )
    if not lost:
        out.append("<tr><td colspan='5' class='good'>Нет таких вакансий.</td></tr>")
    out.append("</table></div><h2>Почему Jev отсеивал бы или пропускал</h2>")
    out.append(
        "<div class='scroll'><table><tr><th>Причина</th><th>Строгий</th><th>Мягкий</th></tr>"
    )
    both = Counter(r["reason"] for r in rows), Counter(r["reason_lenient"] for r in rows)
    for reason in REASONS:
        if both[0][reason] or both[1][reason]:
            out.append(
                f"<tr><td>{esc(REASONS[reason])}</td><td>{both[0][reason]}</td>"
                f"<td>{both[1][reason]}</td></tr>"
            )
    out.append("</table></div>")
    if errors:
        out.append("<h2>Ошибки Jev</h2><p class='m'>")
        out.append(", ".join(f"{esc(code)}: {n}" for code, n in errors.most_common()))
        out.append("</p>")
    out.append("</main></body></html>")
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=14)
    args = parser.parse_args()
    if not 1 <= args.days <= 90:
        raise SystemExit("--days must be 1-90")
    profiles, thresholds = live()
    names = {p.id: p.name for p in profiles}
    rows = psql(ROWS.format(days=args.days))
    states = psql(STATES.format(days=args.days))
    for row in rows:
        row["codex_route"], row["codex_best"] = codex_view(row, thresholds)
    ids = sorted({r["vacancy_id"] for r in rows})
    links = {}
    if ids:
        listed = ",".join("'%s'" % uuid.UUID(v) for v in ids)
        links = {item["vacancy_id"]: item for item in psql(LINKS.format(ids=listed))}
    for row in rows:
        row["links"] = links.get(row["vacancy_id"], {})
    report = ROOT / "my/reports" / f"jev-shadow-{datetime.now(UTC):%Y%m%d}.html"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(render(rows, states, args.days, names))
    strict, lenient = summarize(rows, "strict"), summarize(rows, "lenient")
    print(
        json.dumps(
            dict(
                report=str(report),
                shadowed=len(rows),
                codex_relevant=strict["relevant"],
                strict=dict(sent=strict["sent"], lost=len(strict["lost"])),
                lenient=dict(sent=lenient["sent"], lost=len(lenient["lost"])),
            )
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
