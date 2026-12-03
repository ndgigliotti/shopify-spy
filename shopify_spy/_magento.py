"""Magento 2.4: the anonymous storefront GraphQL ``products`` query at ``/graphql``.

The query goes in the URL of a GET (``?query=...``), with the page size and page
number written into its text, so each page has its own URL and the session's dedupe,
robots.txt, retries and redirects apply as for any other request. No ``Store``
header is sent, so the default store view and its currency are scraped.

It pages the ``filter: {}`` listing, every catalog-visible product. Products visible
in search only aren't in it, so once it ends, one request asks for the ``search:
""`` listing's ``total_count``; when that is larger, the search listing is paged too
and only products not yet emitted are emitted. Being a net count, it misses
search-only products when catalog-only ones are at least as many. A store that
rejects the filter listing on the first page with a GraphQL error is paged with the
search listing instead.

Paging ends at the answer's ``page_info.total_pages``, else when ``currentPage *
pageSize`` reaches ``total_count``, or when a page comes back empty. A page-size
limit named in a GraphQL error on the first page, or a smaller ``page_info.page_size``
than asked for in its answer (a store that caps it silently), shrinks the page size;
later pages keep it, since changing it would shift every later offset. A first page
that rejects an optional field (``stock_status``, which the inventory module adds)
is asked again without it, as are later pages.

When the first page can't be used (``/graphql`` answers 404 or 410, robots.txt
disallows the query, or the answer is a GraphQL error) and the store doesn't look
like another platform, the product pages are read with the ``generic`` platform's
reader instead, each item the page's Product node with ``platform="magento"`` and
``source="product_page"``.

An item a resolver failed on comes back null, with an error whose ``path`` names
it; the store is then incomplete. A null without such an error is a product the
storefront hides, and isn't.
"""

from __future__ import annotations

import logging
import re
import urllib.parse
from collections import Counter
from dataclasses import dataclass
from typing import Any, Literal

from shopify_spy._fetch import Response
from shopify_spy._session import Emit, FieldErrors, RequestFailed, StoreContext, plural
from shopify_spy._shopify import _looks_like_woocommerce
from shopify_spy._utils import dicts, normalize_url, origin
from shopify_spy._woocommerce import _looks_like_shopify

__all__ = ["get_api_url", "get_count_url", "run"]

logger = logging.getLogger("shopify_spy")

API_PATH = "/graphql"
PAGE_SIZE = 100
# The cheapest query a Magento store answers, for another platform's wrong-platform hint
STORE_CONFIG_PATH = f"{API_PATH}?{urllib.parse.urlencode({'query': '{storeConfig{store_name}}'})}"

# Only fields every 2.4.x release from 2.4.1 (which added uid) has on
# ProductInterface, since an unknown field fails the whole query, plus the
# module-added _OPTIONAL_FIELDS, which a store without the module rejects. The
# listing argument goes in front of this selection (see _query)
_SELECTION = tuple(
    """
{
    total_count
    page_info { current_page page_size total_pages }
    items {
      __typename uid sku name url_key url_suffix stock_status
      description { html } short_description { html }
      categories { name }
      price_range {
        minimum_price { regular_price { value currency } final_price { value currency } }
        maximum_price { regular_price { value currency } final_price { value currency } }
      }
      media_gallery { url label position disabled }
      ... on ConfigurableProduct {
        configurable_options { attribute_code label values { value_index label } }
        variants {
          attributes { code label value_index }
          product {
            uid sku name stock_status image { url }
            price_range { minimum_price {
              regular_price { value currency } final_price { value currency } } }
          }
        }
      }
    }
} }
""".split()
)
# Fields a Magento module adds (stock_status: Magento_CatalogInventoryGraphQl), left
# out of the query once a store rejects them
_OPTIONAL_FIELDS = frozenset({"stock_status"})
_UNKNOWN_FIELD = re.compile(r'Cannot query field "(\w+)" on type')
# filter: {} lists the catalog-visible products; search: "" the search-visible ones,
# which leaves out products whose visibility is "Catalog" only
_Listing = Literal["filter", "search"]
_LISTINGS: dict[_Listing, str] = {"filter": "filter: {}", "search": 'search: ""'}

