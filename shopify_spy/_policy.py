"""Politeness and resilience policies: throttling, retries, robots.txt, identities."""

from __future__ import annotations

import asyncio
import email.utils
import math
import random
import re
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field

from protego import Protego

from shopify_spy._fetch import IMPERSONATE_PROFILES, FetcherCapabilities, Identity, Response

# Headers Scrapy sends by default; kept so servers see the same requests as before
DEFAULT_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en",
}

# Product token whose robots.txt group always applies, whatever user agent is sent
# (falls back to "*"); a custom user agent's group applies too (#80)
ROBOTS_TOKEN = "shopify-spy"

# The statuses that are themselves a rate limit (430 is Shopify's)
TOO_MANY_REQUESTS_STATUSES = frozenset({429, 430})
RETRY_STATUSES = frozenset({500, 502, 503, 504, 522, 524, 408, 403}) | TOO_MANY_REQUESTS_STATUSES
RETRY_MAX_DELAY = 60.0  # longest wait before a retry; a longer Retry-After pauses the host instead
# Not 430: it can be a security rejection, which a new identity mustn't answer. A
# bot-check page still moves the store to another proxy, whatever its status
ROTATE_ON_STATUSES = frozenset({403, 429})
# "Slow down" responses: they pause the host and raise its delay floor (HostSlot.pause).
# Not 403, which usually means a block
RATE_LIMIT_STATUSES = TOO_MANY_REQUESTS_STATUSES | {503}
# Cloudflare marks its challenge responses with this header; older challenge pages
# only have the interstitial's title, which on a status other than a refusal also
# needs the challenge script, so an ordinary page that happens to use the title isn't one
_CHALLENGE_TITLE = b"<title>Just a moment...</title>"
_CHALLENGE_SCRIPT = b"/cdn-cgi/challenge-platform/"
# PerimeterX (HUMAN) serves its block page under any status, a 307 with no Location
# included (#186): its title, with its captcha script or app id
_PERIMETERX_TITLE = re.compile(rb"<title>\s*Access to this page has been denied", re.I)
_PERIMETERX_MARKERS = (b"/px/captcha", b"px-captcha", b"_pxAppId", b"captcha.px-cdn.net")


def _perimeterx(head: bytes) -> bool:
    return _PERIMETERX_TITLE.search(head) is not None and any(
        marker in head for marker in _PERIMETERX_MARKERS
    )


def is_challenge(response: Response) -> bool:
    """Whether a response is a bot-check page (a Cloudflare challenge or a PerimeterX
    block page), which only a real browser that runs its script can pass: no retry or
    identity change gets past it."""
    if response.headers.get("cf-mitigated", "").strip().lower() == "challenge":
        return True
    head = response.body[:65536]
    if _perimeterx(head):
        return True
    if _CHALLENGE_TITLE not in head:
        return False
    return response.status in (403, 429, 503) or _CHALLENGE_SCRIPT in head


def is_normal_answer(status: int, challenge: bool) -> bool:
    """Whether the host served the request: a status below 400 or a 404, and not a
    bot-check page (``challenge``), which isn't normal under any status."""
    return not challenge and (status < 400 or status == 404)


# The markers Scrapling's _detect_cloudflare checks
# (https://github.com/D4Vinci/Scrapling, scrapling/engines/_browsers/_base.py,
# BSD-3-Clause): the challenge script's cType option, else a Turnstile widget's script
_CHALLENGE_TYPE = re.compile(rb"""\bcType\s*:\s*['"](non-interactive|managed|interactive)['"]""")
_TURNSTILE_SCRIPT = re.compile(
    rb"""<script\b[^>]*\bsrc\s*=\s*['"][^'"]*challenges\.cloudflare\.com/turnstile/v""", re.I
)


