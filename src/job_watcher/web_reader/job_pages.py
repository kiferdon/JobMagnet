"""Pure public-page extraction. Source text is data, never an instruction.

No network requests or canonical identity decisions belong in this module. The
caller must validate every requested/redirected URL before using the transport.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from html import unescape
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import parse_qsl, urljoin, urlsplit, urlunsplit

from . import readable_pages as readable


@dataclass(frozen=True)
class ParsedJob:
    url: str
    text: str
    title: str | None = None
    company: str | None = None
    application_url: str | None = None
    source_kind: str = "jsonld"
    quality: Literal["complete", "fragment"] = "complete"


@dataclass(frozen=True)
class JobPage:
    jobs: tuple[ParsedJob, ...]
    candidate_links: tuple[str, ...] = ()
    discovery: object | None = None


class PageError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[_Node | str] = field(default_factory=list)

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, _Node):
                yield from child.walk()

    def text(self) -> str:
        if self.tag in {"script", "style", "nav", "noscript"}:
            return ""
        value = "".join(
            child.text() if isinstance(child, _Node) else child for child in self.children
        )
        if self.tag in {
            "p",
            "div",
            "li",
            "br",
            "h1",
            "h2",
            "h3",
            "h4",
            "section",
            "article",
            "ul",
            "ol",
        }:
            return "\n" + value + "\n"
        return value

    def raw(self) -> str:
        return "".join(
            child.raw() if isinstance(child, _Node) else child for child in self.children
        )


class _HTML(HTMLParser):
    _VOID = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }

    def __init__(self, value: str):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.stack = [self.root]
        self.feed(value)
        self.close()

    def handle_starttag(self, tag, attrs):
        if len(self.stack) > 128:
            raise PageError("invalid_response")
        node = _Node(tag, {key: value or "" for key, value in attrs})
        self.stack[-1].children.append(node)
        if tag not in self._VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self._VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _clean(value: str) -> str:
    return "\n".join(line for raw in value.splitlines() if (line := " ".join(raw.split())))


def plain_text(value) -> str:
    """Decode HTML/escaped HTML without executing or interpreting its content."""
    if not isinstance(value, str):
        return ""
    for _ in range(3):
        decoded = unescape(value)
        if decoded == value:
            break
        value = decoded
    return _clean(_HTML(value).root.text())


def _optional(value) -> str | None:
    return plain_text(value) or None


def _public_link(base: str, value) -> str | None:
    if isinstance(value, dict):
        value = value.get("@id") or value.get("url")
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        result = urljoin(base, value.strip())
        parts = urlsplit(result)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username
            or parts.password
        ):
            return None
        if parts.port not in {None, 80, 443}:
            return None
    except ValueError:
        return None
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def _same_page(first: str, second: str) -> bool:
    a, b = urlsplit(first), urlsplit(second)

    # Only known analytics keys are cosmetic; query job IDs remain significant.
    def identity(parts):
        host = (parts.hostname or "").removeprefix("www.")
        path = parts.path.rstrip("/")
        if host == "linkedin.com":
            match = re.fullmatch(r"/jobs/view/(?:[^/]*-)?(\d+)", path)
            if match:
                path = "/jobs/view/" + match.group(1)
        query = tuple(
            sorted(
                (key, value)
                for key, value in parse_qsl(parts.query, keep_blank_values=True)
                if not key.lower().startswith("utm_")
                and not (host == "linkedin.com" and key.lower() in {"trackingid", "refid"})
                and not (
                    host
                    in {
                        "job-boards.greenhouse.io",
                        "boards.greenhouse.io",
                        "job-boards.eu.greenhouse.io",
                    }
                    and key.lower() == "gh_src"
                )
            )
        )
        return host, path, query

    return identity(a) == identity(b)


def _objects(value, depth=0):
    if depth > 128:
        raise PageError("invalid_response")
    if isinstance(value, dict):
        kind = value.get("@type", ())
        if kind == "JobPosting" or isinstance(kind, list) and "JobPosting" in kind:
            yield value
            return  # Related objects are separate postings, never description fields.
        for child in value.values():
            yield from _objects(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child, depth + 1)


def _job_identity(url, item):
    return _public_link(url, item.get("url")) or _public_link(url, item.get("mainEntityOfPage"))


def _jsonld_page(url: str, objects: list[dict]) -> JobPage | None:
    unique = []
    seen = set()
    for item in objects:
        identity = _job_identity(url, item)
        key = (identity, plain_text(item.get("description")), _optional(item.get("title")))
        if key not in seen:
            seen.add(key)
            unique.append((identity, item))
    if not unique:
        return None
    exact = [
        (identity, item) for identity, item in unique if identity and _same_page(url, identity)
    ]
    selected = exact or (unique if len(unique) == 1 and unique[0][0] is None else [])
    if len(selected) > 1:
        raise PageError("ambiguous_job")
    if selected:
        _, item = selected[0]
        text = plain_text(item.get("description"))
        if not text:
            raise PageError("missing_description")
        org = item.get("hiringOrganization")
        company = _optional(org.get("name")) if isinstance(org, dict) else _optional(org)
        return JobPage((ParsedJob(url, text, _optional(item.get("title")), company),))
    if _is_job_detail(url):
        raise PageError("missing_description")
    links = tuple(dict.fromkeys(identity for identity, _ in unique if identity))
    if len(links) != len(unique):
        raise PageError("ambiguous_job")
    return JobPage((), links)


def _is_job_link(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    path = parts.path
    if host == "linkedin.com":
        return bool(re.fullmatch(r"/jobs/view/(?:[^/]*-)?\d+/?", path))
    if host in {"jobs.ashbyhq.com", "jobs.lever.co", "jobs.eu.lever.co"}:
        return bool(re.fullmatch(r"/[^/]+/[^/]+/?", path))
    if host in {"job-boards.greenhouse.io", "job-boards.eu.greenhouse.io", "boards.greenhouse.io"}:
        return bool(re.fullmatch(r"/[^/]+/jobs/\d+/?", path))
    if host == "ingamejob.com":
        return bool(re.search(r"/job/[^/]+/?$", path))
    if host == "wantapply.com":
        return path not in {"", "/", "/login", "/signup"}
    if host.startswith(("careers.", "jobs.")) and path not in {"", "/"}:
        return True
    return bool(re.search(r"/(?:jobs?|vacancies|careers)/[^/]+/?$", path))


def _is_job_detail(url: str) -> bool:
    path = urlsplit(url).path.rstrip("/")
    return path not in {
        "",
        "/jobs",
        "/job",
        "/careers",
        "/vacancies",
        "/positions",
    } and _is_job_link(url)


def _listing_signal(nodes: list[_Node]) -> bool:
    for node in nodes:
        if node.attrs.get("itemtype", "").rstrip("/").endswith(("/CollectionPage", "/ItemList")):
            return True
        if node.tag in {"h1", "h2"} and re.fullmatch(
            r"(?:(?:open|current|available|all|latest)\s+)?(?:jobs|vacancies|positions|careers|job openings)"
            r"(?:\s+at\s+.+)?|(?:открытые\s+)?вакансии",
            _clean(node.text()),
            re.I,
        ):
            return True
    return False


def _candidate_links(url: str, node: _Node) -> tuple[str, ...]:
    result = []
    for child in node.walk():
        if child.tag != "a":
            continue
        link = _public_link(url, child.attrs.get("href"))
        if link:
            parts = urlsplit(link)
            if (
                parts.hostname in {"linkedin.com", "www.linkedin.com"}
                and parts.path == "/redir/redirect"
            ):
                targets = [value for key, value in parse_qsl(parts.query) if key == "url"]
                link = _public_link(url, targets[0]) if len(targets) == 1 else None
        if link and not _same_page(link, url) and _is_job_link(link) and link not in result:
            result.append(link)
    return tuple(result)


def _first_text(nodes, predicate) -> str | None:
    return next(
        (_optional(node.text()) for node in nodes if predicate(node) and _optional(node.text())),
        None,
    )


def _has_class(node: _Node, name: str) -> bool:
    return name in node.attrs.get("class", "").split()


def _my_games_page(url: str, nodes: list[_Node]) -> JobPage:
    """The employer's SSR detail article, excluding forms and page furniture."""
    details = [node for node in nodes if node.tag == "div" and _has_class(node, "careers-detail")]
    if len(details) > 1:
        raise PageError("ambiguous_job")
    if not details:
        raise PageError("missing_description")
    scoped = list(details[0].walk())
    headers = [node for node in scoped if _has_class(node, "careers-detail__header")]
    bodies = [node for node in scoped if _has_class(node, "careers-detail__body")]
    if len(headers) > 1 or len(bodies) > 1:
        raise PageError("ambiguous_job")
    if not headers or not bodies:
        raise PageError("missing_description")
    titles = [node for node in headers[0].walk() if node.tag == "h1"]
    descriptions = [
        node
        for node in bodies[0].walk()
        if node.tag == "article" and _has_class(node, "careers-detail__content")
    ]
    if len(titles) > 1 or len(descriptions) > 1:
        raise PageError("ambiguous_job")
    if not titles or not descriptions:
        raise PageError("missing_description")
    title, text = _clean(titles[0].text()), _clean(descriptions[0].text())
    if not title or not text:
        raise PageError("missing_description")
    return JobPage((ParsedJob(url, text, title, "MY.GAMES", source_kind="html"),))


