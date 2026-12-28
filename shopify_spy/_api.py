"""Public scraping API: ``scrape()`` for scripts, ``scrape_async()`` for async code.

Both are thin entry points over the same async core (runner.py). ``scrape()`` drives
a private event loop on the caller's thread, one item at a time; it can't run
inside an already-running loop (Jupyter, async code), where ``scrape_async()``
works instead.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import os
import sys
import time
import warnings
import weakref
from collections.abc import AsyncIterator, Callable, Generator, Iterable, Iterator
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from shopify_spy._fetch import (
    DEFAULT_IMPERSONATE,
    IMPERSONATE_PROFILES,
    ca_locations,
    check_proxy_support,
    validate_impersonate,
)
from shopify_spy._policy import ThrottleSettings
from shopify_spy._proxies import ProxyLine, parse_proxy_lines
from shopify_spy._results import RunResult, ScrapeFailed, StoreResult, run_finish_reason
from shopify_spy._runner import RunConfig, Runner
from shopify_spy._utils import blank_to_none, is_valid_url, normalize_url, origin


def _docs_url() -> str:
    """The docs/ folder for the installed release, so help links match the code."""
    try:
        ref = f"v{version('shopify-spy')}"
    except PackageNotFoundError:
        ref = "master"
    return f"https://github.com/ndgigliotti/shopify-spy/blob/{ref}/docs"


DOCS_URL = _docs_url()

RUNNING_LOOP_ERROR = (
    "An event loop is already running (e.g. Jupyter or async code). "
    "Use `async for item in scrape_async(...)` instead."
)


class ScrapeWarning(UserWarning):
    """Issued by ``on_failure="warn"`` when stores failed."""


class ScrapeOptions(BaseModel):
    """Options shared by ``scrape()`` and ``scrape_async()``; see their docstrings."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    platform: Literal[
        "auto",
        "shopify",
        "woocommerce",
        "magento",
        "bigcommerce",
        "generic",
        "squarespace",
        "prestashop",
        "wix",
    ] = "auto"
    products: bool = True
    collections: bool = False
    images: bool = False
    images_dir: Path | None = None
    max_items_per_store: int | None = Field(default=None, ge=1)
    bail: float | None = Field(default=30.0, ge=0)
    concurrent_requests: int = Field(default=16, ge=1)
    request_timeout: float = Field(default=180.0, gt=0)
    retries: int = Field(default=2, ge=0)
    user_agent: str | None = None
    respect_robots_txt: bool = True
    verify_tls: bool = True
    proxy: str | None = Field(default=None, repr=False)
    proxies: list[str] | None = Field(default=None, repr=False)
    # None: DEFAULT_IMPERSONATE, or impersonation off when user_agent is set
    impersonate: str | None = None
    rotate: bool = True
    max_concurrent_stores: int | None = Field(default=16, ge=1)
    throttle: bool = True
    throttle_start_delay: float = Field(default=1.0, ge=0)
    throttle_max_delay: float = Field(default=60.0, ge=0)
    throttle_min_delay: float = Field(default=1.0, ge=0)
    throttle_image_delay: float = Field(default=0.25, ge=0)
    throttle_jitter: float = Field(default=0.5, ge=0, le=1)
    throttle_target_concurrency: float = Field(default=1.0, ge=0.1)
    on_failure: Literal["raise", "warn", "ignore"] = "raise"
    strict: bool = False
    fetcher_factory: Callable[[], Any] | None = None  # provisional

    @field_validator("user_agent")
    @classmethod
    def _blank_user_agent(cls, value: str | None) -> str | None:
        return blank_to_none(value)


def _check_proxy_types(options: dict[str, Any]) -> None:
    """Check the proxy options' types before pydantic, which would echo the values,
    and those may hold credentials."""
    proxy = options.get("proxy")
    if proxy is not None and not isinstance(proxy, str):
        raise TypeError(f"proxy must be a URL string, got {type(proxy).__name__}")
    proxies = options.get("proxies")
    if proxies is None:
        return
    if isinstance(proxies, (str, bytes)) or not isinstance(proxies, Iterable):
        raise TypeError(f"proxies must be a list of URL strings, got {type(proxies).__name__}")
    proxies = options["proxies"] = list(proxies)
    for item in proxies:
        if not isinstance(item, str):
            raise TypeError(f"proxies must hold URL strings, got {type(item).__name__}")
    if proxy is not None:
        raise ValueError("proxy and proxies can't be combined; pass one of them")