def challenge_kind(response: Response) -> str | None:
    """The kind of bot-check page a response is, for a store's hint:
    ``"perimeterx"`` for a PerimeterX block page; for Cloudflare, the challenge
    script's ``"non-interactive"``, ``"managed"`` or ``"interactive"``,
    ``"turnstile"`` for a page embedding a Turnstile widget, or ``"unknown"`` for a
    challenge whose page names neither; None for anything else.

    Only a challenge or a 403 is read, so a normal page with a Turnstile form (a
    contact page, say) isn't one.
    """
    challenge = is_challenge(response)
    if not challenge and response.status != 403:
        return None
    if challenge and _perimeterx(response.body[:65536]):
        return "perimeterx"
    if (m := _CHALLENGE_TYPE.search(response.body)) is not None:
        return m.group(1).decode()
    if _TURNSTILE_SCRIPT.search(response.body):
        return "turnstile"
    return "unknown" if challenge else None


_CHALLENGE_NAMES = {
    "non-interactive": "a Cloudflare non-interactive challenge",
    "managed": "a Cloudflare managed challenge",
    "interactive": "a Cloudflare interactive challenge",
    "turnstile": "a page with a Cloudflare Turnstile challenge",
    "perimeterx": "a PerimeterX bot-check page",
}


def challenge_name(kind: str | None) -> str:
    """A ``challenge_kind`` in words, such as "a Cloudflare managed challenge"."""
    return _CHALLENGE_NAMES.get(kind or "", "a Cloudflare challenge")


def now() -> float:
    """The running loop's clock (excludes paused time under the sync API)."""
    return asyncio.get_running_loop().time()


@dataclass
class ThrottleSettings:
    enabled: bool = True
    start_delay: float = 1.0
    max_delay: float = 60.0
    # Minimum gaps between request starts while enabled (pages and API, images)
    min_delay: float = 1.0
    image_delay: float = 0.25
    jitter: float = 0.5  # spread of the spacing between request starts, 0 to 1
    target_concurrency: float = 1.0


