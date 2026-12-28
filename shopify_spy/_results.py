"""Per-store and per-run outcomes."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from shopify_spy._policy import challenge_name

if TYPE_CHECKING:
    from shopify_spy._session import StoreStats


class StoreStatus(StrEnum):
    """Why a store ended the way it did. New values may be added in future versions."""

    ok = "ok"  # finished with items
    partial = "partial"  # items, then ended by an error
    empty = "empty"  # finished cleanly with no items
    timed_out = "timed_out"  # bail fired before the first item
    forbidden = "forbidden"  # HTTP 403 after retries
    not_found = "not_found"  # HTTP 404 on the platform endpoint and fallback
    robots_blocked = "robots_blocked"  # robots.txt disallowed the needed URLs
    rate_limited = "rate_limited"  # HTTP 429 or 430 after retries
    unavailable = "unavailable"  # HTTP 5xx after retries (outage, maintenance)
    tls_error = "tls_error"  # certificate verification failed
    no_response = "no_response"  # DNS or connection failures, or a proxy that refused (407)
    error = "error"  # unexpected exception while scraping this store
    stopped = "stopped"  # closed or shut down before it produced anything

    @property
    def is_failure(self) -> bool:
        """True for statuses that mean the store didn't produce its data.

        ``partial`` isn't a failure by default; ``strict=True`` counts it.
        """
        return self not in (
            StoreStatus.ok,
            StoreStatus.partial,
            StoreStatus.empty,
            StoreStatus.stopped,
        )

    @property
    def label(self) -> str:
        """The status string used in CLI summaries and status files."""
        return _LABELS[self]


NOT_DETECTED_HINT = "no platform detected; read as a generic store"

_PLATFORM_NAMES = {
    "auto": "automatic detection",
    "shopify": "Shopify",
    "woocommerce": "WooCommerce",
    "magento": "Magento",
    "generic": "the generic platform",
    "bigcommerce": "BigCommerce",
    "squarespace": "Squarespace",
    "prestashop": "PrestaShop",
    "wix": "Wix",
}

_LABELS = {
    StoreStatus.ok: "ok",
    StoreStatus.partial: "ok",
    StoreStatus.empty: "0 items",
    StoreStatus.timed_out: "timed out",
    StoreStatus.forbidden: "403 Forbidden",
    StoreStatus.not_found: "404 Not Found",
    StoreStatus.robots_blocked: "blocked by robots.txt",
    StoreStatus.rate_limited: "rate limited (429)",
    StoreStatus.unavailable: "unavailable (5xx)",
    StoreStatus.tls_error: "TLS error",
    StoreStatus.no_response: "no response",
    StoreStatus.error: "failed",
    StoreStatus.stopped: "stopped",
}


@dataclass(frozen=True)
class StoreResult:
    """What happened to one store.

    ``complete`` is False when the store stopped early: item limit, bail, shutdown,
    close, or an error (``finish_reason`` says which), when part of its catalog
    couldn't be read, or when its status is a failure. ``stop_note`` says why part
    of the catalog couldn't be read, on a complete store too (a known gap such as
    listed product pages that answered 404). PrestaShop stores, Shopify stores not
    read from their product pages and Squarespace collection pages don't set it, so a
    partial store can have none.
    """

    input_url: str  # as given
    url: str  # normalized store URL
    store: str  # host
    # The adapter that ran, or "auto" when detection reached no verdict
    platform: str
    items: int
    status: StoreStatus
    complete: bool
    finish_reason: str  # finished, item_limit, bail, shutdown, closed, error
    # Set when the store looks like another platform, or "generic" when the platform
    # is right but its catalog API can't read the store: a BigCommerce Catalyst store with
    # the platform given (under "auto" it is read as generic), or a Wix site without the
    # Stores app
    suggested_platform: str | None = None
    # Where products came from when not the platform's usual source: the host whose
    # bulk products a Shopify store's 404ing /products.json was read from, e.g.
    # "acme.myshopify.com" for a headless store, or "product pages" for a PrestaShop
    # store read from its product pages rather than its category listings, a Wix
    # store whose catalog API gave none, a Magento store whose storefront GraphQL
    # query couldn't be used, or a headless Shopify store whose product .json URLs
    # answered 404
    products_from: str | None = None
    # robots.txt disallowed the GraphQL query URL but not /graphql itself, as rules
    # against query strings (``Disallow: /*?``) do
    query_disallowed: bool = False
    responses_by_status: dict[int, int] = field(default_factory=dict)
    robots_disallowed: int = 0
    # Requests that ended on a 429 or 430, of any kind but images (robots.txt's too)
    rate_limited_requests: int = 0
    images_failed: int = 0
    # Browser profile switches after a 403 or 429
    identity_changes: int = 0
    # With a proxy list (proxies=), the scheme://host:port of the proxy the store last
    # used, without credentials or session id; None without a list, --proxy included
    proxy: str | None = None
    # The 1-based line of that proxy in the file or list, blank and comment lines
    # counted, so it can be found when several lines share a host
    proxy_line: int | None = None
    # Proxy or gateway-session switches from the list, after a refusal or a bench
    proxy_changes: int = 0
    errors: list[str] = field(default_factory=list)
    duration: float = 0.0
    # Requests went through a proxy (proxy=, proxies= or the environment)
    via_proxy: bool = False
    # Origins whose robots.txt couldn't be fetched (no answer, or a 5xx, 429 or 430 with
    # no rules in its body), so their rules weren't applied
    robots_unreachable: list[str] = field(default_factory=list)
    # With platform "auto": "detected", "not_detected" (read as generic) or "failed"
    # (no verdict: detection was refused, failed or stopped, and the status says why);
    # None when the platform was given
    detection: str | None = None
    # With "failed", what detection saw before it ended without a verdict, such as "the
    # homepage had no platform markers; the WooCommerce probe was refused (403)"; with
    # "not_detected", what it couldn't check (a refused or unanswered request); with
    # "detected", why a BigCommerce store was read as generic (no Storefront API token on
    # its homepage); else None
    detection_note: str | None = None
    # With platform "auto", the seconds detection took when it ended on its own (with a
    # verdict or a failure), else None. It doesn't count against the chosen adapter's
    # bail, which starts over when detection ends
    detection_seconds: float | None = None
    # Why part of the catalog couldn't be read, "; "-joined: a pager or listing that
    # stopped early ("stopped at <url> page 2: status 500"), lost details ("3 of 40
    # variations kept only their ID and attributes ..."), listed product pages that gave
    # no item, or a generic store's "stopped after 100 pages without a new product; 40
    # listed pages unread". It can sit on a complete store, explaining a known gap; None
    # when nothing is known missing
    stop_note: str | None = None
    # The kind of bot-check page the store answered with: "perimeterx" for a
    # PerimeterX block page; for Cloudflare, the challenge script's "non-interactive",
    # "managed" or "interactive", "turnstile" for a page embedding a Turnstile widget,
    # or "unknown"; None without one
    challenge: str | None = None
    # Only detection's homepage request got the challenge
    challenged_homepage_only: bool = False

    @property
    def failed(self) -> bool:
        return self.status.is_failure

    @property
    def hint(self) -> str | None:
        """Readable advice, e.g. "looks like WooCommerce; use the woocommerce platform"."""
        return self._summary_hint(reason_shown=False)

    def _summary_hint(self, *, reason_shown: bool) -> str | None:
        """Omit the generic fallback reason only if the summary already printed it."""
        if self.suggested_platform == "generic":
            # Set by an adapter that found the platform right but its catalog API
            # unreadable, such as a BigCommerce Catalyst storefront
            name = _PLATFORM_NAMES.get(self.platform, self.platform)
            return (
                f"{name}'s catalog API can't be read on this store; use the generic "
                "platform, which reads product pages"
            )
        if self.suggested_platform is not None:
            name = _PLATFORM_NAMES.get(self.suggested_platform, self.suggested_platform)
            return f"looks like {name}; use the {self.suggested_platform} platform"
        # Otherwise a bad proxy reads as every store being down
        if self.via_proxy and self.status in (StoreStatus.no_response, StoreStatus.tls_error):
            if self.responses_by_status.get(407):
                advice = "the proxy refused its credentials (407); check the proxy URL"
            else:
                advice = "requests went through a proxy; check that it is reachable"
            return advice if reason_shown else _with_generic_reason(self, advice)
        if self.query_disallowed and self.status == StoreStatus.robots_blocked:
            return (
                "the store's robots.txt disallows URLs with query strings, which covers "
                "the GraphQL query, so its catalog can't be read with robots.txt obeyed"
            )
        if (source := self._products_from_hint()) is not None:
            return source
        # Detection got past a challenge only its homepage request got, so it didn't
        # fail the store
        got_past = self.challenged_homepage_only and self.detection != "failed"
        if self.challenge is not None and self.failed and not got_past:
            advice = challenge_hint(self)
            return advice if reason_shown else _with_generic_reason(self, advice)
        if reason_shown and read_as_generic(self):
            return self.stop_note
        return fallback_hint(self)

    def _products_from_hint(self) -> str | None:
        """The hint naming where products came from, when not the usual source."""
        if self.products_from is None:
            return None
        if self.platform == "shopify" and self.products_from != "product pages":
            return (
                f"products came from {self.products_from}; "
                "the store's own /products.json was not found"
            )
        if self.stop_note is not None:
            return None
        return _PRODUCT_PAGES_HINTS.get(self.platform)


# The hint for a store whose products came from product pages, by platform; Wix's
# gets none. A stop note takes its place, since the summary already shows "(from
# product pages)" and the note says what part of the catalog couldn't be read
_PRODUCT_PAGES_HINTS = {
    "prestashop": "products came from product pages, not the category listings",
    "magento": "products came from product pages, not the storefront GraphQL API",
    "shopify": (
        "products came from product pages; the store's product .json URLs answered 404 or 410"
    ),
}


def read_as_generic(store: StoreResult) -> bool:
    """Whether a store with a detected platform was read as generic (a BigCommerce
    homepage without a token); ``detection_note`` then names the platform and why."""
    return (
        store.detection == "detected"
        and store.platform == "generic"
        and store.detection_note is not None
    )


def _generic_reason(store: StoreResult) -> str:
    return f"{store.detection_note}; read as a generic store"


def _with_generic_reason(store: StoreResult, advice: str) -> str:
    """``advice``, then why the store was read as generic when its platform was detected."""
    return f"{advice}; {_generic_reason(store)}" if read_as_generic(store) else advice


def fallback_hint(store: StoreResult) -> str | None:
    """The hint when no earlier rule applies: the detection hint or the stop note.

    A ``not_detected`` hint gets the stop note appended, since under the default
    ``auto`` it answers for every generic store with no items, so a generic store's
    note would otherwise never show. So does the hint of a detected store read as
    generic, which it always has.
    """
    detected = detection_hint(store)
    generic = store.detection == "not_detected" or read_as_generic(store)
    if detected and store.stop_note and generic:
        return f"{detected}; {store.stop_note}"
    return detected or store.stop_note


def challenge_hint(store: StoreResult) -> str:
    """The hint for a store that failed on a challenge: its kind, that only a browser
    passes it, and what works without one."""
    name = challenge_name(store.challenge)
    lead = f"the store answered with {name}, which needs a browser to pass"
    # Naming the platform skips the homepage, so only then is that the way past it
    if store.challenged_homepage_only and (detection := detection_hint(store)) is not None:
        return f"{lead}; {detection}"
    return f"{lead}; requests from a different network or proxy may get a different answer"


def detection_hint(store: StoreResult) -> str | None:
    """The hint about the store's platform detection: none once a generic store has
    items and didn't fail, once a detected one has items or didn't fail, or after a
    shutdown, which isn't the store's doing. A detected store read as generic always
    has one, since it says how the store was read rather than why it failed."""
    stopped = store.finish_reason in ("shutdown", "closed")
    if read_as_generic(store):
        reason = _generic_reason(store)
        took = store.detection_seconds
        after = "" if took is None else f" after {took:.1f}s of detection"
        if store.finish_reason == "bail" and store.items == 0:
            return f"{reason}{after}, then scraping found no item within bail; raise bail"
        if store.failed and store.items == 0 and not stopped:
            # Weak markers can take another platform's store for BigCommerce
            return f"{reason}{after}; name the store's platform if the detection is wrong"
        return reason
    note = f" ({store.detection_note})" if store.detection_note else ""
    bail = store.finish_reason == "bail"
    took = "" if store.detection_seconds is None else f" in {store.detection_seconds:.1f}s"
    if store.detection == "failed" and not stopped:
        if bail:
            lead = "platform detection didn't finish within bail"
        else:
            lead = "platform detection reached no verdict"
        return f"{lead}{note}; name the store's platform to skip detection"
    if store.detection == "not_detected" and (store.failed or store.items == 0) and not stopped:
        if bail:
            return (
                f"no platform detected{took}; read as a generic store{note}, then "
                "scraping found no item within bail; raise bail, or name its platform "
                "if you know it"
            )
        if note:
            return f"{NOT_DETECTED_HINT}{note}; name its platform if you know it"
        return NOT_DETECTED_HINT
    if store.detection == "detected" and store.failed and store.items == 0 and not stopped:
        name = _PLATFORM_NAMES.get(store.platform, store.platform)
        lead = f"platform detection chose {name}{took}"
        if bail:
            return (
                f"{lead}, then scraping found no item within bail; raise bail, or name "
                "the store's platform to skip detection"
            )
        return f"{lead}; name the store's platform if that's wrong"
    return None


@dataclass(frozen=True)
class RunResult:
    """Outcome of a whole run. ``items`` is filled only by ``collect()``/``await``."""

    stores: list[StoreResult]
    finish_reason: str
    items: list[dict[str, Any]] = field(default_factory=list)
    duration: float = 0.0

    @property
    def ok(self) -> list[StoreResult]:
        """Stores that didn't fail (including empty and partial ones)."""
        return [s for s in self.stores if not s.failed]

    @property
    def failed(self) -> list[StoreResult]:
        """Stores whose status is a failure (see ``StoreStatus.is_failure``)."""
        return [s for s in self.stores if s.failed]

    @property
    def total_items(self) -> int:
        """Items produced by all stores."""
        return sum(s.items for s in self.stores)

    def failures(self, strict: bool = False) -> list[StoreResult]:
        """Failed stores; with ``strict=True`` partial stores count too."""
        return [s for s in self.stores if s.failed or (strict and s.status == StoreStatus.partial)]

    def raise_for_status(self, strict: bool = False) -> None:
        """Raise ScrapeFailed if every store failed (with strict=True: if any did)."""
        failed = self.failures(strict)
        if failed and (strict or len(failed) == len(self.stores)):
            raise ScrapeFailed(self, failed)