def _prepare(
    urls: str | Iterable[str], options: dict[str, Any]
) -> tuple[list[tuple[str, str]], ScrapeOptions, RunConfig]:
    backoff = options.pop("_backoff", True)
    _check_proxy_types(options)
    try:
        opts = ScrapeOptions(**options)
    except ValidationError as exc:
        raise ValueError(str(exc)) from None
    proxies = () if opts.proxies is None else parse_proxy_lines(opts.proxies, "proxies")
    if opts.impersonate is not None and opts.user_agent is not None:
        raise ValueError(
            "impersonate sets the user agent from the browser profile; drop user_agent, "
            "or drop impersonate to send user_agent without impersonation"
        )
    if opts.fetcher_factory is None:  # a custom transport ignores the transport settings
        if not proxies:  # a list replaces the environment's proxies
            check_proxy_support(opts.proxy)
        if opts.verify_tls:
            ca_locations()  # a bad CA variable fails here, not once the run is under way
        if opts.impersonate is not None:
            validate_impersonate(opts.impersonate)
    if opts.images and opts.images_dir is None:
        raise ValueError(
            "images=True needs images_dir, e.g. scrape(url, images=True, images_dir='images')"
        )
    if opts.images_dir is not None:
        opts.images_dir = opts.images_dir.expanduser().resolve()
    return _prepare_urls(urls), opts, _config(opts, backoff, proxies)


def _prepare_urls(urls: str | Iterable[str]) -> list[tuple[str, str]]:
    """Validate URLs; return unique (input URL, store URL) pairs in order."""
    if isinstance(urls, str):
        text = urls.strip()
        if "," in text or any(c.isspace() for c in text):
            raise ValueError(
                f"{urls!r} looks like several URLs; pass a list, e.g. ['a.com', 'b.com']"
            )
        urls = [text]
    inputs = []
    for u in urls:
        if not isinstance(u, str):
            raise TypeError(f"URLs must be strings, got {type(u).__name__}")
        if u.strip():
            inputs.append(u.strip())
    if not inputs:
        raise ValueError("no URLs given")
    invalid = [u for u in inputs if not is_valid_url(u)]
    if invalid:
        raise ValueError(f"invalid URL(s): {', '.join(invalid)}")
    stores: list[tuple[str, str]] = []
    seen: set[str] = set()
    for u in inputs:
        store = origin(normalize_url(u).geturl())
        if store not in seen:
            seen.add(store)
            stores.append((u, store))
    return stores


def _config(opts: ScrapeOptions, backoff: bool, proxies: tuple[ProxyLine, ...] = ()) -> RunConfig:
    return RunConfig(
        platform=opts.platform,
        products=opts.products,
        collections=opts.collections,
        images=opts.images,
        images_dir=opts.images_dir,
        max_items_per_store=opts.max_items_per_store,
        bail=opts.bail or None,
        concurrent_requests=opts.concurrent_requests,
        request_timeout=opts.request_timeout,
        retries=opts.retries,
        user_agent=opts.user_agent,
        respect_robots_txt=opts.respect_robots_txt,
        verify_tls=opts.verify_tls,
        proxy=opts.proxy,
        proxies=proxies,
        impersonate=opts.impersonate,
        rotate=opts.rotate,
        max_concurrent_stores=opts.max_concurrent_stores,
        throttle=ThrottleSettings(
            enabled=opts.throttle,
            start_delay=opts.throttle_start_delay,
            max_delay=opts.throttle_max_delay,
            min_delay=opts.throttle_min_delay,
            image_delay=opts.throttle_image_delay,
            jitter=opts.throttle_jitter,
            target_concurrency=opts.throttle_target_concurrency,
        ),
        backoff=backoff,
        fetcher_factory=opts.fetcher_factory,
    )


class _BaseRun:
    def __init__(self, stores: list[tuple[str, str]], opts: ScrapeOptions, config: RunConfig):
        self._stores = stores
        self._opts = opts
        self._config = config
        self._runner: Runner | None = None
        self._result: RunResult | None = None
        self._iterated = False
        self._started = time.monotonic()
        self._shutdown_requested = False

    @property
    def stores(self) -> list[StoreResult]:
        """A snapshot of every store's result so far (safe to read mid-run)."""
        if self._result is not None:
            return list(self._result.stores)
        if self._runner is None:
            return []
        return self._runner.results()

    @property
    def done(self) -> bool:
        return self._result is not None

    @property
    def result(self) -> RunResult:
        """The run's RunResult; available once iteration ended (or after a break)."""
        if self._result is None:
            raise RuntimeError("iterate to completion or call collect()")
        return self._result

    def request_shutdown(self) -> None:
        """Stop gracefully: no new requests; in-flight ones finish and their items still
        arrive; iteration then ends normally with stores marked "shutdown"."""
        self._shutdown_requested = True
        if self._runner is not None:
            self._runner.request_shutdown()

    def _start_runner(self) -> Runner:
        runner = Runner(self._stores, self._config)
        runner.start()
        if self._shutdown_requested:
            runner.request_shutdown()
        self._runner = runner
        return runner

    def _finish(self, items: list[dict[str, Any]] | None = None) -> RunResult:
        if self._result is None:
            stores = self._runner.results() if self._runner else []
            self._result = RunResult(
                stores=stores,
                finish_reason=run_finish_reason(stores),
                duration=time.monotonic() - self._started,
            )
        if items is not None:
            self._result = dataclasses.replace(self._result, items=items)
        return self._result

    def _check_failure(self) -> None:
        if self._opts.on_failure == "ignore":
            return
        try:
            self.result.raise_for_status(self._opts.strict)
        except ScrapeFailed as exc:
            if self._opts.on_failure == "raise":
                raise
            warnings.warn(str(exc), ScrapeWarning, stacklevel=_caller_stacklevel())

    def _claim(self) -> None:
        if self._iterated:
            raise RuntimeError("a run can only be iterated once; call scrape() again")
        self._iterated = True


