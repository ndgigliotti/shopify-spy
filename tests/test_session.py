"""Tests for StoreSession and HostRegistry against FakeFetcher."""

import asyncio
import email.utils
import ipaddress
import re
import time
import urllib.parse
from collections import Counter

import pytest

from shopify_spy import _address
from shopify_spy._fetch import (
    FakeFetcher,
    FetchConnectionError,
    FetchProxyAuthError,
    FetchProxyFailed,
    FetchProxyUnreachable,
    FetchTimeout,
    FetchTLSError,
    FetchUndecodable,
    Response,
    Seq,
)
from shopify_spy._policy import IdentityPool, RetryPolicy, ThrottleSettings, now
from shopify_spy._proxies import ProxyPool, parse_proxy_lines
from shopify_spy._results import StoreStatus, diagnose
from shopify_spy._runner import _direct_resolver
from shopify_spy._session import (
    DETECT_PROBE,
    DETECT_PRODUCTS,
    IMAGE,
    MAX_REDIRECTS,
    MYSHOPIFY,
    PROBE,
    HostRegistry,
    RequestFailed,
    RequestKind,
    ShutdownRequested,
    SingleFlight,
    StoreContext,
    StoreSession,
    StoreStats,
)
from shopify_spy._session import STORE as STORE_KIND
from shopify_spy._utils import canonicalize_url
from shopify_spy._woocommerce import VARIATIONS
from tests.flow_support import BOT_CHECK, PERIMETERX_PAGE
from tests.test_address import NON_PUBLIC_URLS, PUBLIC_URLS

STORE = "https://shop.test"
DISALLOW_PRIVATE = (200, "User-agent: *\nDisallow: /private\n")


def make_session(
    routes=None,
    *,
    robots=True,
    retry=None,
    identity=None,
    registry=None,
    store_url="https://shop.example",
    resolver=None,
    request_timeout=5,
    proxy=None,
) -> tuple[StoreSession, FakeFetcher]:
    fetcher = FakeFetcher(routes or {})
    registry = registry or HostRegistry(
        concurrent_requests=16,
        throttle=ThrottleSettings(enabled=False),
        respect_robots_txt=robots,
        resolver=resolver,
    )
    session = StoreSession(
        fetcher=fetcher,
        registry=registry,
        retry=retry or RetryPolicy(retries=2, backoff=False),
        identity=identity or IdentityPool(),
        request_timeout=request_timeout,
        store_url=store_url,
        proxy=proxy,
    )
    return session, fetcher


async def get(session, url, **kwargs):
    async with asyncio.timeout(2):
        return await session.get(url, **kwargs)


# --- Dedupe ---------------------------------------------------------------------------


async def test_duplicate_url_skipped():
    session, fetcher = make_session({f"{STORE}/p?a=1&b=2": (200, "ok")})
    first = await get(session, f"{STORE}/p?a=1&b=2")
    second = await get(session, f"{STORE}/p?b=2&a=1#top")
    assert first.status == 200
    assert second is None
    assert session.stats.duplicates == 1
    assert fetcher.count(f"{STORE}/p?a=1&b=2") == 1


async def test_kind_without_dedupe_fetches_again():
    session, fetcher = make_session({f"{STORE}/p": (200, "ok")})
    await get(session, f"{STORE}/p")
    assert (await get(session, f"{STORE}/p", kind=PROBE)).status == 200
    assert fetcher.count(f"{STORE}/p") == 2
    assert session.stats.duplicates == 0


# --- robots.txt -----------------------------------------------------------------------


async def test_robots_disallow_returns_none_and_counts_store_only():
    session, fetcher = make_session({f"{STORE}/robots.txt": DISALLOW_PRIVATE})
    assert await get(session, f"{STORE}/private/1") is None
    assert session.stats.robots_disallowed == 1
    assert await get(session, f"{STORE}/private/2", kind=PROBE) is None
    assert await get(session, f"{STORE}/private/3", kind=IMAGE) is None
    assert session.stats.robots_disallowed == 1
    assert all("/private" not in r.url for r in fetcher.requests)


async def test_robots_fetched_once_per_origin_under_concurrency():
    async def slow_robots(request):
        await asyncio.sleep(0.05)
        return DISALLOW_PRIVATE

    session, fetcher = make_session({f"{STORE}/robots.txt": slow_robots})
    async with asyncio.timeout(2):
        results = await asyncio.gather(
            *(session.get(f"{STORE}/page/{i}") for i in range(5)),
            session.get(f"{STORE}/private/x"),
        )
    assert fetcher.count(f"{STORE}/robots.txt") == 1
    assert [r.status for r in results[:5]] == [404] * 5
    assert results[5] is None


async def test_robots_redirected_to_another_origin_are_that_origins_rules_too(caplog):
    caplog.set_level("INFO", logger="shopify_spy")
    apex = "https://apex.test"
    session, fetcher = make_session(
        {
            f"{STORE}/robots.txt": (301, "", {"Location": f"{apex}/robots.txt"}),
            f"{apex}/robots.txt": (200, "User-agent: *\nDisallow: /private\nCrawl-delay: 2\n"),
        }
    )
    async with asyncio.timeout(2):
        assert await session.get(f"{STORE}/private/1") is None
        assert await session.get(f"{apex}/private/1") is None
    assert fetcher.count(f"{apex}/robots.txt") == 1
    assert session.registry.slot(apex).crawl_delay == 2.0
    delays = [r.getMessage() for r in caplog.records if "robots.txt delay" in r.getMessage()]
    assert delays == [
        f"Using robots.txt delay of 2s for {STORE}",
        f"Using robots.txt delay of 2s for {apex}",
    ]


async def test_robots_redirect_leaves_rules_the_target_origin_already_has():
    apex = "https://apex.test"
    session, fetcher = make_session(
        {
            f"{STORE}/robots.txt": (301, "", {"Location": f"{apex}/robots.txt"}),
            f"{apex}/robots.txt": Seq([DISALLOW_PRIVATE, (200, "User-agent: *\nAllow: /\n")]),
        }
    )
    async with asyncio.timeout(2):
        assert await session.get(f"{apex}/private/1") is None
        assert (await session.get(f"{STORE}/private/1")).status == 404
        assert await session.get(f"{apex}/private/2") is None
    assert fetcher.count(f"{apex}/robots.txt") == 2


async def test_robots_404_html_body_allows():
    session, _ = make_session(
        {
            f"{STORE}/robots.txt": (404, "<html><body>Not Found</body></html>"),
            f"{STORE}/private": (200, "ok"),
        }
    )
    assert (await get(session, f"{STORE}/private")).status == 200


async def test_robots_error_status_body_still_parsed():
    # Scrapy parses whatever body comes back, even on a 4xx
    session, _ = make_session({f"{STORE}/robots.txt": (404, "User-agent: *\nDisallow: /\n")})
    assert await get(session, f"{STORE}/anything") is None


async def test_robots_transport_error_allows():
    session, fetcher = make_session(
        {
            f"{STORE}/robots.txt": FetchConnectionError("refused"),
            f"{STORE}/page": (200, "ok"),
        }
    )
    assert (await get(session, f"{STORE}/page")).status == 200
    assert fetcher.count(f"{STORE}/robots.txt") == 3  # retried, then given up


async def test_robots_not_counted_in_store_stats():
    session, _ = make_session({f"{STORE}/robots.txt": (200, ""), f"{STORE}/p": (200, "ok")})
    await get(session, f"{STORE}/p")
    assert session.stats.responses == 1
    assert session.stats.by_status == {200: 1}


def unreachable_warnings(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and "couldn't be fetched" in r.getMessage()
    ]


@pytest.mark.parametrize(
    ("robots", "reason"),
    [
        (FetchConnectionError("refused"), "refused"),
        (Seq([(503, "<html>down</html>")]), "HTTP 503"),
        (Seq([(429, "<html>slow down</html>")]), "HTTP 429"),
        (Seq([(430, "<html>slow down</html>")]), "HTTP 430"),
    ],
)
async def test_robots_that_fails_for_good_is_recorded_once_and_allows(robots, reason, caplog):
    session, fetcher = make_session(
        {f"{STORE}/robots.txt": robots, f"{STORE}/a": (200, "ok"), f"{STORE}/b": (200, "ok")}
    )
    assert (await get(session, f"{STORE}/a")).status == 200
    assert (await get(session, f"{STORE}/b")).status == 200
    assert fetcher.count(f"{STORE}/robots.txt") == 3  # retried, then given up
    assert session.stats.robots_unreachable == {STORE}
    [warning] = unreachable_warnings(caplog)
    assert warning.startswith(f"robots.txt for {STORE} couldn't be fetched (")
    assert reason in warning
    assert warning.endswith("; its rules weren't applied")


async def test_robots_redirect_to_a_refused_destination_is_recorded(caplog):
    session, _ = make_session(
        {
            f"{PUBLIC_STORE}/robots.txt": (302, "", {"Location": METADATA}),
            f"{PUBLIC_STORE}/p": (200, "ok"),
        }
    )
    assert (await get(session, f"{PUBLIC_STORE}/p")).status == 200
    assert session.stats.robots_unreachable == {PUBLIC_STORE}
    [warning] = unreachable_warnings(caplog)
    assert "refused" in warning


@pytest.mark.parametrize("status", [430, 503])
async def test_robots_error_with_rules_in_its_body_is_applied_not_recorded(status, caplog):
    session, _ = make_session({f"{STORE}/robots.txt": (status, "User-agent: *\nDisallow: /\n")})
    assert await get(session, f"{STORE}/p") is None
    assert session.stats.robots_unreachable == set()
    assert unreachable_warnings(caplog) == []


async def test_robots_bot_check_page_is_unreachable(caplog):
    session, fetcher = make_session({f"{STORE}/robots.txt": BOT_CHECK, f"{STORE}/p": (200, "ok")})
    assert (await get(session, f"{STORE}/p")).status == 200
    assert fetcher.count(f"{STORE}/robots.txt") == 1
    assert session.stats.robots_unreachable == {STORE}
    [warning] = unreachable_warnings(caplog)
    assert "bot-check page (307)" in warning


async def test_robots_404_is_missing_not_unreachable(caplog):
    session, _ = make_session({f"{STORE}/robots.txt": (404, "<html>nope</html>")})
    await get(session, f"{STORE}/p")
    assert session.stats.robots_unreachable == set()
    assert unreachable_warnings(caplog) == []


async def test_robots_unreachable_not_recorded_when_ignored(caplog):
    session, _ = make_session(
        {f"{STORE}/robots.txt": FetchConnectionError("refused"), f"{STORE}/p": (200, "ok")},
        robots=False,
    )
    await get(session, f"{STORE}/p")
    # The generic adapter still reads robots.txt for its Sitemap: lines
    await session.registry.robots(f"{STORE}/p", session)
    assert session.stats.robots_unreachable == set()
    assert unreachable_warnings(caplog) == []


async def test_robots_keyed_by_origin_including_port():
    session, fetcher = make_session(
        {
            "http://127.0.0.1:8001/robots.txt": (200, "User-agent: *\nDisallow: /x\n"),
            "http://127.0.0.1:8002/robots.txt": (200, "User-agent: *\nDisallow: /y\n"),
            "http://127.0.0.1:8001/y": (200, "ok"),
            "http://127.0.0.1:8002/x": (200, "ok"),
        },
        store_url="http://127.0.0.1:8001",
    )
    assert await get(session, "http://127.0.0.1:8001/x") is None
    assert (await get(session, "http://127.0.0.1:8001/y")).status == 200
    assert (await get(session, "http://127.0.0.1:8002/x")).status == 200
    assert await get(session, "http://127.0.0.1:8002/y") is None
    assert fetcher.count("http://127.0.0.1:8001/robots.txt") == 1
    assert fetcher.count("http://127.0.0.1:8002/robots.txt") == 1


SHOPIFY_SPY_DISALLOW_ALL = (200, "User-agent: shopify-spy\nDisallow: /\n")


@pytest.mark.parametrize(
    "identity", [None, IdentityPool(user_agent="MyBot/1.0")], ids=["profile", "custom-ua"]
)
async def test_robots_token_group_applies_whatever_user_agent_is_sent(identity):
    session, fetcher = make_session(
        {f"{STORE}/robots.txt": SHOPIFY_SPY_DISALLOW_ALL, f"{STORE}/p": (200, "ok")},
        identity=identity,
    )
    assert await get(session, f"{STORE}/p") is None
    assert fetcher.count(f"{STORE}/p") == 0


async def test_robots_custom_user_agent_group_applies_too():
    robots = (
        200,
        "User-agent: MyBot\nDisallow: /p\nCrawl-delay: 4\n\nUser-agent: *\nCrawl-delay: 1\n",
    )
    session, _ = make_session(
        {f"{STORE}/robots.txt": robots, f"{STORE}/p": (200, "ok")},
        identity=IdentityPool(user_agent="MyBot/1.0"),
    )
    assert await get(session, f"{STORE}/p") is None
    assert session.registry.slot(STORE).crawl_delay == 4.0


