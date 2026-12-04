"""Shopify: bulk /products.json first, then collections past the 25,000 limit, then the sitemap.

A store whose own /products.json is a 404 (a headless storefront) is tried on the
*.myshopify.com domain its homepage names before the sitemap. When the sitemap's
product .json URLs answer 404 while a product's page answers, the listed product
pages' schema.org data is read instead, as ``generic`` reads it.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import re
import urllib.parse
from collections import Counter, deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from shopify_spy import _sitemap as sitemap
from shopify_spy._fetch import Response
from shopify_spy._session import (
    FALLBACK,
    MYSHOPIFY,
    PROBE,
    STORE,
    Emit,
    RequestFailed,
    RequestKind,
    StoreContext,
)
from shopify_spy._utils import find_all_values, hostname, next_page_url, normalize_url, origin
from shopify_spy._woocommerce import GONE, _site, moved_away

logger = logging.getLogger("shopify_spy")

BULK_PAGE_SIZE = 250
# Shopify answers 400 past page 100 of any product list: 25,000 products
MAX_PAGES = 100
# Collections paged at once after bulk stops at the limit
COLLECTION_CONCURRENCY = 4
# Collections stop once the last this many together found fewer new products than
# they cost in requests, the sitemap's rate of one product per request
YIELD_WINDOW = 10
# Sitemap documents fetched at once per store (the session's slots still apply)
FETCH_CONCURRENCY = 32
# Empty bulk pages in a row that end the list while the sitemap still lists unread
# products; some stores answer a couple of empty pages before the end (issue #181)
EMPTY_RUN = 5
# Product .json 404s or 410s, with nothing read, at which the page of the last such
# product is requested: a headless storefront answers it, while on a theme store a
# product's page and .json are gone together (issue #182). The check runs once more
# after every listed .json was tried
HEADLESS_CHECK_AFTER = (5, 50, 500)

# Shopify child sitemaps that never list products; collections come from
# /collections.json, since /collections/<handle>.json answers 429 (issue #64)
SKIPPED_CHILD_SITEMAPS = (
    "sitemap_pages_",
    "sitemap_blogs_",
    "sitemap_articles_",
    "sitemap_agentic_discovery",
    "sitemap_collections_",
)

# A shop's Shopify domain, as a headless frontend's HTML names it (checkout links,
# Shop Pay or analytics config). The handle starts after a non-handle character or
# a %XX or \uXXXX escape, so "%2f%2facme" and "/acme" don't capture the
# escape's tail
MYSHOPIFY_HANDLE = re.compile(
    r"(?:(?<=%[0-9a-f]{2})|(?<=\\u[0-9a-f]{4})|(?<![a-z0-9%\\-]))([a-z0-9-]+)\.myshopify\.com"
)

next_bulk_page_url = next_page_url


def get_sitemap_url(url: str) -> str:
    """Infer the sitemap URL from a store URL, normalizing if needed."""
    parsed = normalize_url(url)
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, "sitemap.xml", "", "", ""))


def get_bulk_products_url(store_url: str, page: int = 1, path: str = "/products.json") -> str:
    """Build the bulk products JSON URL (or another paged list's) for a store and page."""
    parsed = normalize_url(store_url)
    query = urllib.parse.urlencode({"limit": BULK_PAGE_SIZE, "page": page})
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, path, "", query, ""))


def product_handle(url: str) -> str | None:
    """Return the product handle from a product URL, ignoring host and locale prefix.

    ``https://www.a.com/en-ca/products/Blue%20Hat?x=1`` -> ``"blue hat"``.
    """
    path = urllib.parse.urlsplit(url).path
    if "/products/" not in path:
        return None
    rest = path.rsplit("/products/", 1)[1].split("/", 1)[0]
    if rest.endswith(".json"):
        rest = rest[: -len(".json")]
    return urllib.parse.unquote(rest).lower() or None


def image_urls(data: Any, enabled: bool) -> list[Any]:
    if not enabled:
        return []
    # A product's image is also its images' first, and is downloaded once
    urls: list[Any] = []
    seen: set[str] = set()
    for value in find_all_values("src", data):
        if isinstance(value, str):
            if value in seen:
                continue
            seen.add(value)
        urls.append(value)
    return urls


class ShopifyError(Exception):
    """The sitemap listed products, but none could be read."""


class Paging(enum.Enum):
    """How paging a product list ended."""

    COMPLETE = enum.auto()  # reached the end of the list
    CAPPED = enum.auto()  # a page 100 with products: Shopify's 25,000-item limit
    NOT_FOUND = enum.auto()  # the first page was a 404
    FAILED = enum.auto()  # anything else that stopped it partway


class Fetch(enum.Enum):
    """How fetching one listed product's document went."""

    READ = enum.auto()  # emitted now, or its product was read before
    FAILED = enum.auto()  # no response, an error status, or an answer without a product
    GONE = enum.auto()  # a 404 or 410
    # No answer that counts: not sent (robots.txt, a redirect target already
    # fetched), or redirected to another page, which drops a product like a 404
    SKIPPED = enum.auto()


@dataclass
class Fetched:
    """What fetching the listed products' documents came to."""

    failed: int  # listed products that failed
    gone: int  # documents that answered 404 or 410
    # Every listed product entry, in listing order, when the .json URLs 404ed while
    # a product's page answered; their documents weren't all requested
    pages: list[str] | None = None


class ListedCollection(NamedTuple):
    collection: dict[str, Any]  # an entry of /collections.json
    handle: str
    page_url: str  # the list page it came from, after redirects


