"""Wix adapter flows through spy.scrape with a FakeFetcher."""

import csv
import json
import logging
from pathlib import Path

import pytest

import shopify_spy as spy
from shopify_spy import _wix
from shopify_spy._config import Platform
from shopify_spy._fetch import FetchConnectionError, Seq
from shopify_spy._runner import ADAPTERS
from shopify_spy._wix import (
    _CATEGORIES_QUERY,
    _QUERY,
    API_PATH,
    CATALOG,
    PAGE_SIZE,
    TOKEN,
    TOKENS_PATH,
)
from tests.flow_support import (
    STORE,
    product_page,
    redirect,
    scrape,
    sitemapindex,
    urlset,
    wix_page,
    wix_product,
    wix_tokens,
)

TOKENS = f"{STORE}{TOKENS_PATH}"
API = f"{STORE}{API_PATH}"
CHALLENGE = {"cf-mitigated": "challenge"}


def page(n, start=0, total=None):
    return wix_page([wix_product(i) for i in range(start, start + n)], total or start + n)


def errors(*messages, data=None):
    return {"errors": [{"message": m} for m in messages], **({"data": data} if data else {})}


REJECTED = (401, errors("token expired"))
SITEMAP = f"{STORE}/sitemap.xml"
PRODUCTS_SITEMAP = f"{STORE}/store-products-sitemap.xml"
PAGES_SITEMAP = f"{STORE}/pages-sitemap.xml"
SLUGS = ["tee", "mug", "cap"]


def product_url(slug):
    return f"{STORE}/product-page/{slug}"


def node(slug):
    return {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": slug.title(),
        "url": product_url(slug),
        "offers": {"@type": "Offer", "price": "20.00", "priceCurrency": "USD"},
    }


def pages(slugs=SLUGS, page=None):
    """A Wix site's sitemaps: an index naming the products and pages sitemaps, and a
    product page per slug (``page`` overrides each)."""
    routes = {
        SITEMAP: sitemapindex(PAGES_SITEMAP, PRODUCTS_SITEMAP),
        PAGES_SITEMAP: urlset(f"{STORE}/about", f"{STORE}/shop"),
        PRODUCTS_SITEMAP: urlset(*map(product_url, slugs)),
    }
    for slug in slugs:
        routes[product_url(slug)] = page or product_page(node(slug))
    return routes


class Catalog:
    """The catalog route: answers by the ``offset`` variable, each a spec or a Seq.

    An ``expired`` instance gets ``REJECTED`` whatever the offset. A categories query
    is answered from ``categories`` by offset, and kept apart in ``category_offsets``.
    """

    def __init__(self, pages, expired=(), categories=None):
        self.pages = pages
        self.expired = set(expired)
        self.categories = categories or {}
        self.category_offsets = []
        self.sent = []  # (instance, variables) per products request
        self.bodies = []
        self.served: dict = {}

    def __call__(self, request):
        body = json.loads(request.body)
        instance = request.headers.get("Authorization")
        offset = body["variables"]["offset"]
        if body["query"] == _CATEGORIES_QUERY:
            self.category_offsets.append(offset)
            return self.categories[offset]
        self.bodies.append(body)
        self.sent.append((instance, body["variables"]))
        if instance in self.expired:
            return REJECTED
        spec = self.pages[offset]
        if isinstance(spec, Seq):
            index = self.served.get(offset, 0)
            self.served[offset] = index + 1
            spec = spec[min(index, len(spec) - 1)]
        return spec

    @property
    def instances(self):
        return [i for i, _ in self.sent]

    @property
    def offsets(self):
        return [v["offset"] for _, v in self.sent]


def scrape_wix(pages, tokens=None, routes=None, **options):
    catalog = pages if isinstance(pages, Catalog) else Catalog(pages)
    all_routes = {
        TOKENS: wix_tokens() if tokens is None else tokens,
        ("POST", API): catalog,
        **(routes or {}),
    }
    items, result, fetcher = scrape(all_routes, **{"platform": "wix", **options})
    return items, result, fetcher, catalog