class HostSlot:
    """Per-host concurrency and AutoThrottle state.

    The throttle algorithm is adapted from Scrapy's AutoThrottle extension and
    download slots (https://github.com/scrapy/scrapy, BSD-3-Clause). Unlike Scrapy's,
    where only a 200 lowers the delay, any normal answer does (``adjust``).

    One request leaves the slot per gate pass. While throttling is enabled, passes are
    spaced since the previous request by the larger of the delay and the minimum gap
    times ``uniform(low, 1 + jitter)``, where ``low`` is the larger of ``1 - jitter``
    and the minimum gap divided by that pace (``jitter`` defaults to 0.5). The minimum
    gap is the larger of robots.txt Crawl-delay and ``min_delay`` (``image_delay`` for an
    image download); it floors the spacing, not the adaptive delay. Without throttling,
    only the Crawl-delay spaces requests, unjittered.

    A rate limit doubles a delay floor (the multiplicative decrease of TCP congestion
    control). The floor then falls geometrically with the time the host spends
    answering normally, however many requests that takes: it is back at the refused
    pace after ``RECOVERY_TIME`` and halves every ``RECOVERY_TIME`` after that, until
    the host pushes back again. Once slowed, the host only doubles again after it has
    answered normally a request sent at the slower rate: refusals before that come from
    requests sent at the old rate or from a cooldown that refuses everything for a
    while, and waiting is the answer to both. Recovery starts at that answer too.
    Answers to requests sent before the slowdown don't count either way.
    """

    # Seconds of normal answers before a slowed host is back at the pace it was refused
    # at, and for each halving of the floor after that
    RECOVERY_TIME = 180.0
    MAX_RECOVERY_STEP = 60.0  # the most recovery one answer can credit, in seconds
    # Stands in for a refused pace near 0, which a geometric fall never reaches
    MIN_REFUSED_PACE = 0.05
    MIN_RATE_LIMITED_DELAY = 1.0  # a rate limit slows the host to at least this

    def __init__(self, concurrency: int, throttle: ThrottleSettings) -> None:
        self.semaphore = asyncio.Semaphore(concurrency)
        self.throttle = throttle
        self.crawl_delay = 0.0  # robots.txt Crawl-delay, applied even without throttling
        self.delay = (
            min(max(throttle.start_delay, 0.0), throttle.max_delay) if throttle.enabled else 0.0
        )
        self.floor = 0.0  # raised by pause(); adjust() never goes below it
        self._slowed_floor = 0.0  # the floor pause() last set
        self._refused_pace = 0.0  # the pace that was refused then
        # The delay before the last answer, if a rate limit (a slow 503 raises it)
        self._refused_delay: float | None = None
        self._recovered = 0.0  # seconds of recovery credited since
        # The last outcome recovery was counted to (None until recovery starts)
        self._recovered_at: float | None = None
        self.last_seen: float | None = None
        self.paused_until = 0.0
        self.slowed_at = float("-inf")  # when pause() last doubled the delay
        # Whether a request sent since then was answered normally
        self.answered_since_slowdown = True
        self._gate = asyncio.Lock()
        self._held_retries = 0  # rate-limit retries waiting to be sent (RetryHold)
        self._no_held_retries = asyncio.Event()
        self._no_held_retries.set()

    def _min_gap(self, image: bool = False) -> float:
        """The hard minimum gap before a request (an image download if ``image``)."""
        throttle = self.throttle
        floor = throttle.image_delay if image else throttle.min_delay
        minimum = min(floor, throttle.max_delay) if throttle.enabled else 0.0
        return max(self.crawl_delay, minimum)

    def set_crawl_delay(self, seconds: float) -> None:
        """Space requests by at least ``seconds`` (a shared slot keeps the largest)."""
        self.crawl_delay = max(self.crawl_delay, seconds)
        if self.throttle.enabled:
            self.delay = max(self.delay, self.crawl_delay)

    def hold_for_retry(self) -> RetryHold:
        """Mark a rate-limited request's retry as waiting to be sent, so requests that
        yield to retries (``wait_turn(yields=True)``) leave it the host's next turn."""
        return RetryHold(self)

    async def retries_sent(self) -> None:
        """Wait until no rate-limit retry is waiting to be sent."""
        await self._no_held_retries.wait()

    async def wait_turn(
        self,
        image: bool = False,
        excuse: Callable[[float], Callable[[], None]] | None = None,
        *,
        hold: RetryHold | None = None,
        yields: bool = False,
    ) -> float | None:
        """Wait until the throttle allows the next request to leave; return its send time.

        ``excuse`` is called with the part of each wait the robots.txt delay imposes,
        before it starts, and returns what to call if the wait is cut short. ``hold``:
        this request is that retry, released once it leaves. ``yields``: return None
        without taking a turn while a rate-limit retry is waiting to be sent (see
        ``retries_sent``).
        """
        async with self._gate:
            spacing: float | None = None
            # A rate limit can pause the host while we sleep out either wait, so check
            # both again until neither is left
            while True:
                # A rate limit that came while this request waited makes the retry
                # it paused the host for the next to go, not this request
                if yields and self._held_retries:
                    return None
                if (pause := self.paused_until - now()) > 0:
                    await asyncio.sleep(pause)
                    spacing = None  # the pause slowed the host: draw at the new pace
                    continue
                if self.last_seen is None:
                    break
                if spacing is None:
                    spacing = self._draw_spacing(image)
                elapsed = now() - self.last_seen
                wait = spacing - elapsed
                if wait <= 0:
                    break
                undo = None
                if excuse is not None and (imposed := min(wait, self.crawl_delay - elapsed)) > 0:
                    undo = excuse(imposed)
                try:
                    await asyncio.sleep(wait)
                except asyncio.CancelledError:
                    if undo is not None:
                        undo()
                    raise
            self.last_seen = now()
            if hold is not None:
                hold.release()
            return self.last_seen

    def _draw_spacing(self, image: bool) -> float:
        """The gap to leave after the previous request for this one."""
        spacing = self._min_gap(image)
        # Never draw below the minimum gap, so sends don't pile on the floor and a delay
        # just above it isn't faster on average than one just below; --no-throttle keeps
        # just the Crawl-delay
        pace = max(self.delay, spacing)
        if self.throttle.enabled:
            jitter = self.throttle.jitter
            spacing = random.uniform(max(pace * (1 - jitter), spacing), pace * (1 + jitter))
        return spacing

    def adjust(
        self,
        latency: float,
        status: int,
        sent_at: float = float("inf"),
        challenge: bool = False,
    ) -> None:
        """AutoThrottle: move the delay toward latency / target_concurrency.

        Only a normal answer (below 400, or a 404) can lower it. ``sent_at`` is the
        request's send time from wait_turn. ``challenge``: the answer is a bot-check
        page, which isn't normal under any status.
        """
        normal = is_normal_answer(status, challenge)
        self.note_outcome(normal, sent_at)
        self._refused_delay = self.delay if status in RATE_LIMIT_STATUSES else None
        if not self.throttle.enabled or status in TOO_MANY_REQUESTS_STATUSES:
            return  # slowing down for a rate limit is pause()'s job; its latency isn't load
        target = latency / self.throttle.target_concurrency
        new = max(target, (self.delay + target) / 2.0)
        new = min(max(new, self.floor, self.crawl_delay), self.throttle.max_delay)
        # An error or bot-check page must not make us faster (they can be quick to arrive)
        if not normal and new <= self.delay:
            return
        self.delay = new

    def note_outcome(self, normal: bool, sent_at: float) -> None:
        """Count a request's outcome toward recovery from a rate limit. ``normal`` is
        False for an error, a timeout or a reset connection included."""
        if sent_at < self.slowed_at:
            return
        self.answered_since_slowdown |= normal
        if self.floor and self.answered_since_slowdown:
            self._recover(normal)

    def _recover(self, normal: bool) -> None:
        """Ease the floor for the time since the last outcome; an error earns none.

        The floor is computed from the total recovery, not step by step, so it doesn't
        depend on how answers divide the time.
        """
        since, self._recovered_at = self._recovered_at, now()
        if not normal or since is None:
            return
        self._recovered += min(self._recovered_at - since, self.MAX_RECOVERY_STEP)
        share = self._recovered / self.RECOVERY_TIME
        if share < 1:
            self.floor = self._slowed_floor * (self._refused_pace / self._slowed_floor) ** share
        else:
            self.floor = self._refused_pace * 0.5 ** (share - 1)

    def pause(self, seconds: float, image: bool = False) -> None:
        """Hold every request to this host for ``seconds`` and slow it down.

        For a rate limit: otherwise only the limited request waits, while the host's
        other requests keep arriving and use up their own retries. The doubled delay
        becomes the host's floor, so AutoThrottle can't jump straight back to the
        rate that was refused (``image`` if an image download was refused): the floor
        eases back to it over ``RECOVERY_TIME``. It doubles again only once the host has
        answered at the slower rate (see the class docstring).
        """
        self.paused_until = max(self.paused_until, now() + seconds)
        if not self.answered_since_slowdown:
            return
        if self.throttle.enabled:
            # Double the refused pace: the minimum gap can hold the spacing above the delay
            pace = max(self.delay, self._min_gap(image))
            doubled = max(pace * 2, self.throttle.start_delay, self.MIN_RATE_LIMITED_DELAY)
            self.delay = self.floor = self._slowed_floor = min(doubled, self.throttle.max_delay)
            if self._refused_delay is not None:
                pace = max(self._refused_delay, self._min_gap(image))
            # max_delay can clamp the floor to the refused pace or below it: it then
            # holds for RECOVERY_TIME before it falls
            self._refused_pace = min(max(pace, self.MIN_REFUSED_PACE), self.floor)
            self._recovered = 0.0
            self._recovered_at = None
        self.slowed_at = now()
        self.answered_since_slowdown = False


