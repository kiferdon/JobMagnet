"""Conservative readable-region helpers; no transport or identity aliases."""

import re
import unicodedata
from urllib.parse import parse_qsl, urlsplit

from job_watcher.domain.job_links import candidate_job_link

# Independent content groups, deliberately unrelated to the matcher's role list.
_GROUPS = (
    r"\b(?:responsibilities|duties|you will|your role|what you.ll do)\b|обязанност|задачи|предстоит",
    r"\b(?:requirements|skills|experience|qualifications|you bring|you have)\b|требован|навык|опыт",
    r"\b(?:conditions|salary|benefits|full.time|part.time|remote (?:work|within|from)|we offer)\b|услови|зарплат|удалён|удален|занятост",
)
_NEGATIVE = re.compile(
    r"\b(?:news|article|event|webinar|conference|contact us|about us|our company|job openings|open positions)\b"
    r"|новости|вебинар|конференци",
    re.I,
)
_INCOMPLETE = re.compile(
    r"read more.{0,45}(?:full|description)|sign in to (?:continue|read|view)|"
    r"(?:description|post|text) (?:is )?truncated|продолжение (?:по ссылке|недоступно)",
    re.I,
)
_EXCLUDED = re.compile(
    r"(?:^|[\s_-])(?:comments?|recommendations?|recommended|related|cookie|author|profile|"
    r"entity-lockup|social-actions|modal|banner)(?:$|[\s_-])",
    re.I,
)


def detection_text(value: str) -> str:
    """Compatibility/decorative view for classification, never stored evidence."""
    value = unicodedata.normalize("NFKC", value).translate(
        str.maketrans(
            {
                "’": "'",
                "‘": "'",
                "ʼ": "'",
            }
        )
    )
    # Bound prefix removal: never strip arbitrary text or internal punctuation.
    return "\n".join(re.sub(r"^[^\w\s]{1,8}\s*", "", line.strip()) for line in value.splitlines())


_SECTION_LABELS = re.compile(
    r"(?:your )?(?:responsibilities|duties|tasks|role|requirements|skills|qualifications|"
    r"conditions|salary|benefits)|what you(?:'ll| will) (?:do|be doing)|"
    r"what you (?:have|bring)|(?:would be )?nice (?:to have|if you (?:also )?have)|"
    r"where you(?:'ll| will) be|what we(?:'re| are) looking for|"
    r"what (?:we|they) offer|what you bring|location|work location|"
    r"about (?:the (?:role|job|position|company|team|studio)|you)|"
    r"(?:(?:job|role|position|vacancy) )?(?:description|overview)|"
    r"обязанности|задачи|требования|навыки|условия|зарплата|место работы|локация|"
    r"описание(?: (?:вакансии|позиции|роли))?|о компании|"
    r"чем предстоит заниматься|что мы ожидаем|мы предлагаем|что мы предлагаем",
    re.I,
)


def excluded(node):
    return (
        node.tag
        in {"script", "style", "nav", "noscript", "header", "footer", "aside", "form", "dialog"}
        or "hidden" in node.attrs
        or node.attrs.get("aria-hidden", "").lower() == "true"
        or bool(
            re.search(
                r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", node.attrs.get("style", ""), re.I
            )
        )
        or bool(
            _EXCLUDED.search(
                node.attrs.get("class", "").replace("main-feed-activity-card-with-comments", "")
                + " "
                + node.attrs.get("id", "")
            )
        )
        or "w-condition-invisible" in node.attrs.get("class", "").split()
    )


def visible_nodes(node):
    if excluded(node):
        return
    yield node
    for child in node.children:
        if not isinstance(child, str):
            yield from visible_nodes(child)


def readable_text(node):
    if excluded(node):
        return ""
    pieces = []
    seen_regions = set()
    for child in node.children:
        value = child if isinstance(child, str) else readable_text(child)
        if not isinstance(child, str) and is_region(child):
            fingerprint = clean(value)
            if fingerprint in seen_regions:
                continue
            seen_regions.add(fingerprint)
        pieces.append(value)
    text = "".join(pieces)
    if node.tag in {
        "p",
        "div",
        "li",
        "br",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "section",
        "article",
        "ul",
        "ol",
        "main",
    }:
        return "\n" + text + "\n"
    return text


def clean(text):
    return "\n".join(line for raw in text.splitlines() if (line := " ".join(raw.split())))