def posts(fetcher):
    return [r for r in fetcher.requests if r.method == "POST"]


def test_registered():
    assert Platform.wix == "wix"
    assert ADAPTERS["wix"] is _wix.run
    spy.scrape(STORE, platform="wix")  # no ValueError; nothing runs until iteration


def test_pages_by_offset():
    items, result, fetcher, catalog = scrape_wix({0: page(100, 0, 101), 100: page(1, 100, 101)})
    assert fetcher.count(TOKENS) == 1
    assert [v for _, v in catalog.sent] == [
        {"offset": 0, "limit": PAGE_SIZE},
        {"offset": 100, "limit": PAGE_SIZE},
    ]
    assert len(items) == 101
    assert {i["platform"] for i in items} == {"wix"}
    assert {i["source"] for i in items} == {"catalog_api"}
    store = result.stores[0]
    assert store.status == "ok"
    assert store.complete


def test_request_shape():
    _, _, fetcher, catalog = scrape_wix({0: page(1)})
    (post,) = posts(fetcher)
    assert post.url == API
    assert post.headers["Authorization"] == "test-instance-1"
    assert post.headers["Content-Type"] == "application/json"
    assert catalog.bodies == [
        {
            "query": _QUERY,
            "variables": {"offset": 0, "limit": PAGE_SIZE},
            "source": "WixStoresWebClient",
        }
    ]


def test_query_asks_only_for_public_fields():
    source = Path(_wix.__file__).read_text()
    assert "costAndProfitData" not in source
    assert "fulfillerId" not in source
    for field in ("productItems", "optionsSelections", "categoryIds", "media", "urlPart"):
        assert field in _QUERY


def test_item_keeps_the_product_and_adds_its_keys():
    products = [
        wix_product(0, pageUrl="/shop/product-page/zero"),
        wix_product(1, pageUrl="https://other.test/p/one"),
        wix_product(2),
        wix_product(3, urlPart=None),
    ]
    items, _, _, _ = scrape_wix({0: wix_page(products, 4)})
    assert [i["html_url"] for i in items] == [
        f"{STORE}/shop/product-page/zero",
        "https://other.test/p/one",
        f"{STORE}/product-page/product-2",
        None,
    ]
    assert items[2] == {
        **wix_product(2),
        "store": "shop.test",
        "platform": "wix",
        "html_url": f"{STORE}/product-page/product-2",
        "image_urls": [],  # images not asked for
        "source": "catalog_api",
    }


def test_image_urls():
    media = [
        {"url": "a~mv2.jpg", "mediaType": "PHOTO"},
        {"url": "https://cdn.test/b.jpg", "mediaType": "PHOTO"},
        {"url": "a~mv2.jpg", "mediaType": "PHOTO"},
        {"url": "clip.mp4", "mediaType": "VIDEO"},
        {"url": None, "mediaType": "PHOTO"},
    ]
    assert _wix.image_urls({"media": media}) == [
        "https://static.wixstatic.com/media/a~mv2.jpg",
        "https://cdn.test/b.jpg",
    ]
    assert _wix.image_urls({"media": None}) == []


def test_site_without_the_stores_app_is_an_error():
    _, result, fetcher, _ = scrape_wix({0: page(1)}, tokens=wix_tokens(stores=False))
    store = result.stores[0]
    assert store.status == "error"
    assert "no Wix Stores app" in store.errors[0]
    assert "generic platform" in store.errors[0]
    assert store.suggested_platform == "generic"
    assert store.hint == (
        "Wix's catalog API can't be read on this store; use the generic platform, "
        "which reads product pages"
    )
    assert posts(fetcher) == []


def test_request_kinds_rotate_only_on_429():
    assert TOKEN.dedupe is False
    assert TOKEN.success is False
    for kind in (TOKEN, CATALOG):
        assert kind.may_rotate_on(429)
        assert not kind.may_rotate_on(403)


