"""WooCommerce: the public Store API, paginated 100 products at a time.

A product lists each variation only by ID and attribute values. The Store API also
lists variations as products of their own (with their prices, SKU and stock), so each
page's variations are fetched in one batch filtered by parent and merged into it.

When the Store API's first page is unusable (an error status other than a 429 or 430
rate limit, no product list, a failed request or robots.txt), product pages are read
instead: their URLs come from the WordPress REST API's product listing or, failing
that, the product sitemaps, and each page's schema.org JSON-LD becomes a partial
item in the Store API's shape, with a variable product's variations from the page's
variation form.
"""

from __future__ import annotations

import asyncio
import html
import logging
import urllib.parse
from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from shopify_spy import _jsonld as jsonld
from shopify_spy import _sitemap as sitemap
from shopify_spy._fetch import Response
from shopify_spy._jsonld import OUT_OF_STOCK  # noqa: F401 (still importable from here)
from shopify_spy._policy import TOO_MANY_REQUESTS_STATUSES
from shopify_spy._session import (
    FALLBACK,
    Emit,
    RequestFailed,
    RequestKind,
    ShutdownRequested,
    StoreContext,
    skipped,
)
from shopify_spy._utils import (
    canonicalize_url,
    dicts,
    hostname,
    next_page_url,
    normalize_url,
)

__all__ = ["get_api_url", "get_variations_url", "next_page_url", "run"]

logger = logging.getLogger("shopify_spy")

API_PATH = "/wp-json/wc/store/v1/products"
PER_PAGE = 100
# The default order (newest first) can shift between pages when a plugin overrides the
# ID tiebreak, repeating some products and skipping others; IDs are unique and fixed
BY_ID = {"orderby": "id", "order": "asc"}
# Optional: not counted toward the store's diagnosis (products came back, so the store
# works), and a 403 mustn't swap the identity the product pages use. Not deduped: a
# page in the default order can repeat the last page's variable products
VARIATIONS = RequestKind("variations", counted=False, dedupe=False, rotate=False)

# Fallback: product pages, listed by the WordPress REST API or the sitemaps
WP_PRODUCTS_PATH = "/wp-json/wp/v2/product"
# WordPress core's index, then Yoast's and Rank Math's
SITEMAP_PATHS = ("/wp-sitemap.xml", "/sitemap_index.xml")
PRODUCT_SITEMAPS = ("wp-sitemap-posts-product-", "product-sitemap")
FETCH_CONCURRENCY = 8  # product pages fetched at once per store (host slots still apply)
PAGE_SOURCE = "product_page"
GONE = frozenset({404, 410})
MAX_PRICE_DECIMALS = 6


def get_api_url(store_url: str, page: int = 1, by_id: bool = True) -> str:
    """Build the Store API URL for the given store and page, sorted by product ID."""
    params = {"per_page": PER_PAGE, "page": page}
    return _url(store_url, API_PATH, params | BY_ID if by_id else params)


def get_variations_url(
    store_url: str, parents: list[Any], page: int = 1, by_id: bool = True
) -> str:
    """Build the Store API URL for a page of the given products' variations."""
    parent = ",".join(map(str, parents))
    params = {"type": "variation", "parent": parent, "per_page": PER_PAGE, "page": page}
    return _url(store_url, API_PATH, params | BY_ID if by_id else params)


def _url(store_url: str, path: str, params: dict[str, Any]) -> str:
    parsed = normalize_url(store_url)
    query = urllib.parse.urlencode(params)
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, path, "", query, ""))


async def run(ctx: StoreContext, emit: Emit) -> bool:
    """Emit every product from the store; return whether it got to the end.

    A failure after the Store API's first page ends the store: those products are
    already in Store API shape, and mixing in partial ones would hide the gap.
    """
    complete = await _store_api(ctx, emit)
    if complete is not None or ctx.suggested_platform is not None:
        return bool(complete)
    logger.info("Store API unavailable for %s; reading product pages instead", ctx.url)
    return await _product_pages(ctx, emit)


