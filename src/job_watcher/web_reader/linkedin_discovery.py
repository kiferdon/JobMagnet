"""Bounded links-only observations of one already selected public post card."""

from dataclasses import dataclass
from hashlib import sha256
import re
from urllib.parse import urljoin, urlsplit, parse_qsl

from pydantic import ValidationError

from job_watcher.contracts.content import DiscoveredJobLink
from job_watcher.domain.job_links import candidate_job_link
from . import readable_pages as readable


@dataclass(frozen=True)
class ParsedDiscovery:
    post_key: str
    author_key: str | None
    links: tuple[DiscoveredJobLink, ...] = ()
    complete: bool = True


def profile_key(value):
    if not isinstance(value, str):
        return None
    if re.fullmatch(r"urn:li:(?:person|member|organization):[A-Za-z0-9_-]+", value):
        return value
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme != "https"
        or not re.fullmatch(r"(?:[a-z]{2,3}\.|www\.)?linkedin\.com", parts.hostname or "")
        or parts.username
        or parts.password
        or any(k != "trk" for k, _ in parse_qsl(parts.query, keep_blank_values=True))
        or parts.fragment
        or port
    ):
        return None
    path = parts.path.rstrip("/")
    path = re.sub(r"(/(?:in|company)/[^/]+)/[a-z]{2}(?:-[A-Z]{2})?$", r"\1", path)
    if re.fullmatch(r"/(?:in|company)/[A-Za-z0-9_%.-]+", path):
        return "https://www.linkedin.com" + path
    return None


def _comment(node):
    classes = node.attrs.get("class", "").lower()
    return bool(
        node.attrs.get("data-comment-id")
        or node.attrs.get("data-comment-urn")
        or re.search(r"(?:^|\s)(?:comment|comments-comment-item|comment-item)(?:\s|$)", classes)
    )


def _children(node):
    return [child for child in node.children if not isinstance(child, str)]


def _scope_nodes(node):
    yield node
    for child in _children(node):
        if (
            not _comment(child)
            and not child.attrs.get("data-activity-urn")
            and not any(
                x in child.attrs.get("class", "").lower()
                for x in ("recommend", "related", "reply", "replies")
            )
        ):
            yield from _scope_nodes(child)


def _post_body_nodes(node):
    # Same visibility as readable text, plus every comment marker discovery uses,
    # so a comment identified only by its data attributes never counts as post body.
    if readable.excluded(node) or _comment(node):
        return
    yield node
    for child in _children(node):
        yield from _post_body_nodes(child)


def node_author(node, *, comment=False):
    keys = set()
    for key in ("data-author-urn", "data-author-id"):
        if node.attrs.get(key):
            value = profile_key(node.attrs[key])
            if value:
                keys.add(value)
            else:
                return None
    for child in _scope_nodes(node):
        classes = child.attrs.get("class", "").lower()
        if child.tag == "a" and (
            "author" in classes if comment else ("actor" in classes or "author" in classes)
        ):
            value = profile_key(child.attrs.get("href"))
            if value:
                keys.add(value)
    # Different forms of identity need an explicit join, never a name match.
    return next(iter(keys)) if len(keys) == 1 else None


def discover_post_links(post_url, card, author_key):
    """No I/O or wall clock: comment text contributes only an exact revision hash."""
    identifier = readable.post_identifier(post_url)
    post_key = (
        f"urn:li:{identifier[0]}:{identifier[1]}"
        if identifier and identifier[0] != "legacy"
        else card.attrs.get("data-activity-urn", "")
    )
    links = []
    complete = author_key is not None

    def admit(node, origin, author=None):
        nonlocal complete
        revision = sha256(
            readable.clean(
                node.text() if origin == "author_comment" else readable.readable_text(node)
            ).encode()
        ).hexdigest()
        comment_id = node.attrs.get("data-comment-id") or node.attrs.get("data-comment-urn")
        for anchor in _post_body_nodes(node) if origin == "post_body" else _scope_nodes(node):
            if anchor.tag != "a":
                continue
            href = anchor.attrs.get("href", "")
            if not re.match(r"https?://|/[^/]", href, re.I):
                continue
            raw = urljoin(post_url, href)
            context = bool(
                re.search(
                    r"\b(?:apply|vacancy|job|position|opening)\b|ваканси|отклик",
                    anchor.text(),
                    re.I,
                )
            )
            link = raw
            parts = urlsplit(raw)
            if (
                parts.hostname == "linkedin.com" or (parts.hostname or "").endswith(".linkedin.com")
            ) and parts.path == "/redir/redirect":
                targets = [
                    v for k, v in parse_qsl(parts.query, keep_blank_values=True) if k == "url"
                ]
                if len(targets) != 1 or not targets[0].startswith(("https://", "http://")):
                    continue
                link = targets[0]
            candidate = candidate_job_link(
                link, job_context=context or urlsplit(link).hostname == "lnkd.in"
            )
            if not candidate or candidate == post_url or readable.negative_path(candidate):
                continue
            from .job_pages import _is_job_link

            if not (
                _is_job_link(candidate) or context or urlsplit(candidate).hostname == "lnkd.in"
            ):
                continue
            try:
                evidence = DiscoveredJobLink(
                    raw_href=raw,
                    candidate_url=candidate,
                    origin=origin,
                    comment_id=comment_id if origin == "author_comment" else None,
                    evidence_sha256=sha256((post_key + ":" + revision).encode()).hexdigest()
                    if origin == "author_comment" and not comment_id
                    else None,
                    revision_sha256=revision,
                    author_key=author,
                )
            except ValidationError:
                # Unrepresentable public evidence (oversized/unsafe href): the
                # observation cannot claim completeness, but the post still resolves.
                complete = False
                continue
            if evidence in links:
                continue
            if len(links) >= 20:
                complete = False
                return
            links.append(evidence)

    # Visibility excludes comments, actor cards and recommendations.
    admit(card, "post_body", author_key)
    comments = []

    def scan(node):
        for child in _children(node):
            if _comment(child):
                comments.append(child)
            elif not child.attrs.get("data-activity-urn") and not any(
                x in child.attrs.get("class", "").lower()
                for x in ("recommend", "related", "reply", "replies")
            ):
                scan(child)

    scan(card)
    if len(comments) > 100:
        complete = False
    if author_key:
        for node in comments[:100]:
            if node_author(node, comment=True) == author_key:
                admit(node, "author_comment", author_key)
    return ParsedDiscovery(post_key, author_key, tuple(links), complete)