def test_api_on_the_redirected_origin():
    www = "https://www.shop.test"
    routes = {
        TOKENS: redirect(f"{www}{TOKENS_PATH}"),
        f"{www}{TOKENS_PATH}": wix_tokens(),
        ("POST", f"{www}{API_PATH}"): page(1),
    }
    items, result, fetcher = scrape(routes, platform="wix")
    assert [p.url for p in posts(fetcher)] == [f"{www}{API_PATH}"]
    assert items[0]["store"] == "www.shop.test"
    assert items[0]["html_url"] == f"{www}/product-page/product-0"
    assert result.stores[0].status == "ok"


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_token_after_page_one_is_refreshed_once(status):
    catalog = Catalog(
        {0: page(100, 0, 150), 100: Seq([(status, errors("expired")), page(50, 100, 150)])}
    )
    tokens = Seq([wix_tokens("test-instance-1"), wix_tokens("test-instance-2")])
    items, result, fetcher, _ = scrape_wix(catalog, tokens=tokens)
    assert fetcher.count(TOKENS) == 2
    assert catalog.instances == ["test-instance-1", "test-instance-1", "test-instance-2"]
    assert catalog.offsets == [0, 100, 100]
    assert len(items) == 150
    store = result.stores[0]
    assert store.status == "ok"
    assert store.complete
    assert store.identity_changes == 0


def test_second_rejection_after_page_one_is_partial():
    catalog = Catalog({0: page(100, 0, 150), 100: REJECTED})
    tokens = Seq([wix_tokens("test-instance-1"), wix_tokens("test-instance-2")])
    items, result, fetcher, _ = scrape_wix(catalog, tokens=tokens)
    assert fetcher.count(TOKENS) == 2
    assert catalog.offsets == [0, 100, 100]
    assert len(items) == 100
    assert result.stores[0].status == "partial"


def test_same_instance_after_page_one_is_partial(caplog):
    catalog = Catalog({0: page(100, 0, 150), 100: REJECTED})
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, fetcher, _ = scrape_wix(catalog)
    assert fetcher.count(TOKENS) == 2
    assert catalog.offsets == [0, 100]
    assert len(items) == 100
    assert result.stores[0].status == "partial"
    assert "gave the same token" in caplog.text
    note = result.stores[0].stop_note
    assert note.startswith(f"stopped at {API} offset 100: token rejected (HTTP 401)")


def test_rejected_token_on_page_one_is_refreshed():
    catalog = Catalog({0: page(3)}, expired={"test-instance-1"})
    tokens = Seq([wix_tokens("test-instance-1"), wix_tokens("test-instance-2")])
    items, result, fetcher, _ = scrape_wix(catalog, tokens=tokens)
    assert fetcher.count(TOKENS) == 2
    assert catalog.instances == ["test-instance-1", "test-instance-2"]
    assert len(items) == 3
    assert result.stores[0].status == "ok"


@pytest.mark.parametrize(
    ("tokens", "why"),
    [
        (Seq([wix_tokens("test-instance-1"), wix_tokens("test-instance-2")]), "a second time"),
        (wix_tokens("test-instance-1"), "gave the same token"),
        (Seq([wix_tokens("test-instance-1"), wix_tokens(stores=False)]), "no Wix Stores app"),
    ],
)
def test_page_one_rejected_after_a_refresh_is_an_api_failure(tokens, why):
    catalog = Catalog({0: page(3)}, expired={"test-instance-1", "test-instance-2"})
    items, result, fetcher, _ = scrape_wix(catalog, tokens=tokens)
    assert fetcher.count(TOKENS) == 2
    assert items == []
    store = result.stores[0]
    assert store.status == "error"  # never empty
    assert "token rejected (HTTP 401)" in store.errors[0]
    assert why in store.errors[0]


@pytest.mark.parametrize(
    "answer",
    [(429, ""), (429, "<html></html>", CHALLENGE), (430, "")],
    ids=["429", "429-challenge", "430"],
)
def test_rate_limited_token_doesnt_fall_back(answer):
    _, result, fetcher, _ = scrape_wix({0: page(1)}, tokens=answer, retries=0)
    assert result.stores[0].status == "rate_limited"
    assert posts(fetcher) == []
    assert fetcher.count(PRODUCTS_SITEMAP) == fetcher.count(SITEMAP) == 0