async def _store_api(ctx: StoreContext, emit: Emit) -> bool | None:
    """Page through the Store API. Return whether it got to the end, or None when
    the first page was unusable.

    A failed variation listing doesn't end it: the variations keep only their ID and
    attributes, the store ends partial with the ``"variations"`` note counting them,
    and if the store refused it (4xx, robots.txt, not JSON, filter ignored) later
    pages skip it. A stop after the first page sets the ``"store_api"`` note.
    """
    by_id = True
    url = get_api_url(ctx.url)
    page = 1
    seen_ids: set[Any] = set()
    variations = _Variations(ctx)
    while True:
        response, products = await _api_page(ctx, url)
        if response is not None and page == 1 and by_id and _rejects_param(response):
            # Store API versions without orderby=id reject it; page in the default order
            logger.info("Store API rejected orderby=id for %s; using its default order", url)
            by_id = variations.by_id = False
            url = get_api_url(ctx.url, by_id=False)
            continue
        if response is not None and response.status == 404 and page == 1:
            await ctx.probe_platform("/products.json", _looks_like_shopify, "shopify")
        if isinstance(products, str):
            if page == 1:
                # Asked to slow down: a page per product would multiply the load. A
                # 503 still falls back, since it's usually the API alone that's down
                limited = response is not None and response.status in TOO_MANY_REQUESTS_STATUSES
                return False if limited else None
            ctx.note("store_api", f"stopped at {url} (page {page}): {products}")
            return False
        assert response is not None
        if not products:
            return not variations.lost
        logger.info("WooCommerce: %d products from %s", len(products), response.url)
        products = [p for p in products if isinstance(p, dict)]
        ids = {p["id"] for p in products if p.get("id") is not None}
        if ids and ids <= seen_ids:
            # A server that ignores `page` would otherwise repeat this page forever
            logger.warning("Page repeated earlier products; stopping at %s", response.url)
            reason = "the page repeated earlier products"
            ctx.note("store_api", f"stopped at {response.url} (page {page}): {reason}")
            return False
        seen_ids |= ids
        await _emit_page(ctx, emit, response, products, variations)
        if _last_page(response, page):
            return not variations.lost
        url = next_page_url(response.url)
        page += 1


async def _api_page(ctx: StoreContext, url: str) -> tuple[Response | None, list[Any] | str]:
    """A Store API page's response, if any, and its product list or why it has none
    (logged)."""
    blocked = ctx.session.stats.robots_disallowed
    try:
        response = await ctx.session.get(url)
    except RequestFailed as exc:
        logger.info("Store API request failed: %s", exc)
        return None, str(exc)
    if response is None:
        return None, skipped(ctx, blocked)
    if not response.ok:
        logger.info("Store API returned %d for %s", response.status, url)
        return response, f"status {response.status}"
    return response, _product_list(response, url)


async def _emit_page(
    ctx: StoreContext,
    emit: Emit,
    response: Response,
    products: list[dict[str, Any]],
    variations: _Variations,
) -> None:
    """Fill a page's variations and emit its products, in page order but for one the
    variation listing may have emitted first."""
    store = urllib.parse.urlsplit(response.url).netloc

    async def emit_product(product: dict[str, Any]) -> None:
        await emit(_item(product, store, ctx.images))

    # Products past the item limit won't be emitted, so skip their variations
    first = await variations.add(response.url, products[: ctx.items_left], emit_product)
    for product in products:
        if product is not first:
            await emit_product(product)


def _product_list(response: Response, url: str) -> list[Any] | str:
    """The Store API page's product list, or why it has none (logged)."""
    products = response.json_or_none()
    if products is None:
        logger.warning("Store API returned non-JSON for %s", url)
        return "not JSON"
    if not isinstance(products, list):
        # e.g. {"code": "rest_disabled"} from a security plugin
        logger.warning("Store API returned no product list for %s", url)
        return "no product list"
    return products


def _last_page(response: Response, page: int) -> bool:
    """Whether X-WP-TotalPages says page ``page`` is the last, sparing the request
    for an empty one; without the header, paging goes on until a page is empty."""
    last = _int(response.headers.get("x-wp-totalpages"))
    return last is not None and page >= last


@dataclass
class _Listed:
    """A variation listing's records, and why it failed (None when it ended cleanly:
    a wanted ID it didn't return is then hidden by the store, not lost)."""

    records: dict[str, dict[str, Any]]
    reason: str | None = None
    refused: bool = False  # the store won't serve the listing, so later pages skip it
    timed_out: bool = False  # it ran out of its time budget before the first item


