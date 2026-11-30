"""The generic platform: schema.org Product JSON-LD (or microdata) on the product
pages that the store's sitemaps list.

The listed pages go into one queue ranked by URL shape (``_frontier``), so a sitemap
that lists many category pages before its products has its products read first. A
store whose pages have no Product data (it renders products in the browser, say)
raises GenericError after ``PROBE_PAGES`` pages, so it reports ``error`` with the
reason rather than ``empty``; ``ctx.no_item_reason`` holds that reason for the
runner in case ``--bail`` stops the store first. A store that stops giving new
items ends after ``DRY_PAGES`` more pages, partial, with ``ctx.stop_note`` saying
how many listed pages went unread.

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
from shopify_spy._frontier import Entry, Frontier, shape, trim_query
from shopify_spy._session import Emit, RequestFailed, StoreContext
from shopify_spy._utils import canonicalize_url, hostname
from shopify_spy._woocommerce import FETCH_CONCURRENCY, GONE, _site, moved_away

__all__ = ["GenericError", "read_pages", "run"]

logger = logging.getLogger("shopify_spy")

SITEMAP_PATHS = ("/sitemap.xml", "/sitemap_index.xml", "/xmlsitemap.php")
PROBE_PAGES = 50  # pages back without an item, before the first, that end the store
HINT_AFTER = 5  # pages back without an item, before the first, that start the hint probe
DRY_PAGES = 100  # pages back without a new item, after the first, that end the store
DEAD_AFTER = 12  # pages of one URL shape without a Product that drop the shape
READ_AHEAD = 5000  # listed URLs queued ahead of the fetches, to rank across sitemaps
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
) -> bool:
    """``run`` for any platform: items get ``platform`` and, when given, ``source``.

    With ``keep``, only the listed pages it accepts are fetched, and a sitemap that
    lists pages but none it accepts raises GenericError naming ``product_shape``,
    the URL shape ``keep`` looks for (a filter that misses the store's product
    URLs would otherwise look like an empty store). Every page ``keep`` accepts is
    a product page, so one without a Product makes the store incomplete.
    """
    if keep is not None and product_shape is None:
        raise ValueError("read_pages needs product_shape with keep")
    listing = _Listing(ctx, keep)
    pages = _Pages(
        ctx, emit, listing, platform=platform, source=source, products_only=keep is not None
    )
    await pages.run()
    if pages.emitted:
        return listing.complete and not pages.failed
    if not listing.roots:
        await pages.probe_others()
        if listing.answered:
            raise GenericError(f"no sitemap found at {', '.join(listing.tried)}")
        return False  # diagnose() reports the sitemaps' 404, 403 or robots.txt
    if pages.counts.checked == 0:
        if (reason := listing.no_page_reason(product_shape)) is not None:
            await pages.probe_others()
            raise GenericError(reason)
        return listing.complete  # no on-site page listed: empty
    await pages.probe_others()
    raise GenericError(f"{pages.reason()}; {pages.stopped_by()}")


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
    locs: list[str]


class _Listing:
    """Page URLs from the store's sitemaps, on the store's site.

    ``roots`` are the top-level sitemaps that parsed; ``answered`` is whether any
    candidate answered 2xx; ``complete`` becomes True once every sitemap chosen for
    pages was readable and no off-site URL among them was left out; ``unread``
    lists those that weren't readable; ``filtered`` counts the page locs that
    ``keep`` turned down.
    """

    def __init__(self, ctx: StoreContext, keep: Callable[[str], bool] | None = None) -> None:
        self.ctx = ctx
        self.keep = keep
        self.filtered = 0
        self.sites = {_site(hostname(ctx.url))}
        self.roots: list[str] = []
        self.tried: list[str] = []
        self.answered = False
        self.complete = False
        self._dropped = 0
        self.unread: list[str] = []  # chosen sitemaps that couldn't be read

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

    def _on_site(self, url: str) -> bool:
        if _site(hostname(url)) in self.sites:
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
        for source in _prefer_products(self._sources(found) + missing):
            if source in missing:
                self.unread.append(source)
            elif self._on_site(source):
                async for loc in self._source_locs(source, read):
                    if self._wanted(loc):
                        yield loc
        if self._dropped:
            logger.info("Sitemaps listed %d off-site links", self._dropped)
        self.complete = bool(found) and not self.unread and not self._dropped

    def _sources(self, found: list[_Sitemap]) -> list[str]:
        """The sitemaps to choose product sitemaps from: the top-level urlsets and
        the indexes' children, together."""
        sources: list[str] = []
        for doc in found:
            sources += [doc.url] if doc.root == "urlset" else doc.locs
        return sources

    async def _source_locs(self, source: str, read: dict[str, _Sitemap]) -> AsyncIterator[str]:
        """A sitemap's locs, from ``read`` if it was already fetched."""
        if source in read:
            for loc in read[source].locs:
                yield loc
            return
        walk = sitemap.iter_locs(self.ctx.session, source)
        async for loc in walk:
            self.sites |= {_site(host) for host in walk.hosts}
            yield loc
        if not walk.root_ok:
            self.unread.append(source)

    async def _top_level(self) -> tuple[list[_Sitemap], list[str]]:
        """The robots.txt-listed sitemaps that parse, else the first well-known one,
        and the robots.txt-listed ones that didn't."""
        listed = await self._robots_sitemaps()
        found: list[_Sitemap] = []
        unread: list[str] = []
        for url in listed:
            if (doc := await self._read(url)) is None:
                unread.append(url)
            else:
                found.append(doc)
        if found:
            if unread:
                logger.info("Some robots.txt sitemaps were unreadable for %s", self.ctx.url)
            return found, unread
        for path in SITEMAP_PATHS:
            if (doc := await self._read(f"{self.ctx.url}{path}")) is not None:
                return [doc], unread
        return [], unread

    async def _robots_sitemaps(self) -> list[str]:
        """The on-site ``Sitemap:`` URLs in robots.txt, in order, without repeats."""
        session = self.ctx.session
        robots_url = f"{self.ctx.url}/robots.txt"
        rules = await session.registry.robots(self.ctx.url, session)
        listed = []
        for value in rules.sitemaps:
            try:
                url = urllib.parse.urljoin(robots_url, value)
            except ValueError:
                continue
            if url not in listed and self._on_site(url):
                listed.append(url)
        self._dropped = 0  # an off-site Sitemap: line isn't a page left out
        return listed

    async def _read(self, url: str) -> _Sitemap | None:
        self.tried.append(url)
        try:
            response = await self.ctx.session.get(url)
        except RequestFailed as exc:
            logger.info("Sitemap request failed: %s", exc)
            return None
        if response is None or not response.ok:
            return None
        self.answered = True
        root, locs = sitemap.parse(response.body)
        if root is None:
            logger.info("Not a sitemap: %s", response.url)
            return None
        self.sites.add(_site(hostname(response.url)))
        self.roots.append(response.url)
        return _Sitemap(response.url, root, locs)


