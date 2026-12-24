"""HTML owner report for ``compare_jev.py``.

Vacancy text and model output are untrusted: every value is HTML-escaped and only
absolute http(s) links are rendered. The page is self-contained (no scripts or
assets from the network) and is meant to be opened from ``my/reports/``.
"""

from collections import Counter
import html
import statistics
from urllib.parse import urlsplit

from job_watcher.domain.routing import result_route
from job_watcher.matcher import jev

OUTCOMES = ("matched", "mismatched", "unknown", "exempt", "unsupported")
CATEGORIES = ("strong", "potential", "rejected")

ROUTE_ORDER = {"chosen": 2, "potential": 1, "rejected": 0}
LABELS = {
    "chosen": "уведомить",
    "potential": "под вопросом",
    "rejected": "отклонить",
    "strong": "strong",
    "matched": "подходит",
    "mismatched": "не подходит",
    "unknown": "неизвестно",
    "exempt": "не требуется",
    "unsupported": "не поддерживается",
    "applied": "применено",
    "not applied": "не применено",
    "unsure": "не уверен",
}
FIELD_NAMES = {
    "role": "Роль",
    "skills": "Навыки",
    "employment_types": "Тип занятости",
    "compensation": "Зарплата",
    "working_languages": "Языки",
    "experience_years_min": "Опыт (лет)",
    "work_options": "Формат и локация",
}
GROUP_NAMES = {"current": "текущая версия", "older": "старая версия"}

CSS = """
:root{--bg:#f7f7f5;--panel:#fff;--text:#1d1d1b;--muted:#6b6b66;--line:#e3e2dd;
--accent:#2f5bd3;--good:#1f7a4d;--good-bg:#e6f4ec;--bad:#b3261e;--bad-bg:#fbe9e7;
--warn:#8a5a00;--warn-bg:#fdf3dc;--diag:#eef2fc;--chip:#f0efeb}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--panel:#1f1f1d;--text:#ecebe6;
--muted:#a3a29b;--line:#34332f;--accent:#8aa8ff;--good:#7fd1a5;--good-bg:#1d3328;
--bad:#ff9b92;--bad-bg:#3a201d;--warn:#f2c46b;--warn-bg:#382d17;--diag:#232a3d;--chip:#2a2a27}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:1180px;margin:0 auto;padding:28px 16px 64px}
h1{font-size:26px;margin:0 0 4px}h2{font-size:20px;margin:40px 0 6px}
h3{font-size:16px;margin:0 0 8px}
p.lead,.muted{color:var(--muted)}p.lead{margin:0 0 20px}
nav{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 24px}
nav a{padding:4px 10px;border:1px solid var(--line);border-radius:999px;
background:var(--panel);color:var(--text);text-decoration:none;font-size:13px}
a{color:var(--accent)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.tile{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px}
.tile b{display:block;font-size:26px;line-height:1.2}
.tile span{color:var(--muted);font-size:13px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:12px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px;
min-width:0}
.scroll{overflow-x:auto}table.wide{min-width:640px}
tr.diff td{background:var(--diag)}tr.diff td:first-child{box-shadow:inset 3px 0 var(--accent)}
table.m th{white-space:normal;font-size:12.5px;padding:6px 5px}
table.m td{padding:6px 5px}
@media (min-width:800px){.span2{grid-column:span 2}}
table{border-collapse:collapse;width:100%;font-size:13.5px}
th,td{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
th{color:var(--muted);font-weight:600;white-space:nowrap}
td.n{text-align:right;font-variant-numeric:tabular-nums}
td.diag{background:var(--diag);font-weight:600}
td.hot{background:var(--bad-bg);color:var(--bad);font-weight:600}
td.soft{background:var(--warn-bg)}
.agree{font-size:13px;color:var(--muted);margin:-4px 0 8px}
.chip{display:inline-block;padding:1px 8px;border-radius:999px;background:var(--chip);
font-size:12.5px;white-space:nowrap}
.chosen,.matched{background:var(--good-bg);color:var(--good)}
.rejected,.mismatched{background:var(--bad-bg);color:var(--bad)}
.potential,.unknown{background:var(--warn-bg);color:var(--warn)}
.vac{margin:0 0 12px}.vac .title{font-weight:600}
.vac .meta{font-size:12.5px;color:var(--muted)}
.vac .meta a{margin-right:10px}
.why{font-size:13px;color:var(--muted);margin-top:4px}
.why b{color:var(--text);font-weight:600}
.snippet{font-size:13px;color:var(--muted);margin-top:4px}
.filters{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0 12px}
.filters input,.filters select{font:inherit;padding:6px 10px;border:1px solid var(--line);
border-radius:8px;background:var(--panel);color:var(--text)}
.filters input{flex:1;min-width:200px}
.bar{display:flex;align-items:center;gap:8px;font-size:13.5px;margin:3px 0}
.bar i{display:block;height:12px;background:var(--accent);border-radius:3px;opacity:.75}
.bar span{width:130px;flex:none;color:var(--muted)}
details summary{cursor:pointer;color:var(--accent)}
"""