_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))


def _caller_stacklevel() -> int:
    """``stacklevel`` for a warning raised by our caller, pointing at user code.

    Skips frames in this package and in asyncio, so the warning names the line that
    iterated the run, whichever API (sync, async, collect, write_items) it used.
    """
    frame = sys._getframe(1)  # the function that calls warnings.warn (stacklevel 1)
    level = 1
    while frame is not None:
        filename = os.path.abspath(frame.f_code.co_filename)
        if not (filename.startswith(_PACKAGE_DIR) or f"{os.sep}asyncio{os.sep}" in filename):
            return level
        frame = frame.f_back
        level += 1
    return level


class _PausedClockLoop(
    asyncio.ProactorEventLoop if sys.platform == "win32" else asyncio.SelectorEventLoop  # type: ignore[misc]
):
    """An event loop whose clock stops while the loop isn't running.

    The sync API pauses the loop between items while the caller works; without this,
    timers (request timeouts, bail, throttle) would be overdue when it resumes.
    """

    def __init__(self) -> None:
        super().__init__()
        self._paused_total = 0.0
        self._paused_since: float | None = None

    def time(self) -> float:
        return super().time() - self._paused_total

    def run_until_complete(self, future: Any) -> Any:
        if self._paused_since is not None:
            self._paused_total += time.monotonic() - self._paused_since
            self._paused_since = None
        try:
            return super().run_until_complete(future)
        finally:
            self._paused_since = time.monotonic()


def _ensure_no_running_loop() -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError(RUNNING_LOOP_ERROR)


class ScrapeRun(_BaseRun):
    """A scrape in progress (sync). Iterate it, or call ``collect()`` or ``first()``.

    Leaving iteration early (``break``, an exception, or ``close()``) stops the run
    and marks unfinished stores "closed"; ``with`` does the same on exit.
    """

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        # Weak, so a bare `for ...: break` drops the last reference and the
        # generator's cleanup runs right away
        self._gen: weakref.ref[Generator[dict[str, Any]]] | None = None

    def __iter__(self) -> Iterator[dict[str, Any]]:
        self._claim()
        gen = self._iterate()
        self._gen = weakref.ref(gen)
        return gen

    def _iterate(self) -> Generator[dict[str, Any]]:
        _ensure_no_running_loop()

        async def start() -> Runner:
            return self._start_runner()

        with asyncio.Runner(loop_factory=_PausedClockLoop) as loop_runner:
            runner = loop_runner.run(start())
            try:
                while True:
                    try:
                        item = loop_runner.run(runner.next())
                    except StopAsyncIteration:
                        break
                    yield item
            finally:
                loop_runner.run(runner.close())
                self._finish()
        self._check_failure()

    def close(self) -> None:
        """Stop the run now if it is still going; unfinished stores end as "closed"."""
        gen = self._gen() if self._gen is not None else None
        if gen is not None:
            gen.close()

    def __enter__(self) -> ScrapeRun:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def collect(self) -> RunResult:
        """Run to completion and return a RunResult including all items.

        Items are held in memory; for large catalogs iterate instead, or pass the run
        to ``write_items()``.
        """
        items = list(self)
        return self._finish(items)

    def first(self) -> dict[str, Any]:
        """Return the first item and stop the run.

        Raises ScrapeFailed (with per-store diagnostics) if no store yields an item.
        Note that a product URL is reduced to its store, so this is the store's first
        item, not that product.
        """
        it = iter(self)
        try:
            return next(it)
        except StopIteration:
            raise ScrapeFailed(self.result, self.result.stores) from None
        finally:
            self.close()


