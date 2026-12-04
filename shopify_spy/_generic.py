"""The generic platform: schema.org Product JSON-LD (or microdata) on the product
pages that the store's sitemaps list, or that same-site links lead to.

The listed pages go into one queue ranked by URL shape (``_frontier``), so a sitemap
that lists many category pages before its products has its products read first. A
page without a Product queues its links, and the homepage is queued for its links
when the sitemaps give nothing (or there are none), so a store without a usable
sitemap is read by following links; it is then never complete. A product is
emitted once, keyed by its group ID, SKU, GTIN or MPN, else its URL. A
store whose pages have no Product data (it renders products in the browser, say)
raises GenericError after ``PROBE_PAGES`` pages, so it reports ``error`` with the
reason rather than ``empty``; ``ctx.no_item_reason`` holds that reason for the
runner in case ``--bail`` stops the store first. A store that stops giving new
items gets one more chance once, from the homepage's links and those its product
pages held back, then ends after ``DRY_PAGES`` more pages, partial, with
``ctx.stop_note`` saying how many listed pages went unread; when only unlikely
products (a blog, say) are left, it ends complete. A store that refuses its pages
ends at once: at a bot-check page (``_policy.is_challenge``), or after
``SAME_ANSWER_PAGES`` pages in a row answer the same non-2xx status with the same
body.

``read_pages`` is the same flow for another platform's adapter: it can read only the
pages a ``keep`` test accepts and label the items with that platform and a ``source``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import urllib.parse
from collections import Counter
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from shopify_spy import _jsonld as jsonld
from shopify_spy import _magento as magento
from shopify_spy import _sitemap as sitemap
from shopify_spy._fetch import Response
from shopify_spy._frontier import (
    LINKS_PER_PAGE,
    PRODUCT_PRIOR,
    WILDCARD_FIRST,
    Entry,
    Frontier,
    Shape,
    ShapeStats,
    extract_links,
    first_segment,
    fold_path,
    prior,
    shape,
    trim_query,
    unlikely,
)
from shopify_spy._policy import challenge_kind, challenge_name, is_challenge
from shopify_spy._session import (
    FALLBACK,
    STORE,
    Emit,
    RequestFailed,
    RequestKind,
    StoreContext,
    StoreStats,
    plural,
)
from shopify_spy._utils import canonicalize_url, hostname
from shopify_spy._woocommerce import FETCH_CONCURRENCY, GONE, _site, moved_away

__all__ = ["GenericError", "read_pages", "run"]

logger = logging.getLogger("shopify_spy")

SITEMAP_PATHS = ("/sitemap.xml", "/sitemap_index.xml", "/xmlsitemap.php")
PROBE_PAGES = 50  # pages back without an item, before the first, that end the store
HINT_AFTER = 5  # pages back without an item, before the first, that start the hint probe
DRY_PAGES = 100  # pages back without a new item, after the first, that end the store
# Pages in a row that answer the same non-2xx status with the same body (an unknown
# block page, say) that end the store; a gone page (404, 410) is never one (#186)
SAME_ANSWER_PAGES = 10
DEAD_AFTER = 12  # pages of one URL shape without a Product that drop the shape
READ_AHEAD = 5000  # listed URLs queued ahead of the fetches, to rank across sitemaps
MAX_LINK_DEPTH = 3  # links from a listed page or the homepage; pagination doesn't count
MAX_LINK_PAGES = 1000  # link-found pages without a Product before links stop being followed
# Distinct product names one identifier (a SKU, say) may carry before it's taken for a
# theme's filler value and no longer dedupes; room for a product in nine languages
IDENTITY_NAMES = 10
_PLACEHOLDERS = frozenset(
    {"", "null", "none", "n/a", "na", "undefined", "-", "does not apply", "not applicable"}
)
# WordPress taxonomy sitemaps (Yoast's and Rank Math's product_cat-sitemap.xml, core's
# wp-sitemap-taxonomies-product_cat-1.xml) list category, tag and brand pages
_TAXONOMY_FRAGMENTS = (
    "product_cat",
    "product-cat",
    "product_tag",
    "product-tag",
    "product_brand",
    "product-brand",
    "taxonom",
)


def _identity_key(node: dict[str, Any]) -> str | None:
    """Which product a node is, across the locale, variant and parent pages that
    repeat it: a group's ``productGroupID``, else its ``sku``, GTIN or ``mpn``.
    None without one, or with only a placeholder (blank, ``n/a``, zeros, the
    brand's name)."""
    brands = jsonld.brand_names(node)

    def value(key: str) -> str | None:
        found = (jsonld.text(node.get(key)) or "").strip()
        folded = found.casefold()
        if folded in _PLACEHOLDERS or not found.strip("0") or folded in brands:
            return None
        return found

    if jsonld.is_group(node) and (found := value("productGroupID")):
        return f"group:{found}"
    if found := value("sku"):
        return f"sku:{found}"
    if found := next(filter(None, map(value, jsonld.GTINS)), None):
        return f"gtin:{found}"
    if found := value("mpn"):
        return f"mpn:{found}"
    return None


class GenericError(Exception):
    """The store's sitemaps listed pages, but none gave a schema.org Product; no
    sitemap could be found; or the sitemaps to read for pages couldn't be read."""


async def run(ctx: StoreContext, emit: Emit) -> bool:
    """Emit an item for every listed page with schema.org Product data; return
    whether the listing was read to the end and every page was fetched."""
    return await read_pages(ctx, emit)


async def read_pages(
    ctx: StoreContext,
    emit: Emit,
    *,
    platform: str = "generic",
    source: str | None = None,
    keep: Callable[[str], bool] | None = None,
    product_shape: str | None = None,
    listing: _Listing | None = None,
    urls: list[str] | None = None,
    reason_prefix: str | None = None,
    hint: bool = True,
    homepage_read: bool = False,
) -> bool:
    """``run`` for any platform: items get ``platform`` and, when given, ``source``.

    With ``keep``, only the listed pages it accepts are fetched, and a sitemap that
    lists pages but none it accepts raises GenericError naming ``product_shape``,
    the URL shape ``keep`` looks for (a filter that misses the store's product
    URLs would otherwise look like an empty store). Every page ``keep`` accepts is
    a product page, so one without a Product makes the store incomplete.

    A caller that already drained ``listing`` passes the pages to read as ``urls``
    (walking the sitemaps again would find them all deduped); ``keep`` then only
    marks them as product pages. With ``urls`` and no item, it raises GenericError
    (the caller read the listing, and the pages' 2xx would make diagnose() say
    empty) unless no URL could be checked and the listing gives no reason, which
    returns ``listing.complete`` as an empty store. ``reason_prefix`` starts the
    reason the store has no item, both the raised one and ``ctx.no_item_reason``.
    Without ``hint``, a store without an item isn't probed for another platform
    (the caller knows the platform). ``homepage_read`` says the caller already read
    the homepage, so a stalled run doesn't request it again for its links.
    """
    if keep is not None and product_shape is None:
        raise ValueError("read_pages needs product_shape with keep")
    if urls is not None and not urls:
        raise ValueError("read_pages needs at least one URL in urls")
    if listing is None:
        listing = _Listing(ctx, keep)
    pages = _Pages(
        ctx,
        emit,
        listing,
        platform=platform,
        source=source,
        urls=urls,
        products_only=keep is not None,
        reason_prefix=reason_prefix,
        hint=hint,
        homepage_read=homepage_read,
    )
    await pages.run()
    if pages.emitted:
        return listing.complete and not pages.failed and not pages.link_walk
    if urls is None and not listing.roots:
        await pages.probe_others()
        if (reason := _no_sitemap_reason(ctx, listing, pages)) is not None:
            raise GenericError(reason)
        return False  # diagnose() reports the sitemaps' 404, 403 or robots.txt
    if pages.counts.checked == 0 and pages.refusal is None:
        return await _nothing_checked(listing, pages, product_shape)
    await pages.probe_others()
    reason = f"{pages.reason()}; {pages.stopped_by()}"
    if pages.home_seeded:
        reason = f"{reason}; {pages.link_reason()}"
    raise GenericError(reason)


async def _nothing_checked(listing: _Listing, pages: _Pages, product_shape: str | None) -> bool:
    """``read_pages``' result when no listed page was checked: raise GenericError
    when the listing or the homepage's links show the store has pages, else return
    ``listing.complete`` as an empty store."""
    if (reason := listing.no_page_reason(product_shape)) is not None:
        await pages.probe_others()
        raise GenericError(reason)
    if pages.linked_ok:
        # The homepage's links led to pages that answered without a Product:
        # the store has pages, so an error, not an empty store
        await pages.probe_others()
        raise GenericError(f"no page listed ({', '.join(listing.roots)}); {pages.link_reason()}")
    return listing.complete  # no on-site page listed, nor any linked: empty


def _no_sitemap_reason(ctx: StoreContext, listing: _Listing, pages: _Pages) -> str | None:
    """The error for a store with no sitemap read and no item, or None to let
    diagnose() report the sitemaps' statuses.

    A 2xx from the walk is a counted success, which diagnose() would report as
    empty. The homepage alone isn't counted, so a robots.txt block on the sitemaps
    stands; a sitemap 404 doesn't, as the store answered.
    """
    # Only the robots.txt blocks before the walk: links to /cart or /account that
    # robots.txt disallows aren't the sitemaps being blocked
    blocked = pages.robots_before_walk
    if blocked is None:
        blocked = ctx.session.stats.robots_disallowed
    home_only = pages.found_counts.no_product and not blocked
    if not (listing.answered or pages.linked_ok or home_only):
        return None
    reason = f"no sitemap found at {', '.join(listing.tried)}"
    return f"{reason}; {pages.link_reason()}" if pages.home_seeded else reason


def _is_product_sitemap(url: str) -> bool:
    """Whether a sitemap's file name or query names products, and it isn't a
    taxonomy's (categories, tags, brands)."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    name = parts.path.rsplit("/", 1)[-1].lower()
    if any(fragment in name for fragment in _TAXONOMY_FRAGMENTS):
        return False
    return "product" in name or "product" in parts.query.lower()


def _prefer_products(urls: list[str]) -> list[str]:
    """The product sitemaps among ``urls`` if there are any, else all of them."""
    products = [url for url in urls if _is_product_sitemap(url)]
    return products or urls


@dataclass
class _Sitemap:
    url: str  # where it was read, past redirects
    root: str  # "urlset" or "sitemapindex"
    entries: list[sitemap.UrlEntry]

    @property
    def locs(self) -> list[str]:
        return [entry.loc for entry in self.entries]


class _Listing:
    """Page URLs from the store's sitemaps, on the store's site.

    ``paths`` are the well-known sitemaps tried, in order, when robots.txt names
    none; ``choose`` picks which top-level urlsets and index children to read
    (by default the product sitemaps, if any). ``source_of`` maps each yielded loc
    to the sitemap that listed it.

    ``roots`` are the top-level sitemaps that parsed; ``answered`` is whether any
    candidate answered 2xx; ``complete`` becomes True once every sitemap chosen for
    pages was readable and no off-site URL among them was left out; ``unread``
    lists those that weren't readable; ``filtered`` counts the page locs that
    ``keep`` turned down. ``on_entry(sitemap_url, entry)`` sees each page entry
    of the sitemaps read for pages.

    A sitemap on another host that the store's robots.txt or sitemap index refers
    to is read only when nothing on the store's site serves: no robots.txt
    sitemap or well-known path parses, or no chosen index child is on the site.
    Only its on-site pages are yielded, and its host never joins the site.
    ``skipped`` lists the ones left unread because an on-site one served.
    """

    def __init__(
        self,
        ctx: StoreContext,
        keep: Callable[[str], bool] | None = None,
        *,
        paths: tuple[str, ...] = SITEMAP_PATHS,
        choose: Callable[[list[str]], list[str]] = _prefer_products,
        on_entry: Callable[[str, sitemap.UrlEntry], None] | None = None,
    ) -> None:
        self.ctx = ctx
        self.on_entry = on_entry
        self.keep = keep
        self.paths = paths
        self.choose = choose
        self.source_of: dict[str, str] = {}
        self.filtered = 0
        self.sites = {_site(hostname(ctx.url))}
        self.roots: list[str] = []
        self.tried: list[str] = []
        self.answered = False
        self.complete = False
        self._dropped = 0
        self.unread: list[str] = []  # chosen sitemaps that couldn't be read
        self.skipped: list[str] = []  # sitemaps on another host left unread

    def no_page_reason(self, product_shape: str | None) -> str | None:
        """Why the sitemaps that answered gave no page to read, once drained: some
        couldn't be read, or ``keep`` turned every page down; None if neither (the
        store is empty).

        Callers raise it rather than return False, which diagnose() would report
        as empty: the sitemap's 2xx is a success.
        """
        if self.unread:
            return f"no page listed; unreadable sitemaps: {', '.join(self.unread)}"
        if self.filtered:
            return (
                f"no product page ({product_shape}) among the {self.filtered} pages "
                f"listed ({', '.join(self.roots)})"
            )
        return None

    def contains(self, url: str) -> bool:
        """Whether ``url`` is on the store's site, counting nothing."""
        return _site(hostname(url)) in self.sites

    def _on_site(self, url: str) -> bool:
        if self.contains(url):
            return True
        self._dropped += 1
        return False

    def _wanted(self, url: str) -> bool:
        """Whether to yield a page loc: ``keep`` accepts it and it's on the site."""
        # keep is tested first, so an off-site page that wouldn't be read anyway
        # doesn't make the listing incomplete
        if self.keep is not None and not self.keep(url):
            self.filtered += 1
            return False
        return self._on_site(url)

    async def locs(self) -> AsyncIterator[str]:
        found, missing = await self._top_level()
        read = {doc.url: doc for doc in found if doc.root == "urlset"}
        # Products are chosen before the off-site and unread ones are counted, so a
        # sitemap that wouldn't have been read doesn't make the listing incomplete
        chosen = self.choose(self._sources(found) + missing)
        # Every source was referred to by the store's host (its robots.txt or an
        # index read from it), so one on another host is read when none is local
        local = any(self.contains(c) for c in chosen if c not in missing)
        for source in chosen:
            if source in missing:
                self.unread.append(source)
            elif local and not self.contains(source):
                self._dropped += 1  # left out, as an off-site page is
                self._skip(source)
            else:
                async for loc in self._wanted_locs(source, read):
                    yield loc
        if self._dropped:
            logger.info("Sitemaps listed %d off-site links", self._dropped)
        self.complete = bool(found) and not self.unread and not self._dropped

    async def _wanted_locs(self, source: str, read: dict[str, _Sitemap]) -> AsyncIterator[str]:
        """The page locs of ``source`` that ``_wanted`` accepts, recording the source."""
        async for loc in self._source_locs(source, read):
            if self._wanted(loc):
                self.source_of.setdefault(loc, source)
                yield loc

    def _sources(self, found: list[_Sitemap]) -> list[str]:
        """The sitemaps to choose product sitemaps from: the top-level urlsets and
        the indexes' children, together, without repeats."""
        sources: list[str] = []
        for doc in found:
            sources += [doc.url] if doc.root == "urlset" else doc.locs
        # A child several indexes list is fetched once; a second walk of it would be
        # deduped by the session and count as unreadable
        return list(dict.fromkeys(sources))

    async def _source_locs(self, source: str, read: dict[str, _Sitemap]) -> AsyncIterator[str]:
        """A sitemap's locs, from ``read`` if it was already fetched."""
        if source in read:
            for entry in read[source].entries:
                if self.on_entry is not None:
                    self.on_entry(source, entry)
                yield entry.loc
            return
        # A sitemap on another host doesn't make its hosts the store's
        on_site = self.contains(source)
        walk = sitemap.iter_locs(self.ctx.session, source, on_entry=self.on_entry)
        async for loc in walk:
            if on_site:
                self.sites |= {_site(host) for host in walk.hosts}
            yield loc
        if not walk.root_ok:
            self.unread.append(source)

    async def _top_level(self) -> tuple[list[_Sitemap], list[str]]:
        """The robots.txt-listed sitemaps that parse, else the first well-known one,
        else the robots.txt-listed ones on another host that parse; and the
        robots.txt-listed ones read that didn't."""
        on_site, cross_host = await self._robots_sitemaps()
        found, unread = await self._read_all(on_site)
        if found and unread:
            logger.info("Some robots.txt sitemaps were unreadable for %s", self.ctx.url)
        if not found:
            for path in self.paths:
                if (doc := await self._read(f"{self.ctx.url}{path}")) is not None:
                    found = [doc]
                    break
        if found:
            self._skip(*cross_host)
            return found, unread
        found, more = await self._read_all(cross_host)
        return found, unread + more

    async def _read_all(self, urls: list[str]) -> tuple[list[_Sitemap], list[str]]:
        """The sitemaps among ``urls`` that parse, and those that didn't."""
        found: list[_Sitemap] = []
        unread: list[str] = []
        for url in urls:
            if (doc := await self._read(url)) is None:
                unread.append(url)
            else:
                found.append(doc)
        return found, unread

    def _skip(self, *urls: str) -> None:
        for url in urls:
            self.skipped.append(url)
            logger.info(
                "Not reading sitemap %s on another host: %s serves the store's own",
                url,
                self.ctx.url,
            )

    async def _robots_sitemaps(self) -> tuple[list[str], list[str]]:
        """The ``Sitemap:`` URLs in robots.txt, in order, without repeats: those on
        the store's site, and those on another host."""
        session = self.ctx.session
        robots_url = f"{self.ctx.url}/robots.txt"
        rules = await session.registry.robots(self.ctx.url, session)
        on_site: list[str] = []
        cross_host: list[str] = []
        for value in rules.sitemaps:
            try:
                url = urllib.parse.urljoin(robots_url, value)
            except ValueError:
                continue
            group = on_site if self.contains(url) else cross_host
            if url not in group:
                group.append(url)
        return on_site, cross_host

    async def _read(self, url: str) -> _Sitemap | None:
        on_site = self.contains(url)
        self.tried.append(url)
        try:
            response = await self.ctx.session.get(url)
        except RequestFailed as exc:
            logger.info("Sitemap request failed: %s", exc)
            return None
        if response is None or not response.ok:
            return None
        self.answered = True
        root, entries = sitemap.parse_entries(response.body)
        if root is None:
            logger.info("Not a sitemap: %s", response.url)
            return None
        # A redirect from an on-site sitemap extends the site; one on another host doesn't
        if on_site:
            self.sites.add(_site(hostname(response.url)))
        self.roots.append(response.url)
        return _Sitemap(response.url, root, entries)