# Why a 200 answer has no products when it carries no GraphQL error: the answer
# isn't GraphQL's, so neither the search listing nor the product pages are tried
_NOT_JSON = "not JSON"
_NO_PRODUCTS = "no products in the answer"
_NOT_GRAPHQL = frozenset({_NOT_JSON, _NO_PRODUCTS})

_PAGE_SIZE_ERROR = re.compile(r"page ?size", re.I)
# "currentPage value 5 specified is greater than the 4 page(s) available."
_PAST_END_ERROR = re.compile(r"currentPage.*greater than", re.I)


class MagentoError(Exception):
    """The store's ``/graphql`` answered the first page without products."""


def get_api_url(
    store_url: str,
    page: int = 1,
    page_size: int = PAGE_SIZE,
    *,
    listing: _Listing = "filter",
    dropped: frozenset[str] = frozenset(),
) -> str:
    """Build the GraphQL GET URL for the given store, page and page size, paging
    ``listing`` (``"filter"`` or ``"search"``) without the ``dropped`` fields."""
    return _url(store_url, _query(listing, page_size, page, dropped))


def get_count_url(store_url: str) -> str:
    """Build the GraphQL GET URL that asks only for the search listing's ``total_count``."""
    return _url(
        store_url,
        f"{{ products({_LISTINGS['search']}, pageSize: 1, currentPage: 1) {{ total_count }} }}",
    )


def _query(listing: _Listing, page_size: int, page: int, dropped: frozenset[str]) -> str:
    selection = " ".join(token for token in _SELECTION if token not in dropped)
    head = f"products({_LISTINGS[listing]}, pageSize: {page_size}, currentPage: {page})"
    return f"{{ {head} {selection}"


def _url(store_url: str, query: str) -> str:
    parsed = normalize_url(store_url)
    encoded = urllib.parse.urlencode({"query": query})
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, API_PATH, "", encoded, ""))


async def run(ctx: StoreContext, emit: Emit) -> bool:
    """Emit every product from the store; return whether it got to the end.

    A first page without products reads the product pages instead; when they give
    no item either, a GraphQL error raises MagentoError, so the store reports
    ``error`` with Magento's message rather than ``empty``.
    """
    return await _Reader(ctx, emit).run()


@dataclass
class _Pass:
    """How paging one listing ended."""

    complete: bool  # whether the store got to the end of the listing
    ended: bool  # whether paging reached the listing's end, not cut short
    total: int | None  # the listing's total_count
    unique: int  # distinct products the listing gave


# A page's answer: its response, ``data.products`` and first GraphQL error
_Answer = tuple[Response, dict[str, Any] | None, str | None]
# Page 1's answer with products
_First = tuple[Response, dict[str, Any], str | None]


