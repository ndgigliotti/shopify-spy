"""Wix Stores: the storefront GraphQL ``catalog.products`` query.

Every Wix site serves visitor tokens at ``/_api/v1/access-tokens``, one ``instance``
per installed app; the Wix Stores app's is the token the site's own store pages send
to ``/_api/wix-ecommerce-storefront-web/api``. The adapter takes that token and pages
``catalog.products`` 100 at a time by offset, sending the token as the
``Authorization`` header. The API is Wix's own and undocumented, so the query asks
only for public catalog fields, each checked live. A rejected token (a 401, or
after the first page a 403 that isn't a challenge) fetches the tokens again once, as
tokens expire.

When the API fails outright, refuses with a 403 or a challenge (not a 429 or 430), or
lists no products on its first page, the product pages that
``/store-products-sitemap.xml`` lists are read with the ``generic`` platform's reader
instead, each item the page's Product node with ``platform="wix"`` and
``source="product_page"``.

With ``collections``, ``catalog.categories`` is paged first, and each catalog item
gains ``categories``, the names of its ``categoryIds``.

No language or currency is chosen, so the site's default is scraped.
"""

from __future__ import annotations

import json
import logging
import urllib.parse
from collections import Counter
from typing import Any

from shopify_spy import _generic as generic
from shopify_spy._fetch import Response
from shopify_spy._magento import _dig, _first_error
from shopify_spy._policy import TOO_MANY_REQUESTS_STATUSES, is_challenge
from shopify_spy._session import (
    Emit,
    FieldErrors,
    RequestFailed,
    RequestKind,
    StoreContext,
    StoreStats,
)
from shopify_spy._utils import dicts, origin

__all__ = ["WixError", "image_urls", "is_product_url", "looks_like_wix", "run"]

logger = logging.getLogger("shopify_spy")

TOKENS_PATH = "/_api/v1/access-tokens"
API_PATH = "/_api/wix-ecommerce-storefront-web/api"
STORES_APP_ID = "1380b703-ce81-ff05-f115-39571d94dfcd"  # the Wix Stores app
PAGE_SIZE = 100
PRODUCT_SHAPE = "/product-page/<slug>"
# Where a ``media`` entry's bare file name is served
MEDIA_URL = "https://static.wixstatic.com/media/"
# A prerequisite, not the data: its 200 must not make diagnose() call a store whose
# catalog then fails ``empty``. Not deduped, so a rejected token can be fetched again
# after detection's probe. Like CATALOG, a 403 is final: a path rule's 403 would
# otherwise be retried and spend the store's one profile switch
TOKEN = RequestKind("wix-token", dedupe=False, success=False, rotate_on=frozenset({429}))
# An expired token's 403 goes straight to the token refresh, rather than being retried
# with the same token (see DETECT_PRODUCTS in _session.py)
CATALOG = RequestKind("wix-catalog", rotate_on=frozenset({429}))

# How a token or first-page request failed
_LIMITED = "rate limited"  # a 429 or 430: diagnose() reports it
_REFUSED = "refused"  # a 403, or a challenge that isn't a 429 or 430
_FAILED = "failed"  # the API is gone or broken: 404, 410, 5xx, robots.txt, bad answer
_UNEXPECTED = "unexpected"

_QUERY = " ".join(
    """
query Products($offset: Int, $limit: Int) { catalog {
  products(offset: $offset, limit: $limit, onlyVisible: true) { totalCount list {
    id name description urlPart pageUrl sku brand productType ribbon
    price comparePrice discountedPrice currency isInStock isVisible
    inventory { status quantity }
    media { url mediaType width height }
    options { id title optionType selections { id value description } }
    productItems {
      id optionsSelections sku price comparePrice weight isVisible inventory { status quantity }
    }
    categoryIds creationDate lastUpdated
  } }
} }
""".split()
)


_CATEGORIES_QUERY = " ".join(
    """
query Categories($offset: Int, $limit: Int) { catalog {
  categories(offset: $offset, limit: $limit) { totalCount list { id name } }
} }
""".split()
)


class WixError(Exception):
    """The site has no Wix Stores app, or its catalog API answered in a way the
    adapter can't read."""


