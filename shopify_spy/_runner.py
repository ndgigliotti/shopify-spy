"""Run orchestration: one task per store, merged into a single item queue.

A long-lived driver task owns every store task and puts items on a bounded queue;
both public APIs read from that queue. No TaskGroup or timeout is ever held across a
``yield`` (see .context/httpx-library-rewrite.md §4.4).
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import logging
import time
import traceback
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shopify_spy import _address
from shopify_spy import _bigcommerce as bigcommerce
from shopify_spy import _detect as detect
from shopify_spy import _generic as generic
from shopify_spy import _magento as magento
from shopify_spy import _prestashop as prestashop
from shopify_spy import _shopify as shopify
from shopify_spy import _squarespace as squarespace
from shopify_spy import _wix as wix
from shopify_spy import _woocommerce as woocommerce
from shopify_spy._fetch import (
    DEFAULT_IMPERSONATE,
    CurlCffiFetcher,
    FetcherFactory,
    impersonate_rotation,
    redact_url,
    uses_proxy,
)
from shopify_spy._images import RESULT_FIELD as IMAGES_FIELD
from shopify_spy._images import ImageDownloader
from shopify_spy._policy import IdentityPool, ThrottleSettings, now, retry_policy_for
from shopify_spy._proxies import ProxyLine, ProxyPool, StoreProxy
from shopify_spy._results import _PLATFORM_NAMES, StoreResult, diagnose
from shopify_spy._session import (
    Emit,
    HostRegistry,
    ShutdownRequested,
    StopStore,
    StoreContext,
    StoreSession,
    StoreStats,
)

logger = logging.getLogger("shopify_spy")

QUEUE_SIZE = 100
IMAGE_ITEMS_PER_STORE = 8  # items waiting on image downloads at once, per store
SHUTDOWN_GRACE = 10.0  # seconds in-flight requests get after a graceful shutdown

ADAPTERS: dict[str, Callable[[StoreContext, Emit], Awaitable[bool]]] = {
    "shopify": shopify.run,
    "woocommerce": woocommerce.run,
    "magento": magento.run,
    "bigcommerce": bigcommerce.run,
    "generic": generic.run,
    "squarespace": squarespace.run,
    "prestashop": prestashop.run,
    "wix": wix.run,
}


# The adapters that take a detection response (StoreContext.take_prefetched)
_REUSES_PREFETCHED = frozenset({"shopify", "bigcommerce", "generic", "prestashop", "magento"})


async def _auto(ctx: StoreContext, emit: Emit) -> bool:
    """Detect the store's platform, then run its adapter (as its own adapter task, so
    under --bail, shutdown and the store's error handling)."""
    # Kept if detect() is cancelled or raises: None would mean the platform was given
    ctx.detection = "failed"
    started = now()
    try:
        platform = await detect.detect(ctx)
        ctx.detection_seconds = now() - started
        if platform is None:
            return False  # diagnose() reports the detection requests' counts
        ctx.platform = platform
        # Detection had its own bail-length limit; the adapter gets the full bail, as in
        # a run pinned to its platform
        ctx.session.restart_bail_clock()
        # Wix reads collections=True as category names
        ignored = ctx.collections and platform not in ("shopify", "wix")
        if ignored or (platform != "shopify" and not ctx.products):
            logger.warning(
                "%s was detected as %s, where %s no effect; scraping its products",
                ctx.url,
                _PLATFORM_NAMES[platform],
                "products=False and collections=True have" if ignored else "products=False has",
            )
        if platform == "bigcommerce" and _lacks_token(ctx):
            # Decided before the BigCommerce adapter runs: it would join the homepage's
            # counts to the store's, which could change the status generic ends with
            logger.info(
                "%s: %s; reading its product pages as generic", ctx.url, bigcommerce.NO_TOKEN_NOTE
            )
            platform = ctx.platform = "generic"
            ctx.detection_note = bigcommerce.NO_TOKEN_NOTE
        if platform not in _REUSES_PREFETCHED:
            ctx.drop_prefetched()
        return await ADAPTERS[platform](ctx, emit)
    finally:
        # Runner.states keeps every finished store's context for the whole run
        ctx.drop_prefetched()