@pytest.mark.parametrize("status", [429, 430])
def test_rate_limited_token_refresh_doesnt_fall_back(status):
    catalog = Catalog({0: page(3)}, expired={"test-instance-1"})
    tokens = Seq([wix_tokens("test-instance-1"), (status, "")])
    items, result, fetcher, _ = scrape_wix(catalog, tokens=tokens, retries=0)
    assert fetcher.count(TOKENS) == 2
    assert items == []
    assert result.stores[0].status == "rate_limited"
    assert fetcher.count(PRODUCTS_SITEMAP) == fetcher.count(SITEMAP) == 0


@pytest.mark.parametrize("status", [429, 430])
def test_rate_limited_first_page_doesnt_fall_back(status):
    _, result, fetcher, _ = scrape_wix({0: (status, "")}, retries=0)
    assert result.stores[0].status == "rate_limited"
    assert len(posts(fetcher)) == 1
    assert fetcher.count(PRODUCTS_SITEMAP) == fetcher.count(SITEMAP) == 0


REFUSALS = pytest.mark.parametrize(
    "answer",
    [(403, ""), (403, "<html></html>", CHALLENGE), (503, "<html></html>", CHALLENGE)],
    ids=["403", "403-challenge", "503-challenge"],
)


@REFUSALS
def test_refused_token_reads_the_product_pages(answer):
    items, result, fetcher, _ = scrape_wix({0: page(1)}, tokens=answer, routes=pages())
    assert fetcher.count(TOKENS) == 1
    assert posts(fetcher) == []
    assert [i["name"] for i in items] == ["Tee", "Mug", "Cap"]
    assert {i["platform"] for i in items} == {"wix"}
    assert {i["source"] for i in items} == {"product_page"}
    store = result.stores[0]
    assert store.status == "ok"
    assert store.products_from == "product pages"
    assert store.identity_changes == 0
    assert (store.challenge is not None) == (len(answer) == 3)


@REFUSALS
def test_refused_first_page_reads_the_product_pages(answer):
    items, result, fetcher, _ = scrape_wix({0: answer}, routes=pages())
    assert len(posts(fetcher)) == 1
    assert fetcher.count(TOKENS) == 1
    assert {i["source"] for i in items} == {"product_page"}
    store = result.stores[0]
    assert store.status == "ok"
    assert store.products_from == "product pages"
    assert store.identity_changes == 0


@pytest.mark.parametrize(
    ("tokens", "pages_"),
    [((403, ""), {0: page(1)}), (None, {0: (403, "")}), ((403, "<html></html>", CHALLENGE), {})],
    ids=["token-403", "first-page-403", "token-403-challenge"],
)
def test_refusal_with_no_sitemap_is_forbidden(tokens, pages_, caplog):
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _, _ = scrape_wix(pages_, tokens=tokens)
    assert items == []
    store = result.stores[0]
    assert store.status == "forbidden"
    assert store.errors == []
    assert store.products_from is None
    assert "HTTP 403" in caplog.text
    assert "no sitemap answered 2xx: HTTP 404" in caplog.text


def test_503_challenge_with_no_sitemap_is_an_error():
    _, result, _, _ = scrape_wix({0: page(1)}, tokens=(503, "<html></html>", CHALLENGE))
    store = result.stores[0]
    assert store.status == "error"
    assert "HTTP 503 (a challenge)" in store.errors[0]
    assert "no sitemap answered 2xx: HTTP 404" in store.errors[0]
    assert store.challenge is not None