class AsyncScrapeRun(_BaseRun):
    """A scrape in progress (async). ``async for``, ``async with``, or ``await`` it.

    Leaving ``async for`` early stops the run once the iterator is cleaned up;
    ``async with`` (or ``aclose()``) stops it right away, and an iterator still open
    then ends.
    """

    def __aiter__(self) -> AsyncIterator[dict[str, Any]]:
        self._claim()
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[dict[str, Any]]:
        # An async generator, so a bare `break` gets cleaned up by the event loop's
        # async-generator finalizer, like the sync run's generator
        runner = self._runner or self._start_runner()
        try:
            while True:
                try:
                    item = await runner.next()
                except StopAsyncIteration:
                    break
                yield item
        finally:
            await self.aclose()
        self._check_failure()

    async def aclose(self) -> None:
        """Stop the run now if it is still going; unfinished stores end as "closed"."""
        if self._runner is not None:
            try:
                await self._runner.close()
            finally:
                self._finish()

    async def __aenter__(self) -> AsyncScrapeRun:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def collect(self) -> RunResult:
        """Run to completion and return a RunResult including all items."""
        items = [item async for item in self]
        return self._finish(items)

    def __await__(self):  # type: ignore[no-untyped-def]
        return self.collect().__await__()

    async def first(self) -> dict[str, Any]:
        """Return the first item and stop the run; raise ScrapeFailed if there is none."""
        # Claimed outside the try: a run another consumer is iterating isn't closed
        items = aiter(self)
        try:
            async for item in items:
                return item
        finally:
            await self.aclose()
        raise ScrapeFailed(self.result, self.result.stores)


