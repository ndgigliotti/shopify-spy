"""Platform detection (platform="auto") flows through spy.scrape with a FakeFetcher.

Most tests run the same routes pinned to the platform detection should pick and
compare: a detected store must end as a pinned run on its platform would.
"""

import asyncio
import logging

import pytest

import shopify_spy as spy
from shopify_spy import _detect, _runner
from shopify_spy._bigcommerce import NO_TOKEN_NOTE
from shopify_spy._fetch import (
    DEFAULT_IMPERSONATE,
    IMPERSONATE_PROFILES,
    FakeFetcher,
    FetchConnectionError,
    Seq,
)
from shopify_spy._generic import SITEMAP_PATHS
from shopify_spy._magento import STORE_CONFIG_PATH
from shopify_spy._policy import RetryPolicy
from shopify_spy._results import NOT_DETECTED_HINT
from shopify_spy._session import StoreContext, StoreSession
from shopify_spy._wix import API_PATH as WIX_API_PATH
from shopify_spy._wix import TOKENS_PATH
from tests.flow_support import (
    FAST,
    STORE,
    WOO_API,
    bc_token,
    bigcommerce_api,
    bulk_url,
    catalog,
    magento_count_url,
    magento_url,
    product_page,
    products,
    redirect,
    requested,
    scrape,
    urlset,
    wix_tokens,
)
from tests.test_bigcommerce_flow import CATALYST, REJECTED, STENCIL, GraphQL
from tests.test_bigcommerce_flow import homepage as bc_homepage
from tests.test_bigcommerce_flow import page as bc_page
from tests.test_magento_flow import page as mg_page
from tests.test_prestashop_flow import CLOTHES, entry, listing
from tests.test_prestashop_flow import homepage as ps_homepage
from tests.test_prestashop_flow import store as ps_store
from tests.test_session import P0, P1, P2, S0, by_line, line_of, make_session, proxy_pool
from tests.test_squarespace_flow import store as sq_store
from tests.test_wix_flow import Catalog as WixCatalog
from tests.test_wix_flow import page as wix_catalog_page
from tests.test_woocommerce_flow import page as woo_page

HOME = f"{STORE}/"
ROBOTS = f"{STORE}/robots.txt"
SITEMAP = f"{STORE}/sitemap.xml"
STORE_API_PROBE = f"{STORE}{WOO_API}?per_page=1"
STORE_CONFIG = f"{STORE}{STORE_CONFIG_PATH}"
WOO_FIRST = f"{STORE}{WOO_API}?per_page=100&page=1&orderby=id&order=asc"
WOO_SECOND = f"{STORE}{WOO_API}?per_page=100&page=2&orderby=id&order=asc"
COLLECTIONS_PROBE = f"{STORE}/products.json?limit=1"
WIX_TOKENS = f"{STORE}{TOKENS_PATH}"


def html(body: str, head: str = "") -> tuple[int, str, dict[str, str]]:
    return 200, f"<html><head>{head}</head>{body}</html>", {"Content-Type": "text/html"}


WOO_HOME = html('<body class="home page woocommerce-page"></body>')
WOO_SCRIPT_HOME = html("<body></body>", "<script id='wc-cart-fragments-js' src='/x.js'></script>")
MAGENTO_HOMES = {
    "module path": html("<body></body>", '<link href="/static/Magento_Theme/css/a.css">'),
    "mage script": html("<body></body>", '<script src="/static/mage/cookies.js"></script>'),
    "data-mage-init": html("<body><div data-mage-init='{\"x\": {}}'></div></body>"),
    # A Hyvä theme (firebox.com's), with none of the markers above
    "hyva static path": html(
        "<body></body>",
        '<link href="https://shop.test/static/version1795139682/frontend/Radbag/hyva/en_GB/'
        'css/styles.css">',
    ),
    "unsigned static path": html(
        "<body></body>", '<script src="/static/frontend/Vendor/theme/en_US/requirejs/require.js">'
    ),
}
SQUARESPACE_HOME = html("<body></body>", '<link href="https://static1.squarespace.com/a.css">')
SHOPIFY_THEME = "<script>Shopify.theme = {};</script>"
SHOPIFY_CDN = '<img src="https://cdn.shopify.com/s/files/1/logo.png">'
TOKEN = bc_token(sid=1)
FRESH = bc_token(sid=2)


def auto(routes, **options):
    return scrape(routes, platform="auto", **options)


def both(make_routes, platform, **options):
    """Run fresh routes with auto and pinned to ``platform``; return both runs."""
    return auto(make_routes(), **options), scrape(make_routes(), platform=platform, **options)


def store_of(run):
    [store] = run[1].stores
    return store


def hang(seconds=30):
    async def route(request):
        await asyncio.sleep(seconds)
        return (200, "")

    return route


def woo_store(home=WOO_HOME, **extra):
    """A WooCommerce store with two products; ``home=None`` leaves the homepage a 404."""
    routes = {WOO_FIRST: woo_page(2), WOO_SECOND: [], **extra}
    if home is not None:
        routes.setdefault(HOME, home)
    return routes


def assert_parity(detected, pinned, platform, *, identity=True):
    a, p = store_of(detected), store_of(pinned)
    assert a.platform == platform
    assert a.detection == "detected"
    assert p.detection is None
    assert a.status == p.status
    assert a.items == p.items
    if identity:
        assert a.identity_changes == p.identity_changes
    assert detected[0] == pinned[0]


# --- Shopify by /products.json ---


def test_shopify_products_json_is_reused_as_page_1():
    def routes():
        return catalog(3)

    detected, pinned = both(routes, "shopify")
    assert_parity(detected, pinned, "shopify")
    fetcher = detected[2]
    assert fetcher.count(bulk_url(1)) == 1
    assert fetcher.count(HOME) == 0
    assert bulk_url(1) in [r.url for r in fetcher.requests]
    assert store_of(detected).status == "ok"


def test_shopify_max_items_emits_one_from_the_reused_page():
    items, result, fetcher = auto({bulk_url(1): products(3)}, max_items_per_store=1)
    assert len(items) == 1
    assert result.stores[0].finish_reason == "item_limit"
    assert fetcher.count(bulk_url(1)) == 1


def test_collections_only_probes_limit_1():
    collections = f"{STORE}/collections.json?limit=250&page=1"

    def routes():
        return {
            COLLECTIONS_PROBE: products(1),
            collections: {"collections": [{"id": 1, "handle": "a", "title": "A"}]},
            f"{STORE}/collections.json?limit=250&page=2": {"collections": []},
        }

    options = {"products": False, "collections": True}
    detected, pinned = both(routes, "shopify", **options)
    assert_parity(detected, pinned, "shopify")
    assert detected[0] and detected[0][0]["collection"]["handle"] == "a"
    fetcher = detected[2]
    assert fetcher.count(COLLECTIONS_PROBE) == 1
    assert fetcher.count(bulk_url(1)) == 0


def test_products_json_429_on_one_profile_switches_and_reads_shopify():
    first: list[str] = []

    def products_route(request):
        first.append(first[0] if first else request.identity.name)
        if request.identity.name == first[0]:
            return (429, "")
        return products(2)

    items, result, _ = auto(catalog(products_route))
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("ok", "shopify", "detected")
    assert s.identity_changes == 1
    assert len(items) == 2


# --- Homepage markers ---


@pytest.mark.parametrize("home", [WOO_HOME, WOO_SCRIPT_HOME], ids=["body class", "script"])
def test_woocommerce_markers(home):
    detected, pinned = both(lambda: woo_store(home), "woocommerce")
    assert_parity(detected, pinned, "woocommerce")
    assert detected[2].count(STORE_API_PROBE) == 0


@pytest.mark.parametrize("marker", list(MAGENTO_HOMES))
def test_magento_markers(marker):
    def routes():
        return {HOME: MAGENTO_HOMES[marker], magento_url(1): mg_page(2)}

    detected, pinned = both(routes, "magento")
    assert_parity(detected, pinned, "magento")
    assert store_of(detected).status == "ok"


# Asset paths of the other platforms, as their homepages in the ground-truth study had them
OTHER_ASSET_PATHS = {
    "shopify": '<link href="//shop.test/cdn/shop/t/12/assets/base.css?v=1">' + SHOPIFY_THEME,
    "woocommerce": '<link href="/wp-content/plugins/woocommerce/assets/css/woocommerce.css">',
    "bigcommerce": '<script src="https://cdn11.bigcommerce.com/s-abc123/stencil/0a1b/e/'
    'dist/theme-bundle.main.js"></script><meta name="platform" content="bigcommerce.stencil">',
    "squarespace": '<script src="https://static1.squarespace.com/static/vta/5c5a/scripts/site-bundle.js">',
}


@pytest.mark.parametrize("platform", list(OTHER_ASSET_PATHS))
def test_magento_static_path_marker_stays_off_other_platforms(platform):
    assert _detect.markers(OTHER_ASSET_PATHS[platform]) == [platform]


def test_magento_static_path_marker_needs_a_locale():
    assert _detect.markers('<script src="/static/frontend/dist/js/main.js">') == []


@pytest.mark.parametrize(
    "path",
    [
        "/static/version1795676138/frontend/Katieloxton/hyva_kl_b2c/default/css/styles.min.css",
        "/static/version1792591254/frontend/Ndg/hyva/fr_FR",
        "/static/frontend/Vendor/theme/zh_Hans_CN/js/app.js",
    ],
)
def test_magento_static_path_marker_takes_default_or_a_locale(path):
    assert _detect.markers(f'<link href="{path}">') == ["magento"]


def test_bigcommerce_reuses_the_detection_homepage():
    def routes():
        return {HOME: bc_homepage(TOKEN), ("POST", bigcommerce_api()): GraphQL({None: bc_page(2)})}

    detected, pinned = both(routes, "bigcommerce")
    assert_parity(detected, pinned, "bigcommerce")
    assert detected[2].count(HOME) == 1
    assert store_of(detected).status == "ok"


def test_pinned_catalyst_store_hint_points_to_generic():
    # www.upliftdesk.com: the platform is right, and the way on is the generic one
    catalyst = html("<body></body>", '<meta name="platform" content="bigcommerce.catalyst"/>')
    _, result, _ = scrape({HOME: catalyst}, platform="bigcommerce")
    [s] = result.stores
    assert (s.platform, s.detection, s.status) == ("bigcommerce", None, "error")
    assert s.suggested_platform == "generic"
    assert s.hint == (
        "BigCommerce's catalog API can't be read on this store; use the generic platform, "
        "which reads product pages"
    )


def test_products_json_redirected_to_the_homepage_is_reused():
    # drawnandquarterly.com's /products.json answers 302 to / (#179)
    def routes():
        return {
            bulk_url(1): (302, "", {"Location": "/"}),
            HOME: bc_homepage(TOKEN),
            ("POST", bigcommerce_api()): GraphQL({None: bc_page(2)}),
        }

    detected, pinned = both(routes, "bigcommerce")
    assert_parity(detected, pinned, "bigcommerce")
    assert detected[2].count(HOME) == 1
    assert store_of(detected).responses_by_status == store_of(pinned).responses_by_status


def test_homepage_redirect_to_the_products_json_landing_page_is_reused():
    # jococups.com sends both /products.json and / to /usa/
    usa = f"{STORE}/usa/"
    routes = woo_store(
        (301, "", {"Location": "/usa/"}),
        **{bulk_url(1): (302, "", {"Location": "/usa/"}), usa: WOO_HOME},
    )
    _, result, fetcher = auto(routes)
    [s] = result.stores
    assert (s.platform, s.status, s.items) == ("woocommerce", "ok", 2)
    assert (fetcher.count(HOME), fetcher.count(usa)) == (1, 1)


def test_challenge_page_products_json_landed_on_isnt_reused():
    challenge = (200, "<title>Just a moment...</title>", {"cf-mitigated": "challenge"})
    routes = woo_store(
        **{bulk_url(1): (302, "", {"Location": "/"}), HOME: Seq([challenge, WOO_HOME])}
    )
    _, result, fetcher = auto(routes)
    assert result.stores[0].platform == "woocommerce"
    assert fetcher.count(HOME) == 2


@pytest.mark.parametrize(
    "meta",
    [
        '<meta name="platform" content="bigcommerce.catalyst"/>',
        "<meta name='platform' content='bigcommerce.stencil' />",
        "<META NAME=platform  CONTENT=BigCommerce.Stencil>",
        '<meta data-x="1" name = "platform" id="p" content = "bigcommerce.catalyst">',
    ],
    ids=["catalyst", "stencil", "unquoted", "spaced"],
)
def test_bigcommerce_platform_meta_marker(meta):
    assert _detect.markers(html("<body></body>", meta)[1]) == ["bigcommerce"]