async def test_robots_rotating_profile_ignores_other_agents_groups():
    robots = (200, "User-agent: Mozilla\nDisallow: /\n")
    session, _ = make_session({f"{STORE}/robots.txt": robots, f"{STORE}/p": (200, "ok")})
    assert (await get(session, f"{STORE}/p")) is not None


async def test_robots_ignored_when_disabled():
    session, fetcher = make_session(
        {f"{STORE}/robots.txt": DISALLOW_PRIVATE, f"{STORE}/private": (200, "ok")}, robots=False
    )
    assert (await get(session, f"{STORE}/private")).status == 200
    assert fetcher.count(f"{STORE}/robots.txt") == 0


async def test_robots_allows_counts_nothing():
    session, fetcher = make_session({f"{STORE}/robots.txt": DISALLOW_PRIVATE})
    assert not await session.robots_allows(f"{STORE}/private/1")
    assert await session.robots_allows(f"{STORE}/public")
    assert session.stats.robots_disallowed == 0
    assert session.stats.responses == 0
    assert fetcher.count(f"{STORE}/robots.txt") == 1
    assert not any("/private" in r.url or "/public" in r.url for r in fetcher.requests)
    # Not recorded either: get still requests (and here skips) the URL itself
    assert await get(session, f"{STORE}/private/1") is None
    assert session.stats.robots_disallowed == 1


async def test_robots_allows_everything_when_ignored():
    session, fetcher = make_session({f"{STORE}/robots.txt": DISALLOW_PRIVATE}, robots=False)
    assert await session.robots_allows(f"{STORE}/private")
    assert fetcher.count(f"{STORE}/robots.txt") == 0


async def test_already_requested_reports_requested_urls_and_records_nothing():
    session, fetcher = make_session(
        {
            f"{STORE}/a": (301, "", {"Location": "/b"}),
            f"{STORE}/b": (200, "ok"),
            f"{STORE}/c": (200, "ok"),
        }
    )
    assert not session.already_requested(f"{STORE}/c")
    assert not session.already_requested(f"{STORE}/c")
    await get(session, f"{STORE}/a")
    assert session.already_requested(f"{STORE}/a")
    assert session.already_requested(f"{STORE}/b#top")  # the redirect target
    assert (await get(session, f"{STORE}/c")).status == 200
    assert session.stats.duplicates == 0
    assert fetcher.count(f"{STORE}/c") == 1


async def test_already_requested_is_false_for_an_invalid_url():
    session, _ = make_session()
    assert not session.already_requested("https://[::1/x")
    with pytest.raises(RequestFailed, match="invalid URL"):
        await get(session, "https://[::1/x")


# --- Redirects ------------------------------------------------------------------------


async def test_redirects_followed_hop_by_hop():
    session, fetcher = make_session(
        {
            f"{STORE}/a": (301, "", {"Location": "/b"}),
            f"{STORE}/b": (302, "", {"Location": "https://www.shop.test/c"}),
            "https://www.shop.test/c": (200, "final"),
        }
    )
    response = await get(session, f"{STORE}/a")
    assert response.status == 200
    assert (response.url, response.text) == ("https://www.shop.test/c", "final")
    assert session.stats.responses == 3
    assert session.stats.by_status == {301: 1, 302: 1, 200: 1}
    assert session.stats.successes == 1
    # The new origin's robots.txt was consulted for the last hop
    assert fetcher.count("https://www.shop.test/robots.txt") == 1


async def test_get_headers_sent_on_every_hop():
    session, fetcher = make_session(
        {
            f"{STORE}/a": (301, "", {"Location": "/b"}),
            f"{STORE}/b": (200, "{}"),
        }
    )
    headers = {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
    assert (await get(session, f"{STORE}/a", headers=headers)).status == 200
    hops = [r for r in fetcher.requests if not r.url.endswith("/robots.txt")]
    assert [r.url for r in hops] == [f"{STORE}/a", f"{STORE}/b"]
    for request in hops:
        assert request.headers["X-Requested-With"] == "XMLHttpRequest"
        assert request.headers["Accept"] == "application/json"
    # Dedupe is by URL alone
    assert await get(session, f"{STORE}/a", headers={"X-Other": "1"}) is None


async def test_redirect_to_disallowed_host_returns_none():
    session, fetcher = make_session(
        {
            f"{STORE}/go": (302, "", {"Location": "https://other.test/secret"}),
            "https://other.test/robots.txt": (200, "User-agent: *\nDisallow: /secret\n"),
            "https://other.test/secret": (200, "nope"),
        }
    )
    assert await get(session, f"{STORE}/go") is None
    assert session.stats.robots_disallowed == 1
    assert fetcher.count("https://other.test/secret") == 0


async def test_too_many_redirects_raises():
    routes = {f"{STORE}/r{i}": (301, "", {"Location": f"/r{i + 1}"}) for i in range(25)}
    session, fetcher = make_session(routes)
    with pytest.raises(RequestFailed):
        await get(session, f"{STORE}/r0")
    assert fetcher.count(f"{STORE}/r{MAX_REDIRECTS}") == 1


@pytest.mark.parametrize(
    "routes",
    [
        # dauntbooks.co.uk's robots.txt redirects to itself
        {f"{STORE}/robots.txt": (301, "", {"Location": f"{STORE}/robots.txt"})},
        # squadronnostalgia.com's bounces between two URLs
        {
            f"{STORE}/robots.txt": (301, "", {"Location": "/robots.txt/"}),
            f"{STORE}/robots.txt/": (301, "", {"Location": "/robots.txt"}),
        },
    ],
    ids=["self", "two-urls"],
)
async def test_robots_redirect_loop_is_unreachable(routes, caplog):
    session, fetcher = make_session({**routes, f"{STORE}/p": (200, "ok")})
    assert (await get(session, f"{STORE}/p")).status == 200
    for url in routes:
        assert fetcher.count(url) == 2
    assert session.stats.robots_unreachable == {STORE}
    [warning] = unreachable_warnings(caplog)
    assert "redirect loop" in warning


async def test_redirect_loop_raises_for_a_kind_without_dedupe():
    session, fetcher = make_session({f"{STORE}/loop": (302, "", {"Location": "/loop"})})
    with pytest.raises(RequestFailed, match="redirect loop"):
        await get(session, f"{STORE}/loop", kind=PROBE)
    assert fetcher.count(f"{STORE}/loop") == 2


async def test_redirect_back_to_the_same_url_once_is_followed():
    # A bounce that sets a cookie and sends the client back to the URL it asked for
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(302, "", {"Location": "/p", "Set-Cookie": "a=1"}), (200, "ok")])}
    )
    response = await get(session, f"{STORE}/p", kind=PROBE)
    assert (response.status, response.text) == (200, "ok")
    assert fetcher.count(f"{STORE}/p") == 2


async def test_redirect_to_an_already_requested_url_is_a_duplicate():
    # Like Scrapy's dupefilter: a loop, or several URLs redirecting to one page
    session, fetcher = make_session({f"{STORE}/loop": (302, "", {"Location": "/loop"})})
    assert await get(session, f"{STORE}/loop") is None
    assert fetcher.count(f"{STORE}/loop") == 1
    assert session.stats.duplicates == 1


async def test_unparseable_redirect_location_returns_the_redirect():
    session, _ = make_session({f"{STORE}/x": (302, "", {"Location": "http://[::1"})})
    assert (await get(session, f"{STORE}/x")).status == 302


async def test_twenty_redirects_are_allowed():
    routes = {f"{STORE}/r{i}": (301, "", {"Location": f"/r{i + 1}"}) for i in range(20)}
    routes[f"{STORE}/r20"] = (200, "ok")
    session, _ = make_session(routes)
    assert (await get(session, f"{STORE}/r0")).status == 200


async def test_non_http_location_returned_as_is():
    session, _ = make_session({f"{STORE}/m": (302, "", {"Location": "mailto:a@b.test"})})
    response = await get(session, f"{STORE}/m")
    assert response.status == 302


async def test_known_response_reused_for_the_first_url_or_a_redirect_hop():
    landed = Response(f"{STORE}/usa/", 200, {}, b"home")
    known = {canonicalize_url(landed.url): landed}
    session, fetcher = make_session({f"{STORE}/": (301, "", {"Location": "/usa/"})})
    assert await get(session, f"{STORE}/usa/", kind=PROBE, known=known) is landed
    assert await get(session, f"{STORE}/", kind=PROBE, known=known) is landed
    assert fetcher.count(f"{STORE}/") == 1
    assert fetcher.count(f"{STORE}/usa/") == 0


async def test_follow_redirects_false_returns_redirect():
    session, fetcher = make_session({f"{STORE}/a": (301, "", {"Location": "/b"})})
    response = await get(session, f"{STORE}/a", follow_redirects=False)
    assert response.status == 301
    assert fetcher.count(f"{STORE}/b") == 0


# --- Non-public destinations ----------------------------------------------------------

PUBLIC_STORE = "https://shop.example"
METADATA = "http://169.254.169.254/latest/meta-data/iam/security-credentials/"


def static_resolver(table, calls=None):
    """A resolver mapping hostnames to address lists; unknown names fail ([])."""

    async def resolver(url):
        host = urllib.parse.urlsplit(url).hostname
        if calls is not None:
            calls.append(host)
        return [ipaddress.ip_address(a) for a in table.get(host, [])]

    return resolver


def robots_of(url):
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}/robots.txt"


async def test_redirect_to_metadata_address_refused(caplog):
    session, fetcher = make_session(
        {f"{PUBLIC_STORE}/products.json": (302, "", {"Location": METADATA})}
    )
    with pytest.raises(RequestFailed) as excinfo:
        await get(session, f"{PUBLIC_STORE}/products.json")
    assert excinfo.value.cause == "refused: 169.254.169.254 is not a public address"
    assert not [r.url for r in fetcher.requests if "169.254.169.254" in r.url]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == [f"Refused request to {METADATA}: 169.254.169.254 is not a public address"]


@pytest.mark.parametrize("url", NON_PUBLIC_URLS)
async def test_non_public_destination_refused(url):
    session, fetcher = make_session({url: (200, "secret"), robots_of(url): (200, "")})
    with pytest.raises(RequestFailed) as excinfo:
        await get(session, url)
    assert excinfo.value.cause.startswith("refused:")
    assert fetcher.count(url) == 0
    assert fetcher.count(robots_of(url)) == 0
    assert session.stats.requests == 0


@pytest.mark.parametrize("url", PUBLIC_URLS)
async def test_public_destination_fetched(url):
    session, fetcher = make_session({url: (200, "ok")})
    assert (await get(session, url)).status == 200
    assert fetcher.count(url) == 1


@pytest.mark.parametrize(
    ("store_url", "resolver"),
    [
        ("http://127.0.0.1:8001", None),
        ("http://localhost:8000", None),
        ("http://lan.test", static_resolver({"lan.test": ["192.168.1.10"]})),
    ],
)
@pytest.mark.parametrize("target", ["http://localhost:8001/", "http://10.0.0.5/"])
async def test_private_store_may_reach_private_addresses(store_url, resolver, target):
    session, fetcher = make_session(
        {f"{store_url}/go": (302, "", {"Location": target}), target: (200, "ok")},
        store_url=store_url,
        resolver=resolver,
    )
    assert (await get(session, f"{store_url}/go")).status == 200
    assert fetcher.count(target) == 1


async def test_hostname_resolving_to_private_address_refused():
    calls = []
    session, fetcher = make_session(
        {f"{PUBLIC_STORE}/go": (302, "", {"Location": "https://internal.test/x"})},
        resolver=static_resolver(
            {"shop.example": ["8.8.8.8"], "internal.test": ["10.0.0.5"]}, calls
        ),
    )
    with pytest.raises(RequestFailed) as excinfo:
        await get(session, f"{PUBLIC_STORE}/go")
    assert excinfo.value.cause == (
        "refused: internal.test resolves to 10.0.0.5, not a public address"
    )
    assert not [r.url for r in fetcher.requests if "internal.test" in r.url]
    # The store origin is checked for private status and requested: one lookup
    assert calls == ["shop.example", "internal.test"]


async def test_hostname_with_mixed_answers_refused():
    session, fetcher = make_session(
        resolver=static_resolver({"mixed.test": ["8.8.8.8", "10.0.0.5"]})
    )
    with pytest.raises(RequestFailed, match="resolves to 10.0.0.5"):
        await get(session, "https://mixed.test/x")
    assert fetcher.requests == []