class CollectionList(NamedTuple):
    entries: list[ListedCollection]
    complete: bool  # False if a page failed or repeated before the end


class Paged(NamedTuple):
    outcome: Paging
    origin: str  # where the last response came from, after redirects
    requests: int
    found: int  # products not seen before


@dataclass
class Seen:
    """The products read so far: by handle (lowercased), to skip a sitemap entry
    before fetching it, and by ID, to drop a copy only the fetch reveals, such as one
    listed under a translated handle."""

    handles: set[str] = field(default_factory=set)
    ids: set[str] = field(default_factory=set)


class StoreSitemap:
    """The store's own sitemap product entries, walked once and shared: bulk paging
    lists them to check whether its list really ended, and the steps past bulk read
    the same listing instead of walking the sitemap again (the session requests a
    URL only once).

    Listing passes over the copies of Shopify's own child sitemaps that a store
    selling in several markets has under every locale (/en-ca/sitemap_products_1.xml):
    their entries are localized, so they never name a handle to compare. They are
    read only if the entries are fetched. Other nested child sitemaps, such as a
    headless storefront's /sitemap/products/1.xml, are listed.

    ``handles()``, ``missing()`` and ``root_ok`` are about /sitemap.xml alone. Only
    ``locs(robots=True)`` goes on to the sitemaps robots.txt names when /sitemap.xml
    couldn't be read, as a headless storefront's may not exist.
    """

    def __init__(self, ctx: StoreContext) -> None:
        self._ctx = ctx
        self._walk = _sitemap_walk(ctx, self._follow)
        self._listed: list[str] | None = None
        # Child sitemaps passed over while listing; None when not listing
        self._deferred: list[str] | None = None
        self._robots_walks: list[sitemap.SitemapWalk] = []

    def _follow(self, child: str) -> bool:
        if not _follow_child(child):
            return False
        if self._deferred is not None and _locale_copy(child):
            self._deferred.append(child)
            return False
        return True

    async def handles(self) -> set[str] | None:
        """The listed products' handles, or None if the sitemap couldn't be read."""
        if self._listed is None:
            self._deferred = []
            self._listed = [loc async for loc in _product_locs(self._walk)]
        if not self._walk.root_ok:
            return None
        return {h for loc in self._listed if (h := _listed_handle(loc))}

    async def missing(self, seen: Seen) -> set[str] | None:
        """Listed products not read yet, or None if the sitemap couldn't be read."""
        handles = await self.handles()
        return None if handles is None else handles - seen.handles

    async def locs(self, *, robots: bool = False) -> AsyncIterator[str]:
        """Every product entry: those already listed, then the rest of the sitemap,
        then, with ``robots`` and /sitemap.xml unreadable, the product sitemaps
        robots.txt names."""
        async for loc in self._sitemap_locs():
            yield loc
        if robots and not self._walk.root_ok:
            for url in await self._robots_sitemaps():
                walk = sitemap.iter_locs(self._ctx.session, url, self._follow)
                self._robots_walks.append(walk)
                async for loc in _product_locs(walk):
                    yield loc

    async def _sitemap_locs(self) -> AsyncIterator[str]:
        """/sitemap.xml's product entries: those already listed, then the rest."""
        if self._listed is None:
            async for loc in _product_locs(self._walk):
                yield loc
            return
        for loc in self._listed:
            yield loc
        deferred, self._deferred = self._deferred or [], None
        async for loc in _product_locs(self._walk, self._walk.walk_children(deferred)):
            yield loc

    async def _robots_sitemaps(self) -> list[str]:
        """The on-site sitemaps robots.txt names, only the product sitemaps if it
        names any (``generic._prefer_products``), /sitemap.xml left out."""
        # _generic imports this module's names (through _woocommerce)
        from shopify_spy import _generic as generic

        ctx = self._ctx
        rules = await ctx.session.registry.robots(ctx.url, ctx.session)
        robots_url = f"{ctx.url}/robots.txt"
        site = _site(hostname(ctx.url))
        listed: list[str] = []
        for value in rules.sitemaps:
            try:
                url = urllib.parse.urljoin(robots_url, value)
            except ValueError:
                continue
            on_site = _site(hostname(url)) == site
            if on_site and url not in listed and url != self._walk.sitemap_url:
                listed.append(url)
        if listed:
            logger.info("%s: /sitemap.xml unread; reading robots.txt's %s", ctx.url, listed)
        return generic._prefer_products(listed)

    @property
    def root_ok(self) -> bool:
        """Whether /sitemap.xml was read."""
        return self._walk.root_ok

    @property
    def listed_ok(self) -> bool:
        """Whether /sitemap.xml or a sitemap robots.txt names was read."""
        return self.root_ok or any(w.root_ok for w in self._robots_walks)

    @property
    def roots(self) -> list[str]:
        """The top-level sitemaps read."""
        return [w.sitemap_url for w in (self._walk, *self._robots_walks) if w.root_ok]

    @property
    def unread(self) -> bool:
        """Whether a child sitemap, or a sitemap robots.txt names, couldn't be read."""
        robots_unread = any(w.unread or not w.root_ok for w in self._robots_walks)
        return bool(self._walk.unread) or robots_unread