@dataclass
class _Counts:
    """Pages that came back without an item, by outcome."""

    checked: int = 0
    no_product: int = 0
    skipped: int = 0  # robots.txt-disallowed, or a redirect to a page already fetched
    robots: int = 0  # the robots.txt-disallowed among ``skipped``
    failed: int = 0  # no response after retries
    moved: int = 0  # product pages without a Product that redirected to another path
    challenged: int = 0  # bot-check pages, whatever their status
    statuses: Counter[int] = field(default_factory=Counter)

    def add(self, outcome: str | int, checked: bool, n: int = 1) -> None:
        """Count a page's outcome (``n`` -1 takes it back)."""
        self.checked += n * checked
        if isinstance(outcome, int):
            self.statuses[outcome] += n
            if n < 0:
                self.statuses = +self.statuses
        elif outcome == "failed":
            self.failed += n
        elif outcome == "moved":
            self.moved += n
        elif outcome == "challenge":
            self.challenged += n
        elif outcome in ("no_product", "missed"):
            self.no_product += n
        elif outcome in ("robots", "skipped"):
            self.skipped += n
            self.robots += n * (outcome == "robots")

    def outcomes(self, *, duplicates: bool = True) -> list[str]:
        """The outcomes as phrases; without ``duplicates``, leaving out the pages that
        redirected to a page already fetched, which lost nothing."""
        outcomes = [f"{n} answered {status}" for status, n in sorted(self.statuses.items())]
        if self.challenged:
            outcomes.append(f"{self.challenged} answered with a bot-check page")
        if self.failed:
            outcomes.append(f"{self.failed} failed to respond")
        if self.robots:
            outcomes.append(f"{self.robots} disallowed by robots.txt")
        if duplicates and self.skipped > self.robots:
            outcomes.append(f"{self.skipped - self.robots} redirected to a page already fetched")
        if self.moved:
            outcomes.append(f"{self.moved} redirected elsewhere")
        return outcomes

    @property
    def gaps(self) -> int:
        """Listed product pages that gave no item and weren't a duplicate redirect."""
        return (
            sum(self.statuses.values())
            + self.failed
            + self.robots
            + self.moved
            + self.challenged
            + self.no_product
        )