class _Variations:
    """Fills each page's variations from the variation listing, and keeps the
    ``"variations"`` note counting those left without details.

    The note is set before the page's products are emitted: the runner can end the
    store inside ``emit``.
    """

    def __init__(self, ctx: StoreContext) -> None:
        self.ctx = ctx
        self.by_id = True  # the products' order, which the listing follows
        self.refusal: str | None = None  # why the store refused the listing
        self.wanted = 0  # variations asked for on earlier pages
        self.lost = 0  # of those, left without details
        self.reasons: dict[str, None] = {}  # why, in first-seen order
        self._page_wanted = 0
        self._page_lost: dict[str, str] = {}  # this page's lost IDs, with why

    async def add(
        self,
        page_url: str,
        products: list[dict[str, Any]],
        emit: Emit,
    ) -> dict[str, Any] | None:
        """Replace each product's variation entries with the variations' own records,
        keeping the entry's attributes. Return the product emitted ahead of the page,
        if a listing that ran out of time before the first item made it do so.

        The listing goes to the products page's host, past any redirect.
        """
        wanted = _wanted_variations(products)
        if not wanted:
            return None
        every = set().union(*wanted.values())
        self._page_wanted, self._page_lost = len(every), {}
        first = None
        if self.refusal is not None:
            self._lose(every, self.refusal)
        else:
            listed = await self._list(page_url, wanted, budget=True)
            if listed.timed_out:
                first = await self._retry(page_url, products, wanted, listed.records, emit)
            else:
                self._settle(every, listed)
            # The product emitted first is out, and mustn't change
            _merge([p for p in products if p is not first], listed.records)
        self.wanted += self._page_wanted
        self.lost += len(self._page_lost)
        self.reasons.update(dict.fromkeys(self._page_lost.values()))
        self._page_wanted, self._page_lost = 0, {}
        return first

    async def _list(self, page_url: str, wanted: dict[Any, set[str]], *, budget: bool) -> _Listed:
        """List ``wanted``'s variations. With ``budget``, before the first item, a slow
        listing mustn't use up --bail: it gets half the time left, then gives up as
        ``timed_out``."""
        url = get_variations_url(page_url, list(wanted), by_id=self.by_id)
        ids = set().union(*wanted.values())
        left = self.ctx.session.bail_time_left() if budget else None
        listed = _Listed({})
        timeout = asyncio.timeout(None if left is None else left / 2)
        try:
            async with timeout:
                listed.reason, listed.refused = await _fetch_variations(
                    self.ctx, url, ids, listed.records
                )
        except TimeoutError:
            if not timeout.expired():
                raise
            listed.reason, listed.timed_out = SLOW, True
        logger.info("WooCommerce: %d of %d variations from %s", len(listed.records), len(ids), url)
        if listed.reason is not None:
            logger.warning(
                "Variation listing failed for %s (%s); %d variations keep the product's prices%s",
                url,
                listed.reason,
                len(ids - listed.records.keys()),
                ", and later pages skip the listing" if listed.refused else "",
            )
        if listed.refused:
            self.refusal = listed.reason
        return listed

    def _settle(self, ids: set[str], listed: _Listed) -> None:
        """Count ``ids`` the listing didn't return as lost if it failed, else as
        hidden by the store, and those it returned as found."""
        missing = ids - listed.records.keys()
        if listed.reason is None and missing:
            logger.info("WooCommerce: %d variations hidden from the listing", len(missing))
        for key in ids:
            self._page_lost.pop(key, None)
        if listed.reason is not None:
            self._page_lost.update(dict.fromkeys(missing, listed.reason))
        self._show()

    def _lose(self, ids: set[str], reason: str) -> None:
        self._page_lost.update(dict.fromkeys(ids, reason))
        self._show()

    def _show(self) -> None:
        lost = self.lost + len(self._page_lost)
        note = None
        if lost:
            reasons = ", ".join(dict.fromkeys([*self.reasons, *self._page_lost.values()]))
            note = (
                f"{lost} of {self.wanted + self._page_wanted} variations kept only their ID "
                f"and attributes (no price, SKU or stock): {reasons}"
            )
        self.ctx.note("variations", note)

    async def _retry(
        self,
        page_url: str,
        products: list[dict[str, Any]],
        wanted: dict[Any, set[str]],
        records: dict[str, dict[str, Any]],
        emit: Emit,
    ) -> dict[str, Any]:
        """After a listing ran out of time before the first item: emit one product,
        which lifts --bail, then list the rest of the page's variations again with no
        time limit. Return the product emitted.

        That product is the first whose variations are all in hand, else the first
        on the page, with its own listing tried in the time left (unless it was the
        listing's only parent, which would only repeat it).
        """
        self._lose(set().union(*wanted.values()) - records.keys(), SLOW)
        first = next((p for p in products if _complete(p, wanted, records)), None)
        if first is None:
            first = products[0]
            own = {first["id"]: wanted[first["id"]]}
            if len(wanted) > 1:
                listed = await self._list(page_url, own, budget=True)
                records |= listed.records
                # Timed out, it still found those it read before the time ran out
                self._settle(own[first["id"]], listed)
        _merge([first], records)
        await emit(first)
        rest = {
            parent: ids - records.keys()
            for parent, ids in wanted.items()
            if parent != first.get("id") and ids - records.keys()
        }
        if rest:
            asked = set().union(*rest.values())
            listed = await self._list(page_url, rest, budget=False)
            records |= listed.records
            logger.info(
                "WooCommerce: retried the variation listing for %d variations; recovered %d",
                len(asked),
                len(asked & listed.records.keys()),
            )
            self._settle(asked, listed)
        return first


