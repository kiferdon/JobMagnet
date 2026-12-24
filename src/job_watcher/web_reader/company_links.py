"""Source-backed company links and bounded, cached careers-page discovery."""

from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from ipaddress import ip_address
import multiprocessing
import re
import socket
import time
from urllib.parse import urljoin, urlsplit

from job_watcher.contracts.company import CompanyLinks, public_web_url

CAREERS_LABEL = re.compile(
    r"\b(?:careers?|jobs?|join (?:us|our team)|open positions|vacancies)\b|карьер|ваканс", re.I
)
DIRECT_CAREERS_LABEL = re.compile(
    r"(?:(?:company|our|explore|view|all|current)\s+)?"
    r"(?:careers?|jobs?|join (?:us|our team)|open positions|vacancies|карьера|вакансии)"
    r"\s*[→↗›»!]?",
    re.I,
)
OTHER_COMPANY_LABEL = re.compile(r"\b(?:partner|client|customer)\b|партн[её]р|клиент", re.I)
WEBSITE_LABEL = re.compile(
    r"^(?:(?:company|official) )?(?:web ?site|homepage)$|^сайт(?: компании)?$", re.I
)


class LinksHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.href = None
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.text = []

    def handle_data(self, text):
        if self.href:
            self.text.append(text)

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            self.links.append((self.href, "".join(self.text).strip()))
            self.href = None


def description_links(text, format):
    if format == "html":
        parser = LinksHTML()
        parser.feed(text)
        return parser.links
    links = [
        (url, label) for label, url in re.findall(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)", text)
    ]
    links += [
        (url, label)
        for label, url in re.findall(
            r"(?im)^\s*(company website|website|company careers|careers|сайт компании)\s*:\s*(https?://\S+)\s*$",
            text,
        )
    ]
    return links


def source_company_links(data):
    if not data.get("company") or data.get("company_masked") is not False:
        return CompanyLinks()
    company = str(data["company"]).strip().casefold()
    candidates = {"website_url": set(), "careers_url": set()}
    for kind, fields in {
        "website_url": ("company_website_url", "company_website"),
        "careers_url": ("company_careers_url", "company_careers"),
    }.items():
        for field in fields:
            if url := public_web_url(data.get(field)):
                candidates[kind].add(url)
    structured = {kind for kind, values in candidates.items() if values}
    for href, label in description_links(
        data.get("description") or "", data.get("description_format")
    ):
        url = public_web_url(href)
        if not url:
            continue
        if (
            CAREERS_LABEL.search(label)
            and not OTHER_COMPANY_LABEL.search(label)
            and "careers_url" not in structured
        ):
            candidates["careers_url"].add(url)
        elif (
            WEBSITE_LABEL.fullmatch(label) or label.casefold() == company
        ) and "website_url" not in structured:
            candidates["website_url"].add(url)
    return CompanyLinks(
        **{
            key: next(iter(values)) if len(values) == 1 else None
            for key, values in candidates.items()
        }
    )


def configured_company_links(config, name):
    normalized = " ".join((name or "").split()).casefold()
    return next(
        (
            links
            for company, links in config.company_links.items()
            if " ".join(company.split()).casefold() == normalized
        ),
        CompanyLinks(),
    )


def _fetch_public_html(url, timeout=2):
    """Pin a public DNS answer to the connection; never follow redirects/proxies."""
    if public_web_url(url) is None:
        raise ValueError("invalid public company URL")
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    addresses = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    if not addresses or any(not ip_address(row[4][0]).is_global for row in addresses):
        raise ValueError("company URL resolves to a non-public address")
    connection_type = HTTPSConnection if parts.scheme == "https" else HTTPConnection
    connection = connection_type(parts.hostname, port, timeout=timeout)
    address = addresses[0][4][0]
    # http.client still performs TLS hostname verification for the original host.
    connection._create_connection = lambda target, timeout, source_address=None: (
        socket.create_connection((address, port), timeout, source_address)
    )
    try:
        path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        connection.request(
            "GET", path, headers={"User-Agent": "JobWatcher/0.1", "Accept": "text/html"}
        )
        response = connection.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "text/html":
            return ""
        body = response.read(262145)
        if len(body) > 262144:
            return ""
        return body.decode(response.headers.get_content_charset() or "utf-8", errors="replace")
    finally:
        connection.close()