def listed_pages_note(counts: _Counts, items: int) -> str | None:
    """The note for listed product pages that gave no item, out of those that gave an
    item or a gap; None without a gap."""
    if not (gaps := counts.gaps):
        return None
    outcomes = counts.outcomes(duplicates=False)
    if counts.no_product:
        outcomes.append(f"{counts.no_product} without Product data")
    return f"{gaps} of {gaps + items} listed product pages gave no item: {', '.join(outcomes)}"


def failed_pages_note(counts: _Counts) -> str | None:
    """The note for listed pages that answered an error status other than gone, or
    failed to respond, with the gone pages beside them; None when none did. A
    bot-check page isn't counted: it stops the pages, and the refusal's note says so."""
    bad = sorted((s, n) for s, n in counts.statuses.items() if s not in GONE)
    gone = sorted((s, n) for s, n in counts.statuses.items() if s in GONE)
    parts = [f"{n} answered {s}" for s, n in bad]
    if counts.failed:
        parts.append(f"{counts.failed} failed to respond")
    if not parts:
        return None
    total = sum(n for _, n in bad) + counts.failed
    note = f"{plural(total, 'listed page')} failed: {', '.join(parts)}"
    if not gone:
        return note
    return f"{note}; {', '.join(f'{n} answered {s}' for s, n in gone)}"


def _fails(outcome: str | int) -> bool:
    """Whether a listed page's outcome makes the store incomplete: no response, an
    error status other than gone, a bot-check page, or a product page without a
    Product."""
    if isinstance(outcome, int):
        return outcome not in GONE
    return outcome in ("failed", "missed", "challenge")


def _is_html(response: Response) -> bool:
    content_type = response.headers.get("content-type", "")
    return "html" in content_type.lower() or response.body.lstrip()[:1] == b"<"