SLOW = "too slow before the first item"


def _wanted_variations(products: list[dict[str, Any]]) -> dict[Any, set[str]]:
    """Each product's variation IDs, by product ID, in page order."""
    wanted: dict[Any, set[str]] = {}
    for product in products:
        ids = {key for v in dicts(product.get("variations")) if (key := _id(v)) is not None}
        if ids and _id(product) is not None:
            wanted[product["id"]] = ids
    return wanted


def _complete(
    product: dict[str, Any], wanted: dict[Any, set[str]], records: dict[str, Any]
) -> bool:
    """Whether every variation ``product`` wants is in ``records`` (or it wants none)."""
    ids = wanted.get(product.get("id")) if _id(product) is not None else None
    return ids is None or ids <= records.keys()


def _merge(products: list[dict[str, Any]], records: dict[str, dict[str, Any]]) -> None:
    for product in products:
        if isinstance(product.get("variations"), list):
            product["variations"] = [
                records.get(_id(v), {}) | v if isinstance(v, dict) else v
                for v in product["variations"]
            ]


async def _fetch_variations(
    ctx: StoreContext, url: str, wanted: set[str], records: dict[str, dict[str, Any]]
) -> tuple[str | None, bool]:
    """Page the variation listing into ``records``; return why it failed, if it did,
    and whether the store refused it (so later pages shouldn't ask).

    Only the first page can refuse: a later one failing doesn't mean the store won't
    serve the listing. A listing ends cleanly (None) on an empty page, the
    X-WP-TotalPages last page, WordPress's 400 past the last page, or a page none of
    whose IDs are wanted or already read; a later page that adds nothing while
    repeating records already read is a server ignoring ``page``, a failure.
    """
    page = 1
    while True:
        try:
            response = await ctx.session.get(url, kind=VARIATIONS)
        except RequestFailed as exc:
            return str(exc), False
        except ShutdownRequested:  # still emit the page already fetched
            return "shutting down", False
        if response is None:
            return "blocked by robots.txt", page == 1
        if (ended := _variation_page(response, page, wanted, records)) is not None:
            return ended
        url = next_page_url(response.url)
        page += 1


def _variation_page(
    response: Response, page: int, wanted: set[str], records: dict[str, dict[str, Any]]
) -> tuple[str | None, bool] | None:
    """Add a variation listing page's wanted records to ``records``; return how the
    listing ended (as ``_fetch_variations`` does), or None for the next page."""
    if page > 1 and _past_last_page(response):
        return None, False
    batch = _variation_batch(response)
    if isinstance(batch, str):
        return batch, page == 1 and _refusal(response.status)
    missing = wanted - records.keys()
    keys = {key for v in dicts(batch) if (key := _id(v)) is not None}
    new = {key: v for v in dicts(batch) if (key := _id(v)) in missing}
    if batch and not new and not records:
        # Not one of them on the first page: the store ignores type or parent
        return "the store ignored the variation filter", True
    if not new and keys & records.keys():
        return "the listing repeated a page", False
    records |= new
    # The header says when this was the last page; without it, page until nothing
    # new, like the product pages (a store may cap per_page)
    last = _int(response.headers.get("x-wp-totalpages"))
    if not new or records.keys() >= wanted or (last is not None and page >= last):
        return None, False
    return None


def _past_last_page(response: Response) -> bool:
    """Whether WordPress answered a page past the listing's last one."""
    if response.status != 400:
        return False
    data = response.json_or_none()
    return isinstance(data, dict) and data.get("code") == "rest_post_invalid_page_number"