class ScrapeFailed(Exception):
    """Raised when stores failed; ``result`` holds the full RunResult."""

    def __init__(self, result: RunResult, failed: list[StoreResult] | None = None) -> None:
        self.result = result
        self.failed_stores = failed if failed is not None else result.failed
        lines = [f"{len(self.failed_stores)} of {len(result.stores)} store(s) failed:"]
        for s in self.failed_stores:
            line = f"  {s.input_url}: {s.status.value}"
            if s.hint:
                line += f" ({s.hint})"
            lines.append(line)
        if not result.stores:
            lines = ["no stores were scraped"]
        super().__init__("\n".join(lines))


def diagnose(
    *,
    items: int,
    errored: bool,
    truncated: bool,
    finish_reason: str,
    stats: StoreStats,
) -> StoreStatus:
    """Decide a store's status. Keeps the Scrapy-era CLI's diagnosis order.

    Blocking causes only count if the store never got a 2xx: a 403 recovered by a UA
    swap, or the products.json 404 that triggers the sitemap fallback, isn't why a
    store that also got a 2xx came up empty. A refusal (robots.txt, 403) wins over a
    rate limit (429 or 430), that over a bot-check page under another status (which
    isn't a 2xx), and that over a 404, which may only be a fallback's (a rate-limited
    products.json falls back to the sitemap). 5xx errors count last. A rate limit counts
    only if retries didn't get past it (``stats.rate_limits``, which includes
    robots.txt, probe and fallback requests): then a store that ran out of time with no
    items is rate limited too.
    """
    if errored:
        return StoreStatus.error
    if items > 0:
        return StoreStatus.partial if truncated else StoreStatus.ok
    # Stopped by the caller, maybe mid-retry: a 429, 430 or 5xx then isn't the store's last word
    stopped = finish_reason in ("closed", "shutdown")
    if stats.successes == 0 and (blocked := _blocking_cause(stats, stopped)) is not None:
        return blocked
    if finish_reason == "bail":
        # Retries and host pauses after a rate limit use up --bail, even with some 2xx
        return StoreStatus.rate_limited if stats.rate_limits > 0 else StoreStatus.timed_out
    if stopped:
        # Stopped by the caller (break, close(), Ctrl-C), possibly before it started
        return StoreStatus.stopped
    if stats.responses == 0:
        return StoreStatus.tls_error if stats.tls_errors > 0 else StoreStatus.no_response
    return StoreStatus.empty