@pytest.mark.parametrize(
    "meta",
    [
        '<meta name="platform" content="bigcommerce.catalystic">',
        '<meta name="generator" content="bigcommerce.stencil">',
        '<meta property="platform" content="bigcommerce.stencil">',
    ],
)
def test_bigcommerce_platform_meta_marker_needs_the_meta(meta):
    assert _detect.markers(meta) == []


def test_catalyst_storefront_without_a_token_is_an_error_only_when_pinned():
    # upliftdesk.com's head, as the ground-truth study saw it: no token, no endpoint
    head = (
        '<meta name="platform" content="bigcommerce.catalyst"/>'
        '<meta name="build_sha" content="9601418"/><meta name="store_hash" content="l85bzww3lo"/>'
    )

    def routes():
        return {HOME: html("<body></body>", head)}

    detected, pinned = both(routes, "bigcommerce")
    p = store_of(pinned)
    assert (p.status, p.platform) == ("error", "bigcommerce")
    assert "a Catalyst storefront" in p.errors[-1]
    assert "generic platform" in p.errors[-1]
    assert requested(pinned[2]) == [HOME]
    a = store_of(detected)
    assert (a.platform, a.detection, a.suggested_platform) == ("generic", "detected", None)
    assert a.detection_note == NO_TOKEN_NOTE
    assert sitemap_requests(detected[2]) == [f"{STORE}{path}" for path in SITEMAP_PATHS]


def test_bigcommerce_401_still_refetches_the_homepage():
    def routes():
        graphql = GraphQL({None: bc_page(2, 0, "c1"), "c1": Seq([REJECTED, bc_page(2, 2)])})
        home = Seq([bc_homepage(TOKEN), bc_homepage(FRESH)])
        return {HOME: home, ("POST", bigcommerce_api()): graphql}

    detected, pinned = both(routes, "bigcommerce")
    assert_parity(detected, pinned, "bigcommerce")
    assert detected[2].count(HOME) == 2
    assert len(detected[0]) == 4


# --- BigCommerce failures that aren't a missing token ---


@pytest.fixture
def auto_runs(monkeypatch):
    """The generic and BigCommerce adapter runs that followed a detection, in order."""
    runs: list[str] = []

    def recording(name, adapter):
        async def run(ctx, emit):
            if ctx.detection is not None:
                runs.append(name)
            return await adapter(ctx, emit)

        return run

    for name in ("generic", "bigcommerce"):
        monkeypatch.setitem(_runner.ADAPTERS, name, recording(name, _runner.ADAPTERS[name]))
    return runs


def sitemap_requests(fetcher):
    return [url for url in requested(fetcher) if url in {f"{STORE}{p}" for p in SITEMAP_PATHS}]


# The body has the Stencil meta and no token, so only the refusal keeps it from being
# a tokenless BigCommerce homepage
@pytest.mark.parametrize(
    ("status", "headers"),
    [(403, {}), (403, {"cf-mitigated": "challenge"}), (200, {"cf-mitigated": "challenge"})],
    ids=["403", "403 challenge", "200 challenge"],
)
def test_refused_bigcommerce_homepage_isnt_read_as_generic(auto_runs, status, headers):
    _, result, fetcher = auto({HOME: (status, bc_homepage()[1], headers)})
    assert not sitemap_requests(fetcher)
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("forbidden", "auto", "failed")
    assert auto_runs == []


def test_bigcommerce_homepage_with_only_expired_tokens_isnt_read_as_generic(auto_runs):
    def routes():
        return {HOME: bc_homepage(bc_token(sid=3, eat=1_000), bc_token(sid=4, eat=2_000))}

    detected, pinned = both(routes, "bigcommerce")
    assert_parity(detected, pinned, "bigcommerce")
    s = store_of(detected)
    assert s.status == "error"
    assert "only expired ones" in s.errors[-1]
    assert not sitemap_requests(detected[2])
    assert auto_runs == ["bigcommerce"]


@pytest.mark.parametrize(
    ("refreshed", "reason"),
    [
        (bc_homepage(FRESH), "token rejected (401)"),
        (bc_homepage(), "gave no token (no token)"),
    ],
    ids=["rejected twice", "refresh finds no token"],
)
def test_rejected_bigcommerce_token_isnt_read_as_generic(auto_runs, refreshed, reason):
    def routes():
        home = Seq([bc_homepage(TOKEN), refreshed])
        return {HOME: home, ("POST", bigcommerce_api()): GraphQL({None: REJECTED})}

    detected, pinned = both(routes, "bigcommerce")
    assert_parity(detected, pinned, "bigcommerce")
    s = store_of(detected)
    assert s.status == "error"
    assert reason in s.errors[-1]
    assert detected[2].count(HOME) == 2
    assert not sitemap_requests(detected[2])
    assert auto_runs == ["bigcommerce"]


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        ((404, ""), "not_found"),
        ((503, ""), "unavailable"),
        ({"errors": [{"message": "Field 'nope' doesn't exist"}]}, "error"),
    ],
    ids=["404", "503", "errors only"],
)
def test_bigcommerce_graphql_failure_isnt_read_as_generic(auto_runs, answer, status):
    def routes():
        return {HOME: bc_homepage(TOKEN), ("POST", bigcommerce_api()): GraphQL({None: answer})}

    detected, pinned = both(routes, "bigcommerce")
    assert_parity(detected, pinned, "bigcommerce")
    assert store_of(detected).status == status
    assert not sitemap_requests(detected[2])
    assert auto_runs == ["bigcommerce"]


def test_pinned_bigcommerce_store_without_a_token_requests_no_sitemap():
    # The sitemap leads to a readable product, which only the generic platform may read
    routes = {HOME: bc_homepage(), SITEMAP: urlset(f"{STORE}/p0/"), f"{STORE}/p0/": generic_page(0)}
    items, result, fetcher = scrape(routes, platform="bigcommerce")
    [s] = result.stores
    assert (items, s.status, s.platform, s.detection) == ([], "error", "bigcommerce", None)
    assert "no Storefront API token on the homepage" in s.errors[-1]
    assert requested(fetcher) == [HOME]


def test_squarespace_markers():
    def routes():
        return {**sq_store(), HOME: SQUARESPACE_HOME}

    detected, pinned = both(routes, "squarespace")
    assert_parity(detected, pinned, "squarespace")
    assert store_of(detected).status == "ok"


WIX_ASSETS = '<script src="https://static.parastorage.com/services/wix-thunderbolt/a.js">'
WIX_HOMES = {
    "parastorage": html("<body></body>", WIX_ASSETS),
    "generator": html(
        "<body></body>", '<meta name="generator" content="Wix.com Website Builder"/>'
    ),
    "generator, content first": html(
        "<body></body>", "<meta content='Wix.com Website Builder' id=g name=generator>"
    ),
}
WIX_API = f"{STORE}{WIX_API_PATH}"


def wix_store(home=None, tokens=None):
    """A Wix store with two catalog products; ``home=None`` leaves the homepage a 404."""
    routes = {
        WIX_TOKENS: wix_tokens() if tokens is None else tokens,
        ("POST", WIX_API): WixCatalog({0: wix_catalog_page(2)}),
    }
    if home is not None:
        routes[HOME] = home
    return routes


@pytest.mark.parametrize("marker", list(WIX_HOMES))
def test_wix_markers(marker):
    detected, pinned = both(lambda: wix_store(WIX_HOMES[marker]), "wix")
    assert_parity(detected, pinned, "wix")
    a = store_of(detected)
    assert a.status == "ok"
    assert {i["source"] for i in detected[0]} == {"catalog_api"}
    # Markers settle it: the adapter's own token request is the only one
    assert detected[2].count(WIX_TOKENS) == 1
    assert detected[2].count(STORE_API_PROBE) == 0


@pytest.mark.parametrize(
    "page",
    [
        WOO_HOME[1],
        *(h[1] for h in MAGENTO_HOMES.values()),
        SQUARESPACE_HOME[1],
        SHOPIFY_THEME,
        bc_homepage(TOKEN)[1],
        # Any site can embed a Wix-hosted image, or name Wix elsewhere
        '<img src="https://static.wixstatic.com/media/a~mv2.jpg">',
        '<meta name="description" content="Wix.com Website Builder alternatives">',
        '<meta name="generator" content="WordPress 6.4">',
    ],
)
def test_wix_markers_stay_off_other_pages(page):
    assert "wix" not in _detect.markers(page)


def test_wix_marker_alongside_another_is_settled_by_the_wix_probe():
    home = html("<body></body>", WIX_ASSETS + SQUARESPACE_HOME[1])
    detected, pinned = both(lambda: wix_store(home), "wix")
    assert_parity(detected, pinned, "wix")
    assert detected[2].count(WIX_TOKENS) == 2


def test_markerless_homepage_gets_no_wix_probe():
    _, result, fetcher = auto({HOME: html("<body></body>"), WIX_TOKENS: wix_tokens()})
    [s] = result.stores
    assert (s.platform, s.detection) == ("generic", "not_detected")
    assert fetcher.count(STORE_API_PROBE) == fetcher.count(STORE_CONFIG) == 1
    assert fetcher.count(WIX_TOKENS) == 0


@pytest.mark.parametrize(
    "home",
    [
        (403, ""),
        (403, "<title>Just a moment...</title>", {"cf-mitigated": "challenge"}),
        FetchConnectionError("reset"),
    ],
    ids=["403", "challenge", "request failed"],
)
def test_refused_or_failed_homepage_is_probed_for_wix(home):
    detected, pinned = both(lambda: wix_store(home), "wix", retries=0)
    assert_parity(detected, pinned, "wix", identity=False)
    a = store_of(detected)
    assert a.status == "ok"
    assert {i["source"] for i in detected[0]} == {"catalog_api"}
    fetcher = detected[2]
    # Detection's probe, then the adapter's own token request
    assert fetcher.count(WIX_TOKENS) == 2
    order = requested(fetcher)
    assert order.index(STORE_API_PROBE) < order.index(STORE_CONFIG) < order.index(WIX_TOKENS)


@pytest.mark.parametrize(
    ("tokens", "outcome"),
    [
        ({"apps": {}}, "confirmed nothing"),
        ((200, "<html></html>"), "confirmed nothing"),
        ((503, ""), "answered 503"),
    ],
    ids=["no metaSiteId", "not JSON", "503"],
)
def test_unconfirmed_wix_probe_is_noted(tokens, outcome):
    routes = {HOME: (403, ""), STORE_API_PROBE: (403, ""), STORE_CONFIG: (403, "")}
    _, result, _ = auto({**routes, WIX_TOKENS: tokens}, retries=0)
    [s] = result.stores
    assert (s.status, s.detection) == ("forbidden", "failed")
    assert s.detection_note == (
        "the homepage was refused (403); the WooCommerce and Magento probes were refused "
        f"(403); the Wix probe {outcome}"
    )


def test_wix_probe_confirms_a_site_without_the_stores_app():
    # Detection names the platform; the adapter then says there is no store to read
    _, result, fetcher = auto(wix_store((403, ""), tokens=wix_tokens(stores=False)))
    [s] = result.stores
    assert (s.platform, s.detection, s.status) == ("wix", "detected", "error")
    assert "no Wix Stores app" in s.errors[0]
    assert posts_to(fetcher, WIX_API) == 0


def posts_to(fetcher, url):
    return sum(1 for r in fetcher.requests if r.method == "POST" and r.url == url)


@pytest.mark.parametrize(
    ("names", "joined"),
    [
        (["WooCommerce"], "WooCommerce"),
        (["WooCommerce", "Magento"], "WooCommerce and Magento"),
        (["WooCommerce", "Magento", "Wix"], "WooCommerce, Magento and Wix"),
    ],
)
def test_probe_names_join(names, joined):
    assert _detect._join(names) == joined


def test_weak_shopify_marker_loses_to_another_platform():
    home = html(
        "<body></body>", f'<link href="https://static1.squarespace.com/a.css">{SHOPIFY_CDN}'
    )
    detected, pinned = both(lambda: {**sq_store(), HOME: home}, "squarespace")
    assert_parity(detected, pinned, "squarespace")


BC_CDN = '<link rel="preconnect" href="https://cdn11.bigcommerce.com">'


def test_weak_bigcommerce_marker_reads_a_headless_bigcommerce_store():
    def routes():
        return {
            HOME: html("<body></body>", BC_CDN + bc_homepage(TOKEN, stencil=False)[1]),
            ("POST", bigcommerce_api()): GraphQL({None: bc_page(2)}),
        }

    detected, pinned = both(routes, "bigcommerce")
    assert_parity(detected, pinned, "bigcommerce")
    assert store_of(detected).status == "ok"
    assert detected[2].count(STORE_API_PROBE) == 0


@pytest.mark.parametrize(
    ("page", "found"),
    [
        (BC_CDN + SHOPIFY_CDN, ["bigcommerce"]),
        (SHOPIFY_CDN + BC_CDN, ["bigcommerce"]),
        (BC_CDN + SQUARESPACE_HOME[1], ["squarespace"]),
        (BC_CDN + MAGENTO_HOMES["module path"][1], ["magento"]),
        (BC_CDN + SHOPIFY_THEME, ["shopify"]),
    ],
    ids=["over weak shopify", "either order", "squarespace", "magento", "shopify theme"],
)
def test_weak_bigcommerce_marker_precedence(page, found):
    assert _detect.markers(page) == found