async def test_failed_lookup_not_refused():
    session, fetcher = make_session(
        {"https://nowhere.test/x": FetchConnectionError("no such host")},
        resolver=static_resolver({}),
    )
    with pytest.raises(RequestFailed) as excinfo:
        await get(session, "https://nowhere.test/x")
    assert isinstance(excinfo.value.cause, FetchConnectionError)
    assert fetcher.count("https://nowhere.test/x") == 3


async def test_origin_resolved_once():
    calls = []
    session, fetcher = make_session(
        {"https://cdn.test/a": (200, "a"), "https://cdn.test/b": (200, "b")},
        resolver=static_resolver({"cdn.test": ["8.8.8.8"]}, calls),
    )
    await get(session, "https://cdn.test/a")
    await get(session, "https://cdn.test/b")
    assert calls.count("cdn.test") == 1
    assert fetcher.count("https://cdn.test/b") == 1


async def test_without_resolver_names_are_not_looked_up():
    session, fetcher = make_session(
        {
            f"{PUBLIC_STORE}/go": (302, "", {"Location": "https://internal.test/x"}),
            "https://internal.test/x": (200, "ok"),
        }
    )
    assert (await get(session, f"{PUBLIC_STORE}/go")).status == 200
    assert fetcher.count("https://internal.test/x") == 1
    with pytest.raises(RequestFailed, match="refused"):
        await get(session, "http://10.0.0.5/")
    with pytest.raises(RequestFailed, match="refused"):
        await get(session, "http://localhost/")


async def test_store_with_mixed_answers_is_not_private():
    session, fetcher = make_session(
        {
            "https://shop.test/": (200, "home"),
            "https://shop.test/go": (
                302,
                "",
                {"Location": "http://169.254.169.254/latest/meta-data/"},
            ),
        },
        store_url="https://shop.test",
        resolver=static_resolver({"shop.test": ["8.8.8.8", "10.0.0.5"]}),
    )
    with pytest.raises(RequestFailed, match="refused: shop.test resolves to 10.0.0.5"):
        await get(session, "https://shop.test/")
    with pytest.raises(RequestFailed, match="refused"):
        await get(session, "https://shop.test/go")
    assert not [r.url for r in fetcher.requests if "169.254.169.254" in r.url]
    assert fetcher.requests == []
    status = diagnose(
        items=0, errored=False, truncated=False, finish_reason="finished", stats=session.stats
    )
    assert status is StoreStatus.no_response


async def test_stalled_lookup_counts_as_failed():
    calls = []

    async def slow(url):
        calls.append(url)
        await asyncio.sleep(5)
        return [ipaddress.ip_address("10.0.0.5")]

    session, fetcher = make_session(
        {"https://slow.test/x": (200, "ok"), "https://slow.test/y": (200, "ok")},
        resolver=slow,
        request_timeout=0.2,
    )
    async with asyncio.timeout(1):
        assert (await session.get("https://slow.test/x")).status == 200
        assert (await session.get("https://slow.test/y")).status == 200
    assert fetcher.count("https://slow.test/x") == 1
    # The store's own lookup stalls too; each origin waits once
    assert calls == ["https://shop.example", "https://slow.test/x"]


async def test_direct_resolver_skips_proxied_urls(clean_proxy_env):
    calls = []

    async def stub(url):
        calls.append(url)
        return [ipaddress.ip_address("10.0.0.5")]

    clean_proxy_env.setattr(_address, "resolve", stub)
    clean_proxy_env.setenv("HTTPS_PROXY", "http://proxy.test:3128")
    clean_proxy_env.setenv("NO_PROXY", "direct.test")

    assert await _direct_resolver("http://proxy.test:3128")("https://direct.test/") == []
    resolver = _direct_resolver(None)
    assert await resolver("https://proxied.test/") == []
    assert await resolver("https://direct.test/") == [ipaddress.ip_address("10.0.0.5")]
    assert calls == ["https://direct.test/"]


# --- Retries --------------------------------------------------------------------------


async def test_retries_on_retryable_statuses_then_succeeds():
    session, fetcher = make_session({f"{STORE}/p": Seq([(503, ""), (429, ""), (200, "ok")])})
    response = await get(session, f"{STORE}/p")
    assert response.status == 200
    assert fetcher.count(f"{STORE}/p") == 3
    assert session.stats.by_status == {503: 1, 429: 1, 200: 1}


async def test_retries_exhausted_returns_last_response():
    session, fetcher = make_session({f"{STORE}/p": (500, "boom")})
    response = await get(session, f"{STORE}/p")
    assert response.status == 500
    assert fetcher.count(f"{STORE}/p") == 3


async def test_non_retryable_status_returned_immediately():
    session, fetcher = make_session({f"{STORE}/p": (404, "")})
    assert (await get(session, f"{STORE}/p")).status == 404
    assert fetcher.count(f"{STORE}/p") == 1


async def test_403_with_fixed_user_agent_keeps_it():
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(403, ""), (200, "ok")])},
        robots=False,
        identity=IdentityPool(user_agent="fixed/1.0"),
    )
    await get(session, f"{STORE}/p")
    assert [r.identity.user_agent for r in fetcher.requests] == ["fixed/1.0", "fixed/1.0"]


async def test_403_on_non_rotating_kind_is_final():
    session, fetcher = make_session({f"{STORE}/p": Seq([(403, ""), (200, "ok")])}, robots=False)
    assert (await get(session, f"{STORE}/p", kind=VARIATIONS)).status == 403
    assert fetcher.count(f"{STORE}/p") == 1


async def test_429_with_fixed_user_agent_keeps_it():
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(429, ""), (200, "ok")])},
        robots=False,
        identity=IdentityPool(user_agent="fixed/1.0"),
    )
    await get(session, f"{STORE}/p")
    assert [r.identity.user_agent for r in fetcher.requests] == ["fixed/1.0", "fixed/1.0"]


def refuse_first_together(refusal):
    """A route for two URLs: both first requests get ``refusal`` once both are in flight."""
    both_arrived = asyncio.Event()
    calls: dict[str, int] = {}

    async def route(request):
        calls[request.url] = calls.get(request.url, 0) + 1
        if calls[request.url] > 1:
            return (200, "ok")
        if len(calls) == 2:
            both_arrived.set()
        await both_arrived.wait()
        return refusal

    return route


PROFILES = ("chrome", "safari", "firefox")


def profiles_sent(fetcher, needle=""):
    return [r.identity.impersonate for r in fetcher.requests if needle in r.url]


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("kind", [STORE_KIND, PROBE])
async def test_refusal_switches_to_the_next_profile(status, kind, caplog):
    caplog.set_level("INFO", logger="shopify_spy")
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(status, ""), (200, "ok")])},
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p", kind=kind)).status == 200
    assert profiles_sent(fetcher) == ["chrome", "safari"]
    assert {r.identity.user_agent for r in fetcher.requests} == {None}
    assert session.stats.identity_changes == 1
    assert "Switching browser profile for shop.test: chrome -> safari" in caplog.text


async def test_430_is_retried_on_the_same_profile():
    """A 430 slows the host down; unlike a 429 it isn't a reason to change identity."""
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(430, ""), (430, ""), (200, "ok")])},
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p")).status == 200
    assert profiles_sent(fetcher) == ["chrome"] * 3
    assert session.stats.identity_changes == 0
    assert session.registry.refused_identities(STORE) == set()


@pytest.mark.parametrize("status", [403, 429])
async def test_refused_again_after_a_switch_stops_switching(status):
    session, fetcher = make_session(
        {f"{STORE}/p": (status, ""), f"{STORE}/q": (status, "")},
        robots=False,
        retry=RetryPolicy(retries=3, backoff=False),
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p")).status == status
    assert (await get(session, f"{STORE}/q")).status == status
    # The switch spends a retry of the budget; it never adds one
    assert profiles_sent(fetcher) == ["chrome"] + ["safari"] * 7
    assert session.stats.identity_changes == 1
    assert session.identity.stopped


async def test_a_switched_profile_answered_normally_may_switch_again():
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(403, ""), (200, "ok")]), f"{STORE}/q": Seq([(403, ""), (200, "")])},
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
    )
    await get(session, f"{STORE}/p")
    await get(session, f"{STORE}/q")
    assert profiles_sent(fetcher) == ["chrome", "safari", "safari", "firefox"]
    assert session.stats.identity_changes == 2


async def test_switch_skips_profiles_the_host_refused_this_run():
    registry = HostRegistry(
        concurrent_requests=16, throttle=ThrottleSettings(enabled=False), respect_robots_txt=False
    )
    other, fetcher = make_session(
        {f"{STORE}/x": Seq([(403, ""), (200, "")])},
        registry=registry,
        identity=IdentityPool(profiles=("safari", "chrome", "firefox")),
    )
    await get(other, f"{STORE}/x")  # this host refuses safari
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(403, ""), (200, "ok")])},
        registry=registry,
        identity=IdentityPool(profiles=PROFILES),
    )
    await get(session, f"{STORE}/p")
    assert profiles_sent(fetcher) == ["chrome", "firefox"]
    assert registry.refused_identities(STORE) == {"safari", "chrome"}


async def test_no_switch_when_the_host_refused_every_other_profile():
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(403, ""), (200, "ok")])},
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
    )
    session.registry.refused_identities(STORE).update({"safari", "firefox"})
    await get(session, f"{STORE}/p")
    assert profiles_sent(fetcher) == ["chrome", "chrome"]
    assert session.stats.identity_changes == 0


async def test_switched_retry_waits_its_backoff():
    sent = []

    def route(request):
        sent.append(now())
        return (403, "") if len(sent) == 1 else (200, "ok")

    session, fetcher = make_session(
        {f"{STORE}/p": route},
        robots=False,
        retry=RetryPolicy(retries=2, base_delay=0.2),
        identity=IdentityPool(profiles=PROFILES),
    )
    await get(session, f"{STORE}/p")
    assert profiles_sent(fetcher) == ["chrome", "safari"]
    assert sent[1] - sent[0] >= 0.1  # base_delay times a jitter of at least 0.5


async def test_no_rotate_keeps_one_profile():
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(403, ""), (429, ""), (200, "ok")])},
        robots=False,
        identity=IdentityPool(profiles=PROFILES, rotation=False),
    )
    assert (await get(session, f"{STORE}/p")).status == 200
    assert profiles_sent(fetcher) == ["chrome"] * 3
    assert session.stats.identity_changes == 0


@pytest.mark.parametrize(
    "response",
    [
        (403, "", {"cf-mitigated": "challenge"}),
        (503, "<html><head><title>Just a moment...</title></head></html>"),
        (429, "", {"CF-Mitigated": "Challenge"}),
    ],
)
async def test_challenge_page_is_final_and_keeps_the_profile(response):
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([response, (200, "ok")])},
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p")).status == response[0]
    assert profiles_sent(fetcher) == ["chrome"]
    assert session.registry.refused_identities(STORE) == set()


async def test_bot_check_page_under_a_redirect_status_is_final_and_no_success():
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([BOT_CHECK, (200, "ok")])},
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p")).status == 307
    assert profiles_sent(fetcher) == ["chrome"]
    stats = session.stats
    assert (stats.successes, stats.challenged, stats.challenge) == (0, 1, "perimeterx")


async def test_2xx_bot_check_page_is_no_normal_answer_for_a_profile_on_trial():
    page = (200, PERIMETERX_PAGE)
    session, fetcher = make_session(
        {f"{STORE}/a": Seq([(403, ""), page]), f"{STORE}/b": (403, "")},
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
        retry=RetryPolicy(retries=1, backoff=False),
    )
    await get(session, f"{STORE}/a")
    await get(session, f"{STORE}/b")
    # The switched-to profile was never answered normally, so its refusal ends the test
    assert session.identity.stopped
    assert profiles_sent(fetcher) == ["chrome", "safari", "safari", "safari"]
    assert session.stats.successes == 0


async def test_401_is_final_and_keeps_the_profile():
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(401, ""), (200, "ok")])},
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p")).status == 401
    assert profiles_sent(fetcher) == ["chrome"]


async def test_503_keeps_the_profile():
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(503, ""), (200, "ok")])},
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
    )
    await get(session, f"{STORE}/p")
    assert profiles_sent(fetcher) == ["chrome", "chrome"]


async def test_robots_429_switches_the_profile():
    session, fetcher = make_session(
        {f"{STORE}/robots.txt": Seq([(429, ""), (200, "")]), f"{STORE}/p": (200, "ok")},
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p")).status == 200
    assert profiles_sent(fetcher) == ["chrome", "safari", "safari"]


async def test_non_rotating_kind_keeps_the_profile():
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(429, ""), (200, "ok")]), f"{STORE}/q": (403, "")},
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p", kind=VARIATIONS)).status == 200
    assert (await get(session, f"{STORE}/q", kind=VARIATIONS)).status == 403
    assert profiles_sent(fetcher) == ["chrome", "chrome", "chrome"]