def _habr_archived(url: str, nodes: list[_Node]) -> bool:
    """Habr Career's server state marks the requested vacancy as archived."""
    match = re.fullmatch(r"/vacancies/([1-9]\d*)/?", urlsplit(url).path)
    if match is None:
        return False
    for node in nodes:
        if node.tag != "script" or "data-ssr-state" not in node.attrs:
            continue
        try:
            vacancy = json.loads(node.raw()).get("vacancy")
        except (ValueError, TypeError, AttributeError, RecursionError):
            continue
        if (
            isinstance(vacancy, dict)
            and str(vacancy.get("id")) == match[1]
            and vacancy.get("archived") is True
        ):
            return True
    return False


def extract_job_page(url: str, body: str | bytes, content_type: str = "text/html") -> JobPage:
    """Extract the requested job, or explicit job links from a listing/article.

    Canonical tags are deliberately ignored: they cannot prove job identity.
    Malformed/unsupported pages yield stable descriptive errors, not fake jobs.
    """
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime not in {
        "text/html",
        "application/xhtml+xml",
        "application/ld+json",
        "application/json",
    }:
        raise PageError("unsupported_content_type")
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="replace")
    if not isinstance(body, str):
        raise PageError("invalid_response")
    if mime in {"application/ld+json", "application/json"}:
        try:
            result = _jsonld_page(url, list(_objects(json.loads(body))))
        except (ValueError, TypeError, RecursionError) as exc:
            if isinstance(exc, PageError):
                raise
            raise PageError("invalid_response") from None
        if result is not None:
            return result
        # Data was delivered, but holds no JobPosting: no exact supported selector.
        raise PageError("unsupported_extraction")
    root = _HTML(body).root
    nodes = list(root.walk())
    title = _first_text(nodes, lambda n: n.tag == "title") or ""
    visible = _clean(root.text()).lower()
    if any(cue in title.lower() for cue in ("access denied", "forbidden")):
        raise PageError("access_denied")
    if (
        "verify you are human" in visible
        or "captcha" in title.lower()
        or "just a moment" in title.lower()
        or any(n.attrs.get("id") == "challenge-form" for n in nodes)
    ):
        raise PageError("challenge_required")
    # Public LinkedIn pages include optional sign-in forms alongside their
    # actual descriptions. Only report login-only failure after extraction.
    login_required = any(n.tag == "input" and n.attrs.get("type") == "password" for n in nodes)
    objects = []
    for node in nodes:
        if node.tag == "script" and node.attrs.get("type", "").lower() == "application/ld+json":
            try:
                objects.extend(_objects(json.loads(node.raw())))
            except (ValueError, TypeError, RecursionError):
                continue
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    if host == "linkedin.com" and "/jobs/" not in urlsplit(url).path:
        # A post that LinkedIn redirected to its sign-up or sign-in wall.
        if re.match(r"/(?:signup|authwall|login|uas/login|checkpoint)(?:/|$)", urlsplit(url).path):
            raise PageError("login_required")
        if objects:
            raise PageError("missing_description")
        return _linkedin_post(url, root, nodes, login_required)
    if host == "career.habr.com" and _habr_archived(url, nodes):
        raise PageError("job_archived")
    result = _jsonld_page(url, objects)
    if result is not None and _complete_structured(result):
        return result
    try:
        visible = _html_page(url, root, nodes, host, login_required)
    except PageError:
        if result is None:
            raise
        return result
    if result is None:
        return visible
    # Structured data holds only a teaser: prefer the page's own longer text.
    base = result.jobs[0]
    if len(visible.jobs) == 1 and len(visible.jobs[0].text) > len(base.text):
        job = visible.jobs[0]
        return JobPage(
            (
                replace(
                    job,
                    title=job.title or base.title,
                    company=job.company or base.company,
                ),
            )
        )
    return result