# Evidence must describe this job: section labels or clauses addressed to the
# applicant/employer. Incidental editorial mentions are not evidence groups.
_JOB_CLAUSES = (
    r"(?:your\s+)?(?:responsibilities|duties|tasks)(?:\b|:)|you (?:will|would)|your role|what you.ll do|обязанност|задачи|вам предстоит|предстоит",
    r"(?:your\s+)?(?:requirements|skills|qualifications)(?:\b|:)|(?:you (?:have|bring)|experience (?:with|in|of))\b|what we(?:.re| are) looking for|требован|навыки|опыт (?:работы|с|в)",
    r"(?:employment )?(?:conditions|salary|benefits)(?:\b|:)|(?:we offer|full.time|part.time|remote (?:work|within|from))\b|условия|зарплата|удал[её]нная работа|полная занятость",
)
_HIRING_SUBJECT = re.compile(
    r"\b(?:(?:we(?:.re| are)?|our team is) (?:hiring|seeking|looking for)|"
    r"(?:hiring|seeking|wanted)\s*:?\s+|join (?:us|our team) as |(?:job opening|vacancy|position)\s*:)"
    r"|(?:вакансия|должность)\s*:|ищем\s+|приглашаем\s+",
    re.I,
)


def job_groups(text):
    clauses = re.split(r"[.!?;]\s+|\n+", detection_text(text))
    return tuple(
        any(re.match(r"^\s*(?:[-•*]\s*)?(?:" + pattern + r")", clause, re.I) for clause in clauses)
        for pattern in _JOB_CLAUSES
    )


def group_heading(text):
    value = detection_text(text).rstrip(":").strip()
    return bool(_SECTION_LABELS.fullmatch(value))


def unavailable_continuation(text):
    text = detection_text(text)
    if _INCOMPLETE.search(text):
        return True
    extent = re.compile(
        r"\b(?:full|complete|entire|remaining|rest of (?:the |this )?|remainder of (?:the |this )?)\s*"
        r"(?:(?:job|position|vacancy|post)\s+)?(?:description|details|text|post|vacancy)\b"
        r"|(?:полное|полный|оставшееся|остальное)\s+(?:описание|текст|детали)",
        re.I,
    )
    gate = re.compile(
        r"\b(?:sign[ -]?in|log[ -]?in|login|register|registration|subscribe|subscription|members? only)\b|после входа|авторизац|регистрац",
        re.I,
    )
    preview = re.compile(
        r"\b(?:(?:only|just|partial|brief|short)\s+(?:an?\s+)?(?:preview|excerpt|summary)|(?:preview|excerpt)\s+of\s+(?:this|the)\s+(?:job|vacancy|description|post))\b|неполное описание|только (?:часть|фрагмент)",
        re.I,
    )
    if preview.search(text):
        return True
    for sentence in re.split(r"[.!?]\s+|\n+", text):
        if extent.search(sentence) and (
            gate.search(sentence)
            or re.search(
                r"\b(?:read|see|view|access|open)\b.{0,120}\b(?:on|at|via|after|behind)\b",
                sentence,
                re.I,
            )
        ):
            return True
    return False


def independently_described_roles(nodes, text):
    text = detection_text(text)
    # Repeated explicit role labels remain meaningful even in a single plain
    # text post with no HTML headings or paragraph boundaries.
    labels = re.findall(
        r"(?:^|[\n.!?]\s*)(?:position|role|job opening|vacancy|вакансия|должность)\s*:\s*([^\n.!?]+)",
        text,
        re.I,
    )
    if len(set(label.casefold() for label in labels)) > 1:
        return True
    blocks = [
        (n.tag, detection_text(clean(readable_text(n))))
        for n in nodes
        if n.tag in {"h1", "h2", "h3", "h4", "h5", "h6", "p"}
    ]
    roles = set()
    for index, (tag, value) in enumerate(blocks):
        if tag.startswith("h") and not group_heading(value):
            end = next(
                (
                    stop
                    for stop in range(index + 1, len(blocks))
                    if blocks[stop][0].startswith("h")
                    and blocks[stop][0] <= tag
                    and not group_heading(blocks[stop][1])
                ),
                len(blocks),
            )
            if sum(job_groups("\n".join(block[1] for block in blocks[index + 1 : end]))) >= 2:
                roles.add(value.casefold())
        elif tag == "p" and sum(job_groups(value)) >= 2:
            lead = re.split(r"[.!?]\s+|\n+", value)[0]
            if 1 <= len(lead.split()) <= 16 and not group_heading(lead):
                roles.add(lead.casefold())
    # Public posts often deliver all paragraphs as one attributed-text node
    # separated by line breaks. A short independent subject followed by its
    # own duty/skill/condition evidence is still a separate role section.
    lines = text.splitlines()
    subjects = [
        index
        for index, line in enumerate(lines)
        if 1 <= len(line.split()) <= 12
        and not re.search(r"[.!?;:]$", line)
        and not group_heading(line)
        and not _HIRING_SUBJECT.search(line)
    ]
    plain_roles = set()
    for offset, start in enumerate(subjects):
        end = subjects[offset + 1] if offset + 1 < len(subjects) else len(lines)
        if sum(job_groups("\n".join(lines[start + 1 : end]))) >= 2:
            plain_roles.add(lines[start].casefold())
    return len(roles) > 1 or len(plain_roles) > 1


