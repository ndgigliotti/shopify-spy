"""Public API behavior: spy.scrape / spy.scrape_async (plan §4.3, §4.4, §4.8, §7.1)."""

import asyncio
import gc
import http.server
import ipaddress
import logging
import subprocess
import sys
import threading
import time
import urllib.parse
import warnings

import pytest

import shopify_spy as spy
from shopify_spy import _address, _runner
from shopify_spy._fetch import (
    CurlCffiFetcher,
    FakeFetcher,
    FetchConnectionError,
    FetchTLSError,
    Seq,
)
from tests.flow_support import (
    FAST,
    STORE,
    bulk_url,
    catalog,
    products,
    scrape,
    urlset,
    woo_url,
)

OTHER = "https://other.test"


def fake(routes, **kw):
    fetcher = FakeFetcher(routes, **kw)
    return lambda: fetcher


def ok_routes(store=STORE, n=2):
    return catalog(n, store)


def hang(seconds=30):
    async def respond(request):
        await asyncio.sleep(seconds)
        return products(1)

    return respond


# --- URL handling ---


def test_single_string_url():
    items, result, _ = scrape(ok_routes(), "shop.test")
    assert len(items) == 2
    assert result.stores[0].input_url == "shop.test"
    assert result.stores[0].url == STORE


@pytest.mark.parametrize("urls", ["a.com,b.com", "a.com b.com", "a.com\nb.com"])
def test_multi_url_string_rejected(urls):
    with pytest.raises(ValueError, match="list"):
        spy.scrape(urls)


@pytest.mark.parametrize(
    "url", ["ftp://a.com", "http://", "https://a.com:99999", "https://user@a.com"]
)
def test_invalid_url_raises_at_call_time(url):
    with pytest.raises(ValueError, match="invalid URL"):
        spy.scrape([url])


def test_duplicates_deduped_keeping_first_input_url():
    routes = ok_routes()
    urls = ["shop.test/products/x", STORE, "https://SHOP.test/collections/y"]
    items, result, fetcher = scrape(routes, urls)
    assert len(result.stores) == 1
    assert result.stores[0].input_url == "shop.test/products/x"
    assert len(items) == 2
    assert fetcher.count(bulk_url(1)) == 1


def test_paths_ignored():
    _, result, fetcher = scrape(ok_routes(), f"{STORE}/products/some-hat?x=1")
    assert result.stores[0].url == STORE
    assert fetcher.count(bulk_url(1)) == 1


def test_platform_defaults_to_auto():
    assert spy.ScrapeOptions().platform == "auto"


def test_platform_auto_accepted_and_a_typo_rejected():
    spy.scrape(STORE, platform="auto")  # nothing runs until iteration
    with pytest.raises(ValueError, match="platform"):
        spy.scrape(STORE, platform="aut")


def test_platform_squarespace_accepted_and_a_typo_rejected():
    spy.scrape(STORE, platform="squarespace")  # nothing runs until iteration
    with pytest.raises(ValueError, match="platform"):
        spy.scrape(STORE, platform="squarespac")


def test_platform_prestashop_accepted_and_a_typo_rejected():
    spy.scrape(STORE, platform="prestashop")  # nothing runs until iteration
    with pytest.raises(ValueError, match="platform"):
        spy.scrape(STORE, platform="prestashp")


def test_images_without_images_dir():
    with pytest.raises(ValueError, match="images_dir"):
        spy.scrape(STORE, images=True)


def test_unknown_kwarg_rejected():
    with pytest.raises(ValueError, match="limit"):
        spy.scrape(STORE, limit=5)


def test_negative_min_delay_rejected():
    with pytest.raises(ValueError, match="throttle_min_delay"):
        spy.scrape(STORE, throttle_min_delay=-1)


def test_min_delay_defaults_to_one_second():
    from shopify_spy._api import ScrapeOptions

    assert ScrapeOptions().throttle_min_delay == 1.0


def test_negative_image_delay_rejected():
    with pytest.raises(ValueError, match="throttle_image_delay"):
        spy.scrape(STORE, throttle_image_delay=-1)


def test_image_delay_defaults_to_a_quarter_second():
    from shopify_spy._api import ScrapeOptions

    assert ScrapeOptions().throttle_image_delay == 0.25


def test_jitter_defaults_to_half_and_is_bounded():
    from shopify_spy._api import ScrapeOptions

    assert ScrapeOptions().throttle_jitter == 0.5
    with pytest.raises(ValueError, match="throttle_jitter"):
        spy.scrape(STORE, throttle_jitter=1.5)


def test_nothing_runs_until_iteration():
    fetcher = FakeFetcher(ok_routes())
    spy.scrape(STORE, fetcher_factory=lambda: fetcher, **FAST)
    assert fetcher.requests == []


# --- on_failure and strict ---


def test_on_failure_raise_when_all_failed():
    run = spy.scrape(
        ["a.test", "b.test"], platform="shopify", fetcher_factory=fake({}), throttle=False
    )
    with pytest.raises(spy.ScrapeFailed) as exc_info:
        list(run)
    message = str(exc_info.value)
    assert "a.test: not_found" in message
    assert "b.test: not_found" in message
    assert len(exc_info.value.result.stores) == 2
    assert run.result.failed == exc_info.value.result.failed


def test_rate_limited_store_fails():
    run = spy.scrape(STORE, fetcher_factory=fake({bulk_url(1): (429, "")}), **FAST)
    with pytest.raises(spy.ScrapeFailed, match="shop.test: rate_limited"):
        run.collect().raise_for_status()
    [store] = run.result.stores
    assert store.status == spy.StoreStatus.rate_limited
    assert store.failed
    assert store.responses_by_status == {429: 3, 404: 1}  # then the sitemap fallback
    assert store.rate_limited_requests == 1