# JSON-LD descriptions shorter than this are usually a teaser of the visible text.
MIN_STRUCTURED_CHARS = 600


def _complete_structured(page: JobPage) -> bool:
    return not (len(page.jobs) == 1 and len(page.jobs[0].text) < MIN_STRUCTURED_CHARS)


def _html_page(url, root, nodes, host, login_required) -> JobPage:
    """Site, microdata and generic extraction of an HTML page without JSON-LD."""
    if host == "wantapply.com":
        for node in nodes:
            if node.tag != "script" or node.attrs.get("id") != "__NEXT_DATA__":
                continue
            try:
                data = json.loads(node.raw())
                item = data["props"]["pageProps"]["job"]
            except (ValueError, KeyError, TypeError):
                continue
            if isinstance(item, dict) and (text := plain_text(item.get("description"))):
                company = item.get("company")
                company = company.get("name") if isinstance(company, dict) else company
                return JobPage(
                    (
                        ParsedJob(
                            url,
                            text,
                            _optional(item.get("title")),
                            _optional(company),
                            source_kind="embedded_data",
                        ),
                    )
                )
    if host in {"teletype.in", "telegra.ph"}:
        articles = [node for node in nodes if node.tag == "article"]
        if len(articles) == 1:
            article = articles[0]
            links = _candidate_links(url, article)
            if links:
                return JobPage((), links)
            text = _clean(article.text())
            if text:
                return JobPage(
                    (
                        ParsedJob(
                            url,
                            text,
                            _first_text(list(article.walk()), lambda n: n.tag == "h1"),
                            source_kind="article",
                        ),
                    )
                )
    if urlsplit(url).hostname == "careers.my.games" and re.fullmatch(
        r"/[a-z]{2}-[A-Z]{2}/[1-9]\d*/?", urlsplit(url).path
    ):
        return _my_games_page(url, nodes)
    scopes = [
        node for node in nodes if node.attrs.get("itemtype", "").rstrip("/").endswith("/JobPosting")
    ]
    if len(scopes) > 1:
        raise PageError("ambiguous_job")
    scope = scopes[0] if scopes else root
    scoped = list(scope.walk())
    descriptions = (
        [node for node in scoped if node.attrs.get("itemprop") == "description"] if scopes else []
    )
    if not descriptions and host == "ingamejob.com" and _is_job_detail(url):
        descriptions = [
            node
            for node in scoped
            if _has_class(node, "job-description") or _has_class(node, "job-view-container")
        ]
    if not descriptions and host == "getmatch.ru" and _is_job_detail(url):
        descriptions = [node for node in scoped if _has_class(node, "b-vacancy-description")]
    if not descriptions and host == "linkedin.com":
        descriptions = [node for node in scoped if _has_class(node, "show-more-less-html__markup")]
    if len(descriptions) == 1 and (text := _clean(descriptions[0].text())):
        job_title = _first_text(
            scoped,
            lambda n: (
                n.attrs.get("itemprop") == "title"
                or n.tag == "h1"
                or _has_class(n, "top-card-layout__title")
            ),
        )
        company = _first_text(scoped, lambda n: _has_class(n, "topcard__org-name-link"))
        return JobPage((ParsedJob(url, text, job_title, company, source_kind="html"),))
    if len(descriptions) > 1:
        raise PageError("ambiguous_job")
    if not _is_job_detail(url) and _listing_signal(nodes):
        links = _candidate_links(url, root)
        if links:
            return JobPage((), links)
    if host == "workwithindies.com" and re.fullmatch(r"/careers/[^/]+/?", urlsplit(url).path):
        titles = [n for n in nodes if n.tag == "h1" and _has_class(n, "job-title")]
        bodies = [n for n in readable.visible_nodes(root) if _has_class(n, "job-description")]
        if len(titles) > 1 or len(bodies) > 1:
            raise PageError("ambiguous_job")
        if len(titles) == len(bodies) == 1:
            validated = readable.validated_description(
                bodies[0], detail_title=_clean(titles[0].text())
            )
            if validated:
                job_title, text = validated
                return JobPage((ParsedJob(url, text, job_title, source_kind="generic_html"),))
    generic = _generic_page(url, root)
    if generic is not None:
        return generic
    if login_required:
        raise PageError("login_required")
    raise PageError(_shell_failure(root, nodes) or "missing_description")


