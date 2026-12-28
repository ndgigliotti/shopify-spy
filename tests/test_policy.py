"""Tests for throttling, retry, identity and robots.txt policies."""

import asyncio
import email.utils
import time

import pytest

from shopify_spy import _policy as policy
from shopify_spy._fetch import (
    IMPERSONATE_PROFILES,
    CurlCffiFetcher,
    FetcherCapabilities,
    Identity,
    Response,
)
from shopify_spy._policy import (
    RETRY_MAX_DELAY,
    HostSlot,
    IdentityPool,
    RetryPolicy,
    RobotsRules,
    ThrottleSettings,
    challenge_kind,
    challenge_name,
    is_challenge,
    parse_retry_after,
    retry_policy_for,
)
from tests.flow_support import PERIMETERX_PAGE


@pytest.fixture
def no_jitter(monkeypatch):
    monkeypatch.setattr(policy.random, "uniform", lambda a, b: (a + b) / 2)


def slot(**throttle) -> HostSlot:
    # No minimum gap unless a test asks for one, so the Scrapy AutoThrottle
    # transcription tests see the algorithm itself
    throttle.setdefault("min_delay", 0.0)
    throttle.setdefault("image_delay", 0.0)
    return HostSlot(16, ThrottleSettings(**throttle))


def scrapy_adjust(delay, latency, status, target_concurrency=1.0, max_delay=60.0):
    """Scrapy 2.14 AutoThrottle._adjust_delay, transcribed."""
    target = latency / target_concurrency
    new = max(target, (delay + target) / 2.0)
    new = min(max(0.0, new), max_delay)
    if status != 200 and new <= delay:
        return delay
    return new


# --- HostSlot.adjust ------------------------------------------------------------------


def test_adjust_moves_halfway_toward_target():
    s = slot(start_delay=1.0)
    s.adjust(0.2, 200)
    assert s.delay == pytest.approx(0.6)


def test_adjust_jumps_up_to_target_when_latency_is_high():
    s = slot(start_delay=1.0)
    s.adjust(10.0, 200)
    assert s.delay == pytest.approx(10.0)


def test_adjust_uses_target_concurrency():
    s = slot(start_delay=0.0, target_concurrency=4.0)
    s.adjust(2.0, 200)
    assert s.delay == pytest.approx(0.5)


def test_adjust_clamped_to_max_delay():
    s = slot(start_delay=1.0, max_delay=2.0)
    s.adjust(30.0, 200)
    assert s.delay == 2.0


@pytest.mark.parametrize("status", [200, 301, 304, 307, 404])
def test_fast_normal_answer_lowers_the_delay(status):
    # A redirect, an unchanged page or a missing one is still the host answering fine
    s = slot(start_delay=1.0)
    s.adjust(0.2, status)
    assert s.delay == pytest.approx(0.6)


@pytest.mark.parametrize("status", [403, 410, 429, 430, 500, 503])
def test_fast_error_never_lowers_the_delay(status):
    s = slot(start_delay=1.0)
    s.adjust(0.1, status)
    assert s.delay == 1.0


@pytest.mark.parametrize("status", [200, 307, 403, 404, 503])
def test_fast_bot_check_page_never_lowers_the_delay(status):
    s = slot(start_delay=1.0)
    s.adjust(0.1, status, challenge=True)
    assert s.delay == 1.0


@pytest.mark.parametrize("status", [404, 502, 503])
def test_slow_answer_raises_the_delay_whatever_its_status(status):
    s = slot(start_delay=1.0)
    s.adjust(4.0, status)
    assert s.delay == pytest.approx(4.0)


def test_adjust_matches_scrapy_over_a_sequence():
    s = slot(start_delay=1.0, max_delay=5.0, target_concurrency=2.0)
    expected = 1.0
    # No fast 404 or 3xx here: those lower our delay, while Scrapy's only falls on a 200
    for latency, status in [(0.1, 200), (3.0, 200), (0.4, 500), (12.0, 502), (0.0, 200)]:
        s.adjust(latency, status)
        expected = scrapy_adjust(expected, latency, status, 2.0, 5.0)
        assert s.delay == pytest.approx(expected)


def test_disabled_throttle_has_zero_delay_and_ignores_adjust():
    s = slot(enabled=False, start_delay=3.0)
    assert s.delay == 0.0
    s.adjust(10.0, 200)
    assert s.delay == 0.0


# --- HostSlot minimum gap -------------------------------------------------------------


@pytest.fixture
def low_jitter(monkeypatch):
    monkeypatch.setattr(policy.random, "uniform", lambda a, b: a)


def test_default_min_delay_is_one_second():
    assert ThrottleSettings().min_delay == 1.0


def test_min_delay_floors_the_spacing_not_the_adaptive_delay():
    s = slot(min_delay=1.0)
    for _ in range(20):
        s.adjust(0.01, 200)
    assert s.delay < 0.1  # AutoThrottle's pace, which images keep down to image_delay
    assert s._min_gap() == 1.0


async def test_wait_turn_never_closer_than_min_delay(low_jitter):
    s = slot(start_delay=0.2, min_delay=0.2)
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        await s.wait_turn()
        t1 = loop.time()
        await s.wait_turn()
        t2 = loop.time()
    # Jitter alone would allow 0.1 s
    assert t2 - t1 >= 0.19


async def test_wait_turn_jitters_above_min_delay_when_the_delay_is_below_it(monkeypatch):
    monkeypatch.setattr(policy.random, "uniform", lambda a, b: b)
    s = slot(start_delay=0.0, min_delay=0.2)
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        await s.wait_turn()
        t1 = loop.time()
        await s.wait_turn()
        t2 = loop.time()
    assert t2 - t1 >= 0.29  # 1.5 * min_delay, not a fixed min_delay beat