class _Reader:
    """One store's run: the first page and its retries, the listings, the fallback."""

    def __init__(self, ctx: StoreContext, emit: Emit) -> None:
        self.ctx = ctx
        self.emit = emit
        self.base = ctx.url
        self.size = PAGE_SIZE
        self.listing: _Listing = "filter"
        self.dropped: frozenset[str] = frozenset()
        self.emitted: set[str] = set()  # product keys emitted by any listing
        self.missed = 0  # items a resolver failed on
        self.missed_first = ""  # where the first was, and the GraphQL message
        self.field_errors = FieldErrors("listing")

    def url(self, page: int, listing: _Listing | None = None) -> str:
        listing = listing or self.listing
        return get_api_url(self.base, page, self.size, listing=listing, dropped=self.dropped)

    async def run(self) -> bool:
        first = await self._first_page()
        if isinstance(first, bool):
            return first
        listed = await self._page_listing(self.listing, first)
        complete = listed.complete
        if listed.ended and self.listing == "filter":
            complete = await self._search_too(listed) and complete
        return complete and not self.missed

    async def _first_page(self) -> _First | bool:
        """Page 1's answer with products, after the retries it allows; else whether
        the store got to the end without it (the product pages' result included)."""
        stats = self.ctx.session.stats
        while True:
            url, blocked = self.url(1), stats.robots_disallowed
            response = await _get(self.ctx, url)
            if response is None:
                return await self._first_skipped(url, stats.robots_disallowed > blocked)
            products, problem = _read_page(response)
            if products is not None:
                return response, products, problem
            if self._retry_first(problem):
                continue
            if self._may_search(problem) and (found := await self._search_instead()):
                return found
            return await self._unusable(response, problem)

    @property
    def retried(self) -> str | None:
        """The retry page 1 got after a 200 that already counted as a success (a
        page-size error or a rejected optional field), for diagnose(); else None."""
        if self.size != PAGE_SIZE:
            return "a page-size retry"
        if self.dropped:
            return f"a retry without {', '.join(sorted(self.dropped))}"
        return None

    async def _first_skipped(self, url: str, disallowed: bool) -> bool:
        """End a store whose first page got no response: robots.txt reads the product
        pages; a failed request is left to diagnose(), unless after a retry."""
        if disallowed:
            return await self._disallowed(url)
        if (retry := self.retried) is not None:
            raise MagentoError(f"{_endpoint(url)}: request failed after {retry}")
        return False

    def _retry_first(self, problem: str | None) -> bool:
        """Whether to ask for page 1 again after its GraphQL error: smaller after a
        page-size error, or without an optional field the store rejected."""
        if (smaller := _smaller_page_size(self.size, problem)) is not None:
            logger.info("Magento page size limit (%s); retrying with %d", problem, smaller)
            self.size = smaller
            return True
        if (field := self._optional_field(problem)) is not None:
            logger.info("Magento rejected %s (%s); retrying without it", field, problem)
            self.dropped |= {field}
            return True
        return False

    def _optional_field(self, problem: str | None) -> str | None:
        """The optional field a "Cannot query field" error names, if not yet dropped."""
        match = _UNKNOWN_FIELD.search(problem or "")
        field = match.group(1) if match else None
        return field if field in _OPTIONAL_FIELDS - self.dropped else None

    def _may_search(self, problem: str | None) -> bool:
        """Whether a first page's GraphQL error is worth retrying with the search
        listing: a store whose search engine rejects the empty filter."""
        return (
            problem is not None
            and problem not in _NOT_GRAPHQL
            and self.listing == "filter"
            and not _PAST_END_ERROR.search(problem)
        )

    async def _search_instead(self) -> _First | None:
        """Page 1 of the search listing, when it gives products; else None, its
        answer discarded so the filter listing's problem stays the reason."""
        response = await _get(self.ctx, self.url(1, "search"))
        if response is None:
            return None
        products, problem = _read_page(response)
        if products is None or not dicts(products["items"]):
            why = problem or f"HTTP {response.status}"
            logger.info("Magento search listing gave no products either: %s", why)
            return None
        logger.info("Magento rejected the filter listing; paging the search listing")
        self.listing = "search"
        return response, products, problem

    async def _disallowed(self, url: str) -> bool:
        """Read the product pages of a store whose robots.txt disallows the query."""
        await _note_query_disallowed(self.ctx, url)
        if self.ctx.query_disallowed:
            reason = "robots.txt disallows the GraphQL query"
        else:
            reason = f"robots.txt disallows {API_PATH}"
        return await _product_pages(self.ctx, self.emit, reason, may_return=True)

    async def _unusable(self, response: Response, problem: str | None) -> bool:
        """Whether the store got to the end, given a first page without products.

        A 404 or 410, or a GraphQL error, reads the product pages, unless the store
        looks like another platform; a 200 that isn't a GraphQL answer raises
        MagentoError. Other HTTP failures are left to diagnose(),
        except after a retry, whose error's 200 already counted as a success, which
        raises MagentoError.
        """
        ctx, endpoint = self.ctx, _endpoint(response.url)
        if problem is None:  # an HTTP failure
            logger.info("Magento GraphQL returned %d for %s page 1", response.status, endpoint)
            if (retry := self.retried) is not None:
                raise MagentoError(f"{endpoint}: HTTP {response.status} after {retry}")
            if response.status not in (404, 410):
                return False
            await probe_others(ctx)
            if ctx.suggested_platform is not None:
                return False
            reason = f"{endpoint}: HTTP {response.status}"
            return await _product_pages(ctx, self.emit, reason, may_return=True)
        if _PAST_END_ERROR.search(problem):
            return True
        await probe_others(ctx)
        reason = f"{endpoint}: {problem}"
        if ctx.suggested_platform is not None or problem in _NOT_GRAPHQL:
            raise MagentoError(reason)
        return await _product_pages(ctx, self.emit, reason, may_return=False)

    async def _page_listing(self, listing: _Listing, first: _First | None = None) -> _Pass:
        """Page ``listing`` from page 1 (``first`` when it was already read),
        emitting the products no listing emitted before. A listing that stops short
        sets its own ``"listing:<listing>"`` note."""
        seen = _Seen()
        page, total = 1, None
        while True:
            answer = first or await self._get_page(listing, page)
            first = None
            if isinstance(answer, str):
                where = _where(self.url(page, listing), page, listing)
                ended = _Pass(False, False, total, seen.unique)
                return self._stopped(listing, where, answer, ended)
            response, products, problem = answer
            where = _where(response.url, page, listing)
            if products is None:
                why = _unread_page(response, problem, where)
                ended = _Pass(why is None, why is None, total, seen.unique)
                return self._stopped(listing, where, why, ended)
            self._count_errors(response, products["items"], problem, where)
            if page == 1:
                self.size = _effective_page_size(products, self.size, where)
            total = _int(products.get("total_count"))
            ended = await self._take_page(response, products, seen, where, page)
            if ended is not None:
                return self._stopped(listing, where, ended[1], ended[0])
            page += 1
            # Past a redirect (http to https, apex to www), not through it on every page
            self.base = origin(response.url)

    async def _get_page(self, listing: _Listing, page: int) -> _Answer | str:
        """The page's answer, or why there is none."""
        stats = self.ctx.session.stats
        blocked = stats.robots_disallowed
        try:
            response = await self.ctx.session.get(self.url(page, listing))
        except RequestFailed as exc:
            logger.info("Magento GraphQL request failed: %s", exc)
            return f"request failed: {exc}"
        if response is None:
            return "blocked by robots.txt" if stats.robots_disallowed > blocked else "no response"
        return response, *_read_page(response)

    def _stopped(self, listing: _Listing, where: str, why: str | None, ended: _Pass) -> _Pass:
        """Note why ``listing`` stopped short, when it did (``why``); return ``ended``."""
        if why is not None:
            self.ctx.note(f"listing:{listing}", f"{listing} listing stopped at {where}: {why}")
        return ended

    def _count_errors(
        self, response: Response, items: list[Any], problem: str | None, where: str
    ) -> None:
        """Count a page's GraphQL errors before its products are emitted: items a
        resolver failed on, else fields an error nulled."""
        if problem is None:
            return
        if failed := _missed_items(response, items, problem, where):
            self.missed += failed
            self.missed_first = self.missed_first or f"{where}: {problem}"
            self.ctx.note(
                "unresolved",
                f"{plural(self.missed, 'product')} failed to resolve "
                f"(first on {self.missed_first})",
            )
        else:
            self.field_errors.add(self.ctx, where, problem)

    async def _take_page(
        self,
        response: Response,
        products: dict[str, Any],
        seen: _Seen,
        where: str,
        page: int,
    ) -> tuple[_Pass, str | None] | None:
        """Emit a page's new products; return how the listing ended and why it fell
        short, if it did, or None to read the next page."""
        total = _int(products.get("total_count"))
        last = _int(_dig(products, "page_info", "total_pages"))
        batch = dicts(products["items"])
        if not batch:
            why = seen.finish(total, where)
            return _Pass(why is None, True, total, seen.unique), why
        logger.info("Magento: %d products from %s", len(batch), where)
        fresh = seen.fresh(batch)
        if fresh is None:
            # A server ignoring currentPage would otherwise repeat this page forever
            logger.warning("Page repeated earlier products; stopping at %s", where)
            why = "the page repeated earlier products"
            return _Pass(False, False, total, seen.unique), why
        for product in fresh:
            key = _key(product)
            if key is not None:
                if key in self.emitted:  # an earlier listing emitted it
                    continue
                self.emitted.add(key)
            await self.emit(_item(product, response, self.ctx.images))
        if _last_page(page, self.size, total, last):
            why = seen.finish(total, where)
            return _Pass(why is None, True, total, seen.unique), why
        return None

    async def _search_too(self, listed: _Pass) -> bool:
        """Page the search listing too when its ``total_count`` is larger than the
        filter listing's, for products visible in search only; return whether that
        pass, if any, got to the end.

        Seeing only the net count, this misses search-only products when there are
        no more of them than catalog-only ones.
        """
        count = await self._search_count()
        catalog = listed.total if listed.total is not None else listed.unique
        if count is None or count <= catalog:
            return True
        logger.warning(
            "Magento: %d search-visible vs %d catalog-visible products; "
            "reading the search listing too",
            count,
            catalog,
        )
        return (await self._page_listing("search")).complete

    async def _search_count(self) -> int | None:
        """The search listing's ``total_count``; None, logged, when it isn't known."""
        response = await _get(self.ctx, get_count_url(self.base))
        data = response.json_or_none() if response is not None and response.ok else None
        count = _int(_dig(data, "data", "products", "total_count"))
        if count is None:
            if response is None:
                why = "no answer"
            elif not response.ok:
                why = f"HTTP {response.status}"
            else:
                why = _first_error(data) or "no total_count"
            logger.info("Magento search count unavailable (%s); not checking it", why)
        return count