class RetryHold:
    """A rate-limited request's retry waiting to be sent (``HostSlot.hold_for_retry``)."""

    def __init__(self, slot: HostSlot) -> None:
        self._slot: HostSlot | None = slot
        slot._held_retries += 1
        slot._no_held_retries.clear()

    def release(self) -> None:
        """End the hold: the retry left, or won't. Releasing again does nothing."""
        slot, self._slot = self._slot, None
        if slot is None:
            return
        slot._held_retries -= 1
        if not slot._held_retries:
            slot._no_held_retries.set()


def parse_retry_after(value: str | None) -> float | None:
    """Return seconds from a Retry-After header (delta-seconds or HTTP date)."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, when.timestamp() - time.time())


@dataclass
class RetryPolicy:
    retries: int = 2
    statuses: frozenset[int] = RETRY_STATUSES
    rotate_on: frozenset[int] = ROTATE_ON_STATUSES
    backoff: bool = True
    base_delay: float = 0.5
    # Rate limits are measured over seconds, so a sub-second retry just hits them again
    rate_limit_base_delay: float = 5.0
    max_delay: float = RETRY_MAX_DELAY

    def should_retry_status(self, status: int, attempt: int) -> bool:
        return status in self.statuses and attempt < self.retries

    def delay(
        self,
        attempt: int,
        retry_after: float | None,
        cap: float | None,
        rate_limited: bool = False,
    ) -> float:
        """Seconds to wait before retry number ``attempt + 1``."""
        if not self.backoff:
            return 0.0
        # A server's Retry-After says how long is enough; otherwise guess long
        slow = rate_limited and retry_after is None
        base = self.rate_limit_base_delay if slow else self.base_delay
        delay = base * (2**attempt) * random.uniform(0.5, 1.5)
        if retry_after is not None:
            delay = max(delay, retry_after)
        return max(0.0, min(delay, self.limit(cap)))

    def limit(self, cap: float | None) -> float:
        """The longest wait before a retry, given the caller's ``cap`` (if any)."""
        return self.max_delay if cap is None else min(self.max_delay, cap)

    def retry_after_too_long(self, retry_after: float | None, cap: float | None) -> bool:
        """Whether a Retry-After asks for longer than we'd wait before a retry; such
        a request isn't retried early."""
        return retry_after is not None and retry_after > self.limit(cap)