@pytest.mark.parametrize(
    ("tokens", "pages", "why"),
    [
        ((404, ""), {0: page(1)}, f"{TOKENS}: HTTP 404"),
        ((200, "<html></html>"), {0: page(1)}, "not JSON"),
        ({"visitorId": None}, {0: page(1)}, "no apps"),
        (None, {0: (404, "")}, "HTTP 404"),
        (None, {0: (500, "")}, "HTTP 500"),
        (None, {0: errors("Cannot query field")}, "Cannot query field"),
        (None, {0: (400, errors("Cannot query field"))}, "Cannot query field"),
        (None, {0: (200, "<html></html>")}, "not JSON"),
        (None, {0: {"data": {"catalog": None}}}, "no catalog products"),
    ],
)
def test_outright_api_failure_reads_the_product_pages(tokens, pages, why, caplog):
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _, _ = scrape_wix(pages, tokens=tokens, routes=globals()["pages"]())
    assert [i["name"] for i in items] == ["Tee", "Mug", "Cap"]
    assert {(i["platform"], i["source"]) for i in items} == {("wix", "product_page")}
    store = result.stores[0]
    assert store.status == "ok"
    assert store.complete
    assert store.products_from == "product pages"
    assert why in caplog.text


@pytest.mark.parametrize(
    ("tokens", "pages"),
    [
        ((404, ""), {0: page(1)}),
        (None, {0: errors("Cannot query field")}),
        (None, {0: (500, "")}),
    ],
    ids=["token-404", "graphql-errors", "500"],
)
def test_outright_api_failure_with_no_sitemap_is_an_error(tokens, pages):
    items, result, _, _ = scrape_wix(pages, tokens=tokens, retries=0)
    assert items == []
    store = result.stores[0]
    assert store.status == "error"
    assert "no product pages read (no sitemap answered 2xx: HTTP 404)" in store.errors[0]
    assert store.products_from is None


def test_failed_first_request_reads_the_product_pages():
    pages_ = {0: FetchConnectionError("connection reset")}
    items, result, _, _ = scrape_wix(pages_, retries=0, routes=pages())
    assert len(items) == 3
    assert result.stores[0].status == "ok"


def test_failed_first_request_with_no_sitemap_is_an_error():
    pages_ = {0: FetchConnectionError("connection reset")}
    _, result, _, _ = scrape_wix(pages_, retries=0)
    assert result.stores[0].status == "error"
    assert "request failed" in result.stores[0].errors[0]


def test_robots_disallowing_the_api_reads_the_product_pages():
    robots = (200, "User-agent: *\nDisallow: /_api/\n")
    routes = {f"{STORE}/robots.txt": robots, **pages()}
    items, result, fetcher, _ = scrape_wix({0: page(1)}, routes=routes)
    assert fetcher.count(TOKENS) == 0
    assert len(items) == 3
    assert result.stores[0].status == "ok"
    assert result.stores[0].products_from == "product pages"


@pytest.mark.parametrize(
    ("routes", "outcome"),
    [
        ({}, "no product pages read (no sitemap answered 2xx: HTTP 404)"),
        (
            {SITEMAP: (403, ""), f"{STORE}/sitemap_index.xml": (403, "")},
            "no product pages read (no sitemap answered 2xx: HTTP 403, HTTP 404)",
        ),
        (
            {
                f"{STORE}/robots.txt": (
                    200,
                    "User-agent: *\nDisallow: /sitemap\nDisallow: /xmlsitemap\n",
                )
            },
            "no product pages read (robots.txt disallows the sitemaps)",
        ),
        ({SITEMAP: urlset()}, "no product pages read (the sitemap lists no product page)"),
        (
            {SITEMAP: urlset(f"{STORE}/about")},
            "no product page (/product-page/<slug>) among the 1 pages listed",
        ),
        (
            pages(page=product_page({"@type": "WebPage"})),
            "no schema.org Product",
        ),
    ],
    ids=["404", "403", "robots", "empty-sitemap", "no-product-page", "no-product-data"],
)
def test_graphql_errors_with_no_pages_name_both_reasons(routes, outcome):
    items, result, _, _ = scrape_wix({0: errors("Cannot query field")}, routes=routes)
    assert items == []
    store = result.stores[0]
    assert store.status == "error"  # never empty
    assert "Cannot query field" in store.errors[0]
    assert outcome in store.errors[0]
    assert store.products_from is None