async def test_wait_turn_jitters_only_upward_from_min_delay(monkeypatch):
    """Below the minimum gap the draw is 1 to 1.5 times it, so no send lands under it
    and none is pinned to it by the clamp."""
    draws = []

    def uniform(a, b):
        draws.append((a, b))
        return a

    monkeypatch.setattr(policy.random, "uniform", uniform)
    s = slot(start_delay=0.0, min_delay=0.2)
    async with asyncio.timeout(2):
        await s.wait_turn()
        await s.wait_turn()
    assert draws == [(0.2, pytest.approx(0.3))]


async def test_wait_turn_jitters_around_a_delay_above_min_delay(monkeypatch):
    draws = []

    def uniform(a, b):
        draws.append((a, b))
        return (a + b) / 2

    monkeypatch.setattr(policy.random, "uniform", uniform)
    s = slot(start_delay=0.3, min_delay=0.1)
    async with asyncio.timeout(2):
        await s.wait_turn()
        await s.wait_turn()
    assert draws == [(pytest.approx(0.15), pytest.approx(0.45))]


async def test_jitter_setting_scales_the_spread(monkeypatch):
    draws = []

    def uniform(a, b):
        draws.append((a, b))
        return a

    monkeypatch.setattr(policy.random, "uniform", uniform)
    below = slot(start_delay=0.0, min_delay=0.2, jitter=0.2)
    above = slot(start_delay=0.3, min_delay=0.1, jitter=0.2)
    async with asyncio.timeout(2):
        for s in (below, above):
            await s.wait_turn()
            await s.wait_turn()
    assert [x for d in draws for x in d] == pytest.approx([0.2, 0.24, 0.24, 0.36])


async def test_jitter_draw_starts_at_the_minimum_just_above_it(monkeypatch):
    """A delay just above the minimum draws from the minimum up, so it's never faster
    on average than a delay just below it."""
    draws = []

    def uniform(a, b):
        draws.append((a, b))
        return a

    monkeypatch.setattr(policy.random, "uniform", uniform)
    s = slot(start_delay=0.202, min_delay=0.2)
    async with asyncio.timeout(2):
        await s.wait_turn()
        await s.wait_turn()
    [(low, high)] = draws
    assert low == 0.2 and high == pytest.approx(0.303)


async def test_zero_jitter_spaces_exactly_at_the_minimum():
    s = slot(start_delay=0.0, min_delay=0.2, jitter=0.0)
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        await s.wait_turn()
        t1 = loop.time()
        await s.wait_turn()
        t2 = loop.time()
    assert 0.19 <= t2 - t1 < 0.25


def test_default_image_delay_is_a_quarter_second():
    assert ThrottleSettings().image_delay == 0.25


async def test_image_wait_turn_spaced_by_image_delay_not_min_delay(low_jitter):
    s = slot(start_delay=0.0, min_delay=5.0, image_delay=0.2)
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        await s.wait_turn(image=True)
        t1 = loop.time()
        await s.wait_turn(image=True)
        t2 = loop.time()
    assert 0.19 <= t2 - t1 < 1.0


async def test_image_wait_turn_still_honors_crawl_delay(low_jitter):
    s = slot(start_delay=0.0, min_delay=5.0, image_delay=0.0)
    s.set_crawl_delay(0.2)
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        await s.wait_turn(image=True)
        t1 = loop.time()
        await s.wait_turn(image=True)
        t2 = loop.time()
    assert t2 - t1 >= 0.19


def test_min_delay_above_max_delay_acts_as_max_delay():
    s = slot(min_delay=5.0, max_delay=2.0)
    assert s._min_gap() == 2.0


def test_image_delay_above_max_delay_acts_as_max_delay():
    s = slot(image_delay=5.0, max_delay=2.0)
    assert s._min_gap(image=True) == 2.0


async def test_min_delay_not_applied_without_throttle():
    s = slot(enabled=False, min_delay=5.0)
    assert s.delay == 0.0
    s.adjust(0.01, 200)
    assert s.delay == 0.0
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    async with asyncio.timeout(2):
        await s.wait_turn()
        await s.wait_turn()
    assert loop.time() - t0 < 0.05


async def test_image_delay_not_applied_without_throttle():
    s = slot(enabled=False, image_delay=5.0)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    async with asyncio.timeout(2):
        await s.wait_turn(image=True)
        await s.wait_turn(image=True)
    assert loop.time() - t0 < 0.05


async def test_crawl_delay_spaces_requests_without_throttle():
    s = slot(enabled=False)
    s.set_crawl_delay(0.2)
    assert s.delay == 0.0
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        await s.wait_turn()
        t1 = loop.time()
        await s.wait_turn()
        t2 = loop.time()
    assert t2 - t1 >= 0.19


async def test_crawl_delay_not_jittered_without_throttle(monkeypatch):
    monkeypatch.setattr(policy.random, "uniform", lambda a, b: b)
    s = slot(enabled=False)
    s.set_crawl_delay(0.2)
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        await s.wait_turn()
        t1 = loop.time()
        await s.wait_turn()
        t2 = loop.time()
    assert 0.19 <= t2 - t1 < 0.28


def test_adjust_never_goes_below_crawl_delay():
    s = slot(start_delay=1.0)
    s.set_crawl_delay(3.0)
    assert s.delay == 3.0
    for _ in range(10):
        s.adjust(0.01, 200)
    assert s.delay == 3.0