def _last_page(page: int, size: int, total: int | None, last: int | None) -> bool:
    """Whether ``page`` is the listing's last, by ``total_pages`` (``last``) when the
    answer gives one, else by ``total_count``."""
    if last is not None and last > 0:
        return page >= last
    return total is not None and page * size >= total


def _where(url: str, page: int, listing: _Listing) -> str:
    where = f"{_endpoint(url)} page {page}"
    return where if listing == "filter" else f"{where} of the {listing} listing"


def _unread_page(response: Response, problem: str | None, where: str) -> str | None:
    """Why a listing failed on a page without products; None past its end."""
    if problem is not None and _PAST_END_ERROR.search(problem):
        return None
    if problem is None:
        logger.info("Magento GraphQL returned %d for %s", response.status, where)
        return f"HTTP {response.status}"
    logger.warning("Magento GraphQL failed for %s: %s", where, problem)
    return problem


async def _product_pages(ctx: StoreContext, emit: Emit, reason: str, *, may_return: bool) -> bool:
    """Read the product pages' schema.org Product data as ``generic`` does, since
    the GraphQL query couldn't be used (``reason``).

    With no item, raise MagentoError naming both reasons, unless ``may_return``
    (the query 404ed or robots.txt disallowed it) and no 2xx was counted, which
    returns False so diagnose() reports the 404 or robots.txt.
    """
    # Both import this module at module level
    from shopify_spy import _generic as generic
    from shopify_spy._wix import _sitemap_outcome

    logger.warning("Magento %s: %s; reading product pages instead", ctx.url, reason)
    ctx.no_item_reason = reason
    stats = ctx.session.stats
    before = (stats.successes, Counter(stats.by_status), stats.robots_disallowed)
    emitted = False

    async def emit_page(item: dict[str, Any]) -> None:
        nonlocal emitted
        # Set before the first item is handed off, so it survives a StopStore
        ctx.products_from = "product pages"
        emitted = True
        await emit(item)

    try:
        # hint=False: generic's wrong-platform probe would suggest Magento itself
        complete = await generic.read_pages(
            ctx,
            emit_page,
            platform="magento",
            source="product_page",
            reason_prefix=reason,
            hint=False,
        )
    except generic.GenericError as exc:
        text = str(exc)
        message = text if text.startswith(f"{reason}; ") else f"{reason}; {text}"
    else:
        if emitted:
            return complete
        message = f"{reason}; no product pages read ({_sitemap_outcome(stats, *before)})"
    if may_return and stats.successes == 0:
        logger.warning("Magento %s: %s", ctx.url, message)
        return False
    raise MagentoError(message)