@dataclass
class _Counts:
    """Pages that came back without an item, by outcome."""

    checked: int = 0
    no_product: int = 0
    skipped: int = 0  # robots.txt-disallowed, or a redirect to a page already fetched
    robots: int = 0  # the robots.txt-disallowed among ``skipped``
    failed: int = 0  # no response after retries
    statuses: Counter[int] = field(default_factory=Counter)


class _Pages:
    """Fetches the listed pages from a ranked queue and emits their Products.

    Pages are queued by URL shape and fetched best shape first (see ``_frontier``).
    A shape is dropped after ``DEAD_AFTER`` fetched pages without a Product; the
    pages stop after ``PROBE_PAGES`` fetched pages without an item before the
    first, or ``DRY_PAGES`` fetched pages without a new item after it. Only pages
    that cost a request count toward those limits, so a robots.txt-disallowed URL
    or one already fetched as a redirect target moves none of them.

    Given ``urls``, it reads those instead of the listing's locs (a caller that
    already drained the listing); the listing then only names the sitemaps in
    ``reason()``.

    With ``products_only``, every page read is a product page, so one that answers
    without a Product is a missed product. Otherwise it may be one of the other
    pages a generic store's sitemaps list (categories, blog posts), and isn't.
    Under ``products_only`` the queue keeps listing order, and no shape is dropped
    and no drought stops the pages: each kept page is a product, and the listing
    bounds the requests.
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
    ) -> None:
        self.ctx = ctx
        self.products_only = products_only
        self._emit = emit
        self.listing = listing
        self.urls = urls
        self.platform = platform
        self.source = source
        self.counts = _Counts()
        self.emitted = False
        self.failed = False  # a page that should have been read wasn't
        self.capped = False  # stopped at PROBE_PAGES rather than the listing's end
        self.drought = False  # stopped after DRY_PAGES pages without a new item
        self.frontier = Frontier(ranked=not products_only)
        self.fetched = 0  # pages that cost a request
        self.dry_fetched = 0  # of those, before the first item
        self.since_new = 0  # of those, since the last new item
        self.closed: list[str] = []  # patterns of the dropped shapes
        self.listing_done = False
        self._keys: set[str] = set()  # new-item keys emitted
        self._refused: set[str] = set()  # listed URLs of a dropped shape, read after it
        self._limiter = asyncio.Semaphore(FETCH_CONCURRENCY)
        self._fetches: set[asyncio.Task[None]] = set()
        self._probe: asyncio.Task[None] | None = None
        self._tg: asyncio.TaskGroup | None = None
        self._locs_iter: AsyncIterator[str] | None = None

    async def run(self) -> None:
        async with (
            asyncio.TaskGroup() as tg,
            contextlib.aclosing(self._locs()) as locs,
        ):
            self._tg = tg
            self._locs_iter = locs
            while await self._take_slot():
                await self._read_ahead()
                if (entry := self.frontier.pop()) is None:
                    self._limiter.release()
                    if not self._fetches:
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
        while not self.listing_done and len(self.frontier) < READ_AHEAD:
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
        if key not in self.frontier.seen and key not in self._refused:
            # Its shape was dropped before the listing reached it: still unread
            self._refused.add(key)
            self.frontier.dropped_listed += 1

    def _listed_pending(self) -> bool:
        """Whether listed URLs are still to be read: the listing wasn't read to its
        end, or some are queued (those of a dropped shape aren't)."""
        return not self.listing_done or self.frontier.queued_listed > 0

    def _gave_up(self) -> bool:
        return not self.emitted and self.dry_fetched >= PROBE_PAGES

    def _dry(self) -> bool:
        return (
            not self.products_only
            and self.emitted
            and self.since_new >= DRY_PAGES
            and self._listed_pending()
        )

    async def _take_slot(self) -> bool:
        """Take a fetch slot; False once ``PROBE_PAGES`` pages came back without an
        item, or ``DRY_PAGES`` without a new one, and the pages still in flight
        didn't give one either.

        The slot is taken before the task is created, so a long listing doesn't
        queue one task per page.
        """
        await self._limiter.acquire()
        if not (self._gave_up() or self._dry()):
            return True
        self._limiter.release()
        if self._fetches:
            await asyncio.wait(set(self._fetches))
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
            self._stop_dry()
            return False
        await self._limiter.acquire()
        return True

    def _stop_dry(self) -> None:
        logger.info("No new product on %d pages from %s; stopping", self.since_new, self.ctx.url)
        self.drought = True
        # Listed pages that should have been read weren't
        self.failed = True
        unread = self.frontier.queued_listed + self.frontier.dropped_listed
        at_least = "" if self.listing_done else "at least "
        self.ctx.stop_note = (
            f"stopped after {DRY_PAGES} pages without a new product; "
            f"{at_least}{unread} listed pages unread"
        )

    async def _fetch(self, entry: Entry) -> None:
        # The slot is held until the item is handed off, which bounds the pages
        # held in memory while the consumer is slow
        url = entry.url
        session = self.ctx.session
        try:
            # No await between this check and get(), so nothing records the URL between
            if session.already_requested(url):
                self._skipped(robots=False)
                return
            try:
                response = await session.get(url)
            except RequestFailed as exc:
                logger.info("Request failed: %s", exc)
                self.failed = True
                self.counts.failed += 1
                self._no_item(fetched=True)
                return
            if response is None:
                if not await session.robots_allows(url):
                    self._skipped(robots=True)
                    return
                # A redirect to a page already fetched, which cost a request
                self.counts.skipped += 1
                self._record(url, product=False)
                self._no_item(fetched=True)
            elif (node := self._node(url, response)) is not None:
                await self._emit_page(url, node, response)
        finally:
            self._limiter.release()

    def _skipped(self, *, robots: bool) -> None:
        """Count a page that cost no request: robots.txt disallowed it, or it was
        already fetched as a redirect target."""
        self.counts.skipped += 1
        self.counts.robots += robots
        self._no_item(fetched=False)

    def _node(self, url: str, response: Response) -> dict[str, Any] | None:
        """The page's Product node, counting the page if it has none."""
        if not response.ok:
            # A 404 or 410 is a listed page that no longer exists
            self.failed = self.failed or response.status not in GONE
            self.counts.statuses[response.status] += 1
        else:
            node, _ = jsonld.parse_product_page(
                response.text, response.url, groups=True, fallback=False
            )
            if node is not None:
                return node
            logger.info("No schema.org Product on %s", response.url)
            self.counts.no_product += 1
            missed = self.products_only and not moved_away(url, response)
            self.failed = self.failed or missed
        self._record(url, product=False)
        self._no_item(fetched=True)
        return None

    def _no_item(self, *, fetched: bool) -> None:
        """Count a page that gave no item, or no new one; ``fetched`` if it cost a
        request, which only then counts toward the stop rules."""
        if fetched:
            self.fetched += 1
            if self.emitted:
                self.since_new += 1
            else:
                self.dry_fetched += 1
        if self.emitted:
            return
        self.counts.checked += 1
        self.ctx.no_item_reason = self._no_item_reason()
        if self.dry_fetched >= HINT_AFTER and self._probe is None and self._tg is not None:
            # Started early, so it can finish before --bail on a slow store
            self._probe = self._tg.create_task(_probe_others(self.ctx))

    def _record(self, url: str, *, product: bool) -> None:
        """Count a fetched page against its URL's shape, and drop the shape once
        ``DEAD_AFTER`` of its pages gave no Product."""
        if not self.frontier.ranked:
            return
        page_shape = shape(url)
        stats = self.frontier.record(page_shape, product)
        if stats.closed or stats.products or stats.fetched < DEAD_AFTER:
            return
        dropped = self.frontier.close(page_shape)
        pattern = page_shape.pattern()
        logger.info(
            "Dropping URL shape %s after %d pages without a Product (%d queued URLs)",
            pattern,
            stats.fetched,
            dropped,
        )
        self.closed.append(pattern)
        if not self.emitted:
            self.ctx.no_item_reason = self._no_item_reason()
            self.ctx.stop_note = self._dropped_shapes()

    async def _emit_page(self, url: str, node: dict[str, Any], response: Response) -> None:
        self.fetched += 1
        self._record(url, product=True)
        key = self._item_key(node, response)
        if key not in self._keys:
            self._keys.add(key)
            self.since_new = 0
        elif self.emitted:
            self.since_new += 1
        item = _item(node, response, self.ctx.images, self.platform, self.source)
        # A listed page emits even a repeat, as sitemap stores always have
        await self._emit_item(item)

    def _item_key(self, node: dict[str, Any], response: Response) -> str:
        """Which product a page gave, to tell a new item from a repeat (a variant's
        URL, say): the node's ``url`` when it's a page on the store's site, else the
        page's, with only the query parameters that name a product kept.

        The site root or another site's URL on every Product (some themes do that)
        would otherwise make every product look like one.
        """
        value = node.get("url")
        if isinstance(value, str):
            with contextlib.suppress(ValueError):
                resolved = urllib.parse.urljoin(response.url, value)
                parts = urllib.parse.urlsplit(resolved)
                on_site = _site(hostname(resolved)) in self.listing.sites
                if parts.scheme in ("http", "https") and on_site and parts.path not in ("", "/"):
                    return trim_query(resolved)
        try:
            return trim_query(response.url)
        except ValueError:
            return response.url

    async def _emit_item(self, item: dict[str, Any]) -> None:
        if not self.emitted:
            self.emitted = True
            self.ctx.no_item_reason = None
            self.ctx.stop_note = None  # a dropped shape no longer explains anything
            # A suggestion it already made stays: the store answers like that platform
            if self._probe is not None:
                self._probe.cancel()
        await self._emit(item)

    async def probe_others(self) -> None:
        """Run the hint probe unless it already ran during the pages."""
        if self._probe is None:
            await _probe_others(self.ctx)

    def stopped_by(self) -> str:
        """Which limits ended the pages, and which shapes were dropped, for a store
        without an item (``--bail``'s is added by the runner)."""
        if self.capped:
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
        return f"{reason}; {self._dropped_shapes()}" if self.closed else reason

    def reason(self) -> str:
        """Why the store has no item: the pages checked and their outcomes."""
        counts = self.counts
        outcomes = [f"{n} answered {status}" for status, n in sorted(counts.statuses.items())]
        if counts.failed:
            outcomes.append(f"{counts.failed} failed to respond")
        if counts.robots:
            outcomes.append(f"{counts.robots} disallowed by robots.txt")
        if counts.skipped > counts.robots:
            outcomes.append(
                f"{counts.skipped - counts.robots} redirected to a page already fetched"
            )
        where = ", ".join(self.listing.roots)
        reason = (
            f"no schema.org Product JSON-LD or microdata on {counts.no_product} of "
            f"{counts.checked} product pages checked ({where})"
        )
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