def test_set_crawl_delay_keeps_the_larger_value():
    s = slot()
    s.set_crawl_delay(4.0)
    s.set_crawl_delay(2.0)
    assert s.crawl_delay == 4.0


# --- HostSlot.wait_turn ---------------------------------------------------------------


async def test_wait_turn_spaces_requests_by_delay(no_jitter):
    s = slot(start_delay=0.1)
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        t0 = loop.time()
        await s.wait_turn()
        t1 = loop.time()
        await s.wait_turn()
        t2 = loop.time()
    assert t1 - t0 < 0.05  # first request leaves immediately
    assert t2 - t1 == pytest.approx(0.1, abs=0.05)


async def test_wait_turn_concurrent_waiters_are_serialized(no_jitter):
    s = slot(start_delay=0.05)
    loop = asyncio.get_running_loop()
    times = []

    async def go():
        await s.wait_turn()
        times.append(loop.time())

    async with asyncio.timeout(2):
        await asyncio.gather(*(go() for _ in range(3)))
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert all(gap >= 0.04 for gap in gaps)


async def test_pause_holds_requests_and_slows_the_throttle():
    s = slot(start_delay=0.0, max_delay=0.5)
    s.pause(0.2)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    async with asyncio.timeout(2):
        await s.wait_turn()
    assert loop.time() - t0 >= 0.15
    # Slowed even from a zero start delay (to the 1 s minimum, clamped to max_delay)
    assert s.delay == s.floor == 0.5


@pytest.fixture
def clock(monkeypatch):
    """A manual clock for HostSlot: advance it with clock.t += seconds."""

    class Clock:
        t = 1000.0

    monkeypatch.setattr(policy, "now", lambda: Clock.t)
    return Clock


def answer(s, clock, every, seconds, status=200):
    """Answer a request quickly every ``every`` seconds, for ``seconds``."""
    for _ in range(round(seconds / every)):
        clock.t += every
        s.adjust(0.05, status)


def recovering_slot(clock, refused=1.0, **throttle) -> HostSlot:
    """A slot rate limited at a ``refused`` pace whose recovery starts now: it has
    just answered normally at the slower rate."""
    s = slot(**{"start_delay": 1.0, "max_delay": 60.0} | throttle)
    s.delay = refused
    s.pause(0)
    s.adjust(0.05, 200)
    return s


def test_pause_sets_a_floor_that_eases_back_down(clock):
    # Fast responses after a rate limit must not jump back to the refused rate,
    # but the host recovers gradually
    s = slot(start_delay=1.0, max_delay=60.0)
    s.delay = 0.2
    s.pause(0)
    assert s.delay == s.floor == 1.0  # doubled 0.4, raised to start_delay
    s.adjust(latency=0.05, status=200)
    assert s.delay == s.floor == 1.0  # held at the floor, not halfway to 0.05
    answer(s, clock, every=10, seconds=90)
    assert s.delay == s.floor == pytest.approx(0.2**0.5)
    answer(s, clock, every=10, seconds=90)
    assert s.delay == s.floor == pytest.approx(0.2)


@pytest.mark.parametrize("every", [0.5, 30.0])
def test_recovery_depends_on_time_not_request_count(clock, every):
    s = recovering_slot(clock)
    answer(s, clock, every, seconds=120)
    assert s.floor == pytest.approx(1.260, abs=0.001)


def test_floor_reaches_the_refused_pace_after_the_recovery_time_then_halves(clock):
    s = recovering_slot(clock)
    assert s.floor == 2.0
    for _ in range(17):
        answer(s, clock, every=10, seconds=10)
        assert s.floor > 1.0
    answer(s, clock, every=10, seconds=10)
    assert s.floor == pytest.approx(1.0)
    answer(s, clock, every=10, seconds=180)
    assert s.floor == pytest.approx(0.5)


def test_floor_far_above_the_refused_pace_takes_as_long_to_reach_it(clock):
    # The 1 s minimum after a rate limit is ten times this refused pace, not double
    s = recovering_slot(clock, refused=0.1, min_delay=0.1)
    assert s.floor == 1.0
    answer(s, clock, every=0.1, seconds=60)
    assert s.floor == pytest.approx(0.464, abs=0.001)
    answer(s, clock, every=0.1, seconds=119)
    assert s.floor > 0.1
    answer(s, clock, every=0.1, seconds=1)
    assert s.floor == pytest.approx(0.1)


def test_slow_503_eases_back_to_the_pace_it_refused_not_its_latency(clock):
    s = slot(start_delay=1.0, max_delay=60.0)
    s.adjust(20.0, 503)
    s.pause(0)
    assert s.floor == 40.0
    s.adjust(0.05, 200)
    answer(s, clock, every=10, seconds=170)
    assert s.floor > 1.0
    answer(s, clock, every=10, seconds=10)
    assert s.floor == pytest.approx(1.0)


def test_floor_clamped_by_max_delay_still_takes_the_recovery_time(clock):
    s = recovering_slot(clock, refused=55.0)
    assert s.floor == 60.0
    answer(s, clock, every=10, seconds=90)
    assert s.floor == pytest.approx(57.45, abs=0.01)
    answer(s, clock, every=10, seconds=90)
    assert s.floor == pytest.approx(55.0)
    answer(s, clock, every=10, seconds=180)
    assert s.floor == pytest.approx(27.5)


def test_floor_holds_when_the_refused_pace_was_already_max_delay(clock):
    # There was no room to slow down, so easing at once would beat the refused rate
    s = recovering_slot(clock, refused=60.0)
    for _ in range(18):
        assert s.floor == pytest.approx(60.0)
        answer(s, clock, every=10, seconds=10)
    assert s.floor == pytest.approx(60.0)
    answer(s, clock, every=10, seconds=180)
    assert s.floor == pytest.approx(30.0)