def _blocking_cause(stats: StoreStats, stopped: bool) -> StoreStatus | None:
    """The status for what kept a store without a 2xx from answering, in diagnose()'s
    order; None if nothing did. ``stopped``: the caller stopped the store."""
    # 407 comes from the proxy, so nothing reached the store
    if stats.by_status[407] > 0:
        return StoreStatus.no_response
    if stats.robots_disallowed > 0:
        return StoreStatus.robots_blocked
    if stats.by_status[403] > 0:
        return StoreStatus.forbidden
    if stats.rate_limits > 0 and not stopped:
        return StoreStatus.rate_limited
    # A bot-check page refuses whatever its status (a PerimeterX 307, say)
    if stats.challenged > 0:
        return StoreStatus.forbidden
    if stats.by_status[404] > 0:
        return StoreStatus.not_found
    if any(code >= 500 for code in stats.by_status) and not stopped:
        return StoreStatus.unavailable
    return None


def run_finish_reason(stores: list[StoreResult]) -> str:
    """Overall finish reason, in the CLI's priority order.

    Unlike the Scrapy CLI, "item_limit" means some store actually hit its limit, not
    that the run's total reached the per-store limit.
    """
    if any(s.finish_reason == "error" for s in stores):
        return "crawler_failed"
    reasons = [s.finish_reason for s in stores]
    if "bail" in reasons:
        return "bail"
    if "item_limit" in reasons:
        return "item_limit"
    if all(r == "finished" for r in reasons):
        return "finished"
    return next((r for r in reasons if r != "finished"), reasons[0] if reasons else "finished")