# --- PrestaShop by homepage markers ---

# 1.7/8 themes declare the global JS object; 1.6 themes declare the cart token
PRESTASHOP_HOMES = {
    "var prestashop": ps_homepage()[1],
    "var static_token": "<script>var static_token = 'tok';var prestashop_version = '1.6';</script>",
}


@pytest.mark.parametrize("marker", list(PRESTASHOP_HOMES))
def test_prestashop_markers(marker):
    assert _detect.markers(PRESTASHOP_HOMES[marker]) == ["prestashop"]


@pytest.mark.parametrize(
    "page",
    [
        "<script>var prestashopVersion = 8;</script>",
        "<p>Built with PrestaShop</p>",
        '<link href="/themes/classic/assets/css/theme.css">',
    ],
    ids=["longer name", "text", "themes path"],
)
def test_prestashop_markers_need_the_variable(page):
    assert _detect.markers(page) == []


@pytest.mark.parametrize(
    "page",
    [
        *OTHER_ASSET_PATHS.values(),
        *(home[1] for home in MAGENTO_HOMES.values()),
        WOO_HOME[1],
        SQUARESPACE_HOME[1],
        bc_homepage(TOKEN)[1],
        SHOPIFY_CDN,
        BC_CDN,
    ],
)
def test_prestashop_markers_stay_off_other_platforms(page):
    assert not any(m.search(page) for m in _detect.MARKERS["prestashop"])


@pytest.mark.parametrize("marker", list(PRESTASHOP_HOMES))
def test_a_prestashop_homepage_has_no_other_platform_marker(marker):
    page = PRESTASHOP_HOMES[marker] + '<link href="/modules/ps_shoppingcart/ps_shoppingcart.css">'
    for platform, patterns in _detect.MARKERS.items():
        if platform != "prestashop":
            assert not any(m.search(page) for m in patterns), platform
    assert not _detect.WEAK_SHOPIFY.search(page)
    assert not _detect.WEAK_BIGCOMMERCE.search(page)


def test_prestashop_is_last_in_order_but_wix():
    # Wix goes last: its token probe runs only behind a refused homepage
    assert _detect.ORDER[-2:] == ("prestashop", "wix")


@pytest.mark.parametrize("weak", [SHOPIFY_CDN, BC_CDN], ids=["shopify", "bigcommerce"])
def test_prestashop_marker_wins_over_a_weak_marker(weak):
    assert _detect.markers(weak + PRESTASHOP_HOMES["var prestashop"]) == ["prestashop"]


def test_prestashop_store_is_detected_from_homepage_markers():
    def routes():
        return ps_store({CLOTHES: [listing(entry(1), entry(2))]})

    detected, pinned = both(routes, "prestashop")
    assert_parity(detected, pinned, "prestashop")
    assert store_of(detected).status == "ok"
    assert len(detected[0]) == 2
    assert not [u for u in requested(detected[2]) if "/wp-json/" in u or "/graphql" in u]


def test_squarespace_and_prestashop_markers_follow_order_without_a_probe():
    home = html("<body></body>", SQUARESPACE_HOME[1] + PRESTASHOP_HOMES["var prestashop"])
    assert _detect.markers(home[1]) == ["squarespace", "prestashop"]
    detected, pinned = both(lambda: {**sq_store(), HOME: home}, "squarespace")
    assert_parity(detected, pinned, "squarespace")
    assert detected[2].count(STORE_API_PROBE) == detected[2].count(STORE_CONFIG) == 0


ACME = "https://acme.myshopify.com"


def headless_home(markers):
    return html(f'<body><a href="https://acme.myshopify.com/cart">cart</a>{markers}</body>')


@pytest.mark.parametrize("marker", [SHOPIFY_THEME, SHOPIFY_CDN], ids=["theme", "cdn"])
def test_headless_shopify_reuses_the_homepage_for_its_myshopify_domain(marker):
    def routes():
        return {bulk_url(1): (404, ""), HOME: headless_home(marker), **catalog(3, ACME)}

    detected, pinned = both(routes, "shopify")
    assert_parity(detected, pinned, "shopify")
    fetcher = detected[2]
    assert fetcher.count(HOME) == 1
    assert store_of(detected).products_from == "acme.myshopify.com"
    # Criterion 12: no platform-hint probe under detection
    assert not [u for u in requested(fetcher) if "/wp-json/" in u]


def test_headless_shopify_on_www_requests_the_www_homepage_once():
    www = "https://www.shop.test"

    def routes():
        return {
            bulk_url(1): redirect(bulk_url(1, www)),
            bulk_url(1, www): (404, ""),
            HOME: redirect(f"{www}/"),
            f"{www}/": headless_home(SHOPIFY_THEME),
            **catalog(3, ACME),
        }

    detected, pinned = both(routes, "shopify")
    assert_parity(detected, pinned, "shopify")
    assert detected[2].count(f"{www}/") == 1


def test_detected_shopify_404_gets_no_woocommerce_hint_probe():
    items, result, fetcher = auto({HOME: html(f"<body>{SHOPIFY_THEME}</body>")})
    [s] = result.stores
    assert (s.platform, s.detection, s.status) == ("shopify", "detected", "not_found")
    assert s.suggested_platform is None
    assert not [u for u in requested(fetcher) if "/wp-json/" in u]


# --- Endpoint probes ---


def test_no_markers_probes_the_store_api():
    def routes():
        return woo_store(html("<body></body>"), **{STORE_API_PROBE: woo_page(1)})

    detected, pinned = both(routes, "woocommerce")
    assert_parity(detected, pinned, "woocommerce")
    assert detected[2].count(STORE_API_PROBE) == 1
    assert detected[2].count(STORE_CONFIG) == 0


def test_no_markers_probes_magento_after_the_store_api():
    magento = {"data": {"storeConfig": {"store_name": "Default"}}}

    def routes():
        return {STORE_CONFIG: magento, magento_url(1): mg_page(2)}

    detected, pinned = both(routes, "magento")
    assert_parity(detected, pinned, "magento")
    order = requested(detected[2])
    assert order.index(STORE_API_PROBE) < order.index(STORE_CONFIG)


def test_wordpress_without_woocommerce_is_not_woocommerce():
    routes = {
        HOME: html('<body class="home blog"></body>'),
        f"{STORE}/wp-json/": {"namespaces": ["wp/v2", "oembed/1.0"], "routes": {}},
    }
    _, result, fetcher = auto(routes)
    [s] = result.stores
    assert (s.platform, s.detection) == ("generic", "not_detected")
    assert fetcher.count(f"{STORE}/wp-json/") == 0
    assert fetcher.count(STORE_API_PROBE) == 1


def test_conflicting_markers_resolved_by_a_probe():
    home = html(f'<body class="woocommerce">{SHOPIFY_THEME}</body>')
    detected, pinned = both(
        lambda: woo_store(home, **{STORE_API_PROBE: woo_page(1)}), "woocommerce"
    )
    assert_parity(detected, pinned, "woocommerce")
    # Only the conflicting platforms are probed
    assert detected[2].count(STORE_CONFIG) == 0


def test_unresolved_conflict_takes_the_first_in_order():
    home = html('<body class="woocommerce"><div data-mage-init="{}"></div></body>')
    detected, pinned = both(lambda: woo_store(home), "woocommerce")
    assert_parity(detected, pinned, "woocommerce")
    assert detected[2].count(STORE_API_PROBE) == 1
    assert detected[2].count(STORE_CONFIG) == 1


# --- A BigCommerce homepage without a token: read as generic ---


XML_SITEMAP = f"{STORE}/xmlsitemap.php"
TOKENLESS_HOMES = {
    "stencil": bc_homepage(),
    "catalyst": html("<body></body>", CATALYST),
    "weak marker": html("<body></body>", BC_CDN),
}


@pytest.fixture
def bail_restarts(monkeypatch):
    """The stores whose bail clock was restarted, once per restart."""
    restarts: list[str] = []
    real = StoreSession.restart_bail_clock

    def recording(self):
        restarts.append(self.store_url)
        real(self)

    monkeypatch.setattr(StoreSession, "restart_bail_clock", recording)
    return restarts


def tokenless_store(home=TOKENLESS_HOMES["stencil"], pages=2, **extra):
    """A BigCommerce store without a token, whose sitemap lists ``pages`` products."""
    urls = [f"{STORE}/p{i}/" for i in range(pages)]
    listed = {url: generic_page(i) for i, url in enumerate(urls)}
    return {HOME: home, XML_SITEMAP: urlset(*urls), **listed, **extra}


def hanging_sitemaps(home):
    return {HOME: home, **{f"{STORE}{path}": hang() for path in SITEMAP_PATHS}}


def raise_bail(run):
    """How the hint of a tokenless store that bailed without an item ends."""
    took = store_of(run).detection_seconds
    return f" after {took:.1f}s of detection, then scraping found no item within bail; raise bail"


def name_platform(run):
    """How the hint of a tokenless store that failed without an item ends."""
    took = store_of(run).detection_seconds
    return f" after {took:.1f}s of detection; name the store's platform if the detection is wrong"


def assert_read_as_generic(run, runs, *, lead="", tail=""):
    """The store was read as generic once, and its hint says why, between ``lead`` and
    ``tail``."""
    s = store_of(run)
    assert (s.platform, s.detection, s.suggested_platform) == ("generic", "detected", None)
    assert s.detection_note == NO_TOKEN_NOTE
    assert s.hint == f"{lead}{NO_TOKEN_NOTE}; read as a generic store{tail}"
    assert runs == ["generic"]
    assert posts_to(run[2], bigcommerce_api()) == 0


@pytest.mark.parametrize("home", list(TOKENLESS_HOMES))
def test_tokenless_bigcommerce_store_is_read_as_generic(auto_runs, home):
    detected, pinned = both(lambda: tokenless_store(TOKENLESS_HOMES[home]), "generic")
    assert_read_as_generic(detected, auto_runs)
    assert store_of(detected).status == store_of(pinned).status == "ok"
    assert len(detected[0]) == 2
    assert detected[0] == pinned[0]
    assert detected[2].count(HOME) == 1


def test_tokenless_bigcommerce_link_walk_reuses_the_homepage(auto_runs):
    goods = ["/products/a", "/products/b"]
    routes = {
        HOME: html("".join(f'<a href="{g}">x</a>' for g in goods), STENCIL),
        **{f"{STORE}{g}": product_page({"@type": "Product", "name": g}) for g in goods},
    }
    run = auto(routes)
    note = store_of(run).stop_note
    assert "only by following links from the homepage" in note
    assert_read_as_generic(run, auto_runs, tail=f"; {note}")
    assert len(run[0]) == 2
    assert run[2].count(HOME) == 1


def test_tokenless_bigcommerce_homepage_in_the_sitemap_is_read_as_a_listed_page(auto_runs):
    routes = tokenless_store(**{XML_SITEMAP: urlset(HOME, f"{STORE}/p0/", f"{STORE}/p1/")})
    run = auto(routes)
    assert_read_as_generic(run, auto_runs)
    assert len(run[0]) == 2
    assert run[2].count(HOME) == 2


def test_tokenless_bigcommerce_store_keeps_the_item_limit(auto_runs):
    run = auto(tokenless_store(), max_items_per_store=1)
    assert_read_as_generic(run, auto_runs)
    assert len(run[0]) == 1
    assert store_of(run).finish_reason == "item_limit"


def test_tokenless_bigcommerce_store_obeys_robots_txt(auto_runs):
    run = auto(tokenless_store(**{ROBOTS: (200, "User-agent: *\nDisallow: /p1/")}))
    assert_read_as_generic(run, auto_runs)
    assert len(run[0]) == 1
    assert run[2].count(f"{STORE}/p1/") == 0


def test_tokenless_bigcommerce_store_gets_one_bail_after_detection(auto_runs, bail_restarts):
    run = auto(hanging_sitemaps(slow(bc_homepage(), 0.2)), bail=0.8)
    assert_read_as_generic(run, auto_runs, tail=raise_bail(run))
    s = store_of(run)
    assert (s.status, s.finish_reason) == ("timed_out", "bail")
    assert s.duration >= 0.8 + 0.2
    assert bail_restarts == [STORE]


def test_tokenless_bigcommerce_store_with_nothing_to_read_is_an_error(auto_runs):
    detected, pinned = both(lambda: {HOME: bc_homepage()}, "generic")
    assert_read_as_generic(detected, auto_runs, tail=name_platform(detected))
    assert store_of(detected).status == store_of(pinned).status == "error"
    assert detected[2].count(HOME) == 1


