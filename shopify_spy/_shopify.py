"""Shopify: bulk /products.json first, then collections past the 25,000 limit, then the sitemap.

A store whose own /products.json is a 404 (a headless storefront) is tried on the
*.myshopify.com domain its homepage names before the sitemap.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import re
import urllib.parse
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from shopify_spy import _sitemap as sitemap
from shopify_spy._fetch import Response
from shopify_spy._session import (
    FALLBACK,
    MYSHOPIFY,
    STORE,
    Emit,
    RequestFailed,
    RequestKind,
    StoreContext,
)
from shopify_spy._utils import find_all_values, hostname, next_page_url, normalize_url, origin
from shopify_spy._woocommerce import GONE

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
# Localized sitemap entries held back until the unlocalized ones are fetched, so a
# product listed both ways is emitted from its unlocalized document; past this many
# they're fetched at once, so a mostly localized sitemap doesn't wait for its end
DEFERRED_LOCALIZED_MAX = 1000

# Shopify child sitemaps that never list products; collections come from
# /collections.json, since /collections/<handle>.json answers 429 (issue #64)
SKIPPED_CHILD_SITEMAPS = (
    "sitemap_pages_",
    "sitemap_blogs_",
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
    CAPPED = enum.auto()  # a full page 100: Shopify's 25,000-item limit
    NOT_FOUND = enum.auto()  # the first page was a 404
    FAILED = enum.auto()  # anything else that stopped it partway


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
    found: int  # products not seen before, by ID


@dataclass
class Seen:
    """What the store's sources have read so far.

    A product's ID is its identity; a handle can be translated (``/fr/products/...``)
    and collide with another product's, so handles only say which unlocalized
    sitemap entries a product list already covered (issue #125).
    """

    ids: set[str] = field(default_factory=set)  # every product emitted
    handles: set[str] = field(default_factory=set)  # lowercased, named by a product list

    def empty(self) -> bool:
        """Whether no source has read a product yet."""
        return not (self.ids or self.handles)


def _product_id(product: dict[str, Any]) -> str | None:
    """A product's ID as a string, so ``7`` from a list and ``"7"`` from a document match."""
    value = product.get("id")
    return None if value is None else str(value)


async def run(ctx: StoreContext, emit: Emit) -> bool:
    """Emit a store's products (and collections, if enabled).

    Returns whether the catalog was covered: False when the bulk endpoint stopped
    partway and the sitemap couldn't fill the gap, or when the collection list asked
    for couldn't be read to its end.
    """
    seen = Seen()
    covered = True
    own_bulk = Paging.FAILED  # the store's own /products.json
    base = ctx.url
    # Lists read from the myshopify.com domain, once it found products, use its kind
    # and emit items under the store's own domain
    kind = STORE
    listing_emit = emit
    collections: CollectionList | None = None
    if ctx.products:
        paged = await _page_products(ctx, emit, seen, get_bulk_products_url(ctx.url), "Bulk")
        own_bulk = paged.outcome
        if own_bulk is Paging.NOT_FOUND and not hostname(ctx.url).endswith(".myshopify.com"):
            rehosted = await _myshopify_bulk(ctx, emit, seen, paged.origin)
            if rehosted is not None:
                paged, listing_emit = rehosted
                kind = MYSHOPIFY
        base = paged.origin
        if paged.outcome is not Paging.COMPLETE:
            covered, collections = await _past_bulk(
                ctx, emit, seen, paged, kind=kind, listing_emit=listing_emit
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
    ctx: StoreContext, emit: Emit, seen: Seen, own_origin: str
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
                ctx, listing_emit, seen, url, "myshopify.com bulk", kind=MYSHOPIFY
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
    """The one myshopify.com handle the homepage names, or None if it names none or several."""
    url = f"{base}/"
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
        walk = _sitemap_walk(ctx)
        locs = [loc async for loc in _product_locs(walk)]
        listed = {h for loc in locs if (h := _listed_handle(loc))} if walk.root_ok else None
        collections = await _collections(ctx, listing_emit, seen, paged.origin, listed, kind=kind)
        failed = await _fetch_documents(ctx, emit, _each(locs), seen)
        _raise_if_none_read(ctx, failed)
        return walk.root_ok and not walk.unread and not failed, collections
    if paged.outcome is Paging.CAPPED:
        # With an item limit the catalog may be far bigger than needed (millions of
        # products), so don't read the whole sitemap up front; it's streamed below
        collections = await _collections(ctx, listing_emit, seen, paged.origin, None, kind=kind)
    walk = _sitemap_walk(ctx)
    # Taken before the sitemap's own documents are added to ``seen``
    none_listed = seen.empty()
    failed = await _fetch_documents(ctx, emit, _product_locs(walk), seen)
    _raise_if_none_read(ctx, failed)
    return (none_listed or walk.root_ok) and not walk.unread and not failed, collections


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
) -> Paged:
    """Page through a product list from its first page.

    A failed request, non-2xx, non-JSON or an empty first page stops paging
    partway. An empty page after a full one is the end of the list, and a full
    page 100 is as far as Shopify goes (page 101 answers 400).

    An ``overlapping`` list (a collection) shares products with lists paged before
    it, so only products whose IDs weren't seen yet are emitted. It is paged to the
    end even when its first pages add nothing: a collection in the bulk order
    repeats the bulk window first, and its new products come after. It stops early
    once ``remaining``, the handles still being looked for, is empty.
    """
    base = origin(url)
    pages = found = 0
    previous: set[str] = set()  # the last page's product IDs

    def done(outcome: Paging) -> Paged:
        return Paged(outcome, base, pages, found)

    while True:
        try:
            response = await ctx.session.get(url, kind=kind)
        except RequestFailed as exc:
            pages += 1
            logger.info("%s failed for %s: %s", label, url, exc)
            return done(Paging.FAILED)
        if response is None:  # not sent: robots.txt or an already fetched redirect target
            logger.info("%s skipped for %s", label, url)
            return done(Paging.FAILED)
        pages += 1
        first = pages == 1
        base = origin(response.url)
        products = _listed_products(response, label, url, first)
        if isinstance(products, Paging):
            return done(products)
        full_page = len(products) >= BULK_PAGE_SIZE
        products = [p for p in products if isinstance(p, dict)]
        handles, page_ids = _page_keys(products, overlapping=overlapping)
        new = page_ids - seen.ids
        logger.info(
            "%s: %d products (%d new) from %s", label, len(products), len(new), response.url
        )
        # A server that ignores `page` would otherwise repeat this page forever. A
        # repeated bulk page says nothing about the products past it, so the sitemap
        # still has to fill the gap; a collection's are left to the sitemap anyway
        if page_ids and (page_ids == previous if overlapping else not new):
            logger.warning("%s page repeated earlier products; stopping at %s", label, response.url)
            return done(Paging.COMPLETE if overlapping else Paging.FAILED)
        previous = page_ids
        seen.handles |= handles
        found += len(new)
        if remaining is not None:
            remaining -= handles
        # Without an ID a collection's product can't be told apart from one already
        # emitted, so it's left to the bulk list, which emits its ID-less products
        unemitted = _unemitted(products, seen.ids, idless=not overlapping)
        await _emit_listed(ctx, emit, unemitted, response.url)
        if not full_page or remaining == set():
            return done(Paging.COMPLETE)
        if pages >= MAX_PAGES:
            logger.info("%s reached Shopify's 100-page limit at %s", label, response.url)
            return done(Paging.CAPPED)
        url = next_page_url(response.url)


def _page_keys(products: list[dict[str, Any]], *, overlapping: bool) -> tuple[set[str], set[str]]:
    """A list page's lowercased handles and its product IDs.

    A collection (``overlapping``) doesn't emit ID-less products, so their handles
    are left out, to stay unseen and be fetched from the sitemap.
    """
    handles = {
        str(p["handle"]).lower()
        for p in products
        if p.get("handle") and (not overlapping or _product_id(p) is not None)
    }
    page_ids = {pid for p in products if (pid := _product_id(p)) is not None}
    return handles, page_ids


def _listed_products(response: Response, label: str, url: str, first: bool) -> list[Any] | Paging:
    """A list page's products, or how paging ends if it has none."""
    if (unlisted := _unlisted(response, label, url, first)) is not None:
        return unlisted
    data = response.json_or_none()
    products = data.get("products") if isinstance(data, dict) else None
    if products == [] and not first:
        # The previous page was full, so the list was an exact multiple of the page size
        return Paging.COMPLETE
    if not isinstance(products, list) or not products:
        logger.info("%s empty for %s", label, url)
        return Paging.FAILED
    return products


async def _emit_listed(
    ctx: StoreContext, emit: Emit, products: list[dict[str, Any]], page_url: str
) -> None:
    """Emit products from a list page, each under its /products/<handle>.json URL."""
    parsed = urllib.parse.urlsplit(page_url)
    store = parsed.netloc
    base_url = f"{parsed.scheme}://{store}/products/"
    for product in products:
        handle = product.get("handle", "")
        await emit(
            {
                "product": product,
                "url": f"{base_url}{handle}.json",
                "store": store,
                "platform": "shopify",
                "image_urls": image_urls(product, ctx.images),
            }
        )


def _unemitted(
    products: list[dict[str, Any]], seen_ids: set[str], *, idless: bool
) -> list[dict[str, Any]]:
    """The first product per ID not in ``seen_ids``, so a page overlapping an earlier
    one, or a product read elsewhere under another handle, isn't emitted twice;
    ``idless`` keeps products without an ID.

    Each kept ID is added to ``seen_ids`` here, before any of them is emitted, so
    concurrent collection workers and later sources see it.
    """
    kept: list[dict[str, Any]] = []
    for product in products:
        product_id = _product_id(product)
        if product_id is None:
            if idless:
                kept.append(product)
        elif product_id not in seen_ids:
            seen_ids.add(product_id)
            kept.append(product)
    return kept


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
            # A missing count is a single page until proven otherwise
            if cheaper_one_by_one(min(MAX_PAGES, max(1, -(-count // BULK_PAGE_SIZE)))):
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


def _sitemap_walk(ctx: StoreContext) -> sitemap.SitemapWalk:
    def follow(child: str) -> bool:
        """Skip Shopify child sitemaps that can't list products."""
        name = urllib.parse.urlsplit(child).path.rsplit("/", 1)[-1]
        return not name.startswith(SKIPPED_CHILD_SITEMAPS)

    return sitemap.iter_locs(ctx.session, get_sitemap_url(ctx.url), follow)


async def _product_locs(walk: sitemap.SitemapWalk) -> AsyncIterator[str]:
    """The store's own product entries."""
    async for loc in walk:
        parts = urllib.parse.urlsplit(loc)
        if (parts.hostname or "").lower() in walk.hosts and "/products/" in parts.path:
            yield loc


async def _each(items: list[str]) -> AsyncIterator[str]:
    for item in items:
        yield item


def _locale(loc: str) -> str | None:
    """A localized sitemap entry's prefix (``fr`` for /fr/products/...), or None for
    any other entry, which is matched by handle like /products/..."""
    parts = urllib.parse.urlsplit(loc).path.split("/")
    return parts[1] if len(parts) > 3 and parts[2] == "products" else None


@dataclass
class _Locale:
    """A locale prefix's sitemap entries and how its recent fetches went."""

    listed: int = 0
    skipped: int = 0
    # Whether each of its last YIELD_WINDOW finished fetches emitted a product
    recent: deque[bool] = field(default_factory=lambda: deque(maxlen=YIELD_WINDOW))

    def repeats_only(self, unlocalized: int) -> bool:
        """Whether to stop fetching it: it can be a copy of the unlocalized catalog
        (listed no more often), and none of its last YIELD_WINDOW fetches emitted.

        A store listing products only under a prefix is never stopped, since its first
        entries may all name products a product list already read.
        """
        full = len(self.recent) == YIELD_WINDOW
        return self.listed <= unlocalized and full and not any(self.recent)


async def _fetch_documents(
    ctx: StoreContext, emit: Emit, locs: AsyncIterator[str], seen: Seen
) -> int:
    """Fetch each entry's JSON document and emit the products whose IDs weren't read.

    An unlocalized /products/<handle> entry is skipped without a request when a
    product list named its handle. A localized one (/fr/products/...) is always
    fetched, since a translated handle can match another product's, but only after
    the unlocalized entries (up to DEFERRED_LOCALIZED_MAX held at once), so a product
    listed both ways comes from its unlocalized document. In that last phase a locale
    whose last YIELD_WINDOW fetches emitted nothing stops (see ``_Locale``).

    Returns how many listed products failed: no response, an error status other
    than 404 or 410, or an answer without a product. A 404, a 410 or a redirect
    to another page means the product no longer exists.
    """
    documents = _Documents(ctx, emit, seen)
    async with asyncio.TaskGroup() as tg:
        async for loc in locs:
            await documents.take(tg, loc)
    async with asyncio.TaskGroup() as tg:
        await documents.fetch_deferred(tg)
    documents.log_skipped()
    if documents.failed:
        logger.warning("%d listed products couldn't be read", documents.failed)
    return documents.failed


class _Documents:
    """The sitemap documents of one ``_fetch_documents`` call."""

    def __init__(self, ctx: StoreContext, emit: Emit, seen: Seen) -> None:
        self.ctx = ctx
        self.emit = emit
        self.seen = seen
        self.limiter = asyncio.Semaphore(FETCH_CONCURRENCY)
        self.failed = 0
        self.unlocalized = 0  # unlocalized entries listed, fetched or not
        self.locales: dict[str, _Locale] = {}
        self.deferred: list[tuple[str, _Locale]] = []

    async def take(self, tg: asyncio.TaskGroup, loc: str) -> None:
        """Fetch an unlocalized entry now, or hold a localized one for later."""
        prefix = _locale(loc)
        if prefix is None:
            self.unlocalized += 1
            handle = product_handle(loc)
            if handle is None or handle not in self.seen.handles:
                await self.start(tg, loc, None)
            return
        locale = self.locales.setdefault(prefix, _Locale())
        locale.listed += 1
        self.deferred.append((loc, locale))
        if len(self.deferred) >= DEFERRED_LOCALIZED_MAX:
            for entry in self.deferred:
                await self.start(tg, *entry)
            self.deferred.clear()

    async def start(self, tg: asyncio.TaskGroup, loc: str, locale: _Locale | None) -> None:
        # Take the slot before creating the task, so a huge sitemap doesn't
        # queue one task per entry
        await self.limiter.acquire()
        tg.create_task(self.fetch(loc + ".json", locale))

    async def fetch_deferred(self, tg: asyncio.TaskGroup) -> None:
        for loc, locale in self.deferred:
            # Checked once the slot is free, so the fetches that just finished count
            await self.limiter.acquire()
            if locale.repeats_only(self.unlocalized):
                self.limiter.release()
                locale.skipped += 1
                continue
            tg.create_task(self.fetch(loc + ".json", locale))

    async def fetch(self, url: str, locale: _Locale | None) -> None:
        emitted = False
        # The slot is held until the item is handed off, so a paused consumer
        # stops the fetching too
        try:
            emitted = await self.read(url)
        except RequestFailed as exc:
            logger.info("Request failed: %s", exc)
            self.failed += 1
        finally:
            if locale is not None:
                locale.recent.append(emitted)
            self.limiter.release()

    async def read(self, url: str) -> bool:
        """Emit the product at ``url`` unless its ID was read; return whether it was emitted."""
        response = await self.ctx.session.get(url)
        if response is None:  # robots.txt, or a redirect target already fetched
            return False
        data, missed = _listed_document(response, url)
        if data is None:
            if missed:
                self.failed += 1
            return False
        # No await between the check and the add, so two concurrent fetches of
        # one product can't both emit it
        product_id = _product_id(data["product"])
        assert product_id is not None  # _is_product_document requires an ID
        if product_id in self.seen.ids:
            logger.debug("Product %s was already read; dropping %s", product_id, url)
            return False
        self.seen.ids.add(product_id)
        data["url"] = response.url
        data["store"] = urllib.parse.urlsplit(response.url).netloc
        data["platform"] = "shopify"
        data["image_urls"] = image_urls(data, self.ctx.images)
        await self.emit(data)
        return True

    def log_skipped(self) -> None:
        for prefix, locale in self.locales.items():
            if locale.skipped:
                logger.info(
                    "Skipped %d localized entries under /%s/ after %d returned no new products",
                    locale.skipped,
                    prefix,
                    YIELD_WINDOW,
                )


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