def test_no_item_reason_is_the_api_reason_before_the_pages(monkeypatch):
    seen = []
    read_pages = _wix.generic.read_pages

    async def spy_read_pages(ctx, *args, **kwargs):
        seen.append(ctx.no_item_reason)
        return await read_pages(ctx, *args, **kwargs)

    monkeypatch.setattr(_wix.generic, "read_pages", spy_read_pages)
    scrape_wix({0: errors("Cannot query field")}, routes=pages())
    assert len(seen) == 1
    assert seen[0].startswith(f"{API} offset 0")
    assert "Cannot query field" in seen[0]


def test_fallback_hint_does_not_name_products_json():
    routes = {**pages(), product_url("mug"): (500, "")}
    items, result, _, _ = scrape_wix({0: errors("Cannot query field")}, routes=routes, retries=0)
    assert len(items) == 2
    store = result.stores[0]
    assert store.status == "partial"
    assert store.products_from == "product pages"
    assert store.hint is None or "/products.json" not in store.hint


def test_graphql_errors_beside_products_keep_the_products(caplog):
    answer = errors("Internal server error", data=page(2)["data"])
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _, _ = scrape_wix({0: answer})
    assert len(items) == 2
    assert result.stores[0].status == "ok"
    assert "Internal server error" in caplog.text
    # An error without a path may have nulled any field
    assert result.stores[0].stop_note == (
        "1 catalog page answered with GraphQL errors, so some product fields are missing "
        f"(first on {API} offset 0: Internal server error)"
    )


def test_graphql_errors_on_a_field_other_than_page_url_are_noted():
    answer = {
        "errors": [
            {"message": "pageUrl failed", "path": ["catalog", "products", "list", 0, "pageUrl"]},
            {"message": "media failed", "path": ["catalog", "products", "list", 1, "media"]},
        ],
        **page(2),
    }
    items, result, _, _ = scrape_wix({0: answer})
    assert len(items) == 2
    [s] = result.stores
    assert (s.status, s.complete) == ("ok", True)
    assert s.stop_note == (
        "1 catalog page answered with GraphQL errors, so some product fields are missing "
        f"(first on {API} offset 0: media failed)"
    )


def test_graphql_errors_on_page_url_alone_are_not_noted(caplog):
    path = ["catalog", "products", "list", 0, "pageUrl"]
    answer = {"errors": [{"message": "pageUrl failed", "path": path}], **page(2)}
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _, _ = scrape_wix({0: answer})
    assert len(items) == 2
    [s] = result.stores
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)
    assert "pageUrl failed" in caplog.text


@pytest.mark.parametrize(
    "later",
    [(500, ""), (403, "<html></html>", CHALLENGE), (429, ""), errors("broken")],
    ids=["500", "challenge", "429", "graphql-errors"],
)
def test_failure_after_page_one_is_partial(later):
    _, result, _, catalog = scrape_wix({0: page(100, 0, 150), 100: later}, retries=0)
    assert catalog.offsets == [0, 100]
    assert result.stores[0].status == "partial"
    assert result.stores[0].stop_note.startswith(f"stopped at {API} offset 100: ")


def test_request_failure_after_page_one_is_noted():
    pages = {0: page(100, 0, 150), 100: FetchConnectionError("reset")}
    _, result, _, _ = scrape_wix(pages, retries=0)
    note = result.stores[0].stop_note
    assert note.startswith(f"stopped at {API} offset 100: request failed: ")


@pytest.mark.parametrize("later", [(418, ""), (400, {})], ids=["418", "400-without-errors"])
def test_unexpected_answer_after_page_one_is_an_error(later):
    items, result, _, catalog = scrape_wix({0: page(100, 0, 150), 100: later}, retries=0)
    assert catalog.offsets == [0, 100]
    assert len(items) == 100
    store = result.stores[0]
    assert store.status == "error"
    assert f"HTTP {later[0]}" in store.errors[0]


def test_repeated_page_stops():
    items, result, _, catalog = scrape_wix({0: page(100, 0, 10_000), 100: page(100, 0, 10_000)})
    assert catalog.offsets == [0, 100]
    assert len(items) == 100
    assert result.stores[0].status == "partial"
    assert result.stores[0].stop_note == (
        f"stopped at {API} offset 100: the page repeated earlier products"
    )