def test_tokenless_bigcommerce_store_with_disallowed_sitemaps_is_robots_blocked(auto_runs):
    robots = "User-agent: *\n" + "".join(f"Disallow: {path}\n" for path in SITEMAP_PATHS)
    detected, pinned = both(lambda: tokenless_store(**{ROBOTS: (200, robots)}), "generic")
    assert_read_as_generic(detected, auto_runs, tail=name_platform(detected))
    assert store_of(detected).status == store_of(pinned).status == "robots_blocked"
    assert sitemap_requests(detected[2]) == []


@pytest.mark.parametrize("refusal", [503, 403])
def test_recovered_homepage_refusal_isnt_blamed_on_a_tokenless_bigcommerce_store(
    auto_runs, refusal
):
    # The pinned run bails before it needs the homepage, so the refusal detection got
    # past must not decide the status either
    def routes():
        return hanging_sitemaps(Seq([(refusal, ""), bc_homepage()]))

    detected, pinned = both(routes, "generic", bail=0.8, retries=1)
    assert_read_as_generic(detected, auto_runs, tail=raise_bail(detected))
    assert store_of(detected).status == store_of(pinned).status == "timed_out"
    assert detected[2].count(HOME) == 2
    assert store_of(detected).identity_changes == (1 if refusal == 403 else 0)


def test_tokenless_bigcommerce_store_with_challenged_pages_is_an_error(auto_runs):
    def routes():
        return tokenless_store(pages=1, **{f"{STORE}/p0/": MANAGED_CHALLENGE})

    detected, pinned = both(routes, "generic")
    advice = store_of(pinned).hint
    assert advice.startswith("the store answered with ")
    assert_read_as_generic(detected, auto_runs, lead=f"{advice}; ")
    assert store_of(detected).status == store_of(pinned).status == "error"
    assert store_of(detected).challenge == "managed"


def test_partial_tokenless_bigcommerce_store_keeps_its_stop_note_in_the_hint(auto_runs):
    run = auto(tokenless_store(**{f"{STORE}/p1/": (503, "")}))
    s = store_of(run)
    assert (s.status, len(run[0])) == ("partial", 1)
    assert s.stop_note is not None
    assert_read_as_generic(run, auto_runs, tail=f"; {s.stop_note}")


def test_tokenless_bigcommerce_store_logs_what_was_detected(caplog):
    caplog.set_level(logging.INFO, logger="shopify_spy")
    items, _, _ = auto(tokenless_store(), collections=True)
    assert len(items) == 2
    assert "detected as BigCommerce" in caplog.text  # collections=True has no effect
    assert f"{STORE}: {NO_TOKEN_NOTE}" in caplog.text


# --- Nothing detected: generic ---


def generic_page(i):
    node = {"@context": "https://schema.org", "@type": "Product", "name": f"P{i}"}
    return product_page(node)


def test_unmarked_store_is_read_as_generic():
    def routes():
        return {SITEMAP: urlset(f"{STORE}/products/p1"), f"{STORE}/products/p1": generic_page(1)}

    detected, pinned = both(routes, "generic")
    a, p = store_of(detected), store_of(pinned)
    assert (a.platform, a.detection) == ("generic", "not_detected")
    assert (a.status, a.items) == (p.status, p.items) == ("ok", 1)


@pytest.mark.parametrize(
    ("sitemap", "status"),
    [((503, ""), "unavailable"), (hang(), "timed_out")],
    ids=["sitemap 503", "sitemap hang"],
)
def test_generic_status_comes_from_its_own_requests(sitemap, status):
    def routes():
        return {f"{STORE}{path}": sitemap for path in SITEMAP_PATHS}

    detected, pinned = both(routes, "generic", bail=0.5)
    a, p = store_of(detected), store_of(pinned)
    assert (a.platform, a.detection) == ("generic", "not_detected")
    assert a.status == p.status == status


def test_store_api_403_probe_doesnt_switch_the_profile():
    def routes():
        return {STORE_API_PROBE: (403, "")}

    detected, pinned = both(routes, "generic")
    a, p = store_of(detected), store_of(pinned)
    assert (a.platform, a.detection) == ("generic", "not_detected")
    assert a.identity_changes == p.identity_changes == 0
    assert a.status == p.status


# --- Detection failures keep their statuses ---


@pytest.mark.parametrize(
    ("routes", "status"),
    [
        ({ROBOTS: (200, "User-agent: *\nDisallow: /\n")}, "robots_blocked"),
        ({bulk_url(1): (403, ""), HOME: (403, "")}, "forbidden"),
        ({bulk_url(1): (429, ""), HOME: (429, "")}, "rate_limited"),
        ({bulk_url(1): (429, ""), HOME: (429, "", {"Retry-After": "1"})}, "rate_limited"),
        ({bulk_url(1): (430, ""), HOME: (430, "")}, "rate_limited"),
        ({bulk_url(1): (404, ""), HOME: (503, "")}, "unavailable"),
        (
            {bulk_url(1): FetchConnectionError("down"), HOME: FetchConnectionError("down")},
            "no_response",
        ),
        ({ROBOTS: (200, "User-agent: *\nDisallow: /*.json\n"), HOME: (503, "")}, "unavailable"),
    ],
    ids=[
        "robots",
        "403",
        "429",
        "429 retry-after",
        "430",
        "503",
        "no response",
        "json disallowed, 503",
    ],
)
def test_detection_failure_keeps_the_status(routes, status):
    _, result, fetcher = auto(routes, retries=0)
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == (status, "auto", "failed")
    assert requested(fetcher) in ([], [HOME], [bulk_url(1), HOME])


def test_products_json_hang_past_bail_times_out():
    # After a third of the bail time the homepage is requested alongside it
    _, result, fetcher = auto({bulk_url(1): hang(), HOME: hang()}, bail=0.3)
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("timed_out", "auto", "failed")
    assert s.detection_note == (
        "the homepage didn't answer within 0.1s (half the remaining bail time); "
        "cut short waiting on /products.json"
    )
    assert fetcher.count(HOME) == 1


def test_slow_products_json_404_leaves_the_homepage_time():
    # A store slow to say 404 (#180): past a third of the bail time the homepage is
    # requested alongside, and its one platform's markers don't wait for the probe
    routes = woo_store(**{bulk_url(1): slow((404, ""), 0.5)})
    _, result, fetcher = auto(routes, bail=0.6)
    [s] = result.stores
    assert (s.platform, s.detection, s.status, s.items) == ("woocommerce", "detected", "ok", 2)
    # A third of the bail time left once the probe is sent: the bail clock starts a
    # loop step before detection does, so a slow step (a GC pause, a busy CI runner)
    # comes out of the third and the homepage can start a little before 0.2s
    assert 0.6 / 3 - 0.01 <= s.detection_seconds < 0.3
    assert fetcher.count(HOME) == 1


def test_slow_products_json_still_settles_shopify():
    # The homepage alongside it has no markers, so the probe is waited for and reused
    routes = {**catalog(slow(products(2), 0.4)), HOME: html("<body></body>")}
    _, result, fetcher = auto(routes, bail=0.6)
    [s] = result.stores
    assert (s.platform, s.detection, s.status, s.items) == ("shopify", "detected", "ok", 2)
    assert fetcher.count(bulk_url(1)) == 1
    assert fetcher.count(HOME) == 1


def test_slow_products_json_shopify_answer_doesnt_wait_on_the_homepage():
    # The homepage alongside it hangs past the probe's answer, until its cap at 0.8s
    routes = {**catalog(slow(products(2), 0.5)), HOME: hang()}
    _, result, fetcher = auto(routes, bail=1.2)
    [s] = result.stores
    assert (s.platform, s.detection, s.status, s.items) == ("shopify", "detected", "ok", 2)
    assert 0.5 <= s.detection_seconds < 0.7
    assert fetcher.count(HOME) == 1


def test_slow_products_json_answer_comes_first_in_the_note():
    routes = {
        bulk_url(1): slow((503, ""), 0.4),
        HOME: html("<body></body>"),
        STORE_API_PROBE: (404, ""),
        STORE_CONFIG: (404, ""),
    }
    _, result, _ = auto(routes, bail=0.6, retries=0)
    [s] = result.stores
    assert s.detection_note.startswith(
        "/products.json answered 503; the homepage had no platform markers"
    )


def test_rate_limited_homepage_alongside_leaves_the_host_to_the_probe():
    # #192: the first profile is refused with a 429 past --bail, and /products.json
    # answers it past a third of the bail time, so the homepage alongside is refused
    # too. Had the homepage retried, its retry would take the host's turn when the
    # Retry-After pause ends, and the probe's a throttle gap later, past --bail
    first_probe = True

    async def store(request):
        nonlocal first_probe
        if request.url == bulk_url(1) and first_probe:
            first_probe = False
            await asyncio.sleep(0.5)
        if request.identity.impersonate == DEFAULT_IMPERSONATE:
            return 429, "", {"Retry-After": "1"}
        if request.url == HOME:
            return html("<body></body>")
        return products(2) if request.url == bulk_url(1) else products(0)

    fetcher = FakeFetcher({bulk_url(1): store, bulk_url(2): store, HOME: store})
    options = {"throttle_start_delay": 0, "throttle_min_delay": 0, "throttle_jitter": 0}
    _, result, _ = auto(fetcher, bail=1.2, throttle=True, _backoff=True, **options)
    [s] = result.stores
    assert (s.platform, s.detection, s.status, s.items) == ("shopify", "detected", "ok", 2)
    # The homepage waited for the probe's verdict instead of retrying
    assert fetcher.count(HOME) == 1
    assert s.identity_changes == 1


def test_homepage_alongside_queued_behind_a_rate_limit_leaves_the_host_to_the_probe():
    # #192 again: the throttle spaces /products.json past a third of the bail time after
    # robots.txt, so the homepage is requested alongside before the probe's 429 comes
    # back, and waits out the host's Retry-After pause with it. Had the homepage taken
    # the turn when the pause ends, the probe's retry would go a throttle gap later,
    # past --bail
    async def store(request):
        if request.identity.impersonate == DEFAULT_IMPERSONATE:
            return 429, "", {"Retry-After": "1"}
        if request.url == HOME:
            return html("<body></body>")
        return products(2) if request.url == bulk_url(1) else products(0)

    fetcher = FakeFetcher({bulk_url(1): store, bulk_url(2): store, HOME: store})
    options = {"throttle_start_delay": 0.5, "throttle_min_delay": 0, "throttle_jitter": 0}
    _, result, _ = auto(fetcher, bail=1.2, throttle=True, _backoff=True, **options)
    [s] = result.stores
    assert (s.platform, s.detection, s.status, s.items) == ("shopify", "detected", "ok", 2)
    sent = [r.url for r in fetcher.requests]
    assert sent[:3] == [ROBOTS, bulk_url(1), bulk_url(1)]


def test_homepage_alongside_cut_short_before_the_probe_answers_still_reads_shopify():
    # Both requests' stats are still empty when the homepage's cap ends it, so they
    # compare equal: removing the homepage's by equality took the probe's out of the
    # in-flight list, and the probe's own removal then raised (#192 under load)
    routes = {bulk_url(1): slow(products(2), 0.5), bulk_url(2): products(0), HOME: hang()}
    _, result, _ = auto(routes, bail=0.6)
    [s] = result.stores
    assert (s.platform, s.detection, s.status, s.items) == ("shopify", "detected", "ok", 2)


@pytest.mark.parametrize("status", [429, 430])
def test_rate_limited_homepage_alongside_is_requested_again_without_a_verdict(status):
    # The probe settles nothing, so the homepage refused alongside it gets its retry
    routes = woo_store(
        home=Seq([(status, "", {"Retry-After": "0"}), WOO_HOME]),
        **{bulk_url(1): slow((404, ""), 0.5)},
    )
    _, result, fetcher = auto(routes, bail=0.6)
    [s] = result.stores
    assert (s.platform, s.detection, s.status, s.items) == ("woocommerce", "detected", "ok", 2)
    assert fetcher.count(HOME) == 2


def test_rate_limited_homepage_alongside_retries_once_on_the_switched_profile():
    # The first request switches the profile as its retry would have, and the retry
    # sent once the probe settles nothing is that retry: one more send, not a new
    # request with its own retries on the profile just rate limited
    async def home(request):
        if request.identity.impersonate == DEFAULT_IMPERSONATE:
            return 429, "", {"Retry-After": "0"}
        return WOO_HOME

    routes = woo_store(home=home, **{bulk_url(1): slow((404, ""), 0.5)})
    _, result, fetcher = auto(routes, bail=0.6, retries=1)
    [s] = result.stores
    assert (s.platform, s.detection, s.status, s.items) == ("woocommerce", "detected", "ok", 2)
    profiles = [r.identity.impersonate for r in fetcher.requests if r.url == HOME]
    assert len(profiles) == 2
    assert profiles[0] == DEFAULT_IMPERSONATE != profiles[1]
    assert s.identity_changes == 1


