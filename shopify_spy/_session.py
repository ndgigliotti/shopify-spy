"""The request pipeline: destination check, robots.txt, deduplication, slots,
throttling, retries, redirects.

``HostRegistry`` holds per-host state shared by every store in a run (robots.txt
rules, resolved addresses, concurrency and throttle slots), keyed by origin
(scheme://host:port).
``StoreSession`` holds one store's state: identity, cookies, seen URLs, stats.
"""

from __future__ import annotations

import asyncio
import dataclasses
import enum
import logging
import urllib.parse
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from shopify_spy._address import (
    IPAddress,
    Resolver,
    is_local_name,
    is_private_host,
    literal_ip,
    non_public_reason,
)
from shopify_spy._fetch import (
    Fetcher,
    FetchError,
    FetchInvalidURL,
    FetchProxyAuthError,
    FetchProxyFailed,
    FetchProxyUnreachable,
    FetchTimeout,
    FetchTLSError,
    FetchTooLarge,
    FetchUndecodable,
    Identity,
    Request,
    Response,
)
from shopify_spy._policy import (
    RATE_LIMIT_STATUSES,
    ROBOTS_TOKEN,
    ROTATE_ON_STATUSES,
    TOO_MANY_REQUESTS_STATUSES,
    HostSlot,
    IdentityPool,
    IdentitySnapshot,
    RetryHold,
    RetryPolicy,
    RobotsRules,
    ThrottleSettings,
    challenge_kind,
    is_challenge,
    is_normal_answer,
    now,
    parse_retry_after,
)
from shopify_spy._proxies import (
    PROXY_FAILED,
    REFUSED_CREDENTIALS,
    TIMED_OUT,
    TLS_FAILED,
    UNREACHABLE,
    ProxyLine,
    ProxyRoute,
    ProxySnapshot,
    StoreProxy,
)
from shopify_spy._utils import canonicalize_url, hostname, origin

logger = logging.getLogger("shopify_spy")

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECTS = 20
# A chain may come back to a URL once (a bounce that sets a cookie), not twice (#151)
MAX_VISITS_PER_URL = 2
STORE_CONCURRENCY = 16  # per-store cap, like Scrapy's CONCURRENT_REQUESTS

T = TypeVar("T")


class ProxyStep(enum.Enum):
    """What a refusal does to a store's proxy (StoreSession._note_proxy)."""

    SWITCH = enum.auto()  # switch the proxy before the retry
    STALE = enum.auto()  # a route the store already left: retry on the current one


_Key = TypeVar("_Key")
_State = TypeVar("_State", IdentitySnapshot, ProxySnapshot)


class _Candidates(Generic[_Key, _State]):
    """Prefer probe decisions, then the earliest unrefused homepage snapshot.

    A products refusal excludes just that choice. A retry answering on the
    same refused trial must not displace an intact fallback. If every choice
    was refused, keep the live stop. A real switch starts a fresh trial.
    """

    def __init__(self) -> None:
        self.choices: OrderedDict[_Key, _State | None] = OrderedDict()

    def refused(self, key: _Key) -> None:
        self.choices[key] = None

    def answered(self, key: _Key, live: _State | None) -> None:
        # A retry can adopt the homepage choice before the homepage answers.
        # Before any switch, let the first homepage response start the checkpoint:
        # an intervening 407 can already have moved us off a benched line.
        if self.choices and live is not None:
            self.choices.setdefault(key, live)
        state = self.choices.get(key)
        if state is not None:
            if state.on_trial == state.current:
                self.choices[key] = dataclasses.replace(state, on_trial=None)
            self.choices.move_to_end(key, last=False)

    def switched(self, key: _Key, state: _State) -> None:
        self.choices[key] = state
        self.choices.move_to_end(key, last=False)


class DetectionCheckpoint:
    """Keep rollback choices only while the homepage is speculative.

    A probe rejection eliminates one choice, not the whole checkpoint. If
    nothing survives, leave the live pool (including any trial stop) alone.
    """

    def __init__(self) -> None:
        self.profiles = _Candidates[str, IdentitySnapshot]()
        self.routes = _Candidates[ProxyRoute, ProxySnapshot]()

    def before_homepage_response(self, session: StoreSession) -> None:
        # Even a redirect can clear a trial. Capture before processing the response.
        pool = session.identity
        self.profiles.choices.setdefault(pool.current.name, pool.snapshot())
        if proxy := session.proxy:
            self.routes.choices.setdefault(proxy.current, proxy.snapshot())

    def restore(self, session: StoreSession) -> None:
        for profile in self.profiles.choices.values():
            if profile is not None:
                session.identity.restore(profile)
                break
        if proxy := session.proxy:
            for route in self.routes.choices.values():
                if route is not None:
                    # Restore trial and stop flags even after a bench. ensure_live()
                    # selects a usable line before sending; the bench is pool-wide.
                    proxy.restore(route)
                    break


@dataclass(frozen=True)
class RequestKind:
    """How the session treats a request."""

    name: str
    check_robots: bool = True  # obey robots.txt for this request
    counted: bool = True  # counts toward the store's diagnosis stats
    dedupe: bool = True  # skip a URL this store already requested
    # A 403 or 429 may switch the store's browser profile; without it a 403 is final
    rotate: bool = True
    # A 429 or 430 counts toward StoreStats.rate_limits: its pause holds up the store's data
    # (images come after the data they belong to)
    rate_limits: bool = True
    success: bool = True  # a 2xx counts toward StoreStats.successes
    # A slot shared by every URL of this kind, instead of one per origin
    slot: str | None = None
    # Waits robots.txt Crawl-delay or Request-rate imposes don't count toward --bail:
    # detection's requests, which a run pinned to the platform doesn't send
    crawl_delay_excused: bool = False
    # Spaced by the throttle's image_delay instead of min_delay
    image: bool = False
    # The statuses that may switch the profile, narrowing the retry policy's (None
    # keeps all of them); a 403 left out is final, as with rotate=False
    rotate_on: frozenset[int] | None = None
    # False ends the request on a 429, 430 or 503 it would retry, after the switch and
    # the pause of the host that retry would have had, so the caller can send it later
    retry_rate_limits: bool = True
    # Leaves the host's turn to a rate-limit retry waiting to be sent, even one whose
    # rate limit came while this request already waited for its turn
    yields_to_retries: bool = False
    # Per-request ownership is metadata, not part of the policy (see _note_challenge).
    probe: DetectionCheckpoint | None = field(default=None, compare=False, repr=False)
    homepage: DetectionCheckpoint | None = field(default=None, compare=False, repr=False)

    def may_rotate_on(self, status: int) -> bool:
        """Whether this kind may switch the browser profile on ``status``."""
        return self.rotate and (self.rotate_on is None or status in self.rotate_on)