def test_repeated_limits_recover_in_time_proportional_to_the_doublings(clock):
    s = recovering_slot(clock)
    for _ in range(3):
        s.pause(0)
        s.adjust(0.05, 200)
    assert s.floor == 16.0
    answer(s, clock, every=10, seconds=180)
    assert s.floor == pytest.approx(8.0)
    answer(s, clock, every=10, seconds=540)
    assert s.floor == pytest.approx(1.0)


def test_a_limit_during_recovery_doubles_the_current_pace_and_restarts_it(clock):
    s = recovering_slot(clock)
    answer(s, clock, every=10, seconds=90)
    refused = s.delay
    assert refused == pytest.approx(2**0.5)
    s.pause(0)
    assert s.floor == pytest.approx(2 * refused)
    s.adjust(0.05, 200)
    answer(s, clock, every=10, seconds=170)
    assert s.floor > refused
    answer(s, clock, every=10, seconds=10)
    assert s.floor == pytest.approx(refused)


def test_occasional_refusals_at_any_pace_dont_compound_without_bound(clock):
    s = slot(start_delay=1.0, max_delay=60.0, min_delay=1.0)
    started = clock.t
    highest = 0.0
    for request in range(1, 2001):
        clock.t += max(s.delay, 1.0)
        if request % 50:
            s.adjust(0.05, 200)
        else:
            s.adjust(0.05, 503)
            s.pause(0)
        highest = max(highest, s.floor)
    assert highest <= 6.0
    assert (clock.t - started) / 2000 < 4.0


def test_recovery_starts_at_the_first_normal_answer_at_the_slower_rate(clock):
    s = slot(start_delay=1.0, max_delay=60.0)
    sent_before = clock.t
    clock.t += 1.0
    s.pause(30.0)
    clock.t += 30.0
    s.adjust(0.05, 200, sent_at=sent_before)  # answers sent at the old rate
    clock.t += 30.0
    s.adjust(0.05, 200, sent_at=sent_before)
    for _ in range(5):  # a cooldown that refuses everything
        clock.t += 30.0
        s.adjust(0.05, 503)
        s.pause(0)
    clock.t += 30.0
    s.adjust(0.05, 200)
    assert s.floor == 2.0
    answer(s, clock, every=10, seconds=180)
    assert s.floor == pytest.approx(1.0)


def test_one_answer_after_a_long_silence_credits_a_minute_of_recovery(clock):
    s = recovering_slot(clock)
    answer(s, clock, every=3600, seconds=3600)
    assert s.floor == pytest.approx(1.587, abs=0.001)


@pytest.mark.parametrize("status", [403, 429, 430, 500, 503])
def test_time_that_ends_in_an_error_earns_no_recovery(clock, status):
    s = recovering_slot(clock)
    answer(s, clock, every=30, seconds=30, status=status)
    assert s.floor == s.delay == 2.0
    answer(s, clock, every=30, seconds=30)
    assert s.floor == pytest.approx(1.782, abs=0.001)


def test_floor_falls_after_a_refusal_at_zero_delay(clock):
    s = recovering_slot(clock, refused=0.0, start_delay=0.0)
    assert s.floor == 1.0
    answer(s, clock, every=10, seconds=90)
    assert 0.0 < s.floor < 1.0
    answer(s, clock, every=10, seconds=90)
    assert s.floor == pytest.approx(HostSlot.MIN_REFUSED_PACE)


@pytest.mark.parametrize("throttle", [{"max_delay": 0.0}, {"enabled": False}])
def test_floor_stays_zero_without_a_delay_to_raise(clock, throttle):
    s = recovering_slot(clock, refused=0.0, **throttle)
    answer(s, clock, every=10, seconds=360)
    assert s.floor == s.delay == 0.0


@pytest.mark.parametrize("min_delay", [1.0, 5.0])
def test_pause_doubles_from_min_delay_when_the_delay_is_below_it(clock, min_delay):
    # The refused pace was min_delay, not the lower adaptive delay
    s = slot(start_delay=1.0, min_delay=min_delay)
    s.delay = 0.2
    s.pause(0)
    assert s.delay == s.floor == 2 * min_delay


@pytest.mark.parametrize(("image_delay", "doubled"), [(0.25, 1.0), (5.0, 10.0)])
def test_pause_doubles_an_image_download_from_image_delay(clock, image_delay, doubled):
    # An image slot was spaced by image_delay, so that is the pace to double
    s = slot(start_delay=1.0, min_delay=5.0, image_delay=image_delay)
    s.delay = 0.2
    s.pause(0, image=True)
    assert s.delay == s.floor == doubled


@pytest.mark.parametrize("pause", [5.0, 0.0], ids=["backoff", "no-pause"])
def test_refusals_without_an_answer_between_double_once(clock, pause):
    # In-flight stragglers and a cooldown that refuses everything are one signal:
    # they pause the host but don't keep halving its rate (a live Shopify store
    # drove the delay to 60 s and its run to 0 items this way)
    s = slot(start_delay=1.0, max_delay=60.0)
    for _ in range(6):
        s.pause(pause)
        clock.t += 10.0
    assert s.floor == 2.0  # 1.0 doubled once
    assert s.paused_until >= clock.t - 10.0 + pause


def test_refusal_after_answers_at_the_slower_rate_doubles_again(clock):
    s = slot(start_delay=1.0, max_delay=60.0)
    s.pause(1.0)
    s.adjust(0.1, 200)  # the slower rate worked for a while...
    s.pause(1.0)  # ...then was refused too
    assert s.floor == 4.0


