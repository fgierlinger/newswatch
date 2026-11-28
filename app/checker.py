"""Fetches the watched page and detects new articles (or, as a fallback, any change)."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

from .config import Settings
from .db import Database

log = logging.getLogger(__name__)

STATE_INITIALIZED = "initialized"
STATE_CONTENT_HASH = "content_hash"
STATE_ETAG = "etag"
STATE_LAST_MODIFIED = "last_modified"
STATE_LAST_CHECK = "last_check_at"
STATE_LAST_ERROR = "last_error"


@dataclass(frozen=True)
class Item:
    url: str
    title: str


@dataclass
class CheckResult:
    new_items: list[Item] = field(default_factory=list)
    page_changed: bool = False  # only used in hash fallback mode
    baseline: bool = False  # first run: stored state, nothing to report
    not_modified: bool = False

    @property
    def has_update(self) -> bool:
        return bool(self.new_items) or self.page_changed


def _normalize_url(url: str) -> str:
    parts = urlparse(url)
    path = parts.path if parts.path.endswith("/") else parts.path + "/"
    return urlunparse((parts.scheme, parts.netloc.lower(), path, "", "", ""))


def extract_items(html: str, base_url: str, pattern: str, selector: str | None = None) -> list[Item]:
    """Return article links in page order, de-duplicated by URL."""
    soup = BeautifulSoup(html, "html.parser")
    scope = (soup.select_one(selector) if selector else None) or soup.body or soup
    regex = re.compile(pattern)
    host = urlparse(base_url).netloc.lower()
    titles: dict[str, str] = {}
    for a in scope.find_all("a", href=True):
        absolute = urljoin(base_url, a["href"])
        parsed = urlparse(absolute)
        if parsed.netloc.lower() != host or not regex.search(parsed.path):
            continue
        url = _normalize_url(absolute)
        text = " ".join(a.get_text(" ", strip=True).split())
        # The same article is often linked several times (image, title, "read more"):
        # keep the longest text as its title.
        if len(text) > len(titles.get(url, "")):
            titles[url] = text
        else:
            titles.setdefault(url, text)
    return [Item(url=u, title=t or u) for u, t in titles.items()]


def content_fingerprint(html: str, selector: str | None = None) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "iframe"]):
        tag.decompose()
    scope = (soup.select_one(selector) if selector else None) or soup.body or soup
    text = " ".join(scope.get_text(" ", strip=True).split())
    return hashlib.sha256(text.encode()).hexdigest()


class Checker:
    def __init__(self, settings: Settings, db: Database, client: httpx.Client | None = None) -> None:
        self.s = settings
        self.db = db
        self.client = client or httpx.Client(
            timeout=settings.request_timeout,
            follow_redirects=True,
            headers={"User-Agent": settings.user_agent, "Accept": "text/html"},
            transport=httpx.HTTPTransport(retries=3),
        )
        self._pending_items: list[Item] = []
        self._pending_hash: str | None = None
        self._pending_validators: tuple[str | None, str | None] = (None, None)

    def fetch(self) -> httpx.Response:
        headers = {}
        if etag := self.db.get_state(STATE_ETAG):
            headers["If-None-Match"] = etag
        if last_modified := self.db.get_state(STATE_LAST_MODIFIED):
            headers["If-Modified-Since"] = last_modified
        response = self.client.get(self.s.watch_url, headers=headers)
        if response.status_code != 304:
            response.raise_for_status()
        return response

    def check(self) -> CheckResult:
        """Fetch and compare. Does NOT persist newly seen items; call commit() after notifying."""
        response = self.fetch()
        self._pending_items, self._pending_hash, self._pending_validators = [], None, (None, None)
        if response.status_code == 304:
            log.info("page not modified (HTTP 304)")
            return CheckResult(not_modified=True)

        html = response.text
        initialized = self.db.get_state(STATE_INITIALIZED) == "1"
        items = extract_items(html, str(response.url), self.s.item_link_pattern, self.s.content_selector)
        self._pending_validators = (response.headers.get("ETag"), response.headers.get("Last-Modified"))

        if items:
            seen = self.db.seen_urls()
            new = [i for i in items if i.url not in seen]
            self._pending_items = new
            if not initialized:
                log.info("baseline: stored %d existing articles, no notification", len(items))
                return CheckResult(baseline=True)
            log.info("found %d articles, %d new", len(items), len(new))
            return CheckResult(new_items=new)

        if self.db.seen_urls():
            # We used to find articles and now find none: almost certainly a layout
            # change or an error page, not "all news deleted". Don't spam anyone.
            raise RuntimeError(
                "no article links matched ITEM_LINK_PATTERN although earlier checks found some; "
                "the page layout may have changed"
            )

        fingerprint = content_fingerprint(html, self.s.content_selector)
        previous = self.db.get_state(STATE_CONTENT_HASH)
        self._pending_hash = fingerprint
        if not initialized or previous is None:
            log.info("baseline: no article links found, watching page content hash instead")
            return CheckResult(baseline=True)
        changed = fingerprint != previous
        log.info("page content %s", "changed" if changed else "unchanged")
        return CheckResult(page_changed=changed)

    def commit(self) -> None:
        """Persist what the last check() saw, once notifications have gone out."""
        if self._pending_items:
            self.db.add_seen([(i.url, i.title) for i in self._pending_items])
        if self._pending_hash:
            self.db.set_state(STATE_CONTENT_HASH, self._pending_hash)
        etag, last_modified = self._pending_validators
        if etag:
            self.db.set_state(STATE_ETAG, etag)
        if last_modified:
            self.db.set_state(STATE_LAST_MODIFIED, last_modified)
        self.db.set_state(STATE_INITIALIZED, "1")
