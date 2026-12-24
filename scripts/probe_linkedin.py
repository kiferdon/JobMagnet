"""Inspect up to three public LinkedIn pages without credentials or retries."""

import argparse
import json
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_BYTES = 1024 * 1024
TIMEOUT_SECONDS = 12
PUBLIC_SEARCH_PATHS = {"/jobs/search", "/jobs/search/", "/search/results/content/"}


def validate_url(url):
    """Limit requests to public-page routes on LinkedIn's HTTPS host."""
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != "www.linkedin.com"
        or not (
            parts.path in PUBLIC_SEARCH_PATHS or parts.path.startswith(("/jobs/view/", "/posts/"))
        )
    ):
        raise ValueError(
            "Use HTTPS www.linkedin.com jobs/search, jobs/view, posts, or content search"
        )
    return url


def clean_link(href, base_url):
    """Recognize LinkedIn's external-link wrapper without fetching its target."""
    absolute = urljoin(base_url, href)
    parts = urlsplit(absolute)
    if parts.hostname in {"www.linkedin.com", "linkedin.com"} and parts.path == "/redir/redirect":
        target = parse_qs(parts.query).get("url", [])
        if target:
            parts = urlsplit(target[0])
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username
        or parts.password
    ):
        return None
    return urlunsplit(parts._replace(fragment=""))


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = set()
        self.title_parts = []
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.add(href)

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)


def inspect_page(html, page_url, status=200):
    """Separate blocked/unknown responses from evidence of usable content."""
    result = {
        "status": status,
        "outcome": "unrecognized",
        "job_urls": [],
        "post_urls": [],
        "outbound_urls": [],
    }
    path = urlsplit(page_url).path.lower()
    if status == 429:
        result["outcome"] = "rate_limited"
        return result
    if status in {401, 403, 999}:
        result["outcome"] = "access_denied"
        return result
    if status != 200:
        result["outcome"] = "http_error"
        return result
    parser = PageParser()
    parser.feed(html)
    title = " ".join(parser.title_parts).lower()
    if any(
        marker in path or marker in title
        for marker in ("checkpoint", "captcha", "security verification")
    ):
        result["outcome"] = "challenge"
        return result
    if path.startswith(("/authwall", "/login", "/uas/", "/signup")) or any(
        marker in title for marker in ("sign in", "sign up", "login")
    ):
        result["outcome"] = "authentication_required"
        return result
    for href in sorted(parser.links):
        link = clean_link(href, page_url)
        if not link:
            continue
        parts = urlsplit(link)
        host = parts.hostname.lower()
        if host == "linkedin.com" or host.endswith(".linkedin.com"):
            # Discovery links are candidates, not extracted vacancy records.
            if parts.path.startswith("/jobs/view/"):
                result["job_urls"].append(urlunsplit(parts._replace(query="")))
            elif parts.path.startswith("/posts/"):
                result["post_urls"].append(urlunsplit(parts._replace(query="")))
        elif host == "lnkd.in" or host.endswith(".lnkd.in"):
            result["outbound_urls"].append(link)
        elif path.startswith("/posts/"):
            # External links on post pages may lead to careers sites.
            result["outbound_urls"].append(link)
    for key in ("job_urls", "post_urls", "outbound_urls"):
        result[key] = sorted(set(result[key]))
    if any(result[key] for key in ("job_urls", "post_urls", "outbound_urls")):
        result["outcome"] = "candidate_links_found"
    return result


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Report redirects; do not walk into login flows or other hosts.
        return None


def probe(url):
    validate_url(url)
    request = Request(
        url,
        headers={"User-Agent": "JobWatcherFeasibilityProbe/0.1", "Accept": "text/html"},
    )
    try:
        with build_opener(NoRedirects()).open(request, timeout=TIMEOUT_SECONDS) as response:
            if response.headers.get_content_type() != "text/html":
                return {"status": response.status, "outcome": "unsupported_content_type"}
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                return {"status": response.status, "outcome": "response_too_large"}
            charset = response.headers.get_content_charset() or "utf-8"
            return inspect_page(body.decode(charset, errors="replace"), url, response.status)
    except HTTPError as exc:
        status = exc.code
        exc.close()
        if 300 <= status < 400:
            return {"status": status, "outcome": "redirect"}
        return inspect_page("", url, status)
    except (OSError, URLError, LookupError, ValueError):
        # Do not log response bodies, cookies, credentials, or exception URLs.
        return {"status": None, "outcome": "network_or_decode_error"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("urls", nargs="*", help="At most three public LinkedIn URLs")
    parser.add_argument(
        "--keywords", default="C++ hiring", help="Default public jobs/posts search terms"
    )
    parser.add_argument(
        "--html", type=Path, help="Inspect a local HTML fixture; requires exactly one base URL"
    )
    args = parser.parse_args()
    urls = args.urls or [
        "https://www.linkedin.com/jobs/search/?" + urlencode({"keywords": args.keywords}),
        "https://www.linkedin.com/search/results/content/?"
        + urlencode({"keywords": args.keywords}),
    ]
    if not 1 <= len(urls) <= 3:
        parser.error("Supply one to three URLs")
    if args.html and len(args.urls) != 1:
        parser.error("--html requires exactly one explicit base URL")
    for url in urls:
        try:
            validate_url(url)
        except ValueError as exc:
            parser.error(str(exc))
    usable = False
    for url in urls:
        result = (
            inspect_page(args.html.read_text(encoding="utf-8"), url) if args.html else probe(url)
        )
        print(json.dumps({"url": url, **result}, ensure_ascii=False))
        usable |= result["outcome"] == "candidate_links_found"
        if result["outcome"] in {
            "rate_limited",
            "access_denied",
            "challenge",
            "authentication_required",
            "redirect",
            "network_or_decode_error",
        }:
            return 2
    return 0 if usable else 1


if __name__ == "__main__":
    raise SystemExit(main())