async def run(ctx: StoreContext, emit: Emit) -> bool:
    """Emit a store's products (and collections, if enabled).

    Returns whether the catalog was covered: False when the bulk endpoint stopped
    partway and the sitemap couldn't fill the gap, or when the collection list asked
    for couldn't be read to its end.
    """
    seen = Seen()
    store_sitemap = StoreSitemap(ctx)
    covered = True
    own_bulk = Paging.FAILED  # the store's own /products.json
    base = ctx.url
    # Lists read from the myshopify.com domain, once it found products, use its kind
    # and emit items under the store's own domain
    kind = STORE
    listing_emit = emit
    collections: CollectionList | None = None
    if ctx.products:
        url = get_bulk_products_url(ctx.url)
        # Detection's /products.json probe, when it requested this page
        page_1 = ctx.take_prefetched(url, count=True, success=True)
        paged = await _page_products(
            ctx, emit, seen, url, "Bulk", first_response=page_1, sitemap=store_sitemap
        )
        own_bulk = paged.outcome
        if own_bulk is Paging.NOT_FOUND and not hostname(ctx.url).endswith(".myshopify.com"):
            rehosted = await _myshopify_bulk(ctx, emit, seen, paged.origin, store_sitemap)
            if rehosted is not None:
                paged, listing_emit = rehosted
                kind = MYSHOPIFY
        base = paged.origin
        if paged.outcome is not Paging.COMPLETE:
            covered, collections = await _past_bulk(
                ctx, emit, seen, paged, store_sitemap, kind=kind, listing_emit=listing_emit
            )
    if ctx.collections:
        if collections is None:
            collections = await _collection_list(ctx, base, kind=kind)
        await _emit_collections(ctx, listing_emit, collections.entries)
        covered = covered and collections.complete
    if ctx.items == 0 and own_bulk is Paging.NOT_FOUND:
        await ctx.probe_platform("/wp-json/", _looks_like_woocommerce, "woocommerce")
    return covered


async def _myshopify_bulk(
    ctx: StoreContext, emit: Emit, seen: Seen, own_origin: str, store_sitemap: StoreSitemap
) -> tuple[Paged, Emit] | None:
    """Page /products.json on the myshopify.com domain the homepage names (issue #92).

    Returns how paging went and the emit that puts items under ``own_origin``, or None
    if it found no products. With --bail, the homepage and the wait for the first item
    are limited to half the store's remaining bail time, since the homepage may be slow
    and the shared myshopify.com slot busy or paused by other stores; the rest is left
    to the sitemap.
    """
    scheme = urllib.parse.urlsplit(ctx.url).scheme
    left = ctx.session.bail_time_left()
    budget = None if left is None else left / 2
    deadline = asyncio.timeout(budget)
    host = None

    def on_first() -> None:
        ctx.products_from = host
        deadline.reschedule(None)  # never cut short a paging that produces items

    listing_emit = _rehosted(emit, own_origin, on_first)
    try:
        async with deadline:
            handle = await _myshopify_handle(ctx, own_origin)
            if handle is None:
                return None
            host = f"{handle}.myshopify.com"
            url = get_bulk_products_url(f"{scheme}://{host}")
            paged = await _page_products(
                ctx,
                listing_emit,
                seen,
                url,
                "myshopify.com bulk",
                kind=MYSHOPIFY,
                sitemap=store_sitemap,
            )
    except TimeoutError:
        if not deadline.expired():
            raise
        source = host or f"{own_origin}/"
        logger.info(
            "%s: no answer from %s within %.1fs, using the sitemap", ctx.url, source, budget
        )
        return None
    return (paged, listing_emit) if paged.found > 0 else None


async def _myshopify_handle(ctx: StoreContext, base: str) -> str | None:
    """The one myshopify.com handle the homepage names, or None if it names none or several.

    Detection's homepage is reused when there is one. It is keyed by the store's URL,
    not ``base``: it followed the same redirect (apex to www) that ``base`` comes from.
    """
    url = f"{base}/"
    response = ctx.take_prefetched(f"{ctx.url}/", count=False)
    if response is None:
        try:
            response = await ctx.session.get(url, kind=FALLBACK)
        except RequestFailed as exc:
            logger.info("Homepage failed for %s: %s", url, exc)
            return None
    if response is None or not response.ok:
        status = "skipped" if response is None else f"returned {response.status}"
        logger.info("Homepage %s for %s", status, url)
        return None
    handles = sorted(set(MYSHOPIFY_HANDLE.findall(response.text.lower())))
    if len(handles) != 1:
        named = ", ".join(f"{h}.myshopify.com" for h in handles) or "none"
        logger.info("Homepage %s names %d myshopify.com domains (%s)", url, len(handles), named)
        return None
    logger.info("Trying %s.myshopify.com for the products of %s", handles[0], base)
    return handles[0]


def _rehosted(emit: Emit, own_origin: str, on_first: Callable[[], None]) -> Emit:
    """Emit items under ``own_origin``, whatever host they were read from.

    ``on_first`` runs before the first item is emitted, so what it records survives
    the StopStore or ShutdownRequested that emitting may raise.
    """
    own = urllib.parse.urlsplit(own_origin)
    first = True

    async def rehost(item: dict[str, Any]) -> None:
        nonlocal first
        parts = urllib.parse.urlsplit(item["url"])
        item["url"] = urllib.parse.urlunsplit(parts._replace(scheme=own.scheme, netloc=own.netloc))
        item["store"] = own.netloc
        if first:
            first = False
            on_first()
        await emit(item)

    return rehost


def _raise_if_none_read(ctx: StoreContext, failed: int) -> None:
    """Fail the store when listed products failed and nothing came out at all, so it
    isn't reported as ``empty`` (a store with no products)."""
    if failed and not ctx.items:
        raise ShopifyError(f"none of the store's listed products could be read ({failed} failed)")


