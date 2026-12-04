"""One ranked URL queue per store for the generic adapter, and the links it reads off pages.

URLs are grouped by shape (first path segment, segment count, what the last segment
looks like, and its extension). Each shape starts from a prior and learns from the
pages it gave in this run, so a sitemap that lists hundreds of category pages before
its products, or a homepage whose links mix both, has its product shape read first.
Paths ending in a multi-word slug and a number (Shopware's ``/{product-name}/{number}``
and ``/{category}/.../{product-name}/{number}``) share one shape per segment count
whatever the first segment, as each product or top category has its own there.
"""

from __future__ import annotations

import re
import urllib.parse
from collections import Counter, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import NamedTuple

from ._utils import canonicalize_url

PRODUCT_SEGMENTS = frozenset(
    {"product", "products", "p", "item", "items", "dp", "produkt", "produit", "producto"}
)
# Zyte's URL-classifier deny list, plus a few more, and German content and legal
# sections seen on Shopware stores (#204)
UNLIKELY_SEGMENTS = frozenset(
    {"account", "cart", "checkout", "login", "register", "wishlist", "blog", "news", "about",
     "contact", "help", "faq", "terms", "privacy", "policies", "pages", "search", "tag",
     "tags", "career", "careers", "jobs", "events", "calendar", "community", "content",
     "legal", "informationen", "produktratgeber", "ratgeber", "karriere", "kontakt", "hilfe",
     "impressum", "datenschutz", "agb"}
)  # fmt: skip
# Segments a listed shape keeps as they are: never a locale, never pooled
KNOWN_SEGMENTS = PRODUCT_SEGMENTS | UNLIKELY_SEGMENTS
PRODUCT_PRIOR = 0.5
UNLIKELY_PRIOR = 0.05
DEFAULT_PRIOR = 0.2
PRIOR_WEIGHT = 2  # how many fetched pages the prior is worth
LINKS_PER_PAGE = 250  # new links queued from one page
MAX_SEGMENTS = 8
MAX_URL_LENGTH = 512
# Query parameters that name a product (OpenCart, osCommerce, SFCC) or a page of a list;
# the rest are facets and tracking, which would make an endless space of one page.
PAGINATION_PARAMS = frozenset({"page", "p", "pg", "start", "offset"})
KEPT_PARAMS = PAGINATION_PARAMS | {"id", "pid", "product_id", "products_id", "sku", "route"}
ASSET_EXTENSIONS = frozenset(
    {"jpg", "jpeg", "png", "gif", "svg", "webp", "avif", "ico", "css", "js", "mjs", "json",
     "xml", "pdf", "zip", "mp4", "webm", "woff", "woff2", "ttf"}
)  # fmt: skip
NOFOLLOW_RELS = frozenset({"nofollow", "sponsored", "ugc"})