@pytest.mark.parametrize(
    ("retry_after", "retries"), [("120", 2), ("0", 0)], ids=["retry-after too long", "no retries"]
)
def test_rate_limited_homepage_alongside_gets_no_retry_it_wouldnt_have_had(retry_after, retries):
    routes = woo_store(
        home=(429, "", {"Retry-After": retry_after}), **{bulk_url(1): slow((404, ""), 0.5)}
    )
    _, result, fetcher = auto(routes, bail=0.6, retries=retries)
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("rate_limited", "auto", "failed")
    assert fetcher.count(HOME) == 1


@pytest.mark.parametrize(
    "products_json",
    [FetchConnectionError("reset"), "robots"],
    ids=["request failed", "robots disallowed"],
)
def test_products_json_unavailable_then_markers(products_json):
    def routes():
        extra = (
            {ROBOTS: (200, "User-agent: *\nDisallow: /products.json\n")}
            if products_json == "robots"
            else {bulk_url(1): products_json}
        )
        return woo_store(**extra)

    detected, pinned = both(routes, "woocommerce")
    assert_parity(detected, pinned, "woocommerce")


@pytest.mark.parametrize("refusal", ["403", "robots"])
def test_products_json_refused_then_shopify_markers(refusal):
    def routes():
        home = html(f"<body>{SHOPIFY_THEME}</body>")
        if refusal == "robots":
            return {ROBOTS: (200, "User-agent: *\nDisallow: /products.json\n"), HOME: home}
        return {bulk_url(1): (403, ""), HOME: home}

    detected, pinned = both(routes, "shopify")
    assert_parity(detected, pinned, "shopify")
    if refusal == "403":
        # The adapter fetches page 1 itself, switching profile as a pinned run does
        assert detected[2].count(bulk_url(1)) == 1 + pinned[2].count(bulk_url(1))


def test_catch_all_products_json_doesnt_make_a_store_api_403_empty():
    def routes():
        return woo_store(**{bulk_url(1): html("<body>catch-all</body>"), WOO_FIRST: (403, "")})

    detected, pinned = both(routes, "woocommerce")
    assert_parity(detected, pinned, "woocommerce")
    assert store_of(detected).status == "forbidden"


# --- Parity when the adapter fails after detection ---


@pytest.mark.parametrize(
    ("store_api", "status"),
    [((503, ""), "unavailable"), (hang(), "timed_out")],
    ids=["503", "hang"],
)
def test_woocommerce_adapter_failure_matches_pinned(store_api, status):
    detected, pinned = both(lambda: woo_store(**{WOO_FIRST: store_api}), "woocommerce", bail=0.5)
    assert_parity(detected, pinned, "woocommerce")
    assert store_of(detected).status == status


def test_woocommerce_with_disallowed_products_json_and_a_503_store_api():
    def routes():
        robots = (200, "User-agent: *\nDisallow: /products.json\n")
        return woo_store(**{ROBOTS: robots, WOO_FIRST: (503, "")})

    detected, pinned = both(routes, "woocommerce")
    assert_parity(detected, pinned, "woocommerce")
    assert store_of(detected).status == "unavailable"


def test_magento_with_403_products_json_and_graphql_404_matches_pinned_status():
    def routes():
        return {bulk_url(1): (403, ""), HOME: MAGENTO_HOMES["module path"]}

    detected, pinned = both(routes, "magento")
    a, p = store_of(detected), store_of(pinned)
    assert (a.platform, a.detection) == ("magento", "detected")
    assert a.status == p.status == "not_found"
    assert a.identity_changes == 0


# --- Refused, failed or slow homepage ---


def test_homepage_403_after_answered_products_json_confirmed_by_store_api():
    def routes():
        return woo_store(**{HOME: (403, ""), STORE_API_PROBE: woo_page(1)})

    detected, pinned = both(routes, "woocommerce")
    assert_parity(detected, pinned, "woocommerce", identity=False)


def test_homepage_503_challenge_after_answered_products_json_is_probed():
    challenge = (503, "<html><head><title>Just a moment...</title></head></html>")

    def routes():
        return woo_store(**{HOME: challenge, STORE_API_PROBE: woo_page(1)})

    detected, pinned = both(routes, "woocommerce", retries=0)
    assert_parity(detected, pinned, "woocommerce")


def test_homepage_200_challenge_after_a_403_products_json_is_forbidden():
    challenge = (200, "<html></html>", {"cf-mitigated": "challenge"})
    _, result, _ = auto({bulk_url(1): (403, ""), HOME: challenge})
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("forbidden", "auto", "failed")


def test_challenged_products_json_and_homepage_are_forbidden_not_empty():
    challenge = (200, "<html></html>", {"cf-mitigated": "challenge"})
    _, result, fetcher = auto({bulk_url(1): challenge, HOME: challenge})
    [s] = result.stores
    assert (s.platform, s.detection) == ("auto", "failed")
    assert s.status == "forbidden"
    assert s.failed


def test_challenged_products_json_and_homepage_raise_scrape_failed():
    challenge = (200, "<html></html>", {"cf-mitigated": "challenge"})
    fetcher = FakeFetcher({bulk_url(1): challenge, HOME: challenge})
    run = spy.scrape(
        STORE,
        fetcher_factory=lambda: fetcher,
        **{**FAST, "platform": "auto", "on_failure": "raise"},
    )
    with pytest.raises(spy.ScrapeFailed):
        list(run)


def test_robots_disallowed_homepage_after_answered_products_json_is_probed():
    def routes():
        robots = (200, "User-agent: *\nDisallow: /$\n")
        return woo_store(**{ROBOTS: robots, STORE_API_PROBE: woo_page(1)})

    detected, pinned = both(routes, "woocommerce")
    assert_parity(detected, pinned, "woocommerce")


def test_homepage_403_on_every_profile_leaves_the_store_api_its_first_profile():
    def first_profile_only(spec):
        def route(request):
            return spec if request.identity.name == DEFAULT_IMPERSONATE else (403, "")

        return route

    def routes():
        api = {url: first_profile_only(spec) for url, spec in woo_store(home=None).items()}
        return {**api, HOME: (403, ""), STORE_API_PROBE: first_profile_only(woo_page(1))}

    detected, pinned = both(routes, "woocommerce")
    assert store_of(pinned).items == 2
    assert_parity(detected, pinned, "woocommerce", identity=False)


def test_homepage_403_unconfirmed_is_forbidden():
    _, result, fetcher = auto({HOME: (403, "")})
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("forbidden", "auto", "failed")
    assert fetcher.count(STORE_API_PROBE) == 1
    assert fetcher.count(STORE_CONFIG) == 1
    assert fetcher.count(SITEMAP) == 0


@pytest.mark.parametrize("status", [429, 430])
def test_rate_limited_homepage_ends_detection_without_probes(status):
    _, result, fetcher = auto({HOME: (status, "")}, retries=0)
    [s] = result.stores
    assert (s.status, s.detection) == ("rate_limited", "failed")
    assert fetcher.count(STORE_API_PROBE) == 0


def test_products_json_430_moves_on_to_the_homepage():
    routes = woo_store(**{bulk_url(1): (430, "")})
    _, result, fetcher = auto(routes, retries=1)
    [s] = result.stores
    assert (s.platform, s.detection, s.status, s.items) == ("woocommerce", "detected", "ok", 2)
    assert fetcher.count(bulk_url(1)) == 2  # retried first
    assert s.identity_changes == 0


def test_products_json_430_is_noted_as_a_refusal():
    routes = {bulk_url(1): (430, ""), HOME: html("<body></body>")}
    _, result, _ = auto(routes, retries=0)
    [s] = result.stores
    assert "/products.json was refused (430)" in s.detection_note


@pytest.mark.parametrize(
    "home", [hang(), FetchConnectionError("reset")], ids=["hang", "request failed"]
)
def test_slow_or_failed_homepage_with_a_store_api(home):
    def routes():
        return woo_store(**{HOME: home, STORE_API_PROBE: woo_page(1)})

    detected, pinned = both(routes, "woocommerce", bail=1)
    assert_parity(detected, pinned, "woocommerce")


@pytest.mark.parametrize(
    "home", [hang(), FetchConnectionError("reset")], ids=["hang", "request failed"]
)
def test_slow_or_failed_homepage_without_a_probe_is_generic(home):
    def routes():
        return {HOME: home}

    detected, pinned = both(routes, "generic", bail=1)
    a, p = store_of(detected), store_of(pinned)
    assert (a.platform, a.detection) == ("generic", "not_detected")
    assert a.status == p.status


def test_homepage_hang_after_a_refused_products_json_fails():
    _, result, fetcher = auto({bulk_url(1): (503, ""), HOME: hang()}, bail=1, retries=0)
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("unavailable", "auto", "failed")
    assert fetcher.count(STORE_API_PROBE) == 0


async def test_homepage_is_capped_at_half_the_bail():
    fetcher = FakeFetcher(woo_store(hang(), **{STORE_API_PROBE: woo_page(1)}))
    loop = asyncio.get_running_loop()
    started = loop.time()
    arrivals: dict[str, float] = {}
    real_fetch = fetcher.fetch

    async def fetch(request):
        arrivals.setdefault(request.url, loop.time() - started)
        return await real_fetch(request)

    fetcher.fetch = fetch
    run = spy.scrape_async(
        STORE, fetcher_factory=lambda: fetcher, bail=2, **{**FAST, "platform": "auto"}
    )
    items = [item async for item in run]
    assert len(items) == 2
    assert 0.9 < arrivals[STORE_API_PROBE] < 1.5


def test_homepage_retry_after_excused_from_bail_isnt_cut_by_the_half_bail_cap():
    def routes():
        return {
            HOME: Seq([(429, "", {"Retry-After": "1"}), bc_homepage(TOKEN)]),
            ("POST", bigcommerce_api()): GraphQL({None: bc_page(2)}),
        }

    detected, pinned = both(routes, "bigcommerce", bail=0.5, _backoff=True)
    assert store_of(pinned).items == 2
    assert_parity(detected, pinned, "bigcommerce")


def katieloxton(delay):
    """A Magento (Hyvä) store with no homepage markers whose robots.txt asks for a
    Crawl-delay: detection's four requests wait it out before the adapter's first."""
    return {
        ROBOTS: (200, f"User-agent: *\nCrawl-delay: {delay}\n"),
        HOME: html("<body></body>"),
        STORE_CONFIG: {"data": {"storeConfig": {"store_name": "Default"}}},
        magento_url(1): mg_page(2),
    }


@pytest.mark.parametrize("rule", ["Crawl-delay: 0.25", "Request-rate: 4/1"])
def test_crawl_delay_waits_during_detection_are_excused_from_bail(rule):
    def routes():
        store = katieloxton(0.25)
        store[ROBOTS] = (200, f"User-agent: *\n{rule}\n")
        return store

    # Pinned, the first item comes one delay in; detected, after four more
    detected, pinned = both(routes, "magento", bail=0.6)
    assert store_of(pinned).status == "ok"
    assert_parity(detected, pinned, "magento")
    assert requested(detected[2]) == [
        bulk_url(1),
        HOME,
        STORE_API_PROBE,
        STORE_CONFIG,
        magento_url(1),
        magento_count_url(),
    ]


def test_crawl_delay_excusal_ends_with_detection():
    # The adapter's own waits count: a second page past the bail isn't reached first
    routes = {**katieloxton(0.25), magento_url(1): hang()}
    _, result, _ = auto(routes, bail=0.6)
    [s] = result.stores
    assert (s.platform, s.detection, s.status) == ("magento", "detected", "timed_out")


# --- Detection's own bail-length limit, then the adapter's full bail ---
#
# Each shape lands the pinned run's first item just under the bail, or past it, and
# the detected run must end the same way whatever detection spent first


def slow(response, seconds):
    async def route(request):
        await asyncio.sleep(seconds)
        return response

    return route


PASSES_PINNED = pytest.mark.parametrize("passes", [True, False], ids=["under bail", "past bail"])


@PASSES_PINNED
def test_crawl_delay_store_scrapes_as_pinned_after_a_slow_detection(passes):
    # katieloxton.com: four detection requests a Crawl-delay apart, a slow homepage,
    # then GraphQL pages that take most of the bail pinned
    def routes():
        store = katieloxton(0.25)
        store[HOME] = slow(store[HOME], 0.3)
        store[magento_url(1)] = slow(mg_page(2), 0.6 if passes else 1.2)
        return store

    detected, pinned = both(routes, "magento", bail=1.0)
    assert (store_of(pinned).status == "ok") is passes
    assert_parity(detected, pinned, "magento")