async def _past_bulk(
    ctx: StoreContext,
    emit: Emit,
    seen: Seen,
    paged: Paged,
    store_sitemap: StoreSitemap,
    *,
    kind: RequestKind = STORE,
    listing_emit: Emit | None = None,
) -> tuple[bool, CollectionList | None]:
    """Find the products bulk didn't reach: collections past the limit, then the sitemap.

    Collections are read with ``kind`` and emitted with ``listing_emit`` (default
    ``emit``); the sitemap is always the store's own.

    Returns whether the catalog was covered, and the collection list if it was read.
    """
    listing_emit = listing_emit or emit
    collections = None
    if paged.outcome is Paging.CAPPED and ctx.item_limit is None:
        # List the sitemap first, so collections know which products are missing
        listed = await store_sitemap.handles()
        collections = await _collections(ctx, listing_emit, seen, paged.origin, listed, kind=kind)
        # Collections read products, so the headless check never switches here
        failed = (await _fetch_documents(ctx, emit, store_sitemap.locs(), seen)).failed
        _raise_if_none_read(ctx, failed)
        return store_sitemap.root_ok and not store_sitemap.unread and not failed, collections
    if paged.outcome is Paging.CAPPED:
        # With an item limit the catalog may be far bigger than needed (millions of
        # products), so don't read the whole sitemap up front; it's streamed below
        collections = await _collections(ctx, listing_emit, seen, paged.origin, None, kind=kind)
    none_read = not seen.handles  # before the sitemap's products are added
    # Only with nothing from any bulk list: one that read products ended its paging
    # on /sitemap.xml alone, and keeps that
    locs = store_sitemap.locs(robots=none_read)
    fetched = await _fetch_documents(ctx, emit, locs, seen)
    if fetched.pages is not None:
        reason = f"{fetched.gone} listed product .json URLs answered 404 or 410"
        return await _product_pages(ctx, emit, fetched.pages, reason, store_sitemap), collections
    _raise_if_none_read(ctx, fetched.failed)
    covered = (none_read or store_sitemap.root_ok) and not store_sitemap.unread
    return covered and not fetched.failed, collections


def is_product_page(url: str) -> bool:
    """Whether a listed URL is a product's page: its path has /products/."""
    return "/products/" in urllib.parse.urlsplit(url).path


async def _product_pages(
    ctx: StoreContext, emit: Emit, urls: list[str], reason: str, store_sitemap: StoreSitemap
) -> bool:
    """Read the listed product pages' schema.org Product data as ``generic`` does,
    since their .json URLs couldn't be read (``reason``); returns whether the
    catalog was covered. With no item, raise ShopifyError naming both reasons."""
    # _generic imports this module's names (through _woocommerce), _wix _generic's
    from shopify_spy import _generic as generic
    from shopify_spy._wix import _sitemap_outcome

    logger.warning("Shopify %s: %s; reading product pages instead", ctx.url, reason)
    ctx.no_item_reason = reason
    # One page per product: a market's copy (/en-ca/products/x) is the same product
    pages: dict[str, str] = {}
    for url in urls:
        pages.setdefault(product_handle(url) or url, url)
    stats = ctx.session.stats
    before = (stats.successes, Counter(stats.by_status), stats.robots_disallowed)
    emitted = False

    async def emit_page(item: dict[str, Any]) -> None:
        nonlocal emitted
        # Set before the first item is handed off, so it survives a StopStore
        ctx.products_from = "product pages"
        emitted = True
        await emit(item)

    # read_pages reads the URLs given and never walks the listing, so the listing
    # carries what the Shopify walk found
    listing = generic._Listing(ctx, keep=is_product_page)
    listing.roots = store_sitemap.roots
    listing.complete = store_sitemap.listed_ok and not store_sitemap.unread
    try:
        # hint=False: generic's wrong-platform probe would suggest Shopify itself
        complete = await generic.read_pages(
            ctx,
            emit_page,
            platform="shopify",
            source="product_page",
            keep=is_product_page,
            product_shape="/products/<handle>",
            listing=listing,
            urls=list(pages.values()),
            reason_prefix=reason,
            hint=False,
        )
    except generic.GenericError as exc:
        text = str(exc)
        raise ShopifyError(
            text if text.startswith(f"{reason}; ") else f"{reason}; {text}"
        ) from None
    if emitted:
        return complete
    raise ShopifyError(f"{reason}; no product pages read ({_sitemap_outcome(stats, *before)})")