@pytest.mark.parametrize("status", [403, 429])
async def test_myshopify_refusal_keeps_the_profile(status):
    robots = "https://a.myshopify.com/robots.txt"
    url = "https://a.myshopify.com/p"
    session, fetcher = make_session(
        {robots: Seq([(status, ""), (200, "")]), url: Seq([(status, ""), (200, "ok")])},
        identity=IdentityPool(profiles=PROFILES),
    )
    await get(session, url, kind=MYSHOPIFY)
    assert set(profiles_sent(fetcher)) == {"chrome"}
    assert session.identity.current.impersonate == "chrome"


async def test_image_refusals_leave_the_store_able_to_switch():
    session, fetcher = make_session(
        {
            f"{STORE}/a.jpg": (403, ""),
            f"{STORE}/b.jpg": (403, ""),
            f"{STORE}/p": Seq([(403, ""), (200, "ok")]),
        },
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/a.jpg", kind=IMAGE)).status == 403
    assert (await get(session, f"{STORE}/b.jpg", kind=IMAGE)).status == 403
    assert (await get(session, f"{STORE}/p")).status == 200
    assert profiles_sent(fetcher) == ["chrome", "chrome", "chrome", "safari"]


@pytest.mark.parametrize("status", [403, 429])
async def test_concurrent_refusals_of_one_profile_switch_once(status):
    refuse = refuse_first_together((status, ""))
    session, fetcher = make_session(
        {f"{STORE}/a": refuse, f"{STORE}/b": refuse},
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
    )
    responses = await asyncio.gather(get(session, f"{STORE}/a"), get(session, f"{STORE}/b"))
    assert [r.status for r in responses] == [200, 200]
    assert profiles_sent(fetcher) == ["chrome", "chrome", "safari", "safari"]


async def test_transport_error_retried_then_succeeds():
    session, _ = make_session({f"{STORE}/p": Seq([FetchTimeout("slow"), (200, "ok")])})
    assert (await get(session, f"{STORE}/p")).status == 200
    assert session.stats.transport_errors == {"FetchTimeout": 1}


@pytest.mark.parametrize("error", [FetchTimeout("slow"), FetchConnectionError("reset")])
async def test_time_that_ends_in_a_transport_error_earns_no_recovery(error):
    registry = HostRegistry(
        concurrent_requests=16,
        throttle=ThrottleSettings(start_delay=0.0, min_delay=0.0, max_delay=0.1),
        respect_robots_txt=False,
    )
    session, _ = make_session({f"{STORE}/p": Seq([error, (200, "ok")])}, registry=registry)
    slot = registry.slot(STORE)
    slot.pause(0)
    slot.adjust(0.0, 200)  # recovery starts
    slot._recovered_at -= 60.0  # a minute ago
    assert (await get(session, f"{STORE}/p")).status == 200
    assert slot.floor == pytest.approx(0.1, abs=0.001)


async def test_transport_error_exhausted_raises_request_failed():
    session, fetcher = make_session({f"{STORE}/p": FetchConnectionError("reset")})
    with pytest.raises(RequestFailed) as excinfo:
        await get(session, f"{STORE}/p")
    assert isinstance(excinfo.value.cause, FetchConnectionError)
    assert fetcher.count(f"{STORE}/p") == 3
    assert session.stats.transport_errors == {"FetchConnectionError": 3}


async def test_tls_error_not_retried():
    session, fetcher = make_session({f"{STORE}/p": FetchTLSError("bad cert")})
    with pytest.raises(RequestFailed):
        await get(session, f"{STORE}/p")
    assert fetcher.count(f"{STORE}/p") == 1
    assert session.stats.tls_errors == 1


async def test_undecodable_body_not_retried():
    session, fetcher = make_session({f"{STORE}/p": FetchUndecodable("utf-8, gzip")})
    with pytest.raises(RequestFailed):
        await get(session, f"{STORE}/p")
    assert fetcher.count(f"{STORE}/p") == 1
    assert session.stats.transport_errors == {"FetchUndecodable": 1}


@pytest.mark.parametrize("status", [429, 430, 503])
async def test_retry_after_not_capped_by_bail_deadline(status):
    session, _ = make_session(
        {f"{STORE}/p": Seq([(status, "", {"Retry-After": "1"}), (200, "ok")])},
        robots=False,
        retry=RetryPolicy(retries=1, backoff=True, base_delay=0.0, max_delay=60.0),
    )
    deadline = session.bail_deadline = now() + 0.1
    start = now()
    assert (await get(session, f"{STORE}/p")).status == 200
    assert now() - start >= 0.9
    assert session.bail_deadline - deadline >= 0.9


async def test_overlapping_retry_after_waits_extend_bail_once():
    limit = refuse_first_together((429, "", {"Retry-After": "1"}))
    session, _ = make_session(
        {f"{STORE}/a": limit, f"{STORE}/b": limit},
        robots=False,
        retry=RetryPolicy(retries=1, backoff=True, base_delay=0.0),
    )
    deadline = session.bail_deadline = now() + 0.1
    await asyncio.gather(get(session, f"{STORE}/a"), get(session, f"{STORE}/b"))
    assert 0.9 <= session.bail_deadline - deadline < 1.5


async def test_cut_short_retry_after_wait_gives_back_its_bail_credit():
    session, _ = make_session(
        {f"{STORE}/p": Seq([(429, "", {"Retry-After": "1"}), (200, "ok")])},
        robots=False,
        retry=RetryPolicy(retries=1, backoff=True, base_delay=0.0),
    )
    deadline = session.bail_deadline = now() + 0.1
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.2):
            await get(session, f"{STORE}/p")
    assert 0.1 <= session.bail_deadline - deadline < 0.5


async def test_429_without_retry_after_capped_by_bail_deadline():
    session, _ = make_session(
        {f"{STORE}/p": Seq([(429, ""), (200, "ok")])},
        robots=False,
        retry=RetryPolicy(retries=1, backoff=True, rate_limit_base_delay=30.0),
    )
    deadline = session.bail_deadline = now() + 0.1
    start = now()
    assert (await get(session, f"{STORE}/p")).status == 200
    assert 0.05 <= now() - start < 0.5
    assert session.bail_deadline == deadline


async def test_final_429_retry_after_extends_bail_deadline():
    session, _ = make_session(
        {f"{STORE}/p": (429, "", {"Retry-After": "1"})},
        robots=False,
        retry=RetryPolicy(retries=0),
    )
    deadline = session.bail_deadline = now() + 0.1
    assert (await get(session, f"{STORE}/p")).status == 429
    assert session.registry.slot(STORE).paused_until - now() >= 0.9
    assert session.bail_deadline - deadline >= 0.9


async def test_429_pauses_the_whole_host():
    # Another request to the rate-limited host waits out the retry delay too
    session, _ = make_session(
        {f"{STORE}/a": Seq([(429, ""), (200, "ok")]), f"{STORE}/b": (200, "ok")},
        robots=False,
        retry=RetryPolicy(retries=1, backoff=True, rate_limit_base_delay=0.6),  # waits 0.3-0.9s
    )
    loop = asyncio.get_running_loop()
    first = asyncio.create_task(get(session, f"{STORE}/a"))
    while not session.registry.slot(STORE).paused_until:
        await asyncio.sleep(0)
    start = loop.time()
    assert (await get(session, f"{STORE}/b")).status == 200
    assert loop.time() - start >= 0.25
    assert (await first).status == 200


@pytest.mark.parametrize(
    ("answer", "lowers"),
    [
        ((304, ""), True),
        ((404, "gone"), True),
        ((500, ""), False),
        (BOT_CHECK, False),
        ((200, PERIMETERX_PAGE), False),
    ],
    ids=["304", "404", "500", "bot-check-307", "bot-check-200"],
)
async def test_only_a_normal_answer_lowers_the_throttle_delay(answer, lowers):
    registry = HostRegistry(
        concurrent_requests=16,
        throttle=ThrottleSettings(start_delay=5.0),
        respect_robots_txt=False,
    )
    session, _ = make_session(
        {f"{STORE}/p": answer}, retry=RetryPolicy(retries=0), registry=registry
    )
    assert (await get(session, f"{STORE}/p")).status == answer[0]
    delay = registry.slot(STORE).delay
    assert delay < 5.0 if lowers else delay == 5.0


@pytest.mark.parametrize("status", [429, 430])
async def test_rate_limit_without_retries_left_still_slows_the_host(status):
    registry = HostRegistry(
        concurrent_requests=16,
        throttle=ThrottleSettings(start_delay=0.0),
        respect_robots_txt=False,
    )
    session, _ = make_session(
        {f"{STORE}/p": (status, "")}, retry=RetryPolicy(retries=0), registry=registry
    )
    assert (await get(session, f"{STORE}/p")).status == status
    assert registry.slot(STORE).floor >= 1.0


async def test_430_pauses_the_host_and_doubles_its_delay():
    registry = HostRegistry(
        concurrent_requests=16,
        throttle=ThrottleSettings(start_delay=3.0),
        respect_robots_txt=False,
    )
    session, _ = make_session(
        {f"{STORE}/p": (430, "", {"Retry-After": "30"})},
        retry=RetryPolicy(retries=0),
        registry=registry,
    )
    assert (await get(session, f"{STORE}/p")).status == 430
    slot = registry.slot(STORE)
    assert slot.paused_until - now() >= 29
    assert slot.floor == slot.delay == 6.0