def _refusal(status: int) -> bool:
    """Whether a failed status means the store won't serve the listing at all."""
    return status < 500 and status != 408 and status not in TOO_MANY_REQUESTS_STATUSES


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _variation_batch(response: Response) -> list[Any] | str:
    """A variation listing page's records, or why the response is unusable."""
    if not response.ok:
        return f"status {response.status}"
    data = response.json_or_none()
    return data if isinstance(data, list) else "not a JSON list"


def _id(record: dict[str, Any]) -> str | None:
    """A record's ID as a key, so ``10`` and ``"10"`` match (a plugin can return
    anything); None if it's neither."""
    value = record.get("id")
    return str(value) if isinstance(value, (int, str)) and not isinstance(value, bool) else None


def _item(product: dict[str, Any], store: str, images: bool) -> dict[str, Any]:
    product["store"] = store
    product["platform"] = "woocommerce"
    images_field = product.get("images") or []  # may be null
    product["image_urls"] = (
        [img["src"] for img in images_field if isinstance(img, dict) and "src" in img]
        if images
        else []
    )
    return product


def _rejects_param(response: Response) -> bool:
    if response.status != 400:
        return False
    data = response.json_or_none()
    return isinstance(data, dict) and data.get("code") == "rest_invalid_param"


def _looks_like_shopify(data: Any) -> bool:
    return isinstance(data, dict) and isinstance(data.get("products"), list)


# --- Fallback: product pages -------------------------------------------------------


async def _product_pages(ctx: StoreContext, emit: Emit) -> bool:
    """Emit a partial item for every listed product page with schema.org Product data.

    Returns whether the listing was read to the end and every page that still exists
    gave an item. Listed pages that gave no item are kept as the ``"pages"`` note.
    """
    return await _ProductPages(ctx, emit).run()


class _ProductPages:
    """``_product_pages``' run: the listing, the pages fetched from it, and the
    ``"pages"`` and ``"listing"`` notes."""

    def __init__(self, ctx: StoreContext, emit: Emit) -> None:
        # Imported here: _generic imports this module, which loads first
        from shopify_spy import _generic

        self.generic = _generic
        self.ctx = ctx
        self.emit = emit
        self.limiter = asyncio.Semaphore(FETCH_CONCURRENCY)
        self.failed = False
        self.gaps = _generic._Counts()  # listed pages that gave no item
        self.items = 0  # listed pages that gave one
        self.listing = _Listing(ctx)
        self.listed = False  # the listing has ended

    async def run(self) -> bool:
        seen: set[str] = set()
        async with asyncio.TaskGroup() as tg:
            async for url, listed_id in self.listing.urls():
                try:
                    key = canonicalize_url(url)
                except ValueError:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                # Take the slot before creating the task, so a long listing doesn't
                # queue one task per product
                await self.limiter.acquire()
                tg.create_task(self._fetch(url.split("#", 1)[0], listed_id))
            self.listed = True
            self._show()
        return self.listing.complete and not self.failed

    def _show(self) -> None:
        # Without an item, the store's diagnosis says what went wrong
        items = self.items
        self.ctx.note("pages", self.generic.listed_pages_note(self.gaps, items) if items else None)
        self.ctx.note("listing", self.listing.shortfall if items and self.listed else None)

    def _gap(self, outcome: str | int) -> None:
        self.gaps.add(outcome, checked=False)
        self.failed |= self.generic._fails(outcome)
        self._show()

    async def _fetch(self, url: str, listed_id: int | None) -> None:
        # The slot is held until the item is handed off, which bounds the pages
        # held in memory while the consumer is slow
        try:
            response = await self._get(url)
            if response is not None:
                await self._read(url, listed_id, response)
        finally:
            self.limiter.release()

    async def _get(self, url: str) -> Response | None:
        """The page's 2xx response, or None after counting a page without one."""
        session = self.ctx.session
        try:
            response = await session.get(url, kind=FALLBACK)
        except RequestFailed as exc:
            logger.info("Request failed: %s", exc)
            self._gap("failed")
            return None
        if response is None:
            # robots.txt disallows the page, or it redirected to one already fetched
            if not await session.robots_allows(url, FALLBACK):
                self._gap("robots")
            return None
        if not response.ok:
            # A 404 or 410 is a listed product that no longer exists
            self._gap(response.status)
            return None
        return response

    async def _read(self, url: str, listed_id: int | None, response: Response) -> None:
        text = response.text  # decoded on each access
        product, post_id = jsonld.parse_product_page(
            text, response.url, groups=True, fallback=False
        )
        if product is None:
            logger.info("No schema.org Product on %s", response.url)
            if (outcome := _missed_product(url, response, text)) is not None:
                self._gap(outcome)
            return
        post_id = post_id or listed_id
        form = jsonld.variation_form(text, post_id)
        item = page_item(product, response.url, post_id, form, jsonld.site_name(text))
        store = urllib.parse.urlsplit(response.url).netloc
        self.items += 1
        self._show()
        await self.emit(_item(item, store, self.ctx.images))