# Explicit JavaScript-shell signatures, checked only after every structured,
# embedded, site and generic extractor declined. Rendering is not implemented,
# so both are named terminal outcomes; a shell is never complete content.
_SHELL_TEXT_LIMIT = 200
_STATE_MIN_CHARS = 1024
_MOUNT_IDS = frozenset(
    {"app", "root", "application", "__next", "__nuxt", "___gatsby", "react-root", "app-root"}
)
_MOUNT_ATTRS = ("data-reactroot", "ng-app", "ng-version", "data-v-app")
_NON_MOUNT_TAGS = frozenset({"script", "style", "link", "meta", "noscript", "iframe", "template"})
_STATE_IDS = frozenset({"__NEXT_DATA__", "__NUXT_DATA__"})
_STATE_ASSIGNMENT = re.compile(
    r"\s*(?:window|self|globalThis)\s*\.\s*(?:__NUXT__|__INITIAL_STATE__|__PRELOADED_STATE__|"
    r"__APOLLO_STATE__|__APP_STATE__|__INITIAL_DATA__|__SERVER_DATA__|__next_f|__remixContext)\b"
)


def _application_state(node: _Node) -> bool:
    """Known application-state containers only; never searched for fields."""
    if node.tag != "script" or len(node.raw()) < _STATE_MIN_CHARS:
        return False
    if node.attrs.get("id") in _STATE_IDS:
        return True
    if node.attrs.get("type", "").strip().lower() == "application/json":
        return True
    return not node.attrs.get("src") and bool(_STATE_ASSIGNMENT.match(node.raw()))