def test_rate_limited_woocommerce_fallback_fails():
    """Store API gone (404), and the product-page fallback answers 429."""
    # The wrong-platform probe 404s too, so only fallback requests get the 429s
    routes = {
        f"{STORE}/robots.txt": (404, ""),
        woo_url(1): (404, ""),
        f"{STORE}/products.json": (404, ""),
    }
    fetcher = FakeFetcher(routes, default_status=429)
    run = spy.scrape(STORE, fetcher_factory=lambda: fetcher, **{**FAST, "platform": "woocommerce"})
    run.collect()
    [store] = run.result.stores
    assert store.status == spy.StoreStatus.rate_limited
    assert store.responses_by_status == {404: 1}  # fallback requests aren't counted


def test_retry_after_wait_on_a_new_profile_outlasts_bail():
    """A 429 whose Retry-After is longer than --bail: the store waits and recovers."""

    async def slow_products(request):
        # Answers after --bail would have fired had the wait counted against it
        await asyncio.sleep(0.1)
        return products(1)

    routes = catalog(Seq([(429, "", {"Retry-After": "1"}), slow_products]))
    items, result, fetcher = scrape(routes, bail=0.3, _backoff=True, retries=1)
    [store] = result.stores
    assert store.status == spy.StoreStatus.ok
    assert len(items) == 1
    first, retry = [r.identity.impersonate for r in fetcher.requests if r.url == bulk_url(1)]
    assert (first, retry) == ("chrome", "safari")


def test_retry_after_waits_are_excused_from_bail_per_request():
    """An IP-limited store waits out every Retry-After, then ends rate_limited."""
    limited = (429, "", {"Retry-After": "1"})
    routes = {f"{STORE}/robots.txt": limited, bulk_url(1): limited, f"{STORE}/sitemap.xml": limited}
    _, result, _ = scrape(routes, bail=0.1, _backoff=True, retries=0)
    [store] = result.stores
    assert store.status == spy.StoreStatus.rate_limited
    assert store.finish_reason != "bail"
    # robots.txt's pause holds /products.json, whose pause holds sitemap.xml
    assert 1.8 <= store.duration < 3


def test_on_failure_raise_not_when_some_succeed():
    run = spy.scrape(
        [STORE, OTHER], platform="shopify", fetcher_factory=fake(ok_routes()), throttle=False
    )
    assert len(list(run)) == 2
    assert [s.status for s in run.result.stores] == ["ok", "not_found"]


def test_strict_raises_when_any_failed_and_yielded_items_stay_yielded():
    run = spy.scrape(
        [STORE, OTHER],
        platform="shopify",
        fetcher_factory=fake(ok_routes()),
        throttle=False,
        strict=True,
    )
    seen = []
    with pytest.raises(spy.ScrapeFailed, match="other.test: not_found"):
        for item in run:
            seen.append(item)
    assert len(seen) == 2


def test_on_failure_warn():
    run = spy.scrape(
        "a.test", platform="shopify", fetcher_factory=fake({}), throttle=False, on_failure="warn"
    )
    with pytest.warns(spy.ScrapeWarning, match="a.test: not_found"):
        assert list(run) == []
    assert run.result.failed[0].status == "not_found"