STORE = RequestKind("store")
ROBOTS = RequestKind("robots", check_robots=False, counted=False, dedupe=False)
# An image 403 is usually hotlink protection or an expired signed URL, not the store
# refusing the identity, and must not use up the store's one identity test
IMAGE = RequestKind(
    "image", counted=False, dedupe=False, rotate=False, rate_limits=False, image=True
)
PROBE = RequestKind("probe", counted=False, dedupe=False)  # e.g. a wrong-platform check
# A fallback source, e.g. WooCommerce product pages: if it finds nothing, the store's
# diagnosis still explains why the primary source failed
FALLBACK = RequestKind("fallback", counted=False)
# A headless store's products read from its *.myshopify.com domain (issue #92). Those
# hosts belong to Shopify, not the store: one run-wide slot keeps a run over many
# stores from bursting at them, and a refusal there doesn't change the store's identity
MYSHOPIFY = RequestKind("myshopify", counted=False, rotate=False, slot="*.myshopify.com")
# Platform detection (_detect.py). Its own counts decide whether they join the store's
# diagnosis, and a 2xx isn't a success: a catch-all 200 page on a non-Shopify store
# must not turn the chosen adapter's failure into ``empty``. Not deduped, so adapters
# can request the URLs again. The /products.json probe switches profile on a 429
# (#62) but not a 403, which a WAF path rule on a non-Shopify store may send and which
# would use up the store's one switch
DETECT_PRODUCTS = RequestKind(
    "detect",
    dedupe=False,
    success=False,
    rotate_on=frozenset({429}),
    crawl_delay_excused=True,
)
DETECT_HOMEPAGE = RequestKind("detect", dedupe=False, success=False, crawl_delay_excused=True)
# The homepage while /products.json is pending: neither a retry of a rate limit here
# nor its first send may take the host's turn from the probe's retry, which settles
# more (#192)
DETECT_HOMEPAGE_ALONGSIDE = RequestKind(
    "detect",
    dedupe=False,
    success=False,
    crawl_delay_excused=True,
    retry_rate_limits=False,
    yields_to_retries=True,
)
# Optional endpoint checks, like PROBE, that never switch the profile before the
# chosen adapter starts
DETECT_PROBE = RequestKind(
    "detect-probe", counted=False, dedupe=False, rotate=False, crawl_delay_excused=True
)


# Transport errors a retry won't get past (new proxy credentials won't arrive on one)
_FINAL_ERRORS = (
    FetchTLSError,
    FetchProxyAuthError,
    FetchTooLarge,
    FetchInvalidURL,
    FetchUndecodable,
)


@dataclass(frozen=True)
class _Sent:
    """One send of a request, and what came back."""

    request: Request
    route: ProxyRoute | None
    at: float  # the send time from HostSlot.wait_turn
    outcome: Response | FetchError


@dataclass(frozen=True)
class _Retry:
    """Why and how a request is retried."""

    retry_after: float | None
    rate_limited: bool
    reason: str  # the status or error name, for the log


class RequestFailed(Exception):
    """A request gave no usable response after retries (transport error or redirect loop)."""

    def __init__(self, url: str, cause: BaseException | str) -> None:
        super().__init__(f"{url}: {cause}")
        self.url = url
        self.cause = cause


class StopStore(Exception):  # noqa: N818 - control flow, not an error
    """Raised by the runner inside a store to end it early (e.g. at the item limit)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ShutdownRequested(Exception):  # noqa: N818 - control flow, not an error
    """Raised instead of starting a request once a graceful shutdown was requested."""


class SingleFlight(Generic[T]):
    """Runs one fetch per key; concurrent callers for that key await its result.

    If the caller doing the fetch is cancelled, a waiting caller fetches instead of
    getting a result that was never produced.
    """

    def __init__(self) -> None:
        self._futures: dict[str, asyncio.Future[tuple[bool, T | None]]] = {}

    async def get(self, key: str, fetch: Callable[[], Awaitable[T]]) -> T:
        while (future := self._futures.get(key)) is not None:
            done, value = await asyncio.shield(future)
            if done:
                return value  # type: ignore[return-value]
        future = asyncio.get_running_loop().create_future()
        self._futures[key] = future
        try:
            value = await fetch()
        except BaseException:
            del self._futures[key]
            future.set_result((False, None))
            raise
        future.set_result((True, value))
        return value

    def put(self, key: str, value: T) -> bool:
        """Hold ``value`` as the result for ``key``; False if it has one or is being
        fetched, which is kept."""
        if key in self._futures:
            return False
        future = asyncio.get_running_loop().create_future()
        future.set_result((True, value))
        self._futures[key] = future
        return True


class HostRegistry:
    """Per-origin state shared by all stores in a run."""

    def __init__(
        self,
        *,
        concurrent_requests: int,
        throttle: ThrottleSettings,
        respect_robots_txt: bool,
        resolver: Resolver | None = None,
    ) -> None:
        self.concurrent_requests = concurrent_requests
        self.throttle = throttle
        self.respect_robots_txt = respect_robots_txt
        self.shutdown = asyncio.Event()  # set for a graceful stop: no new requests
        self._slots: dict[str, HostSlot] = {}
        self._robots: SingleFlight[RobotsRules] = SingleFlight()
        self._crawl_delays: dict[str, float] = {}  # applied Crawl-delay by origin
        # Identity names (profiles or user agents) each slot key refused this run, so
        # no store swaps to one of them there (#67)
        self._refused: dict[str, set[str]] = {}
        # None: hostnames aren't looked up (a proxy or custom transport resolves them)
        self.resolver = resolver
        self._resolved: SingleFlight[list[IPAddress]] = SingleFlight()

    def refused_identities(self, url: str, key: str | None = None) -> set[str]:
        """The identity names the URL's origin (or shared slot ``key``) refused."""
        return self._refused.setdefault(origin(url) if key is None else key, set())

    def slot(self, url: str, key: str | None = None) -> HostSlot:
        """The URL's origin slot, or the shared slot ``key``, which sends one request
        at a time."""
        name = origin(url) if key is None else key
        slot = self._slots.get(name)
        if slot is None:
            concurrency = self.concurrent_requests if key is None else 1
            slot = self._slots[name] = HostSlot(concurrency, self.throttle)
        return slot

    async def robots(
        self, url: str, session: StoreSession, kind: RequestKind = STORE
    ) -> RobotsRules:
        """Return robots.txt rules for the URL's origin, fetching them once per run.

        The fetch takes the slot and rotation of the ``kind`` that asked. Its
        Crawl-delay goes to the slot of every kind that asks, since an origin can be
        reached through both its own slot and a shared one. With robots.txt ignored,
        the rules are still returned (the generic adapter reads their ``Sitemap:``
        lines) but their Crawl-delay or Request-rate isn't applied.
        """
        key = origin(url)
        robots_kind = dataclasses.replace(
            ROBOTS,
            rotate=kind.rotate,
            probe=kind.probe,
            homepage=kind.homepage,
            slot=kind.slot,
            crawl_delay_excused=kind.crawl_delay_excused,
        )

        async def fetch() -> RobotsRules:
            rules, landed = await _fetch_robots(key, session, robots_kind)
            # Once per origin; the generic adapter reads robots.txt for its sitemaps
            # even when its rules are ignored
            if self.respect_robots_txt:
                if rules.unreachable:
                    logger.warning(
                        "robots.txt for %s couldn't be fetched (%s); its rules weren't applied",
                        key,
                        rules.unreachable,
                    )
                self._note_crawl_delay(key, rules, session.robots_agents)
            # Redirected to another origin's robots.txt (www to the apex, say): those
            # are that origin's rules too, so its first request doesn't fetch them again
            if landed is not None and landed != key and self._robots.put(landed, rules):
                if self.respect_robots_txt:
                    self._note_crawl_delay(landed, rules, session.robots_agents)
            return rules

        rules = await self._robots.get(key, fetch)
        if rules.unreachable and self.respect_robots_txt:
            session.stats.robots_unreachable.add(key)
        if (delay := self._crawl_delays.get(key)) is not None:
            self.slot(key, kind.slot).set_crawl_delay(delay)
        return rules

    def _note_crawl_delay(self, key: str, rules: RobotsRules, agents: tuple[str, ...]) -> None:
        """Record the origin's robots.txt Crawl-delay, capped at the throttle's
        max_delay; called once per origin."""
        requested = rules.crawl_delay(*agents)
        if requested is None:
            return
        applied = min(requested, self.throttle.max_delay)
        if applied < requested:
            logger.warning(
                "robots.txt delay of %gs for %s is over the %gs maximum; using %gs",
                requested,
                key,
                self.throttle.max_delay,
                applied,
            )
        else:
            logger.info("Using robots.txt delay of %gs for %s", applied, key)
        self._crawl_delays[key] = applied

    async def resolved(self, url: str, timeout: float) -> list[IPAddress]:
        """The addresses the URL's host resolves to, looked up once per origin per run;
        [] without a resolver, for a literal IP or local name, or if the lookup fails."""
        host = hostname(url)
        resolver = self.resolver
        if resolver is None or not host or literal_ip(host) is not None or is_local_name(host):
            return []

        async def lookup() -> list[IPAddress]:
            # A stalled lookup counts as a failed one, so the transport (whose own
            # lookup runs under request_timeout) reports what happens next
            try:
                async with asyncio.timeout(timeout):
                    return await resolver(url)
            except TimeoutError:
                logger.debug("Address lookup timed out for %s", host)
                return []

        return await self._resolved.get(origin(url), lookup)