@PASSES_PINNED
def test_woocommerce_store_scrapes_as_pinned_after_a_slow_detection(passes):
    # dauntbooks.co.uk: a slow /products.json 404 and homepage (inside its half-bail
    # cap), then a Store API page
    # that takes most of the bail pinned
    def routes():
        return woo_store(
            slow(WOO_HOME, 0.1),
            **{
                bulk_url(1): slow((404, ""), 0.2),
                WOO_FIRST: slow(woo_page(2), 0.45 if passes else 0.8),
            },
        )

    detected, pinned = both(routes, "woocommerce", bail=0.6)
    assert (store_of(pinned).status == "ok") is passes
    assert_parity(detected, pinned, "woocommerce")
    a = store_of(detected)
    assert 0.25 < a.detection_seconds < 0.5
    if not passes:
        assert a.hint == (
            f"platform detection chose WooCommerce in {a.detection_seconds:.1f}s, then "
            "scraping found no item within bail; raise bail, or name the store's platform "
            "to skip detection"
        )


@PASSES_PINNED
def test_generic_store_scrapes_as_pinned_after_a_slow_detection(passes):
    # surf.inc (PrestaShop): a slow homepage with no markers and probes that confirm
    # nothing, then product pages that take most of the bail pinned
    def routes():
        return {
            HOME: slow(html("<body></body>"), 0.3),
            SITEMAP: urlset(f"{STORE}/products/p1"),
            f"{STORE}/products/p1": slow(generic_page(1), 0.4 if passes else 0.8),
        }

    detected, pinned = both(routes, "generic", bail=0.6)
    a, p = store_of(detected), store_of(pinned)
    assert (p.status == "ok") is passes
    assert (a.platform, a.detection) == ("generic", "not_detected")
    assert (a.status, a.items) == (p.status, p.items)
    if not passes:
        assert a.hint.startswith(f"no platform detected in {a.detection_seconds:.1f}s; ")


def test_dead_store_gives_up_within_twice_the_bail():
    # Detection uses most of its limit, then the chosen adapter gets the full bail
    routes = woo_store(
        slow(WOO_HOME, 0.2), **{bulk_url(1): slow((404, ""), 0.15), WOO_FIRST: hang()}
    )
    # A bail of 1.2 caps the homepage at 0.6s, leaving a slow runner 0.4s of slack
    _, result, _ = auto(routes, bail=1.2)
    [s] = result.stores
    assert (s.platform, s.detection, s.status) == ("woocommerce", "detected", "timed_out")
    assert 1.2 + 0.2 <= s.duration < 2 * 1.2


def test_no_bail_limits_neither_detection_nor_the_adapter():
    routes = woo_store(
        slow(WOO_HOME, 0.4),
        **{bulk_url(1): slow((404, ""), 0.4), WOO_FIRST: slow(woo_page(2), 0.4)},
    )
    _, result, _ = auto(routes, bail=0)
    [s] = result.stores
    assert (s.platform, s.status, s.items) == ("woocommerce", "ok", 2)


def test_everything_hanging_after_a_404_times_out():
    routes = {HOME: hang(), STORE_API_PROBE: hang(), STORE_CONFIG: hang(), SITEMAP: hang()}
    _, result, _ = auto(routes, bail=0.6)
    [s] = result.stores
    assert s.status == "timed_out"


def test_rate_limited_probe_held_up_until_bail_is_rate_limited():
    routes = {
        HOME: html("<body></body>"),
        STORE_API_PROBE: (429, "", {"Retry-After": "120"}),
    }
    _, result, _ = auto(routes, bail=0.5)
    [s] = result.stores
    assert s.status == "rate_limited"
    assert s.rate_limited_requests == 1


# --- What detection says without a verdict ---

SKIP = "; name the store's platform to skip detection"


def test_bail_during_the_probes_names_where_detection_stalled():
    # katieloxton.com's shape when a probe, not a robots.txt delay, uses up the bail
    routes = {HOME: html("<body></body>"), STORE_CONFIG: hang()}
    _, result, _ = auto(routes, bail=0.4)
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("timed_out", "auto", "failed")
    assert s.detection_note == (
        "the homepage had no platform markers; the WooCommerce probe confirmed nothing; "
        "cut short waiting on the Magento probe"
    )
    assert s.hint == f"platform detection didn't finish within bail ({s.detection_note}){SKIP}"


def test_refused_homepage_and_products_json_say_so():
    _, result, _ = auto({bulk_url(1): (403, ""), HOME: (403, "")}, retries=0)
    [s] = result.stores
    assert (s.status, s.detection) == ("forbidden", "failed")
    assert s.detection_note == "/products.json was refused (403); the homepage was refused (403)"
    assert s.hint == f"platform detection reached no verdict ({s.detection_note}){SKIP}"


def test_challenged_homepage_with_refused_probes_says_so():
    routes = {
        HOME: (403, "<title>Just a moment...</title>", {"cf-mitigated": "challenge"}),
        STORE_API_PROBE: (403, ""),
        STORE_CONFIG: (403, ""),
        WIX_TOKENS: (403, ""),
    }
    _, result, _ = auto(routes, retries=0)
    [s] = result.stores
    assert (s.status, s.detection) == ("forbidden", "failed")
    assert s.detection_note == (
        "the homepage answered a bot challenge (403); "
        "the WooCommerce, Magento and Wix probes were refused (403)"
    )
    # Only the homepage was challenged, so naming the platform is the way past it
    assert (s.challenge, s.challenged_homepage_only) == ("unknown", True)
    assert s.hint == (
        "the store answered with a Cloudflare challenge, which needs a browser to pass; "
        f"platform detection reached no verdict ({s.detection_note}){SKIP}"
    )


MANAGED_CHALLENGE = (
    403,
    "<title>Just a moment...</title><script>window._cf_chl_opt={cType: 'managed'};</script>",
    {"cf-mitigated": "challenge"},
)


def test_challenge_everywhere_names_its_kind_and_suggests_a_proxy():
    _, result, _ = auto({bulk_url(1): MANAGED_CHALLENGE, HOME: MANAGED_CHALLENGE})
    [s] = result.stores
    assert (s.status, s.detection, s.challenge) == ("forbidden", "failed", "managed")
    assert not s.challenged_homepage_only
    assert s.hint == (
        "the store answered with a Cloudflare managed challenge, which needs a browser "
        "to pass; requests from a different network or proxy may get a different answer"
    )


def test_pinned_challenged_store_names_its_kind():
    routes = {bulk_url(1): MANAGED_CHALLENGE, SITEMAP: MANAGED_CHALLENGE}
    _, result, _ = scrape(routes, platform="shopify")
    [s] = result.stores
    assert (s.status, s.challenge, s.challenged_homepage_only) == ("forbidden", "managed", False)
    assert s.hint.startswith("the store answered with a Cloudflare managed challenge")


def test_challenged_homepage_of_a_detected_store_has_no_hint():
    routes = woo_store(**{HOME: MANAGED_CHALLENGE, STORE_API_PROBE: woo_page(1)})
    _, result, _ = auto(routes, retries=0)
    [s] = result.stores
    assert (s.platform, s.status, s.challenge) == ("woocommerce", "ok", "managed")
    assert s.hint is None


def test_challenged_homepage_of_a_detected_store_that_failed_has_the_detection_hint():
    # Detection got past the challenge, so something else failed the store
    routes = {HOME: MANAGED_CHALLENGE, STORE_API_PROBE: woo_page(1), WOO_FIRST: (404, "")}
    _, result, _ = auto({COLLECTIONS_PROBE: [], bulk_url(1): [], **routes}, retries=0)
    [s] = result.stores
    assert (s.platform, s.detection, s.status) == ("woocommerce", "detected", "not_found")
    assert s.challenged_homepage_only
    assert s.hint == (
        f"platform detection chose WooCommerce in {s.detection_seconds:.1f}s; "
        "name the store's platform if that's wrong"
    )


def test_generic_verdict_after_refused_probes_is_noted():
    routes = {HOME: html("<body></body>"), STORE_API_PROBE: (403, ""), STORE_CONFIG: (503, "")}
    _, result, _ = auto(routes, retries=0)
    [s] = result.stores
    assert (s.platform, s.detection, s.status) == ("generic", "not_detected", "error")
    assert s.detection_note == (
        "the homepage had no platform markers; the WooCommerce probe was refused (403); "
        "the Magento probe answered 503"
    )
    assert s.hint == (
        f"no platform detected; read as a generic store ({s.detection_note}); "
        "name its platform if you know it"
    )


def test_generic_verdict_after_a_slow_homepage_is_noted():
    _, result, _ = auto({HOME: hang()}, bail=1)
    [s] = result.stores
    assert (s.platform, s.detection) == ("generic", "not_detected")
    assert s.detection_note.startswith("the homepage didn't answer within 0.5s")


def test_generic_verdict_after_answered_probes_has_no_note():
    _, result, _ = auto({HOME: html("<body></body>")})
    [s] = result.stores
    assert (s.platform, s.detection) == ("generic", "not_detected")
    assert s.detection_note is None
    assert s.hint == "no platform detected; read as a generic store"


def test_detected_store_has_no_note():
    _, result, _ = auto(woo_store())
    assert store_of((None, result)).detection_note is None


# --- Stopped, cancelled or broken detection ---


def test_bail_during_step_3_after_a_homepage_404_times_out():
    _, result, _ = auto({HOME: (404, ""), STORE_API_PROBE: hang()}, bail=0.4)
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("timed_out", "auto", "failed")


async def shut_down_during(routes, after=0.1):
    fetcher = FakeFetcher(routes)
    run = spy.scrape_async(STORE, fetcher_factory=lambda: fetcher, **{**FAST, "platform": "auto"})
    asyncio.get_running_loop().call_later(after, run.request_shutdown)
    async with asyncio.timeout(5):
        items = [item async for item in run]
    return items, run.result, fetcher


async def test_shutdown_during_detection_is_stopped():
    _, result, _ = await shut_down_during({HOME: hang(0.3)})
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("stopped", "auto", "failed")


async def test_shutdown_during_step_3_is_stopped():
    _, result, _ = await shut_down_during({HOME: (403, ""), STORE_API_PROBE: hang(0.3)})
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("stopped", "auto", "failed")


async def test_shutdown_in_the_detected_adapter_matches_pinned():
    _, result, _ = await shut_down_during(woo_store(**{WOO_FIRST: hang(0.3)}))
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("stopped", "woocommerce", "detected")


def test_store_stopped_before_it_starts():
    other = "https://other.test"
    routes = {bulk_url(1): products(250), bulk_url(2): hang()}
    run = spy.scrape(
        [STORE, other],
        fetcher_factory=lambda: FakeFetcher(routes),
        max_concurrent_stores=1,
        **{**FAST, "platform": "auto"},
    )
    with run:
        for _ in run:
            break
    unstarted = run.result.stores[1]
    assert (unstarted.status, unstarted.platform, unstarted.detection) == (
        "stopped",
        "auto",
        "failed",
    )


def test_exception_in_detect_is_an_error(monkeypatch):
    def broken(text):
        raise RuntimeError("boom")

    monkeypatch.setattr(_detect, "markers", broken)
    _, result, _ = auto({HOME: html("<body></body>")})
    [s] = result.stores
    assert (s.status, s.platform, s.detection) == ("error", "auto", "failed")


@pytest.mark.parametrize(
    ("routes", "platform"),
    [
        (lambda: woo_store(), "woocommerce"),
        (lambda: {HOME: MAGENTO_HOMES["module path"], magento_url(1): mg_page(1)}, "magento"),
        (lambda: {**sq_store(), HOME: SQUARESPACE_HOME}, "squarespace"),
        (lambda: {HOME: html("<body></body>")}, "generic"),
        (lambda: ps_store({CLOTHES: [listing(entry(1))]}), "prestashop"),
        (lambda: {bulk_url(1): products(1), bulk_url(2): products(0)}, "shopify"),
        (
            lambda: {
                HOME: bc_homepage(TOKEN),
                ("POST", bigcommerce_api()): GraphQL({None: bc_page(1)}),
            },
            "bigcommerce",
        ),
    ],
    ids=[
        "woocommerce",
        "magento",
        "squarespace",
        "generic",
        "prestashop",
        "shopify",
        "bigcommerce",
    ],
)
def test_finished_store_keeps_no_prefetched_response(monkeypatch, routes, platform):
    contexts: list[StoreContext] = []
    real_detect = _detect.detect

    async def recording_detect(ctx):
        contexts.append(ctx)
        return await real_detect(ctx)

    monkeypatch.setattr(_detect, "detect", recording_detect)
    _, result, _ = auto(routes())
    [s] = result.stores
    assert (s.platform, s.detection) == (
        platform,
        "detected" if platform != "generic" else "not_detected",
    )
    [ctx] = contexts
    assert ctx._prefetched == {}