def test_answers_to_requests_sent_before_the_slowdown_dont_rearm(clock):
    # Concurrent requests sent at the old rate: 429, 200, 429, 200, 429 must slow
    # the host once, not three times
    s = slot(start_delay=1.0, max_delay=60.0)
    sent_before = clock.t
    clock.t += 1.0
    for _ in range(3):
        s.pause(1.0)
        s.adjust(0.1, 200, sent_at=sent_before)
    assert s.floor == 2.0  # doubled once
    s.adjust(0.1, 200, sent_at=clock.t)  # sent at the slower rate
    s.pause(1.0)
    assert s.floor == 4.0


def test_blocks_and_errors_dont_count_as_answers(clock):
    s = slot(start_delay=1.0, max_delay=60.0)
    s.pause(1.0)
    for status in (403, 430, 500):
        s.adjust(0.1, status)
    s.pause(1.0)
    assert s.floor == 2.0


async def test_wait_turn_honors_a_pause_extended_while_waiting():
    s = slot(enabled=False)
    loop = asyncio.get_running_loop()
    s.pause(0.1)
    t0 = loop.time()
    waiter = asyncio.create_task(s.wait_turn())
    await asyncio.sleep(0.05)
    s.pause(0.2)  # extended to ~0.25 from t0 while the waiter sleeps
    async with asyncio.timeout(2):
        await waiter
    assert loop.time() - t0 >= 0.2


async def test_wait_turn_honors_a_pause_imposed_while_spacing(no_jitter):
    # A Retry-After that arrives while a queued request sleeps out the gap since the
    # previous send must hold that request too, not just the ones queued after it
    s = slot(start_delay=0.1, max_delay=0.2)  # the slowed pace stays below the pause
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(2):
        await s.wait_turn()
        t0 = loop.time()
        waiter = asyncio.create_task(s.wait_turn())
        await asyncio.sleep(0.02)  # the waiter is now sleeping out the 0.1 s gap
        s.pause(0.3)
        await waiter
    assert loop.time() - t0 >= 0.3


@pytest.mark.parametrize("status", [429, 430])
def test_adjust_ignores_a_slow_rate_limit_but_follows_a_slow_503(status):
    # A rate limit's latency isn't load; a slow 503 still says the host is overloaded
    s = slot(start_delay=1.0)
    s.adjust(30.0, status)
    assert s.delay == 1.0
    s.adjust(12.0, 503)
    assert s.delay == 12.0


def test_floor_eases_only_when_the_host_answered_normally(clock):
    s = recovering_slot(clock)
    # A missing page is still the host answering fine
    answer(s, clock, every=30, seconds=30, status=404)
    eased = s.floor
    assert eased == pytest.approx(2.0 * 0.5 ** (30 / 180))
    for blocked in (500, 403, 430):  # errors and blocks aren't a reason to speed up
        answer(s, clock, every=30, seconds=30, status=blocked)
    assert s.floor == eased


@pytest.mark.parametrize("status", [200, 307])
def test_bot_check_page_neither_starts_nor_advances_recovery(clock, status):
    s = slot(start_delay=1.0, max_delay=60.0)
    s.pause(0)
    for _ in range(3):
        clock.t += 30.0
        s.adjust(0.05, status, challenge=True)
    assert not s.answered_since_slowdown
    s.adjust(0.05, 200)  # recovery starts here
    clock.t += 30.0
    s.adjust(0.05, status, challenge=True)
    assert s.floor == s.delay == 2.0
    answer(s, clock, every=30, seconds=30)
    assert s.floor == pytest.approx(1.782, abs=0.001)


async def test_pause_without_throttle_keeps_zero_delay():
    s = slot(enabled=False)
    s.pause(0.05)
    assert s.delay == 0.0
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    async with asyncio.timeout(2):
        await s.wait_turn()
    assert loop.time() - t0 >= 0.03


async def test_wait_turn_immediate_when_throttle_disabled():
    s = slot(enabled=False)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    for _ in range(5):
        await s.wait_turn()
    assert loop.time() - t0 < 0.05


# --- parse_retry_after ----------------------------------------------------------------


def test_parse_retry_after_seconds():
    assert parse_retry_after("120") == 120.0
    assert parse_retry_after(" 5 ") == 5.0


def test_parse_retry_after_http_date():
    future = email.utils.formatdate(time.time() + 30, usegmt=True)
    assert parse_retry_after(future) == pytest.approx(30, abs=2)


def test_parse_retry_after_past_date_is_zero():
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0


@pytest.mark.parametrize("value", [None, "", "soon", "-5", "Not a date, 99"])
def test_parse_retry_after_junk(value):
    assert parse_retry_after(value) is None


# --- RetryPolicy ----------------------------------------------------------------------


def test_retry_delay_zero_without_backoff():
    retry = RetryPolicy(backoff=False)
    assert retry.delay(0, None, None) == 0.0
    assert retry.delay(3, 30.0, None) == 0.0


def test_retry_delay_exponential(no_jitter):
    retry = RetryPolicy(base_delay=0.5)
    assert [retry.delay(n, None, None) for n in range(4)] == [0.5, 1.0, 2.0, 4.0]


def test_retry_delay_jitter_range():
    retry = RetryPolicy(base_delay=1.0)
    for _ in range(50):
        assert 0.5 <= retry.delay(0, None, None) <= 1.5


def test_retry_delay_honors_retry_after(no_jitter):
    retry = RetryPolicy(base_delay=0.5)
    assert retry.delay(0, 10.0, None) == 10.0