async def _fetch_robots(
    key: str, session: StoreSession, kind: RequestKind
) -> tuple[RobotsRules, str | None]:
    """The origin's robots.txt rules, and the origin whose /robots.txt answered them
    (past redirects), or None without an answer from a /robots.txt."""
    try:
        response = await session.get(f"{key}/robots.txt", kind=kind)
    except (RequestFailed, FetchError) as exc:
        logger.debug("robots.txt unavailable for %s: %s", key, exc)
        return RobotsRules(None, unreachable=str(exc)), None
    if response is None:
        return RobotsRules(None), None
    landed = (
        origin(response.url) if urllib.parse.urlsplit(response.url).path == "/robots.txt" else None
    )
    # Scrapy parses any body it gets back, even an error page (which has no rules,
    # so everything is allowed)
    rules = RobotsRules(response.text)
    # A server error, rate limit or bot-check page with no rules in its body means
    # robots.txt wasn't read; one that carries rules (say, a CDN's stale copy) is
    # applied as fetched
    if rules.has_groups:
        return rules, landed
    if is_challenge(response):
        return RobotsRules(None, unreachable=f"bot-check page ({response.status})"), landed
    if response.status >= 500 or response.status in TOO_MANY_REQUESTS_STATUSES:
        return RobotsRules(response.text, unreachable=f"HTTP {response.status}"), landed
    return rules, landed


def _visit(url: str, visits: Counter[str]) -> str:
    """Count a hop to ``url``; return its canonical form, or raise RequestFailed
    when redirects keep coming back to it."""
    key = canonicalize_url(url)
    visits[key] += 1
    if visits[key] > MAX_VISITS_PER_URL:
        raise RequestFailed(url, "redirect loop")
    return key


def _followed_redirect(url: str, response: Response) -> str | None:
    """The URL a response redirects to, or None if it ends the request."""
    if response.status not in REDIRECT_STATUSES:
        return None
    target = _redirect_target(url, response.location)
    if target is not None:
        logger.debug("Redirecting (%d) to %s from %s", response.status, target, url)
    return target


def _redirect_target(url: str, location: str | None) -> str | None:
    """The absolute http(s) URL a redirect points to, or None if it can't be followed."""
    if not location:
        return None
    try:
        target = urllib.parse.urljoin(url, location)
        scheme = urllib.parse.urlsplit(target).scheme
    except ValueError:  # e.g. "http://[::1" in Location
        return None
    return target if scheme in ("http", "https") else None


@dataclass
class StoreStats:
    """Counts for one store. Apart from ``requests``, only counted request kinds
    (the store's own requests, not robots.txt, images or probes) are included."""

    requests: int = 0  # every request attempt, any kind
    responses: int = 0  # every hop
    successes: int = 0  # 2xx responses, bot-check pages left out
    challenged: int = 0  # bot-check pages (_policy.is_challenge), any status
    by_status: Counter[int] = field(default_factory=Counter)
    # Requests that ended on a 429 or 430, of any kind but images
    rate_limits: int = 0
    robots_disallowed: int = 0
    duplicates: int = 0
    transport_errors: Counter[str] = field(default_factory=Counter)
    tls_errors: int = 0
    images_failed: int = 0
    identity_changes: int = 0  # browser profile switches, any kind
    # Origins whose robots.txt couldn't be fetched, so their rules weren't applied
    robots_unreachable: set[str] = field(default_factory=set)
    # The kind of Cloudflare challenge the store answered with (_policy.challenge_kind),
    # any kind but images, and whether a request other than detection's homepage got one
    challenge: str | None = None
    challenged_beyond_homepage: bool = False

    def add(self, other: StoreStats) -> None:
        """Add ``other``'s diagnosis counts (not its requests or profile switches)."""
        self.responses += other.responses
        self.successes += other.successes
        self.challenged += other.challenged
        self.by_status.update(other.by_status)
        self.robots_disallowed += other.robots_disallowed
        self.rate_limits += other.rate_limits
        self.transport_errors.update(other.transport_errors)
        self.tls_errors += other.tls_errors