FILTER_JS = """
const q=document.getElementById('q'),f=document.getElementById('f');
function apply(){const t=q.value.toLowerCase(),m=f.value;
for(const r of document.querySelectorAll('#all tbody tr')){
const ok=(!t||r.dataset.s.includes(t))&&(m==='all'||r.dataset.tags.split(' ').includes(m));
r.hidden=!ok}}
q.addEventListener('input',apply);f.addEventListener('change',apply);
"""


def esc(value):
    return html.escape("" if value is None else str(value), quote=True)


def safe_url(url):
    if not isinstance(url, str):
        return None
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or any(c in url for c in " \n"):
        return None
    return url


def link(url, text):
    url = safe_url(url)
    if not url:
        return ""
    return f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{esc(text)}</a>'


def chip(value, text=None):
    return f'<span class="chip {esc(value)}">{esc(text or LABELS.get(value, value))}</span>'


def title_of(text, limit=110):
    for line in (text or "").splitlines():
        line = " ".join(line.split()).strip("*_#•-–— ")
        if len(line) >= 4:
            return line if len(line) <= limit else line[: limit - 1] + "…"
    return "(без текста)"


def snippet(text, limit=260):
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def spearman(pairs):
    if len(pairs) < 3:
        return None

    def ranks(values):
        order = sorted(range(len(values)), key=values.__getitem__)
        out = [0.0] * len(values)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
                j += 1
            for k in range(i, j + 1):
                out[order[k]] = (i + j) / 2
            i = j + 1
        return out

    a, b = ranks([x for x, _ in pairs]), ranks([y for _, y in pairs])
    try:
        return statistics.correlation(a, b)
    except statistics.StatisticsError:
        return None


def best_route(results, thresholds):
    routes = [result_route(r, thresholds) for r in results if r.get("score") is not None]
    return max(routes, key=ROUTE_ORDER.get, default="rejected")


def vacancy_head(row, extra=""):
    links = row.get("links") or {}
    main = safe_url(links.get("application_url")) or safe_url(row.get("content_url"))
    pubs, seen = [], set()
    for pub in links.get("publications", []):
        if safe_url(pub.get("url")) and pub.get("source") not in seen:
            seen.add(pub.get("source"))
            pubs.append(pub)
    if not main and pubs:
        main = pubs[0]["url"]
    title = esc(title_of(row["text"]))
    title_html = link(main, title_of(row["text"])) if main else title
    meta = [f"<code>{esc(row['vacancy_id'][:8])}</code>"]
    meta += [link(p["url"], "пост: " + p["source"]) for p in pubs[:3]]
    if safe_url(links.get("application_url")) and links["application_url"] != main:
        meta.append(link(links["application_url"], "вакансия"))
    meta.append(esc(GROUP_NAMES.get(row["group"], row["group"])))
    if "post_only" in row:
        meta.append(
            ("только пост" if row["post_only"] else "полный текст")
            + f", {len(row['text'] or '')} симв."
        )
    return (
        f'<div class="vac"><div class="title">{title_html}</div>'
        f'<div class="meta">{" · ".join(m for m in meta if m)}</div>{extra}</div>'
    )