def retry_policy_for(capabilities: FetcherCapabilities, retries: int, backoff: bool) -> RetryPolicy:
    """Pick retry behavior for a transport.

    A transport rotates identities if it sends the identity's user agent or its
    impersonation profile; one that brings its own (a real browser) doesn't.
    """
    rotates = capabilities.applies_identity_headers or capabilities.can_impersonate
    rotate = ROTATE_ON_STATUSES if rotates else frozenset()
    return RetryPolicy(retries=retries, rotate_on=rotate, backoff=backoff)


@dataclass(frozen=True)
class IdentitySnapshot:
    """A store's profile and trial state, as ``IdentityPool.snapshot`` saved them."""

    current: Identity
    index: int
    on_trial: Identity | None
    stopped: bool


@dataclass
class IdentityPool:
    """A store's identity: a browser profile, switched only after a 403 or 429, or a
    fixed ``user_agent``, never switched.

    The identity starts as the first of ``profiles``, and each switch moves to the
    next, wrapping around; the profile brings its own user agent. ``rotation=False``
    keeps the first profile.

    A switch tests whether a refusal is specific to the identity (#62: Shopify
    refusing one user agent). If the new profile is refused before it is answered
    normally, the block isn't, and the store stops switching.
    """

    user_agent: str | None = None
    profiles: tuple[str, ...] = IMPERSONATE_PROFILES  # ignored with a user_agent
    rotation: bool = True
    current: Identity = field(init=False)
    stopped: bool = field(default=False, init=False)  # a switched-to profile was refused
    _index: int = field(default=0, init=False, repr=False)
    # The identity switched to, until it is answered normally
    _on_trial: Identity | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.user_agent is not None:
            self.profiles = ()
            self.current = Identity(user_agent=self.user_agent, headers=dict(DEFAULT_HEADERS))
            return
        self.current = Identity(user_agent=None, impersonate=self.profiles[0])

    @property
    def rotates(self) -> bool:
        return self.rotation and not self.stopped and len(self.profiles) > 1

    @property
    def on_trial(self) -> Identity | None:
        return self._on_trial

    def snapshot(self) -> IdentitySnapshot:
        return IdentitySnapshot(self.current, self._index, self._on_trial, self.stopped)

    def restore(self, snapshot: IdentitySnapshot) -> None:
        """Put back a snapshot's profile and trial state."""
        self.current = snapshot.current
        self._index = snapshot.index
        self._on_trial = snapshot.on_trial
        self.stopped = snapshot.stopped

    def answered(self, sent: Identity) -> None:
        """``sent`` got a normal answer: a refusal it had escaped was about identity."""
        if sent == self._on_trial:
            self._on_trial = None

    def refused(self, sent: Identity) -> None:
        """``sent`` got a 403 or 429; refusing a switched-to profile stops the switches."""
        if sent == self._on_trial:
            self.stopped = True

    def rotate(self, exclude: Collection[str] = (), trial: bool = True) -> bool:
        """Switch to the next profile not in ``exclude``; False if none is left.
        ``trial=False`` doesn't put the new profile on trial: a switch made together
        with a proxy switch, whose trial tests that refusal instead."""
        if not self.rotates:
            return False
        profiles = self.profiles
        n = len(profiles)
        for step in range(1, n):
            index = (self._index + step) % n
            if profiles[index] not in exclude:
                self._index = index
                self.current = Identity(user_agent=None, impersonate=profiles[index])
                self._on_trial = self.current if trial else None
                return True
        return False