def test_on_failure_ignore():
    run = spy.scrape(
        "a.test",
        platform="shopify",
        fetcher_factory=fake({}),
        throttle=False,
        on_failure="ignore",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert list(run) == []
    assert run.result.failed[0].status == "not_found"


# --- Results and lifecycle ---


def test_result_before_completion_raises():
    run = spy.scrape(STORE, fetcher_factory=fake(ok_routes()), **FAST)
    with pytest.raises(RuntimeError, match="iterate to completion"):
        run.result
    it = iter(run)
    next(it)
    with pytest.raises(RuntimeError, match="iterate to completion"):
        run.result
    run.close()


def test_result_after_break_marks_unfinished_closed():
    routes = {bulk_url(1): products(250), bulk_url(2): hang(), bulk_url(1, OTHER): hang()}
    run = spy.scrape([STORE, OTHER], fetcher_factory=fake(routes), **FAST)
    with run:
        for _ in run:
            break
    result = run.result
    assert [s.finish_reason for s in result.stores] == ["closed", "closed"]
    assert not any(s.complete for s in result.stores)
    assert result.stores[0].items >= 1


def test_result_after_bare_break_without_with():
    # Plan §4.3/§4.4: `break` closes the run and run.result is valid afterwards
    routes = {bulk_url(1): products(250), bulk_url(2): hang()}
    run = spy.scrape(STORE, fetcher_factory=fake(routes), **FAST)
    for _ in run:
        break
    assert run.result.stores[0].finish_reason == "closed"


def test_collect_returns_items():
    result = spy.scrape(
        [STORE, OTHER], fetcher_factory=fake({**ok_routes(), **ok_routes(OTHER, 3)}), **FAST
    ).collect()
    assert len(result.items) == 5
    assert result.total_items == 5
    assert result.finish_reason == "finished"
    assert {s.status for s in result.stores} == {"ok"}


def test_first_returns_one_item_and_closes():
    routes = {bulk_url(1): products(250), bulk_url(2): hang()}
    run = spy.scrape(STORE, fetcher_factory=fake(routes), **FAST)
    start = time.monotonic()
    item = run.first()
    assert item["product"]["handle"] == "p0"
    assert time.monotonic() - start < 3
    assert run.result.stores[0].finish_reason == "closed"


def test_first_raises_scrape_failed_without_items():
    run = spy.scrape(STORE, fetcher_factory=fake({}), **FAST)
    with pytest.raises(spy.ScrapeFailed, match="not_found"):
        run.first()


def test_iterating_twice_raises():
    run = spy.scrape(STORE, fetcher_factory=fake(ok_routes()), **FAST)
    list(run)
    with pytest.raises(RuntimeError, match="once"):
        iter(run)


def test_stores_snapshot():
    run = spy.scrape(STORE, fetcher_factory=fake(ok_routes()), **FAST)
    assert run.stores == []
    assert not run.done
    list(run)
    assert run.done
    assert run.stores[0].items == 2


def test_zip_interleaved_sync_runs():
    a = spy.scrape(STORE, fetcher_factory=fake(ok_routes(n=3)), **FAST)
    b = spy.scrape(OTHER, fetcher_factory=fake(ok_routes(OTHER, 3)), **FAST)
    pairs = list(zip(a, b))
    assert len(pairs) == 3
    assert {x["store"] for x, _ in pairs} == {"shop.test"}
    assert {y["store"] for _, y in pairs} == {"other.test"}


class ConsumerError(Exception):
    pass


def test_exception_in_consumer_with_block_cleans_up():
    routes = {bulk_url(1): products(250), bulk_url(2): hang()}
    start = time.monotonic()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        run = spy.scrape(STORE, fetcher_factory=fake(routes), **FAST)
        with pytest.raises(ConsumerError):
            with run:
                for _ in run:
                    raise ConsumerError
        gc.collect()
    assert time.monotonic() - start < 3
    assert run.result.stores[0].finish_reason == "closed"
    assert [str(w.message) for w in caught] == []


def test_exception_in_bare_for_loop_cleans_up():
    routes = {bulk_url(1): products(250), bulk_url(2): hang()}
    start = time.monotonic()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        run = spy.scrape(STORE, fetcher_factory=fake(routes), **FAST)

        def consume():
            for _ in run:
                raise ConsumerError

        with pytest.raises(ConsumerError):
            consume()
        gc.collect()
    assert time.monotonic() - start < 3
    # Leaving the for loop by an exception closes the run (plan §4.4)
    assert run.done
    assert run.result.stores[0].finish_reason == "closed"
    assert [str(w.message) for w in caught] == []


def test_store_error_isolated():
    def explode(request):
        raise RuntimeError("adapter bug")

    routes = {**ok_routes(), bulk_url(1, OTHER): explode}
    items, result, _ = scrape(routes, [STORE, OTHER])
    assert len(items) == 2
    good, bad = result.stores
    assert good.status == "ok"
    assert bad.status == spy.StoreStatus.error
    assert bad.finish_reason == "error"
    assert any("adapter bug" in e for e in bad.errors)
    assert result.finish_reason == "crawler_failed"


def test_request_shutdown_ends_iteration_normally():
    routes = {bulk_url(1): products(250), bulk_url(2): products(250, 250)}
    run = spy.scrape(STORE, fetcher_factory=fake(routes), **FAST)
    start = time.monotonic()
    count = 0
    for _ in run:
        count += 1
        if count == 1:
            run.request_shutdown()
    elapsed = time.monotonic() - start
    store = run.result.stores[0]
    assert store.finish_reason == "shutdown"
    assert not store.complete
    assert 1 <= count < 500
    assert elapsed < 5, f"graceful shutdown took {elapsed:.1f}s"


def test_nothing_printed_to_stdout(capsys):
    scrape(ok_routes(), [STORE, OTHER])
    assert capsys.readouterr().out == ""


def test_import_boundary():
    code = (
        "import shopify_spy, sys; "
        "print([m for m in ('typer','yaml','scrapy','curl_cffi') if m in sys.modules])"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


class _NotFound(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        self.server.agents.add(self.headers["User-Agent"])  # type: ignore[attr-defined]
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


def test_run_with_a_user_agent_sends_plain_requests(clean_proxy_env):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _NotFound)
    httpd.agents = set()  # type: ignore[attr-defined]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    store = f"http://127.0.0.1:{httpd.server_address[1]}"
    code = (
        "import shopify_spy as spy; "
        f"run = spy.scrape({store!r}, platform='shopify', user_agent='test-agent/1.0', "
        "on_failure='ignore', throttle=False); "
        "list(run); "
        "print(404 in run.result.stores[0].responses_by_status)"
    )
    try:
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert out.stdout.strip() == "True"
    assert httpd.agents == {"test-agent/1.0"}  # type: ignore[attr-defined]


# --- Status diagnosis ---


def _status(fetcher, **options):
    _, result, _ = scrape(fetcher, **options)
    return result.stores[0]


def test_status_robots_blocked():
    store = _status(FakeFetcher({f"{STORE}/robots.txt": (200, "User-agent: *\nDisallow: /\n")}))
    assert store.status == "robots_blocked"
    assert store.robots_disallowed > 0


def test_status_forbidden_after_retries():
    fetcher = FakeFetcher({f"{STORE}/robots.txt": (404, "")}, default_status=403)
    store = _status(fetcher, retries=2)
    assert store.status == "forbidden"
    assert fetcher.count(bulk_url(1)) == 3
    # One switch to the next profile, then the block is taken as not about identity
    profiles = [r.identity.impersonate for r in fetcher.requests if r.url == bulk_url(1)]
    assert profiles == ["chrome", "safari", "safari"]


def test_status_not_found():
    assert _status(FakeFetcher({})).status == "not_found"


def test_status_timed_out():
    start = time.monotonic()
    store = _status(FakeFetcher({bulk_url(1): hang(5)}), bail=0.3)
    assert time.monotonic() - start < 3
    assert store.status == "timed_out"
    assert store.finish_reason == "bail"


def test_status_no_response():
    err = FetchConnectionError("connection refused")
    store = _status(FakeFetcher({bulk_url(1): err, f"{STORE}/sitemap.xml": err}))
    assert store.status == "no_response"


def test_status_tls_error():
    err = FetchTLSError("certificate verify failed")
    fetcher = FakeFetcher({bulk_url(1): err, f"{STORE}/sitemap.xml": err})
    store = _status(fetcher)
    assert store.status == "tls_error"
    assert fetcher.count(bulk_url(1)) == 1  # not retried


def test_status_empty():
    fetcher = FakeFetcher({bulk_url(1): {"products": []}, f"{STORE}/sitemap.xml": urlset()})
    store = _status(fetcher)
    assert store.status == "empty"
    assert not store.failed


# --- Async API ---


async def test_sync_scrape_inside_running_loop_raises():
    with pytest.raises(RuntimeError, match="scrape_async"):
        list(spy.scrape(STORE, fetcher_factory=fake(ok_routes()), **FAST))


async def test_async_for_under_running_loop():
    async with asyncio.timeout(5):
        run = spy.scrape_async(STORE, fetcher_factory=fake(ok_routes()), **FAST)
        items = [item async for item in run]
    assert len(items) == 2
    assert run.result.stores[0].status == "ok"


async def test_await_returns_run_result():
    async with asyncio.timeout(5):
        result = await spy.scrape_async(STORE, fetcher_factory=fake(ok_routes(n=4)), **FAST)
    assert isinstance(result, spy.RunResult)
    assert len(result.items) == 4


async def test_async_collect_and_first():
    async with asyncio.timeout(5):
        result = await spy.scrape_async(STORE, fetcher_factory=fake(ok_routes()), **FAST).collect()
        assert len(result.items) == 2
        item = await spy.scrape_async(STORE, fetcher_factory=fake(ok_routes()), **FAST).first()
    assert item["product"]["handle"] == "p0"


async def test_async_first_raises_without_items():
    async with asyncio.timeout(5):
        with pytest.raises(spy.ScrapeFailed):
            await spy.scrape_async(STORE, fetcher_factory=fake({}), **FAST).first()


async def test_async_on_failure_raise():
    async with asyncio.timeout(5):
        with pytest.raises(spy.ScrapeFailed, match="a.test: not_found"):
            await spy.scrape_async(
                "a.test", platform="shopify", fetcher_factory=fake({}), throttle=False
            )


async def test_async_break_then_aclose():
    routes = {bulk_url(1): products(250), bulk_url(2): hang()}
    async with asyncio.timeout(5):
        run = spy.scrape_async(STORE, fetcher_factory=fake(routes), **FAST)
        async for _ in run:
            break
        await run.aclose()
    assert run.result.stores[0].finish_reason == "closed"


async def test_async_with_closes_on_break():
    routes = {bulk_url(1): products(250), bulk_url(2): hang()}
    async with asyncio.timeout(5):
        async with spy.scrape_async(STORE, fetcher_factory=fake(routes), **FAST) as run:
            async for _ in run:
                break
    assert run.done
    assert run.result.stores[0].finish_reason == "closed"


async def test_async_request_shutdown():
    routes = {bulk_url(1): products(250), bulk_url(2): products(250, 250)}
    async with asyncio.timeout(6):
        run = spy.scrape_async(STORE, fetcher_factory=fake(routes), **FAST)
        start = time.monotonic()
        count = 0
        async for _ in run:
            count += 1
            if count == 1:
                run.request_shutdown()
        elapsed = time.monotonic() - start
    assert run.result.stores[0].finish_reason == "shutdown"
    assert elapsed < 5, f"graceful shutdown took {elapsed:.1f}s"


# --- Proxy ---


@pytest.mark.parametrize("proxy", ["ftp://h:1", "h:8080", "http://", "http://h:notaport"])
def test_invalid_proxy_raises_at_call_time(proxy):
    with pytest.raises(ValueError, match="proxy must be"):
        spy.scrape("a.com", proxy=proxy)


def test_non_string_proxy_raises_type_error():
    with pytest.raises(TypeError, match="proxy must be a URL string, got int"):
        spy.scrape("a.com", proxy=8080)


def test_default_proxy_accepted(clean_proxy_env):
    spy.scrape("a.com", proxy=None)


def test_invalid_proxy_error_is_redacted():
    with pytest.raises(ValueError) as info:
        spy.scrape("a.com", proxy="ftp://u:secret@h:1")  # kingfisher:ignore
    assert "secret" not in str(info.value)


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "ALL_PROXY"])
def test_bad_environment_proxy_raises_at_call_time(clean_proxy_env, name):
    clean_proxy_env.setenv(name, "socks4://u:secret@h:1")
    with pytest.raises(ValueError, match="environment") as info:
        spy.scrape("a.com")
    assert "secret" not in str(info.value)


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "ALL_PROXY"])
def test_no_proxy_star_skips_environment_check(clean_proxy_env, name):
    clean_proxy_env.setenv(name, "socks4://h:1")
    clean_proxy_env.setenv("NO_PROXY", "*")
    spy.scrape("a.com")