def matrix_html(counter, labels, title, note=""):
    rows = [x for x in labels if any(counter[(x, y)] for y in labels)]
    cols = [y for y in labels if any(counter[(x, y)] for x in labels)]
    if not rows:
        return ""
    total = sum(counter.values())
    agree = sum(counter[(x, x)] for x in labels)
    head = "".join(f"<th>{esc(LABELS.get(c, c))}</th>" for c in cols)
    body = []
    for x in rows:
        cells = []
        for y in cols:
            n = counter[(x, y)]
            cls = "n"
            if x == y:
                cls += " diag"
            elif n and {x, y} in ({"matched", "mismatched"}, {"chosen", "rejected"}):
                cls += " hot"
            elif n:
                cls += " soft"
            cells.append(f'<td class="{cls}">{n or ""}</td>')
        body.append(f"<tr><th>{esc(LABELS.get(x, x))}</th>{''.join(cells)}</tr>")
    return (
        f'<div class="card{" span2" if len(cols) > 3 else ""}"><h3>{esc(title)}</h3>'
        f'<div class="agree">совпадение {agree}/{total} — <b>{agree / total:.0%}</b>'
        f"{esc(note)}</div>"
        f'<div class="scroll"><table class="m"><tr><th>Codex ↓ / Jev →</th>{head}</tr>'
        f"{''.join(body)}</table></div></div>"
    )


def tile(value, caption):
    return f'<div class="tile"><b>{esc(value)}</b><span>{esc(caption)}</span></div>'


def short(text, limit=90):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _rule_name(rule_id, rules):
    for rule in rules:
        if rule["rule_id"] == rule_id:
            return "правило «%s»" % short(rule["condition"], 60)
    return "правило " + rule_id


def _codex_item(item):
    kind, _, rest = item.partition(": ")
    if kind in ("required", "preferred"):
        field, _, detail = rest.partition(" ")
        detail = detail.split("; ", 1)[1] if "; " in detail else ""
        name = FIELD_NAMES.get(field, field)
        return name + (" (" + short(detail, 50) + ")" if detail else "")
    if item.startswith("Feedback condition unresolved: "):
        return "не решено " + "правило «%s»" % short(item.split(": ", 1)[1], 60)
    return short(rest if kind == "overall" else item)


def _codex_reason(result):
    violated, unknown = result.get("violated") or [], result.get("unknown") or []
    parts = []
    if violated:
        parts.append("<b>нарушено:</b> " + esc("; ".join(_codex_item(i) for i in violated[:3])))
    if unknown:
        parts.append("<b>неизвестно:</b> " + esc("; ".join(_codex_item(i) for i in unknown[:3])))
    return "<br>".join(parts)


def _jev_reason(mine, rules):
    violated = [
        _rule_name(v.split(":", 1)[1], rules)
        if v.startswith("feedback:")
        else FIELD_NAMES.get(v, v)
        for v in mine["violated"]
    ]
    unknown = [FIELD_NAMES.get(f, f) for f, o in mine["criteria"].items() if o == "unknown"]
    unknown += [
        _rule_name(rule_id, rules) for rule_id, state in mine["feedback"].items() if state is None
    ]
    parts = []
    if violated:
        parts.append("<b>нарушено:</b> " + esc("; ".join(violated)))
    if unknown:
        parts.append("<b>неизвестно:</b> " + esc("; ".join(unknown)))
    return "<br>".join(parts)


def _profile_rows(row, reply, names, thresholds, current_only):
    """Per-profile Codex vs Jev lines for one vacancy."""
    derived = reply.get("derived", {})
    lines = []
    for result in row["results"]:
        pid = result["profile_id"]
        mine = derived.get(pid)
        if not mine or (current_only and not result.get("comparable")):
            continue
        codex_route = result_route(result, thresholds)
        jev_route = result_route(mine, thresholds)
        differs = ' class="diff"' if codex_route != jev_route else ""
        lines.append(
            f"<tr{differs}>"
            f"<td>{esc(names.get(pid, pid))}</td>"
            f"<td>{chip(codex_route)} {esc(result.get('score'))}</td>"
            f"<td>{chip(jev_route)} {esc(mine['score'])}</td>"
            f'<td class="why">{_codex_reason(result)}</td>'
            f'<td class="why">{_jev_reason(mine, row["feedback_rules"])}</td>'
            "</tr>"
        )
    if not lines:
        return ""
    return (
        '<div class="scroll"><table class="wide"><tr><th>Профиль</th><th>Codex</th><th>Jev</th>'
        "<th>Почему Codex</th><th>Почему Jev</th></tr>" + "".join(lines) + "</table></div>"
    )