async def _page_products(
    ctx: StoreContext,
    emit: Emit,
    seen: Seen,
    url: str,
    label: str,
    *,
    overlapping: bool = False,
    remaining: set[str] | None = None,
    kind: RequestKind = STORE,
    first_response: Response | None = None,
    sitemap: StoreSitemap | None = None,
) -> Paged:
    """Page through a product list from its first page.

    A failed request, non-2xx, non-JSON or an empty first page stops paging
    partway. A short page doesn't end the list: Shopify can answer with fewer than
    250 products, or even an empty page, before the end (issue #181). Page 100 is
    as far as Shopify goes (page 101 answers 400).

    Without a ``sitemap`` an empty page ends the list. With one (the bulk list), the
    sitemap is listed at the first empty page: if it lists products not read yet,
    paging goes on past empty pages until an empty page comes once they are all
    read, which ends the list, or until EMPTY_RUN empty pages in a row or page 100,
    which stops it partway so the sitemap fetches the rest.

    An ``overlapping`` list (a collection) shares products with lists paged before
    it, so only products not seen yet are emitted. It is paged to the end even
    when its first pages add nothing: a collection in the bulk order repeats the
    bulk window first, and its new products come after. It stops early once
    ``remaining``, the products still being looked for, is empty.

    ``first_response``, when given, is the first page's response, already fetched.
    """
    base = origin(url)
    pages = found = empty_run = 0
    previous: set[str] = set()

    def done(outcome: Paging) -> Paged:
        return Paged(outcome, base, pages, found)

    while True:
        try:
            response = await _fetched(ctx, url, kind, first_response)
        except RequestFailed as exc:
            pages += 1
            logger.info("%s failed for %s: %s", label, url, exc)
            return done(Paging.FAILED)
        first_response = None
        if response is None:  # not sent: robots.txt or an already fetched redirect target
            logger.info("%s skipped for %s", label, url)
            return done(Paging.FAILED)
        pages += 1
        first = pages == 1
        base = origin(response.url)
        products = _listed_products(response, label, url, first)
        if isinstance(products, Paging):
            return done(products)
        if not products:
            if sitemap is None:
                return done(Paging.COMPLETE)
            # The listing is read once; later empty pages subtract what was read since
            remaining = await sitemap.missing(seen)
            empty_run += 1
            if ended := _empty_page_ends(label, response.url, remaining, empty_run, pages):
                return done(ended)
            url = next_page_url(response.url)
            continue
        empty_run = 0
        products = [p for p in products if isinstance(p, dict)]
        handles = {str(p["handle"]).lower() for p in products if p.get("handle")}
        new = handles - seen.handles
        logger.info(
            "%s: %d products (%d new) from %s", label, len(products), len(new), response.url
        )
        # A server that ignores `page` would otherwise repeat this page forever. A
        # repeated bulk page says nothing about the products past it, so the sitemap
        # still has to fill the gap; a collection's are left to the sitemap anyway
        if _repeated(handles, previous, new, overlapping=overlapping):
            logger.warning("%s page repeated earlier products; stopping at %s", label, response.url)
            return done(Paging.COMPLETE if overlapping else Paging.FAILED)
        previous = handles
        seen.handles |= handles
        found += len(new)
        if remaining is not None:
            remaining -= new
        # Without a handle a collection's product can't be told apart from one already
        # emitted, so it's left to the bulk list, which emits its handle-less products
        emitted = _unemitted(products, new, handleless=not overlapping)
        # Only emitted products' IDs: one a collection leaves out is read from the sitemap
        seen.ids |= {str(p["id"]) for p in emitted if p.get("id") is not None}
        await _emit_products(ctx, emit, emitted, response.url)
        # The bulk list pages on to an empty page: products the sitemap leaves out
        # (hidden from search, or too new to be listed) may come after its last one
        if remaining == set() and sitemap is None:
            return done(Paging.COMPLETE)
        if pages >= MAX_PAGES:
            logger.info("%s reached Shopify's 100-page limit at %s", label, response.url)
            return done(Paging.CAPPED)
        url = next_page_url(response.url)


def _repeated(handles: set[str], previous: set[str], new: set[str], *, overlapping: bool) -> bool:
    """Whether a page repeats earlier products: a collection page the one before it,
    a bulk page when none of its products is new."""
    return bool(handles) and (handles == previous if overlapping else not new)


async def _emit_products(
    ctx: StoreContext, emit: Emit, products: list[dict[str, Any]], page_url: str
) -> None:
    """Emit a list page's products under the host that answered it."""
    parsed = urllib.parse.urlsplit(page_url)
    base_url = f"{parsed.scheme}://{parsed.netloc}/products/"
    for product in products:
        await emit(
            {
                "product": product,
                "url": f"{base_url}{product.get('handle', '')}.json",
                "store": parsed.netloc,
                "platform": "shopify",
                "image_urls": image_urls(product, ctx.images),
            }
        )


def _empty_page_ends(
    label: str, url: str, missing: set[str] | None, empty_run: int, pages: int
) -> Paging | None:
    """How an empty bulk page ends paging, or None to page on, given the sitemap's
    products not read yet (``missing``, None if the sitemap couldn't be read)."""
    if not missing:
        return Paging.COMPLETE
    if empty_run >= EMPTY_RUN or pages >= MAX_PAGES:
        logger.info("%s ended at %s with %d sitemap products unread", label, url, len(missing))
        return Paging.FAILED
    if empty_run == 1:
        logger.info(
            "%s empty at %s, but the sitemap lists %d products not read yet; paging on",
            label,
            url,
            len(missing),
        )
    return None


async def _fetched(
    ctx: StoreContext, url: str, kind: RequestKind, prefetched: Response | None
) -> Response | None:
    """``prefetched`` if there is one, else the response to a fresh request."""
    return prefetched if prefetched is not None else await ctx.session.get(url, kind=kind)


def _unemitted(
    products: list[dict[str, Any]], new: set[str], *, handleless: bool
) -> list[dict[str, Any]]:
    """The first product per handle in ``new`` (lowercased), so a page overlapping
    an earlier one doesn't emit its products twice; ``handleless`` keeps products
    without a handle."""
    kept: list[dict[str, Any]] = []
    pending = set(new)
    for product in products:
        handle = str(product.get("handle") or "").lower()
        if handle in pending or (handleless and not handle):
            pending.discard(handle)
            kept.append(product)
    return kept