class _Pages:
    """Fetches the listed pages, and the pages linked from them, from a ranked queue
    and emits their Products.

    Pages are queued by URL shape and fetched best shape first (see ``_frontier``).
    A shape is dropped after ``DEAD_AFTER`` 2xx pages without a Product; the
    pages stop after ``PROBE_PAGES`` fetched pages without an item before the
    first, or ``DRY_PAGES`` fetched pages without a new item after it, and at once
    at a refusal (``refusal``). Only pages that cost a request count toward those
    limits, so a robots.txt-disallowed URL or one already fetched as a redirect
    target moves none of them.

    A page without a Product gives its same-site links, up to ``MAX_LINK_DEPTH``
    links from a listed page or the homepage, which is queued too once the listing
    gives nothing (``_maybe_seed``). A product page holds its links back instead:
    only when a drought would end the store with likely products still listed are
    they queued, those of a shape that gave a product, with the homepage
    (``_late_seed``), once. Link-found pages report in ``found_counts``, apart from
    the listed pages' ``counts``, and never make the store incomplete: the sitemap
    decides that, and a store read only through the homepage's links is never
    complete (``link_walk``).

    Given ``urls``, it reads those instead of the listing's locs (a caller that
    already drained the listing); the listing then only names the sitemaps in
    ``reason()``.

    With ``products_only``, every page read is a product page, so one that answers
    without a Product is a missed product. Otherwise it may be one of the other
    pages a generic store's sitemaps list (categories, blog posts), and isn't.
    Under ``products_only`` the queue keeps listing order, and no shape is dropped,
    no drought stops the pages and no link is followed: each kept page is a
    product, and the listing bounds the requests.
    """

    def __init__(
        self,
        ctx: StoreContext,
        emit: Emit,
        listing: _Listing,
        *,
        platform: str = "generic",
        source: str | None = None,
        urls: list[str] | None = None,
        products_only: bool = False,
        reason_prefix: str | None = None,
        hint: bool = True,
        homepage_read: bool = False,
    ) -> None:
        self.ctx = ctx
        self.homepage_read = homepage_read
        self.hint = hint
        self.products_only = products_only
        self.reason_prefix = reason_prefix
        self._emit = emit
        self.listing = listing
        self.urls = urls
        self.platform = platform
        self.source = source
        self.counts = _Counts()  # listed pages
        # The listed pages counted as no_product in ``counts``, per URL shape
        self._blank_shapes: Counter[Shape] = Counter()
        # A likely-product shape (or one segment of the wildcard) was dropped
        self._likely_dropped = False
        self.found_counts = _Counts()  # pages found by links, the homepage included
        self.emitted = False
        self.sitemap_items = False  # an item came from a listed page or its links
        self.linked_items = 0  # items from pages reached by a link, the sitemap left out
        self.failed = False  # a page that should have been read wasn't
        self.capped = False  # stopped at PROBE_PAGES rather than the listing's end
        self.drought = False  # stopped after DRY_PAGES pages without a new item
        # Why the pages stopped at a refusal: a bot-check page, or SAME_ANSWER_PAGES
        # pages in a row with the same non-2xx answer
        self.refusal: str | None = None
        self._last_answer: tuple[int, int] | None = None  # status and body hash
        self._same_answers = 0  # pages in a row that gave it
        # Fetches still waiting for their page, which a refusal cancels
        self._unanswered: set[asyncio.Task[None]] = set()
        # Pages whose fetch a refusal cancelled, listed and found
        self._cancelled_listed = 0
        self._cancelled_found = 0
        self.frontier = Frontier(ranked=not products_only)
        self.following = not products_only  # links are still queued
        self.links_dry = False  # link following ended by a drought among found pages
        self.fetched = 0  # pages that cost a request
        self.listed_items = 0  # listed pages that gave an item
        self.dry_fetched = 0  # of those, before the first item
        self.since_new = 0  # of those, since the last new item
        self.found_pages = 0  # link-found pages fetched without a Product
        self.linked_ok = 0  # of those, the 2xx ones other than the homepage
        self.closed: list[str] = []  # patterns of the dropped shapes
        # Per real first segment of a wildcard shape (/{slug}/{num}), its pages
        self._wild_firsts: dict[tuple[Shape, str], ShapeStats] = {}
        # Per wildcard shape, its segments that gave a page without a Product
        self._wild_dead: Counter[Shape] = Counter()
        # Listed pages lost to a whole wildcard shape's drop, which pools many first
        # segments and so may still hold products
        self._wild_dropped = 0
        self.listing_done = False
        self.home_seeded = False
        self.late_seeded = False  # the homepage and held links were queued at a drought
        # Product pages' links held back for the late seed: URL to depth, from_sitemap
        self._held: dict[str, tuple[int, bool]] = {}
        self.robots_before_walk: int | None = None  # the store's robots.txt skips then
        self._home: Entry | None = None  # the seeded homepage, once queued
        self._drought_note = ""
        self._keys: set[str] = set()  # new-item keys emitted: URL keys and identifiers
        # Distinct names seen per identifier, and the identifiers retired for naming
        # IDENTITY_NAMES products (a theme's filler SKU), which key by URL instead
        self._ident_names: dict[str, set[str]] = {}
        self._retired: set[str] = set()
        self._refused: set[str] = set()  # listed URLs of a dropped shape, read after it
        self._limiter = asyncio.Semaphore(FETCH_CONCURRENCY)
        self._fetches: set[asyncio.Task[None]] = set()
        self._probe: asyncio.Task[None] | None = None
        self._tg: asyncio.TaskGroup | None = None
        self._locs_iter: AsyncIterator[str] | None = None

    @property
    def link_walk(self) -> bool:
        """Whether every item came from the homepage's links, not the sitemap's pages."""
        return self.emitted and not self.sitemap_items

    async def run(self) -> None:
        async with (
            asyncio.TaskGroup() as tg,
            contextlib.aclosing(self._locs()) as locs,
        ):
            self._tg = tg
            self._locs_iter = locs
            while await self._take_slot():
                await self._read_ahead()
                if self.refusal is not None:
                    # A page came back refused while the listing was read:
                    # _take_slot stops the store
                    self._limiter.release()
                    continue
                self._maybe_seed()
                if (entry := self.frontier.pop()) is None:
                    self._limiter.release()
                    if not self._fetches:
                        if self._maybe_seed():
                            continue
                        break
                    # A page still in flight may queue more
                    await asyncio.wait(set(self._fetches), return_when=asyncio.FIRST_COMPLETED)
                    continue
                task = tg.create_task(self._fetch(entry))
                self._fetches.add(task)
                task.add_done_callback(self._fetches.discard)

    async def _locs(self) -> AsyncIterator[str]:
        if self.urls is None:
            async with contextlib.aclosing(self.listing.locs()) as locs:
                async for url in locs:
                    yield url
        else:
            for url in self.urls:
                yield url

    async def _read_ahead(self) -> None:
        """Queue listed URLs until ``READ_AHEAD`` are queued or the listing ends.

        It runs in the dispatch loop, so no task is held across the listing's yield.
        """
        assert self._locs_iter is not None
        # Unranked, listing order is kept, so reading one URL ahead is enough
        ahead = READ_AHEAD if self.frontier.ranked else 1
        while not self.listing_done and len(self.frontier) < ahead:
            url = await anext(self._locs_iter, None)
            if url is None:
                self.listing_done = True
            else:
                self._push_listed(url.split("#", 1)[0])

    def _push_listed(self, url: str) -> None:
        if self.frontier.push(Entry(url, listed=True, from_sitemap=True)):
            return
        try:
            key = canonicalize_url(url)
        except ValueError:
            return
        existing = self.frontier.seen.get(key)
        if existing is None:
            if key not in self._refused:
                # Its shape was dropped before the listing reached it: still unread
                self._refused.add(key)
                self._count_dropped_listed(url)
        elif not existing.listed:
            self._promote(existing)

    def _promote(self, entry: Entry) -> None:
        """Read a page a link reached first as the listed page it also is, so the
        sitemap's rules apply to it whichever path got there first."""
        self.frontier.promote(entry)
        if entry.dropped:
            self._count_dropped_listed(entry.url)
        elif entry.outcome is not None:
            outcome, checked = entry.outcome
            if outcome == "item":
                self.sitemap_items = True
                self._update_note()
            else:
                self.found_counts.add(outcome, checked, -1)
                self.counts.add(outcome, checked)
                self._count_blank(entry.url, outcome)
                self.failed = self.failed or _fails(outcome)
                self._update_note()
        # Otherwise it's queued or in flight, and is counted as listed when it's back

    def _count_dropped_listed(self, url: str) -> None:
        """Count a listed page its dropped shape left unread, apart when the shape
        is a whole wildcard one (not one of its first segments)."""
        self.frontier.dropped_listed += 1
        s = shape(url)
        stats = self.frontier.stats.get(s)
        if (
            s.first == WILDCARD_FIRST
            and stats is not None
            and stats.closed
            and not self.frontier.first_closed(url, s)
        ):
            self._wild_dropped += 1

    def _likely_pending(self, *, settled: bool = False) -> int:
        """The listed pages left that may be products: those queued in a shape that
        isn't an unlikely one, and those a whole wildcard shape's drop left unread.
        ``settled`` also leaves out the shapes the run read without finding a
        Product (``_settled_unlikely``)."""
        is_unlikely = self._settled_unlikely if settled else unlikely
        queued = sum(
            n
            for s, n in self.frontier.listed_by_shape().items()
            if not is_unlikely(s) and not self.frontier.stats[s].closed
        )
        return queued + self._wild_dropped

    def _settled_unlikely(self, s: Shape) -> bool:
        """Whether a shape's unread listed pages are unlikely products once the store
        stopped giving new ones: its first segment names other pages (a blog), or
        the run read some of its pages and none had a Product (recipes, guides)."""
        stats = self.frontier.stats[s]
        return unlikely(s) or (stats.fetched > 0 and not stats.products)

    def _complete_at_drought(self) -> bool:
        """Whether a drought leaves the store complete: the listing was read to its
        end, no page reached by a link gave a product it doesn't list, and every
        listed page left is an unlikely product."""
        return (
            self.listing_done and not self.linked_items and not self._likely_pending(settled=True)
        )

    def _unlikely_note(self) -> str:
        """The listed pages left unread as unlikely products, and up to 3 of their
        patterns, for a drought that leaves the store complete."""
        queued = Counter(
            {s: n for s, n in self.frontier.listed_by_shape().items() if self._settled_unlikely(s)}
        )
        n = sum(queued.values()) + self.frontier.dropped_listed - self._wild_dropped
        patterns = [s.pattern() for s, _ in queued.most_common()]
        # A whole wildcard shape's drop left no listed page here, or the store
        # wouldn't be complete
        patterns += [
            p for p in self.closed if p not in patterns and not p.startswith(f"/{WILDCARD_FIRST}/")
        ]
        shown = ", ".join(patterns[:3])
        more = f" and {len(patterns) - 3} more" if len(patterns) > 3 else ""
        return f"{n} listed pages left unread as unlikely products: {shown}{more}"

    def _maybe_seed(self) -> bool:
        """Queue the homepage, for its links, once the listing gives nothing: it had
        no sitemap, ``HINT_AFTER`` pages came back without an item, or it drained.
        Never after the first item or ``PROBE_PAGES``; True if it was queued."""
        if not self.following or self.home_seeded or self.emitted or self._gave_up():
            return False
        drained = self.listing_done and not self.frontier and not self._fetches
        no_sitemap = self.listing_done and not self.listing.roots
        if not (no_sitemap or drained or self.dry_fetched >= HINT_AFTER):
            return False
        return self._seed_home()

    def _seed_home(self) -> bool:
        """Queue the homepage for its links; True if it was queued."""
        self.home_seeded = True
        self.robots_before_walk = self.ctx.session.stats.robots_disallowed
        home = Entry(f"{self.ctx.url}/")
        if not self.frontier.push(home):
            return False  # listed, so read as a listed page
        self._home = home
        if not self.emitted:
            self.ctx.no_item_reason = self._no_item_reason()
        return True

    def _home_unread(self) -> bool:
        """Whether the homepage would give links: the caller didn't read it, and
        detection's copy waits or the session hasn't requested it (a listed page
        that redirected there has)."""
        home = f"{self.ctx.url}/"
        if self.homepage_read:
            return False
        return self.ctx.has_prefetched(home) or not self.ctx.session.already_requested(home)

    def _late_seed(self) -> bool:
        """Once a drought would end the store partial, with listed pages that may be
        products left: queue the homepage, if it wasn't, and the product pages'
        held links of a shape that gave a product. True if either added a page,
        which gives the store one more ``DRY_PAGES`` window; only once per store."""
        if not self.following or self.late_seeded or not self._likely_pending():
            return False
        self.late_seeded = True
        home = not self.home_seeded and self._home_unread() and self._seed_home()
        released = self._release_held()
        if not (home or released):
            return False
        logger.info(
            "No new product on %d pages from %s; reading %s",
            self.since_new,
            self.ctx.url,
            " and ".join(
                (["the homepage"] if home else [])
                + ([f"{released} links from product pages"] if released else [])
            ),
        )
        self.since_new = 0
        return True

    def _hold_links(self, entry: Entry, response: Response) -> None:
        """Hold back a product page's same-site links of a shape that isn't
        root-level, for ``_late_seed``: they cost no request until then, so a store
        read to its end without a drought never fetches them. Bounded like
        ``_follow``, by ``LINKS_PER_PAGE``, ``MAX_LINK_DEPTH`` and nofollow, and
        ``MAX_LINK_PAGES`` held in all."""
        if (
            self.products_only
            or not self.following
            or self.late_seeded
            or entry.depth >= MAX_LINK_DEPTH
            or len(self._held) >= MAX_LINK_PAGES
            or not _is_html(response)
        ):
            return
        added = 0
        for url, paged in extract_links(response.text, response.url, response.headers):
            if added >= LINKS_PER_PAGE or len(self._held) >= MAX_LINK_PAGES:
                break
            if paged or url in self._held or not self.listing.contains(url):
                continue
            if not shape(url).first or self.frontier.known(url):
                continue
            self._held[url] = (entry.depth + 1, entry.from_sitemap)
            added += 1

    def _release_held(self) -> int:
        """Queue the held links whose shape has given a product; how many were new."""
        added = 0
        for url, (depth, from_sitemap) in self._held.items():
            stats = self.frontier.stats.get(shape(url))
            if stats is not None and stats.products > 0:
                added += self.frontier.push(Entry(url, depth=depth, from_sitemap=from_sitemap))
        self._held.clear()
        return added

    def _listed_pending(self) -> bool:
        """Whether listed URLs are still to be read: the listing wasn't read to its
        end, or some are queued (those of a dropped shape aren't)."""
        return not self.listing_done or self.frontier.queued_listed > 0

    def _gave_up(self) -> bool:
        return not self.emitted and self.dry_fetched >= PROBE_PAGES

    def _dry(self) -> bool:
        return (
            self.frontier.ranked
            and self.emitted
            and self.since_new >= DRY_PAGES
            and (self.following or self._listed_pending())
        )

    async def _take_slot(self) -> bool:
        """Take a fetch slot; False once ``PROBE_PAGES`` pages came back without an
        item, or ``DRY_PAGES`` without a new one while listed pages are pending,
        and the pages still in flight didn't give one either. A drought with no
        listed page pending ends link following instead.

        The slot is taken before the task is created, so a long listing doesn't
        queue one task per page.
        """
        await self._limiter.acquire()
        if not (self._gave_up() or self._dry() or self.refusal is not None):
            return True
        self._limiter.release()
        if self._fetches:
            await asyncio.wait(set(self._fetches))
        if self.refusal is not None:
            self._stop_refused(self.refusal)
            return False
        await self._read_ahead()  # whether the listing has more decides a drought
        if self._gave_up():
            logger.info(
                "No schema.org Product on %d pages from %s; giving up",
                self.dry_fetched,
                self.ctx.url,
            )
            self.capped = True
            return False
        if self._dry():
            if self._listed_pending():
                if not self._late_seed():
                    self._stop_dry()
                    return False
            else:
                logger.info(
                    "Stopped following links after %d pages without a new product", self.since_new
                )
                self.links_dry = True
                self._stop_following()
        await self._limiter.acquire()
        return True

    def _stop_dry(self) -> None:
        logger.info("No new product on %d pages from %s; stopping", self.since_new, self.ctx.url)
        self.drought = True
        if self._complete_at_drought():
            unread = self._unlikely_note()
        else:
            # Listed pages that should have been read weren't
            self.failed = True
            unread = self._unread()
        self._drought_note = f"stopped after {DRY_PAGES} pages without a new product; {unread}"
        self._update_note()

    def _stop_refused(self, refusal: str) -> None:
        logger.warning("%s; stopping %s", refusal, self.ctx.url)
        self.failed = True
        self.ctx.note("refusal", f"{refusal}; {self._unread()}")
        self._update_note()
        # A store that refuses its pages would refuse the probe's requests too
        if self._probe is not None:
            self._probe.cancel()

    def _unread(self) -> str:
        """The listed pages (and found links) left unread, for a stop's note."""
        frontier = self.frontier
        unread = frontier.queued_listed + frontier.dropped_listed + self._cancelled_listed
        at_least = "" if self.listing_done else "at least "
        found = frontier.queued_found + self._cancelled_found
        return f"{at_least}{unread} listed pages unread" + (
            f" and {found} found links" if found else ""
        )

    def _stop_following(self) -> None:
        self.following = False
        self.frontier.drop_found()
        self._update_note()

    async def _fetch(self, entry: Entry) -> None:
        # The slot is held until the item is handed off, which bounds the pages
        # held in memory while the consumer is slow
        task = asyncio.current_task()
        assert task is not None
        try:
            # A task created before a refusal may only start after it, when
            # _cancel_others couldn't see it yet
            if self.refusal is not None:
                self._count_cancelled(entry)
                return
            self._unanswered.add(task)
            if entry is self._home:
                response = await self._home_response(entry)
            else:
                response = await self._get(entry)
            self._unanswered.discard(task)
            if response is not None and (node := self._node(entry, response)) is not None:
                await self._emit_page(entry, node, response)
        except asyncio.CancelledError:
            if self.refusal is not None:
                self._count_cancelled(entry)
            raise
        finally:
            self._unanswered.discard(task)
            self._limiter.release()

    def _count_cancelled(self, entry: Entry) -> None:
        if entry.listed:
            self._cancelled_listed += 1
        else:
            self._cancelled_found += 1

    async def _home_response(self, entry: Entry) -> Response | None:
        """The homepage, from detection when it fetched it; requested as a fallback
        source, so in either mode it stays out of the store's diagnosis counts."""
        url = entry.url
        if (response := self.ctx.take_prefetched(url, count=False)) is not None:
            self.fetched += 1
            return response
        if self.ctx.session.already_requested(url):
            # A listed page redirected here, and its links were read then
            self._home = None
            if not self.emitted:
                self.ctx.no_item_reason = self._no_item_reason()
            return None
        return await self._get(entry, FALLBACK)

    async def _get(self, entry: Entry, kind: RequestKind = STORE) -> Response | None:
        """The page's response, or None after counting a page without one."""
        url = entry.url
        session = self.ctx.session
        # No await between this check and get(), so nothing records the URL between
        if session.already_requested(url):
            self._no_item(entry, "skipped", counted=False)
            return None
        # The request's own counts tell a robots.txt block on a redirect hop from a
        # redirect to a page already fetched; an uncounted kind (the homepage) has none
        stats = StoreStats() if kind.counted else None
        try:
            response = await session.get(url, kind=kind, stats=stats)
        except RequestFailed as exc:
            logger.info("Request failed: %s", exc)
            self.fetched += 1
            self._no_item(entry, "failed", counted=True)
            return None
        finally:
            if stats is not None:
                session.stats.add(stats)
        if response is None:
            if stats is not None:
                robots, requested = stats.robots_disallowed > 0, stats.responses > 0
            else:
                robots = not await session.robots_allows(url, kind)
                requested = not robots
            # A redirect to a page already fetched isn't counted toward the shape:
            # a variant's redirect to its product page says nothing against it
            self.fetched += requested
            self._no_item(entry, "robots" if robots else "skipped", counted=requested)
            return None
        self.fetched += 1
        return response

    def _node(self, entry: Entry, response: Response) -> dict[str, Any] | None:
        """The page's Product node; without one, the page is counted and its links
        are queued."""
        outcome: str | int
        challenge = is_challenge(response)
        self._note_answer(response, challenge)
        if challenge:
            # Not its status, which may be a 2xx or a redirect
            outcome = "challenge"
        elif not response.ok:
            # A 404 or 410 is a listed page that no longer exists
            outcome = response.status
        else:
            node, _ = jsonld.parse_product_page(
                response.text, response.url, groups=True, fallback=False
            )
            if node is not None:
                return node
            logger.info("No schema.org Product on %s", response.url)
            if not self.products_only:
                outcome = "no_product"
            else:
                # A product page that moved away is a product the store retired
                outcome = "moved" if moved_away(entry.url, response) else "missed"
            self.linked_ok += not entry.listed and entry is not self._home
            # Only a page that answered counts toward its shape: a run of 429s or
            # 503s says nothing about whether the shape holds products
            self._record(entry.url, product=False)
        self._no_item(entry, outcome, counted=True)
        if response.ok and not challenge:
            self._follow(entry, response)
        return None

    def _note_answer(self, response: Response, challenge: bool) -> None:
        """Set ``refusal`` at a bot-check page, or once ``SAME_ANSWER_PAGES`` pages in
        a row answered the same non-2xx status with the same body. A 2xx or a gone
        page ends the run."""
        if self.refusal is not None:
            return
        if challenge:
            name = challenge_name(challenge_kind(response))
            self.refusal = f"stopped at {name} on {response.url}"
            self._cancel_others()
        elif response.ok or response.status in GONE:
            self._last_answer, self._same_answers = None, 0
        else:
            answer = (response.status, hash(response.body))
            self._same_answers = self._same_answers + 1 if answer == self._last_answer else 1
            self._last_answer = answer
            if self._same_answers >= SAME_ANSWER_PAGES:
                self.refusal = (
                    f"stopped after {SAME_ANSWER_PAGES} pages in a row answered "
                    f"{response.status} with the same {len(response.body)}-byte page"
                )
                self._cancel_others()

    def _cancel_others(self) -> None:
        """Cancel the fetches still waiting for their page: most are waiting for their
        turn at the host, and would get the same answer. A page already back is
        still read."""
        for task in self._unanswered:
            task.cancel()

    def _no_item(self, entry: Entry, outcome: str | int, *, counted: bool) -> None:
        """Count a page that gave no item: in ``counts`` if it's listed, else in
        ``found_counts``. Only a page that cost a request is ``counted`` toward the
        stop rules."""
        checked = not self.emitted
        entry.outcome = (outcome, checked)
        (self.counts if entry.listed else self.found_counts).add(outcome, checked)
        if entry.listed:
            self._count_blank(entry.url, outcome)
        if entry.listed and _fails(outcome):
            self.failed = True
        if entry.listed and (self.products_only or self.emitted):
            self._update_note()  # gone pages mostly come after the first item
        if counted:
            if self.emitted:
                self.since_new += 1
            else:
                self.dry_fetched += 1
            if not entry.listed:
                self._count_found_page()
        if self.emitted:
            return
        self.ctx.no_item_reason = self._no_item_reason()
        if (
            self.hint
            and self.dry_fetched >= HINT_AFTER
            and self._probe is None
            and self._tg is not None
            and self.refusal is None
        ):
            # Started early, so it can finish before --bail on a slow store
            self._probe = self._tg.create_task(_probe_others(self.ctx))

    def _count_blank(self, url: str, outcome: str | int) -> None:
        """Count a listed page without a Product under its URL shape, for ``reason()``.
        Only a ranked reader's pages are ``no_product``; a ``keep`` run's are missed."""
        if outcome == "no_product":
            self._blank_shapes[shape(url)] += 1

    def _count_found_page(self) -> None:
        self.found_pages += 1
        if self.found_pages >= MAX_LINK_PAGES and self.following:
            logger.info(
                "Stopped following links at the %d-page limit for linked pages without a Product",
                MAX_LINK_PAGES,
            )
            self._stop_following()

    def _follow(self, entry: Entry, response: Response) -> None:
        """Queue a page's same-site links, up to ``LINKS_PER_PAGE`` new ones.
        Pagination keeps the page's depth, but a pagination page that adds no other
        new link adds no more pages either, so an endless "next" chain ends.

        The cap counts only links the queue takes, so a header menu of links already
        queued doesn't use it up before the product grid."""
        if not self.following or entry.depth >= MAX_LINK_DEPTH or not _is_html(response):
            return
        links = extract_links(response.text, response.url, response.headers)
        on_site = [(u, paged) for u, paged in links if self.listing.contains(u)]
        added = self._push_links(entry, [u for u, paged in on_site if not paged], LINKS_PER_PAGE)
        if added or not entry.pagination:
            room = LINKS_PER_PAGE - added
            self._push_links(entry, [u for u, paged in on_site if paged], room, pagination=True)

    def _push_links(
        self, entry: Entry, urls: list[str], room: int, *, pagination: bool = False
    ) -> int:
        """Queue up to ``room`` of ``entry``'s links; return how many were new."""
        depth = entry.depth if pagination else entry.depth + 1
        added = 0
        for url in urls:
            if added >= room:
                break
            added += self.frontier.push(
                Entry(url, depth=depth, from_sitemap=entry.from_sitemap, pagination=pagination)
            )
        return added

    def _record(self, url: str, *, product: bool) -> None:
        """Count a fetched page against its URL's shape, and drop the shape once
        ``DEAD_AFTER`` of its pages gave no Product."""
        if not self.frontier.ranked:
            return
        page_shape = shape(url)
        stats = self.frontier.record(page_shape, product)
        # A root-level shape (/{slug}, /{slug}.html, OpenCart's index.php?route=...)
        # holds a store's products, categories and info pages alike, so it's never
        # dropped; its score still ranks it
        root = not page_shape.first
        if root or stats.closed:
            return
        if page_shape.first == WILDCARD_FIRST:
            self._record_wild(url, page_shape, stats, product)
        elif not stats.products and stats.fetched >= DEAD_AFTER:
            likely = prior(page_shape) == PRODUCT_PRIOR
            self._drop_shape(page_shape, stats.fetched, self.frontier.close(page_shape), likely)

    def _record_wild(self, url: str, page_shape: Shape, stats: ShapeStats, product: bool) -> None:
        """Count a wildcard page under its real first segment, and drop that segment
        once ``DEAD_AFTER`` of its pages gave no Product. The whole shape is dropped
        only when ``DEAD_AFTER`` distinct segments gave a page without one, so one
        section of many pages (/size-guide/1 … /size-guide/20) counts once."""
        first = first_segment(url)
        own = self._wild_firsts.setdefault((page_shape, first), ShapeStats(0.0))
        own.fetched += 1
        own.products += product
        if not product and own.fetched - own.products == 1:
            self._wild_dead[page_shape] += 1
        if not own.closed and not own.products and own.fetched >= DEAD_AFTER:
            own.closed = True
            dropped = self.frontier.close_first(page_shape, first)
            # Judged on the wildcard shape, as the segment's own shape has no prior
            likely = prior(page_shape) == PRODUCT_PRIOR
            self._drop_shape(page_shape._replace(first=first), own.fetched, dropped, likely)
        if not stats.products and self._wild_dead[page_shape] >= DEAD_AFTER:
            before = self.frontier.dropped_listed
            dropped = self.frontier.close(page_shape)
            self._wild_dropped += self.frontier.dropped_listed - before
            self._drop_shape(page_shape, stats.fetched, dropped, prior(page_shape) == PRODUCT_PRIOR)

    def _drop_shape(self, page_shape: Shape, fetched: int, dropped: int, likely: bool) -> None:
        """Close a shape's pattern; ``likely`` if it was read as likely products."""
        self._likely_dropped |= likely
        pattern = page_shape.pattern()
        logger.info(
            "Dropping URL shape %s after %d pages without a Product (%d queued URLs)",
            pattern,
            fetched,
            dropped,
        )
        self.closed.append(pattern)
        if not self.emitted:
            self.ctx.no_item_reason = self._no_item_reason()
            self._update_note()

    async def _emit_page(self, entry: Entry, node: dict[str, Any], response: Response) -> None:
        self._record(entry.url, product=True)
        self._hold_links(entry, response)
        entry.outcome = ("item", False)
        if not self._new_product(entry, node, response):
            return
        if entry.listed:
            self.listed_items += 1
            if self.products_only and self.counts.gaps:
                self._update_note()
        else:
            self.linked_items += 1
        if entry.from_sitemap and not self.sitemap_items:
            self.sitemap_items = True
            self._update_note()
        item = _item(node, response, self.ctx.images, self.platform, self.source)
        await self._emit_item(item)

    def _new_product(self, entry: Entry, node: dict[str, Any], response: Response) -> bool:
        """Whether to emit the page's product, counting it toward the drought.

        A product named by an identifier is emitted once, from whichever page came
        first. Without one, a listed page emits even a repeat, as sitemap stores
        always have; a page reached by a link only a new product.
        """
        ident = self._identity(node)
        key = self._url_key(node, response)
        if (ident or key) not in self._keys:
            self._keys.add(key)
            if ident is not None:
                self._keys.add(ident)
            self.since_new = 0
            return True
        # A listed copy (another locale's, say) is neutral: a sitemap listing every
        # product under several locales is read as before
        if self.emitted and not (ident is not None and entry.listed):
            self.since_new += 1
        return ident is None and entry.listed

    def _identity(self, node: dict[str, Any]) -> str | None:
        """The node's identifier (``_identity_key``), unless it's retired: once it
        has named ``IDENTITY_NAMES`` different products, it's a theme's filler.
        A node without a name has none: a filler value on nameless nodes would
        never retire, and would make every product one."""
        ident = _identity_key(node)
        found = jsonld.name(node.get("name"))
        if ident is None or ident in self._retired or found is None:
            return None
        names = self._ident_names.setdefault(ident, set())
        names.add(found.casefold())
        if len(names) < IDENTITY_NAMES:
            return ident
        logger.info(
            "Identifier %s names %d different products; keying its pages by URL",
            ident,
            len(names),
        )
        self._retired.add(ident)
        del self._ident_names[ident]
        return None

    def _url_key(self, node: dict[str, Any], response: Response) -> str:
        """Which product a page without an identifier gave, to tell a new item from
        a repeat (a variant's URL, say): the node's ``url`` when it's a page on the
        store's site, else the page's, with only the query parameters that name a
        product kept and the path casefolded (stores link one page in several cases).

        The site root or another site's URL on every Product (some themes do that)
        would otherwise make every product look like one.
        """
        value = node.get("url")
        if isinstance(value, str):
            with contextlib.suppress(ValueError):
                resolved = urllib.parse.urljoin(response.url, value)
                parts = urllib.parse.urlsplit(resolved)
                if (
                    parts.scheme in ("http", "https")
                    and parts.path not in ("", "/")
                    and self.listing.contains(resolved)
                ):
                    return fold_path(trim_query(resolved))
        try:
            return fold_path(trim_query(response.url))
        except ValueError:
            return response.url

    async def _emit_item(self, item: dict[str, Any]) -> None:
        if not self.emitted:
            self.emitted = True
            self.ctx.no_item_reason = None
            self._update_note()  # a dropped shape no longer explains anything
            # A suggestion it already made stays: the store answers like that platform
            if self._probe is not None:
                self._probe.cancel()
        await self._emit(item)

    def _update_note(self) -> None:
        """Keep the ``"pages"`` note current: the runner may end the store (bail, an
        item limit) before ``run()`` returns. Under ``products_only`` it names the
        listed product pages that gave no item."""
        note: str | None = None
        if self.products_only:
            # Without an item, the store's error or no_item_reason names the outcomes
            note = listed_pages_note(self.counts, self.listed_items) if self.emitted else None
        elif self.drought:
            note = self._drought_note
        elif not self.emitted:
            note = self._dropped_shapes() if self.closed else None
        elif self.link_walk:
            note = self._link_walk_note()
        self.ctx.note("pages", note)
        # Without an item, the store's error names the outcomes; after a refusal, its
        # note says why the store is partial, and these pages are mostly its
        failed = self.emitted and self.refusal is None and not self.products_only
        self.ctx.note("failed", failed_pages_note(self.counts) if failed else None)

    def _link_walk_note(self) -> str:
        if self.listing.skipped:
            why = "the sitemaps read gave none; sitemaps on another host not read: " + ", ".join(
                self.listing.skipped
            )
        elif self.listing.roots:
            why = "the sitemap's pages gave none"
        else:
            why = "no usable sitemap"
        note = (
            f"products were found only by following links from the homepage ({why}), "
            "so the catalog may be incomplete"
        )
        if self.links_dry:
            note += f"; stopped following links after {DRY_PAGES} pages without a new product"
        return note

    async def probe_others(self) -> None:
        """Run the hint probe unless it already ran during the pages, is off, or the
        pages stopped at a refusal, which the probe's requests would get too."""
        if self.hint and self._probe is None and self.refusal is None:
            await _probe_others(self.ctx)

    def stopped_by(self) -> str:
        """Which limits ended the pages, and which shapes were dropped, for a store
        without an item (``--bail``'s is added by the runner)."""
        if self.refusal is not None:
            parts = [self.refusal]
        elif self.capped:
            parts = [f"stopped at the {PROBE_PAGES}-page limit for pages without a Product"]
        else:
            parts = ["no more pages listed"]
        if self.drought:
            parts.append(f"stopped after {DRY_PAGES} pages without a new product")
        if self.closed:
            parts.append(self._dropped_shapes())
        return "; ".join(parts)

    def _dropped_shapes(self) -> str:
        n = len(self.closed)
        shown = ", ".join(self.closed[:3])
        more = f" and {n - 3} more" if n > 3 else ""
        return (
            f"dropped {n} URL shape{'s' if n > 1 else ''} after {DEAD_AFTER} pages "
            f"without a Product: {shown}{more}"
        )

    def _no_item_reason(self) -> str:
        reason = self.reason()
        if self.closed:
            reason = f"{reason}; {self._dropped_shapes()}"
        return f"{reason}; {self.link_reason()}" if self._home is not None else reason

    def reason(self) -> str:
        """Why the store has no item: the listed pages checked and their outcomes."""
        counts = self.counts
        reason = (
            f"no schema.org Product JSON-LD or microdata on {counts.no_product} of "
            f"{counts.checked} product pages checked"
        )
        if self.listing.roots:
            reason += f" ({', '.join(self.listing.roots)})"
        if outcomes := counts.outcomes():
            reason += f": {', '.join(outcomes)}"
        if shapes := self._shapes_read():
            reason += f"; {shapes}"
        if self.reason_prefix:
            reason = f"{self.reason_prefix}; {reason}"
        return reason

    def _shapes_read(self) -> str | None:
        """The listed pages without a Product by URL shape, up to 3, and, once the
        reader dropped a likely-product shape for having none, how many of them are
        in such shapes: more time is then unlikely to find a Product."""
        if not self._blank_shapes:
            return None
        ranked = self._blank_shapes.most_common()
        shown = ", ".join(f"{n} {s.pattern()}" for s, n in ranked[:3])
        rest = len(ranked) - 3
        more = f" and {rest} more shape{'s' if rest > 1 else ''}" if rest > 0 else ""
        text = f"without a Product by URL shape: {shown}{more}"
        likely = [(s, n) for s, n in ranked if prior(s) == PRODUCT_PRIOR]
        if self._likely_dropped and likely:
            patterns = ", ".join(s.pattern() for s, _ in likely[:3])
            shapes = "URL shapes" if len(likely) > 1 else "a URL shape"
            text += (
                f"; {sum(n for _, n in likely)} of those pages are in {shapes} read as "
                f"likely products ({patterns}), so the store's product pages may not "
                "publish Product data"
            )
        return text

    def link_reason(self) -> str:
        """What following links from the homepage found: the pages and their outcomes."""
        counts = self.found_counts
        reason = (
            f"then followed links from the homepage: {counts.checked} pages checked, "
            "none with a Product"
        )
        outcomes = counts.outcomes()
        return f"{reason}: {', '.join(outcomes)}" if outcomes else reason


async def _probe_others(ctx: StoreContext) -> None:
    """Suggest a platform with its own adapter when the store answers like Shopify,
    WooCommerce or Magento (one request each, while none has matched)."""
    await magento.probe_others(ctx)
    if ctx.suggested_platform is None:
        await ctx.probe_platform(magento.STORE_CONFIG_PATH, magento.looks_like_magento, "magento")


def _item(
    node: dict[str, Any],
    response: Response,
    images: bool,
    platform: str = "generic",
    source: str | None = None,
) -> dict[str, Any]:
    node["store"] = urllib.parse.urlsplit(response.url).netloc
    node["platform"] = platform
    node["html_url"] = response.url.split("#", 1)[0]
    node["image_urls"] = jsonld.product_image_urls(node, response.url) if images else []
    if source is not None:
        node["source"] = source
    return node