Emit = Callable[[dict[str, Any]], Awaitable[None]]


def plural(n: int, word: str) -> str:
    """``"1 product"``, ``"2 products"``."""
    return f"{n} {word}{'' if n == 1 else 's'}"


def skipped(ctx: StoreContext, robots_before: int) -> str:
    """Why ``session.get`` returned None, given the store's ``robots_disallowed``
    before the call: robots.txt, else a redirect to a page already fetched (dedupe)."""
    if ctx.session.stats.robots_disallowed > robots_before:
        return "blocked by robots.txt"
    return "redirected to a page already fetched"


@dataclass
class FieldErrors:
    """Pages that answered with GraphQL errors but still returned products, whose
    products may lack the fields the errors nulled; kept as the ``"fields"`` note."""

    source: str  # what the pages are, "catalog" or "listing"
    pages: int = 0
    first: str = ""  # where the first such page was, and its message

    def add(self, ctx: StoreContext, where: str, message: str) -> None:
        self.pages += 1
        self.first = self.first or f"{where}: {message}"
        ctx.note(
            "fields",
            f"{plural(self.pages, f'{self.source} page')} answered with GraphQL errors, "
            f"so some product fields are missing (first on {self.first})",
        )


@dataclass
class StoreContext:
    """What a platform adapter gets for one store.

    Adapters are ``async def run(ctx, emit) -> bool``: they emit items and return
    whether they reached the end of the store's catalog.
    """

    session: StoreSession
    url: str  # normalized store URL, scheme://host[:port]
    products: bool = True
    collections: bool = False
    images: bool = False
    items: int = 0  # items emitted so far (maintained by the runner)
    item_limit: int | None = None  # the runner stops the store at this many items
    # Set when the store looks like another platform, or "generic" when the platform
    # is right but its catalog API can't read the store: a BigCommerce Catalyst store with
    # the platform given (under "auto" it is read as generic), or a Wix site without the
    # Stores app
    suggested_platform: str | None = None
    # Why the store has no item yet, reported if --bail stops it
    no_item_reason: str | None = None
    # Why part of the catalog couldn't be read (the store stopped short or kept a
    # known gap), for the store's hint; set through note(), never directly
    stop_note: str | None = None
    # Where products came from when not the platform's usual source: the host bulk
    # products came from (Shopify), or "product pages" (PrestaShop, Wix, Magento); set
    # once a product came from there
    products_from: str | None = None
    # robots.txt disallowed the platform's query URL but not its path (Magento's GraphQL)
    query_disallowed: bool = False
    # With platform "auto": "detected", "not_detected" (read as generic) or "failed"
    # (no verdict); None when the platform was given
    detection: str | None = None
    # What left detection without a verdict, or made its generic one doubtful, or why a
    # detected BigCommerce store was read as generic
    detection_note: str | None = None
    detection_seconds: float | None = None  # how long a detection that ended took
    platform: str | None = None  # the adapter that ran, set by the runner
    # Detection responses an adapter can reuse, with their request's counts
    _prefetched: dict[str, tuple[Response, StoreStats]] = field(
        default_factory=dict, init=False, repr=False
    )
    _notes: dict[str, str] = field(default_factory=dict, init=False, repr=False)

    def note(self, key: str, text: str | None) -> None:
        """Set the note under ``key``, or remove it when ``text`` is None.

        ``stop_note`` is the notes joined with "; " in the order their keys were first
        set. Adapters note a gap as soon as they know of it, before emitting the items
        it affects: the runner can end the store inside ``emit`` (bail, the item limit,
        a shutdown) before the adapter returns.
        """
        if text is None:
            self._notes.pop(key, None)
        else:
            self._notes[key] = text
        self.stop_note = "; ".join(self._notes.values()) or None

    @property
    def items_left(self) -> int | None:
        """Items still to emit before the item limit; None without a limit."""
        return None if self.item_limit is None else self.item_limit - self.items

    def prefetch(self, url: str, response: Response, stats: StoreStats) -> None:
        """Keep a response for an adapter that would request ``url`` itself."""
        self._prefetched[url] = (response, stats)

    def drop_prefetched(self) -> None:
        """Forget the prefetched responses no adapter took, which would otherwise stay in
        memory for the rest of the run."""
        self._prefetched.clear()

    def has_prefetched(self, url: str) -> bool:
        """Whether a response is prefetched for ``url``, without taking it."""
        return url in self._prefetched

    def peek_prefetched(self, url: str) -> Response | None:
        """The response prefetched for ``url``, or None, without taking it or joining
        its request's counts to the store's."""
        entry = self._prefetched.get(url)
        return None if entry is None else entry[0]

    def take_prefetched(self, url: str, *, count: bool, success: bool = False) -> Response | None:
        """Pop the response prefetched for ``url``, or None.

        With ``count``, its request's counts join the store's, as the consumer's own
        request would have counted, and with ``success`` a 2xx counts as one.
        """
        entry = self._prefetched.pop(url, None)
        if entry is None:
            return None
        response, stats = entry
        if count:
            self.session.stats.add(stats)
            self.session.stats.successes += success and response.ok and not is_challenge(response)
        return response

    async def probe_platform(
        self, path: str, looks_right: Callable[[Any], bool], platform: str
    ) -> None:
        """Suggest ``platform`` if ``path`` answers 200 with JSON that ``looks_right``.

        Does nothing when the platform was detected: detection already chose.
        """
        if self.detection is not None:
            return
        try:
            response = await self.session.get(f"{self.url}{path}", kind=PROBE)
        except RequestFailed:
            return
        if response is not None and response.status == 200:
            if looks_right(response.json_or_none()):
                self.suggested_platform = platform