def validated_description(node, *, post=False, detail_title=None):
    text = clean(readable_text(node))
    nodes = list(visible_nodes(node))
    titles = list(
        dict.fromkeys(
            clean(readable_text(n))
            for n in nodes
            if n.tag == "h1" and not group_heading(clean(readable_text(n)))
        )
    )
    if len(titles) > 1:
        return None
    title = titles[0] if titles else detail_title
    if post and title is None:
        lines = text.splitlines()
        subjects = [line for line in lines if _HIRING_SUBJECT.search(line)]
        if len(subjects) == 1:
            title = subjects[0]
    if not title or _NEGATIVE.search(detection_text(title)) or unavailable_continuation(text):
        return None
    if len(text) < 220 or len(text.split()) < 32:
        return None
    if sum(job_groups(text)) < 2 or independently_described_roles(nodes, text):
        return None
    # Section names alone also occur in essays. A bare role title needs actual
    # applicant/employer commitments in independent groups, not topic labels.
    commitments = (
        r"(?:you (?:will|would)|your (?:responsibilities|duties|role))\b|вам предстоит|ваши обязанности",
        r"(?:you (?:have|bring)|(?:applicants|candidates) (?:must|should)|must have)\b|(?:experience|skills|qualifications)\b.{0,160}\brequired\b|(?:опыт|навыки).{0,100}обязател",
        r"(?:we (?:offer|provide)|(?:full.time|part.time) employment)\b|мы предлагаем|предлагаем вам",
    )
    clauses = re.split(r"[.!?;]\s+|\n+", detection_text(text))
    directed_groups = sum(
        any(re.match(r"^\s*(?:[-•*]\s*)?(?:" + pattern + r")", clause, re.I) for clause in clauses)
        for pattern in commitments
    )
    if not (detail_title or _HIRING_SUBJECT.search(detection_text(text)) or directed_groups >= 2):
        return None
    return title, text


def is_region(node):
    return (
        node.tag in {"main", "article"}
        or node.attrs.get("role") == "main"
        or node.attrs.get("itemprop") == "description"
        or "job-description" in node.attrs.get("class", "").split()
    )


def generic_regions(root):
    return [node for node in visible_nodes(root) if is_region(node)]


def negative_path(url):
    return bool(
        re.search(
            r"/(?:news|articles?|events?|blog|about|contact|profiles?)(?:/|$)",
            urlsplit(url).path,
            re.I,
        )
    )


def post_identifier(url):
    parts = urlsplit(url)
    if (parts.hostname or "").removeprefix("www.") != "linkedin.com":
        return None
    path = parts.path.rstrip("/")
    match = re.fullmatch(r"/feed/update/urn:li:(activity|share):([1-9]\d*)", path)
    if match:
        return match.group(1), match.group(2)
    match = re.fullmatch(r"/posts/[^/]+?-(activity|share)-([1-9]\d*)(?:-[^/]*)?", path)
    if match:
        return match.group(1), match.group(2)
    # Older public URLs omit an explicit URN type. They may expose links, but
    # cannot substantiate a complete direct post without matching card identity.
    if re.fullmatch(r"/posts/[^/]+", path):
        return "legacy", None
    return None


def post_cards(root):
    nodes = list(visible_nodes(root))
    cards = [n for n in nodes if n.attrs.get("data-activity-urn")]
    return cards or [n for n in nodes if n.tag == "article"]


def post_links(url, node, public_link, same_page, is_job_link):
    result = []
    for anchor in visible_nodes(node):
        if anchor.tag != "a":
            continue
        href = anchor.attrs.get("href", "")
        if not re.match(r"https?://|/[^/]", href, re.I):
            continue
        link = public_link(url, href)
        if not link:
            continue
        parts = urlsplit(link)
        host = (parts.hostname or "").casefold().rstrip(".")
        if (
            host == "linkedin.com" or host.endswith(".linkedin.com")
        ) and parts.path == "/redir/redirect":
            targets = [
                value
                for key, value in parse_qsl(parts.query, keep_blank_values=True)
                if key == "url"
            ]
            if len(targets) != 1 or not targets[0].startswith(("https://", "http://")):
                continue
            link = public_link(url, targets[0])
        if not link or same_page(link, url):
            continue
        parts = urlsplit(link)
        if negative_path(link):
            continue
        context = bool(
            re.search(
                r"\b(?:apply|vacancy|job|position|opening)\b|ваканси|отклик",
                clean(readable_text(anchor)),
                re.I,
            )
        )
        admitted = candidate_job_link(link, job_context=context or parts.hostname == "lnkd.in")
        if (
            admitted
            and (is_job_link(admitted) or context or parts.hostname == "lnkd.in")
            and admitted not in result
        ):
            result.append(admitted)
    return tuple(result)