def test_empty_page_before_total_stops():
    items, result, _, _ = scrape_wix({0: page(100, 0, 150), 100: wix_page([], 150)})
    assert len(items) == 100
    assert result.stores[0].status == "partial"
    assert result.stores[0].stop_note == (
        f"stopped at {API} offset 100: an empty page before totalCount 150"
    )


@pytest.mark.parametrize(
    "routes",
    [
        {},
        {SITEMAP: urlset()},
        pages(slugs=[]),
        {
            SITEMAP: sitemapindex(PAGES_SITEMAP),
            PAGES_SITEMAP: urlset(f"{STORE}/", f"{STORE}/about", f"{STORE}/shop"),
        },
    ],
    ids=["no-sitemap", "empty", "no-locs", "pages-only"],
)
def test_empty_first_page_with_no_pages_is_empty(routes):
    items, result, _, _ = scrape_wix({0: wix_page([], 0)}, routes=routes)
    assert items == []
    store = result.stores[0]
    assert store.status == "empty"
    assert store.errors == []
    assert store.products_from is None


@pytest.mark.parametrize("answer", [wix_page([], 0), wix_page([], 5)], ids=["total-0", "list"])
def test_empty_first_page_reads_the_product_pages(answer, caplog):
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _, _ = scrape_wix({0: answer}, routes=pages())
    assert len(items) == 3
    assert {i["source"] for i in items} == {"product_page"}
    assert result.stores[0].status == "ok"
    assert "the catalog API listed no products" in caplog.text


def test_empty_first_page_with_field_errors_reads_the_product_pages_without_a_note():
    error = {"message": "media failed", "path": ["catalog", "products", "list", 0, "media"]}
    answer = {"errors": [error], **wix_page([], 0)}
    items, result, _, _ = scrape_wix({0: answer}, routes=pages())
    assert len(items) == 3
    [s] = result.stores
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)


def test_empty_first_page_then_a_page_without_a_product_is_an_error():
    routes = pages(page=product_page({"@type": "WebPage"}))
    _, result, _, _ = scrape_wix({0: wix_page([], 0)}, routes=routes)
    store = result.stores[0]
    assert store.status == "error"
    assert "the catalog API listed no products" in store.errors[0]


def test_item_limit_sends_one_post():
    _, result, fetcher, _ = scrape_wix(
        {0: page(100, 0, 150), 100: page(50, 100, 150)}, max_items_per_store=1
    )
    assert len(posts(fetcher)) == 1
    assert result.stores[0].items == 1


def test_unified_rows_decode_variants(tmp_path):
    options = [
        {"id": "opt-size", "title": "Size", "selections": [{"id": 1, "value": "S"}]},
        {"id": "opt-color", "title": "Color", "selections": [{"id": 2, "value": "Red"}]},
    ]
    variant = {
        "id": "v1",
        "optionsSelections": [2, 1],
        "sku": "TEE-S-RED",
        "price": 12.0,
        "comparePrice": 15.0,
        "inventory": {"status": "in_stock", "quantity": 0},
    }
    tee = wix_product(0, options=options, productItems=[variant], discountedPrice=8.0)
    items, _, _, _ = scrape_wix({0: wix_page([tee, wix_product(1, discountedPrice=8.0)], 2)})
    path = tmp_path / "out.csv"
    spy.write_items(items, path)
    tee_row, plain_row = list(csv.DictReader(path.open(newline="", encoding="utf-8")))
    assert (tee_row["platform"], tee_row["source"], tee_row["handle"]) == (
        "wix",
        "catalog_api",
        "product-0",
    )
    assert (tee_row["variant_id"], tee_row["sku"], tee_row["variant_title"]) == (
        "v1",
        "TEE-S-RED",
        "S / Red",
    )
    assert (tee_row["option1"], tee_row["option2"], tee_row["options"]) == (
        "S",
        "Red",
        "Size, Color",
    )
    assert (tee_row["price"], tee_row["compare_at_price"], tee_row["available"]) == (
        "12.0",
        "15.0",
        "true",
    )
    assert (plain_row["sku"], plain_row["price"], plain_row["currency"]) == ("SKU1", "8.0", "USD")
    assert plain_row["image_url"] == "https://static.wixstatic.com/media/image-1.jpg"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"{STORE}/product-page/tee", True),
        (f"{STORE}/fr/product-page/tee", True),
        (f"{STORE}/product-page", False),
        (f"{STORE}/shop/tee", False),
        (f"{STORE}/a/b/product-page/tee", False),
    ],
)
def test_is_product_url(url, expected):
    assert _wix.is_product_url(url) is expected