@pytest.mark.parametrize("value", ["http://", "http://:8080", "http://h:99999"])
def test_lenient_environment_proxies_still_accepted(clean_proxy_env, value):
    clean_proxy_env.setenv("HTTPS_PROXY" if value.endswith("99999") else "HTTP_PROXY", value)
    spy.scrape("a.com")


def test_custom_fetcher_skips_environment_check(clean_proxy_env):
    clean_proxy_env.setenv("HTTPS_PROXY", "socks4://h:1")
    items, _, _ = scrape(ok_routes(), "shop.test")
    assert len(items) == 2


def test_custom_fetcher_ignores_explicit_proxy():
    items, _, _ = scrape(ok_routes(), "shop.test", proxy="socks5://h:1080")
    assert len(items) == 2


def test_proxy_407_fails_store_without_leaking_credentials(
    clean_proxy_env, recording_proxy, caplog
):
    proxy = recording_proxy(reject_connect=True)
    url = f"http://u:secret@127.0.0.1:{proxy.port}"
    caplog.set_level("DEBUG", logger="shopify_spy")
    run = spy.scrape(STORE, platform="shopify", proxy=url, retries=0, bail=None, throttle=False)
    with pytest.raises(spy.ScrapeFailed) as info:
        list(run)
    [store] = run.result.stores
    assert store.status == "no_response"
    assert store.hint == "the proxy refused its credentials (407); check the proxy URL"
    assert proxy.records and all(command == "CONNECT" for command, _, _ in proxy.records)
    assert "secret" not in repr(run.result)
    assert "secret" not in str(info.value)
    assert "secret" not in caplog.text
    assert f"Using proxy http://u:***@127.0.0.1:{proxy.port}" in caplog.text