async def _get(ctx: StoreContext, url: str) -> Response | None:
    """The response, or None if the request failed or was skipped (robots.txt)."""
    try:
        return await ctx.session.get(url)
    except RequestFailed as exc:
        logger.info("Magento GraphQL request failed: %s", exc)
        return None


async def _note_query_disallowed(ctx: StoreContext, url: str) -> None:
    """Record that robots.txt disallows the query URL but not ``/graphql`` itself,
    as ``Disallow: /*?`` does, for the store's hint."""
    session = ctx.session
    rules = await session.registry.robots(url, session)
    agents = session.robots_agents
    if not rules.allowed(url, *agents) and rules.allowed(_endpoint(url), *agents):
        ctx.query_disallowed = True


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _effective_page_size(products: dict[str, Any], size: int, where: str) -> int:
    """The page size to page with: the first answer's ``page_info.page_size`` when
    it is smaller than ``size`` and the page holds no more items than that."""
    answered = _int(_dig(products, "page_info", "page_size"))
    if answered is None or not 1 <= answered < size or len(products["items"]) > answered:
        return size
    logger.info("Magento answered page size %d for %d at %s; paging with it", answered, size, where)
    return answered


def _missed_items(response: Response, items: list[Any], problem: str, where: str) -> int:
    """Log a page's GraphQL errors; return how many items a resolver failed on."""
    logger.warning("Magento GraphQL answered with errors for %s: %s", where, problem)
    if failed := _failed_items(response, items):
        logger.warning("Magento: %d products failed to resolve on %s", failed, where)
    return failed