async def test_403_neither_pauses_nor_slows_the_host():
    """A 403 usually means a block, which slowing down doesn't lift."""
    registry = HostRegistry(
        concurrent_requests=16,
        throttle=ThrottleSettings(start_delay=0.0, min_delay=0.0),
        respect_robots_txt=False,
    )
    session, fetcher = make_session(
        {f"{STORE}/p": (403, "", {"Retry-After": "0"})},
        registry=registry,
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p")).status == 403
    assert profiles_sent(fetcher) == ["chrome", "safari", "safari"]
    slot = registry.slot(STORE)
    assert (slot.paused_until, slot.floor) == (0.0, 0.0)
    assert session.stats.rate_limits == 0


async def test_429_without_retries_left_honors_retry_after():
    # The host's other requests must wait out the server's Retry-After too
    session, _ = make_session(
        {f"{STORE}/p": (429, "", {"Retry-After": "30"})},
        robots=False,
        retry=RetryPolicy(retries=0),
    )
    assert (await get(session, f"{STORE}/p")).status == 429
    assert session.registry.slot(STORE).paused_until - now() >= 25


async def test_retry_after_over_max_delay_is_not_retried_early():
    session, fetcher = make_session(
        {f"{STORE}/p": Seq([(503, "", {"Retry-After": "30"}), (200, "ok")])},
        robots=False,
        retry=RetryPolicy(retries=1, backoff=True, base_delay=0.0, max_delay=0.1),
    )
    assert (await get(session, f"{STORE}/p")).status == 503
    assert fetcher.count(f"{STORE}/p") == 1


# --- Long Retry-After -----------------------------------------------------------------


def long_retry_session(routes, retry=None, **kwargs):
    return make_session(
        routes,
        robots=False,
        retry=retry or RetryPolicy(retries=2, backoff=True, base_delay=0.0),
        **kwargs,
    )


@pytest.mark.parametrize("status", [429, 430])
async def test_long_retry_after_rate_limit_is_not_retried_and_pauses_the_host(status, caplog):
    session, fetcher = long_retry_session(
        {f"{STORE}/p": Seq([(status, "", {"Retry-After": "120"}), (200, "ok")])}
    )
    deadline = session.bail_deadline = now() + 30
    caplog.set_level("INFO", logger="shopify_spy")
    response = await get(session, f"{STORE}/p")
    assert response.status == status
    assert fetcher.count(f"{STORE}/p") == 1
    assert session.stats.rate_limits == 1
    assert session.registry.slot(STORE).paused_until >= now() + 119
    assert session.bail_deadline == deadline
    assert not [r for r in caplog.records if r.getMessage().startswith("Retrying")]
    pauses = [r for r in caplog.records if r.getMessage().startswith("Pausing requests to")]
    assert len(pauses) == 1
    assert pauses[0].levelname == "WARNING"
    assert STORE in pauses[0].getMessage()


async def test_long_retry_after_on_the_last_attempt_pauses_for_all_of_it(caplog):
    session, _ = long_retry_session(
        {f"{STORE}/p": (429, "", {"Retry-After": "600"})}, retry=RetryPolicy(retries=0)
    )
    deadline = session.bail_deadline = now() + 30
    caplog.set_level("WARNING", logger="shopify_spy")
    assert (await get(session, f"{STORE}/p")).status == 429
    assert session.registry.slot(STORE).paused_until >= now() + 600 - 1
    assert session.bail_deadline == deadline
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1


async def test_huge_retry_after_returns_the_429():
    # 400 digits parse to inf, which a wall-clock "until" time can't format
    session, _ = long_retry_session({f"{STORE}/p": (429, "", {"Retry-After": "1" * 400})})
    assert (await get(session, f"{STORE}/p")).status == 429
    assert session.registry.slot(STORE).paused_until == float("inf")


async def test_long_retry_after_503_is_not_retried():
    session, fetcher = long_retry_session(
        {f"{STORE}/p": Seq([(503, "", {"Retry-After": "3600"}), (200, "ok")])}
    )
    assert (await get(session, f"{STORE}/p")).status == 503
    assert fetcher.count(f"{STORE}/p") == 1
    assert session.registry.slot(STORE).paused_until >= now() + 3500


async def test_retry_after_over_bail_time_on_500_is_not_retried_or_paused(caplog):
    session, fetcher = long_retry_session(
        {f"{STORE}/p": Seq([(500, "", {"Retry-After": "10"}), (200, "ok")])}
    )
    session.bail_deadline = now() + 2
    caplog.set_level("INFO", logger="shopify_spy")
    assert (await get(session, f"{STORE}/p")).status == 500
    assert fetcher.count(f"{STORE}/p") == 1
    assert session.registry.slot(STORE).paused_until == 0.0
    declined = [r for r in caplog.records if r.getMessage().startswith("Not retrying")]
    assert len(declined) == 1
    assert declined[0].levelname == "INFO"


@pytest.mark.parametrize("status", [200, 404])
async def test_retry_after_on_a_final_response_is_ignored(status, caplog):
    session, fetcher = long_retry_session({f"{STORE}/p": (status, "", {"Retry-After": "120"})})
    caplog.set_level("INFO", logger="shopify_spy")
    assert (await get(session, f"{STORE}/p")).status == status
    assert fetcher.count(f"{STORE}/p") == 1
    assert session.registry.slot(STORE).paused_until == 0.0
    assert not [r for r in caplog.records if "etry" in r.getMessage()]


async def test_long_retry_after_on_an_image_pauses_the_image_host():
    image_host = "https://cdn.test"
    session, fetcher = long_retry_session(
        {f"{image_host}/a.jpg": (429, "", {"Retry-After": "600"})}
    )
    assert (await get(session, f"{image_host}/a.jpg", kind=IMAGE)).status == 429
    assert fetcher.count(f"{image_host}/a.jpg") == 1
    assert session.registry.slot(image_host).paused_until >= now() + 599
    assert session.stats.rate_limits == 0


async def test_long_http_date_retry_after_is_not_retried():
    later = email.utils.formatdate(time.time() + 3600, usegmt=True)
    session, fetcher = long_retry_session(
        {f"{STORE}/p": Seq([(429, "", {"Retry-After": later}), (200, "ok")])}
    )
    assert (await get(session, f"{STORE}/p")).status == 429
    assert fetcher.count(f"{STORE}/p") == 1
    assert session.stats.rate_limits == 1
    assert session.registry.slot(STORE).paused_until >= now() + 3500


async def test_retry_after_at_the_limit_is_waited_out():
    session, fetcher = long_retry_session(
        {f"{STORE}/p": Seq([(429, "", {"Retry-After": "1"}), (200, "ok")])},
        retry=RetryPolicy(retries=1, backoff=True, base_delay=0.0, max_delay=1.0),
    )
    start = now()
    assert (await get(session, f"{STORE}/p")).status == 200
    assert fetcher.count(f"{STORE}/p") == 2
    assert now() - start >= 0.9


async def test_retry_after_over_the_limit_returns_at_once():
    session, fetcher = long_retry_session(
        {f"{STORE}/p": Seq([(429, "", {"Retry-After": "2"}), (200, "ok")])},
        retry=RetryPolicy(retries=1, backoff=True, base_delay=0.0, max_delay=1.0),
    )
    start = now()
    assert (await get(session, f"{STORE}/p")).status == 429
    assert fetcher.count(f"{STORE}/p") == 1
    assert now() - start < 0.5


# --- Crawl-delay ----------------------------------------------------------------------


def crawl_delay_robots(seconds):
    return (200, f"User-agent: *\nCrawl-delay: {seconds}\n")


async def test_crawl_delay_applied_to_the_slot_and_logged_once(caplog):
    caplog.set_level("INFO", logger="shopify_spy")
    routes = {f"{STORE}/robots.txt": crawl_delay_robots(5)}
    first, _ = make_session(routes)
    second, _ = make_session(routes, registry=first.registry)
    async with asyncio.timeout(2):
        await first.registry.robots(f"{STORE}/a", first)
        await first.registry.robots(f"{STORE}/b", second)
    assert first.registry.slot(STORE).crawl_delay == 5.0
    records = [r for r in caplog.records if "robots.txt delay" in r.getMessage()]
    assert len(records) == 1
    assert records[0].levelname == "INFO"
    assert records[0].getMessage() == f"Using robots.txt delay of 5s for {STORE}"


async def test_crawl_delay_applied_to_each_slot_that_reaches_the_origin(caplog):
    caplog.set_level("INFO", logger="shopify_spy")
    shop = "https://a.myshopify.com"
    session, fetcher = make_session({f"{shop}/robots.txt": crawl_delay_robots(5)})
    registry = session.registry
    async with asyncio.timeout(2):
        await registry.robots(f"{shop}/p", session, MYSHOPIFY)
        await registry.robots(f"{shop}/q", session)
    assert registry.slot(shop, MYSHOPIFY.slot).crawl_delay == 5.0
    assert registry.slot(shop).crawl_delay == 5.0
    assert fetcher.count(f"{shop}/robots.txt") == 1
    assert len([r for r in caplog.records if "robots.txt delay" in r.getMessage()]) == 1


@pytest.mark.parametrize(
    "robots", [crawl_delay_robots(5), (200, "User-agent: *\nRequest-rate: 1/5\n")]
)
async def test_crawl_delay_not_applied_when_robots_ignored(robots, caplog):
    caplog.set_level("INFO", logger="shopify_spy")
    shop = "https://a.myshopify.com"
    session, fetcher = make_session({f"{shop}/robots.txt": robots}, robots=False)
    registry = session.registry
    async with asyncio.timeout(2):
        await registry.robots(f"{shop}/p", session)
        await registry.robots(f"{shop}/q", session, MYSHOPIFY)
    assert registry.slot(shop).crawl_delay == 0.0
    assert registry.slot(shop, MYSHOPIFY.slot).crawl_delay == 0.0
    assert fetcher.count(f"{shop}/robots.txt") == 1
    assert [r for r in caplog.records if "robots.txt delay" in r.getMessage()] == []


async def test_crawl_delay_spaces_requests_with_throttle_off():
    session, _ = make_session(
        {
            f"{STORE}/robots.txt": crawl_delay_robots(0.3),
            f"{STORE}/a": (200, "ok"),
            f"{STORE}/b": (200, "ok"),
        }
    )
    loop = asyncio.get_running_loop()
    await get(session, f"{STORE}/a")
    t1 = loop.time()
    await get(session, f"{STORE}/b")
    assert loop.time() - t1 >= 0.29


def crawl_delay_session():
    return make_session(
        {
            f"{STORE}/robots.txt": crawl_delay_robots(0.3),
            f"{STORE}/a": (200, "ok"),
            f"{STORE}/b": (200, "ok"),
        }
    )


@pytest.mark.parametrize(("kind", "excused"), [(DETECT_PRODUCTS, True), (STORE_KIND, False)])
async def test_crawl_delay_wait_excused_from_bail_only_for_detection(kind, excused):
    session, _ = crawl_delay_session()
    await get(session, f"{STORE}/a", kind=kind)
    deadline = session.bail_deadline = now() + 10
    await get(session, f"{STORE}/b", kind=kind)
    moved = session.bail_deadline - deadline
    assert 0.25 < moved <= 0.3 if excused else moved == 0


async def test_cut_short_crawl_delay_wait_gives_back_its_unspent_excusal():
    session, _ = crawl_delay_session()
    await get(session, f"{STORE}/a")
    deadline = session.bail_deadline = now() + 10
    task = asyncio.ensure_future(session.get(f"{STORE}/b", kind=DETECT_PRODUCTS))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert 0.05 < session.bail_deadline - deadline < 0.2


async def test_restarted_bail_clock_has_the_full_bail():
    session, _ = crawl_delay_session()
    session.start_bail_clock(1.0)
    await get(session, f"{STORE}/a", kind=DETECT_PRODUCTS)
    await get(session, f"{STORE}/b", kind=DETECT_PRODUCTS)  # excused, past the bail
    session.restart_bail_clock()
    assert 0.99 < session.bail_time_left() <= 1.0


@pytest.mark.parametrize("first_item", [False, True], ids=["no bail", "after the first item"])
async def test_restart_bail_clock_without_a_running_clock_is_a_noop(first_item):
    session, _ = crawl_delay_session()
    if first_item:
        session.start_bail_clock(1.0)
        session.bail_deadline = None  # as the runner does on the first item
    session.restart_bail_clock()
    assert session.bail_deadline is None


async def test_crawl_delay_capped_at_max_delay(caplog):
    caplog.set_level("INFO", logger="shopify_spy")
    registry = HostRegistry(
        concurrent_requests=16,
        throttle=ThrottleSettings(enabled=False, max_delay=60.0),
        respect_robots_txt=True,
    )
    session, _ = make_session({f"{STORE}/robots.txt": crawl_delay_robots(600)}, registry=registry)
    async with asyncio.timeout(2):
        await registry.robots(f"{STORE}/a", session)
    assert registry.slot(STORE).crawl_delay == 60.0
    records = [r for r in caplog.records if "robots.txt delay" in r.getMessage()]
    assert len(records) == 1
    assert records[0].levelname == "WARNING"
    assert "600s" in records[0].getMessage() and "60s" in records[0].getMessage()


async def test_no_crawl_delay_when_robots_ignored():
    session, fetcher = make_session(
        {f"{STORE}/robots.txt": crawl_delay_robots(5), f"{STORE}/a": (200, "ok")}, robots=False
    )
    await get(session, f"{STORE}/a")
    assert fetcher.count(f"{STORE}/robots.txt") == 0
    assert session.registry.slot(STORE).crawl_delay == 0.0


# --- Stats ----------------------------------------------------------------------------


async def test_stats_count_store_requests_only():
    session, _ = make_session(
        {f"{STORE}/ok": (200, "ok"), f"{STORE}/probe": (200, "ok"), f"{STORE}/img": (200, "")},
        robots=False,
    )
    await get(session, f"{STORE}/ok")
    await get(session, f"{STORE}/probe", kind=PROBE)
    await get(session, f"{STORE}/img", kind=IMAGE)
    await get(session, f"{STORE}/missing")
    assert session.stats.responses == 2
    assert session.stats.successes == 1
    assert session.stats.by_status == {200: 1, 404: 1}
    assert session.stats.requests == 4


# --- Shutdown -------------------------------------------------------------------------


async def test_shutdown_stops_new_requests():
    session, fetcher = make_session({f"{STORE}/p": (200, "ok")})
    session.registry.shutdown.set()
    with pytest.raises(ShutdownRequested):
        await get(session, f"{STORE}/p")
    assert fetcher.requests == []


async def test_shutdown_stops_before_address_lookup():
    calls = []
    session, fetcher = make_session(
        {f"{STORE}/p": (200, "ok")}, resolver=static_resolver({}, calls)
    )
    session.registry.shutdown.set()
    with pytest.raises(ShutdownRequested):
        await get(session, f"{STORE}/p")
    assert calls == []
    assert fetcher.requests == []


async def test_shutdown_stops_before_retry():
    session = None

    def route(request):
        session.registry.shutdown.set()
        return (503, "")

    session, fetcher = make_session({f"{STORE}/p": route}, robots=False)
    with pytest.raises(ShutdownRequested):
        await get(session, f"{STORE}/p")
    assert fetcher.count(f"{STORE}/p") == 1


# --- HostRegistry slots ---------------------------------------------------------------


async def test_slots_keyed_by_origin():
    # Plan §4.6: all per-host state is keyed by scheme+host+port, so stores served
    # from one IP on different ports (as in the e2e tests) don't share a throttle
    registry = HostRegistry(
        concurrent_requests=16, throttle=ThrottleSettings(enabled=False), respect_robots_txt=True
    )
    assert registry.slot("https://a.test/x") is registry.slot("https://A.test/y")
    assert registry.slot("https://a.test/x") is not registry.slot("http://a.test:8080/y")
    assert registry.slot("https://a.test/x") is not registry.slot("https://b.test/x")


async def test_keyed_slot_is_shared_across_origins_with_one_request_at_a_time():
    registry = HostRegistry(
        concurrent_requests=16, throttle=ThrottleSettings(enabled=False), respect_robots_txt=True
    )
    shared = registry.slot("https://a.myshopify.com/x", MYSHOPIFY.slot)
    assert shared is registry.slot("https://b.myshopify.com/y", MYSHOPIFY.slot)
    assert shared is not registry.slot("https://a.myshopify.com/x")
    assert shared.semaphore._value == 1
    assert registry.slot("https://a.myshopify.com/x").semaphore._value == 16


async def test_myshopify_requests_share_one_slot_including_robots():
    in_flight = peak = 0

    async def slow(request):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return 200, "ok"

    routes = {
        f"https://{h}.myshopify.com/{p}": slow for h in ("a", "b") for p in ("robots.txt", "p")
    }
    session, fetcher = make_session(routes)
    async with asyncio.timeout(2):
        await asyncio.gather(
            session.get("https://a.myshopify.com/p", kind=MYSHOPIFY),
            session.get("https://b.myshopify.com/p", kind=MYSHOPIFY),
        )
    assert len(fetcher.requests) == 4
    assert peak == 1


async def test_store_robots_fetch_keeps_its_own_slot():
    session, _ = make_session({f"{STORE}/p": (200, "ok")})
    await get(session, f"{STORE}/p")
    assert set(session.registry._slots) == {STORE}


async def test_single_flight_shares_one_fetch_and_survives_owner_cancellation():
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.1)
        return calls

    flight = SingleFlight()
    owner = asyncio.ensure_future(flight.get("k", fetch))
    await asyncio.sleep(0)  # the owner starts fetching
    waiter = asyncio.ensure_future(flight.get("k", fetch))
    await asyncio.sleep(0)
    owner.cancel()  # the waiter must fetch itself, not receive a missing result
    async with asyncio.timeout(2):
        assert await waiter == 2
        assert await flight.get("k", fetch) == 2  # cached afterwards
    assert calls == 2