def categories(names, start=0, total=None):
    """A ``catalog.categories`` answer naming ``cat-<i>`` from ``start``."""
    listed = [{"id": f"cat-{i}", "name": n} for i, n in enumerate(names, start)]
    total = len(listed) + start if total is None else total
    return {"data": {"catalog": {"categories": {"totalCount": total, "list": listed}}}}


def test_collections_add_category_names():
    catalog = Catalog(
        {0: wix_page([wix_product(0, categoryIds=["cat-1", "cat-0", "cat-gone"])], 1)},
        categories={0: categories(["All Products", "Shirts"])},
    )
    items, result, fetcher, _ = scrape_wix(catalog, collections=True)
    assert catalog.category_offsets == [0]
    assert items[0]["categories"] == ["Shirts", "All Products"]
    assert result.stores[0].status == "ok"
    # Categories first, sent like a products request
    first = posts(fetcher)[0]
    assert json.loads(first.body) == {
        "query": _CATEGORIES_QUERY,
        "variables": {"offset": 0, "limit": PAGE_SIZE},
        "source": "WixStoresWebClient",
    }
    assert first.headers["Authorization"] == "test-instance-1"


def test_categories_are_paged():
    names = [f"Category {i}" for i in range(PAGE_SIZE)]
    catalog = Catalog(
        {0: wix_page([wix_product(0, categoryIds=["cat-100"])], 1)},
        categories={0: categories(names, 0, 101), 100: categories(["Last"], 100, 101)},
    )
    items, _, _, _ = scrape_wix(catalog, collections=True)
    assert catalog.category_offsets == [0, 100]
    assert items[0]["categories"] == ["Last"]


def test_without_collections_no_categories_are_read():
    catalog = Catalog({0: wix_page([wix_product(0, categoryIds=["cat-0"])], 1)})
    items, _, fetcher, _ = scrape_wix(catalog)
    assert catalog.category_offsets == []
    assert len(posts(fetcher)) == 1
    assert "categories" not in items[0]


@pytest.mark.parametrize(
    "answer", [(500, ""), errors("Cannot query field"), (403, ""), {"data": {"catalog": None}}]
)
def test_failed_categories_leave_the_products_without_them(answer, caplog):
    catalog = Catalog({0: page(2)}, categories={0: answer})
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _, _ = scrape_wix(catalog, collections=True)
    assert len(items) == 2
    assert all("categories" not in i for i in items)
    assert result.stores[0].status == "ok"
    assert "no category names" in caplog.text


# A homepage with a Wix marker, so platform="auto" detects Wix
WIX_HOME = {f"{STORE}/": (200, '<script src="https://static.parastorage.com/a.js"></script>')}


def test_auto_reads_collections_on_wix_without_a_warning(caplog):
    catalog = Catalog(
        {0: wix_page([wix_product(0, categoryIds=["cat-0"])], 1)},
        categories={0: categories(["Shirts"])},
    )
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _, _ = scrape_wix(
            catalog, routes=WIX_HOME, platform="auto", collections=True
        )
    assert result.stores[0].detection == "detected"
    assert items[0]["categories"] == ["Shirts"]
    assert "no effect" not in caplog.text


def test_auto_still_warns_about_no_products_on_wix(caplog):
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, _, _, _ = scrape_wix({0: page(1)}, routes=WIX_HOME, platform="auto", products=False)
    assert len(items) == 1
    assert "detected as Wix, where products=False has no effect" in caplog.text
