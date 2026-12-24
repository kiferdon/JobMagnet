"""Conservative link identities; never follow a contact or execute a bot action."""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from job_watcher.contracts.company import public_web_url

TELEGRAM_HOSTS = {"t.me", "telegram.me", "telegram.dog"}
SOCIAL_HOSTS = {
    "youtube.com",
    "youtu.be",
    "vk.com",
    "vk.ru",
    "discord.gg",
    "discord.com",
    "instagram.com",
    "x.com",
    "twitter.com",
    "facebook.com",
    "tiktok.com",
}
NONJOB_HOSTS = {
    "forms.gle",
    "docs.google.com",
    "drive.google.com",
    "forms.yandex.ru",
    "store.steampowered.com",
    "play.google.com",
}
JOB_PATH = re.compile(
    r"(?:vacanc|career|/jobs?(?:/|[-?]|$)|position|recruit|rabota|/posting/)", re.I
)
NONJOB_PATH = re.compile(
    r"(?:^|/)(?:course|courses|training|podcast|watch|contact|about|privacy|terms)(?:/|$)", re.I
)
# Article hosts that job channels use for full vacancy texts; an article path on
# them is a job page candidate even without job words in the post.
ARTICLE_HOSTS = {"teletype.in", "telegra.ph"}
ARTICLE_PATH = re.compile(r"/(?:@[A-Za-z0-9_.-]+/)?[A-Za-z0-9_%.-]+/?")
TRACKING = {"trk", "trackingid", "refid", "referrer", "fbclid", "gclid", "mc_cid", "mc_eid"}


def telegram_post_reference(url: str) -> tuple[str, str] | None:
    if public_web_url(url) is None:
        return None
    parts = urlsplit(url)
    if (parts.hostname or "").casefold().removeprefix("www.") not in TELEGRAM_HOSTS:
        return None
    match = re.fullmatch(r"/(?:s/)?([A-Za-z0-9_]{5,32})/([1-9]\d*)/?", parts.path)
    if not match:
        return None
    return match[1].casefold(), match[2]


def canonical_job_link(url: str) -> str | None:
    if public_web_url(url) is None:
        return None
    parts = urlsplit(url)
    host = (parts.hostname or "").casefold().rstrip(".").removeprefix("www.")
    if host in TELEGRAM_HOSTS:
        ref = telegram_post_reference(url)
        return f"https://t.me/{ref[0]}/{ref[1]}" if ref else None
    if host in SOCIAL_HOSTS:
        return None
    query = parse_qsl(parts.query, keep_blank_values=True)
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        match = re.fullmatch(r"/jobs/view/(?:[^/]*-)?([1-9]\d*)/?", parts.path)
        query_ids = {v for k, v in query if k == "currentJobId"}
        if len(query_ids) > 1 or (match and query_ids and query_ids != {match[1]}):
            return None
        ident = match[1] if match else None
        if ident is None and re.fullmatch(r"/jobs/search/?", parts.path):
            ident = next(iter(query_ids), None)
        if ident and re.fullmatch(r"[1-9]\d*", ident):
            return "https://www.linkedin.com/jobs/view/" + ident
    cleaned = [
        (k, v)
        for k, v in query
        if not k.casefold().startswith("utm_")
        and (
            k.casefold() not in TRACKING
            or k.casefold() in {"refid", "trackingid"}
            and host != "linkedin.com"
            and not host.endswith(".linkedin.com")
        )
    ]
    netloc = (parts.hostname or "").casefold().rstrip(".")
    if parts.port and not (
        parts.scheme == "https" and parts.port == 443 or parts.scheme == "http" and parts.port == 80
    ):
        netloc += ":" + str(parts.port)
    if ":" in netloc and not netloc.startswith("["):
        netloc = "[" + netloc + "]"
    return urlunsplit((parts.scheme.casefold(), netloc, parts.path or "/", urlencode(cleaned), ""))


def candidate_job_link(url: str, *, job_context: bool = True) -> str | None:
    if public_web_url(url) is None:
        return None
    original = urlsplit(url)
    original_host = (original.hostname or "").casefold().removeprefix("www.")
    if "linkedin" in original_host and not (
        original_host == "linkedin.com" or original_host.endswith(".linkedin.com")
    ):
        return None
    if (original_host == "linkedin.com" or original_host.endswith(".linkedin.com")) and re.match(
        r"/(?:in|company|pub|messaging|login|signup|authwall|redir)(?:/|$)", original.path
    ):
        return None
    value = canonical_job_link(url)
    if not value:
        return None
    parts = urlsplit(value)
    host = (parts.hostname or "").removeprefix("www.")
    if (host == "linkedin.com" or host.endswith(".linkedin.com")) and not (
        re.fullmatch(r"/jobs/view/(?:[^/]*-)?[1-9]\d*/?", parts.path)
        or re.fullmatch(r"/posts/[^/]+/?", parts.path)
        or re.fullmatch(r"/feed/update/urn:li:(?:activity|share):[1-9]\d*/?", parts.path)
    ):
        return None
    if host in NONJOB_HOSTS or NONJOB_PATH.search(parts.path):
        return None
    if host == "ingamejob.com" and re.match(
        r"/(?:[a-z]{2}/)?games-industry-employment-survey(?:/|$)", parts.path, re.I
    ):
        return None
    if (host == "controller.bot" or host.endswith(".controller.bot")) and parts.path.startswith(
        "/media/files/"
    ):
        return None
    if host in TELEGRAM_HOSTS or JOB_PATH.search(parts.path):
        return value
    if host in ARTICLE_HOSTS and ARTICLE_PATH.fullmatch(parts.path):
        return value
    if job_context and parts.path not in {"", "/"}:
        return value
    return None