def test_failed_adapter_keeps_no_prefetched_response(monkeypatch):
    contexts: list[StoreContext] = []
    real_detect = _detect.detect

    async def recording_detect(ctx):
        contexts.append(ctx)
        return await real_detect(ctx)

    async def broken(ctx, emit):
        raise RuntimeError("boom")

    monkeypatch.setattr(_detect, "detect", recording_detect)
    monkeypatch.setitem(_runner.ADAPTERS, "woocommerce", broken)
    _, result, _ = auto(woo_store())
    [s] = result.stores
    assert s.status == "error"
    [ctx] = contexts
    assert ctx._prefetched == {}


def test_explicit_platform_has_no_detection():
    _, result, _ = scrape(catalog(1), platform="shopify")
    assert result.stores[0].detection is None
    assert result.stores[0].platform == "shopify"


def test_shopify_only_options_warn_on_another_detected_platform(caplog):
    caplog.set_level(logging.WARNING, logger="shopify_spy")
    items, result, _ = auto(woo_store(), collections=True)
    assert result.stores[0].platform == "woocommerce"
    assert len(items) == 2
    assert "detected as WooCommerce" in caplog.text


async def test_cancelled_homepage_joins_only_its_own_counts():
    session, _ = make_session(
        {bulk_url(1): (404, ""), HOME: Seq([(503, ""), hang()])}, store_url=STORE
    )
    ctx = StoreContext(session=session, url=STORE)
    task = asyncio.ensure_future(_detect.detect(ctx))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The in-flight homepage's 503 joins; the /products.json 404 doesn't
    assert session.stats.by_status == {503: 1}


async def test_homepage_refused_on_every_proxy_leaves_the_probes_the_first_route():
    after = f"{STORE}/after"
    session, fetcher = make_session(
        {
            bulk_url(1): (404, ""),
            HOME: (403, ""),
            STORE_API_PROBE: (404, ""),
            after: by_line((403, ""), (200, "ok")),
        },
        store_url=STORE,
        proxy=proxy_pool(P0, P1).assign(0),
    )
    ctx = StoreContext(session=session, url=STORE)
    await _detect.detect(ctx)
    homepage = [line_of(r) for r in fetcher.requests if r.url == HOME]
    probes = [line_of(r) for r in fetcher.requests if r.url == STORE_API_PROBE]
    assert homepage == [0, 1, 1]  # the proxy switch, then the profile's
    assert probes == [0]
    proxy = session.proxy
    assert proxy.current.line.line == 1
    assert not proxy.stopped
    assert proxy.snapshot().on_trial is None
    # The homepage's switch stays counted, and the adapter's first refusal may switch
    assert session.proxy.changes == 1
    assert (await session.get(after)).status == 200
    assert [line_of(r) for r in fetcher.requests if r.url == after] == [0, 1]
    assert session.proxy.changes == 2


def test_probe_profile_switch_while_homepage_in_flight_survives_failed_homepage():
    # #196: /products.json switches profile on a 429 while the homepage is in flight,
    # and the homepage then fails: restore_identity must not put back the refused profile.
    p0, p1 = IMPERSONATE_PROFILES[0], IMPERSONATE_PROFILES[1]
    events: dict[str, asyncio.Event] = {}

    def event(name: str) -> asyncio.Event:
        if name not in events:
            events[name] = asyncio.Event()
        return events[name]

    async def probe(request):
        if request.identity.impersonate == p0:
            await event("home_started").wait()
            return 429, "", {"Retry-After": "0"}
        event("probe_switched").set()
        return 404, ""

    async def home(request):
        event("home_started").set()
        await event("probe_switched").wait()
        raise FetchConnectionError("reset")

    def switched_only(spec):
        def route(request):
            return spec if request.identity.impersonate == p1 else (429, "", {"Retry-After": "0"})

        return route

    routes = {
        bulk_url(1): probe,
        HOME: home,
        STORE_API_PROBE: switched_only(woo_page(1)),
        WOO_FIRST: switched_only(woo_page(2)),
        WOO_SECOND: switched_only([]),
    }
    items, result, fetcher = auto(routes, bail=0.6)
    [s] = result.stores
    assert (s.platform, s.detection, s.status, len(items)) == ("woocommerce", "detected", "ok", 2)
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p1]
    assert [r.identity.impersonate for r in fetcher.requests if r.url == WOO_FIRST] == [p1]
    assert s.identity_changes == 1


@pytest.mark.parametrize("failure", ["refused_403", "robots", "cap_expired"])
async def test_probe_profile_switch_survives_homepage_refusal_or_cap(failure):
    # #196 across every restore_identity path (refused_homepage and no_homepage).
    p0, p1 = IMPERSONATE_PROFILES[0], IMPERSONATE_PROFILES[1]
    home_started = asyncio.Event()
    probe_switched = asyncio.Event()

    async def probe(request):
        if request.identity.impersonate == p0:
            await home_started.wait()
            return 429, "", {"Retry-After": "0"}
        probe_switched.set()
        return 404, ""

    async def home(request):
        home_started.set()
        await probe_switched.wait()
        if failure == "cap_expired":
            return await hang()(request)
        return 403, "<title>Just a moment...</title>", {"cf-mitigated": "challenge"}

    routes = {bulk_url(1): probe, STORE_API_PROBE: woo_page(1)}
    if failure == "robots":
        routes[ROBOTS] = (200, "User-agent: *\nDisallow: /$\n")
    else:
        routes[HOME] = home

    session, fetcher = make_session(
        routes,
        store_url=STORE,
        retry=RetryPolicy(retries=2, backoff=False),
    )
    if failure == "robots":
        real_allowed = session._allowed

        async def allowed(url, kind, stats):
            if url == HOME:
                home_started.set()
            return await real_allowed(url, kind, stats)

        session._allowed = allowed  # type: ignore[method-assign]

    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p1]
    assert session.identity.current.impersonate == p1
    assert not session.identity.stopped
    assert session.stats.identity_changes == 1


async def test_probe_proxy_switch_while_homepage_in_flight_survives_failed_homepage():
    # #196 for proxies: a 429 on the slow probe switches proxy while the homepage is
    # in flight; the failed homepage must not put the refused proxy back.
    home_started = asyncio.Event()
    probe_switched = asyncio.Event()

    async def probe(request):
        if line_of(request) == 0:
            await home_started.wait()
            return 429, "", {"Retry-After": "0"}
        probe_switched.set()
        return 404, ""

    async def home(request):
        home_started.set()
        await probe_switched.wait()
        raise FetchConnectionError("reset")

    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        proxy=proxy_pool(P0, P1).assign(0),
    )
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [line_of(r) for r in fetcher.requests if r.url == STORE_API_PROBE] == [1]
    assert session.proxy.current.line.index == 1
    assert not session.proxy.stopped
    assert session.proxy.snapshot().on_trial is None
    assert session.proxy.changes == 1


async def test_probe_proxy_session_renewal_survives_failed_homepage():
    # Gateway {session} renewal by the slow probe must survive a failed homepage.
    home_started = asyncio.Event()
    probe_switched = asyncio.Event()
    first_proxy: str | None = None

    async def probe(request):
        nonlocal first_proxy
        if first_proxy is None:
            first_proxy = request.proxy
            await home_started.wait()
            return 429, "", {"Retry-After": "0"}
        probe_switched.set()
        return 404, ""

    async def home(request):
        home_started.set()
        await probe_switched.wait()
        raise FetchConnectionError("reset")

    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        proxy=proxy_pool(S0).assign(0),
    )
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    probe_proxies = [r.proxy for r in fetcher.requests if r.url == STORE_API_PROBE]
    assert len(probe_proxies) == 1
    assert probe_proxies[0] != first_proxy
    assert session.proxy.current.url == probe_proxies[0]
    assert session.proxy.changes == 1


async def test_probe_proxy_switch_preserved_while_homepage_switches_are_undone():
    # Probe switches proxy 0 -> 1 on 429 (leaving profile at p0) and confirms line 1;
    # homepage then gets 403 on (line 1, p0) and switches proxy 1 -> 2 and profile p0 -> p1.
    # restore_identity must keep line 1 (probe's) and undo line 2 and p1 (homepage's).
    p0 = IMPERSONATE_PROFILES[0]
    home_started = asyncio.Event()
    probe_confirmed = asyncio.Event()

    async def probe(request):
        if line_of(request) == 0:
            await home_started.wait()
            return 429, "", {"Retry-After": "0"}
        return 404, ""

    async def home(request):
        if not home_started.is_set():
            home_started.set()
            await probe_confirmed.wait()
        return 403, ""

    proxy = proxy_pool(P0, P1, P2).assign(0)
    real_answered = proxy.answered

    def answered(route):
        real_answered(route)
        if route.line.index == 1:
            probe_confirmed.set()

    proxy.answered = answered  # type: ignore[method-assign]
    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        proxy=proxy,
    )
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [line_of(r) for r in fetcher.requests if r.url == STORE_API_PROBE] == [1]
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p0]
    assert session.proxy.current.line.index == 1
    assert not session.proxy.stopped
    assert session.proxy.changes >= 2
    assert session.identity.current.impersonate == p0
    assert not session.identity.stopped
    assert session.stats.identity_changes >= 1


async def test_probe_profile_switch_preserved_and_later_homepage_switch_undone():
    # Probe switches p0 -> p1 on 429 and confirms p1 with 404; homepage then gets 403
    # on p1, switches p1 -> p2, and stops rotation on p2. restore_identity must roll
    # back to p1 (with rotation still enabled), not p0 and not stopped p2.
    p0, p1 = IMPERSONATE_PROFILES[0], IMPERSONATE_PROFILES[1]
    home_started = asyncio.Event()
    probe_confirmed = asyncio.Event()

    async def probe(request):
        if request.identity.impersonate == p0:
            await home_started.wait()
            return 429, "", {"Retry-After": "0"}
        return 404, ""

    async def home(request):
        if not home_started.is_set():
            home_started.set()
            await probe_confirmed.wait()
        return 403, ""

    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        retry=RetryPolicy(retries=3, backoff=False),
    )
    real_answered = session.identity.answered

    def answered(sent):
        real_answered(sent)
        if sent.impersonate == p1:
            probe_confirmed.set()

    session.identity.answered = answered  # type: ignore[method-assign]
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p1]
    assert session.identity.current.impersonate == p1
    assert not session.identity.stopped
    assert session.stats.identity_changes == 2


async def test_homepage_stops_probe_trial_profile_before_probe_confirms_it():
    # Probe switches p0 -> p1 (p1 on trial); before probe's retry on p1 finishes,
    # homepage gets 403 on p1 and stops rotation; probe then gets 404 on p1.
    # restore_identity must restore p1 with rotation enabled and trial cleared.
    p0, p1 = IMPERSONATE_PROFILES[0], IMPERSONATE_PROFILES[1]
    home_started = asyncio.Event()
    probe_switched = asyncio.Event()
    home_stopped_p1 = asyncio.Event()

    async def probe(request):
        if request.identity.impersonate == p0:
            await home_started.wait()
            return 429, "", {"Retry-After": "0"}
        probe_switched.set()
        await home_stopped_p1.wait()
        return 404, ""

    async def home(request):
        if request.identity.impersonate == p0:
            home_started.set()
            await probe_switched.wait()
            return 403, ""
        # Retry landed on p1 while p1 is still on trial from probe
        home_stopped_p1.set()
        return 403, ""

    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        retry=RetryPolicy(retries=1, backoff=False),
    )
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p1]
    assert session.identity.current.impersonate == p1
    assert not session.identity.stopped
    assert session.identity.on_trial is None


async def test_homepage_switches_first_then_probe_refuses_initial_and_confirms_new_profile():
    # Homepage switches p0 -> p1 and stops on p1 (403 on both); then slow probe gets
    # 429 on p0, retries on p1 and gets 404. restore_identity must not put refused p0
    # back, and must clear the stop only homepage caused on p1.
    p0, p1 = IMPERSONATE_PROFILES[0], IMPERSONATE_PROFILES[1]
    home_done = asyncio.Event()
    home_attempts = 0

    async def probe(request):
        if request.identity.impersonate == p0:
            await home_done.wait()
            return 429, "", {"Retry-After": "0"}
        return 404, ""

    async def home(request):
        nonlocal home_attempts
        home_attempts += 1
        if home_attempts == 2:
            home_done.set()
        return 403, ""

    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        retry=RetryPolicy(retries=1, backoff=False),
    )
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p1]
    assert session.identity.current.impersonate == p1
    assert not session.identity.stopped
    assert session.identity.on_trial is None


async def test_homepage_switches_proxy_first_then_probe_refuses_initial_and_confirms_new_proxy():
    # Proxy mirror: homepage switches line 0 -> 1 and stops on line 1 (403); slow probe
    # then gets 429 on line 0, retries on line 1 and gets 404. restore_identity must
    # keep line 1 with proxy rotation enabled and trial cleared.
    home_done = asyncio.Event()
    home_attempts = 0

    async def probe(request):
        if line_of(request) == 0:
            await home_done.wait()
            return 429, "", {"Retry-After": "0"}
        return 404, ""

    async def home(request):
        nonlocal home_attempts
        home_attempts += 1
        if home_attempts == 2:
            home_done.set()
        return 403, ""

    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        retry=RetryPolicy(retries=1, backoff=False),
        proxy=proxy_pool(P0, P1).assign(0),
    )
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [line_of(r) for r in fetcher.requests if r.url == STORE_API_PROBE] == [1]
    assert session.proxy.current.line.index == 1
    assert not session.proxy.stopped
    assert session.proxy.snapshot().on_trial is None