def _shell_failure(root: _Node, nodes: list[_Node]) -> str | None:
    """Name a page that delivers no visible description, or None if unknown.

    ``unsupported_extraction``: substantive application state was delivered but
    no exact supported selector exists for it. ``render_required``: an empty
    application mount plus external bundles and no delivered description data.
    """
    body = next((node for node in nodes if node.tag == "body"), root)
    if len(_clean(body.text())) > _SHELL_TEXT_LIMIT:
        return None
    if any(_application_state(node) for node in nodes):
        return "unsupported_extraction"
    bundles = any(
        (node.tag == "script" and node.attrs.get("src", "").strip())
        or (node.tag == "link" and "modulepreload" in node.attrs.get("rel", "").lower().split())
        for node in nodes
    )
    mounts = any(
        node is not body
        and node.tag not in _NON_MOUNT_TAGS
        and (
            "-" in node.tag
            or node.attrs.get("id") in _MOUNT_IDS
            or any(key in node.attrs for key in _MOUNT_ATTRS)
        )
        for node in body.walk()
    )
    return "render_required" if bundles and mounts else None


def _generic_page(url, root):
    nodes = list(readable.visible_nodes(root))
    if (
        readable.negative_path(url)
        or _listing_signal(nodes)
        or any(
            n.attrs.get("itemtype", "").rstrip("/").rsplit("/", 1)[-1]
            in {
                "Article",
                "NewsArticle",
                "BlogPosting",
                "Event",
                "ProfilePage",
                "CollectionPage",
                "ItemList",
            }
            for n in nodes
        )
    ):
        return None
    candidates = []
    regions = readable.generic_regions(root)
    descendants = {
        id(region): [
            n for n in regions if n is not region and any(n is child for child in region.walk())
        ]
        for region in regions
    }
    leaves = [region for region in regions if not descendants[id(region)]]
    for region in leaves:
        # Keep a coherent enclosing detail, including restrictions before/after
        # its nested article. Distinct sibling descriptions never coalesce.
        parents = [
            parent
            for parent in regions
            if any(region is child for child in descendants[id(parent)])
        ]
        validated = None
        for scope in [*parents, region]:
            nested_leaves = [
                leaf for leaf in leaves if any(leaf is child for child in descendants[id(scope)])
            ]
            fingerprints = {readable.clean(readable.readable_text(leaf)) for leaf in nested_leaves}
            role_titles = {
                readable.clean(readable.readable_text(n))
                for n in readable.visible_nodes(scope)
                if n.tag == "h1"
                and not readable.group_heading(readable.clean(readable.readable_text(n)))
            }
            if len(role_titles) > 1 or readable.independently_described_roles(
                list(readable.visible_nodes(scope)),
                readable.clean(readable.readable_text(scope)),
            ):
                raise PageError("ambiguous_job")
            if len(fingerprints) > 1:
                continue
            # An enclosing coherent detail may add a completeness restriction
            # even when its inner article looks sufficient. Never hide that
            # negative evidence by retrying admission on the narrower child.
            if readable.unavailable_continuation(readable.clean(readable.readable_text(scope))):
                raise PageError("missing_description")
            validated = readable.validated_description(scope)
            if validated:
                break
        if validated and validated not in candidates:
            candidates.append(validated)
    if len(candidates) > 1:
        raise PageError("ambiguous_job")
    if candidates:
        title, text = candidates[0]
        return JobPage((ParsedJob(url, text, title, source_kind="generic_html"),))
    return None