def _doc_default(value: object) -> str:
    """A ScrapeOptions default as the docstring shows it."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return f'"{value}"' if isinstance(value, str) else str(value)


# Filled from ScrapeOptions with format_map, so {name} is that option's default
_SCRAPE_DOC = """
    Args:
        urls: A store URL or an iterable of them. Only the host matters; paths are
            ignored. With "auto", the default platform, a list can mix platforms.
        platform: "auto", "shopify", "woocommerce", "magento", "bigcommerce",
            "generic", "squarespace", "prestashop" or "wix" (default {platform}). "auto"
            detects each store's platform before scraping it: a ``/products.json``
            that answers a products list means Shopify (that response is reused as the
            first page); otherwise the homepage is read for Shopify, WooCommerce,
            Magento, BigCommerce, Squarespace, PrestaShop and Wix markers (BigCommerce
            reuses it for its token, PrestaShop for its currency), and only when the
            markers are missing or conflict, or the homepage refuses, fails or is slow,
            are the WooCommerce Store API and Magento's GraphQL ``storeConfig`` probed.
            Wix's visitor-token endpoint (``/_api/v1/access-tokens``) is probed only
            when Wix's markers are among several platforms' or behind a homepage that
            refuses, fails or is slow, since an answering Wix homepage carries its
            markers. A store with no platform detected is read as "generic", and so
            is a detected BigCommerce store whose homepage exposes no Storefront API
            token (not one whose tokens have expired or are rejected).
            ``StoreResult.platform`` is the adapter that ran (``"auto"`` when detection failed) and
            ``StoreResult.detection`` is "detected", "not_detected" (read as
            generic), "failed" or None (platform given); ``detection_note`` says
            what detection saw when it reached no verdict or was cut short, or
            read the store as generic after a refused or unanswered request, or
            why a detected BigCommerce store was read as generic, and
            the store's ``hint`` carries it. A homepage that is blocked
            by robots.txt, refused (403), rate limited or times out gives the store
            its usual status, and so does a ``/products.json`` request that failed
            the same way; a ``/products.json`` refusal alone only moves detection
            on to the homepage. A store that challenges or refuses its
            homepage and whose endpoints confirm no platform needs an explicit
            platform. ``products`` is ignored, with a warning, on a store detected as
            another platform than Shopify, and so is ``collections`` unless the
            store is Shopify or Wix. An explicit
            platform skips detection. When a WooCommerce store's Store
            API is unavailable, its product pages are read instead: partial items
            in the Store API's shape with ``source="product_page"``. Magento
            stores are read through the
            storefront GraphQL API at ``/graphql``, in the default store view and
            its currency; there are no Magento collections. It pages the
            catalog-visible products (``filter: {{}}``), then asks for the
            search-visible count and pages that listing too when it is larger;
            ``stock_status`` is left out on a store without the inventory module.
            When the first page can't be used (a 404, a robots.txt rule against
            the query, or a GraphQL error), the product pages are read instead, as
            ``generic`` reads them (``source="product_page"``, and
            ``StoreResult.products_from`` says ``product pages``). BigCommerce stores are
            read through the Storefront GraphQL API at ``/graphql`` (or the
            ``mybigcommerce.com`` endpoint a headless storefront's page names), with
            the public API token the storefront's homepage carries, in the default
            currency; there are no BigCommerce collections. A homepage without a
            token is an error with "bigcommerce" given, while "auto" reads the store
            as ``generic`` does. Wix stores are read
            through the Wix Stores storefront catalog API, with the visitor token
            the site serves its own store pages, in the site's default language and
            currency (``source="catalog_api"``). That API is undocumented; when it
            fails, refuses (a 403 or a challenge, not a 429 or 430) or lists no
            products, the product pages ``/store-products-sitemap.xml`` lists are
            read for their schema.org data, without following links
            (``source="product_page"``), and
            ``StoreResult.products_from`` is "product pages". Generic stores (any
            other platform) are read from the product pages listed in their
            sitemaps: each page with schema.org Product JSON-LD (or microdata)
            becomes an item, at one request per page, once per product (its
            ``productGroupID``, SKU, GTIN or MPN, else its URL), so a product
            listed under several locale, variant or parent pages gives one item.
            Pages are read best URL shape first, a shape is dropped after 12 pages
            without a Product, and same-site links are followed from listed pages
            without a Product and, when the sitemaps give nothing, from the
            homepage (``nofollow`` and robots.txt obeyed). A sitemap on another
            host that robots.txt or the store's sitemap index names is read only
            when no sitemap on the store's own site serves. Once a store has an
            item, it stops after 100 pages without a new product; when listed
            pages that may be products are left then, the homepage's links and
            the links its product pages gave, of a URL shape that gave a product,
            are read first, once. It is a best-effort fallback for platforms
            without an adapter, so ``max_items_per_store`` and the throttle matter.
            Squarespace's robots.txt disallows ``?format=json``, so with
            ``respect_robots_txt`` (the default) "squarespace" reads the product
            pages its sitemap lists as "generic" does (``source="product_page"``);
            with ``respect_robots_txt=False`` it reads the collections'
            ``?format=json`` product records, with every variant and its stock
            (``source="format_json"``), then reads the listed product pages no
            record matched, as by default (all of them when no collection gives a
            product). The log says which source was read.
            "prestashop" pages each category's listing as JSON (``?page=N&from-xhr``,
            the request the theme's own paging sends), with the homepage's
            categories first, then the sitemap's in one language (the homepage's,
            else its categories', else the first listed); on custom routes, up to
            five other pages are requested as listings and the source of one that
            answers is paged. It emits each product once, the first time it is seen
            (``source="category_listing"``, ``currency`` from the homepage). A
            category that fails or answers without listing JSON after a product was
            emitted makes the store partial; one answering 404 or 410 doesn't, and
            categories found only on the homepage or by probing always do. When no
            listing gives a product (a theme or module that changes the listing,
            robots.txt disallowing it, listings that all fail, no category found),
            or the homepage is PrestaShop 1.6's, the listed product pages are read
            as "generic" does (``source="product_page"``) and ``products_from`` is
            "product pages".
        products: Scrape products (default {products}). Shopify only; WooCommerce,
            Magento, BigCommerce, generic, Squarespace, PrestaShop and Wix always
            scrape products.
        collections: Also scrape collections (default {collections}): Shopify
            collections, as items of their own, or on a Wix store each product's
            category names (``categories``). Other platforms ignore it.
        images: Download product images into ``images_dir/full/`` (default {images}).
            Requires ``images_dir``. Each item gains ``scraped_images`` records
            whose ``path`` is relative to ``images_dir``.
        images_dir: Directory for downloaded images, created if needed (default
            {images_dir}). Required with ``images=True``.
        max_items_per_store: Stop each store after N items (default
            {max_items_per_store}: no limit). This is per store; use ``itertools.islice``
            for a total cap.
        bail: Give up on a store that yields no item within this many seconds
            (default {bail}; None or 0 disables). Waits a server asks for with
            Retry-After don't count, for each request, so a rate-limited store can
            take minutes or hours to fail. Under "auto", detection has its own
            bail-length limit (not counting the waits robots.txt Crawl-delay or
            Request-rate puts between its requests), in which the homepage is
            requested alongside a ``/products.json`` that hasn't answered after a
            third of the remaining time, and gets half the time left (rate
            limited there, it is retried only once ``/products.json`` settles
            nothing); then
            scraping gets the full bail, so a slow store can take up to twice as
            long to give up.
            A Retry-After longer than 60s isn't waited out or retried: it pauses
            that host for the whole Retry-After (not excused from bail) and the
            request ends as if its retries ran out.
        concurrent_requests: Max concurrent requests per host across the run
            (default {concurrent_requests}).
        request_timeout: Seconds allowed for one request, not the whole run
            (default {request_timeout}).
        retries: Retries for 403/429/430/5xx responses and network errors (default
            {retries}). A 403 or 429 may also switch the store's identity (see
            ``rotate``); a 430, Shopify's rate-limit or security rejection, doesn't
            unless it is a challenge page. A 429, 430 or 503 pauses and slows every
            request to that host. A slowed host takes about three minutes of normal
            answers to return to the pace it was refused at, and about three more
            for each further halving of its delay, so several limits in a row take
            longer to undo.
            A Retry-After up to 60s is waited out before the retry; a longer
            one isn't retried early: the host is paused for it, the request ends as
            if its retries ran out
            (a store with no successful response is ``rate_limited`` after a 429
            or 430, ``unavailable`` after a 503), and the pause is logged as a
            WARNING on the ``shopify_spy`` logger (which prints nothing until the
            caller configures logging).
        user_agent: Fixed User-Agent, never swapped. It turns impersonation off:
            plain requests through curl_cffi with no browser profile, exactly this
            user agent and HTTP/1.1. Can't be combined with an ``impersonate``
            profile. A blank one counts as unset.
        respect_robots_txt: Obey robots.txt (default {respect_robots_txt}), including
            its Crawl-delay (or Request-rate, as one request per that many seconds)
            as a minimum gap between requests to that host, capped at
            ``throttle_max_delay`` and applied even with ``throttle=False``.
            Rules are matched against the "shopify-spy" token's group (else ``*``)
            whatever user agent is sent; with a ``user_agent``, that agent's group
            applies too, and the more restrictive wins (disallowed by either, the
            longer Crawl-delay). A robots.txt that can't be fetched (no answer, or
            a final 5xx, 429 or 430 whose body holds no rules) applies no rules; it
            is logged as a WARNING and listed in ``StoreResult.robots_unreachable``.
            False ignores the disallow rules and the Crawl-delay and Request-rate
            alike; Retry-After still applies, the throttle does unless
            ``throttle=False``, and the generic adapter still reads robots.txt's
            Sitemap: lines.
        verify_tls: Verify TLS certificates (default {verify_tls}), against certifi's
            bundle, or instead the CA file in SSL_CERT_FILE, else REQUESTS_CA_BUNDLE,
            else CURL_CA_BUNDLE, and the directory in SSL_CERT_DIR, read at run time;
            a CA file that can't be read, or a directory with no hashed certificate,
            raises ValueError.
        proxy: A fixed proxy URL for every request: http://, https:// or socks5://.
            It overrides HTTPS_PROXY, HTTP_PROXY and ALL_PROXY, which are otherwise
            honored (with NO_PROXY); an explicit proxy ignores NO_PROXY. Credentials
            in it are masked in logs and errors. It gives a fixed egress, not a way
            around a store's rate limits. Ignored with a custom ``fetcher_factory``.
            Through a proxy, only literal IPs and localhost names are checked
            against the refusal of non-public addresses.
        proxies: A list of proxies to spread the stores over (default None: off),
            one per item in any of these forms: "scheme://user:pass@host:port"
            (http, https, socks5, socks5h), "user:pass@host:port", "host:port" or
            "host:port:user:pass" (the last three get http://). Blank items and
            items starting with "#" are skipped, and one trailing ";" is dropped,
            so ``Path(f).read_text().splitlines()`` reads a provider's export. Each
            store keeps one proxy for its run, assigned round-robin by its place
            in ``urls``. A ``{{session}}`` in an item's username or password is
            replaced with a random id per store, so one gateway gives each store
            its own address. A 403, 429 or challenge page moves the store to the
            next proxy, or to a fresh ``{{session}}`` id; a 403 or challenge page
            also moves it to the next profile (see ``rotate``). A proxy that
            refuses its credentials (407) or can't be reached is benched for the
            rest of the run, as is one whose requests time out (or a store bails
            on) for two stores, and its stores move on; once every proxy is
            benched, stores end ``no_response`` with the proxy hint. ``StoreResult.proxy`` is the
            last proxy's ``scheme://host:port``, ``proxy_line`` its 1-based
            place in the list (the number errors and logs give) and
            ``proxy_changes`` the store's switches. Credentials and session ids
            are never logged or put in errors. It replaces HTTPS_PROXY,
            HTTP_PROXY, ALL_PROXY and NO_PROXY, and can't be combined with
            ``proxy``. It gives stores other addresses, never a faster pace:
            throttling, Crawl-delay, Request-rate, robots.txt and concurrency
            stay per store host. A custom ``fetcher_factory`` gets each choice
            in ``Request.proxy``.
        impersonate: The browser profile a store's requests start with. By default
            (None), requests go through curl_cffi with a current browser's TLS and
            HTTP/2 settings and headers, starting as "{default_profile}"; a switch
            (see ``rotate``) moves the store to the next of {profiles}.
            A string picks the first profile: any target the installed curl_cffi
            accepts, such as "safari" or a pinned "chrome150" (one outside that
            list comes first, then the list). The profile sets the user agent; a
            ``user_agent`` sends plain curl_cffi requests instead, with
            impersonation off. Politeness
            (robots.txt, Crawl-delay, throttling, Retry-After) is the same either
            way. Not checked with a custom ``fetcher_factory``.
        rotate: After a 403 or 429, retry as the next browser profile (default
            {rotate}; a ``user_agent`` is never switched). It tests whether the
            refusal is about identity:
            the retry still waits its backoff and counts against ``retries``; once a
            switched-to identity is refused too, the store stops switching; a host's
            refusals are remembered for the run, so no store switches to an identity
            it refused. 401s and ``*.myshopify.com`` refusals never switch, and
            without ``proxies`` neither do challenge pages (Cloudflare's
            ``cf-mitigated: challenge``, or PerimeterX's block page), which aren't
            retried. Each switch is
            logged at INFO and counted in ``StoreResult.identity_changes``. With
            ``proxies``, a refusal moves the store to the next proxy (or
            ``{{session}}`` id), counted in ``StoreResult.proxy_changes``. A 429
            changes only the proxy, since rate limits are counted per address; a
            403 or a challenge page on a page or API request, which can also be
            about the profile, moves the store to the next profile in the same
            step (not with a ``user_agent`` or no profile left), and a challenge
            is then retried. That switch is tested on the proxy, not the profile:
            once the switched-to proxy is refused too, later refusals switch only
            the profile, as without a list. False keeps one identity, proxy and
            session per store (a benched proxy is still left).
        max_concurrent_stores: Stores scraped at once (default {max_concurrent_stores};
            None = no limit).
        throttle, throttle_start_delay, throttle_max_delay, throttle_min_delay,
        throttle_image_delay, throttle_target_concurrency: AutoThrottle settings.
            Defaults: {throttle}; {throttle_start_delay}s start,
            {throttle_min_delay}s min, {throttle_image_delay}s image and
            {throttle_max_delay}s max delay; target concurrency
            {throttle_target_concurrency}. ``throttle_min_delay`` is the shortest gap
            between page and API requests to one host, ``throttle_image_delay`` the
            shortest between image downloads from one host. Neither applies with
            ``throttle=False``, while robots.txt Crawl-delay (unless
            ``respect_robots_txt=False``) and Retry-After pauses still do.
        throttle_jitter: Random spread of the gaps between requests to one host,
            0 (exact) to 1 (default {throttle_jitter}): a gap at the minimum is 1 to
            1 + jitter times it, a longer adaptive delay 1 - jitter to 1 + jitter
            times that delay, never below the minimum.
        on_failure: What to do when stores fail, checked once iteration ends:
            "raise" (default) raises ScrapeFailed if every store failed; "warn"
            issues a ScrapeWarning; "ignore" leaves it to ``run.result``.
        strict: Count any failed (or partial) store, not only all of them
            (default {strict}).
        fetcher_factory: Provisional. A callable returning a custom transport.
            Hostnames aren't resolved for the refusal of non-public addresses.

    Failures: a store fails when it is blocked (403, robots.txt), rate limited
    (429 or 430), not found, unavailable (5xx), times out, can't be reached, or
    errors (status ``error``: an unexpected error, a Shopify store whose sitemap lists
    products but none could be read, a Magento store whose ``/graphql`` answered
    without products and whose product pages gave none, with the GraphQL message
    and the product pages' outcome in ``StoreResult.errors``, a
    BigCommerce store without a token on its homepage (with "auto", only when its
    tokens have all expired, since one without any is read as generic), or whose
    ``/graphql`` answered without products, a generic store whose sitemaps weren't found, a
    generic or Squarespace store whose pages have no Product data (with robots.txt
    ignored, a Squarespace store whose collections gave no product either), a
    Squarespace store whose sitemap lists no product page, a PrestaShop store
    whose category listings gave no product and whose product pages gave none or
    weren't listed, with the listings' outcomes first in the message, or that has
    no sitemap and no category or product link on its homepage, or a Wix site
    without the Wix Stores app, or whose catalog API and product pages both gave
    no product, with both reasons);
    ``run.result.failed`` lists them with a status and, sometimes, a ``hint`` (e.g. a likely wrong
    ``platform``; with "auto" no such hint is given, since detection chose). A
    store stopped by ``bail`` can also end ``error`` with a reason when its adapter
    recorded one (generic pages, Squarespace collection pages, or PrestaShop
    sitemaps, category listings or product pages, read without a product). An empty
    store is not a failure. When part of a store's catalog couldn't be read,
    ``StoreResult.stop_note`` says why (not for a Shopify or PrestaShop store or a
    Squarespace collection page, so a partial store can have none), and the ``hint``
    carries it when no other hint applies, or after the reason an "auto" store was
    read as generic: a pager or listing that stopped after its first page
    (``stopped at <url> page 2: ...``), WooCommerce variations left
    without their prices, SKU and stock, BigCommerce products that kept only part of
    their variants, Magento products that failed to resolve, GraphQL errors that
    left product fields missing, listed product pages that gave no item, a generic
    store's listed pages that failed (``8 listed pages failed: 3 answered 502,
    4 answered 521, 1 answered 522; 5 answered 404``), or a generic store that
    stopped after 100 pages without a new product while listed pages were unread
    or whose products all came from following the homepage's links. Gone (404 or
    410), redirected or robots.txt-disallowed product pages,
    GraphQL field errors and a generic store whose unread listed pages are all
    unlikely products (``N listed pages left unread as unlikely products:
    /blog/{{slug}}``: blog-like pages, or of a URL shape whose pages read had no
    Product) leave the store complete with the note; the others make it
    partial. A BigCommerce page that answers 2xx with a body that isn't JSON is sent
    once more before the store stops (not with ``retries=0``), and a WooCommerce
    variation listing that ran out of its share of ``bail`` before the first item is
    asked for again once an item is out. A store's ``hint`` and ``products_from``
    also name the ``myshopify.com`` domain a headless store's products came from, or
    say that a PrestaShop store's came from its product pages (``products_from`` is
    then "product pages", as it is for a Wix or Magento store read from its product
    pages, and for a headless Shopify store whose product .json URLs answered 404 or 410;
    a store read from its product pages with a ``stop_note`` gets that as its
    ``hint`` instead), and
    a challenged store's ``hint`` and ``challenge`` the kind of bot-check page it
    answered with (a Cloudflare challenge, or ``"perimeterx"`` for PerimeterX's
    block page, under any status). A store read from its product pages stops at
    the first bot-check page, or after 10 pages in a row answer the same non-2xx
    status (not 404 or 410) with the same body, and its ``stop_note`` says so.
    Invalid URLs and options raise ValueError at call time. Requests to non-public
    addresses (loopback, private networks, cloud metadata) are refused with a
    warning unless the store's own URL is on one.

    Items are each platform's native shape plus ``store``, ``platform``
    ("shopify", "woocommerce", "magento", "bigcommerce", "generic", "squarespace",
    "prestashop" or "wix"; with "auto", the detected adapter's, never "auto")
    and ``image_urls`` (Magento, BigCommerce, generic, Squarespace, PrestaShop and
    Wix items also get ``html_url``; a generic item is the page's schema.org Product
    or ProductGroup node, with ``@type``, ``name``, ``offers`` and so on, and so is
    a Squarespace, PrestaShop, Wix or Magento item with ``source="product_page"``; one with
    ``source="format_json"`` is the Squarespace product record, one with
    ``source="category_listing"`` the PrestaShop listing entry without its cart
    URLs, and one with ``source="catalog_api"`` the Wix catalog product, with its
    ``options`` and ``productItems``; see ``ShopifyProductItem``,
    ``WooCommerceProductItem``, ``MagentoProductItem``, ``BigCommerceProductItem``,
    ``GenericProductItem``, ``SquarespaceProductItem``, ``PrestaShopProductItem``,
    ``WixProductItem``); ``write_items(..., schema="unified")`` flattens them into
    one row per variant with the same columns on every platform.

    Nothing is written to disk unless ``images=True``, and no config file is read.
""".format_map(
    {name: _doc_default(field.default) for name, field in ScrapeOptions.model_fields.items()}
    | {
        "default_profile": DEFAULT_IMPERSONATE,
        "profiles": ", ".join(f'"{p}"' for p in IMPERSONATE_PROFILES),
    }
)


def scrape(urls: str | Iterable[str], **options: Any) -> ScrapeRun:
    """Scrape stores; iterate the returned run to get items (dicts) as they arrive.

    Example::

        import shopify_spy as spy
        for item in spy.scrape("example.com", max_items_per_store=100):
            print(item["product"]["title"])

    Iterating it inside a running event loop (Jupyter, async code) raises
    RuntimeError; use ``scrape_async`` there.
    """
    return ScrapeRun(*_prepare(urls, options))


def scrape_async(urls: str | Iterable[str], **options: Any) -> AsyncScrapeRun:
    """Async version of ``scrape()``: ``async for item in scrape_async(...)``.

    ``await scrape_async(...)`` returns a RunResult with all items. Takes the same
    options as ``scrape()``.
    """
    return AsyncScrapeRun(*_prepare(urls, options))


# Python 3.13+ dedents docstrings at compile time and 3.11-3.12 don't, so clean both
# pieces before joining them, or "Args" lands a level deeper than the summary
_ARGS_DOC = (
    f"{inspect.cleandoc(_SCRAPE_DOC)}\n\n"
    "Docs:\n"
    f"    {DOCS_URL}/library.md (the full guide)\n"
    f"    {DOCS_URL}/output.md (item shapes and the unified schema)"
)
scrape.__doc__ = f"{inspect.cleandoc(scrape.__doc__ or '')}\n\n{_ARGS_DOC}"
scrape_async.__doc__ = f"{inspect.cleandoc(scrape_async.__doc__ or '')}\n\n{_ARGS_DOC}"