def _lacks_token(ctx: StoreContext) -> bool:
    """Whether detection fetched a BigCommerce homepage that exposes no API token."""
    homepage = ctx.peek_prefetched(f"{ctx.url}/")
    return homepage is not None and bigcommerce.exposes_no_token(homepage)


ADAPTERS["auto"] = _auto


@dataclass
class RunConfig:
    """Validated run options (see api.ScrapeOptions for the public names)."""

    platform: str = "shopify"
    products: bool = True
    collections: bool = False
    images: bool = False
    images_dir: Path | None = None
    max_items_per_store: int | None = None
    bail: float | None = 30.0
    concurrent_requests: int = 16
    request_timeout: float = 180.0
    retries: int = 2
    user_agent: str | None = None
    respect_robots_txt: bool = True
    verify_tls: bool = True
    proxy: str | None = field(default=None, repr=False)
    # A proxy list, spread over the stores; replaces proxy and the environment
    proxies: tuple[ProxyLine, ...] = field(default=(), repr=False)
    # The first browser profile (None = DEFAULT_IMPERSONATE); a user_agent means
    # impersonation off
    impersonate: str | None = None
    rotate: bool = True  # swap the identity after a 403 or 429
    max_concurrent_stores: int | None = 16
    throttle: ThrottleSettings = field(default_factory=ThrottleSettings)
    backoff: bool = True
    fetcher_factory: FetcherFactory | None = None


@dataclass
class StoreState:
    """One store's progress; ``ctx`` (once the store starts) holds its live state."""

    input_url: str
    url: str
    ctx: StoreContext | None = None
    finish_reason: str | None = None
    errored: bool = False
    covered: bool = True  # the adapter reached the whole catalog
    started: float | None = None
    ended: float | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def items(self) -> int:
        return self.ctx.items if self.ctx else 0

    def result(self, platform: str, via_proxy: bool = False) -> StoreResult:
        """``platform`` is the run's; the store's own (the adapter that ran) wins."""
        stats = self.ctx.session.stats if self.ctx else StoreStats()
        proxy = self.ctx.session.proxy if self.ctx else None
        route = proxy.current.line if proxy else None
        if self.ctx is not None:
            detection = self.ctx.detection
            platform = self.ctx.platform or platform
        else:  # never started
            detection = "failed" if platform == "auto" else None
        reason = self.finish_reason or "closed"
        duration = 0.0
        if self.started is not None:
            duration = (self.ended or time.monotonic()) - self.started
        status = diagnose(
            items=self.items,
            errored=self.errored,
            truncated=not self.covered,
            finish_reason=reason,
            stats=stats,
        )
        return StoreResult(
            input_url=self.input_url,
            url=self.url,
            store=urllib.parse.urlsplit(self.url).netloc,
            platform=platform,
            detection=detection,
            detection_note=self.ctx.detection_note if self.ctx else None,
            detection_seconds=self.ctx.detection_seconds if self.ctx else None,
            items=self.items,
            status=status,
            # A store that failed, even one whose adapter said nothing was missed,
            # didn't produce its catalog
            complete=reason == "finished"
            and not self.errored
            and self.covered
            and not status.is_failure,
            finish_reason=reason,
            suggested_platform=self.ctx.suggested_platform if self.ctx else None,
            products_from=self.ctx.products_from if self.ctx else None,
            query_disallowed=self.ctx.query_disallowed if self.ctx else False,
            stop_note=self.ctx.stop_note if self.ctx else None,
            responses_by_status=dict(stats.by_status),
            robots_disallowed=stats.robots_disallowed,
            rate_limited_requests=stats.rate_limits,
            images_failed=stats.images_failed,
            identity_changes=stats.identity_changes,
            proxy=route.label if route else None,
            proxy_line=route.line if route else None,
            proxy_changes=proxy.changes if proxy else 0,
            errors=list(self.errors),
            duration=duration,
            via_proxy=via_proxy,
            robots_unreachable=sorted(stats.robots_unreachable),
            challenge=stats.challenge,
            challenged_homepage_only=stats.challenge is not None
            and not stats.challenged_beyond_homepage,
        )


DONE = object()


class _Failure:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc


class Runner:
    """Scrapes stores and feeds items into ``queue``; ``DONE`` marks the end."""

    def __init__(self, stores: list[tuple[str, str]], config: RunConfig) -> None:
        self.config = config
        self.states = [StoreState(input_url=i, url=u) for i, u in stores]
        self.queue: asyncio.Queue[Any] = asyncio.Queue(QUEUE_SIZE)
        self.shutdown = asyncio.Event()
        self._driver: asyncio.Task[None] | None = None
        self._rotation: tuple[str, ...] | None = None  # computed on first use

    def start(self) -> None:
        self._driver = asyncio.get_running_loop().create_task(self._drive())

    async def next(self) -> dict[str, Any]:
        """Return the next item; raise StopAsyncIteration at the end."""
        item = await self.queue.get()
        if item is DONE:
            self.queue.put_nowait(DONE)  # keep later calls ending too
            raise StopAsyncIteration
        if isinstance(item, _Failure):
            raise item.exc
        return item

    def request_shutdown(self) -> None:
        if not self.shutdown.is_set():
            logger.info("Shutdown requested; finishing in-flight requests")
            self.shutdown.set()

    async def close(self) -> None:
        """Cancel the run now; unfinished stores end as "closed".

        Items still queued are dropped, even when the run had finished: nothing is
        delivered after a close, and later reads just end. A queued runner bug is
        kept, so an open iterator still raises it.
        """
        if self._driver is None:
            return
        try:
            self._driver.cancel()  # a no-op once the driver is done
            await self._driver
        except asyncio.CancelledError:
            if asyncio.current_task() and asyncio.current_task().cancelling():
                raise
        finally:
            failure = None
            while not self.queue.empty():
                item = self.queue.get_nowait()
                if isinstance(item, _Failure):
                    failure = item
            if failure is not None:
                self.queue.put_nowait(failure)
            self.queue.put_nowait(DONE)

    def _stopped(self) -> str:
        """Finish reason for a store that didn't end on its own."""
        return "shutdown" if self.shutdown.is_set() else "closed"

    def _default_fetcher(self) -> CurlCffiFetcher:
        config = self.config
        if config.proxies:
            logger.info("Using %d proxies, one per store", len(config.proxies))
        elif config.proxy:
            logger.info("Using proxy %s", redact_url(config.proxy))
        version = importlib.metadata.version("curl_cffi")
        if config.user_agent is not None:
            logger.info("Sending plain requests as %s (curl_cffi %s)", config.user_agent, version)
            return CurlCffiFetcher(None, verify=config.verify_tls, proxy=config.proxy)
        first, *rest = self._profiles()
        if config.rotate:
            logger.info(
                "Impersonating %s, then %s after a refusal (curl_cffi %s)",
                first,
                ", ".join(rest),
                version,
            )
        else:
            logger.info("Impersonating %s (curl_cffi %s)", first, version)
        return CurlCffiFetcher(first, verify=config.verify_tls, proxy=config.proxy)

    def _profiles(self) -> tuple[str, ...]:
        if self._rotation is None:
            start = self.config.impersonate or DEFAULT_IMPERSONATE
            self._rotation = impersonate_rotation(start)
        return self._rotation

    def _identity(self) -> IdentityPool:
        """A store's identity: the fixed user agent, else its browser profiles."""
        if self.config.user_agent is not None:
            return IdentityPool(user_agent=self.config.user_agent)
        return IdentityPool(profiles=self._profiles(), rotation=self.config.rotate)

    async def _drive(self) -> None:
        watcher: asyncio.Task[None] | None = None
        try:
            factory = self.config.fetcher_factory or self._default_fetcher
            # A custom transport's resolution is unknown, and test transports use
            # made-up hosts that must not reach DNS
            config = self.config
            resolver = (
                None
                if config.fetcher_factory
                else _direct_resolver(config.proxy, bool(config.proxies))
            )
            pool = ProxyPool(config.proxies) if config.proxies else None
            async with factory() as fetcher:
                registry = HostRegistry(
                    concurrent_requests=self.config.concurrent_requests,
                    throttle=self.config.throttle,
                    respect_robots_txt=self.config.respect_robots_txt,
                    resolver=resolver,
                )
                registry.shutdown = self.shutdown
                limit = self.config.max_concurrent_stores
                run_slots = asyncio.Semaphore(limit) if limit else None
                async with asyncio.TaskGroup() as tg:
                    tasks = [
                        tg.create_task(
                            self._store(state, index, fetcher, registry, run_slots, pool)
                        )
                        for index, state in enumerate(self.states)
                    ]
                    watcher = asyncio.create_task(self._enforce_shutdown_grace(tasks))
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # a bug in the runner itself
            await self.queue.put(_Failure(_unwrap(exc)))
            return
        finally:
            if watcher is not None:
                watcher.cancel()
            for state in self.states:
                if state.finish_reason is None:
                    state.finish_reason = self._stopped()
        await self.queue.put(DONE)

    async def _enforce_shutdown_grace(self, tasks: list[asyncio.Task[None]]) -> None:
        """After a graceful shutdown request, cancel whatever is still running."""
        await self.shutdown.wait()
        await asyncio.sleep(SHUTDOWN_GRACE)
        logger.warning("Shutdown grace period over; cancelling remaining requests")
        for task in tasks:
            task.cancel()

    async def _store(
        self,
        state: StoreState,
        index: int,
        fetcher: Any,
        registry: HostRegistry,
        run_slots: asyncio.Semaphore | None,
        pool: ProxyPool | None,
    ) -> None:
        async with run_slots or contextlib.nullcontext():
            # Assigned as the store starts, so it skips lines benched before then
            proxy = pool.assign(index, rotation=self.config.rotate) if pool else None
            await self._scrape_store(state, fetcher, registry, proxy)

    async def _scrape_store(  # noqa: PLR0915 - existing store lifecycle (71 statements)
        self,
        state: StoreState,
        fetcher: Any,
        registry: HostRegistry,
        proxy: StoreProxy | None = None,
    ) -> None:
        config = self.config
        state.started = time.monotonic()
        session = StoreSession(
            fetcher=fetcher,
            registry=registry,
            retry=retry_policy_for(fetcher.capabilities, config.retries, config.backoff),
            identity=self._identity(),
            request_timeout=config.request_timeout,
            store_url=state.url,
            proxy=proxy,
        )
        ctx = state.ctx = StoreContext(
            session=session,
            url=state.url,
            products=config.products,
            collections=config.collections,
            images=config.images,
            item_limit=config.max_items_per_store,
            platform=None if config.platform == "auto" else config.platform,
        )
        downloader = (
            ImageDownloader(session, config.images_dir)
            if config.images and config.images_dir is not None
            else None
        )
        # Each emitted item is handed to its own delivery task (image downloads, then
        # the queue). A slot is taken *before* the item is counted, so cancelling an
        # adapter task (item limit, shutdown) can never orphan a counted item. Without
        # images one slot is enough: it still gives queue backpressure.
        delivery_slots = asyncio.Semaphore(IMAGE_ITEMS_PER_STORE if downloader else 1)
        deliveries: set[asyncio.Task[None]] = set()
        loop = asyncio.get_running_loop()
        first_item = asyncio.Event()
        limit = config.max_items_per_store

        async def deliver(item: dict[str, Any]) -> None:
            try:
                if downloader is not None:
                    try:
                        item = await downloader.process(item)
                    except Exception as exc:  # never lose the item over its images
                        logger.error("Image processing failed for %s: %r", state.url, exc)
                        state.errors.append(repr(exc))
                        item.setdefault(IMAGES_FIELD, [])
                await self.queue.put(item)
            finally:
                delivery_slots.release()

        async def emit(item: dict[str, Any]) -> None:
            await delivery_slots.acquire()
            if limit is not None and ctx.items >= limit:
                delivery_slots.release()
                raise StopStore("item_limit")
            # No awaits from here on: counting and handing off happen together
            ctx.items += 1
            if ctx.items == 1:
                first_item.set()
                session.bail_deadline = None
            task = loop.create_task(deliver(item))
            deliveries.add(task)
            task.add_done_callback(deliveries.discard)
            if limit is not None and ctx.items >= limit:
                raise StopStore("item_limit")

        adapter = ADAPTERS[config.platform]
        logger.info("Store %s started (%s)", state.url, config.platform)
        # The adapter runs as its own task so the bail watchdog below can cancel it
        # without racing an item that arrives at the deadline
        adapter_task = loop.create_task(adapter(ctx, emit))
        try:
            if config.bail is not None and not await self._first_item_in_time(
                adapter_task, first_item, session, config.bail
            ):
                logger.warning("No items scraped from %s in %ss, aborting", state.url, config.bail)
                state.finish_reason = "bail"
                _report_no_item_reason(state, ctx, config.bail)
            else:
                state.covered = await adapter_task
                state.finish_reason = "shutdown" if self.shutdown.is_set() else "finished"
        except* StopStore as group:
            state.finish_reason = group.exceptions[0].reason  # type: ignore[attr-defined]
        except* ShutdownRequested:
            state.finish_reason = "shutdown"
        except* Exception as group:
            state.errored = True
            state.finish_reason = "error"
            for exc in group.exceptions:
                logger.error("Store %s failed: %r", state.url, exc)
                state.errors.append("".join(traceback.format_exception(exc)))
        finally:
            if not adapter_task.done():
                adapter_task.cancel()
                await asyncio.gather(adapter_task, return_exceptions=True)
            if deliveries:
                if state.finish_reason is None:  # being cancelled: the run was closed
                    for t in deliveries:
                        t.cancel()
                await asyncio.gather(*deliveries, return_exceptions=True)
            state.ended = time.monotonic()
            if state.finish_reason is None:
                state.finish_reason = self._stopped()
            logger.info(
                "Store %s finished: %d items (%s)", state.url, ctx.items, state.finish_reason
            )

    @staticmethod
    async def _first_item_in_time(
        adapter_task: asyncio.Task[bool],
        first_item: asyncio.Event,
        session: StoreSession,
        bail: float,
    ) -> bool:
        """Wait until the store's first item (or its end); False if bail ran out first.

        The session moves its deadline past Retry-After waits, and platform detection
        restarts it for the adapter it chose, so the wait re-reads it.
        On a bail the adapter task is cancelled and awaited.
        """
        session.start_bail_clock(bail)
        waiter = asyncio.ensure_future(first_item.wait())
        try:
            while not (adapter_task.done() or first_item.is_set()):
                left = session.bail_time_left()
                if left == 0:
                    break
                await asyncio.wait(
                    {adapter_task, waiter}, timeout=left, return_when="FIRST_COMPLETED"
                )
        finally:
            waiter.cancel()
        if adapter_task.done() or first_item.is_set():
            return True
        # Before the cancel, while the stalled requests are still in flight; a
        # shutdown's grace period running into the bail says nothing about a proxy
        if not session.registry.shutdown.is_set():
            session.note_bail(bail)
        adapter_task.cancel()
        await asyncio.gather(adapter_task, return_exceptions=True)
        return False

    def results(self) -> list[StoreResult]:
        # A custom fetcher_factory ignores proxies, so there's nothing to blame
        config = self.config
        custom = config.fetcher_factory is not None
        return [
            s.result(
                config.platform,
                not custom and (bool(config.proxies) or uses_proxy(s.url, config.proxy)),
            )
            for s in self.states
        ]


def _report_no_item_reason(state: StoreState, ctx: StoreContext, bail: float) -> None:
    """Make a bailed store an error with the adapter's reason for having no item.

    Also when pages were rate limited, which the reason counts: the store then ends
    as it would have without --bail.
    """
    if ctx.no_item_reason is not None:
        state.errored = True
        state.errors.append(
            f"{ctx.no_item_reason}; stopped at --bail ({bail:g}s); raise --bail to check more pages"
        )


def _unwrap(exc: BaseException) -> BaseException:
    """Return the first leaf exception of a (possibly nested) exception group."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


def _direct_resolver(proxy: str | None, proxy_list: bool = False) -> _address.Resolver:
    """Resolve only URLs this machine connects to itself: a proxy resolves the rest."""

    async def resolver(url: str) -> list[_address.IPAddress]:
        if proxy_list or uses_proxy(url, proxy):
            return []
        return await _address.resolve(url)

    return resolver
