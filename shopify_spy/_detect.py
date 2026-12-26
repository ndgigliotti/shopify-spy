"""Platform detection for ``platform="auto"``: pick a store's adapter before scraping.

1. ``/products.json``: a products list means Shopify, and that page is page 1 of the
   bulk pass. Past a third of the bail time, step 2 starts alongside it, and waits
   for it unless the homepage markers name one platform other than Shopify, while a
   Shopify answer ends step 2; a page it redirects to, such as the homepage, isn't
   requested again.
2. The homepage, read for each platform's markers.
3. Endpoint probes (the WooCommerce Store API, Magento's ``storeConfig``) when the
   markers are missing or conflict, or the homepage refused, failed or was slow
   while ``/products.json`` answered. Wix's visitor-token endpoint is probed only
   in the latter case, or among conflicting markers: an answering Wix homepage
   always carries a marker. BigCommerce, Squarespace and PrestaShop have markers
   only, with no probe.

A store with no platform detected is read as ``generic``. Each counted detection
request has its own ``StoreStats``, which join the store's only where a run pinned
to the outcome would have sent that request (see ``detect``), so a ``/products.json``
404 on a WooCommerce store doesn't outrank its adapter's own failure in ``diagnose()``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from typing import Any

from shopify_spy import _bigcommerce as bigcommerce
from shopify_spy import _magento as magento
from shopify_spy import _prestashop as prestashop
from shopify_spy import _shopify as shopify
from shopify_spy import _wix as wix
from shopify_spy import _woocommerce as woocommerce
from shopify_spy._fetch import Response
from shopify_spy._policy import RATE_LIMIT_STATUSES, is_challenge, now, parse_retry_after
from shopify_spy._session import (
    DETECT_HOMEPAGE,
    DETECT_HOMEPAGE_ALONGSIDE,
    DETECT_PROBE,
    DETECT_PRODUCTS,
    IdentitySwitches,
    RequestFailed,
    StoreContext,
    StoreStats,
)
from shopify_spy._utils import canonicalize_url

logger = logging.getLogger("shopify_spy")

# In tie-break and probe order
ORDER = ("shopify", "woocommerce", "magento", "bigcommerce", "squarespace", "prestashop", "wix")
GENERIC = "generic"

MARKERS: dict[str, tuple[re.Pattern[str], ...]] = {
    "shopify": (re.compile(r"Shopify\.theme"),),
    "woocommerce": (
        re.compile(
            r"""<body\b[^>]*\bclass\s*=\s*["'](?:[^"']*\s)?woocommerce(?:-[^\s"']*)?["'\s]""",
            re.I,
        ),
        re.compile(r"""\bid\s*=\s*["']wc-[\w-]+-js["']""", re.I),
        re.compile(r"/wp-content/plugins/woocommerce/", re.I),
    ),
    "magento": (
        re.compile(r"\bMagento_[A-Z][A-Za-z0-9]*/"),
        re.compile(r"/mage/"),
        re.compile(r"\bdata-mage-init\b"),
        # The static-asset path Luma and Hyvä themes share (Hyvä has none of the
        # others): Vendor/theme/locale, the version segment missing with static signing
        # off. Requiring the locale (en_US, zh_Hans_CN) or the locale-less "default"
        # keeps out other sites' frontend/ folders; many Hyvä homepages name only
        # default/ paths, or the locale without a trailing slash
        re.compile(
            r"/static/(?:version\d+/)?frontend/[\w-]+/[\w-]+/"
            r"(?:default/|[a-z]{2,3}(?:_[A-Za-z]+)+\b)"
        ),
    ),
    # Stencil themes and Catalyst (headless) storefronts both carry the platform meta
    "bigcommerce": (bigcommerce.platform_meta("stencil|catalyst"),),
    "squarespace": (re.compile(r"static1\.squarespace\.com", re.I),),
    # The theme's global JS object (1.7 and 8) and 1.6's cart token variable; on the
    # ground truth they matched all 15 PrestaShop homepages and no other class's
    "prestashop": (
        prestashop.PRESTASHOP_VAR,
        prestashop.STATIC_TOKEN_VAR,
    ),
    "wix": (
        re.compile(r"static\.parastorage\.com", re.I),
        # <meta name="generator" content="Wix.com Website Builder">, in either order
        re.compile(
            r"""<meta\b(?=[^>]*\sname\s*=\s*["']?generator\b)"""
            r"""(?=[^>]*\scontent\s*=\s*["']?Wix\.com Website Builder)""",
            re.I,
        ),
    ),
}
# Any page embedding a file hosted by the platform carries these, so they count only
# when no platform's markers matched. BigCommerce's comes first: in the ground-truth
# study no Shopify homepage had it, while BigCommerce ones had cdn.shopify.com
# (regalfish.co.uk), and a Shopify store has usually been found by /products.json
WEAK_BIGCOMMERCE = re.compile(r"cdn11\.bigcommerce\.com", re.I)
WEAK_SHOPIFY = re.compile(r"cdn\.shopify\.com", re.I)

