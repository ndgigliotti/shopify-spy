import asyncio

import pytest

from shopify_spy import _detect
from shopify_spy._fetch import IMPERSONATE_PROFILES, FetchConnectionError, FetchTimeout, Seq
from shopify_spy._policy import RetryPolicy
from shopify_spy._session import StoreContext
from tests.flow_support import STORE, bulk_url
from tests.test_detect_flow import HOME, ROBOTS, STORE_API_PROBE, woo_page
from tests.test_session import P0, P1, P2, line_of, make_session, proxy_pool


@pytest.mark.parametrize("proxy", [False, True])
async def test_redirect_must_not_confirm_the_probe_trial(proxy):
    limited = (429, "", {"Retry-After": "0"})
    next_url = STORE + "/next"
    session, fetcher = make_session(
        {
            ROBOTS: (404, ""),
            bulk_url(1): Seq([limited, (410, "")]),
            HOME: (302, "", {"Location": "/landing"}),
            STORE + "/landing": (403, ""),
            next_url: Seq([limited, (200, "")]),
        },
        store_url=STORE,
        proxy=proxy_pool(P0, P1, P2).assign(0) if proxy else None,
    )
    fetcher.default_status = 410  # a fallback 404 would confirm the trial
    await _detect.detect(StoreContext(session=session, url=STORE))
    pool = session.proxy if proxy else session.identity
    assert pool.on_trial == pool.current
    await session.get(next_url)
    if proxy:
        assert [line_of(r) for r in fetcher.requests if r.url == next_url] == [1, 1]


@pytest.mark.parametrize("proxy", [False, True])
async def test_probe_refused_only_the_homepage_replacement(proxy):
    switched = asyncio.Event()

    async def home(request):
        if fetcher.count(HOME) == 2:
            switched.set()
        return 403, ""

    async def probe(request):
        await switched.wait()
        status = (503, 429, 404)[fetcher.count(bulk_url(1)) - 1]
        return status, "", {"Retry-After": "0"}

    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        retry=RetryPolicy(retries=2, backoff=False),
        proxy=proxy_pool(P0, P1).assign(0) if proxy else None,
    )
    session.start_bail_clock(1.5)
    async with asyncio.timeout(5):
        assert await _detect.detect(StoreContext(session=session, url=STORE)) == "woocommerce"
    key = line_of if proxy else lambda r: r.identity.impersonate
    first, second = (0, 1) if proxy else IMPERSONATE_PROFILES[:2]
    assert [key(r) for r in fetcher.requests if r.url == bulk_url(1)] == [first, second, second]
    assert [key(r) for r in fetcher.requests if r.url == STORE_API_PROBE] == [first]
    assert not (session.proxy if proxy else session.identity).stopped


@pytest.mark.parametrize("proxy", [False, True])
async def test_products_confirmation_after_robots_refusal(proxy):
    limited = (429, "", {"Retry-After": "0"})
    busy = (503, "", {"Retry-After": "0"})
    missing = (404, "")
    session, fetcher = make_session(
        {
            ROBOTS: Seq(
                [limited, (200, "User-agent: *\nAllow: /")] if proxy else [busy, busy, limited]
            ),
            bulk_url(1): Seq([limited, missing]) if proxy else missing,
            HOME: (403, ""),
            STORE_API_PROBE: woo_page(1),
        },
        store_url=STORE,
        retry=RetryPolicy(retries=2, backoff=False),
        proxy=proxy_pool(P0, P1).assign(0) if proxy else None,
    )
    assert await _detect.detect(StoreContext(session=session, url=STORE)) == "woocommerce"
    key = line_of if proxy else lambda r: r.identity.impersonate
    first = 0 if proxy else IMPERSONATE_PROFILES[0]
    assert [key(r) for r in fetcher.requests if r.url == ROBOTS] == (
        [0, 1] if proxy else [first] * 3
    )
    assert [key(r) for r in fetcher.requests if r.url == bulk_url(1)] == (
        [1, 0] if proxy else [first]
    )
    assert [key(r) for r in fetcher.requests if r.url == STORE_API_PROBE] == [first]
    assert not (session.proxy if proxy else session.identity).stopped