def _missed_product(url: str, response: Response, text: str) -> str | None:
    """How a listed page without a Product counts: ``"moved"`` for a deleted product
    redirected elsewhere, ``"missed"`` for a missed product, or None for the shop
    page, which Yoast lists first in product-sitemap.xml."""
    if "archive" in jsonld.body_classes(text):
        return None
    return "moved" if moved_away(url, response) else "missed"


def moved_away(listed: str, response: Response) -> bool:
    """Whether a listed page redirected to another path: a deleted product sent to
    its category or the home page, which, like a 404, doesn't make the store
    incomplete."""
    paths = {urllib.parse.urlsplit(u).path.rstrip("/") for u in (listed, response.url)}
    return len(paths) > 1


def _site(host: str) -> str:
    """A host without ``www.``: WordPress's site address and its REST API can
    differ only by that."""
    return host.removeprefix("www.")


class _Listing:
    """Product page URLs, with the product ID when known: the WordPress REST API's
    product listing, then the product sitemaps if the listing couldn't be read to
    the end.

    ``complete`` becomes True once either source was read to the end with no
    off-store URL left out; otherwise ``shortfall`` says why each source fell short.
    """

    def __init__(self, ctx: StoreContext) -> None:
        self.ctx = ctx
        self.complete = False
        self.sites = {_site(hostname(ctx.url))}
        self._dropped = 0  # off-store URLs left out of the current source
        self._reasons: list[str] = []  # why each source ended short

    def _on_store(self, url: str) -> bool:
        if _site(hostname(url)) in self.sites:
            return True
        self._dropped += 1
        return False

    async def urls(self) -> AsyncIterator[tuple[str, int | None]]:
        async for item in self._rest():
            yield item
        if self._dropped:
            logger.info("Product listing had %d off-store links", self._dropped)
            self._reasons.append(f"product listing: {self._dropped} off-store links left out")
            self.complete = False
        if not self.complete:
            self._dropped = 0
            async for loc in self._sitemaps():
                yield loc, None
            if self._dropped:
                self._reasons.append(f"product sitemaps: {self._dropped} off-store links left out")
            self.complete = self.complete and not self._dropped

    @property
    def shortfall(self) -> str | None:
        """Why the listing ended without ``complete``, once it has; else None."""
        return None if self.complete else "; ".join(self._reasons) or None

    def _rest_stop(self, url: str, reason: str) -> None:
        self._reasons.append(f"product listing stopped at {url}: {reason}")

    async def _rest(self) -> AsyncIterator[tuple[str, int | None]]:
        page = 1
        params = {"per_page": PER_PAGE, "page": page, "_fields": "id,link"} | BY_ID
        url = _url(self.ctx.url, WP_PRODUCTS_PATH, params)
        seen: set[str] = set()
        while (answer := await self._rest_page(url, page)) is not None:
            response, data = answer
            if not data:
                self.complete = True
                return
            if page == 1:
                self.sites.add(_site(hostname(response.url)))
            links = _links(data)
            if links and links.keys() <= seen:
                # A server that ignores `page`; the sitemaps may list the rest
                logger.warning("Product listing repeated a page; stopping at %s", response.url)
                self._rest_stop(response.url, "the listing repeated a page")
                return
            seen |= links.keys()
            logger.info("Product listing: %d products from %s", len(links), response.url)
            for link, listed_id in links.items():
                if self._on_store(link):
                    yield link, listed_id
            # A short page isn't the end: a host may cap per_page below 100
            last = _int(response.headers.get("x-wp-totalpages"))
            if last is not None and page >= last:
                self.complete = True
                return
            url = next_page_url(response.url)
            page += 1

    async def _rest_page(self, url: str, page: int) -> tuple[Response, list[Any]] | None:
        """A REST listing page's response and products; None once the listing ends
        without one (past its last page, ``complete`` is then True)."""
        session = self.ctx.session
        try:
            response = await session.get(url, kind=FALLBACK)
        except RequestFailed as exc:
            logger.info("Product listing request failed: %s", exc)
            self._rest_stop(url, str(exc))
            return None
        if response is None:
            # FALLBACK is uncounted, so robots_disallowed can't tell a block from a dupe
            if await session.robots_allows(url, FALLBACK):
                self._rest_stop(url, "redirected to a page already fetched")
            else:
                self._rest_stop(url, "blocked by robots.txt")
            return None
        if not response.ok:
            # WordPress answers 400 for a page past the last one
            self.complete = page > 1 and _past_last_page(response)
            logger.info("Product listing returned %d for %s", response.status, url)
            if not self.complete:
                self._rest_stop(url, f"status {response.status}")
            return None
        data = response.json_or_none()
        if not isinstance(data, list):
            logger.info("Product listing returned non-list for %s", url)
            self._rest_stop(url, "not a JSON list")
            return None
        return response, data

    async def _sitemaps(self) -> AsyncIterator[str]:
        """Locs of the product sitemaps in the first sitemap index that has any.

        Read here rather than by ``SitemapWalk``, which would also crawl a flat
        sitemap that doesn't say which pages are products.
        """
        for path in SITEMAP_PATHS:
            if not (children := await self._product_sitemaps(path)):
                continue
            complete = True
            for child in children:
                walk = sitemap.iter_locs(self.ctx.session, child, kind=FALLBACK)
                async for loc in walk:
                    if self._on_store(loc):
                        yield loc
                if not walk.root_ok:
                    self._reasons.append(f"product sitemaps: {child} couldn't be read")
                complete = complete and walk.root_ok
            self.complete = complete
            return
        self._reasons.append("product sitemaps: none found")

    async def _product_sitemaps(self, path: str) -> list[str]:
        """The on-store product sitemaps the sitemap index at ``path`` lists, if any."""
        try:
            response = await self.ctx.session.get(f"{self.ctx.url}{path}", kind=FALLBACK)
        except RequestFailed as exc:
            logger.info("Sitemap request failed: %s", exc)
            return []
        if response is None or not response.ok:
            return []
        root, locs = sitemap.parse(response.body)
        if root != "sitemapindex":
            return []
        self.sites.add(_site(hostname(response.url)))
        return [loc for loc in locs if _is_product_sitemap(loc) and self._on_store(loc)]