def _lookup_worker(sender, url, timeout, worker):
    try:
        sender.send((True, worker(url, timeout)))
    except Exception:
        sender.send((False, None))
    finally:
        sender.close()


def fetch_public_html(url, timeout=2, *, _worker=None):
    """Bound the entire DNS/TLS/body operation, including stalled resolvers."""
    if public_web_url(url) is None:
        raise ValueError("invalid public company URL")
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(
        target=_lookup_worker,
        args=(sender, url, timeout, _worker or _fetch_public_html),
        daemon=True,
    )
    deadline = time.monotonic() + timeout
    try:
        process.start()
        sender.close()
        if not receiver.poll(max(0, deadline - time.monotonic())):
            raise TimeoutError("company discovery deadline exceeded")
        try:
            success, result = receiver.recv()
        except EOFError:
            raise ValueError("company discovery failed") from None
        if not success:
            raise ValueError("company discovery failed")
        return result
    finally:
        sender.close()
        receiver.close()
        if process.pid is not None:
            process.join(timeout=0.05)
            if process.is_alive():
                process.terminate()
                process.join(timeout=0.1)
            if process.is_alive():
                process.kill()
                process.join(timeout=0.1)
            if not process.is_alive():
                process.close()


def discover_careers_url(website_url, *, timeout=2, fetch=None):
    try:
        parser = LinksHTML()
        parser.feed((fetch or fetch_public_html)(website_url, timeout=timeout))
        own, external = set(), set()
        for href, label in parser.links:
            url = public_web_url(urljoin(website_url, href))
            if not url or OTHER_COMPANY_LABEL.search(label):
                continue
            if urlsplit(url).hostname == urlsplit(website_url).hostname:
                if CAREERS_LABEL.search(label):
                    own.add(url)
            elif DIRECT_CAREERS_LABEL.fullmatch(label):
                external.add(url)
        candidates = own or external
        return next(iter(candidates)) if len(candidates) == 1 else None
    except (OSError, ValueError, HTTPException, LookupError):
        pass
    return None


def resolve_company_links(conn, links, config, *, now=None):
    if links.careers_url or not links.website_url:
        return links
    now = now or datetime.now(UTC)
    cached = conn.execute(
        "SELECT careers_url,checked_at FROM company_link_cache WHERE website_url=%s",
        (links.website_url,),
    ).fetchone()
    if cached and cached[1] + timedelta(seconds=config.company_link_cache_seconds) > now:
        careers_url = cached[0]
    else:
        careers_url = discover_careers_url(
            links.website_url, timeout=config.company_link_timeout_seconds
        )
        conn.execute(
            "INSERT INTO company_link_cache VALUES(%s,%s,%s) ON CONFLICT(website_url) "
            "DO UPDATE SET careers_url=EXCLUDED.careers_url,checked_at=EXCLUDED.checked_at",
            (links.website_url, careers_url, now),
        )
    return CompanyLinks(website_url=links.website_url, careers_url=careers_url)


def enrich_company_links(conn, data, config):
    links = source_company_links(data)
    if data.get("company_masked") is False:
        approved = configured_company_links(config, data.get("company"))
        links = CompanyLinks(
            website_url=approved.website_url or links.website_url,
            careers_url=approved.careers_url or links.careers_url,
        )
    links = resolve_company_links(conn, links, config)
    updates = {}
    # Canonical resolved fields take precedence over description links. Retain
    # original conflicting metadata when unresolved so reparsing cannot pick one.
    for value, canonical, alias in [
        (links.website_url, "company_website_url", "company_website"),
        (links.careers_url, "company_careers_url", "company_careers"),
    ]:
        if value:
            updates[canonical] = updates[alias] = value
    return dict(data, **updates)