# --- Rate limits ---------------------------------------------------------------------


@pytest.mark.parametrize("status", [429, 430])
async def test_rate_limits_count_requests_that_end_on_one(status):
    limited = (status, "")
    session, _ = make_session(
        {
            f"{STORE}/limited": limited,
            f"{STORE}/recovered": Seq([limited, (200, "")]),
            f"{STORE}/then_error": Seq([limited, FetchConnectionError("reset")]),
            f"{STORE}/last_error": Seq([limited, limited, FetchTimeout("slow")]),
            f"{STORE}/robots.txt": limited,
        }
    )
    assert (await get(session, f"{STORE}/limited")).status == status
    assert (await get(session, f"{STORE}/recovered")).status == 200
    with pytest.raises(RequestFailed):
        await get(session, f"{STORE}/then_error")
    with pytest.raises(RequestFailed):  # ends on its timeout, not the rate limit before it
        await get(session, f"{STORE}/last_error")
    # robots.txt's counts, though it isn't in by_status; /limited's 3 attempts count once
    assert session.stats.rate_limits == 2
    assert session.stats.by_status[status] == 7  # 3 + 1 + 1 + 2


async def test_rate_limit_counted_when_its_retry_wait_is_cancelled():
    session, _ = make_session(
        {f"{STORE}/limited": (429, "")},
        robots=False,
        retry=RetryPolicy(retries=2, backoff=True, rate_limit_base_delay=60.0),
    )
    task = asyncio.create_task(session.get(f"{STORE}/limited"))
    await asyncio.sleep(0.05)  # the first 429 arrived; the retry waits
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session.stats.rate_limits == 1


async def test_image_429s_do_not_count_as_rate_limits():
    """A probe's 429 pauses the host and holds up the store; an image's comes after
    its item was scraped."""
    session, _ = make_session(
        {f"{STORE}/probe": (429, ""), f"{STORE}/image": (429, "")}, robots=False
    )
    await get(session, f"{STORE}/probe", kind=PROBE)
    await get(session, f"{STORE}/image", kind=IMAGE)
    assert session.stats.rate_limits == 1


# --- POST -----------------------------------------------------------------------------


async def post(session, url, body=b"{}", **kwargs):
    async with asyncio.timeout(2):
        return await session.post(url, body, headers={"X-Test": "1"}, **kwargs)


async def test_post_sends_method_body_and_headers():
    session, fetcher = make_session({("POST", f"{STORE}/graphql"): {"data": {}}})
    response = await post(session, f"{STORE}/graphql", b'{"q": 1}')
    assert response.status == 200
    sent = fetcher.requests[-1]
    assert (sent.method, sent.body, sent.headers["X-Test"]) == ("POST", b'{"q": 1}', "1")
    assert session.stats.successes == 1


async def test_post_is_not_deduped():
    session, fetcher = make_session({("POST", f"{STORE}/graphql"): {"data": {}}})
    await post(session, f"{STORE}/graphql")
    await post(session, f"{STORE}/graphql")
    assert fetcher.count(f"{STORE}/graphql", "POST") == 2
    assert session.stats.duplicates == 0


async def test_post_redirect_returned_not_followed():
    session, fetcher = make_session(
        {("POST", f"{STORE}/graphql"): (302, "", {"Location": "/login"})}
    )
    response = await post(session, f"{STORE}/graphql")
    assert response.status == 302
    assert fetcher.count(f"{STORE}/login") == 0
    assert fetcher.count(f"{STORE}/login", "POST") == 0


async def test_post_disallowed_by_robots_returns_none():
    session, fetcher = make_session(
        {f"{STORE}/robots.txt": (200, "User-agent: *\nDisallow: /graphql\n")}
    )
    assert await post(session, f"{STORE}/graphql") is None
    assert session.stats.robots_disallowed == 1
    assert fetcher.count(f"{STORE}/graphql", "POST") == 0


async def test_post_to_non_public_address_refused():
    url = "http://10.0.0.5/graphql"
    session, fetcher = make_session({("POST", url): {"data": {}}, robots_of(url): (200, "")})
    with pytest.raises(RequestFailed) as excinfo:
        await post(session, url)
    assert excinfo.value.cause == "refused: 10.0.0.5 is not a public address"
    assert fetcher.requests == []


async def test_post_503_is_retried():
    session, fetcher = make_session({("POST", f"{STORE}/graphql"): Seq([(503, ""), {"data": {}}])})
    response = await post(session, f"{STORE}/graphql")
    assert response.status == 200
    assert fetcher.count(f"{STORE}/graphql", "POST") == 2


@pytest.mark.parametrize("status", [403, 429])
async def test_post_refusal_switches_the_profile(status):
    session, fetcher = make_session(
        {("POST", f"{STORE}/graphql"): Seq([(status, ""), {"data": {}}])},
        robots=False,
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await post(session, f"{STORE}/graphql")).status == 200
    assert profiles_sent(fetcher, "/graphql") == ["chrome", "safari"]
    assert session.stats.identity_changes == 1


async def test_kind_without_success_counts_responses_not_successes():
    session, _ = make_session({f"{STORE}/": (200, "<html>")}, robots=False)
    kind = RequestKind("homepage", dedupe=False, success=False)
    assert (await get(session, f"{STORE}/", kind=kind)).status == 200
    assert session.stats.successes == 0
    assert session.stats.responses == 1
    assert session.stats.by_status == {200: 1}


# --- image_delay ----------------------------------------------------------------------


def throttled_session():
    registry = HostRegistry(
        concurrent_requests=16,
        throttle=ThrottleSettings(start_delay=0.0, min_delay=0.4, image_delay=0.1),
        respect_robots_txt=False,
    )
    return make_session(
        {f"{STORE}/a": (200, "x"), f"{STORE}/b": (200, "x")},
        registry=registry,
    )[0]


async def test_image_requests_are_spaced_by_image_delay():
    session = throttled_session()
    started = now()
    await get(session, f"{STORE}/a", kind=IMAGE)
    await get(session, f"{STORE}/b", kind=IMAGE)
    assert 0.09 <= now() - started < 0.35


async def test_store_requests_are_spaced_by_min_delay():
    session = throttled_session()
    started = now()
    await get(session, f"{STORE}/a")
    await get(session, f"{STORE}/b")
    assert now() - started >= 0.39


# --- Per-request stats and prefetched responses -------------------------------------


async def test_get_with_stats_routes_every_diagnosis_count_there():
    session, fetcher = make_session(
        {
            f"{STORE}/robots.txt": (200, "User-agent: *\nDisallow: /private\n"),
            f"{STORE}/a": (404, ""),
            f"{STORE}/b": (429, ""),
            f"{STORE}/c": FetchTLSError("bad cert"),
            f"{STORE}/d": (200, "ok"),
        },
        retry=RetryPolicy(retries=0, backoff=False),
    )
    own = StoreStats()
    assert await get(session, f"{STORE}/private", stats=own) is None
    assert (await get(session, f"{STORE}/a", stats=own)).status == 404
    assert (await get(session, f"{STORE}/b", stats=own)).status == 429
    with pytest.raises(RequestFailed):
        await get(session, f"{STORE}/c", stats=own)
    assert (await get(session, f"{STORE}/d", stats=own)).status == 200
    assert own.robots_disallowed == 1
    assert own.responses == 3
    assert own.by_status == {404: 1, 429: 1, 200: 1}
    assert own.successes == 1
    assert own.rate_limits == 1
    assert own.transport_errors == {"FetchTLSError": 1}
    assert own.tls_errors == 1
    # The store keeps its requests; its diagnosis counts are untouched
    assert session.stats.requests == len(fetcher.requests)
    assert session.stats.responses == 0
    assert session.stats.by_status == {}
    assert session.stats.robots_disallowed == 0
    assert session.stats.rate_limits == 0
    assert session.stats.successes == 0


def test_store_stats_add_adds_diagnosis_counts_only():
    stats = StoreStats(requests=1, responses=1, successes=1, identity_changes=1)
    stats.by_status[200] = 1
    other = StoreStats(
        requests=5,
        responses=2,
        successes=1,
        robots_disallowed=1,
        rate_limits=1,
        tls_errors=1,
        duplicates=3,
        identity_changes=2,
    )
    other.by_status.update({200: 1, 429: 1})
    other.transport_errors["FetchTLSError"] = 1
    stats.add(other)
    assert (stats.responses, stats.successes) == (3, 2)
    assert stats.by_status == {200: 2, 429: 1}
    assert (stats.robots_disallowed, stats.rate_limits, stats.tls_errors) == (1, 1, 1)
    assert stats.transport_errors == {"FetchTLSError": 1}
    assert (stats.requests, stats.duplicates, stats.identity_changes) == (1, 0, 1)


@pytest.mark.parametrize(
    ("status", "count", "success", "successes", "responses"),
    [
        (200, True, True, 1, 1),
        (200, True, False, 0, 1),
        (404, True, True, 0, 1),
        (200, False, True, 0, 0),
    ],
)
async def test_take_prefetched_counts_as_asked(status, count, success, successes, responses):
    session, _ = make_session(robots=False)
    ctx = StoreContext(session=session, url=STORE)
    stats = StoreStats(responses=1)
    stats.by_status[status] = 1
    response = Response(f"{STORE}/x", status, {}, b"")
    ctx.prefetch(f"{STORE}/x", response, stats)
    assert ctx.take_prefetched(f"{STORE}/x", count=count, success=success) is response
    assert session.stats.successes == successes
    assert session.stats.responses == responses
    # Taken once: a second consumer fetches for itself
    assert ctx.take_prefetched(f"{STORE}/x", count=count) is None
    assert session.stats.responses == responses


def test_note_keeps_notes_in_first_set_order():
    session, _ = make_session(robots=False)
    ctx = StoreContext(session=session, url=STORE)
    assert ctx.stop_note is None
    ctx.note("a", "first")
    ctx.note("b", "second")
    assert ctx.stop_note == "first; second"
    ctx.note("a", "first again")
    assert ctx.stop_note == "first again; second"
    ctx.note("b", None)
    assert ctx.stop_note == "first again"
    ctx.note("a", None)
    ctx.note("missing", None)
    assert ctx.stop_note is None


async def test_probe_platform_does_nothing_under_detection():
    session, fetcher = make_session({f"{STORE}/p": {"products": []}}, robots=False)
    ctx = StoreContext(session=session, url=STORE)
    ctx.detection = "detected"
    await ctx.probe_platform("/p", lambda data: True, "shopify")
    assert fetcher.requests == []
    assert ctx.suggested_platform is None