def test_rate_limited_retry_waits_longer_without_retry_after(no_jitter):
    retry = RetryPolicy(base_delay=0.5, rate_limit_base_delay=5.0)
    assert retry.delay(0, None, None, rate_limited=True) == 5.0
    assert retry.delay(2, None, None, rate_limited=True) == 20.0
    assert retry.delay(0, None, None) == 0.5  # other errors keep the short backoff


def test_rate_limited_retry_follows_retry_after(no_jitter):
    retry = RetryPolicy(base_delay=0.5, rate_limit_base_delay=5.0)
    assert retry.delay(0, 1.0, None, rate_limited=True) == 1.0  # the server knows best


def test_retry_delay_capped_by_max_delay(no_jitter):
    retry = RetryPolicy(base_delay=0.5, max_delay=5.0)
    assert retry.delay(0, 100.0, None) == 5.0
    assert retry.delay(20, None, None) == 5.0


def test_retry_delay_capped_by_cap(no_jitter):
    retry = RetryPolicy(base_delay=0.5, max_delay=60.0)
    assert retry.delay(0, 100.0, 2.0) == 2.0
    assert retry.delay(0, 100.0, 0.0) == 0.0


def test_retry_after_too_long():
    retry = RetryPolicy()
    assert not retry.retry_after_too_long(None, None)
    assert not retry.retry_after_too_long(60.0, None)  # exactly the limit is waited out
    assert retry.retry_after_too_long(61.0, None)
    assert retry.retry_after_too_long(20.0, 10.0)
    assert not RetryPolicy(backoff=False).retry_after_too_long(30.0, None)


def test_should_retry_status():
    retry = RetryPolicy(retries=2)
    assert retry.should_retry_status(503, 0)
    assert retry.should_retry_status(403, 1)
    assert retry.should_retry_status(430, 1)
    assert not retry.should_retry_status(503, 2)
    assert not retry.should_retry_status(404, 0)


def test_retry_policy_for_http_transport_rotates_on_403_and_429():
    retry = retry_policy_for(FetcherCapabilities(), retries=3, backoff=False)
    assert retry.rotate_on == frozenset({403, 429})
    assert (retry.retries, retry.backoff) == (3, False)
    # The retry cap doesn't follow throttle settings (throttle_max_delay=0 kept retries)
    assert retry.max_delay == RETRY_MAX_DELAY


def test_retry_policy_for_browser_does_not_rotate():
    caps = FetcherCapabilities(applies_identity_headers=False, renders_js=True)
    retry = retry_policy_for(caps, retries=2, backoff=True)
    assert retry.rotate_on == frozenset()
    assert 403 in retry.statuses  # still retried, just without rotation


def test_retry_policy_for_impersonating_transport_rotates_on_403_and_429():
    retry = retry_policy_for(CurlCffiFetcher.capabilities, retries=3, backoff=True)
    assert retry.rotate_on == frozenset({403, 429})
    assert (retry.retries, retry.backoff) == (3, True)


# --- IdentityPool ---------------------------------------------------------------------


def test_identity_fixed_user_agent_never_rotates():
    pool = IdentityPool(user_agent="fixed/1.0")
    assert not pool.rotates
    pool.rotate()
    assert pool.current.user_agent == "fixed/1.0"


def test_identity_profiles_rotate_in_order_and_wrap_around():
    pool = IdentityPool(profiles=("chrome", "safari", "firefox"))
    assert pool.rotates
    seen = [pool.current.impersonate]
    for _ in range(4):
        pool.rotate()
        seen.append(pool.current.impersonate)
    assert seen == ["chrome", "safari", "firefox", "chrome", "safari"]


def test_identity_profile_brings_its_own_user_agent_and_headers():
    pool = IdentityPool(profiles=("safari", "chrome"))
    assert pool.current == Identity(user_agent=None, impersonate="safari")
    assert pool.current.headers == {}
    pool.rotate()
    assert pool.current == Identity(user_agent=None, impersonate="chrome")


def test_identity_single_profile_cannot_rotate():
    pool = IdentityPool(profiles=("chrome",))
    assert not pool.rotates
    pool.rotate()
    assert pool.current.impersonate == "chrome"


def test_identity_refused_after_a_swap_stops_swapping():
    pool = IdentityPool(profiles=("chrome", "safari", "firefox"))
    first = pool.current
    pool.refused(first)  # the starting identity: not a trial
    assert pool.rotate()
    pool.refused(pool.current)
    assert pool.stopped and not pool.rotates
    assert not pool.rotate()
    assert pool.current.impersonate == "safari"


def test_identity_answered_after_a_swap_keeps_swapping():
    pool = IdentityPool(profiles=("chrome", "safari", "firefox"))
    pool.rotate()
    pool.answered(pool.current)
    pool.refused(pool.current)
    assert pool.rotates


def test_identity_old_identity_refused_after_a_swap_changes_nothing():
    pool = IdentityPool(profiles=("chrome", "safari", "firefox"))
    first = pool.current
    pool.rotate()
    pool.refused(first)  # a request still in flight with the old one
    assert pool.rotates


def test_identity_rotate_skips_excluded_profiles():
    pool = IdentityPool(profiles=("chrome", "safari", "firefox"))
    assert pool.rotate(exclude={"safari"})
    assert pool.current.impersonate == "firefox"
    pool.answered(pool.current)
    assert not pool.rotate(exclude={"chrome", "safari"})
    assert pool.current.impersonate == "firefox"