# Protego reads `Request-rate: 1/5s` but not the common unitless `1/5` (seconds)
_BARE_REQUEST_RATE = re.compile(r"(?im)^(\s*request[- ]rate\s*:\s*\d+\s*/\s*\d+)(?=[\s#]|$)")


class RobotsRules:
    """Parsed robots.txt rules for one origin.

    ``unreachable`` is why robots.txt couldn't be fetched (its rules then aren't
    applied), or None when it was fetched or is missing.
    """

    def __init__(self, text: str | None, unreachable: str | None = None) -> None:
        self._parser = Protego.parse(_BARE_REQUEST_RATE.sub(r"\1s", text)) if text else None
        self.unreachable = unreachable

    @property
    def has_groups(self) -> bool:
        """Whether the body holds at least one ``User-agent`` group."""
        # Protego has no public accessor; tests/test_policy.py pins this
        return self._parser is not None and bool(self._parser._user_agents)

    def allowed(self, url: str, *agents: str) -> bool:
        """Whether every agent's group (each falling back to ``*``) allows the URL."""
        if self._parser is None:
            return True
        return all(self._parser.can_fetch(url, agent) for agent in agents)

    @property
    def sitemaps(self) -> list[str]:
        """The ``Sitemap:`` values as written, so a relative one stays relative."""
        if self._parser is None:
            return []
        return list(self._parser.sitemaps)

    def crawl_delay(self, *agents: str) -> float | None:
        """The longest gap between requests that the agents' groups (each falling back
        to ``*``) ask for, through ``Crawl-delay`` or ``Request-rate`` (``1/5`` is one
        request per 5 seconds; its time window is ignored); None without a usable
        positive value."""
        if self._parser is None:
            return None
        delays: list[float | None] = []
        for agent in agents:
            delays.append(self._parser.crawl_delay(agent))
            rate = self._parser.request_rate(agent)
            if rate is not None and rate.requests > 0:
                delays.append(rate.seconds / rate.requests)
        usable = [d for d in delays if d is not None and math.isfinite(d) and d > 0]
        return float(max(usable)) if usable else None