# Statuses that refuse rather than answer, with any 5xx
_REFUSALS = frozenset({403, 407, 429})
# The platforms with an endpoint probe (step 3), by name; Shopify's was step 1, and
# BigCommerce, Squarespace and PrestaShop have markers only
_PROBED = {"woocommerce": "WooCommerce", "magento": "Magento", "wix": "Wix"}
# Each probe's path and whether its JSON answer confirms the platform
_PROBES: dict[str, tuple[str, Callable[[Any], bool]]] = {
    "woocommerce": (f"{woocommerce.API_PATH}?per_page=1", lambda d: isinstance(d, list)),
    "magento": (magento.STORE_CONFIG_PATH, magento.looks_like_magento),
    "wix": (wix.TOKENS_PATH, wix.looks_like_wix),
}
# Behind a refused, challenged or failed homepage, which shows no markers
_BLIND_PROBES = ("woocommerce", "magento", "wix")
# Behind an answering homepage without markers: every saved Wix homepage that
# answered had one, so a Wix probe there would cost each generic store a request
_MARKERLESS_PROBES = tuple(p for p in ORDER if p != "wix")
_NO_RESPONSE = "no response"
# The share of the store's remaining bail time /products.json gets alone; then the
# homepage is requested alongside it, so a store slow to answer it 404 (WordPress,
# say) can't use up detection's time before the homepage is read
_PRODUCTS_SHARE = 1 / 3
_NOT_CONFIRMED = "not confirmed"


class _CapExpired(Exception):  # noqa: N818 - control flow, not an error
    """A detection request ran past its share of the bail time."""

    def __init__(self, budget: float) -> None:
        super().__init__(f"no answer within {budget:.1f}s")
        self.budget = budget


def markers(text: str) -> list[str]:
    """The platforms whose homepage markers ``text`` carries, in ``ORDER``."""
    found = [p for p in ORDER if any(m.search(text) for m in MARKERS[p])]
    if found:
        return found
    if WEAK_BIGCOMMERCE.search(text):
        return ["bigcommerce"]
    if WEAK_SHOPIFY.search(text):
        return ["shopify"]
    return []


def _page_markers(response: Response | None) -> list[str]:
    """The platforms whose markers a homepage response carries; none for a challenge
    or an error page."""
    if response is None or not response.ok or is_challenge(response):
        return []
    return markers(response.text)


def _join(names: list[str]) -> str:
    """``names`` as "A", "A and B" or "A, B and C"."""
    return " and ".join(names) if len(names) < 3 else f"{', '.join(names[:-1])} and {names[-1]}"


def _refused(response: Response | None) -> bool:
    return response is None or response.status in _REFUSALS or response.status >= 500


def _outcome(response: Response | None) -> str | None:
    """What a request that settles nothing got, for ``StoreContext.detection_note``,
    or None for an answer."""
    if response is None:
        return "was disallowed by robots.txt"
    if response.status in _REFUSALS:
        return f"was refused ({response.status})"
    if response.status >= 500:
        return f"answered {response.status}"
    return None