def test_identity_rotation_off():
    pool = IdentityPool(profiles=("chrome", "safari"), rotation=False)
    assert not pool.rotates
    assert not pool.rotate()


def test_identity_defaults_to_the_profile_pool():
    pool = IdentityPool()
    assert pool.profiles == IMPERSONATE_PROFILES
    assert pool.current == Identity(user_agent=None, impersonate="chrome")


def test_identity_fixed_user_agent_sends_default_headers():
    pool = IdentityPool(user_agent="MyBot/1.0")
    assert pool.current.headers["Accept"].startswith("text/html")
    assert pool.current.headers["Accept-Language"] == "en"


# --- RobotsRules ----------------------------------------------------------------------


@pytest.mark.parametrize("text", [None, ""])
def test_robots_missing_allows_everything(text):
    assert RobotsRules(text).allowed("https://a.com/anything", "shopify-spy")


def test_robots_wildcard_and_end_anchor():
    rules = RobotsRules("User-agent: *\nDisallow: /*.json$\nDisallow: /collections/*sort_by*\n")
    assert not rules.allowed("https://a.com/products.json", "shopify-spy")
    assert rules.allowed("https://a.com/products.json?page=2", "shopify-spy")
    assert rules.allowed("https://a.com/products/hat", "shopify-spy")
    assert not rules.allowed("https://a.com/collections/all?sort_by=price", "shopify-spy")
    assert rules.allowed("https://a.com/collections/all", "shopify-spy")


def test_robots_token_falls_back_to_star():
    rules = RobotsRules("User-agent: *\nDisallow: /checkout\n")
    assert not rules.allowed("https://a.com/checkout", policy.ROBOTS_TOKEN)
    assert rules.allowed("https://a.com/products.json", policy.ROBOTS_TOKEN)


def test_robots_specific_group_beats_star():
    rules = RobotsRules("User-agent: shopify-spy\nDisallow: /a\n\nUser-agent: *\nDisallow: /b\n")
    assert not rules.allowed("https://a.com/a", "shopify-spy")
    assert rules.allowed("https://a.com/b", "shopify-spy")
    assert not rules.allowed("https://a.com/b", "OtherBot")


TOKEN_AND_UA_GROUPS = (
    "User-agent: shopify-spy\nDisallow: /a\nCrawl-delay: 2\n\n"
    "User-agent: MyBot\nDisallow: /b\nCrawl-delay: 5\n\n"
    "User-agent: *\nDisallow: /c\nCrawl-delay: 9\n"
)


def test_robots_token_and_custom_agent_most_restrictive_wins():
    rules = RobotsRules(TOKEN_AND_UA_GROUPS)
    agents = (policy.ROBOTS_TOKEN, "MyBot/1.0")
    assert not rules.allowed("https://a.com/a", *agents)  # the token's group
    assert not rules.allowed("https://a.com/b", *agents)  # the user agent's group
    assert rules.allowed("https://a.com/c", *agents)  # both have a group, so not *'s
    assert rules.allowed("https://a.com/b", policy.ROBOTS_TOKEN)  # the token alone
    assert rules.crawl_delay(*agents) == 5.0
    assert rules.crawl_delay(policy.ROBOTS_TOKEN) == 2.0


def test_robots_custom_agent_without_group_falls_back_to_star():
    rules = RobotsRules("User-agent: shopify-spy\nAllow: /\n\nUser-agent: *\nDisallow: /\n")
    assert rules.allowed("https://a.com/p", policy.ROBOTS_TOKEN)
    assert not rules.allowed("https://a.com/p", policy.ROBOTS_TOKEN, "MyBot/1.0")


def test_crawl_delay_token_group_beats_star():
    rules = RobotsRules(
        "User-agent: shopify-spy\nCrawl-delay: 2\n\nUser-agent: *\nCrawl-delay: 9\n"
    )
    assert rules.crawl_delay(policy.ROBOTS_TOKEN) == 2.0


def test_crawl_delay_falls_back_to_star():
    rules = RobotsRules("User-agent: OtherBot\nCrawl-delay: 7\n\nUser-agent: *\nCrawl-delay: 1.5\n")
    assert rules.crawl_delay(policy.ROBOTS_TOKEN) == 1.5


@pytest.mark.parametrize(
    ("rate", "gap"),
    [
        ("1/5", 5.0),
        ("1/5s", 5.0),
        ("2/10", 5.0),
        ("1/1m", 60.0),
        ("1/5 0600-0845", 5.0),
        ("1/30#be gentle", 30.0),
    ],
    ids=["bare", "seconds", "two-per", "minute", "window-ignored", "comment"],
)
def test_request_rate_is_a_gap(rate, gap):
    rules = RobotsRules(f"User-agent: *\nRequest-rate: {rate}\n")
    assert rules.crawl_delay(policy.ROBOTS_TOKEN) == gap


def test_request_rate_spelled_with_a_space():
    rules = RobotsRules("User-agent: *\nRequest rate: 1/30\n")
    assert rules.crawl_delay(policy.ROBOTS_TOKEN) == 30.0


def test_longer_of_crawl_delay_and_request_rate_wins():
    both = "User-agent: *\nCrawl-delay: 2\nRequest-rate: 1/10\n"
    assert RobotsRules(both).crawl_delay(policy.ROBOTS_TOKEN) == 10.0
    slower_delay = "User-agent: *\nCrawl-delay: 20\nRequest-rate: 1/10\n"
    assert RobotsRules(slower_delay).crawl_delay(policy.ROBOTS_TOKEN) == 20.0