def test_default_transport_resolves_hostnames_for_the_check(clean_proxy_env):
    calls = []
    table = {"shop.example": "8.8.8.8", "internal.test": "10.0.0.5"}

    async def stub(url):
        host = urllib.parse.urlsplit(url).hostname
        calls.append(host)
        return [ipaddress.ip_address(table[host])] if host in table else []

    store = "https://shop.example"
    fetcher = FakeFetcher({bulk_url(1, store): (302, "", {"Location": "https://internal.test/x"})})
    clean_proxy_env.setattr(_address, "resolve", stub)
    clean_proxy_env.setattr(_runner, "CurlCffiFetcher", lambda *a, **kw: fetcher)
    list(spy.scrape(store, **FAST))
    assert set(calls) == {"shop.example", "internal.test"}
    assert not [r.url for r in fetcher.requests if "internal.test" in r.url]

    calls.clear()
    list(spy.scrape(store, fetcher_factory=lambda: fetcher, **FAST))
    assert calls == []


def test_proxy_kept_out_of_option_reprs():
    from shopify_spy._api import ScrapeOptions
    from shopify_spy._runner import RunConfig

    url = "http://u:secret@gw:8000"  # kingfisher:ignore
    assert "secret" not in repr(ScrapeOptions(proxy=url))
    assert "secret" not in repr(RunConfig(proxy=url))


# --- Proxy lists ---

LINE_0 = "http://u:s3cret@p0.test:8000"
LINE_1 = "http://u:s3cret@p1.test:8000"  # kingfisher:ignore
DEAD_PROXY = "http://127.0.0.1:9"


def test_bad_proxies_entry_raises_without_its_credentials():
    with pytest.raises(ValueError, match="proxies line 2") as info:
        spy.scrape("a.com", proxies=[LINE_0, "ftp://u:s3cret@127.0.0.1:1"])  # kingfisher:ignore
    assert "s3cret" not in str(info.value)


@pytest.mark.parametrize("value", [LINE_0, LINE_0.encode()])
def test_proxies_as_a_string_raises_type_error_without_echoing_it(value):
    with pytest.raises(TypeError, match="proxies must be a list of URL strings") as info:
        spy.scrape("a.com", proxies=value)
    assert "s3cret" not in str(info.value)


def test_non_string_proxies_item_raises_type_error_without_echoing_the_list():
    with pytest.raises(TypeError, match="proxies must hold URL strings, got int") as info:
        spy.scrape("a.com", proxies=[LINE_0, 8080])
    assert "s3cret" not in str(info.value)


def test_proxy_and_proxies_cant_be_combined():
    with pytest.raises(ValueError, match="proxy and proxies can't be combined") as info:
        spy.scrape("a.com", proxy=LINE_0, proxies=[LINE_1])
    assert "s3cret" not in str(info.value)


def test_empty_proxies_raises():
    with pytest.raises(ValueError, match="proxies: no proxies"):
        spy.scrape("a.com", proxies=[])


def test_proxies_replace_a_bad_environment_proxy(clean_proxy_env):
    clean_proxy_env.setenv("HTTPS_PROXY", "socks4://h:1")
    spy.scrape("a.com", proxies=[LINE_0])  # nothing runs until iteration


def test_proxies_kept_out_of_option_reprs():
    from shopify_spy._api import ScrapeOptions
    from shopify_spy._proxies import parse_proxy_lines
    from shopify_spy._runner import RunConfig

    assert "s3cret" not in repr(ScrapeOptions(proxies=[LINE_0]))
    assert "s3cret" not in repr(RunConfig(proxies=parse_proxy_lines([LINE_0], "proxies")))


def _by_proxy(routes):
    """A route that answers by the proxy line the request went through."""

    def respond(request):
        return routes[request.proxy]

    return respond


def test_stores_are_spread_round_robin_and_keep_their_proxy():
    stores = [f"https://s{i}.test" for i in range(5)]
    routes = {url: page for s in stores for url, page in catalog(1, s).items()}
    fetcher = FakeFetcher(routes)
    run = spy.scrape(stores, fetcher_factory=lambda: fetcher, proxies=[LINE_0, LINE_1], **FAST)
    assert len(list(run)) == 5
    for i, (store, result) in enumerate(zip(stores, run.result.stores, strict=True)):
        sent = {r.proxy for r in fetcher.requests if r.url.startswith(store)}
        assert sent == {[LINE_0, LINE_1][i % 2]}
        assert (result.status, result.proxy_line, result.proxy_changes) == ("ok", i % 2 + 1, 0)
        assert result.proxy == f"http://p{i % 2}.test:8000"
        assert not result.via_proxy  # a custom transport may ignore the list