async def test_deferred_homepage_retry_switch_undone_while_probe_adopted_profile_kept():
    # Homepage alongside gets 429 on p0 -> switches p0 -> p1 (deferred); probe gets
    # 429 on p0 and confirms p1 with 404; deferred homepage retry gets 403 on p1 and
    # switches p1 -> p2, then stops on p2. restore_identity must keep p1 (not p0 or p2).
    p0, p1 = IMPERSONATE_PROFILES[0], IMPERSONATE_PROFILES[1]
    home_rate_limited = asyncio.Event()

    async def probe(request):
        if request.identity.impersonate == p0:
            await home_rate_limited.wait()
            return 429, "", {"Retry-After": "0"}
        return 404, ""

    async def home(request):
        if request.identity.impersonate == p0:
            home_rate_limited.set()
            return 429, "", {"Retry-After": "0"}
        return 403, ""

    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        retry=RetryPolicy(retries=3, backoff=False),
    )
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p1]
    assert session.identity.current.impersonate == p1
    assert not session.identity.stopped


async def test_probe_trial_stop_kept_when_probe_also_refuses_switched_profile():
    # Homepage switches p0 -> p1 and stops on p1; probe gets 429 on p0 AND 429 on p1
    # before getting 404 on p1. Both profiles were refused by probe, so p1 stays stopped.
    p0, p1 = IMPERSONATE_PROFILES[0], IMPERSONATE_PROFILES[1]
    home_done = asyncio.Event()
    home_attempts = 0
    probe_p1_attempts = 0

    async def probe(request):
        nonlocal probe_p1_attempts
        if request.identity.impersonate == p0:
            await home_done.wait()
            return 429, "", {"Retry-After": "0"}
        probe_p1_attempts += 1
        if probe_p1_attempts == 1:
            return 429, "", {"Retry-After": "0"}
        return 404, ""

    async def home(request):
        nonlocal home_attempts
        home_attempts += 1
        if home_attempts == 2:
            home_done.set()
        return 403, ""

    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        retry=RetryPolicy(retries=2, backoff=False),
    )
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p1]
    assert session.identity.current.impersonate == p1
    assert session.identity.stopped


async def test_slow_probe_without_refusal_still_undoes_homepage_profile_switch():
    # Regression guard: when the slow probe gets 404 on p0 without switching, a refused
    # homepage's own switch is still undone back to p0.
    p0 = IMPERSONATE_PROFILES[0]
    home_done = asyncio.Event()
    home_attempts = 0

    async def probe(request):
        await home_done.wait()
        return 404, ""

    async def home(request):
        nonlocal home_attempts
        home_attempts += 1
        if home_attempts == 2:
            home_done.set()
        return 403, ""

    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        retry=RetryPolicy(retries=1, backoff=False),
    )
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p0]
    assert session.identity.current.impersonate == p0
    assert not session.identity.stopped


async def test_slow_robots_profile_switch_under_probe_survives_failed_homepage():
    # A slow /robots.txt fetched by the probe that switches profile on 429 must not be
    # undone when the homepage requested alongside it fails.
    p0, p1 = IMPERSONATE_PROFILES[0], IMPERSONATE_PROFILES[1]
    home_started = asyncio.Event()

    async def robots(request):
        if request.identity.impersonate == p0:
            await home_started.wait()
            return 429, "", {"Retry-After": "0"}
        return 200, "User-agent: *\nAllow: /\n"

    session, fetcher = make_session(
        {
            ROBOTS: robots,
            bulk_url(1): (404, ""),
            HOME: FetchConnectionError("reset"),
            STORE_API_PROBE: woo_page(1),
        },
        store_url=STORE,
    )
    real_allowed = session._allowed

    async def allowed(url, kind, stats):
        if url == HOME:
            home_started.set()
        return await real_allowed(url, kind, stats)

    session._allowed = allowed  # type: ignore[method-assign]
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p1]
    assert session.identity.current.impersonate == p1
    assert not session.identity.stopped
    assert session.stats.identity_changes == 1


async def test_probe_proxy_only_switch_with_homepage_profile_only_switch():
    # Cross-dimension isolation: probe switches proxy 0 -> 1 on 429 and confirms line 1
    # (leaving profile at p0); line 0 is benched so proxy can no longer rotate; homepage
    # then gets 403 on (line 1, p0) and switches only profile p0 -> p1 and stops.
    # restore_identity must keep proxy line 1 while restoring profile p0 (not stopped).
    p0 = IMPERSONATE_PROFILES[0]
    home_started = asyncio.Event()
    probe_confirmed = asyncio.Event()

    async def probe(request):
        if line_of(request) == 0:
            await home_started.wait()
            return 429, "", {"Retry-After": "0"}
        return 404, ""

    async def home(request):
        if not home_started.is_set():
            home_started.set()
            await probe_confirmed.wait()
        return 403, ""

    proxy = proxy_pool(P0, P1).assign(0)
    real_answered = proxy.answered

    def answered(route):
        real_answered(route)
        if route.line.index == 1:
            proxy.pool.bench(proxy.pool.lines[0], "unreachable")
            probe_confirmed.set()

    proxy.answered = answered  # type: ignore[method-assign]
    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        retry=RetryPolicy(retries=3, backoff=False),
        proxy=proxy,
    )
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [line_of(r) for r in fetcher.requests if r.url == STORE_API_PROBE] == [1]
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p0]
    assert session.proxy.current.line.index == 1
    assert not session.proxy.stopped
    assert session.proxy.changes == 1
    assert session.identity.current.impersonate == p0
    assert not session.identity.stopped
    assert session.stats.identity_changes == 1


async def test_probe_proxy_stop_falls_back_to_profile_switch_and_undoes_later_home_switch():
    # Probe switches proxy 0 -> 1 on 429, gets 429 on 1 (stopping proxy rotation and
    # switching profile p0 -> p1), then gets 404 on (line 1, p1). Homepage then gets 403
    # on (line 1, p1) and switches profile p1 -> p2 and stops. restore_identity must keep
    # proxy line 1 (stopped) and roll profile back to p1 (not stopped, not p0).
    p1 = IMPERSONATE_PROFILES[1]
    home_started = asyncio.Event()
    probe_confirmed = asyncio.Event()
    line1_probes = 0

    async def probe(request):
        nonlocal line1_probes
        if line_of(request) == 0:
            await home_started.wait()
            return 429, "", {"Retry-After": "0"}
        line1_probes += 1
        if line1_probes == 1:
            return 429, "", {"Retry-After": "0"}
        return 404, ""

    async def home(request):
        if not home_started.is_set():
            home_started.set()
            await probe_confirmed.wait()
        return 403, ""

    proxy = proxy_pool(P0, P1).assign(0)
    real_answered = proxy.answered

    def answered(route):
        real_answered(route)
        if route.line.index == 1:
            probe_confirmed.set()

    proxy.answered = answered  # type: ignore[method-assign]
    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        retry=RetryPolicy(retries=3, backoff=False),
        proxy=proxy,
    )
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [line_of(r) for r in fetcher.requests if r.url == STORE_API_PROBE] == [1]
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p1]
    assert session.proxy.current.line.index == 1
    assert session.proxy.stopped
    assert session.proxy.changes == 1
    assert session.identity.current.impersonate == p1
    assert not session.identity.stopped
    assert session.stats.identity_changes == 2


async def test_homepage_407_benches_proxy_then_403_restores_live_line():
    # Homepage gets 407 on line 0 (benched -> moves to line 1), then 403 on line 1
    # (switches to line 2). restore_identity must keep line 0 benched and restore line 1.
    session, fetcher = make_session(
        {
            bulk_url(1): (404, ""),
            HOME: by_line((407, ""), (403, ""), (403, "")),
            STORE_API_PROBE: woo_page(1),
        },
        store_url=STORE,
        proxy=proxy_pool(P0, P1, P2).assign(0),
    )
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert not session.proxy.pool.is_live(session.proxy.pool.lines[0])
    assert [line_of(r) for r in fetcher.requests if r.url == STORE_API_PROBE] == [1]
    assert session.proxy.current.line.index == 1
    assert not session.proxy.stopped
    assert session.proxy.changes == 2


async def test_probe_profile_switch_survives_homepage_403_with_no_retries():
    # Probe switches p0 -> p1 (p1 on trial); homepage with retries=0 lands on p1 and
    # gets 403 (flipping stopped=True without swapping), then probe confirms p1 with 404.
    # restore_identity must keep p1 with rotation enabled and trial cleared.
    p0, p1 = IMPERSONATE_PROFILES[0], IMPERSONATE_PROFILES[1]
    home_started = asyncio.Event()
    probe_switched = asyncio.Event()
    home_stopped_p1 = asyncio.Event()

    async def probe(request):
        if request.identity.impersonate == p0:
            await home_started.wait()
            return 429, "", {"Retry-After": "0"}
        probe_switched.set()
        await home_stopped_p1.wait()
        return 404, ""

    async def home(request):
        home_stopped_p1.set()
        return 403, ""

    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
        retry=RetryPolicy(retries=1, backoff=False),
    )
    real_get = session.get

    async def gated_get(url, **kwargs):
        if url == HOME:
            home_started.set()
            await probe_switched.wait()
            # Force retries=0 on this homepage request by exhausting attempt
            kwargs["attempt"] = session.retry.retries
        return await real_get(url, **kwargs)

    session.get = gated_get  # type: ignore[method-assign]
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p1]
    assert session.identity.current.impersonate == p1
    assert not session.identity.stopped
    assert session.identity.on_trial is None


async def test_probe_switch_preserved_when_homepage_403_has_long_retry_after():
    # Probe switches p0 -> p1 (p1 on trial); homepage lands on p1 and gets 403 with a
    # Retry-After longer than the retry limit, so _ends_request ends it without swapping
    # after _note_identity stops rotation. Probe then confirms p1 with 404, and
    # refused_homepage's restore_identity must keep p1 with rotation enabled.
    p0, p1 = IMPERSONATE_PROFILES[0], IMPERSONATE_PROFILES[1]
    home_started = asyncio.Event()
    probe_switched = asyncio.Event()
    home_stopped_p1 = asyncio.Event()

    async def probe(request):
        if request.identity.impersonate == p0:
            await home_started.wait()
            return 429, "", {"Retry-After": "0"}
        probe_switched.set()
        await home_stopped_p1.wait()
        return 404, ""

    async def home(request):
        home_stopped_p1.set()
        return 403, "", {"Retry-After": "120"}

    session, fetcher = make_session(
        {bulk_url(1): probe, HOME: home, STORE_API_PROBE: woo_page(1)},
        store_url=STORE,
    )
    real_get = session.get

    async def gated_get(url, **kwargs):
        if url == HOME:
            home_started.set()
            await probe_switched.wait()
        return await real_get(url, **kwargs)

    session.get = gated_get  # type: ignore[method-assign]
    session.start_bail_clock(0.6)
    ctx = StoreContext(session=session, url=STORE)
    assert await _detect.detect(ctx) == "woocommerce"
    assert [r.identity.impersonate for r in fetcher.requests if r.url == STORE_API_PROBE] == [p1]
    assert session.identity.current.impersonate == p1
    assert not session.identity.stopped
    assert session.identity.on_trial is None
    assert session.stats.identity_changes == 1


# --- Generic link following under auto ---


def test_not_detected_dropped_shape_joins_the_hint():
    blank = html("<body><div id='app'></div></body>")
    locs = [f"{STORE}/products/p{i}" for i in range(40)]
    routes = {SITEMAP: urlset(*locs), HOME: html("<body></body>"), **dict.fromkeys(locs, blank)}
    _, result, _ = auto(routes)
    [s] = result.stores
    note = "dropped 1 URL shape after 12 pages without a Product: /products/{slug}"
    assert (s.status, s.detection, s.detection_note) == ("error", "not_detected", None)
    assert note in s.errors[0]
    assert s.hint == f"{NOT_DETECTED_HINT}; {note}"


def test_not_detected_link_walk_reuses_the_homepage():
    goods = ["/products/a", "/products/b"]
    routes = {
        HOME: html("".join(f'<a href="{g}">x</a>' for g in goods)),
        **{f"{STORE}{g}": product_page({"@type": "Product", "name": g}) for g in goods},
    }
    items, result, fetcher = auto(routes)
    [s] = result.stores
    assert (s.platform, s.detection) == ("generic", "not_detected")
    assert len(items) == 2
    assert s.status == "partial"
    assert fetcher.count(HOME) == 1