class _Failure(Exception):
    """A token or first-page request that didn't give what the adapter needs."""

    def __init__(self, outcome: str, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.status = status  # the answer's HTTP status, if there was one


def is_product_url(url: str) -> bool:
    """Whether ``url`` is a ``/product-page/<slug>`` page, maybe after one language
    segment (``/fr/product-page/<slug>``)."""
    try:
        segments = [s for s in urllib.parse.urlsplit(url).path.split("/") if s]
    except ValueError:
        return False
    return len(segments) in (2, 3) and segments[-2] == "product-page"


def looks_like_wix(data: Any) -> bool:
    """Whether a ``TOKENS_PATH`` answer is a Wix site's: an ``apps`` object and a
    ``metaSiteId`` string, with or without the Wix Stores app."""
    return (
        isinstance(data, dict)
        and isinstance(data.get("apps"), dict)
        and isinstance(data.get("metaSiteId"), str)
    )


async def run(ctx: StoreContext, emit: Emit) -> bool:
    """Emit every product in the store's catalog; return whether it got to the end.

    A site without the Wix Stores app raises WixError. A 429 or 430 on the tokens or
    the first catalog page returns False, so diagnose() reports it.
    """
    try:
        site, instance = await _token(ctx, ctx.url)
    except _Failure as failure:
        return await _first_failure(ctx, emit, failure)
    except WixError:  # no Wix Stores app
        ctx.suggested_platform = "generic"
        raise
    categories = await _categories(ctx, site, instance) if ctx.collections else None
    return await _Pager(ctx, emit, site, instance, categories).run()


async def _token(ctx: StoreContext, site: str) -> tuple[str, str]:
    """The site's origin after redirects and its Wix Stores ``instance``.

    Raises _Failure when there is none, and WixError when the site answers without
    the Wix Stores app.
    """
    url = f"{site}{TOKENS_PATH}"
    try:
        response = await ctx.session.get(url, kind=TOKEN)
    except RequestFailed as exc:
        raise _Failure(_FAILED, f"{url}: request failed: {exc.cause}") from exc
    if response is None:
        raise _Failure(_FAILED, f"{url}: disallowed by robots.txt")
    if (outcome := _outcome(response)) is not None:
        raise _Failure(outcome, f"{url}: {_status(response)}", response.status)
    data = response.json_or_none()
    apps = _dig(data, "apps")
    if not isinstance(apps, dict):
        why = "not JSON" if data is None else "no apps in the answer"
        raise _Failure(_FAILED, f"{url}: {why}")
    instance = _dig(apps, STORES_APP_ID, "instance")
    if not isinstance(instance, str) or not instance:
        raise WixError(
            f"{url}: the site has no Wix Stores app, so no catalog to read; try the "
            "generic platform, which reads product pages"
        )
    # Past apex-to-www and http-to-https redirects: a POST isn't redirected
    return origin(response.url), instance


def _outcome(response: Response) -> str | None:
    """How a non-2xx (or challenge) answer failed; None for a usable 2xx."""
    status = response.status
    if status in TOO_MANY_REQUESTS_STATUSES:
        return _LIMITED
    if status == 403 or is_challenge(response):
        return _REFUSED
    if status in (404, 410) or status >= 500:
        return _FAILED
    return None if response.ok else _UNEXPECTED


def _status(response: Response) -> str:
    challenge = " (a challenge)" if is_challenge(response) else ""
    return f"HTTP {response.status}{challenge}"


async def _first_failure(ctx: StoreContext, emit: Emit, failure: _Failure) -> bool:
    """End a store whose tokens or first catalog page failed: a rate limit is left to
    diagnose(), anything else reads the product pages."""
    if failure.outcome == _LIMITED:
        logger.info("Wix %s: rate limited: %s", ctx.url, failure)
        return False
    if failure.outcome == _UNEXPECTED:
        raise WixError(str(failure))
    # A 503 challenge isn't one: with no page read, diagnose() would call it unavailable
    refused = failure.outcome == _REFUSED and failure.status == 403
    return await _fallback(ctx, emit, str(failure), refused=refused)


async def _fallback(
    ctx: StoreContext, emit: Emit, reason: str, *, refused: bool, empty_api: bool = False
) -> bool:
    """Read the product pages the sitemap lists after the catalog API failed
    (``reason``), refused with a 403 (``refused``), or listed no products
    (``empty_api``).

    With nothing read, raise WixError naming both reasons, since the catalog's 200
    (GraphQL errors included) would make diagnose() say empty. Two cases return
    instead: a 403 refusal with no 2xx counted, so diagnose() reports the refusal;
    and an empty catalog, so a store whose sitemap lists no product page either is
    empty.
    """
    logger.warning("Wix %s: %s; reading the product pages its sitemap lists", ctx.url, reason)
    ctx.no_item_reason = reason
    stats = ctx.session.stats
    before = (stats.successes, Counter(stats.by_status), stats.robots_disallowed)
    emitted = 0

    async def emit_page(item: dict[str, Any]) -> None:
        nonlocal emitted
        if not emitted:
            ctx.products_from = "product pages"
        emitted += 1
        await emit(item)

    try:
        complete = await generic.read_pages(
            ctx,
            emit_page,
            platform="wix",
            source="product_page",
            keep=is_product_url,
            product_shape=PRODUCT_SHAPE,
        )
    except generic.GenericError as exc:
        pages_reason = str(exc)
        # A store with no products has no products sitemap, so the index lists only
        # pages-sitemap.xml, whose pages are all turned down: as empty as no sitemap
        complete = True if pages_reason.startswith(f"no product page ({PRODUCT_SHAPE})") else None
    else:
        if emitted:
            if empty_api:
                logger.warning(
                    "Wix %s: the catalog API listed no products, but %d product pages did",
                    ctx.url,
                    emitted,
                )
            return complete
        pages_reason = f"no product pages read ({_sitemap_outcome(stats, *before)})"
    if refused and stats.successes == 0:
        logger.warning("Wix %s: %s; %s", ctx.url, reason, pages_reason)
        return False  # diagnose() reports the 403, or robots.txt
    if empty_api and complete is not None:
        return complete
    raise WixError(f"{reason}; {pages_reason}")


def _sitemap_outcome(
    stats: StoreStats, successes: int, by_status: Counter[int], robots_disallowed: int
) -> str:
    """Why ``read_pages`` returned with no item, from the session's counts since
    ``successes``, ``by_status`` and ``robots_disallowed``: it returns only a bool."""
    if stats.successes > successes:
        return "the sitemap lists no product page"
    if stats.robots_disallowed > robots_disallowed:
        return "robots.txt disallows the sitemaps"
    statuses = sorted((stats.by_status - by_status).keys())
    named = f": {', '.join(f'HTTP {s}' for s in statuses)}" if statuses else ""
    return f"no sitemap answered 2xx{named}"


async def _categories(ctx: StoreContext, site: str, instance: str) -> dict[str, str] | None:
    """Every category's name by id, or None after logging why they couldn't be read:
    the names are extras, so their failure doesn't fail the store."""
    api = _api(site)
    names: dict[str, str] = {}
    offset = 0
    while True:
        where = f"{api} categories offset {offset}"
        try:
            batch, total = await _category_page(ctx, api, instance, offset)
        except _Failure as failure:
            logger.warning("Wix %s: no category names: %s", where, failure)
            return None
        for category in batch:
            id_, name = category.get("id"), category.get("name")
            if isinstance(id_, str) and isinstance(name, str):
                names[id_] = name
        offset += PAGE_SIZE
        # The offset only grows, so a server repeating pages stops at totalCount
        if not batch or not isinstance(total, int) or offset >= total:
            return names


async def _category_page(
    ctx: StoreContext, api: str, instance: str, offset: int
) -> tuple[list[dict[str, Any]], Any]:
    """One ``catalog.categories`` page's list and ``totalCount``, or raise _Failure."""
    body = {
        "query": _CATEGORIES_QUERY,
        "variables": {"offset": offset, "limit": PAGE_SIZE},
        "source": "WixStoresWebClient",
    }
    try:
        response = await ctx.session.post(
            api, json.dumps(body).encode(), headers=_headers(instance), kind=CATALOG
        )
    except RequestFailed as exc:
        raise _Failure(_FAILED, f"request failed: {exc.cause}") from exc
    if response is None:
        raise _Failure(_FAILED, "disallowed by robots.txt")
    if not response.ok or is_challenge(response):
        raise _Failure(_FAILED, _status(response))
    data = response.json_or_none()
    page = _dig(data, "data", "catalog", "categories")
    if not isinstance(page, dict) or not isinstance(page.get("list"), list):
        raise _Failure(_FAILED, _first_error(data) or "no categories in the answer")
    return dicts(page["list"]), page.get("totalCount")


def _api(site: str) -> str:
    return f"{site}{API_PATH}"


def _headers(instance: str) -> dict[str, str]:
    return {
        "Authorization": instance,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


class _Pager:
    """One store's walk through ``catalog.products``."""

    def __init__(
        self,
        ctx: StoreContext,
        emit: Emit,
        site: str,
        instance: str,
        categories: dict[str, str] | None = None,
    ) -> None:
        self.ctx = ctx
        self.emit = emit
        self.site = site
        self.instance = instance
        self.categories = categories  # names by id, with collections
        self.offset = 0
        self.page = 1
        self.refreshed = False  # the token was refreshed since the last good page
        self.seen: set[Any] = set()  # product ids emitted
        self.field_errors = FieldErrors("catalog")

    @property
    def api(self) -> str:
        return _api(self.site)

    @property
    def where(self) -> str:
        return f"{self.api} offset {self.offset}"

    async def run(self) -> bool:
        while True:
            try:
                done = await self._next()
            except _Failure as failure:
                if self.page == 1:
                    return await _first_failure(self.ctx, self.emit, failure)
                if failure.outcome == _UNEXPECTED:
                    raise WixError(str(failure)) from None
                logger.warning("Wix stopped at %s: %s", self.where, failure)
                why = str(failure).removeprefix(f"{self.where}: ").removeprefix(f"{self.api}: ")
                return self._stopped(why)
            if done is not None:
                return done

    async def _next(self) -> bool | None:
        """Request the next page; whether the store got to the end, or None to send
        the next request. Raises _Failure for a page that gave no products."""
        try:
            response = await self.ctx.session.post(
                self.api, self._body(), headers=_headers(self.instance), kind=CATALOG
            )
        except RequestFailed as exc:
            raise _Failure(_FAILED, f"{self.where}: request failed: {exc.cause}") from exc
        if response is None:
            raise _Failure(_FAILED, f"{self.api}: disallowed by robots.txt")
        if self._rejected(response):
            await self._refresh(response)
            return None
        products = self._read(response)
        return await self._take(products)

    def _stopped(self, reason: str) -> bool:
        """Note why the walk stopped after its first page; False, as it's partial."""
        self.ctx.note("pager", f"stopped at {self.where}: {reason}")
        return False

    def _body(self) -> bytes:
        variables = {"offset": self.offset, "limit": PAGE_SIZE}
        body = {"query": _QUERY, "variables": variables, "source": "WixStoresWebClient"}
        return json.dumps(body).encode()

    def _rejected(self, response: Response) -> bool:
        """Whether the answer rejects the token: a 401, or after the first page a 403
        that isn't a challenge (on the first page a 403 is a refusal)."""
        if response.status == 401:
            return True
        return response.status == 403 and self.page > 1 and not is_challenge(response)

    async def _refresh(self, response: Response) -> None:
        """Swap in a fresh instance from the tokens, or raise _Failure."""
        message = _first_error(response.json_or_none()) or "no GraphQL message"
        rejected = f"{self.where}: token rejected (HTTP {response.status}): {message}"
        if self.refreshed:
            raise _Failure(_FAILED, f"{rejected}; a second time after a new token")
        self.refreshed = True
        try:
            _, instance = await _token(self.ctx, self.site)
        except _Failure as failure:
            # A rate limit on the refresh is still the host asking to slow down
            outcome = _LIMITED if failure.outcome == _LIMITED else _FAILED
            raise _Failure(outcome, f"{rejected}; fetching a new one: {failure}") from None
        except WixError as exc:
            raise _Failure(_FAILED, f"{rejected}; fetching a new one: {exc}") from None
        if instance == self.instance:
            raise _Failure(_FAILED, f"{rejected}; fetching a new one gave the same token")
        logger.info("Wix token rejected at %s; retrying with a new one", self.where)
        self.instance = instance

    def _read(self, response: Response) -> dict[str, Any]:
        """The answer's ``data.catalog.products`` (with a ``list``), or raise _Failure."""
        data = response.json_or_none()
        error = _first_error(data)
        outcome = _outcome(response)
        if outcome == _UNEXPECTED and response.status == 400 and error:
            outcome = _FAILED  # a GraphQL validation error: the query no longer fits
        if outcome is not None:
            detail = f": {error}" if error else ""
            raise _Failure(outcome, f"{self.where}: {_status(response)}{detail}", response.status)
        if data is None:
            raise _Failure(_FAILED, f"{self.where}: not JSON")
        products = _dig(data, "data", "catalog", "products")
        if not isinstance(products, dict) or not isinstance(products.get("list"), list):
            raise _Failure(_FAILED, f"{self.where}: {error or 'no catalog products in the answer'}")
        if error is not None:
            # A field's resolver can fail (pageUrl has, on every product) while the
            # rest of each product comes back
            logger.warning("Wix GraphQL answered with errors for %s: %s", self.where, error)
            if (missing := _field_error(data)) is not None:
                self.field_errors.add(self.ctx, self.where, missing)
        return products

    async def _take(self, products: dict[str, Any]) -> bool | None:
        batch = dicts(products["list"])
        total = products.get("totalCount")
        if not batch:
            if self.page == 1:
                # No product comes from the catalog, so its field errors cost none
                self.ctx.note("fields", None)
                return await _fallback(
                    self.ctx,
                    self.emit,
                    f"{self.where}: the catalog API listed no products",
                    refused=False,
                    empty_api=True,
                )
            if isinstance(total, int) and self.offset < total:
                logger.warning(
                    "Wix: an empty page at %s before totalCount %d; stopping", self.where, total
                )
                return self._stopped(f"an empty page before totalCount {total}")
            return True
        fresh = [p for p in batch if p.get("id") not in self.seen]
        if not fresh:
            # A server ignoring the offset would otherwise repeat this page forever
            logger.warning("Wix: page repeated earlier products; stopping at %s", self.where)
            return self._stopped("the page repeated earlier products")
        logger.info("Wix: %d products from %s", len(batch), self.where)
        self.refreshed = False
        for product in fresh:
            self.seen.add(product.get("id"))
            item = _item(product, self.site, self.ctx.images)
            if self.categories is not None:
                item["categories"] = _category_names(product, self.categories)
            await self.emit(item)
        self.offset += PAGE_SIZE
        self.page += 1
        if not isinstance(total, int) or self.offset >= total:
            return True
        return None


def _field_error(data: Any) -> str | None:
    """The message of the first GraphQL error that leaves a product field missing;
    None when every error is on ``pageUrl``, which ``_html_url`` recovers."""
    errors = data.get("errors") if isinstance(data, dict) else None
    for error in dicts(errors):
        path = error.get("path")
        names = [p for p in path if isinstance(p, str)] if isinstance(path, list) else []
        if names and names[-1] == "pageUrl":
            continue
        message = error.get("message")
        return message if isinstance(message, str) and message else str(error)
    return None


def _item(product: dict[str, Any], site: str, images: bool) -> dict[str, Any]:
    product["store"] = urllib.parse.urlsplit(site).netloc
    product["platform"] = "wix"
    product["html_url"] = _html_url(product, site)
    product["image_urls"] = image_urls(product) if images else []
    product["source"] = "catalog_api"
    return product


def _category_names(product: dict[str, Any], names: dict[str, str]) -> list[str]:
    ids = product.get("categoryIds")
    if not isinstance(ids, list):
        return []
    return [names[i] for i in ids if isinstance(i, str) and i in names]


def _html_url(product: dict[str, Any], site: str) -> str | None:
    page_url = product.get("pageUrl")
    if isinstance(page_url, str) and page_url:
        return urllib.parse.urljoin(f"{site}/", page_url)
    slug = product.get("urlPart")
    if isinstance(slug, str) and slug:
        return f"{site}/product-page/{slug}"
    return None


def image_urls(product: dict[str, Any]) -> list[str]:
    """The product's image ``media`` URLs, a bare file name served from Wix's media
    host."""
    urls: list[str] = []
    for entry in dicts(product.get("media")):
        url = entry.get("url")
        kind = entry.get("mediaType")
        if not isinstance(url, str) or not url or str(kind).upper() not in ("PHOTO", "IMAGE"):
            continue
        full = url if urllib.parse.urlsplit(url).scheme else f"{MEDIA_URL}{url}"
        if full not in urls:
            urls.append(full)
    return urls