def test_proxy_line_counts_blank_and_comment_lines():
    run = spy.scrape(
        STORE,
        fetcher_factory=fake(ok_routes()),
        proxies=["# exit nodes", "", LINE_0],
        **FAST,
    )
    list(run)
    [store] = run.result.stores
    assert (store.proxy, store.proxy_line) == ("http://p0.test:8000", 3)


def test_a_refused_store_moves_to_the_next_proxy():
    routes = catalog(_by_proxy({LINE_0: (403, ""), LINE_1: products(2)}))
    run = spy.scrape(STORE, fetcher_factory=fake(routes), proxies=[LINE_0, LINE_1], **FAST)
    assert len(list(run)) == 2
    [store] = run.result.stores
    assert (store.status, store.proxy_line, store.proxy_changes) == ("ok", 2, 1)
    assert store.identity_changes == 1


@pytest.mark.parametrize("proxy", [None, "socks5://h:1080"])
def test_no_proxy_fields_without_a_list(proxy):
    _, result, _ = scrape(ok_routes(), "shop.test", proxy=proxy)
    [store] = result.stores
    assert (store.proxy, store.proxy_line, store.proxy_changes) == (None, None, 0)


def test_never_started_store_has_no_proxy_fields():
    from shopify_spy._runner import StoreState

    store = StoreState(input_url=STORE, url=STORE).result("shopify")
    assert (store.proxy, store.proxy_line, store.proxy_changes) == (None, None, 0)


class _StallingFetcher(FakeFetcher):
    """Every request through ``stalled`` waits forever (a proxy that never answers)."""

    def __init__(self, routes, stalled):
        super().__init__(routes)
        self.stalled = stalled

    async def fetch(self, request):
        if request.proxy == self.stalled:
            await asyncio.Event().wait()
        return await super().fetch(request)


def test_bail_stalls_from_two_stores_bench_the_proxy(caplog):
    stores = [f"https://s{i}.test" for i in range(5)]
    fetcher = _StallingFetcher(
        {url: page for s in stores for url, page in catalog(1, s).items()}, stalled=LINE_0
    )
    caplog.set_level("DEBUG", logger="shopify_spy")
    run = spy.scrape(
        stores,
        fetcher_factory=lambda: fetcher,
        proxies=[LINE_0, LINE_1],
        bail=0.5,
        max_concurrent_stores=1,
        **FAST,
    )
    assert len(list(run)) == 3
    results = run.result.stores
    assert [s.status for s in results] == ["timed_out", "ok", "timed_out", "ok", "ok"]
    assert [s.proxy_line for s in results] == [1, 2, 1, 2, 2]
    assert results[4].proxy_changes == 0  # assigned past the benched line
    assert not [r for r in fetcher.requests if r.url.startswith(stores[4]) and r.proxy == LINE_0]
    benches = [r for r in caplog.records if r.message.startswith("Benched the proxy")]
    assert [r.message for r in benches] == [
        "Benched the proxy on line 1 (http://p0.test:8000) for the rest of the run: timed out"
    ]
    assert "s3cret" not in caplog.text


def test_one_bailed_store_doesnt_bench_its_proxy(caplog):
    stores = [f"https://s{i}.test" for i in range(3)]
    fetcher = _StallingFetcher(
        {url: page for s in stores for url, page in catalog(1, s).items()}, stalled=LINE_0
    )
    caplog.set_level("WARNING", logger="shopify_spy")
    run = spy.scrape(
        stores,
        fetcher_factory=lambda: fetcher,
        proxies=[LINE_0, LINE_1, LINE_1.replace("p1", "p2")],
        bail=0.5,
        max_concurrent_stores=1,
        **FAST,
    )
    list(run)
    assert [s.status for s in run.result.stores] == ["timed_out", "ok", "ok"]
    assert "Benched" not in caplog.text


def test_a_bail_with_no_stalled_request_counts_for_no_line(caplog):
    stores = [f"https://s{i}.test" for i in range(3)]

    async def busy(request):
        await asyncio.sleep(0.2)  # each in flight for less than half the bail
        return 503, ""

    fetcher = FakeFetcher({bulk_url(1, s): busy for s in stores})
    caplog.set_level("WARNING", logger="shopify_spy")
    run = spy.scrape(
        stores,
        fetcher_factory=lambda: fetcher,
        proxies=[LINE_0],
        bail=0.5,
        retries=10,
        max_concurrent_stores=1,
        **FAST,
    )
    list(run)
    assert [s.finish_reason for s in run.result.stores] == ["bail"] * 3
    assert "Benched" not in caplog.text
    assert {s.proxy_line for s in run.result.stores} == {1}


async def test_a_bail_during_a_shutdown_counts_for_no_line(caplog):
    stores = [f"https://s{i}.test" for i in range(2)]
    fetcher = _StallingFetcher({}, stalled=LINE_0)
    caplog.set_level("WARNING", logger="shopify_spy")
    run = spy.scrape_async(
        stores, fetcher_factory=lambda: fetcher, proxies=[LINE_0], bail=0.5, **FAST
    )
    loop = asyncio.get_running_loop()
    loop.call_later(0.2, run.request_shutdown)
    async with asyncio.timeout(5):
        assert [item async for item in run] == []
    assert [s.finish_reason for s in run.result.stores] == ["bail", "bail"]
    assert "Benched" not in caplog.text