def _links(data: list[Any]) -> dict[str, int | None]:
    """A REST listing page's product links, with their IDs, in the listing's order
    (by product ID)."""
    return {
        p["link"]: p.get("id") if isinstance(p.get("id"), int) else None
        for p in data
        if isinstance(p, dict) and isinstance(p.get("link"), str)
    }


def _is_product_sitemap(url: str) -> bool:
    try:
        name = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
    except ValueError:
        return False
    return name.startswith(PRODUCT_SITEMAPS)


def page_item(
    product: dict[str, Any],
    url: str,
    post_id: int | None,
    form: jsonld.VariationForm | None = None,
    site: str | None = None,
) -> dict[str, Any]:
    """A Store API-shaped product from a page's schema.org Product.

    Only the fields JSON-LD carries are set, plus a variable product's
    ``attributes`` and ``variations`` from the page's variation form; ``source``
    marks the item as partial and ``json_ld`` keeps the original.
    """
    found, in_stock = _page_offers(product)
    currency = found.amounts_currency
    prices = _prices(found.current, found.listed, found.bounds, currency)
    return {
        "id": post_id,
        "name": _name(jsonld.text(product.get("name")), site),
        "slug": urllib.parse.unquote(
            urllib.parse.urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
        ),
        "permalink": url,
        # With no SKU, WooCommerce's JSON-LD gives the product ID in its place
        "sku": sku if (sku := jsonld.text(product.get("sku"))) != str(post_id) else None,
        "description": jsonld.unescaped(product.get("description")),
        "images": [{"src": src} for src in jsonld.image_urls(product.get("image"), url)],
        "prices": prices,
        "on_sale": (
            prices["sale_price"] != prices["regular_price"] if prices["price"] is not None else None
        ),
        "is_in_stock": in_stock,
        **_variations(form, currency, prices),
        "source": PAGE_SOURCE,
        "json_ld": product,
    }


