"""Wix adapter flows through spy.scrape with a FakeFetcher."""

import json
import logging
from pathlib import Path

import pytest

import shopify_spy as spy
from shopify_spy import _wix
from shopify_spy._config import Platform
from shopify_spy._fetch import FetchConnectionError, Seq
from shopify_spy._runner import ADAPTERS
from shopify_spy._wix import _QUERY, API_PATH, CATALOG, PAGE_SIZE, TOKEN, TOKENS_PATH
from tests.flow_support import STORE, redirect, scrape, wix_page, wix_product, wix_tokens

TOKENS = f"{STORE}{TOKENS_PATH}"
API = f"{STORE}{API_PATH}"
CHALLENGE = {"cf-mitigated": "challenge"}


def page(n, start=0, total=None):
    return wix_page([wix_product(i) for i in range(start, start + n)], total or start + n)


def errors(*messages, data=None):
    return {"errors": [{"message": m} for m in messages], **({"data": data} if data else {})}


REJECTED = (401, errors("token expired"))


class Catalog:
    """The catalog route: answers by the ``offset`` variable, each a spec or a Seq.

    An ``expired`` instance gets ``REJECTED`` whatever the offset.
    """

    def __init__(self, pages, expired=()):
        self.pages = pages
        self.expired = set(expired)
        self.sent = []  # (instance, variables) per request
        self.bodies = []
        self.served: dict = {}

    def __call__(self, request):
        body = json.loads(request.body)
        instance = request.headers.get("Authorization")
        offset = body["variables"]["offset"]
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
    items, result, fetcher = scrape(all_routes, platform="wix", **options)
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
    [(429, ""), (429, "<html></html>", CHALLENGE)],
    ids=["429", "429-challenge"],
)
def test_token_429_is_rate_limited(answer):
    _, result, fetcher, _ = scrape_wix({0: page(1)}, tokens=answer, retries=0)
    assert result.stores[0].status == "rate_limited"
    assert posts(fetcher) == []


def test_first_page_429_is_rate_limited():
    _, result, fetcher, _ = scrape_wix({0: (429, "")}, retries=0)
    assert result.stores[0].status == "rate_limited"
    assert len(posts(fetcher)) == 1


@pytest.mark.parametrize(
    "answer",
    [(403, ""), (403, "<html></html>", CHALLENGE), (503, "<html></html>", CHALLENGE)],
    ids=["403", "403-challenge", "503-challenge"],
)
def test_refused_token_is_not_repeated(answer):
    _, result, fetcher, _ = scrape_wix({0: page(1)}, tokens=answer)
    assert fetcher.count(TOKENS) == 1
    assert posts(fetcher) == []
    store = result.stores[0]
    assert store.status in ("forbidden", "unavailable")
    assert store.identity_changes == 0


def test_refused_first_page_is_not_repeated():
    _, result, fetcher, _ = scrape_wix({0: (403, "")})
    assert len(posts(fetcher)) == 1
    assert fetcher.count(TOKENS) == 1
    store = result.stores[0]
    assert store.status == "forbidden"
    assert store.identity_changes == 0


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
def test_outright_api_failure_ends_the_store(tokens, pages, why):
    items, result, _, _ = scrape_wix(pages, tokens=tokens)
    assert items == []
    store = result.stores[0]
    assert store.status == "error"
    assert why in store.errors[0]


def test_failed_first_request_ends_the_store():
    pages = {0: FetchConnectionError("connection reset")}
    _, result, _, _ = scrape_wix(pages, retries=0)
    assert result.stores[0].status == "error"
    assert "request failed" in result.stores[0].errors[0]


def test_robots_disallowing_the_api_ends_the_store():
    robots = (200, "User-agent: *\nDisallow: /_api/\n")
    _, result, fetcher, _ = scrape_wix({0: page(1)}, routes={f"{STORE}/robots.txt": robots})
    assert result.stores[0].status == "error"
    assert "robots.txt" in result.stores[0].errors[0]
    assert fetcher.count(TOKENS) == 0


def test_graphql_errors_beside_products_keep_the_products(caplog):
    answer = errors("Internal server error", data=page(2)["data"])
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _, _ = scrape_wix({0: answer})
    assert len(items) == 2
    assert result.stores[0].status == "ok"
    assert "Internal server error" in caplog.text


@pytest.mark.parametrize(
    "later",
    [(500, ""), (403, "<html></html>", CHALLENGE), (429, ""), errors("broken")],
    ids=["500", "challenge", "429", "graphql-errors"],
)
def test_failure_after_page_one_is_partial(later):
    _, result, _, catalog = scrape_wix({0: page(100, 0, 150), 100: later}, retries=0)
    assert catalog.offsets == [0, 100]
    assert result.stores[0].status == "partial"


def test_repeated_page_stops():
    items, result, _, catalog = scrape_wix({0: page(100, 0, 10_000), 100: page(100, 0, 10_000)})
    assert catalog.offsets == [0, 100]
    assert len(items) == 100
    assert result.stores[0].status == "partial"


def test_empty_page_before_total_stops():
    items, result, _, _ = scrape_wix({0: page(100, 0, 150), 100: wix_page([], 150)})
    assert len(items) == 100
    assert result.stores[0].status == "partial"


def test_empty_first_page_is_empty():
    items, result, _, _ = scrape_wix({0: wix_page([], 0)})
    assert items == []
    assert result.stores[0].status == "empty"


def test_item_limit_sends_one_post():
    _, result, fetcher, _ = scrape_wix(
        {0: page(100, 0, 150), 100: page(50, 100, 150)}, max_items_per_store=1
    )
    assert len(posts(fetcher)) == 1
    assert result.stores[0].items == 1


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