def test_default_transport_skips_dns_with_a_proxy_list(clean_proxy_env):
    calls = []

    async def stub(url):
        calls.append(url)
        return []

    fetcher = FakeFetcher(ok_routes())
    clean_proxy_env.setattr(_address, "resolve", stub)
    clean_proxy_env.setattr(_runner, "CurlCffiFetcher", lambda *a, **kw: fetcher)
    run = spy.scrape(STORE, proxies=[LINE_0], **FAST)
    list(run)
    assert calls == []
    assert {r.proxy for r in fetcher.requests} == {LINE_0}
    assert run.result.stores[0].via_proxy


def _list_run(proxies, caplog):
    caplog.set_level("DEBUG", logger="shopify_spy")
    run = spy.scrape(
        STORE, platform="shopify", proxies=proxies, retries=0, bail=None, throttle=False
    )
    with pytest.raises(spy.ScrapeFailed) as info:
        list(run)
    [store] = run.result.stores
    assert (store.status, store.via_proxy) == ("no_response", True)
    assert "secret" not in repr(run.result)
    assert "secret" not in str(info.value)
    assert "secret" not in caplog.text
    assert "Using 2 proxies, one per store" in caplog.text
    return store


def test_every_proxy_refusing_credentials_gives_the_407_hint(
    clean_proxy_env, recording_proxy, caplog
):
    first, second = recording_proxy(reject_connect=True), recording_proxy(reject_connect=True)
    proxies = [f"http://u:secret@127.0.0.1:{p.port}" for p in (first, second)]
    store = _list_run(proxies, caplog)
    assert store.hint == "the proxy refused its credentials (407); check the proxy URL"
    assert first.records and second.records
    assert store.proxy_changes == 1


def test_a_407_then_an_unreachable_proxy_gives_the_reachability_hint(
    clean_proxy_env, recording_proxy, caplog
):
    first = recording_proxy(reject_connect=True)
    proxies = [f"http://u:secret@127.0.0.1:{first.port}", DEAD_PROXY]
    store = _list_run(proxies, caplog)
    assert store.hint == "requests went through a proxy; check that it is reachable"
    assert first.records
    assert (store.proxy, store.proxy_line) == (DEAD_PROXY, 2)


# --- Impersonation ---


class _CurlLike(FakeFetcher):
    """FakeFetcher with CurlCffiFetcher's capabilities, so the runner retries as it would."""

    capabilities = CurlCffiFetcher.capabilities


def test_impersonate_with_user_agent_raises():
    with pytest.raises(ValueError, match="browser profile; drop user_agent"):
        spy.scrape("a.com", impersonate="chrome", user_agent="foo/1.0")


def test_impersonate_with_user_agent_raises_with_custom_fetcher():
    with pytest.raises(ValueError, match="drop user_agent"):
        spy.scrape("a.com", impersonate="chrome", user_agent="foo/1.0", fetcher_factory=fake({}))


@pytest.mark.parametrize("value", [True, False, 0, ""])
def test_impersonate_rejects_values_that_are_not_a_profile(value):
    with pytest.raises(ValueError, match="impersonate"):
        spy.scrape("a.com", impersonate=value)


def test_unknown_impersonate_target_raises_at_call_time():
    with pytest.raises(ValueError, match="'nosuchbrowser'.*chrome, firefox or safari"):
        spy.scrape("a.com", impersonate="nosuchbrowser")


def test_unreadable_ca_file_raises_at_call_time(monkeypatch, ca_env, tmp_path):
    ca_env.setenv("SSL_CERT_FILE", str(tmp_path / "nonexistent.pem"))
    with pytest.raises(ValueError, match="^SSL_CERT_FILE in the environment"):
        spy.scrape("a.com")
    _record_transports(monkeypatch)
    assert len(list(spy.scrape(STORE, verify_tls=False, **FAST))) == 2


def test_custom_fetcher_ignores_impersonate():
    # Not validated: an unknown profile raises only for the default transport. The
    # rotation still resolves it through curl_cffi, so blocking that import here only
    # passed when an earlier test had already loaded it
    items, _, _ = scrape(ok_routes(), impersonate="nosuchbrowser")
    assert len(items) == 2


def _record_transports(monkeypatch, routes=None):
    """Replace the default transport with a fake; return the constructor calls.

    Without a profile the fake has a plain fetcher's capabilities, as the real one does.
    """
    made = []

    def curl_fetcher(impersonate, *, verify, proxy):
        made.append(("curl_cffi", impersonate, verify, proxy))
        fake = FakeFetcher if impersonate is None else _CurlLike
        return fake(routes or ok_routes())

    monkeypatch.setattr(_runner, "CurlCffiFetcher", curl_fetcher)
    return made


def test_default_run_impersonates_chrome(monkeypatch, clean_proxy_env, caplog):
    made = _record_transports(monkeypatch)
    caplog.set_level("INFO", logger="shopify_spy")
    proxy = "http://u:secret@127.0.0.1:8000"  # kingfisher:ignore
    run = spy.scrape(STORE, verify_tls=False, proxy=proxy, **FAST)
    assert len(list(run)) == 2
    assert made == [("curl_cffi", "chrome", False, proxy)]
    assert "Impersonating chrome, then safari, firefox after a refusal (curl_cffi " in caplog.text
    assert "secret" not in caplog.text


def test_impersonate_picks_the_first_profile(monkeypatch, clean_proxy_env, caplog):
    made = _record_transports(monkeypatch)
    caplog.set_level("INFO", logger="shopify_spy")
    assert len(list(spy.scrape(STORE, impersonate="chrome146", **FAST))) == 2
    assert made == [("curl_cffi", "chrome146", True, None)]
    assert "Impersonating chrome146, then chrome, safari, firefox after" in caplog.text


def test_no_rotate_logs_only_the_first_profile(monkeypatch, clean_proxy_env, caplog):
    _record_transports(monkeypatch)
    caplog.set_level("INFO", logger="shopify_spy")
    assert len(list(spy.scrape(STORE, rotate=False, **FAST))) == 2
    assert "Impersonating chrome (curl_cffi " in caplog.text
    assert "after a refusal" not in caplog.text