def report_html(run_id, sample, answers, stats, thresholds, profiles):
    names = {p.id: p.name for p in profiles}
    done = [r for r in answers if "error" not in r]
    errors = Counter(r["error"] for r in answers if "error" in r)
    tokens = sum(r["usage"]["input_tokens"] for r in done)
    latency = sorted(r["seconds"] for r in done)
    median = statistics.median(latency) if latency else 0
    groups = Counter(row["group"] for row in sample)
    routes, categories = stats["routes"], stats["categories"]
    route_total = sum(routes.values()) or 1
    route_agree = sum(routes[(x, x)] for x in ROUTE_ORDER)
    cat_total = sum(categories.values()) or 1
    cat_agree = sum(categories[(x, x)] for x in ("strong", "potential", "rejected"))
    pre = stats["prefilter"]
    pairs = stats["scores"]
    mae = sum(abs(x - y) for x, y in pairs) / len(pairs) if pairs else 0
    rho = spearman(pairs)
    rho_open = spearman(stats["open_scores"])

    out = [
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<title>Jev и Codex — {esc(run_id)}</title><style>{CSS}</style></head><body><main>",
        "<h1>Jev и Codex: сравнение оценки вакансий</h1>",
        f'<p class="lead">Прогон {esc(run_id)} · {len(sample)} вакансий '
        f"({groups['current']} оценены Codex с текущими версиями профилей, "
        f"{groups['older']} — со старыми) · модель "
        f"{esc(', '.join(sorted({r['model'] for r in done})))} · ошибок Jev: "
        f"{esc(sum(errors.values()))}. Codex — эталон для сравнения, а не истина.</p>",
        "<nav>"
        + "".join(
            f'<a href="#{a}">{t}</a>'
            for a, t in (
                ("review", "Проверить вручную"),
                ("criteria", "Критерии"),
                ("outcome", "Итог по профилю"),
                ("rules", "Правила владельца"),
                ("salary", "Зарплата"),
                ("all", "Все вакансии"),
            )
        )
        + "</nav>",
        '<div class="tiles">',
        tile(
            f"{route_agree / route_total:.0%}",
            f"решение об уведомлении совпало ({route_agree} из {route_total} пар)",
        ),
        tile(
            f"{cat_agree / cat_total:.0%}",
            f"категория совпала ({cat_agree} из {cat_total} пар)",
        ),
        tile(
            f"{pre['skipped']} из {pre['total']}",
            f"вакансий Jev отсеял бы до Codex (потеряно не отклонённых Codex: {pre['lost']})",
        ),
        tile(
            f"${jev.cost_usd(tokens):.3f}",
            f"за всю выборку · {tokens // max(1, len(done))} токенов на вакансию",
        ),
        tile(f"{median:.2f} с", "медиана ответа Jev на вакансию"),
        tile(
            f"{sum(not r.get('post_only') for r in sample)} / "
            f"{sum(bool(r.get('post_only')) for r in sample)}",
            "вакансий с полным текстом / только с текстом поста (как видел Codex)",
        ),
        tile(
            "n/a" if rho_open is None else f"{rho_open:.2f}",
            "ранговая корреляция оценки соответствия, где Codex не отклонил",
        ),
        "</div>",
    ]

    by_id = {row["vacancy_id"]: (row, reply) for row, reply in zip(sample, answers)}

    # Manual review.
    out += [
        '<h2 id="review">Проверить вручную</h2>',
        '<p class="muted">Здесь собраны вакансии, где Jev и Codex разошлись так, что это '
        "влияет на решение. Ссылка в заголовке ведёт на вакансию, «пост» — на "
        "публикацию в источнике.</p>",
    ]
    route_flips = [
        vid
        for vid, (row, reply) in by_id.items()
        if "derived" in reply
        and any(
            result.get("comparable")
            and result_route(result, thresholds)
            != result_route(reply["derived"][result["profile_id"]], thresholds)
            for result in row["results"]
            if result["profile_id"] in reply["derived"]
        )
    ]
    out.append(
        f'<div class="card"><h3>Разное решение об уведомлении · вакансий: {len(route_flips)}</h3>'
    )
    for vid in route_flips:
        row, reply = by_id[vid]
        out.append(vacancy_head(row, _profile_rows(row, reply, names, thresholds, True)))
    out.append("</div>")

    out.append(
        f'<div class="card" style="margin-top:12px"><h3>Jev считает, что это не вакансия · постов: '
        f"{len(stats['not_vacancies'])}</h3>"
    )
    for item in stats["not_vacancies"]:
        row, _ = by_id[item["vacancy_id"]]
        extra = (
            f'<div class="why">Codex: <b>{esc(", ".join(item["codex"]))}</b></div>'
            f'<div class="snippet">{esc(snippet(row["text"]))}</div>'
        )
        out.append(vacancy_head(row, extra))
    out.append("</div>")

    conflicts = {}
    for c in stats["conflicts"]:
        conflicts.setdefault(c["vacancy_id"], []).append(c)
    out.append(
        '<div class="card" style="margin-top:12px"><h3>Прямые противоречия по критериям '
        f"(«подходит» ↔ «не подходит») · вакансий: {len(conflicts)}</h3>"
    )
    for vid, items in conflicts.items():
        row, _ = by_id[vid]
        lines = "".join(
            "<tr>"
            f"<td>{esc(names.get(c['profile_id'], c['profile_id']))}</td>"
            f"<td>{esc(FIELD_NAMES.get(c['field'], c['field']))}</td>"
            f"<td>{chip(c['codex'])}</td><td>{chip(c['jev'])}</td>"
            f"<td>{esc(c['codex_evidence'])}</td></tr>"
            for c in items
        )
        table = (
            '<div class="scroll"><table class="wide"><tr><th>Профиль</th><th>Критерий</th>'
            "<th>Codex</th>"
            f"<th>Jev</th><th>Цитата Codex</th></tr>{lines}</table></div>"
        )
        out.append(vacancy_head(row, table))
    out.append("</div>")

    # Criteria.
    out += [
        '<h2 id="criteria">Критерии</h2>',
        '<p class="muted">Пары «вакансия × профиль». Строки — ответ Codex, столбцы — Jev. '
        "Синим — совпадения, красным — прямые противоречия, жёлтым — один из двоих не "
        "решил. Для вакансий, оценённых со старыми версиями профилей, сравниваются только "
        "критерии, которые с тех пор не менялись.</p>",
        '<div class="grid">',
    ]
    for field in FIELD_NAMES:
        if field in stats["fields"]:
            out.append(matrix_html(stats["fields"][field], OUTCOMES, FIELD_NAMES[field]))
    out.append("</div>")

    # Outcome.
    out += [
        '<h2 id="outcome">Итог по профилю</h2>',
        '<p class="muted">Только вакансии, оценённые Codex с текущими версиями профилей. '
        f"Пороги уведомления: soft {esc(thresholds.soft)}, hard {esc(thresholds.hard)}. "
        f"Ответ Jev «да» при вероятности ≥ {jev.YES}, «нет» при ≤ {jev.NO}, "
        f"выбор варианта при ≥ {jev.CHOICE_MIN}.</p>",
        '<div class="grid">',
        matrix_html(routes, tuple(ROUTE_ORDER)[::-1], "Решение об уведомлении"),
        matrix_html(categories, CATEGORIES, "Категория"),
        '<div class="card"><h3>Оценка соответствия</h3>'
        f"<p>Средняя разница: <b>{mae:.3f}</b> на {len(pairs)} парах.<br>"
        f"Ранговая корреляция: <b>{'n/a' if rho is None else f'{rho:.2f}'}</b> по всем парам, "
        f"<b>{'n/a' if rho_open is None else f'{rho_open:.2f}'}</b> там, где Codex не "
        f"отклонил ({len(stats['open_scores'])} пар).</p>"
        '<p class="muted">Оценка Jev — средняя ступень из пяти (от «не связано» до '
        "«отлично подходит») с весами вероятностей, делённая на 4. Вопрос оценивает "
        "только вакансию; готовность кандидата спрашивается отдельно.</p>"
        + "".join(
            f"<p>{esc(label)}: ранговая корреляция с Codex "
            f"<b>{'n/a' if spearman(pairs_) is None else f'{spearman(pairs_):.2f}'}</b></p>"
            for label, pairs_ in stats.get("score_variants", {}).items()
        )
        + "</div>",
        '<div class="card"><h3>Jev как фильтр перед Codex</h3>'
        f"<p>Из {pre['total']} вакансий Jev не уведомил бы ни по одному профилю "
        f"<b>{pre['skipped']}</b>. Codex среди них отклонил {pre['skipped'] - pre['lost']}, "
        f"а не отклонил <b>{pre['lost']}</b>.</p>"
        + "".join(vacancy_head(by_id[vid][0]) for vid in pre["lost_ids"])
        + "</div>",
        "</div>",
    ]

    # Owner rules.
    out += [
        '<h2 id="rules">Правила владельца</h2>',
        '<p class="muted">Правила из ваших отзывов, которые Codex видел для этих вакансий.</p>',
        '<div class="grid">',
    ]
    for rule, counter in sorted(stats["rules"].items()):
        mode, _, condition = rule.partition(": ")
        out.append(
            matrix_html(
                counter,
                ("applied", "not applied", "unsure"),
                ("Жёсткое: " if mode == "hard" else "Мягкое: ") + short(condition, 150),
            )
        )
    out.append("</div>")

    # Salary.
    sal = stats["salary"]
    peak = max((sal["estimate:" + b] for b in jev.SALARY_LEVELS), default=1) or 1
    bars = "".join(
        f'<div class="bar"><span>{esc(band.replace("under", "до").replace("over", "более"))}</span>'
        f'<i style="width:{sal["estimate:" + band] / peak * 60:.1f}%"></i>'
        f"{sal['estimate:' + band]}</div>"
        for band in jev.SALARY_LEVELS
        if sal["estimate:" + band]
    )
    stated = {k[7:]: v for k, v in sal.items() if k.startswith("stated:")}
    stated_names = {
        "absent": "не указана",
        "USD": "в USD",
        "EUR": "в евро",
        "RUB": "в рублях",
        "other": "в другой валюте",
        "uncertain": "Jev не уверен",
    }
    out += [
        '<h2 id="salary">Зарплата</h2>',
        '<div class="grid"><div class="card"><h3>Наиболее вероятная зарплата (оценка Jev, '
        f"USD в месяц до налогов)</h3>{bars}</div>",
        '<div class="card"><h3>Указана ли зарплата</h3><p>'
        + "<br>".join(f"{esc(stated_names.get(k, k))}: {v}" for k, v in sorted(stated.items()))
        + "</p>"
        + (
            f"<p>Где зарплата указана в USD, оценка Jev и его ответ «не меньше 3000 USD» "
            f"согласованы в <b>{sal['usd_estimate_within_one_band']} из "
            f"{sal['usd_stated_total']}</b> "
            "случаев.</p>"
            if sal["usd_stated_total"]
            else ""
        )
        + "</div></div>",
    ]

    # All vacancies.
    out += [
        '<h2 id="all">Все вакансии выборки</h2>',
        '<div class="filters"><input id="q" placeholder="Поиск по названию или источнику">'
        '<select id="f"><option value="all">Все</option>'
        '<option value="route">Разное решение об уведомлении</option>'
        '<option value="conflict">Противоречие по критерию</option>'
        '<option value="notvac">Не вакансия по Jev</option>'
        '<option value="current">Текущая версия профилей</option>'
        '<option value="older">Старая версия профилей</option>'
        '<option value="post">Только текст поста</option></select></div>',
        '<div class="card scroll"><table id="all"><thead><tr><th>Вакансия</th>'
        "<th>Codex: лучшее</th><th>Jev: лучшее</th><th>Зарплата (Jev)</th></tr></thead><tbody>",
    ]
    not_vac = {v["vacancy_id"] for v in stats["not_vacancies"]}
    for row, reply in zip(sample, answers):
        vid = row["vacancy_id"]
        if "derived" not in reply:
            out.append(
                f"<tr data-s='' data-tags='{esc(row['group'])}'><td>{vacancy_head(row)}</td>"
                f"<td colspan=3>ошибка Jev: {esc(reply.get('error'))}</td></tr>"
            )
            continue
        codex_best = best_route(row["results"], thresholds)
        codex_score = max((float(r["score"]) for r in row["results"] if r.get("score")), default=0)
        jev_results = list(reply["derived"].values())
        jev_best = best_route(jev_results, thresholds)
        jev_score = max((float(r["score"]) for r in jev_results), default=0)
        tags = [row["group"]]
        tags += ["post"] * bool(row.get("post_only"))
        tags += ["route"] * (vid in route_flips)
        tags += ["conflict"] * (vid in conflicts)
        tags += ["notvac"] * (vid in not_vac)
        search = " ".join(
            [title_of(row["text"]).lower()]
            + [p["source"] for p in (row.get("links") or {}).get("publications", [])]
        )
        out.append(
            f"<tr data-s='{esc(search)}' data-tags='{esc(' '.join(tags))}'>"
            f"<td>{vacancy_head(row)}</td>"
            f"<td>{chip(codex_best)} {codex_score:.2f}</td>"
            f"<td>{chip(jev_best)} {jev_score:.2f}</td>"
            f"<td>{esc(jev.salary_estimate(reply['answers'])['band'])}</td></tr>"
        )
    out += [
        "</tbody></table></div>",
        f"<script>{FILTER_JS}</script></main></body></html>",
    ]
    return "\n".join(out)