async def test_bench_preserves_the_bench_but_not_the_homepage_stop():
    proxy = proxy_pool(P0, P1, P2).assign(0)
    refused = (403, "")
    session, fetcher = make_session(
        {
            bulk_url(1): Seq([(429, "", {"Retry-After": "0"}), (410, "")]),
            HOME: Seq([refused, (407, ""), refused]),
            STORE_API_PROBE: woo_page(1),
        },
        store_url=STORE,
        retry=RetryPolicy(retries=2, backoff=False),
        proxy=proxy,
    )
    assert await _detect.detect(StoreContext(session=session, url=STORE)) == "woocommerce"
    assert [line_of(r) for r in fetcher.requests if r.url == HOME][:3] == [1, 1, 2]
    assert [line_of(r) for r in fetcher.requests if r.url == STORE_API_PROBE] == [2]
    assert not proxy.stopped
    assert proxy.rotates


async def test_exhausted_robots_retry_does_not_reject_products_profile():
    busy = (503, "", {"Retry-After": "0"})
    session, fetcher = make_session(
        {
            ROBOTS: Seq([busy, busy, (429, "", {"Retry-After": "0"})]),
            bulk_url(1): (410, ""),
            HOME: (403, ""),
            STORE_API_PROBE: woo_page(1),
        },
        store_url=STORE,
        retry=RetryPolicy(retries=2, backoff=False),
    )
    assert await _detect.detect(StoreContext(session=session, url=STORE)) == "woocommerce"
    assert fetcher.count(ROBOTS) == 3
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [
        IMPERSONATE_PROFILES[0]
    ]


@pytest.mark.parametrize("redirect_probe", [False, True], ids=["confirmed", "fallback"])
async def test_choose_profile_across_homepage_redirect(redirect_probe):
    # Home moves p0 -> p1. Its redirect clears the trial, permitting a switch to p2.
    # Either home switches again and products confirms p2, or products switches
    # and exhausts p1 and p2, leaving p0 as the only unrefused fallback.
    p0, p1, p2 = IMPERSONATE_PROFILES[:3]
    ready, done = asyncio.Event(), asyncio.Event()
    limited = (429, "", {"Retry-After": "0"})
    refused = (403, "")
    expected = p0 if redirect_probe else p2

    async def landing(request):
        if redirect_probe:
            ready.set()
            await done.wait()
        elif request.identity.impersonate == p2:
            ready.set()
        return refused

    async def products(request):
        await ready.wait()
        if redirect_probe:
            return 302, "", {"Location": "/next"}
        return limited if request.identity.impersonate == p0 else (404, "")

    async def follow(request):
        if fetcher.count(STORE + "/next") < 3:
            return limited
        done.set()
        return 404, ""

    def api(request):
        return woo_page(1) if request.identity.impersonate == expected else refused

    session, fetcher = make_session(
        {
            HOME: Seq([refused, (302, "", {"Location": "/landing"})]),
            STORE + "/landing": landing,
            bulk_url(1): products,
            STORE + "/next": follow,
            STORE_API_PROBE: api,
        },
        store_url=STORE,
        retry=RetryPolicy(retries=2, backoff=False),
    )
    session.start_bail_clock(2)
    async with asyncio.timeout(5):
        result = await _detect.detect(StoreContext(session=session, url=STORE))
    assert [
        r.identity.impersonate for r in fetcher.requests if r.url in (bulk_url(1), STORE + "/next")
    ] == ([p0, p1, p2, p2] if redirect_probe else [p0, p2])
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [
        expected
    ]
    assert result == "woocommerce"
    assert not session.identity.stopped


async def test_probe_adopts_proxy_before_homepage_retry_finishes():
    retrying, answered = asyncio.Event(), asyncio.Event()

    async def products(request):
        if line_of(request) == 0:
            await retrying.wait()
            raise FetchTimeout("slow products")
        answered.set()
        return 404, ""

    async def home(request):
        if line_of(request) == 1:
            retrying.set()
            await answered.wait()
            raise FetchConnectionError("reset")
        return 403, ""

    session, fetcher = make_session(
        {bulk_url(1): products, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        proxy=proxy_pool(P0, P1).assign(0),
        retry=RetryPolicy(retries=1, backoff=False),
    )
    session.start_bail_clock(2)
    async with asyncio.timeout(5):
        assert await _detect.detect(StoreContext(session=session, url=STORE)) == "woocommerce"
    assert [line_of(r) for r in fetcher.requests if r.url == bulk_url(1)] == [0, 1]
    assert [line_of(r) for r in fetcher.requests if r.url == STORE_API_PROBE] == [1]
