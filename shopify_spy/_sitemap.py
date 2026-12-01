"""Sitemap parsing for untrusted input.

Sitemaps come from arbitrary servers, so parsing uses defusedxml, decompressed size
is capped, index nesting is limited, and child sitemaps must stay on the store's
host.
"""

from __future__ import annotations

import io
import logging
import zlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from shopify_spy._fetch import FetchTooLarge, Response, decompress
from shopify_spy._session import STORE, RequestFailed, RequestKind, StoreSession
from shopify_spy._utils import hostname

logger = logging.getLogger("shopify_spy")

MAX_SITEMAP_SIZE = 50 * 1024 * 1024  # sitemaps.org limit, uncompressed
MAX_DEPTH = 3


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


@dataclass(frozen=True, slots=True)
class UrlEntry:
    """A ``<url>`` or ``<sitemap>`` entry: its loc, its ``<priority>`` text and
    whether it lists an ``<image:image>``."""

    loc: str
    priority: str | None = None
    image: bool = False


def parse(body: bytes) -> tuple[str | None, list[str]]:
    """Parse a sitemap document; return (root type, [loc, ...]).

    The root type is "sitemapindex", "urlset" or None if the body isn't a sitemap.
    Gzipped bodies are detected by their magic bytes.
    """
    root, entries = parse_entries(body)
    return root, [entry.loc for entry in entries]


def parse_entries(body: bytes) -> tuple[str | None, list[UrlEntry]]:
    """``parse``, with each entry's priority and image flag."""
    if body[:2] == b"\x1f\x8b":
        try:
            body = decompress(body, zlib.MAX_WBITS | 16, MAX_SITEMAP_SIZE)
        except (zlib.error, FetchTooLarge) as exc:
            logger.warning("Bad gzipped sitemap: %s", exc)
            return None, []
    if len(body) > MAX_SITEMAP_SIZE:
        logger.warning("Sitemap larger than %d bytes ignored", MAX_SITEMAP_SIZE)
        return None, []
    root_type: str | None = None
    entries: list[UrlEntry] = []
    path: list[str] = []  # local names of the open elements
    loc: str | None = None
    priority: str | None = None
    image = False
    try:
        for event, elem in ElementTree.iterparse(io.BytesIO(body), events=("start", "end")):
            name = _local(elem.tag)
            if event == "start":
                if root_type is None:
                    root_type = name if name in ("sitemapindex", "urlset") else ""
                path.append(name)
                continue
            path.pop()
            parent = path[-1:]
            # Only a <loc> directly under <url>/<sitemap> is a page; extensions such
            # as <image:image><image:loc> nest deeper
            if name == "loc" and elem.text and parent in (["url"], ["sitemap"]):
                loc = elem.text.strip()
            elif name == "priority" and elem.text and parent == ["url"]:
                priority = elem.text.strip()
            elif name == "image" and parent == ["url"]:
                image = True
            elif name in ("url", "sitemap"):
                if loc is not None:
                    entries.append(UrlEntry(loc, priority, image))
                loc, priority, image = None, None, False
    except (ElementTree.ParseError, DefusedXmlException) as exc:
        logger.warning("Unparseable sitemap: %s", exc)
    if loc is not None:  # a truncated sitemap's last entry
        entries.append(UrlEntry(loc, priority, image))
    return root_type or None, entries


class SitemapWalk:
    """Async-iterable page URLs from a sitemap, following indexes on the same host.

    The store's hosts are the sitemap URL's host plus wherever it redirected to.
    ``root_ok`` becomes True once the top-level sitemap has been read; ``unread``
    lists the child sitemaps that failed, answered an error status or didn't parse.
    ``follow(child_url)`` decides which child sitemaps of an index are read.
    ``kind`` is the request kind for every sitemap fetched. ``on_entry(sitemap_url,
    entry)`` sees each page entry before its loc is yielded.
    """

    def __init__(
        self,
        session: StoreSession,
        sitemap_url: str,
        follow: Callable[[str], bool] | None = None,
        kind: RequestKind = STORE,
        on_entry: Callable[[str, UrlEntry], None] | None = None,
    ) -> None:
        self.session = session
        self.kind = kind
        self.on_entry = on_entry
        self.sitemap_url = sitemap_url
        self.follow = follow or (lambda url: True)
        self.root_ok = False
        self.unread: list[str] = []
        self.hosts = {hostname(sitemap_url)}
        self._visited: set[str] = set()

    def __aiter__(self) -> AsyncIterator[str]:
        return self._walk(self.sitemap_url, 0)

    async def _walk(self, url: str, depth: int) -> AsyncIterator[str]:
        if url in self._visited or depth > MAX_DEPTH:
            return
        self._visited.add(url)
        response = await self._fetch(url, depth)
        if response is None:
            return
        root, entries = parse_entries(response.body)
        if depth == 0:
            self.hosts.add(hostname(response.url))
            self.root_ok = root is not None
        elif root is None:
            self._failed(url, depth)
        if root == "sitemapindex":
            for entry in entries:
                if hostname(entry.loc) not in self.hosts:
                    logger.info("Skipping off-host child sitemap %s", entry.loc)
                elif self.follow(entry.loc):
                    async for page in self._walk(entry.loc, depth + 1):
                        yield page
        elif root == "urlset":
            for entry in entries:
                if self.on_entry is not None:
                    self.on_entry(url, entry)
                yield entry.loc

    async def _fetch(self, url: str, depth: int) -> Response | None:
        """The sitemap's 2xx response, else None (a failed child sitemap is recorded)."""
        try:
            response = await self.session.get(url, kind=self.kind)
        except RequestFailed as exc:
            logger.info("Sitemap request failed: %s", exc)
        else:
            # None is a skip (robots.txt, or a redirect target already fetched)
            if response is None or response.ok:
                return response
        self._failed(url, depth)
        return None

    def _failed(self, url: str, depth: int) -> None:
        if depth > 0:
            logger.info("Child sitemap unread: %s", url)
            self.unread.append(url)


def iter_locs(
    session: StoreSession,
    sitemap_url: str,
    follow: Callable[[str], bool] | None = None,
    kind: RequestKind = STORE,
    on_entry: Callable[[str, UrlEntry], None] | None = None,
) -> SitemapWalk:
    """Walk a sitemap: ``async for loc in iter_locs(session, url)``."""
    return SitemapWalk(session, sitemap_url, follow, kind, on_entry)