class _Detection:
    """One store's detection; ``run()`` returns the platform, or None if it failed."""

    def __init__(self, ctx: StoreContext) -> None:
        self.ctx = ctx
        self.session = ctx.session
        self.products_stats = StoreStats()
        self.homepage_stats = StoreStats()
        # The counted requests in flight, whose counts join if detection is cancelled
        self.in_flight: list[StoreStats] = []
        self.answered = False  # /products.json got a response that wasn't a refusal
        # /products.json, while the homepage is requested alongside it
        self.pending: asyncio.Future[str | None] | None = None
        # The homepage got an HTTP error response, whose counts name the failure (a
        # 200 challenge page's don't: alone they would make the store "empty")
        self.homepage_failed = False
        self.products_switches = IdentitySwitches()
        self.homepage_switches = IdentitySwitches()
        # Facts about /products.json, which come first: the homepage may answer first
        self.products_facts: list[str] = []
        self.facts: list[str] = []
        self.inconclusive = False  # a request was refused, failed or ran out of time
        self.waiting_on: str | None = None
        self.probed: dict[str, list[str]] = {}  # probe names by outcome, until noted
        # The 2xx page /products.json ended on, past any redirect
        self.landed: Response | None = None

    def done_with(self, stats: StoreStats) -> None:
        """Take a request's stats out of ``in_flight``."""
        # By identity: StoreStats compare by value, so the probe's and the homepage's,
        # both still empty, are equal and list.remove would take the wrong one (#192)
        self.in_flight = [s for s in self.in_flight if s is not stats]

    def note(self, fact: str, *, inconclusive: bool = True) -> None:
        self.facts.append(fact)
        self.inconclusive = self.inconclusive or inconclusive

    def note_products(self, fact: str) -> None:
        self.products_facts.append(fact)
        self.inconclusive = True

    def summary(self) -> str | None:
        return "; ".join(self.products_facts + self.facts) or None

    def found(self, platform: str, source: str) -> str:
        self.ctx.detection = "detected"
        logger.info("Detected %s for %s (%s)", platform, self.ctx.url, source)
        return platform

    def not_detected(self) -> str:
        self.ctx.detection = "not_detected"
        if self.inconclusive:
            self.ctx.detection_note = self.summary()
        logger.info("No platform detected for %s; reading it as generic", self.ctx.url)
        return GENERIC

    def failed(self, why: str) -> None:
        """End detection without a verdict; ``ctx.detection`` stays "failed"."""
        logger.info("Couldn't detect the platform of %s: %s", self.ctx.url, why)
        self.ctx.detection_note = self.summary()
        self.session.stats.add(self.homepage_stats)
        if not self.homepage_failed:
            self.session.stats.add(self.products_stats)

    async def run(self) -> str | None:
        probe = asyncio.ensure_future(self.products())
        try:
            if await self.probe_answered(probe):
                return probe.result() or await self.homepage()
            logger.info("Detection: requesting %s/ alongside a slow /products.json", self.ctx.url)
            self.pending = probe
            return await self.homepage_alongside(probe)
        finally:
            probe.cancel()
            # Left behind once a verdict came without it, so its error is no one's
            probe.add_done_callback(lambda task: task.cancelled() or task.exception())

    async def homepage_alongside(self, probe: asyncio.Future[str | None]) -> str | None:
        """Steps 2 and 3, ended early when the slow /products.json answers Shopify
        first: a homepage that hangs then needn't hold up that verdict."""
        home = asyncio.ensure_future(self.homepage())
        try:
            await asyncio.wait({home, probe}, return_when=asyncio.FIRST_COMPLETED)
            if not home.done() and (platform := probe.result()) is not None:
                return platform
            return await home
        finally:
            if not home.done():
                home.cancel()
                # Its requests' cleanup counts what they got, for detect() to join
                await asyncio.wait({home})

    async def probe_answered(self, probe: asyncio.Future[str | None]) -> bool:
        """Wait for the /products.json probe; False once it has had, with --bail, its
        share of the store's remaining bail time, moved like the homepage's cap by
        waits excused from --bail."""
        left = self.session.bail_time_left()
        bail_at = self.session.bail_deadline
        if left is None or bail_at is None:
            await probe
            return True
        end = now() + left * _PRODUCTS_SHARE
        while not probe.done():
            remaining = end + (self.session.bail_deadline or bail_at) - bail_at - now()
            if remaining <= 0:
                return False
            await asyncio.wait({probe}, timeout=remaining)
        return True

    async def products_verdict(self, found: list[str]) -> str | None:
        """The pending /products.json probe's platform, once it ends; not waited for
        when the homepage markers ``found`` name one platform other than Shopify,
        which settles it."""
        if self.pending is None or (len(found) == 1 and found != ["shopify"]):
            return None
        self.waiting_on = "/products.json"
        platform = await self.pending
        self.pending = None
        return platform

    async def products(self) -> str | None:
        """Step 1: "shopify" if /products.json answers a products list, else None."""
        ctx = self.ctx
        if ctx.products:
            url = shopify.get_bulk_products_url(ctx.url)
        else:  # the collections-only adapter never pages products
            url = f"{ctx.url}/products.json?limit=1"
        self.in_flight.append(self.products_stats)
        self.waiting_on = "/products.json"
        try:
            response = await self.session.get(
                url,
                kind=DETECT_PRODUCTS,
                stats=self.products_stats,
                switches=self.products_switches,
            )
        except RequestFailed as exc:
            logger.info("Detection: %s failed: %s", url, exc)
            self.note_products("/products.json got no response")
            response = None
        else:
            if (outcome := _outcome(response)) is not None:
                self.note_products(f"/products.json {outcome}")
        self.done_with(self.products_stats)
        if self.waiting_on == "/products.json and the homepage":
            self.waiting_on = "the homepage"
        self.answered = not _refused(response)
        if response is None:
            return None
        if response.ok and not is_challenge(response):
            # Where a redirect took it, such as the homepage, which step 2 needn't fetch again
            self.landed = response
        # A 403 was never retried on a switched profile, so a Shopify adapter chosen
        # later fetches page 1 itself, as a pinned run would
        if ctx.products and response.status != 403:
            ctx.prefetch(url, response, self.products_stats)
        if response.ok and woocommerce._looks_like_shopify(response.json_or_none()):
            return self.found("shopify", "products.json")
        return None

    async def homepage(self) -> str | None:
        """Step 2, then step 3 when the markers don't settle it."""
        url = f"{self.ctx.url}/"
        alongside = self.pending is not None
        response, why, found = await self.fetch_marked(url)
        if (platform := await self.products_verdict(found)) is not None:
            return platform
        if alongside and self.retry_deferred(response):
            # The retry the first request ended without: it switched for it already
            response, why, found = await self.fetch_marked(url, attempt=1)
        if why is not None:
            return await self.no_homepage(why)
        if response is None:  # robots.txt disallows it
            self.note("the homepage was disallowed by robots.txt")
            return await self.refused_homepage(f"{url} skipped")
        self.homepage_failed = not response.ok
        status = response.status
        if is_challenge(response):
            self.note(f"the homepage answered a bot challenge ({status})")
        elif (outcome := _outcome(response)) is not None:
            self.note(f"the homepage {outcome}")
        elif not response.ok:
            self.note(f"the homepage answered {status}")
        # Before the statuses that end detection: a challenge page may come as a 429 or 503
        if status == 403 or is_challenge(response):
            if response.ok:
                # Counted as the 403 it means, which diagnose() reads as forbidden: with
                # only 2xx counts, a failed detection would make the store "empty"
                counts = self.homepage_stats.by_status
                counts[status] -= 1
                counts[403] += 1
                self.homepage_stats.by_status = +counts
            return await self.refused_homepage(f"{url} refused ({status})")
        if _refused(response):
            return self.failed(f"{url} returned {status}")
        self.ctx.prefetch(url, response, self.homepage_stats)
        if response.ok and not found:
            self.note("the homepage had no platform markers", inconclusive=False)
        return await self.read_markers(found)

    async def fetch_marked(
        self, url: str, attempt: int = 0
    ) -> tuple[Response | None, str | None, list[str]]:
        """``fetch_homepage`` and the platforms the response's markers name."""
        response, why = await self.fetch_homepage(url, attempt)
        return response, why, _page_markers(response) if why is None else []

    def retry_deferred(self, response: Response | None) -> bool:
        """Whether a homepage requested alongside /products.json, which settled
        nothing, gets the retry of a rate limit it was left without
        (DETECT_HOMEPAGE_ALONGSIDE): one it would otherwise have had."""
        if response is None or response.status not in RATE_LIMIT_STATUSES:
            return False
        if is_challenge(response):
            return False
        retry = self.session.retry
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        # No cap: a rate limit's Retry-After wait is excused from --bail
        return retry.should_retry_status(response.status, 0) and not retry.retry_after_too_long(
            retry_after, None
        )

    async def get_within(self, share: float, url: str, **kwargs: Any) -> Response | None:
        """``session.get`` capped, with --bail, at ``share`` of the store's remaining
        bail time; raises _CapExpired when the cap ends it."""
        left = self.session.bail_time_left()
        budget = None if left is None else left * share
        deadline = asyncio.timeout(None)
        loop = asyncio.get_running_loop()
        bail_at = self.session.bail_deadline
        cap = None if budget is None else loop.time() + budget
        timer: asyncio.TimerHandle | None = None

        def expire() -> None:
            nonlocal timer
            assert cap is not None and bail_at is not None
            # A Retry-After wait excused from --bail moves the bail deadline; the cap
            # moves with it, or the retry that wait is for is cut short
            end = cap + (self.session.bail_deadline or bail_at) - bail_at
            if loop.time() < end:
                timer = loop.call_at(end, expire)
            else:
                deadline.reschedule(loop.time())

        try:
            async with deadline:
                if cap is not None:
                    timer = loop.call_at(cap, expire)
                try:
                    return await self.session.get(url, **kwargs)
                finally:
                    if timer is not None:
                        timer.cancel()
        except TimeoutError:
            if not deadline.expired():
                raise
            assert budget is not None
            raise _CapExpired(budget) from None

    async def fetch_homepage(
        self, url: str, attempt: int = 0
    ) -> tuple[Response | None, str | None]:
        """The homepage's response, or why there is none when it failed or ran past
        its time cap: with --bail, half the store's remaining bail time, since a slow
        homepage leaves the JSON endpoints time to answer. A response /products.json
        was redirected to is reused rather than fetched again. ``attempt``: retries
        already spent, see ``StoreSession.get``."""
        known = None
        if self.landed is not None:
            known = {canonicalize_url(self.landed.url): self.landed}
        self.in_flight.append(self.homepage_stats)
        self.waiting_on = (
            "the homepage" if self.pending is None else "/products.json and the homepage"
        )
        try:
            kind = DETECT_HOMEPAGE if self.pending is None else DETECT_HOMEPAGE_ALONGSIDE
            response = await self.get_within(
                0.5,
                url,
                kind=kind,
                stats=self.homepage_stats,
                known=known,
                attempt=attempt,
                switches=self.homepage_switches,
            )
        except _CapExpired as exc:
            response, why = None, f"no answer from {url} within {exc.budget:.1f}s"
            self.note(
                f"the homepage didn't answer within {exc.budget:.1f}s "
                "(half the remaining bail time)"
            )
        except RequestFailed as exc:
            response, why = None, f"{url} failed: {exc}"
            self.note("the homepage got no response")
        else:
            why = None
            if response is not None and response is self.landed:
                # Counted for the homepage too, as its own request would have been: only
                # one of the two joins the store's (the adapter takes one prefetch)
                self.homepage_stats.responses += 1
                self.homepage_stats.by_status[response.status] += 1
        # Not in a finally: a cancellation leaves it in, for detect() to join
        self.done_with(self.homepage_stats)
        return response, why

    async def refused_homepage(self, why: str) -> str | None:
        """A 403, challenge page or robots.txt disallow: stores that refuse only HTML
        pages often answer their JSON APIs, so probe those when /products.json
        answered."""
        if not self.answered:
            return self.failed(why)
        self.restore_identity()
        platform = await self.probe(_BLIND_PROBES)
        if platform is None:
            return self.failed(f"{why} and no endpoint confirmed a platform")
        return platform

    async def read_markers(self, matched: list[str]) -> str:
        """The platform the homepage markers name, probing when they don't settle it."""
        if len(matched) == 1:
            return self.found(matched[0], "homepage markers")
        if not matched:
            return await self.probe(_MARKERLESS_PROBES) or self.not_detected()
        if (platform := await self.probe(matched)) is not None:
            return platform
        logger.info("%s has markers of %s; trying %s", self.ctx.url, ", ".join(matched), matched[0])
        return self.found(matched[0], "homepage markers")

    async def no_homepage(self, why: str) -> str | None:
        """The homepage failed or ran past its time cap: nothing refused if
        /products.json answered, so probe and fall back to generic."""
        logger.info("Detection: %s", why)
        if not self.answered:
            return self.failed(why)
        self.restore_identity()
        return await self.probe(_BLIND_PROBES) or self.not_detected()

    def restore_identity(self) -> None:
        """Undo the homepage's profile and proxy switches: a store that refuses its HTML
        pages on every profile or proxy may answer its JSON APIs on the first, as a
        pinned run sends. Changes the /products.json probe made or adopted in the
        meantime are kept (called only after ``products_verdict`` has awaited the probe).
        Benched proxies stay benched, and switches stay counted."""
        assert self.pending is None or self.pending.done()
        self._restore_profile()
        self._restore_proxy()

    def _restore_profile(self) -> None:
        # Roll back to the earliest pre-mutation state the homepage took after the
        # probe's last profile change, skipping any profile the probe itself refused.
        home, probe = self.homepage_switches, self.products_switches
        for step, snapshot in home.profile_snapshots:
            if (
                step > probe.last_profile_step
                and snapshot.current.name not in probe.profile_refused
            ):
                self.session.identity.restore(snapshot)
                for ans_step, identity in probe.profile_answered:
                    if ans_step >= step:
                        self.session.identity.answered(identity)
                return

    def _restore_proxy(self) -> None:
        proxy = self.session.proxy
        if proxy is None:
            return
        home, probe = self.homepage_switches, self.products_switches
        for step, snapshot in home.proxy_snapshots:
            if step > probe.last_proxy_step and snapshot.current not in probe.proxy_refused:
                proxy.restore(snapshot)
                for ans_step, route in probe.proxy_answered:
                    if ans_step >= step:
                        proxy.answered(route)
                return

    async def probe(self, candidates: tuple[str, ...] | list[str]) -> str | None:
        """Step 3: the first candidate an endpoint confirms, else None."""
        for platform in candidates:
            if platform not in _PROBED:
                continue
            outcome = await self.confirms(platform)
            if outcome is None:
                self.probed.clear()
                return self.found(platform, "endpoint probe")
            self.probed.setdefault(outcome, []).append(_PROBED[platform])
        self.note_probes()
        return None

    def note_probes(self) -> None:
        """Note the probes' outcomes, those that got the same one together."""
        for outcome, names in self.probed.items():
            probes = f"the {_join(names)} probe{'s' if len(names) > 1 else ''}"
            if outcome == _NOT_CONFIRMED:
                self.note(f"{probes} confirmed nothing", inconclusive=False)
            elif outcome == _NO_RESPONSE:
                self.note(f"{probes} got no response")
            else:
                plural = len(names) > 1 and outcome.startswith("was ")
                self.note(f"{probes} {'were ' + outcome[4:] if plural else outcome}")
        self.probed.clear()

    async def confirms(self, platform: str) -> str | None:
        """None if the platform's endpoint answers like it, else what it got (see
        ``_outcome``, or ``_NO_RESPONSE``, ``_NOT_CONFIRMED``)."""
        path, looks_right = _PROBES[platform]
        self.waiting_on = f"the {_PROBED[platform]} probe"
        try:
            # Uncounted, an optional check outside any pinned run's diagnosis, but a 429
            # that ends it counts toward rate_limits, as a PROBE's does: its host pause
            # holds up the store
            response = await self.session.get(f"{self.ctx.url}{path}", kind=DETECT_PROBE)
        except RequestFailed:
            return _NO_RESPONSE
        if (outcome := _outcome(response)) is not None:
            return outcome
        assert response is not None
        if response.ok and looks_right(response.json_or_none()):
            return None
        return _NOT_CONFIRMED


async def detect(ctx: StoreContext) -> str | None:
    """The platform to read the store with, or None if detection failed.

    Sets ``ctx.detection`` to "detected" or "not_detected" on a verdict (the runner
    has already set "failed"). Counts join the store's like this: a reused response's
    when its adapter takes it (``StoreContext.take_prefetched``); on a failed
    verdict, the homepage's, and the /products.json probe's unless the homepage got an
    HTTP error response; when detection is cancelled or raises, only the counted requests in
    flight's. An uncounted endpoint probe joins only a 429 that ended it, as
    ``rate_limits``.

    Without a verdict, or with a generic one after a request was refused, failed or
    ran out of time, ``ctx.detection_note`` says what detection saw.
    """
    detection = _Detection(ctx)
    try:
        return await detection.run()
    except BaseException:
        for stats in detection.in_flight:
            ctx.session.stats.add(stats)
        detection.note_probes()
        if detection.waiting_on is not None:
            detection.facts.append(f"cut short waiting on {detection.waiting_on}")
        ctx.detection_note = detection.summary()
        raise