def _listed_products(response: Response, label: str, url: str, first: bool) -> list[Any] | Paging:
    """A list page's products, empty past the first page at the end of the list, or
    how paging ends on an answer that isn't a list page."""
    if (unlisted := _unlisted(response, label, url, first)) is not None:
        return unlisted
    data = response.json_or_none()
    products = data.get("products") if isinstance(data, dict) else None
    if not isinstance(products, list) or (first and not products):
        logger.info("%s empty for %s", label, url)
        return Paging.FAILED
    return products


def _unlisted(response: Response, label: str, url: str, first: bool) -> Paging | None:
    """How paging ends on a response that can't be a product list, or None if it can."""
    if urllib.parse.urlsplit(response.url).path == "/password":
        logger.info("%s is password protected at %s", label, response.url)
        return Paging.FAILED
    if not response.ok:
        logger.info("%s returned %d for %s", label, response.status, url)
        return Paging.NOT_FOUND if first and response.status == 404 else Paging.FAILED
    return None


async def _collections(
    ctx: StoreContext,
    emit: Emit,
    seen: Seen,
    base: str,
    listed: set[str] | None,
    *,
    kind: RequestKind = STORE,
) -> CollectionList | None:
    """Get past the bulk limit through collections, each with its own 25,000 limit.

    /collections/all lists the catalog in another order than /products.json, then
    collections from /collections.json are paged, largest first, a few at a time.
    The sitemap fetches each missing product with one request, so a list is paged
    only while it could save requests: while more of the sitemap's products
    (``listed``, None if it couldn't be read) are missing than the list has pages,
    and until the last YIELD_WINDOW collections found less than a product per
    page. Products in no collection are left to the sitemap.

    Returns /collections.json's entries, or None if it wasn't read. The session
    requests a URL only once, so collection items are built from this list.
    """

    remaining = None if listed is None else listed - seen.handles

    def cheaper_one_by_one(pages: int) -> bool:
        return remaining is not None and len(remaining) <= pages

    if cheaper_one_by_one(MAX_PAGES):
        logger.info("Bulk stopped at the 25,000-product limit; %d missing", len(remaining or ()))
        return None
    logger.info("Bulk stopped at Shopify's 25,000-product limit; paging collections")

    async def page(path: str, label: str) -> Paged:
        url = get_bulk_products_url(base, path=path)
        return await _page_products(
            ctx, emit, seen, url, label, overlapping=True, remaining=remaining, kind=kind
        )

    await page("/collections/all/products.json", "Collection all")
    if remaining == set():
        logger.info("Collections found every product in the sitemap")
        return None
    collections = await _collection_list(ctx, base, kind=kind)
    queue = deque(_collection_handles(collections.entries))
    recent: deque[Paged] = deque(maxlen=YIELD_WINDOW)

    def worthwhile() -> bool:
        if remaining == set():
            return False
        if len(recent) < YIELD_WINDOW:
            return True
        return sum(p.found for p in recent) >= sum(p.requests for p in recent)

    async def worker() -> None:
        while queue and worthwhile():
            handle, count = queue.popleft()
            # A missing count is a single page until proven otherwise; the empty page
            # that ends the list is a request too
            pages = max(1, -(-count // BULK_PAGE_SIZE)) + 1
            if cheaper_one_by_one(min(MAX_PAGES, pages)):
                continue
            path = f"/collections/{urllib.parse.quote(handle)}/products.json"
            recent.append(await page(path, f"Collection {handle}"))

    async with asyncio.TaskGroup() as tg:
        for _ in range(COLLECTION_CONCURRENCY):
            tg.create_task(worker())
    if remaining == set():
        logger.info("Collections found every product in the sitemap")
    elif queue:
        logger.info("Collections stopped paying off; skipped the last %d", len(queue))
    return collections


async def _collection_list(
    ctx: StoreContext, base: str, *, kind: RequestKind = STORE
) -> CollectionList:
    """Every entry of the paged /collections.json, once per handle.

    A failed or repeated page is logged and ends the list with what was read so far,
    marked incomplete.
    """
    collections: dict[str, ListedCollection] = {}
    complete = False
    previous: list[Any] = []
    url = get_bulk_products_url(base, path="/collections.json")
    for _ in range(MAX_PAGES):
        fetched = await _collection_page(ctx, url, kind=kind)
        if fetched is None:
            break
        page, page_url = fetched
        if page and page == previous:
            logger.warning("Collection list page repeated the last one at %s", page_url)
            break  # a server that ignores `page`
        previous = page
        for collection in page:
            if isinstance(collection, dict) and collection.get("handle"):
                handle = str(collection["handle"])
                collections.setdefault(handle, ListedCollection(collection, handle, page_url))
        if len(page) < BULK_PAGE_SIZE:  # the last page, maybe empty
            complete = True
            break
        url = next_page_url(page_url)
    logger.info("Collection list: %d collections", len(collections))
    return CollectionList(list(collections.values()), complete)


async def _collection_page(
    ctx: StoreContext, url: str, *, kind: RequestKind = STORE
) -> tuple[list[Any], str] | None:
    """One page of /collections.json and its URL after redirects, or None if it failed."""
    try:
        response = await ctx.session.get(url, kind=kind)
    except RequestFailed as exc:
        logger.info("Collection list failed for %s: %s", url, exc)
        return None
    if response is None or not response.ok:
        status = "skipped" if response is None else f"returned {response.status}"
        logger.info("Collection list %s for %s", status, url)
        return None
    data = response.json_or_none()
    page = data.get("collections") if isinstance(data, dict) else None
    return (page, response.url) if isinstance(page, list) else None


def _collection_handles(collections: list[ListedCollection]) -> list[tuple[str, int]]:
    """(handle, products count) of the collections worth paging, largest first.

    Empty collections and "all" are left out; a missing count is -1.
    """
    handles = []
    for collection, handle, _ in collections:
        count = collection.get("products_count")
        # A missing count sorts last but is still paged
        count = count if isinstance(count, int) else -1
        if count != 0 and handle.lower() != "all":
            handles.append((handle, count))
    return sorted(handles, key=lambda hn: -hn[1])


async def _emit_collections(
    ctx: StoreContext, emit: Emit, collections: list[ListedCollection]
) -> None:
    """Emit each listed collection; /collections/<handle>.json answers 429 (issue #64),
    so the list entry is used instead."""
    for collection, handle, page_url in collections:
        parts = urllib.parse.urlsplit(page_url)
        handle = urllib.parse.quote(handle)
        await emit(
            {
                "collection": collection,
                "url": f"{parts.scheme}://{parts.netloc}/collections/{handle}.json",
                "store": parts.netloc,
                "platform": "shopify",
                "image_urls": image_urls(collection, ctx.images),
            }
        )


def _listed_handle(loc: str) -> str | None:
    """A sitemap product's handle, unless it's a localized URL (/fr/products/...),
    whose handle may be translated and never match a product's own."""
    path = urllib.parse.urlsplit(loc).path
    return product_handle(loc) if path.startswith("/products/") else None


def _follow_child(child: str) -> bool:
    """Skip Shopify child sitemaps that can't list products."""
    name = urllib.parse.urlsplit(child).path.rsplit("/", 1)[-1]
    return not name.startswith(SKIPPED_CHILD_SITEMAPS)


def _locale_copy(child: str) -> bool:
    """Whether a child sitemap is a locale's copy of one of Shopify's own
    (/en-ca/sitemap_products_1.xml)."""
    path = urllib.parse.urlsplit(child).path
    return path.count("/") > 1 and path.rsplit("/", 1)[-1].startswith("sitemap_")


def _sitemap_walk(
    ctx: StoreContext, follow: Callable[[str], bool] = _follow_child
) -> sitemap.SitemapWalk:
    return sitemap.iter_locs(ctx.session, get_sitemap_url(ctx.url), follow)


async def _product_locs(
    walk: sitemap.SitemapWalk, locs: AsyncIterator[str] | None = None
) -> AsyncIterator[str]:
    """The store's own product entries among ``locs`` (default: the whole walk)."""
    async for loc in walk if locs is None else locs:
        parts = urllib.parse.urlsplit(loc)
        if (parts.hostname or "").lower() in walk.hosts and "/products/" in parts.path:
            yield loc


async def _fetch_documents(
    ctx: StoreContext, emit: Emit, locs: AsyncIterator[str], seen: Seen
) -> Fetched:
    """Fetch each entry's JSON document once per product: an entry whose handle was
    seen is skipped, and a document whose product ID was seen isn't emitted.

    Counts how many listed products failed: no response, an error status other
    than 404 or 410, or an answer without a product, unless another locale's entry
    with the same handle was read (a failed copy under a translated handle can't be
    matched to its product, so it still counts). A 404, a 410 or a redirect to
    another page means the product no longer exists.

    While nothing is read, the 404s and 410s are checked against a product's page
    (``_HeadlessCheck``); once it answers, the rest of the entries are listed
    without fetching their documents, and returned as ``pages``.
    """
    docs = _Documents(ctx, emit, seen)
    queued: list[str] = []
    pages: list[str] | None = None
    async with asyncio.TaskGroup() as tg:
        async for loc in locs:
            handle = product_handle(loc)
            if not docs.claim(handle):
                continue
            # Take the slot before creating the task, so a huge sitemap doesn't
            # queue one task per entry
            await docs.limiter.acquire()
            if await docs.headless():
                docs.limiter.release()
                # The walk can't be restarted, so the rest is listed now
                pages = [*queued, loc] + [rest async for rest in locs]
                break
            queued.append(loc)
            docs.start(tg, loc, handle)
    # A store listing fewer products than FETCH_CONCURRENCY queues them all before
    # any answer is counted
    if pages is None and await docs.check.confirmed():
        pages = queued
    failed = len(docs.unread)
    if failed and pages is None:
        logger.warning("%d listed products couldn't be read", failed)
    return Fetched(failed, docs.check.gone, pages)


class _Documents:
    """The document fetches of one ``_fetch_documents`` call."""

    def __init__(self, ctx: StoreContext, emit: Emit, seen: Seen) -> None:
        self.ctx = ctx
        self.emit = emit
        self.seen = seen
        self.limiter = asyncio.Semaphore(FETCH_CONCURRENCY)
        # Failed products no other entry read: by handle, or by URL for an entry without one
        self.unread: set[str] = set()
        self.check = _HeadlessCheck(ctx)
        self.in_flight: set[asyncio.Task[None]] = set()

    def claim(self, handle: str | None) -> bool:
        """Whether to fetch an entry with ``handle``: not if the product was seen."""
        if handle is None:
            return True
        if handle in self.seen.handles:
            return False
        # Claimed before the fetch, so a sitemap that lists the product again under
        # each locale (/en-ca/products/<handle>) doesn't fetch it again
        self.seen.handles.add(handle)
        return True

    def start(self, tg: asyncio.TaskGroup, loc: str, handle: str | None) -> None:
        task = tg.create_task(self._fetch(loc, handle or loc, handle))
        self.in_flight.add(task)
        task.add_done_callback(self.in_flight.discard)

    async def headless(self) -> bool:
        """Whether a headless check came due and confirmed. The fetches in flight
        are waited for first: one that reads a product ends it."""
        if not self.check.due():
            return False
        if self.in_flight:
            await asyncio.wait(set(self.in_flight))
        return await self.check.confirmed()

    async def _fetch(self, loc: str, key: str, handle: str | None) -> None:
        # The slot is held until the item is handed off, so a paused consumer
        # stops the fetching too
        try:
            outcome = await _fetch_document(self.ctx, self.emit, loc + ".json", self.seen)
        except RequestFailed as exc:
            logger.info("Request failed: %s", exc)
            outcome = Fetch.FAILED
        finally:
            self.limiter.release()
        self.check.note(loc, outcome)
        if outcome is Fetch.FAILED:
            self.unread.add(key)
            if handle is not None:
                # Released, so a later entry for the product (another locale's) is tried
                self.seen.handles.discard(handle)
        elif outcome is Fetch.READ:
            self.unread.discard(key)


class _HeadlessCheck:
    """Whether the listed products' .json URLs 404 because the storefront is
    headless: their documents answer 404 or 410 and nothing was read, while a
    product's page answers (issue #182).

    Due once the 404s and 410s reach the next HEADLESS_CHECK_AFTER value, and once
    more after the listing ends unless the last check saw the same count. Each
    check requests the page of the last product whose .json was gone (PROBE: not
    counted and not deduped, so the page is read again if the check confirms).
    """

    def __init__(self, ctx: StoreContext) -> None:
        self.ctx = ctx
        self.read = 0
        self.gone = 0
        self.last_gone: str | None = None
        self._next = 0  # index of the next HEADLESS_CHECK_AFTER value
        self._checked_at: int | None = None  # ``gone`` at the last check

    def note(self, loc: str, outcome: Fetch) -> None:
        if outcome is Fetch.READ:
            self.read += 1
        elif outcome is Fetch.GONE:
            self.gone += 1
            self.last_gone = loc

    def _nothing_read(self) -> bool:
        return self.read == 0 and self.ctx.items == 0

    def due(self) -> bool:
        """Whether the 404s and 410s reached the next value with nothing read."""
        after = HEADLESS_CHECK_AFTER
        return self._next < len(after) and self.gone >= after[self._next] and self._nothing_read()

    async def confirmed(self) -> bool:
        """Whether nothing was read and the last gone product's page answers 2xx
        without redirecting elsewhere (a password page, a collection)."""
        while (
            self._next < len(HEADLESS_CHECK_AFTER) and HEADLESS_CHECK_AFTER[self._next] <= self.gone
        ):
            self._next += 1
        loc = self.last_gone
        if loc is None or not self._nothing_read() or self.gone == self._checked_at:
            return False
        self._checked_at = self.gone
        try:
            response = await self.ctx.session.get(loc, kind=PROBE)
        except RequestFailed as exc:
            logger.info("Product page check failed for %s: %s", loc, exc)
            return False
        if response is None or not response.ok or moved_away(loc, response):
            answer = "skipped" if response is None else f"{response.status} {response.url}"
            logger.info("%d product .json URLs gone, and so is %s (%s)", self.gone, loc, answer)
            return False
        logger.info("%d product .json URLs gone, but %s answered", self.gone, loc)
        return True


async def _fetch_document(ctx: StoreContext, emit: Emit, url: str, seen: Seen) -> Fetch:
    """Fetch and emit one listed product's document unless its product ID was seen."""
    response = await ctx.session.get(url)
    if response is None:
        return Fetch.SKIPPED
    data, missed = _listed_document(response, url)
    if data is None:
        if missed:
            return Fetch.FAILED
        return Fetch.GONE if response.status in GONE else Fetch.SKIPPED
    product_id = str(data["product"]["id"])
    if product_id in seen.ids:
        logger.debug("Product %s was already read; skipping %s", product_id, url)
        return Fetch.READ
    seen.ids.add(product_id)
    data["url"] = response.url
    data["store"] = urllib.parse.urlsplit(response.url).netloc
    data["platform"] = "shopify"
    data["image_urls"] = image_urls(data, ctx.images)
    await emit(data)
    return Fetch.READ


def _listed_document(response: Response, url: str) -> tuple[dict[str, Any] | None, bool]:
    """A listed product's document from its answer to ``url``, else None and whether
    the product counts as failed rather than gone."""
    if not response.ok:
        if response.status in GONE:
            return None, False
        logger.info("Product returned %d for %s", response.status, url)
        return None, True
    data = response.json_or_none()
    if _is_product_document(data):
        return data, False
    if urllib.parse.urlsplit(response.url).path != urllib.parse.urlsplit(url).path:
        # A stale sitemap entry the store redirects elsewhere (a collection, the
        # homepage): the product no longer exists, like a 404
        logger.info("Product %s redirected to %s", url, response.url)
        return None, False
    # A 2xx can still be an error document ({"errors": ...}) or a page
    logger.warning("No product in the response from %s", url)
    return None, True


def _is_product_document(data: Any) -> bool:
    """Whether a /products/<handle>.json answer holds a product: ``{"product": {"id": ...}}``."""
    product = data.get("product") if isinstance(data, dict) else None
    return isinstance(product, dict) and product.get("id") is not None


def _looks_like_woocommerce(data: Any) -> bool:
    return isinstance(data, dict) and ("namespaces" in data or "routes" in data)