def test_request_rate_reads_the_token_group():
    rules = RobotsRules(
        "User-agent: shopify-spy\nRequest-rate: 1/3\n\nUser-agent: *\nRequest-rate: 1/30\n"
    )
    assert rules.crawl_delay(policy.ROBOTS_TOKEN) == 3.0


@pytest.mark.parametrize(
    "text",
    [
        None,
        "User-agent: *\nDisallow: /a\n",
        "User-agent: *\nCrawl-delay: 0\n",
        "User-agent: *\nCrawl-delay: -3\n",
        "User-agent: *\nCrawl-delay: abc\n",
        "User-agent: *\nCrawl-delay: nan\n",
        "User-agent: *\nCrawl-delay: inf\n",
        "User-agent: *\nRequest-rate: 0/5\n",
        "User-agent: *\nRequest-rate: 1/0\n",
        "User-agent: *\nRequest-rate: fast\n",
    ],
    ids=[
        "no-robots",
        "no-directive",
        "zero",
        "negative",
        "junk",
        "nan",
        "inf",
        "rate-no-requests",
        "rate-no-time",
        "rate-junk",
    ],
)
def test_crawl_delay_unusable_is_none(text):
    assert RobotsRules(text).crawl_delay(policy.ROBOTS_TOKEN) is None


def test_robots_html_page_has_no_rules():
    rules = RobotsRules("<html><body><h1>404 Not Found</h1></body></html>")
    assert rules.allowed("https://a.com/products.json", "shopify-spy")


def test_robots_sitemaps_keep_values_as_written():
    rules = RobotsRules(
        "User-agent: *\nDisallow: /cart\n"
        "Sitemap: https://a.com/sitemap.xml\n"
        "Sitemap: /sitemaps/index.xml\n"
    )
    assert rules.sitemaps == ["https://a.com/sitemap.xml", "/sitemaps/index.xml"]


@pytest.mark.parametrize("text", [None, "", "User-agent: *\nDisallow: /cart\n"])
def test_robots_without_sitemap_lines_lists_none(text):
    assert RobotsRules(text).sitemaps == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<html><body>Service Unavailable</body></html>", False),
        ("Sitemap: https://a.com/sitemap.xml\n", False),
        ("User-agent: *\nDisallow: /\n", True),
        (None, False),
    ],
)
def test_robots_has_groups(text, expected):
    # Reads Protego's private _user_agents; this fails if an upgrade renames it
    assert RobotsRules(text).has_groups is expected


# Trimmed Cloudflare pages: the interstitial with its challenge script's options, and
# a block page embedding a Turnstile widget
def _interstitial(ctype: str) -> bytes:
    return (
        "<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>"
        "<script>(function(){window._cf_chl_opt={cvId: '3',cZone: 'shop.example',"
        f"cType: '{ctype}',cRay: '8f0e1d2c3b4a5968'}};}}());</script></body></html>"
    ).encode()


_TURNSTILE_PAGE = (
    b"<html><head><title>Verify you are human</title>"
    b'<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer>'
    b'</script></head><body><div class="cf-turnstile"></div></body></html>'
)
_CHALLENGE_HEADER = {"cf-mitigated": "challenge"}


@pytest.mark.parametrize(
    ("status", "headers", "body", "kind"),
    [
        (403, _CHALLENGE_HEADER, _interstitial("non-interactive"), "non-interactive"),
        (403, _CHALLENGE_HEADER, _interstitial("managed"), "managed"),
        (403, {}, _interstitial("interactive"), "interactive"),
        (200, _CHALLENGE_HEADER, _interstitial("managed"), "managed"),
        (403, _CHALLENGE_HEADER, _TURNSTILE_PAGE, "turnstile"),
        (403, {}, _TURNSTILE_PAGE, "turnstile"),
        (403, _CHALLENGE_HEADER, b"<title>Just a moment...</title>", "unknown"),
        (403, {}, b"<h1>Forbidden</h1>", None),
        # A normal page with a Turnstile form, and a status the title alone doesn't make
        # a challenge
        (200, {}, _TURNSTILE_PAGE, None),
        (200, {}, _interstitial("managed"), None),
    ],
)
def test_challenge_kind(status, headers, body, kind):
    response = Response(url="https://shop.example/", status=status, headers=headers, body=body)
    assert challenge_kind(response) == kind


_PX = PERIMETERX_PAGE.encode()
_CF_SCRIPT = b"<script src='/cdn-cgi/challenge-platform/h/b/orchestrate/jsch/v1'></script>"


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        # PerimeterX's block page is one whatever its status
        (307, _PX, "perimeterx"),
        (200, _PX, "perimeterx"),
        (403, _PX, "perimeterx"),
        # Its title alone, or a marker alone, isn't
        (200, b"<html><title>Access to this page has been denied</title></html>", None),
        (200, b"<div id='px-captcha'></div><script src='/px/captcha.js'></script>", None),
        # Cloudflare's interstitial on another status needs its challenge script too
        (200, _interstitial("managed") + _CF_SCRIPT, "managed"),
        # An ordinary redirect or short body
        (307, b"", None),
        (302, b"<html><body>Moved</body></html>", None),
        (200, b"denied", None),
    ],
)
def test_bot_check_pages_whatever_the_status(status, body, kind):
    response = Response(url="https://shop.example/p", status=status, headers={}, body=body)
    assert is_challenge(response) is (kind is not None)
    assert challenge_kind(response) == kind


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        ("perimeterx", "a PerimeterX bot-check page"),
        ("managed", "a Cloudflare managed challenge"),
        ("unknown", "a Cloudflare challenge"),
        (None, "a Cloudflare challenge"),
    ],
)
def test_challenge_name(kind, name):
    assert challenge_name(kind) == name