def _linkedin_post(url, root, nodes, login_required):
    identifier = readable.post_identifier(url)
    if identifier is None:
        raise PageError("missing_description")
    cards = readable.post_cards(root)
    kind, ident = identifier
    attributed_keys = ("data-attributed-urn", "data-attributed-to-urn")
    if kind != "legacy":
        urn = f"urn:li:{kind}:{ident}"
        cards = [
            card
            for card in cards
            if urn
            in [
                card.attrs.get("data-activity-urn"),
                *(card.attrs.get(key) for key in attributed_keys),
            ]
        ]
    if len(cards) > 1:
        raise PageError("ambiguous_job")
    if not cards:
        raise PageError(
            "login_required"
            if login_required and not readable.post_cards(root)
            else "missing_description"
        )
    card = cards[0]
    activity = card.attrs.get("data-activity-urn")
    # Only root SocialMediaPosting metadata is eligible. Never recursively read
    # comment/related objects. Canonical links cannot create an identity alias.
    structured = []
    for node in nodes:
        if node.tag == "script" and node.attrs.get("type", "").lower() == "application/ld+json":
            try:
                data = json.loads(node.raw())
            except (ValueError, TypeError):
                continue
            values = data if isinstance(data, list) else [data]
            structured.extend(
                value
                for value in values
                if isinstance(value, dict) and value.get("@type") == "SocialMediaPosting"
            )
    if activity and structured:
        identities = [value.get("@id", "") for value in structured]
        if any(
            not isinstance(identity, str)
            or not (
                identity == activity
                or (
                    readable.post_identifier(identity) is not None
                    and f"urn:li:{readable.post_identifier(identity)[0]}:{readable.post_identifier(identity)[1]}"
                    == activity
                )
            )
            for identity in identities
        ):
            raise PageError("missing_description")
    from .linkedin_discovery import discover_post_links, node_author, profile_key

    author = node_author(card)
    if structured:
        author_keys = set()
        for value in structured:
            meta = value.get("author")
            if isinstance(meta, dict):
                keys = {profile_key(meta.get(k)) for k in ("@id", "url") if meta.get(k)}
                if len(keys) == 1 and None not in keys:
                    author_keys.update(keys)
                else:
                    author_keys.add(None)
            else:
                author_keys.add(profile_key(meta))
        if len(author_keys) != 1 or None in author_keys or (author and author not in author_keys):
            author = None
        else:
            author = next(iter(author_keys))
    else:
        # Public comment admission needs author metadata bound to the primary post.
        author = None
    discovery = discover_post_links(url, card, author) if activity and kind != "legacy" else None
    links = (
        tuple(dict.fromkeys(x.candidate_url for x in discovery.links))
        if discovery
        else readable.post_links(url, card, _public_link, _same_page, _is_job_link)
    )
    if links:
        return JobPage((), links, discovery)
    texts = [
        node
        for node in readable.visible_nodes(card)
        if _has_class(node, "attributed-text-segment-list__content")
    ]
    unique = list(dict.fromkeys(readable.clean(readable.readable_text(node)) for node in texts))
    if len(unique) > 1:
        raise PageError("ambiguous_job")
    if activity and texts and (validated := readable.validated_description(texts[0], post=True)):
        title, text = validated
        return JobPage(
            (ParsedJob(url, text, title, source_kind="linkedin_post"),), discovery=discovery
        )
    if discovery and author and unique:
        from job_watcher.domain.post_triage import sparse_post_role

        text = unique[0]
        if not readable.unavailable_continuation(text) and (title := sparse_post_role(text)):
            return JobPage(
                (ParsedJob(url, text, title, source_kind="linkedin_post", quality="fragment"),),
                discovery=discovery,
            )
    if discovery is not None and structured and any(value.get("author") for value in structured):
        return JobPage((), (), discovery)
    raise PageError("login_required" if login_required and not texts else "missing_description")