def _page_offers(product: dict[str, Any]) -> tuple[jsonld.Offers, bool | None]:
    """A page product's offers and whether it's in stock.

    The offers are empty, with no currency, when their amounts are in more than one:
    no one amount or range spans 10 USD and 1200 JPY, nor labels a variation's."""
    found = jsonld.offers(product.get("offers"))
    in_stock = jsonld.in_stock(found.availability)
    variants = jsonld.variants(product)
    if variants and not (found.current or found.bounds):
        # A ProductGroup (Yoast's, for a variable product) has its offers on its
        # variants; it's in stock if any of them is
        offers = [jsonld.listify(v.get("offers")) for v in variants]
        found = jsonld.offers([o for each in offers for o in each])
        stock = [jsonld.in_stock(a) for each in offers if (a := jsonld.offers(each).availability)]
        in_stock = any(stock) if stock else None
    if jsonld.mixed_currencies(found):
        found = jsonld.Offers(availability=found.availability)
    return found, in_stock


def _variations(
    form: jsonld.VariationForm | None, currency: str | None, product_prices: dict[str, Any]
) -> dict[str, Any]:
    """A variable product's Store API ``attributes`` and ``variations`` from its
    page's variation form; empty when there's none to read.

    Names are HTML-escaped, as the Store API returns them.
    """
    if form is None:
        return {}
    variations = [
        v for r in dicts(form.records) if (v := _variation(form, r, currency, product_prices))
    ]
    if not variations:
        return {}
    attributes = [
        {
            "name": _escape(found.name),
            "has_variations": True,
            "terms": [{"slug": v, "name": _escape(t)} for v, t in found.terms.items()],
        }
        for found in form.fields.values()
    ]
    return {"attributes": attributes, "variations": variations}


def _variation(
    form: jsonld.VariationForm,
    record: dict[str, Any],
    currency: str | None,
    product_prices: dict[str, Any],
) -> dict[str, Any] | None:
    """A Store API variation from a variation form record; None without attributes."""
    values = record.get("attributes")
    if not isinstance(values, dict):
        return None
    stock = record.get("is_in_stock")
    own = _variation_prices(record, currency)
    return {
        "id": record.get("variation_id"),
        "attributes": [
            {"name": _escape(form.name(field)), "value": value}
            for field, value in values.items()
            if isinstance(value, str)
        ],
        # Without its own price, a variation sells at the product's
        "prices": own or product_prices,
        "on_sale": own["sale_price"] != own["regular_price"] if own else None,
        "sku": jsonld.text(record.get("sku")) or None,
        "is_in_stock": stock if isinstance(stock, bool) else None,
    }


def _name(name: str | None, site: str | None) -> str | None:
    """The product's name, escaped once like the Store API's, without the site name
    an SEO plugin may have added to the JSON-LD's (``Hat - Shop``)."""
    name = jsonld.name(name)
    if name is None:
        return None
    return _escape(jsonld.strip_site_name(name, site) or name)


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def _variation_prices(record: dict[str, Any], currency: str | None) -> dict[str, Any] | None:
    price = jsonld.amount(record.get("display_price"))
    if price is None:
        return None
    regular = jsonld.amount(record.get("display_regular_price"))
    listed = [regular] if regular is not None and regular > price else []
    return _prices([price], listed, [], currency)


def _prices(
    current: list[Decimal], listed: list[Decimal], bounds: list[Decimal], currency: str | None
) -> dict[str, Any]:
    """Store API ``prices``, amounts in minor units.

    The minor unit is the most decimals any amount was written with, so the
    Store API's arithmetic (amount / 10**currency_minor_unit) gives them back.
    """
    amounts = current + listed + bounds
    decimals = min(MAX_PRICE_DECIMALS, max([0, *(-int(a.as_tuple().exponent) for a in amounts)]))
    unit = Decimal(10) ** decimals

    def minor(amount: Decimal | None) -> str | None:
        return None if amount is None else str(int((amount * unit).to_integral_value()))

    candidates = current or bounds
    low, high = (min(candidates), max(candidates)) if candidates else (None, None)
    regular = max(listed) if listed else low
    return {
        "price": minor(low),
        "regular_price": minor(regular),
        "sale_price": minor(low),
        "price_range": (
            {"min_amount": minor(low), "max_amount": minor(high)} if low != high else None
        ),
        "currency_code": currency,
        "currency_minor_unit": decimals,
    }