_LOCALE = re.compile(r"^[a-z]{2}(?:[-_][a-z]{2})?$", re.I)
# An extension starts with a letter, so a dotted number (Shopware's 1081.44) has none
_EXT = re.compile(r"\.([A-Za-z][A-Za-z0-9]{0,4})$")
_NUM = re.compile(r"^\d+(?:\.\d+)*$")
# A product number, not a page of a category (/shoes/womens-boots/2)
_ID_NUM = re.compile(r"^\d{3,}(?:\.\d+)*$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_HEX = re.compile(r"^[0-9a-f]{8,}$", re.I)
_ID_TOKEN = re.compile(r"^(?:\d{3,}|[A-Za-z]{1,5}\d{3,}[A-Za-z0-9]*)$")
_TOKEN_SPLIT = re.compile(r"[-_]")
_SLUG = re.compile(r"^[\w.-]+$")
_PAGE_SUFFIX = re.compile(r"/page/\d+/?$")
# The first segment of the shape every /.../{multi-word-slug}/{num} path of one
# segment count shares
WILDCARD_FIRST = "{slug}"


class Shape(NamedTuple):
    first: str  # "" for paths of fewer than two segments
    segments: int
    last: str  # empty, num, hex, slug-id, slug or other
    ext: str

    def pattern(self) -> str:
        """The shape as a path for logs and hints, such as ``/sale/*/{slug}``."""
        if not self.segments:
            return "/"
        parts = [self.first] if self.segments > 1 else []
        parts += ["*"] * (self.segments - 2)
        parts.append(f"{{{self.last}}}" + (f".{self.ext}" if self.ext else ""))
        return "/" + "/".join(parts)


def _last_class(segment: str) -> str:
    if _NUM.match(segment):
        return "num"
    if _UUID.match(segment) or (_HEX.match(segment) and any(c.isdigit() for c in segment)):
        return "hex"
    # Any token after the first, since stores such as sweatybetty put the id mid-slug;
    # one token is never slug-id, so /products/p12 and /products/p100 share a shape.
    tokens = _TOKEN_SPLIT.split(segment)
    if len(tokens) >= 2 and any(_ID_TOKEN.match(t) for t in tokens[1:]):
        return "slug-id"
    return "slug" if _SLUG.match(segment) else "other"


def _segments(url: str) -> list[str]:
    """The path's segments, without a leading locale."""
    segments = [s for s in urllib.parse.urlsplit(url).path.split("/") if s]
    lead = segments[0].lower() if segments else ""
    # A listed segment is kept, so /dp/B000123 stays a product shape
    if _LOCALE.match(lead) and lead not in KNOWN_SEGMENTS:
        segments = segments[1:]
    return segments


def first_segment(url: str) -> str:
    """The URL's first path segment after a locale, lowercased: what a shape's
    ``first`` is, before the wildcard pools it."""
    segments = _segments(url)
    return segments[0].lower() if segments else ""


def shape(url: str) -> Shape:
    """The shape of a URL's path. Queries, fragments and a trailing slash are ignored."""
    segments = _segments(url)
    if not segments:
        return Shape("", 0, "empty", "")
    last, ext = segments[-1], ""
    if found := _EXT.search(last):
        ext, last = found.group(1).lower(), last[: found.start()]
    first = segments[0].lower() if len(segments) >= 2 else ""
    last_class = _last_class(last)
    if (
        len(segments) >= 2
        and last_class == "num"
        and first not in KNOWN_SEGMENTS
        and len(_TOKEN_SPLIT.split(segments[-2])) >= 2
        and (len(segments) == 2 or _ID_NUM.match(last))
    ):
        first = WILDCARD_FIRST
    return Shape(first, len(segments), last_class, ext)


def unlikely(s: Shape) -> bool:
    """Whether a shape's first segment names pages that aren't products (a blog, say)."""
    return s.first in UNLIKELY_SEGMENTS


def prior(s: Shape) -> float:
    """How likely a shape is to hold product pages before any of its pages is read."""
    if unlikely(s):
        return UNLIKELY_PRIOR
    if (
        (s.first in PRODUCT_SEGMENTS and s.segments >= 2)
        or s.last == "slug-id"
        or s.first == WILDCARD_FIRST
    ):
        return PRODUCT_PRIOR
    return DEFAULT_PRIOR


@dataclass
class ShapeStats:
    prior: float
    fetched: int = 0
    products: int = 0
    closed: bool = False

    @property
    def score(self) -> float:
        return (PRIOR_WEIGHT * self.prior + self.products) / (PRIOR_WEIGHT + self.fetched)


@dataclass
class Entry:
    url: str
    depth: int = 0  # links from the entry's start, a listed page or the homepage
    listed: bool = False  # from a sitemap (or urls=) rather than a link
    from_sitemap: bool = False  # listed, or reached by links from a listed page
    pagination: bool = False
    seq: int = 0  # set by Frontier.push
    queued: bool = False  # in the frontier's queue, not yet popped
    dropped: bool = False  # its shape was closed while it was queued
    # What the page gave once fetched, and whether it counted as checked: set by the
    # reader, so a page a link reached first can be counted as listed later
    outcome: tuple[str | int, bool] | None = None


class Frontier:
    """A store's queue of URLs to fetch, each queued at most once.

    Ranked, it pops the head of the open shape with the best score, ties going to the
    earliest queued. Unranked, it pops in the order URLs were pushed and keeps no stats.
    """

    def __init__(self, ranked: bool = True) -> None:
        self.ranked = ranked
        self.seen: dict[str, Entry] = {}  # canonicalize_url key -> entry
        # The seen keys with their path casefolded, as many as share each: a link
        # differing from a seen URL only by case is the same page (lurch.de)
        self._folded: Counter[str] = Counter()
        self.stats: dict[Shape, ShapeStats] = {}
        self.queued_listed = 0
        self.queued_found = 0
        self.dropped_listed = 0  # by close() and close_first()
        self._queues: dict[Shape | None, deque[Entry]] = {}
        self._seq = 0
        # Wildcard shapes' first segments closed by close_first()
        self._closed_firsts: set[tuple[Shape, str]] = set()

    def __len__(self) -> int:
        return self.queued_listed + self.queued_found

    def _stats(self, s: Shape) -> ShapeStats:
        if (stats := self.stats.get(s)) is None:
            stats = self.stats[s] = ShapeStats(prior(s))
        return stats

    def push(self, entry: Entry) -> bool:
        """Queue an entry; False if its URL was seen already or its shape is closed."""
        try:
            key = canonicalize_url(entry.url)
        except ValueError:  # e.g. "http://[::1"
            return False
        folded = fold_path(key)
        if key in self.seen or (not entry.listed and folded in self._folded):
            return False
        group: Shape | None = None
        if self.ranked:
            group = shape(entry.url)
            if self._stats(group).closed or self.first_closed(entry.url, group):
                return False
        entry.seq = self._seq
        self._seq += 1
        self.seen[key] = entry
        self._folded[folded] += 1
        self._queues.setdefault(group, deque()).append(entry)
        entry.queued = True
        self._count(entry, 1)
        return True

    def known(self, url: str) -> bool:
        """Whether ``url`` was queued already, or can't be (it doesn't parse)."""
        try:
            return canonicalize_url(url) in self.seen
        except ValueError:
            return True

    def _count(self, entry: Entry, n: int) -> None:
        if entry.listed:
            self.queued_listed += n
        else:
            self.queued_found += n

    def pop(self) -> Entry | None:
        if not self._queues:
            return None
        group = min(self._queues, key=self._rank) if self.ranked else None
        queue = self._queues[group]
        entry = queue.popleft()
        if not queue:
            del self._queues[group]
        entry.queued = False
        self._count(entry, -1)
        return entry

    def _rank(self, group: Shape | None) -> tuple[float, int]:
        assert group is not None
        return -self.stats[group].score, self._queues[group][0].seq

    def record(self, s: Shape, product: bool) -> ShapeStats:
        """Count a fetched page of shape ``s``, and whether it gave a Product."""
        stats = self._stats(s)
        stats.fetched += 1
        stats.products += product
        return stats

    def close(self, s: Shape) -> int:
        """Stop reading a shape: drop its queue and refuse it from now on.

        Returns how many queued URLs were dropped; ``dropped_listed`` keeps the
        total of listed ones.
        """
        self._stats(s).closed = True
        queue = self._queues.pop(s, deque())
        for entry in queue:
            entry.queued = False
            entry.dropped = True
            self._count(entry, -1)
            self.dropped_listed += entry.listed
        return len(queue)

    def close_first(self, s: Shape, first: str) -> int:
        """Stop reading one first segment of a wildcard shape: drop its queued URLs
        and refuse it from now on, leaving the shape's other segments open.

        Returns how many queued URLs were dropped, counting the listed ones in
        ``dropped_listed`` as ``close`` does.
        """
        self._closed_firsts.add((s, first))
        queue = self._queues.get(s)
        if queue is None:
            return 0
        kept: deque[Entry] = deque()
        dropped = 0
        for entry in queue:
            if first_segment(entry.url) != first:
                kept.append(entry)
                continue
            entry.queued = False
            entry.dropped = True
            self._count(entry, -1)
            self.dropped_listed += entry.listed
            dropped += 1
        if kept:
            self._queues[s] = kept
        else:
            del self._queues[s]
        return dropped

    def first_closed(self, url: str, s: Shape | None = None) -> bool:
        """Whether ``url``'s first segment was closed inside its wildcard shape."""
        s = shape(url) if s is None else s
        return s.first == WILDCARD_FIRST and (s, first_segment(url)) in self._closed_firsts

    def listed_by_shape(self) -> Counter[Shape]:
        """The queued listed URLs per shape (ranked only)."""
        counts: Counter[Shape] = Counter()
        for group, queue in self._queues.items():
            if group is not None and (n := sum(e.listed for e in queue)):
                counts[group] = n
        return counts

    def promote(self, entry: Entry) -> None:
        """Make an entry a link queued (or fetched) a listed one, as the sitemap
        lists it too: it then counts as a listed page from its start."""
        if entry.queued:
            self.queued_found -= 1
            self.queued_listed += 1
        entry.listed = entry.from_sitemap = True
        entry.depth = 0
        entry.pagination = False

    def drop_found(self) -> int:
        """Drop every queued entry that isn't listed, and forget their URLs, so the
        sitemap can still queue them; returns how many were dropped."""
        dropped = 0
        for group, queue in list(self._queues.items()):
            kept = deque(e for e in queue if e.listed)
            for entry in queue:
                if not entry.listed:
                    entry.queued = False
                    self._count(entry, -1)
                    self._forget(entry.url)
                    dropped += 1
            if kept:
                self._queues[group] = kept
            else:
                del self._queues[group]
        return dropped

    def _forget(self, url: str) -> None:
        key = canonicalize_url(url)
        del self.seen[key]
        folded = fold_path(key)
        self._folded[folded] -= 1
        if not self._folded[folded]:
            del self._folded[folded]


def fold_path(url: str) -> str:
    """The URL with its path casefolded."""
    parts = urllib.parse.urlsplit(url)
    return parts._replace(path=parts.path.casefold()).geturl()


def _keep_params(url: str, keep: Callable[[str], bool]) -> str:
    parts = urllib.parse.urlsplit(url)
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query = urllib.parse.urlencode([(k, v) for k, v in pairs if keep(k.lower())])
    return canonicalize_url(parts._replace(query=query).geturl())


def trim_query(url: str) -> str:
    """The URL canonicalized, keeping only query parameters that name a product or page."""
    return _keep_params(url, KEPT_PARAMS.__contains__)


def _unpaged(url: str) -> str:
    """A trimmed URL without its pagination parameters or a trailing /page/{n}."""
    trimmed = _keep_params(url, lambda k: k not in PAGINATION_PARAMS)
    parts = urllib.parse.urlsplit(trimmed)
    return parts._replace(path=_PAGE_SUFFIX.sub("", parts.path) or "/").geturl()


class _Done(Exception):
    pass


class _LinkReader(HTMLParser):
    def __init__(self, url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base = url
        self.page = trim_query(url)
        self.unpaged = _unpaged(self.page)
        self.found: dict[str, bool] = {}
        self.nofollow = False
        self._base_set = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in ("a", "link", "base", "meta"):
            return
        values = {k: v or "" for k, v in attrs}
        if tag == "meta":
            self._meta(values)
        elif tag == "base":
            self._base(values)
        else:
            self._link(tag, values)

    def _meta(self, values: dict[str, str]) -> None:
        if values.get("name", "").lower() != "robots":
            return
        if set(re.split(r"[\s,]+", values.get("content", "").lower())) & {"nofollow", "none"}:
            self.nofollow = True
            raise _Done

    def _base(self, values: dict[str, str]) -> None:
        if not self._base_set and "href" in values:
            self._base_set = True
            self.base = _join(self.base, values["href"]) or self.base

    def _link(self, tag: str, values: dict[str, str]) -> None:
        rel = set(values.get("rel", "").lower().split())
        if "href" not in values or rel & NOFOLLOW_RELS or (tag == "link" and "next" not in rel):
            return
        self._add(values["href"], bool(rel & {"next", "prev"}))

    def _add(self, href: str, paged: bool) -> None:
        url = _join(self.base, href)
        if url is None or not _followable(url):
            return
        trimmed = trim_query(url)
        if trimmed == self.page or trimmed in self.found:
            return
        self.found[trimmed] = paged or _unpaged(trimmed) == self.unpaged


def _join(base: str, href: str) -> str | None:
    try:
        url, _ = urllib.parse.urldefrag(urllib.parse.urljoin(base, href.strip()))
    except ValueError:  # e.g. an unclosed IPv6 host
        return None
    return url


def _followable(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or len(url) > MAX_URL_LENGTH:
        return False
    segments = [s for s in parts.path.split("/") if s]
    if len(segments) > MAX_SEGMENTS:
        return False
    # A segment repeated more than twice is usually a relative link resolved into a loop
    if segments and max(Counter(segments).values()) > 2:
        return False
    ext = _EXT.search(segments[-1]) if segments else None
    return not (ext and ext.group(1).lower() in ASSET_EXTENSIONS)


def extract_links(page: str, base: str, headers: Mapping[str, str]) -> list[tuple[str, bool]]:
    """The followable links on an HTML page, resolved against ``base`` (the response
    URL), as (trimmed URL, is pagination) pairs in document order.

    Reads ``<a href>`` and ``<link rel="next">`` and honors ``<base href>``. A page with
    ``<meta name="robots">`` or an ``X-Robots-Tag`` header saying ``nofollow`` (or
    ``none``) gives no links; links marked ``rel`` nofollow, sponsored or ugc are
    skipped. Queries are cut to :data:`KEPT_PARAMS`, and each link is given once.
    Site filtering and the :data:`LINKS_PER_PAGE` cap are left to the caller.
    """
    # Fetchers lowercase header names
    if re.search(r"\b(?:nofollow|none)\b", headers.get("x-robots-tag", ""), re.I):
        return []
    reader = _LinkReader(base)
    try:
        reader.feed(page)
        reader.close()
    except _Done:
        pass
    return [] if reader.nofollow else list(reader.found.items())