async def test_rotate_on_kind_switches_profile_on_429_only():
    session, fetcher = make_session(
        {
            f"{STORE}/robots.txt": (404, ""),
            f"{STORE}/p": Seq([(429, ""), (200, "ok")]),
            f"{STORE}/q": Seq([(403, ""), (200, "ok")]),
        },
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p", kind=DETECT_PRODUCTS)).status == 200
    assert profiles_sent(fetcher, "/p") == ["chrome", "safari"]
    # A 403 is final and keeps the profile
    assert (await get(session, f"{STORE}/q", kind=DETECT_PRODUCTS)).status == 403
    assert profiles_sent(fetcher, "/q") == ["safari"]
    assert session.stats.identity_changes == 1


@pytest.mark.parametrize("status", [403, 429])
async def test_rotate_on_kind_leaves_its_robots_fetch_rotating(status):
    session, fetcher = make_session(
        {
            f"{STORE}/robots.txt": Seq([(status, ""), (200, "")]),
            f"{STORE}/p": (200, "ok"),
        },
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p", kind=DETECT_PRODUCTS)).status == 200
    assert profiles_sent(fetcher) == ["chrome", "safari", "safari"]


# --- Proxy lists ----------------------------------------------------------------------

P0 = "http://user0:s3cret0@p0.test:8000"  # kingfisher:ignore
P1 = "http://user1:s3cret1@p1.test:8001"
P2 = "http://user2:s3cret2@p2.test:8002"  # kingfisher:ignore
CHALLENGE = (403, "", {"cf-mitigated": "challenge"})
SESSION_ID = re.compile(r"[a-z0-9]{8}")


def proxy_pool(*urls):
    return ProxyPool(parse_proxy_lines(urls, "proxies"))


def proxied(routes, *, pool=None, store_index=0, rotation=True, **kwargs):
    """A session on line ``store_index % N`` of ``pool`` (P0 and P1 by default)."""
    pool = pool or proxy_pool(P0, P1)
    kwargs.setdefault("robots", False)
    return make_session(routes, proxy=pool.assign(store_index, rotation=rotation), **kwargs)


def line_of(request):
    """The 0-based list line a request went through: the digit in its proxy's host."""
    return int(re.search(r"\d", urllib.parse.urlsplit(request.proxy).hostname).group())


def lines_sent(fetcher, needle=""):
    return [line_of(r) for r in fetcher.requests if needle in r.url]


def by_line(*specs):
    """A route answering a request through line i with ``specs[i]`` (a Seq is consumed
    per line, a callable gets the request)."""
    calls: Counter[int] = Counter()

    def route(request):
        index = line_of(request)
        spec = specs[index]
        if isinstance(spec, Seq):
            spec = spec[min(calls[index], len(spec) - 1)]
        calls[index] += 1
        return spec(request) if callable(spec) and not isinstance(spec, BaseException) else spec

    return route


def on_line_0_together(outcome, n):
    """A route that holds requests through line 0 until ``n`` arrived, then gives each
    ``outcome``; other lines answer 200."""
    arrived = asyncio.Event()
    count = 0

    async def route(request):
        nonlocal count
        if line_of(request) != 0:
            return (200, "ok")
        count += 1
        if count >= n:
            arrived.set()
        await arrived.wait()
        return outcome

    return route


def warnings_of(caplog, text):
    return [r for r in caplog.records if r.levelname == "WARNING" and text in r.getMessage()]


async def test_stores_are_spread_over_the_list_by_input_position():
    pool = proxy_pool(P0, P1, P2)
    pool.bench(pool.lines[1], "x")
    sent = []
    for index in range(5):
        session, fetcher = proxied(
            {f"{STORE}/p": (200, "ok"), f"{STORE}/q": (200, "ok")}, pool=pool, store_index=index
        )
        await get(session, f"{STORE}/p")
        await get(session, f"{STORE}/q")
        sent.append(lines_sent(fetcher))
        # Assigned past the benched line, not moved off it
        assert session.proxy.changes == 0
    assert sent == [[0, 0], [2, 2], [2, 2], [0, 0], [2, 2]]


async def test_403_switches_the_proxy_and_the_profile_together(caplog):
    caplog.set_level("INFO", logger="shopify_spy")
    session, fetcher = proxied(
        {f"{STORE}/p": by_line((403, ""), (200, "ok"))},
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p")).status == 200
    assert lines_sent(fetcher) == [0, 1]
    assert profiles_sent(fetcher) == ["chrome", "safari"]
    assert (session.proxy.changes, session.stats.identity_changes) == (1, 1)
    # The refusal may have been about the address, so the host doesn't rule chrome out
    assert session.registry.refused_identities(STORE) == set()
    assert "Switching proxy for shop.test: line 1 -> line 2 (http://p1.test:8001)" in caplog.text
    assert "Switching browser profile for shop.test: chrome -> safari" in caplog.text


async def test_429_switches_the_proxy_alone(caplog):
    """A rate limit is counted per address, so a new profile wouldn't help."""
    caplog.set_level("INFO", logger="shopify_spy")
    session, fetcher = proxied(
        {f"{STORE}/p": by_line((429, ""), (200, "ok"))},
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p")).status == 200
    assert lines_sent(fetcher) == [0, 1]
    assert profiles_sent(fetcher) == ["chrome", "chrome"]
    assert (session.proxy.changes, session.stats.identity_changes) == (1, 0)
    assert "Switching proxy for shop.test: line 1 -> line 2 (http://p1.test:8001)" in caplog.text
    assert "Switching browser profile" not in caplog.text


async def test_430_is_retried_on_the_same_proxy_and_profile():
    session, fetcher = proxied(
        {f"{STORE}/p": Seq([(430, ""), (200, "ok")])},
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p")).status == 200
    assert lines_sent(fetcher) == [0, 0]
    assert profiles_sent(fetcher) == ["chrome", "chrome"]
    assert (session.proxy.changes, session.stats.identity_changes) == (0, 0)


async def test_refusal_switches_the_proxy_alone_with_no_profile_left():
    session, fetcher = proxied(
        {f"{STORE}/p": by_line((403, ""), (200, "ok"))},
        identity=IdentityPool(profiles=("chrome", "safari")),
    )
    session.registry.refused_identities(STORE).add("safari")
    assert (await get(session, f"{STORE}/p")).status == 200
    assert lines_sent(fetcher) == [0, 1]
    assert profiles_sent(fetcher) == ["chrome", "chrome"]
    assert (session.proxy.changes, session.stats.identity_changes) == (1, 0)


async def test_refusal_switches_the_proxy_alone_with_a_custom_user_agent():
    session, fetcher = proxied(
        {f"{STORE}/p": by_line((403, ""), (200, "ok"))},
        identity=IdentityPool(user_agent="TestAgent/1.0"),
    )
    assert (await get(session, f"{STORE}/p")).status == 200
    assert lines_sent(fetcher) == [0, 1]
    assert {r.identity.user_agent for r in fetcher.requests} == {"TestAgent/1.0"}
    assert (session.proxy.changes, session.stats.identity_changes) == (1, 0)


async def test_refusal_switches_the_proxy_on_a_transport_without_rotation():
    session, fetcher = proxied(
        {f"{STORE}/p": by_line((403, ""), (200, "ok"))},
        retry=RetryPolicy(retries=2, backoff=False, rotate_on=frozenset()),
        identity=IdentityPool(profiles=PROFILES),
    )
    assert (await get(session, f"{STORE}/p")).status == 200
    assert lines_sent(fetcher) == [0, 1]
    assert (session.proxy.changes, session.stats.identity_changes) == (1, 0)


async def test_proxy_switch_on_a_429_still_waits_out_its_retry_after():
    sent = []

    def route(request):
        sent.append((line_of(request), now()))
        return (429, "", {"Retry-After": "1"}) if len(sent) == 1 else (200, "ok")

    session, _ = proxied({f"{STORE}/p": route}, retry=RetryPolicy(retries=2))
    async with asyncio.timeout(3):
        assert (await session.get(f"{STORE}/p")).status == 200
    [(first_line, first), (second_line, second)] = sent
    assert (first_line, second_line) == (0, 1)
    assert second - first >= 0.95
    assert session.proxy.changes == 1


async def test_detection_challenge_on_a_403_keeps_the_proxy():
    """A WAF path rule may challenge /products.json on any store; that spends neither
    a retry nor the store's one proxy switch."""
    session, fetcher = proxied({f"{STORE}/p": by_line(CHALLENGE, (200, "ok"))})
    assert (await get(session, f"{STORE}/p", kind=DETECT_PRODUCTS)).status == 403
    assert lines_sent(fetcher) == [0]
    assert (session.proxy.changes, session.proxy.stopped) == (0, False)


@pytest.mark.parametrize(
    ("refusal", "profiles"),
    [
        ((403, ""), ["chrome", "safari"]),
        ((429, ""), ["chrome", "chrome"]),
        (CHALLENGE, ["chrome", "safari"]),
    ],
)
async def test_concurrent_refusals_of_one_proxy_switch_it_once(refusal, profiles):
    urls = [f"{STORE}/{name}" for name in "abc"]
    route = on_line_0_together(refusal, len(urls))
    session, fetcher = proxied(dict.fromkeys(urls, route), identity=IdentityPool(profiles=PROFILES))
    responses = await asyncio.gather(*(get(session, url) for url in urls))
    assert [r.status for r in responses] == [200] * 3
    for url in urls:
        assert lines_sent(fetcher, url) == [0, 1]
    assert session.proxy.changes == 1
    assert session.stats.identity_changes == (profiles[1] != "chrome")
    for url in urls:
        assert profiles_sent(fetcher, url) == profiles
    assert session.registry.refused_identities(STORE) == set()


@pytest.mark.parametrize(
    ("status", "expected", "profiles"),
    [
        (403, StoreStatus.forbidden, ["chrome", "safari", "firefox"]),
        (429, StoreStatus.rate_limited, ["chrome", "chrome", "safari"]),
    ],
)
async def test_refused_on_the_switched_proxy_switches_the_profile_then_ends(
    status, expected, profiles
):
    """The switched-to proxy is refused before it answered: the proxy stays, and the
    profile switches alone, on trial as without a list."""
    session, fetcher = proxied(
        {f"{STORE}/p": (status, "")}, identity=IdentityPool(profiles=PROFILES)
    )
    assert (await get(session, f"{STORE}/p")).status == status
    assert lines_sent(fetcher) == [0, 1, 1]
    assert profiles_sent(fetcher) == profiles
    assert (session.proxy.changes, session.stats.identity_changes) == (1, len(set(profiles)) - 1)
    assert session.proxy.stopped
    assert session.identity.stopped
    stats = session.stats
    assert (
        diagnose(items=0, errored=False, truncated=False, finish_reason="finished", stats=stats)
        is expected
    )


async def test_challenge_switches_the_proxy_and_is_retried():
    session, fetcher = proxied(
        {f"{STORE}/p": by_line(CHALLENGE, (200, "ok"))}, identity=IdentityPool(profiles=PROFILES)
    )
    assert (await get(session, f"{STORE}/p")).status == 200
    assert lines_sent(fetcher) == [0, 1]
    assert profiles_sent(fetcher) == ["chrome", "safari"]
    assert (session.proxy.changes, session.stats.identity_changes) == (1, 1)


async def test_challenge_on_every_proxy_switches_the_profile_only_with_the_proxy():
    session, fetcher = proxied({f"{STORE}/p": CHALLENGE}, identity=IdentityPool(profiles=PROFILES))
    assert (await get(session, f"{STORE}/p")).status == 403
    assert lines_sent(fetcher) == [0, 1]
    assert profiles_sent(fetcher) == ["chrome", "safari"]
    assert (session.proxy.changes, session.stats.identity_changes) == (1, 1)
    assert session.registry.refused_identities(STORE) == set()


@pytest.mark.parametrize(
    ("kind", "url"), [(IMAGE, f"{STORE}/a.jpg"), (MYSHOPIFY, "https://acme.myshopify.com/p")]
)
async def test_image_and_myshopify_challenges_leave_the_proxy_alone(kind, url):
    session, fetcher = proxied({url: by_line(CHALLENGE, (200, "ok"))})
    assert (await get(session, url, kind=kind)).status == 403
    assert lines_sent(fetcher) == [0]
    assert session.proxy.current.line.line == 1
    assert session.proxy.changes == 0


@pytest.mark.parametrize("kind", [IMAGE, MYSHOPIFY])
async def test_non_rotating_kind_refusal_keeps_the_proxy(kind):
    url = "https://acme.myshopify.com/p" if kind is MYSHOPIFY else f"{STORE}/a.jpg"
    session, fetcher = proxied({url: by_line((403, ""), (200, "ok"))})
    assert (await get(session, url, kind=kind)).status == 403
    assert lines_sent(fetcher) == [0]
    assert session.proxy.changes == 0


async def test_2xx_challenge_on_both_lines_stops_the_proxy_trial():
    challenge = (200, "", {"cf-mitigated": "challenge"})
    session, fetcher = proxied({f"{STORE}/a": challenge, f"{STORE}/b": challenge})
    assert (await get(session, f"{STORE}/a")).status == 200
    assert (await get(session, f"{STORE}/b")).status == 200
    assert lines_sent(fetcher) == [0, 1, 1]
    assert session.proxy.changes == 1
    assert session.proxy.stopped


S0 = "http://user-session-{session}:s3cret0@s0.test:7000"  # kingfisher:ignore
S1 = "http://user-session-{session}:s3cret1@s1.test:7001"  # kingfisher:ignore


def session_id(request):
    return re.search(r"session-([^:]*):", request.proxy).group(1)


async def test_session_lines_give_each_store_an_id_and_a_fresh_one_on_refusal(caplog):
    caplog.set_level("DEBUG", logger="shopify_spy")
    pool = proxy_pool(S0, S1)
    url = f"{STORE}/p"
    # Store 0's line refuses the credentials, so it moves to store 1's, which refuses
    # its first session
    first, first_fetcher = proxied(
        {url: by_line((407, ""), Seq([(403, ""), (200, "ok")]))}, pool=pool
    )
    second, second_fetcher = proxied({url: (200, "ok")}, pool=pool, store_index=1)
    assert (await get(first, url)).status == 200
    assert (await get(second, url)).status == 200
    first_ids = [session_id(r) for r in first_fetcher.requests]
    [second_id] = [session_id(r) for r in second_fetcher.requests]
    assert all(SESSION_ID.fullmatch(i) for i in [*first_ids, second_id])
    assert lines_sent(first_fetcher) == [0, 1, 1]
    assert len({*first_ids, second_id}) == 4
    assert first.proxy.current.line.line == 2
    assert first.proxy.changes == 2  # the bench, then the session swap
    assert "Switching proxy session for shop.test on line 2" in caplog.text
    assert "Benched the proxy on line 1 (http://s0.test:7000)" in caplog.text
    for secret in [*first_ids, second_id, "s3cret", "user-session"]:
        assert secret not in caplog.text


async def test_no_rotate_keeps_the_proxy_session_and_profile():
    session, fetcher = proxied(
        {f"{STORE}/p": Seq([(403, ""), (429, ""), (200, "ok")])},
        pool=proxy_pool(S0, S1),
        rotation=False,
        identity=IdentityPool(profiles=PROFILES, rotation=False),
    )
    assert (await get(session, f"{STORE}/p")).status == 200
    assert lines_sent(fetcher) == [0, 0, 0]
    assert len({session_id(r) for r in fetcher.requests}) == 1
    assert set(profiles_sent(fetcher)) == {"chrome"}
    assert (session.proxy.changes, session.stats.identity_changes) == (0, 0)


async def test_no_rotate_still_moves_off_a_benched_line():
    session, fetcher = proxied({f"{STORE}/p": by_line((407, ""), (200, "ok"))}, rotation=False)
    assert (await get(session, f"{STORE}/p")).status == 200
    assert lines_sent(fetcher) == [0, 1]
    assert session.proxy.changes == 1


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ((407, ""), "refused its credentials (407)"),
        (FetchProxyAuthError("proxy refused"), "refused its credentials (407)"),
        (FetchProxyUnreachable("no proxy"), "couldn't be reached"),
    ],
)
@pytest.mark.parametrize("kind", [STORE_KIND, IMAGE, MYSHOPIFY, DETECT_PROBE])
async def test_proxy_failure_benches_the_line_and_resends_without_a_retry(
    failure, reason, kind, caplog
):
    url = "https://acme.myshopify.com/p" if kind is MYSHOPIFY else f"{STORE}/p"
    session, fetcher = proxied(
        {url: by_line(failure, (200, "ok"))}, retry=RetryPolicy(retries=0, backoff=False)
    )
    assert (await get(session, url, kind=kind)).status == 200
    assert lines_sent(fetcher) == [0, 1]
    assert session.proxy.pool.benched == {0: reason}
    assert session.proxy.changes == 1
    # The store wasn't reached through the benched line
    assert 407 not in session.stats.by_status
    assert not session.stats.transport_errors
    [warning] = warnings_of(caplog, "Benched")
    assert warning.getMessage() == (
        f"Benched the proxy on line 1 (http://p0.test:8000) for the rest of the run: {reason}"
    )


async def test_benched_407_then_403s_is_forbidden_not_no_response():
    session, _ = proxied({f"{STORE}/p": by_line((407, ""), (403, ""))})
    assert (await get(session, f"{STORE}/p")).status == 403
    stats = session.stats
    assert set(stats.by_status) == {403}
    assert (
        diagnose(items=0, errored=False, truncated=False, finish_reason="finished", stats=stats)
        is StoreStatus.forbidden
    )


@pytest.mark.parametrize(
    ("failures", "exhausted"),
    [
        (((407, ""), FetchProxyUnreachable("no proxy")), FetchProxyUnreachable),
        ((FetchProxyUnreachable("no proxy"), (407, "")), FetchProxyAuthError),
    ],
)
async def test_every_line_benched_fails_the_next_request_without_a_send(
    failures, exhausted, caplog
):
    url, other = f"{STORE}/p", f"{STORE}/q"
    session, fetcher = proxied({url: by_line(*failures), other: (200, "ok")})
    try:
        response = await get(session, url)
    except RequestFailed as exc:  # the last bench was an unreachable proxy
        assert isinstance(exc.cause, FetchProxyUnreachable)
    else:  # the last bench was a 407, returned as the request's outcome
        assert response.status == 407
    assert lines_sent(fetcher) == [0, 1]
    with pytest.raises(RequestFailed) as excinfo:
        await get(session, other)
    assert type(excinfo.value.cause) is exhausted
    assert fetcher.count(other) == 0
    assert len(warnings_of(caplog, "Every proxy in the list is benched")) == 1


async def test_every_line_benched_fails_without_waiting_a_turn():
    pool = proxy_pool(P0)
    pool.bench(pool.lines[0], "x")
    session, fetcher = proxied({f"{STORE}/p": (200, "ok")}, pool=pool)
    slot = session.registry.slot(f"{STORE}/p", None)
    slot.wait_turn = None  # calling it fails the test
    with pytest.raises(RequestFailed):
        await get(session, f"{STORE}/p")
    assert fetcher.requests == []
    assert session.stats.transport_errors == {"FetchProxyUnreachable": 1}


async def test_one_hanging_store_never_benches_its_line():
    pool = proxy_pool(P0)
    url = f"{STORE}/p"
    timeout = FetchTimeout("timed out")
    hanging, _ = proxied({url: timeout, f"{STORE}/q": timeout}, pool=pool)
    answering, _ = proxied({url: (200, "ok")}, pool=pool, store_index=1)
    with pytest.raises(RequestFailed):
        await get(hanging, url)
    assert (await get(answering, url)).status == 200
    with pytest.raises(RequestFailed):
        await get(hanging, f"{STORE}/q")
    assert pool.benched == {}


@pytest.mark.parametrize(
    ("proxies", "error", "reason"),
    [
        ((P0, P1), FetchTimeout("timed out"), "timed out"),
        (("socks5://u:s3cret@p0.test:1080", P1), FetchProxyFailed("curl 97"), "failed (curl 97)"),
    ],
)
async def test_failures_from_two_stores_bench_a_line_and_both_move_on(proxies, error, reason):
    pool = proxy_pool(*proxies)
    url = f"{STORE}/p"
    route = on_line_0_together(error, 2)
    # A short backoff lets each store's retry wait for the other's failure
    retry = RetryPolicy(retries=2, base_delay=0.05)
    sessions = [proxied({url: route}, pool=pool, store_index=i, retry=retry)[0] for i in (0, 2)]
    responses = await asyncio.gather(*(get(session, url) for session in sessions))
    assert [r.status for r in responses] == [200, 200]
    assert pool.benched == {0: reason}
    assert [s.proxy.current.line.line for s in sessions] == [2, 2]


async def test_two_hanging_stores_bench_their_only_line():
    pool = proxy_pool(P0)
    url = f"{STORE}/p"
    route = on_line_0_together(FetchTimeout("timed out"), 2)
    sessions = [proxied({url: route}, pool=pool, store_index=i)[0] for i in (0, 1)]
    results = await asyncio.gather(*(get(s, url) for s in sessions), return_exceptions=True)
    assert all(isinstance(r, RequestFailed) for r in results)
    assert pool.benched == {0: "timed out"}


@pytest.mark.parametrize(
    ("line", "benched"),
    [("https://u:s3cret@p0.test:8443", {0: "TLS failed"}), (P0, {})],  # kingfisher:ignore
)
async def test_tls_errors_from_two_stores_bench_only_an_https_line(line, benched):
    pool = proxy_pool(line, P1)
    url = f"{STORE}/p"
    route = on_line_0_together(FetchTLSError("certificate"), 2)
    sessions = [proxied({url: route}, pool=pool, store_index=i)[0] for i in (0, 2)]
    results = await asyncio.gather(*(get(s, url) for s in sessions), return_exceptions=True)
    assert all(isinstance(r, RequestFailed) for r in results)
    assert pool.benched == benched


async def test_a_response_between_two_stores_failures_keeps_the_line():
    pool = proxy_pool(P0, P1)
    url = f"{STORE}/p"
    first, _ = proxied({url: FetchTimeout("timed out")}, pool=pool, retry=RetryPolicy(retries=0))
    answering, _ = proxied({url: (200, "ok")}, pool=pool, store_index=2)
    second, _ = proxied({url: FetchTimeout("timed out")}, pool=pool, store_index=4)
    with pytest.raises(RequestFailed):
        await get(first, url)
    await get(answering, url)
    with pytest.raises(RequestFailed):
        await get(second, url)
    assert pool.benched == {}


async def stall(request):
    await asyncio.sleep(30)


async def test_bail_stalls_from_two_stores_bench_a_line():
    pool = proxy_pool(P0, P1)
    url = f"{STORE}/p"
    sessions = [proxied({url: stall}, pool=pool, store_index=i)[0] for i in (0, 2)]
    tasks = [asyncio.create_task(s.get(url)) for s in sessions]
    await asyncio.sleep(0.3)
    sessions[0].note_bail(0.5)
    assert pool.benched == {}
    sessions[1].note_bail(0.5)
    assert pool.benched == {0: "timed out"}
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_bail_without_a_long_stalled_request_counts_for_no_line():
    pool = proxy_pool(P0, P1)
    url = f"{STORE}/p"
    idle, recent, stalled = (proxied({url: stall}, pool=pool, store_index=i)[0] for i in (0, 2, 4))
    tasks = [asyncio.create_task(s.get(url)) for s in (recent, stalled)]
    await asyncio.sleep(0.3)
    idle.note_bail(0.5)  # nothing in flight
    recent.note_bail(2)  # in flight for less than half the bail
    stalled.note_bail(0.5)
    # Only one store counted, so the line stays live
    assert pool.benched == {}
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    make_session()[0].note_bail(0.5)  # without a list it does nothing


async def test_requests_on_both_lines_keep_the_origins_min_delay():
    registry = HostRegistry(
        concurrent_requests=16,
        throttle=ThrottleSettings(start_delay=0.0, min_delay=0.3, jitter=0.0),
        respect_robots_txt=False,
    )
    sent = []

    async def route(request):
        sent.append(now())
        refused = line_of(request) == 0 and len(sent) <= 2
        await asyncio.sleep(0.4)  # in flight on line 0 while others go out on line 1
        return (403, "") if refused else (200, "ok")

    urls = [f"{STORE}/{name}" for name in "abc"]
    session, fetcher = proxied(dict.fromkeys(urls, route), registry=registry)
    async with asyncio.timeout(5):
        responses = await asyncio.gather(*(session.get(url) for url in urls))
    assert [r.status for r in responses] == [200] * 3
    assert set(lines_sent(fetcher)) == {0, 1}
    assert session.proxy.changes == 1
    gaps = [b - a for a, b in zip(sent, sent[1:], strict=False)]
    assert len(sent) == 5
    assert min(gaps) >= 0.3 - 0.01


async def test_myshopify_slot_holds_one_request_at_a_time_across_lines():
    registry = HostRegistry(
        concurrent_requests=16, throttle=ThrottleSettings(enabled=False), respect_robots_txt=False
    )
    pool = proxy_pool(P0, P1)
    in_flight = peak = 0
    lines = []

    async def route(request):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        lines.append(line_of(request))
        await asyncio.sleep(0.05)
        in_flight -= 1
        return (200, "ok")

    urls = [f"https://acme.myshopify.com/products.json?page={i}" for i in range(3)]
    sessions = [
        proxied(dict.fromkeys(urls, route), pool=pool, store_index=i, registry=registry)[0]
        for i in (0, 1)
    ]
    await asyncio.gather(*(get(s, url, kind=MYSHOPIFY) for s in sessions for url in urls))
    assert peak == 1
    assert sorted(lines) == [0, 0, 0, 1, 1, 1]