class StoreSession:
    """One store's view of the network."""

    def __init__(
        self,
        *,
        fetcher: Fetcher,
        registry: HostRegistry,
        retry: RetryPolicy,
        identity: IdentityPool,
        request_timeout: float,
        store_url: str,
        proxy: StoreProxy | None = None,
    ) -> None:
        self.fetcher = fetcher
        self.registry = registry
        self.retry = retry
        self.identity = identity
        self.proxy = proxy  # the store's place in a proxy list; None without one
        # Requests in flight through a list line, with their send times, for note_bail
        self._in_flight: list[tuple[ProxyLine, float]] = []
        self.request_timeout = request_timeout
        self.stats = StoreStats()
        self.bail_deadline: float | None = None  # set by the runner until the first item
        self._bail: float | None = None  # --bail's length, for restart_bail_clock
        self._excused_ends: list[float] = []  # ends of Retry-After waits excused from bail
        self._seen: set[str] = set()
        self._store_slots = asyncio.Semaphore(STORE_CONCURRENCY)
        self.store_url = store_url
        # Computed on the first request, inside the store's task (so under --bail)
        self._store_is_private: bool | None = None

    @property
    def robots_agents(self) -> tuple[str, ...]:
        """The agents whose robots.txt groups apply, most restrictive winning: always
        our own token, plus a custom user agent (#80)."""
        user_agent = self.identity.user_agent
        return (ROBOTS_TOKEN, user_agent) if user_agent else (ROBOTS_TOKEN,)

    async def get(
        self,
        url: str,
        *,
        kind: RequestKind = STORE,
        follow_redirects: bool = True,
        stats: StoreStats | None = None,
        headers: Mapping[str, str] | None = None,
        known: Mapping[str, Response] | None = None,
        attempt: int = 0,
    ) -> Response | None:
        """Fetch a URL; return None if it was skipped (duplicate or robots.txt).

        Non-2xx responses are returned once retries are exhausted. Raises
        RequestFailed if no response could be obtained or redirects loop, and
        ShutdownRequested instead of starting a request after a graceful shutdown
        was requested. With ``stats``, the request's diagnosis counts go there
        instead of the store's (requests and profile switches stay the store's).
        ``headers`` go with every hop and override the profile's; dedupe ignores them.
        ``known`` maps canonical URLs to responses already fetched: a hop to one of
        them, the first included, returns that response instead of being sent.
        ``attempt``: retries the first hop already spent, as a request a
        ``retry_rate_limits=False`` kind ended did.
        """
        if kind.dedupe and self._is_duplicate(url):
            return None
        visits: Counter[str] = Counter()
        stats = self.stats if stats is None else stats
        for _ in range(MAX_REDIRECTS + 1):
            key = _visit(url, visits)
            if (reused := (known or {}).get(key)) is not None:
                logger.debug("Reusing the response already fetched from %s", url)
                return reused
            response = await self._fetch_with_retries(
                url, kind, stats, headers=headers, attempt=attempt
            )
            attempt = 0
            if response is None:
                return None
            target = _followed_redirect(url, response) if follow_redirects else None
            if target is None:
                return response
            # Several URLs redirecting to one page yield it once, like Scrapy's dupefilter
            if kind.dedupe and self._is_duplicate(target):
                return None
            url = target
        raise RequestFailed(url, f"more than {MAX_REDIRECTS} redirects")

    async def post(
        self,
        url: str,
        body: bytes,
        *,
        headers: Mapping[str, str],
        kind: RequestKind = STORE,
    ) -> Response | None:
        """POST a body; return None if robots.txt disallows the URL.

        Never deduped, since every page of an API can share one URL. A 3xx is
        returned, not followed: a browser would turn a 301-303 POST into a GET.
        Raises like ``get()``.
        """
        return await self._fetch_with_retries(
            url, kind, self.stats, method="POST", body=body, headers=headers
        )

    def already_requested(self, url: str) -> bool:
        """Whether ``get`` would skip ``url`` as already requested, by itself or as a
        redirect target. Records nothing; a URL that can't be canonicalized is False,
        so ``get`` raises on it as usual."""
        try:
            return f"GET {canonicalize_url(url)}" in self._seen
        except ValueError:
            return False

    async def robots_allows(self, url: str, kind: RequestKind = STORE) -> bool:
        """Whether robots.txt lets ``kind`` fetch ``url``, by ``_allowed``'s rules but
        counting nothing: an adapter uses it to tell a robots.txt skip from a
        duplicate after ``get`` returned None."""
        if not kind.check_robots or not self.registry.respect_robots_txt:
            return True
        rules = await self.registry.robots(url, self, kind)
        return rules.allowed(url, *self.robots_agents)

    def _is_duplicate(self, url: str) -> bool:
        """Record the URL as requested; True (and counted) if it already was."""
        try:
            key = f"GET {canonicalize_url(url)}"
        except ValueError as exc:  # e.g. a malformed IPv6 host
            raise RequestFailed(url, f"invalid URL: {exc}") from exc
        if key in self._seen:
            self.stats.duplicates += 1
            return True
        self._seen.add(key)
        return False

    async def _store_private(self) -> bool:
        """Whether the store's own URL is non-public, which exempts its requests."""
        if self._store_is_private is None:
            url = self.store_url
            resolved = await self.registry.resolved(url, self.request_timeout)
            self._store_is_private = is_private_host(hostname(url), resolved)
        return self._store_is_private

    async def _check_destination(self, url: str) -> None:
        """Raise RequestFailed for a non-public destination, unless the store is one."""
        if await self._store_private():
            return
        resolved = await self.registry.resolved(url, self.request_timeout)
        reason = non_public_reason(hostname(url), resolved)
        if reason is not None:
            logger.warning("Refused request to %s: %s", url, reason)
            raise RequestFailed(url, f"refused: {reason}")

    async def _allowed(self, url: str, kind: RequestKind, stats: StoreStats) -> bool:
        if not kind.check_robots or not self.registry.respect_robots_txt:
            return True
        rules = await self.registry.robots(url, self, kind)
        if rules.allowed(url, *self.robots_agents):
            return True
        if kind.counted:
            stats.robots_disallowed += 1
        logger.info("Forbidden by robots.txt: %s", url)
        return False

    def bail_time_left(self) -> float | None:
        """Seconds until --bail ends a store with no items yet; None once it has one."""
        if self.bail_deadline is None:
            return None
        return max(0.0, self.bail_deadline - now())

    def start_bail_clock(self, bail: float) -> None:
        """Give the store ``bail`` seconds from now to yield its first item."""
        self._bail = bail
        self.bail_deadline = now() + bail
        self._excused_ends.clear()

    def restart_bail_clock(self) -> None:
        """Start --bail over with its full length, for the adapter platform detection
        chose: detection had its own bail-length limit. A no-op without a running
        clock (no --bail, or the store already has an item)."""
        if self._bail is not None and self.bail_deadline is not None:
            self.start_bail_clock(self._bail)

    def _excuse_from_bail(self, seconds: float) -> float | None:
        """Move the bail deadline past a wait the server asked for with Retry-After;
        return when the wait ends, or None without a deadline.

        Overlapping waits of concurrent requests count once, by their union.
        """
        if self.bail_deadline is None:
            return None
        start = now()
        end = start + seconds
        self._excused_ends = [e for e in self._excused_ends if e > start]
        covered = max(self._excused_ends, default=start)
        self.bail_deadline += max(0.0, end - covered)
        self._excused_ends.append(end)
        return end

    def _excuse_crawl_delay(self, seconds: float) -> Callable[[], None]:
        """Excuse a robots.txt delay's wait from --bail; return what takes back its
        unspent part if the wait is cut short."""
        end = self._excuse_from_bail(seconds)

        def undo() -> None:
            if end is not None:
                self._unexcuse_from_bail(end)

        return undo

    def _unexcuse_from_bail(self, end: float) -> None:
        """Take back the unspent part of an excused wait that was cut short (say, by
        the WooCommerce variation budget), unless another wait still covers it."""
        if end in self._excused_ends:
            self._excused_ends.remove(end)
        if self.bail_deadline is None:
            return
        cut = now()
        covered = max([cut, *self._excused_ends])
        self.bail_deadline -= max(0.0, end - covered)

    async def _sleep_before_retry(self, delay: float, excused_until: float | None) -> None:
        if not delay:
            return
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            if excused_until is not None:
                self._unexcuse_from_bail(excused_until)
            raise

    @staticmethod
    def _bail_excused(retry_after: float | None, rate_limited: bool) -> bool:
        """Whether a retry wait is excused from --bail: a server's Retry-After on a
        rate limit."""
        return rate_limited and retry_after is not None

    def _retry_delay(
        self, attempt: int, retry_after: float | None, rate_limited: bool
    ) -> tuple[float, float | None]:
        """The wait before a retry, and when its bail excusal ends if it has one; a
        server's Retry-After isn't cut short by --bail."""
        excused = self._bail_excused(retry_after, rate_limited)
        cap = None if excused else self.bail_time_left()
        delay = self.retry.delay(attempt, retry_after, cap, rate_limited)
        return delay, self._excuse_from_bail(delay) if excused else None

    @staticmethod
    def _count_response(
        response: Response, kind: RequestKind, stats: StoreStats, challenge: bool
    ) -> None:
        if kind.counted:
            stats.responses += 1
            stats.by_status[response.status] += 1
            stats.successes += response.ok and kind.success and not challenge
            stats.challenged += challenge

    @staticmethod
    def _count_error(error: FetchError, kind: RequestKind, stats: StoreStats) -> None:
        if kind.counted:
            stats.transport_errors[type(error).__name__] += 1
            stats.tls_errors += isinstance(error, FetchTLSError)
            # Counted like a plain-HTTP proxy's 407 response, which diagnose() and
            # StoreResult.hint already explain
            if isinstance(error, FetchProxyAuthError):
                stats.by_status[407] += 1

    def _ends_request(
        self,
        url: str,
        slot: HostSlot,
        image: bool,
        attempt: int,
        retry_after: float | None,
        rate_limited: bool,
        will_retry: bool,
    ) -> bool:
        """Whether a response ends the request, backing off from it if so.

        A Retry-After longer than we'd wait isn't retried early: a rate limit pauses
        the host for all of it, without excusing the pause from --bail.
        """
        cap = None if self._bail_excused(retry_after, rate_limited) else self.bail_time_left()
        if not self.retry.retry_after_too_long(retry_after, cap):
            if will_retry:
                return False
            if rate_limited:  # no retry left, but the host still has to back off
                slot.pause(self._retry_delay(attempt, retry_after, True)[0], image)
            return True
        assert retry_after is not None
        if rate_limited:
            slot.pause(retry_after, image)
            logger.warning(
                "Pausing requests to %s for %.0fs on Retry-After; not retrying %s",
                origin(url),
                retry_after,
                url,
            )
        elif will_retry:
            logger.info(
                "Not retrying %s: Retry-After %.0fs is longer than the %.0fs wait allowed",
                url,
                retry_after,
                self.retry.limit(cap),
            )
        return True

    async def _cleared(self, url: str, kind: RequestKind, stats: StoreStats) -> bool:
        """Whether the request may be sent; False if robots.txt disallows it."""
        # Before the address lookup, which can wait up to request_timeout
        if self.registry.shutdown.is_set():
            raise ShutdownRequested
        # Before robots.txt, so a refused host isn't sent that request either
        await self._check_destination(url)
        return await self._allowed(url, kind, stats)

    def _note_challenge(self, response: Response, kind: RequestKind) -> None:
        if kind.image:
            return
        found = challenge_kind(response)
        if found is None:
            return
        # A page that names its kind tells more than one that doesn't
        if self.stats.challenge in (None, "unknown"):
            self.stats.challenge = found
        self.stats.challenged_beyond_homepage |= kind not in (
            DETECT_HOMEPAGE,
            DETECT_HOMEPAGE_ALONGSIDE,
        )

    def _note_identity(
        self,
        url: str,
        kind: RequestKind,
        sent: Identity,
        status: int,
        challenge: bool,
        proxy_took: bool = False,
    ) -> bool:
        """Record what a response says about the identity it was sent with; return
        whether to swap the store's identity before the retry. ``proxy_took``: the
        proxy list answers this refusal (``_swap_with_proxy`` switches the profile
        along with it), so it puts no profile on trial or on the host's refused list."""
        if is_normal_answer(status, challenge):
            self.identity.answered(sent)
            if kind.probe:
                kind.probe.profiles.answered(
                    sent.name, self.identity.snapshot() if sent == self.identity.current else None
                )
            return False
        if proxy_took or challenge or not kind.may_rotate_on(status):
            return False
        if status not in self.retry.rotate_on:
            return False
        self.registry.refused_identities(url, kind.slot).add(sent.name)
        self.identity.refused(sent)
        # A robots refusal alone says nothing about the products endpoint.
        if kind == DETECT_PRODUCTS and kind.probe:
            kind.probe.profiles.refused(sent.name)
        # A concurrent refusal of the same identity may have swapped it already
        return self.identity.rotates and self.identity.current == sent

    def _swap_identity(self, url: str, kind: RequestKind, trial: bool = True) -> None:
        """Swap the store's identity for one the host hasn't refused this run. The
        retry still waits its backoff and counts against the retries."""
        before = self.identity.current
        refused = self.registry.refused_identities(url, kind.slot)
        if not self.identity.rotate(refused, trial=trial):
            return
        if kind.probe:
            kind.probe.profiles.switched(self.identity.current.name, self.identity.snapshot())
        self.stats.identity_changes += 1
        after = self.identity.current
        logger.info(
            "Switching browser profile for %s: %s -> %s", hostname(url), before.name, after.name
        )

    @property
    def _proxy_rotation(self) -> bool:
        return self.proxy is not None and self.proxy.rotation

    def _note_proxy(
        self, kind: RequestKind, route: ProxyRoute | None, status: int, challenge: bool
    ) -> ProxyStep | None:
        """Record what a response says about the proxy route it went through; return
        the ``ProxyStep`` it calls for, or None to leave the refusal, if it is one, to
        the profile. A refusal of a route the store already left is ``STALE``: retried
        on the current route, changing nothing.

        A challenge is a refusal only on a kind that rotates on its status (an image or
        ``*.myshopify.com`` challenge says nothing about the store's address, and a
        detection path rule's 403 mustn't use up the store's one switch), and never a
        normal answer, so it can't clear a switched-to route's trial.
        """
        proxy = self.proxy
        if proxy is None or route is None:
            return None
        if challenge:
            refusal = kind.may_rotate_on(status)
        else:
            # Not the retry policy's rotate_on: that is about the transport sending a
            # browser identity, and every transport sends Request.proxy
            refusal = status in ROTATE_ON_STATUSES and kind.may_rotate_on(status)
        if not refusal:
            if is_normal_answer(status, challenge):
                proxy.answered(route)
                if kind.probe:
                    kind.probe.routes.answered(
                        route, proxy.snapshot() if route == proxy.current else None
                    )
            return None
        if kind == DETECT_PRODUCTS and kind.probe:
            kind.probe.routes.refused(route)
        if route != proxy.current:
            return ProxyStep.STALE
        if not proxy.rotates:
            return None
        proxy.refused(route)
        # Refusing the switched-to route stops the proxy test; the profile gets this one
        return None if proxy.stopped else ProxyStep.SWITCH

    def _swap_with_proxy(
        self, url: str, kind: RequestKind, sent: Identity, profile_too: bool
    ) -> None:
        """Switch the proxy and, with ``profile_too`` (a 403 or a challenge), the
        browser profile with it, so the retry differs in both address and fingerprint.
        A 429 switches the proxy alone: rate limits are counted per address nearly
        everywhere. The profile stays too when the transport brings its own identity
        (a real browser: the retry policy's ``rotate_on`` is empty, though the pool
        still rotates), the pool doesn't rotate (a plain ``user_agent``), none is
        left, or a concurrent refusal already swapped it.

        The new profile isn't put on trial: the switched-to proxy's trial tests this
        refusal, and once it fails, later refusals switch the profile alone."""
        if not self._swap_proxy(url):
            return
        if kind.probe:
            assert self.proxy is not None
            kind.probe.routes.switched(self.proxy.current, self.proxy.snapshot())
        if not profile_too:
            return
        if self.retry.rotate_on and self.identity.current == sent:
            self._swap_identity(url, kind, trial=False)

    def _swap_proxy(self, url: str) -> bool:
        """Switch the store to a fresh gateway session or the next live proxy line;
        False if there was nothing to switch to. The retry still waits its backoff and
        counts against the retries."""
        assert self.proxy is not None
        before = self.proxy.current.line
        if not self.proxy.rotate():
            return False
        after = self.proxy.current.line
        if after == before:
            logger.info("Switching proxy session for %s on line %d", hostname(url), after.line)
        else:
            logger.info(
                "Switching proxy for %s: line %d -> line %d (%s)",
                hostname(url),
                before.line,
                after.line,
                after.label,
            )
        return True

    def _route(self, url: str, kind: RequestKind, stats: StoreStats) -> ProxyRoute | None:
        """The proxy route for the next send, moved off a benched line; raises
        RequestFailed without sending once every line is benched."""
        proxy = self.proxy
        if proxy is None:
            return None
        if not proxy.ensure_live():
            error = proxy.pool.exhausted_error()
            self._count_error(error, kind, stats)
            raise RequestFailed(url, error)
        return proxy.current

    async def _send(self, request: Request, route: ProxyRoute | None) -> Response:
        if route is None:
            return await self.fetcher.fetch(request)
        entry = (route.line, now())
        self._in_flight.append(entry)
        try:
            return await self.fetcher.fetch(request)
        finally:
            self._in_flight.remove(entry)

    def _bench(self, route: ProxyRoute, reason: str) -> bool:
        """Bench the route's line; return whether another line is live to resend on."""
        assert self.proxy is not None
        pool = self.proxy.pool
        pool.bench(route.line, reason)
        return pool.next_live(route.line.index) is not None

    def _proxy_error(self, route: ProxyRoute, error: FetchError) -> bool | None:
        """Record what a transport error says about the line it went through: True
        when it benched the line and another is live (resend at once, uncounted), False
        when it benched the last live line, None to handle the error as without a list.

        Timeouts, SOCKS failures (curl 97) and TLS failures through an https:// line
        could be the store's as well as the proxy's, so they bench a line only once
        several stores saw them (``ProxyPool.failed``).
        """
        assert self.proxy is not None
        line = route.line
        if isinstance(error, FetchProxyAuthError):
            return self._bench(route, REFUSED_CREDENTIALS)
        if isinstance(error, FetchProxyUnreachable):
            return self._bench(route, UNREACHABLE)
        if isinstance(error, FetchTimeout):
            reason = TIMED_OUT
        elif isinstance(error, FetchProxyFailed):
            reason = PROXY_FAILED
        elif isinstance(error, FetchTLSError) and line.label.startswith("https://"):
            # Only an https:// proxy has a certificate of its own to fail
            reason = TLS_FAILED
        else:
            return None
        self.proxy.pool.failed(line, self.proxy.store_index, reason)
        return None

    def _proxy_response(self, route: ProxyRoute | None, response: Response) -> bool:
        """Record line health from a response; True to resend at once on another line
        after the proxy refused its credentials (the store wasn't reached)."""
        if route is None:
            return False
        if response.status == 407:
            return self._bench(route, REFUSED_CREDENTIALS)
        assert self.proxy is not None
        self.proxy.pool.answered(route.line)
        return False

    def note_bail(self, bail: float) -> None:
        """--bail is ending the store: count a stall on each list line with a request of
        the store in flight for at least half the bail, as a timeout there.

        With the default 180 s timeout and 30 s bail, the bail always comes first, so
        a proxy that never answers would otherwise never be benched.
        """
        if self.proxy is None:
            return
        cutoff = now() - bail / 2
        pool = self.proxy.pool
        for line in {line for line, sent_at in self._in_flight if sent_at <= cutoff}:
            pool.failed(line, self.proxy.store_index, TIMED_OUT)

    async def _send_once(
        self,
        url: str,
        kind: RequestKind,
        stats: StoreStats,
        slot: HostSlot,
        method: str,
        body: bytes | None,
        headers: Mapping[str, str] | None,
        hold: RetryHold | None = None,
    ) -> _Sent:
        """Send the request once, when the origin's slot allows. ``hold``: this is
        the retry of a rate limit, which the slot holds a turn for."""
        # A request no proxy is left for fails without waiting a turn of the slot,
        # which would hold back the slot's other users as a send does
        self._route(url, kind, stats)
        while True:
            if kind.yields_to_retries:
                # Outside the semaphores, which the retry may need
                await slot.retries_sent()
            async with self._store_slots, slot.semaphore:
                sent_at = await slot.wait_turn(
                    kind.image,
                    excuse=self._excuse_crawl_delay if kind.crawl_delay_excused else None,
                    hold=hold,
                    yields=kind.yields_to_retries,
                )
                if sent_at is None:
                    continue
                route = self._route(url, kind, stats)
                self.stats.requests += 1
                request = Request(
                    method=method,
                    url=url,
                    identity=self.identity.current,
                    timeout=self.request_timeout,
                    headers=headers or {},
                    body=body,
                    proxy=None if route is None else route.url,
                )
                outcome: Response | FetchError
                try:
                    outcome = await self._send(request, route)
                except FetchError as exc:
                    outcome = exc
                return _Sent(request, route, sent_at, outcome)

    def _will_retry(
        self,
        kind: RequestKind,
        status: int,
        attempt: int,
        challenge: bool,
        proxy_step: ProxyStep | None,
    ) -> bool:
        # A challenge is retried only through another proxy (or after another request
        # of the store already switched away from the challenged one)
        if challenge and proxy_step is not None and self._proxy_rotation:
            return attempt < self.retry.retries
        # Whatever the transport rotates on, a 403 to a kind that can't rotate on it is
        # final, and no retry gets past a challenge page
        refused = challenge or (status == 403 and not kind.may_rotate_on(403))
        return not refused and self.retry.should_retry_status(status, attempt)

    def _after_response(
        self,
        url: str,
        kind: RequestKind,
        stats: StoreStats,
        slot: HostSlot,
        sent: _Sent,
        attempt: int,
    ) -> Response | _Retry | None:
        """The response if it ends the request, how to retry it, or None to resend at
        once on another proxy line."""
        response = sent.outcome
        assert isinstance(response, Response)
        route = sent.route
        if self._proxy_response(route, response):
            return None
        challenge = is_challenge(response)
        if route is None or response.status != 407:
            slot.adjust(response.latency, response.status, sent.at, challenge=challenge)
        self._count_response(response, kind, stats, challenge)
        logger.debug(
            "%s %s -> %d in %.2fs (attempt %d, %s)",
            sent.request.method,
            url,
            response.status,
            response.latency,
            attempt + 1,
            kind.name,
        )
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        rate_limited = response.status in RATE_LIMIT_STATUSES
        self._note_challenge(response, kind)
        if kind.homepage:
            kind.homepage.before_homepage_response(self)
        proxy_step = self._note_proxy(kind, route, response.status, challenge)
        will_retry = self._will_retry(kind, response.status, attempt, challenge, proxy_step)
        identity = sent.request.identity
        swap = self._note_identity(
            url, kind, identity, response.status, challenge, proxy_step is not None
        )
        if self._ends_request(
            url, slot, kind.image, attempt, retry_after, rate_limited, will_retry
        ):
            return response
        if proxy_step is ProxyStep.SWITCH:
            profile_too = response.status != 429 or challenge
            self._swap_with_proxy(url, kind, identity, profile_too)
        elif swap:
            self._swap_identity(url, kind)
        if rate_limited and not challenge and not kind.retry_rate_limits:
            slot.pause(self._retry_delay(attempt, retry_after, True)[0], kind.image)
            return response
        return _Retry(retry_after, rate_limited, str(response.status))

    def _after_error(
        self,
        url: str,
        kind: RequestKind,
        stats: StoreStats,
        slot: HostSlot,
        sent: _Sent,
        attempt: int,
    ) -> _Retry | None:
        """How to retry after a transport error, or None to resend at once on another
        proxy line; raises RequestFailed when the error ends the request."""
        error = sent.outcome
        assert isinstance(error, FetchError)
        benched = None if sent.route is None else self._proxy_error(sent.route, error)
        if benched:
            return None
        slot.note_outcome(False, sent.at)
        self._count_error(error, kind, stats)
        logger.debug("Error fetching %s: %s", url, error)
        # A benched last line won't come back
        retryable = benched is None and not isinstance(error, _FINAL_ERRORS)
        if not (retryable and attempt < self.retry.retries):
            raise RequestFailed(url, error) from error
        return _Retry(None, False, type(error).__name__)

    def _after_send(
        self,
        url: str,
        kind: RequestKind,
        stats: StoreStats,
        slot: HostSlot,
        sent: _Sent,
        attempt: int,
    ) -> Response | _Retry | None:
        if isinstance(sent.outcome, Response):
            return self._after_response(url, kind, stats, slot, sent, attempt)
        return self._after_error(url, kind, stats, slot, sent, attempt)

    async def _fetch_with_retries(
        self,
        url: str,
        kind: RequestKind,
        stats: StoreStats,
        *,
        method: str = "GET",
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        attempt: int = 0,
    ) -> Response | None:
        """Send the request with retries, ``attempt`` of them already spent; its
        diagnosis counts go to ``stats``."""
        if not await self._cleared(url, kind, stats):
            return None
        slot = self.registry.slot(url, kind.slot)
        # Whether a 429 or 430 is this request's last word: retries used up, or a shutdown
        # (or --bail, for a wait without Retry-After) cut its wait short
        limited = False
        hold: RetryHold | None = None
        try:
            while True:
                if self.registry.shutdown.is_set():
                    raise ShutdownRequested
                try:
                    sent = await self._send_once(
                        url, kind, stats, slot, method, body, headers, hold
                    )
                    step = self._after_send(url, kind, stats, slot, sent, attempt)
                except RequestFailed:
                    # The request ends on its own error, not an earlier attempt's rate limit
                    limited = False
                    raise
                # A bench resend skips backoff and keeps its retries: the store wasn't
                # reached. The loop ends: each pass benches another line
                if step is None:
                    limited = False
                    continue
                limited = (
                    isinstance(sent.outcome, Response)
                    and sent.outcome.status in TOO_MANY_REQUESTS_STATUSES
                )
                if isinstance(step, Response):
                    return step
                delay, excused_until = self._retry_delay(
                    attempt, step.retry_after, step.rate_limited
                )
                if step.rate_limited:
                    slot.pause(delay, kind.image)
                # The previous one was released when this send left
                hold = slot.hold_for_retry() if step.rate_limited else None
                attempt += 1
                logger.info(
                    "Retrying %s (attempt %d, %s) in %.1fs", url, attempt, step.reason, delay
                )
                await self._sleep_before_retry(delay, excused_until)
        finally:
            if hold is not None:
                hold.release()
            stats.rate_limits += limited and kind.rate_limits