@pytest.mark.parametrize("blank", ["", "  "])
def test_blank_user_agent_counts_as_unset(monkeypatch, clean_proxy_env, blank):
    made = _record_transports(monkeypatch)
    assert len(list(spy.scrape(STORE, user_agent=blank, **FAST))) == 2
    assert made == [("curl_cffi", "chrome", True, None)]


def test_user_agent_runs_without_impersonation(monkeypatch, clean_proxy_env, caplog):
    made = _record_transports(monkeypatch)
    caplog.set_level(logging.INFO, logger="shopify_spy")
    assert len(list(spy.scrape(STORE, user_agent="MyBot/1.0", **FAST))) == 2
    assert made == [("curl_cffi", None, True, None)]
    assert "Sending plain requests as MyBot/1.0 (curl_cffi " in caplog.text
    assert "Impersonating" not in caplog.text


def test_user_agent_is_sent_unchanged_without_rotation():
    fetcher = FakeFetcher({f"{STORE}/robots.txt": (404, "")}, default_status=403)
    store = _status(fetcher, retries=2, user_agent="MyBot/1.0")
    assert store.status == "forbidden"
    assert {(r.identity.user_agent, r.identity.impersonate) for r in fetcher.requests} == {
        ("MyBot/1.0", None)
    }


@pytest.mark.parametrize("status", [403, 429])
def test_impersonated_refusal_retried_with_the_next_profile(status):
    fetcher = _CurlLike(
        {f"{STORE}/robots.txt": (404, ""), **catalog(Seq([(status, ""), products(2)]))}
    )
    items, _, _ = scrape(fetcher)
    assert len(items) == 2
    profiles = [r.identity.impersonate for r in fetcher.requests if r.url == bulk_url(1)]
    assert profiles == ["chrome", "safari"]


def test_impersonated_forbidden_store_switches_profile_once():
    fetcher = _CurlLike({f"{STORE}/robots.txt": (404, "")}, default_status=403)
    store = _status(fetcher, retries=3)
    assert store.status == "forbidden"
    assert store.identity_changes == 1
    profiles = [r.identity.impersonate for r in fetcher.requests if r.url == bulk_url(1)]
    assert profiles == ["chrome", "safari", "safari", "safari"]


def test_identity_changes_reported():
    fetcher = _CurlLike(
        {f"{STORE}/robots.txt": (404, ""), **catalog(Seq([(429, ""), products(2)]))}
    )
    _, result, _ = scrape(fetcher)
    assert result.stores[0].identity_changes == 1


def test_rotate_false_keeps_one_identity():
    fetcher = _CurlLike(
        {f"{STORE}/robots.txt": (404, ""), **catalog(Seq([(403, ""), products(2)]))}
    )
    _, result, _ = scrape(fetcher, rotate=False)
    assert result.stores[0].identity_changes == 0
    assert {r.identity.impersonate for r in fetcher.requests} == {"chrome"}


def test_each_store_starts_with_the_first_profile():
    other_store = "https://other.test"
    fetcher = _CurlLike(
        {
            **catalog(Seq([(403, ""), products(1)])),
            **catalog(Seq([(403, ""), products(1)]), other_store),
        }
    )
    run = spy.scrape([STORE, other_store], fetcher_factory=lambda: fetcher, **FAST)
    list(run)
    for store in (STORE, other_store):
        sent = [r.identity.impersonate for r in fetcher.requests if r.url == bulk_url(1, store)]
        assert sent == ["chrome", "safari"]


async def test_aclose_after_the_run_finished_drops_buffered_items():
    async with asyncio.timeout(5):
        run = spy.scrape_async(STORE, fetcher_factory=fake(ok_routes(n=3)), **FAST)
        items = aiter(run)
        await anext(items)
        assert run._runner is not None and run._runner._driver is not None
        await run._runner._driver  # the driver finishes, leaving two items queued
        await run.aclose()
        assert [item async for item in items] == []
    assert run.result.stores[0].finish_reason == "finished"


async def test_aclose_after_a_runner_bug_still_raises_it(monkeypatch):
    store = _runner.Runner._store

    async def buggy_store(self, *args):
        await store(self, *args)
        raise RuntimeError("runner bug")

    monkeypatch.setattr(_runner.Runner, "_store", buggy_store)
    async with asyncio.timeout(5):
        run = spy.scrape_async(STORE, fetcher_factory=fake(ok_routes(n=3)), **FAST)
        items = aiter(run)
        await anext(items)
        assert run._runner is not None and run._runner._driver is not None
        await run._runner._driver  # the failure is queued behind two items
        await run.aclose()
        with pytest.raises(RuntimeError, match="runner bug"):
            await anext(items)
        assert [item async for item in items] == []


async def test_rejected_second_consumer_leaves_the_run_going():
    async with asyncio.timeout(5):
        run = spy.scrape_async(STORE, fetcher_factory=fake(ok_routes(n=3)), **FAST)
        items = aiter(run)
        await anext(items)
        with pytest.raises(RuntimeError, match="once"):
            await run.first()
        with pytest.raises(RuntimeError, match="once"):
            await run.collect()
        assert len([item async for item in items]) == 2


def test_rejected_second_consumer_leaves_the_sync_run_going():
    run = spy.scrape(STORE, fetcher_factory=fake(ok_routes(n=3)), **FAST)
    items = iter(run)
    next(items)
    with pytest.raises(RuntimeError, match="once"):
        run.first()
    with pytest.raises(RuntimeError, match="once"):
        run.collect()
    assert len(list(items)) == 2