def _failed_items(response: Response, items: list[Any]) -> int:
    """How many of a page's null ``items`` a GraphQL error's ``path`` names
    (``["products", "items", 1, ...]``): products a resolver failed on."""
    errors = _dig(response.json_or_none(), "errors")
    failed = set()
    for error in dicts(errors):
        path = error.get("path")
        if not isinstance(path, list) or len(path) < 3 or path[:2] != ["products", "items"]:
            continue
        index = _int(path[2])
        if index is not None and 0 <= index < len(items) and items[index] is None:
            failed.add(index)
    return len(failed)


def _endpoint(url: str) -> str:
    """A GraphQL URL without its query string, which is most of it."""
    return url.split("?", 1)[0]


class _Seen:
    """Products emitted so far, by ``uid`` (or ``sku``), and whether any repeated."""

    def __init__(self) -> None:
        self.keys: set[str] = set()
        self.unkeyed = 0
        self.repeats = False

    @property
    def unique(self) -> int:
        return len(self.keys) + self.unkeyed

    def fresh(self, batch: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        """The products not emitted before; None if every one was."""
        keys = [_key(p) for p in batch]
        if all(k is not None and k in self.keys for k in keys):
            return None
        fresh = []
        for key, product in zip(keys, batch, strict=True):
            if key is None:
                self.unkeyed += 1
            elif key in self.keys:
                self.repeats = True
                continue
            else:
                self.keys.add(key)
            fresh.append(product)
        return fresh

    def finish(self, total: int | None, where: str) -> str | None:
        """Why the store didn't get to the end, now that paging has; None if it did.

        Fewer products than ``total_count`` can be ones the storefront hides (such
        as out-of-stock ones); with a repeat, the page order shifted between pages,
        so products were likely missed.
        """
        unique = self.unique
        if total is None or unique >= total:
            return None
        shifted = "some repeated, so the page order shifted"
        logger.warning(
            "Magento: %d products, fewer than total_count %d, from %s%s",
            unique,
            total,
            where,
            f"; {shifted}" if self.repeats else "",
        )
        if not self.repeats:
            return None
        return f"{unique} products, fewer than total_count {total}, and {shifted}"


def _key(product: dict[str, Any]) -> str | None:
    for field in ("uid", "sku"):
        value = product.get(field)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and value != "":
            return f"{field}:{value}"
    return None


def _read_page(response: Response) -> tuple[dict[str, Any] | None, str | None]:
    """``_read``, with a page whose items a GraphQL error nulled out all of read as
    one without products: resolver errors null out the items they hit."""
    products, problem = _read(response)
    if products is not None and problem is not None and not dicts(products["items"]):
        return None, problem
    return products, problem


def _read(response: Response) -> tuple[dict[str, Any] | None, str | None]:
    """The answer's ``data.products`` (when its ``items`` is a list) and its first
    GraphQL error, or why there are no products.

    A non-2xx answer gives (None, None), unless it's a 400 or 5xx with a GraphQL
    ``errors`` body: Magento answers 500 for errors raised outside resolvers, such
    as query complexity and depth limits.
    """
    data = response.json_or_none()
    error = _first_error(data)
    if not response.ok:
        graphql_error = response.status == 400 or response.status >= 500
        return None, error if graphql_error else None
    if data is None:
        return None, _NOT_JSON
    products = _dig(data, "data", "products")
    if isinstance(products, dict) and isinstance(products.get("items"), list):
        return products, error
    return None, error or _NO_PRODUCTS


def _dig(data: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _first_error(data: Any) -> str | None:
    errors = data.get("errors") if isinstance(data, dict) else None
    if not isinstance(errors, list) or not errors:
        return None
    first = errors[0]
    message = first.get("message") if isinstance(first, dict) else None
    return message if isinstance(message, str) and message else str(first)


def _smaller_page_size(size: int, problem: str | None) -> int | None:
    """The page size to retry the first page with after a page-size error: the
    largest number in the error below ``size`` (a message can echo the size asked
    for beside the limit), else half, at least 1; None when this isn't one.
    """
    if problem is None or size <= 1 or not _PAGE_SIZE_ERROR.search(problem):
        return None
    named = max((n for n in map(int, re.findall(r"\d+", problem)) if n < size), default=None)
    return max(1, size // 2 if named is None else named)


async def probe_others(ctx: StoreContext) -> None:
    """Suggest another platform when the store answers like Shopify or WooCommerce
    (for Magento, ``/graphql`` is also WPGraphQL's default endpoint)."""
    await ctx.probe_platform("/products.json", _looks_like_shopify, "shopify")
    if ctx.suggested_platform is None:
        await ctx.probe_platform("/wp-json/", _looks_like_woocommerce, "woocommerce")


def looks_like_magento(data: Any) -> bool:
    """Whether a ``STORE_CONFIG_PATH`` answer has Magento's ``storeConfig``."""
    return isinstance(_dig(data, "data", "storeConfig"), dict)


def _item(product: dict[str, Any], response: Response, images: bool) -> dict[str, Any]:
    site = origin(response.url)
    url_key, suffix = product.get("url_key"), product.get("url_suffix")
    product["store"] = urllib.parse.urlsplit(response.url).netloc
    product["platform"] = "magento"
    product["html_url"] = (
        f"{site}/{url_key}{suffix if isinstance(suffix, str) else ''}"
        if isinstance(url_key, str) and url_key
        else None
    )
    product["image_urls"] = gallery_urls(product) if images else []
    return product


def gallery_urls(product: dict[str, Any]) -> list[str]:
    """The product's ``media_gallery`` URLs ordered by position, without disabled ones."""
    entries = [
        e
        for e in dicts(product.get("media_gallery"))
        if not e.get("disabled") and isinstance(e.get("url"), str) and e["url"]
    ]
    entries.sort(key=_position)
    return [e["url"] for e in entries]


def _position(entry: dict[str, Any]) -> float:
    position = entry.get("position")
    if isinstance(position, (int, float)) and not isinstance(position, bool):
        return position
    return float("inf")
