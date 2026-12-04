"""Magento adapter flows through spy.scrape with a FakeFetcher."""

import logging
import urllib.parse

import pytest

from shopify_spy import _generic as generic
from shopify_spy._fetch import FetchConnectionError
from tests.flow_support import (
    STORE,
    magento_count_url,
    magento_url,
    product_page,
    redirect,
    requested,
    scrape,
    sitemapindex,
    urlset,
)


def mg_product(i, **extra):
    return {
        "__typename": "SimpleProduct",
        "uid": f"uid{i}",
        "sku": f"SKU{i}",
        "name": f"Product {i}",
        "url_key": f"p{i}",
        "url_suffix": ".html",
        "media_gallery": [
            {"url": f"https://cdn.test/{i}-b.jpg", "position": 2, "disabled": False},
            {"url": f"https://cdn.test/{i}-x.jpg", "position": 0, "disabled": True},
            {"url": f"https://cdn.test/{i}-a.jpg", "position": 1, "disabled": False},
        ],
        **extra,
    }


def answer(items, total, errors=None):
    body = {"data": {"products": {"total_count": total, "items": items}}}
    return body | ({"errors": errors} if errors else {})


def page(n, start=0, total=None):
    items = [mg_product(i) for i in range(start, start + n)]
    return answer(items, start + n if total is None else total)


def errors(*messages):
    return {"errors": [{"message": m} for m in messages]}


ENDPOINT = f"{STORE}/graphql"


def scrape_mg(routes, **options):
    return scrape(routes, platform="magento", **options)


def test_pages_until_total_count():
    routes = {
        magento_url(1): page(100, 0, 205),
        magento_url(2): page(100, 100, 205),
        magento_url(3): page(5, 200, 205),
    }
    items, result, fetcher = scrape_mg(routes)
    assert len(items) == 205
    assert requested(fetcher) == [
        magento_url(1),
        magento_url(2),
        magento_url(3),
        magento_count_url(),
    ]
    assert fetcher.count(magento_url(4)) == 0
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_empty_page_ends_paging():
    routes = {magento_url(1): page(100, 0, 500), magento_url(2): answer([], 500)}
    items, result, fetcher = scrape_mg(routes)
    assert len(items) == 100
    assert fetcher.count(magento_url(3)) == 0
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_item_shape_without_images():
    items, _, _ = scrape_mg({magento_url(1): answer([mg_product(0)], 1)})
    assert items == [
        {
            **mg_product(0),
            "store": "shop.test",
            "platform": "magento",
            "html_url": f"{STORE}/p0.html",
            "image_urls": [],
        }
    ]


def test_item_image_urls_by_position(tmp_path):
    routes = {magento_url(1): answer([mg_product(0)], 1)}
    items, _, _ = scrape_mg(routes, images=True, images_dir=tmp_path)
    assert items[0]["image_urls"] == ["https://cdn.test/0-a.jpg", "https://cdn.test/0-b.jpg"]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"url_key": None}, None),
        ({"url_key": ""}, None),
        ({"url_suffix": None}, f"{STORE}/p0"),
    ],
)
def test_html_url(fields, expected):
    items, _, _ = scrape_mg({magento_url(1): answer([mg_product(0, **fields)], 1)})
    assert items[0]["html_url"] == expected


def test_html_url_follows_a_redirect():
    other = "https://www.shop.test"
    routes = {
        magento_url(1): redirect(magento_url(1, store=other)),
        magento_url(1, store=other): page(100, 0, 101),
        magento_url(2, store=other): page(1, 100, 101),
    }
    items, result, fetcher = scrape_mg(routes)
    assert [i["html_url"] for i in items[99:]] == [f"{other}/p99.html", f"{other}/p100.html"]
    assert items[0]["store"] == "www.shop.test"
    assert fetcher.count(magento_url(2)) == 0
    assert result.stores[0].complete


@pytest.mark.parametrize(
    ("message", "size"),
    [
        ("Maximum pageSize is 30", 30),
        ("pageSize is too large", 50),
        ("page size 500", 50),
        ("pageSize value 100 must be less than or equal to 30", 30),
    ],
    ids=["named", "halved", "named_larger", "named_beside_requested"],
)
def test_page_size_error_on_first_page_shrinks_the_page_size(message, size):
    routes = {
        magento_url(1): errors(message),
        magento_url(1, size): page(size, 0, size + 2),
        magento_url(2, size): page(2, size, size + 2),
    }
    items, result, fetcher = scrape_mg(routes)
    assert len(items) == size + 2
    assert fetcher.count(magento_url(2, size)) == 1
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_page_size_error_in_a_500_json_body_shrinks_the_page_size():
    routes = {
        magento_url(1): (500, errors("pageSize must be at most 10")),
        magento_url(1, 10): page(3, 0, 3),
    }
    items, result, _ = scrape_mg(routes)
    assert len(items) == 3
    assert result.stores[0].status == "ok"


def test_page_size_error_on_a_later_page_does_not_shrink():
    routes = {magento_url(1): page(100, 0, 300), magento_url(2): errors("Maximum pageSize is 30")}
    items, result, fetcher = scrape_mg(routes)
    assert len(items) == 100
    assert all("pageSize%3A+100" in url for url in requested(fetcher))
    assert result.stores[0].status == "partial"
    assert not result.stores[0].complete


def test_past_the_end_error_finishes():
    message = "currentPage value 2 specified is greater than the 1 page(s) available."
    routes = {magento_url(1): page(100, 0, 150), magento_url(2): errors(message)}
    items, result, _ = scrape_mg(routes)
    assert len(items) == 100
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


@pytest.mark.parametrize(
    ("spec", "reason"),
    [
        (errors("Field 'uid' is not defined"), "Field 'uid' is not defined"),
        ((200, "<html>maintenance</html>"), "not JSON"),
        ({"data": {"products": None}}, "no products in the answer"),
        ((500, errors("Internal server error")), "Internal server error"),
        ((400, errors("Max Aliases in query should be 10")), "Max Aliases"),
    ],
    ids=["errors_only", "non_json", "no_products", "500_json_errors", "400_json_errors"],
)
def test_first_page_without_products_is_an_error(spec, reason):
    items, result, _ = scrape_mg({magento_url(1): spec})
    assert items == []
    store = result.stores[0]
    assert store.status == "error"
    assert reason in store.errors[-1]
    assert store.hint is None
    assert "query=" not in store.errors[-1]


def test_errors_only_with_wordpress_gives_the_woocommerce_hint():
    routes = {
        magento_url(1): errors("Cannot query field products"),
        f"{STORE}/wp-json/": {"namespaces": ["wp/v2"]},
    }
    _, result, _ = scrape_mg(routes)
    store = result.stores[0]
    assert store.status == "error"
    assert store.hint == "looks like WooCommerce; use the woocommerce platform"


@pytest.mark.parametrize(
    "spec",
    [errors("Something broke"), (200, "<html>"), (500, errors("Internal server error"))],
    ids=["errors_only", "non_json", "500_json_errors"],
)
def test_later_page_without_products_is_partial(spec, caplog):
    routes = {magento_url(1): page(100, 0, 300), magento_url(2): spec}
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, fetcher = scrape_mg(routes)
    assert len(items) == 100
    assert fetcher.count(magento_url(3)) == 0
    assert result.stores[0].status == "partial"
    assert "Magento GraphQL failed" in caplog.text
    assert result.stores[0].stop_note.startswith(f"filter listing stopped at {ENDPOINT} page 2: ")


def test_errors_alongside_items_are_logged(caplog):
    body = answer([mg_product(0)], 1, errors=[{"message": "Could not resolve image"}])
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _ = scrape_mg({magento_url(1): body})
    assert len(items) == 1
    assert result.stores[0].status == "ok"
    assert "Could not resolve image" in caplog.text
    assert result.stores[0].stop_note == (
        "1 listing page answered with GraphQL errors, so some product fields are missing "
        f"(first on {ENDPOINT} page 1: Could not resolve image)"
    )


@pytest.mark.parametrize(
    ("probe", "hint"),
    [
        ({"/products.json": {"products": [{"id": 1}]}}, "shopify"),
        ({"/wp-json/": {"namespaces": ["wc/store/v1"]}}, "woocommerce"),
        ({}, None),
    ],
    ids=["shopify", "woocommerce", "neither"],
)
def test_404_on_first_page(probe, hint):
    routes = {magento_url(1): (404, "")} | {f"{STORE}{p}": spec for p, spec in probe.items()}
    items, result, _ = scrape_mg(routes)
    assert items == []
    store = result.stores[0]
    assert store.status == "not_found"
    assert store.suggested_platform == hint


@pytest.mark.parametrize(
    ("status", "expected"),
    [(403, "forbidden"), (429, "rate_limited"), (503, "unavailable")],
)
def test_http_failure_on_first_page(status, expected):
    items, result, _ = scrape_mg({magento_url(1): (status, "")}, retries=0)
    assert items == []
    assert result.stores[0].status == expected


def test_connection_failure_on_first_page():
    items, result, _ = scrape_mg({magento_url(1): FetchConnectionError("reset")}, retries=0)
    assert items == []
    assert result.stores[0].status == "no_response"


@pytest.mark.parametrize(
    "failure",
    [FetchConnectionError("reset"), (503, ""), (404, "")],
    ids=["transport", "unavailable", "not_found"],
)
def test_failure_on_a_later_page_is_partial(failure):
    routes = {magento_url(1): page(100, 0, 300), magento_url(2): failure}
    items, result, fetcher = scrape_mg(routes, retries=0)
    assert len(items) == 100
    assert fetcher.count(magento_url(3)) == 0
    assert result.stores[0].status == "partial"
    assert not result.stores[0].complete
    note = result.stores[0].stop_note
    assert note.startswith(f"filter listing stopped at {ENDPOINT} page 2: ")
    assert ("request failed" if isinstance(failure, Exception) else "HTTP ") in note


def test_robots_txt_on_a_later_page_is_noted():
    routes = {
        f"{STORE}/robots.txt": (200, "User-agent: *\nDisallow: /*2%29"),
        magento_url(1): page(100, 0, 300),
        magento_url(2): page(100, 100, 300),
    }
    items, result, _ = scrape_mg(routes)
    assert len(items) == 100
    note = result.stores[0].stop_note
    assert note == f"filter listing stopped at {ENDPOINT} page 2: blocked by robots.txt"


def test_a_later_page_redirecting_to_an_earlier_one_is_noted():
    routes = {magento_url(1): page(100, 0, 300), magento_url(2): redirect(magento_url(1))}
    items, result, _ = scrape_mg(routes)
    assert len(items) == 100
    note = result.stores[0].stop_note
    reason = "redirected to a page already fetched"
    assert note == f"filter listing stopped at {ENDPOINT} page 2: {reason}"


def test_robots_txt_blocks_graphql():
    routes = {
        f"{STORE}/robots.txt": (200, "User-agent: *\nDisallow: /graphql"),
        magento_url(1): page(3),
    }
    items, result, fetcher = scrape_mg(routes)
    assert items == []
    assert fetcher.count(magento_url(1)) == 0
    assert result.stores[0].status == "robots_blocked"
    assert not result.stores[0].query_disallowed
    assert result.stores[0].hint is None


def test_robots_txt_blocking_query_strings_gets_a_hint():
    routes = {
        f"{STORE}/robots.txt": (200, "User-agent: *\nDisallow: /*?"),
        magento_url(1): page(3),
    }
    items, result, fetcher = scrape_mg(routes)
    store = result.stores[0]
    assert items == []
    assert fetcher.count(magento_url(1)) == 0
    assert store.status == "robots_blocked"
    assert store.query_disallowed
    assert "disallows URLs with query strings" in store.hint


def test_query_string_rule_ignored_with_robots_off():
    routes = {
        f"{STORE}/robots.txt": (200, "User-agent: *\nDisallow: /*?"),
        magento_url(1): page(3),
    }
    items, result, _ = scrape_mg(routes, respect_robots_txt=False)
    assert len(items) == 3
    assert not result.stores[0].query_disallowed


def test_repeated_page_stops(caplog):
    routes = {magento_url(1): page(100, 0, 300), magento_url(2): page(100, 0, 300)}
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, fetcher = scrape_mg(routes)
    assert len(items) == 100
    assert fetcher.count(magento_url(3)) == 0
    assert result.stores[0].status == "partial"
    assert "repeated" in caplog.text
    assert result.stores[0].stop_note == (
        f"filter listing stopped at {ENDPOINT} page 2: the page repeated earlier products"
    )


def test_shortfall_without_repeats_stays_ok(caplog):
    routes = {magento_url(1): page(100, 0, 250), magento_url(2): answer([], 250)}
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _ = scrape_mg(routes)
    assert len(items) == 100
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete
    assert "100 products, fewer than total_count 250" in caplog.text
    assert result.stores[0].stop_note is None


def test_shortfall_with_a_repeat_is_partial(caplog):
    # Page 2 repeats one product from page 1: the order shifted, so one was missed
    second = answer([mg_product(99)] + [mg_product(i) for i in range(100, 199)], 200)
    routes = {magento_url(1): page(100, 0, 200), magento_url(2): second}
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _ = scrape_mg(routes)
    assert len(items) == 199
    assert len({i["uid"] for i in items}) == 199
    assert result.stores[0].status == "partial"
    assert not result.stores[0].complete
    assert "199 products, fewer than total_count 200" in caplog.text
    assert result.stores[0].stop_note == (
        f"filter listing stopped at {ENDPOINT} page 2: 199 products, fewer than "
        "total_count 200, and some repeated, so the page order shifted"
    )


def test_limit_stops_exactly():
    routes = {magento_url(1): page(100, 0, 300), magento_url(2): page(100, 100, 300)}
    items, result, fetcher = scrape_mg(routes, max_items_per_store=150)
    assert len(items) == 150
    assert fetcher.count(magento_url(3)) == 0
    assert result.stores[0].finish_reason == "item_limit"


def test_first_page_of_errors_and_null_items_is_an_error():
    body = answer([None, None], 40, errors=[{"message": "Internal server error"}])
    items, result, _ = scrape_mg({magento_url(1): body})
    assert items == []
    assert result.stores[0].status == "error"
    assert "Internal server error" in result.stores[0].errors[-1]


@pytest.mark.parametrize("retry", [(429, ""), FetchConnectionError("reset")], ids=["429", "failed"])
def test_failed_page_size_retry_is_an_error(retry):
    routes = {magento_url(1): errors("Maximum pageSize is 30"), magento_url(1, 30): retry}
    items, result, _ = scrape_mg(routes, retries=0)
    assert items == []
    assert result.stores[0].status == "error"
    assert "after a page-size retry" in result.stores[0].errors[-1]


def paged(items, total, page_size, current, total_pages):
    body = answer(items, total)
    info = {"current_page": current, "page_size": page_size, "total_pages": total_pages}
    body["data"]["products"]["page_info"] = info
    return body


def test_a_smaller_effective_page_size_drives_paging():
    routes = {
        magento_url(1): paged([mg_product(1)], 2, 1, 1, 2),
        magento_url(2, 1): paged([mg_product(2)], 2, 1, 2, 2),
    }
    items, result, fetcher = scrape_mg(routes)
    assert [i["sku"] for i in items] == ["SKU1", "SKU2"]
    assert requested(fetcher) == [magento_url(1), magento_url(2, 1), magento_count_url()]
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_total_pages_ends_paging():
    routes = {
        magento_url(1): paged([mg_product(i) for i in range(100)], 500, 100, 1, 2),
        magento_url(2): paged([mg_product(i) for i in range(100, 150)], 500, 100, 2, 2),
    }
    items, result, fetcher = scrape_mg(routes)
    assert len(items) == 150
    assert fetcher.count(magento_url(3)) == 0
    assert result.stores[0].complete


def test_a_null_item_with_an_error_is_partial(caplog):
    error = {"message": "Internal server error", "path": ["products", "items", 1]}
    routes = {magento_url(1): answer([mg_product(1), None], 2, errors=[error])}
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _ = scrape_mg(routes)
    assert [i["sku"] for i in items] == ["SKU1"]
    assert result.stores[0].status == "partial"
    assert not result.stores[0].complete
    assert result.stores[0].stop_note == (
        f"1 product failed to resolve (first on {ENDPOINT} page 1: Internal server error)"
    )


def test_null_items_on_later_pages_add_up():
    error = {"message": "Internal server error", "path": ["products", "items", 35, "price_range"]}
    second = [*(mg_product(i) for i in range(100, 135)), None, mg_product(136)]
    third = [None, mg_product(201)]
    later = {"message": "Other", "path": ["products", "items", 0]}
    routes = {
        magento_url(1): page(100, 0, 202),
        magento_url(2): answer(second, 202, errors=[error]),
        magento_url(3): answer(third, 202, errors=[later]),
    }
    items, result, _ = scrape_mg(routes)
    assert len(items) == 137
    [s] = result.stores
    assert (s.status, s.complete) == ("partial", False)
    assert s.stop_note == (
        f"2 products failed to resolve (first on {ENDPOINT} page 2: Internal server error)"
    )


def test_a_null_item_without_an_error_stays_complete():
    other = {"message": "Could not resolve image", "path": ["products", "items", 0, "image"]}
    routes = {magento_url(1): answer([mg_product(1), None], 2, errors=[other])}
    items, result, _ = scrape_mg(routes)
    assert [i["sku"] for i in items] == ["SKU1"]
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_a_null_item_stays_partial_when_the_next_page_is_past_the_end():
    # total_count counts hidden products, so a second page is asked for
    error = {"message": "Internal server error", "path": ["products", "items", 99]}
    message = "currentPage value 2 specified is greater than the 1 page(s) available."
    items_ = [*(mg_product(i) for i in range(99)), None]
    routes = {magento_url(1): answer(items_, 150, errors=[error]), magento_url(2): errors(message)}
    items, result, _ = scrape_mg(routes)
    assert len(items) == 99
    assert result.stores[0].status == "partial"
    assert not result.stores[0].complete


SITEMAP = f"{STORE}/sitemap.xml"
SLUGS = ["tee", "mug"]
REJECTED_FILTER = "Field filter is not supported"


def page_url(slug):
    return f"{STORE}/{slug}.html"


def node(slug):
    return {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": slug.title(),
        "sku": slug.upper(),
        "offers": {"@type": "Offer", "price": "20.00", "priceCurrency": "EUR"},
    }


def pages(slugs=SLUGS, page=None):
    """A sitemap listing a product page per slug (``page`` overrides each)."""
    routes = {SITEMAP: urlset(*map(page_url, slugs))}
    for slug in slugs:
        routes[page_url(slug)] = page or product_page(node(slug))
    return routes


def search_url(page, page_size=100):
    return magento_url(page, page_size, listing="search")


def test_get_api_url_pages_the_catalog_listing():
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(magento_url(1)).query)["query"][0]
    assert "products(filter: {}, pageSize: 100, currentPage: 1)" in query
    assert "search:" not in query


@pytest.mark.parametrize("status", [404, 410])
def test_missing_graphql_reads_product_pages(status):
    items, result, _ = scrape_mg({magento_url(1): (status, "")} | pages())
    assert sorted(i["name"] for i in items) == ["Mug", "Tee"]
    assert {(i["platform"], i["source"]) for i in items} == {("magento", "product_page")}
    store = result.stores[0]
    assert store.status == "ok"
    assert store.products_from == "product pages"
    assert store.hint == "products came from product pages, not the storefront GraphQL API"


@pytest.mark.parametrize(
    ("rule", "query_disallowed"),
    [("/*?", True), ("/graphql", False)],
    ids=["query_strings", "graphql"],
)
def test_robots_txt_rule_reads_product_pages(rule, query_disallowed):
    routes = {f"{STORE}/robots.txt": (200, f"User-agent: *\nDisallow: {rule}")} | pages()
    items, result, fetcher = scrape_mg(routes)
    assert len(items) == 2
    assert not any("/graphql" in url for url in requested(fetcher))
    store = result.stores[0]
    assert store.status == "ok"
    assert store.products_from == "product pages"
    assert store.query_disallowed is query_disallowed


@pytest.mark.parametrize(
    "spec",
    [
        errors("The GraphQL module is disabled"),
        (500, errors("Query is too complex")),
        (400, errors("Max Aliases in query should be 10")),
    ],
    ids=["errors_only", "500_json_errors", "400_json_errors"],
)
def test_graphql_error_reads_product_pages(spec):
    items, result, fetcher = scrape_mg({magento_url(1): spec} | pages())
    assert len(items) == 2
    assert fetcher.count(search_url(1)) == 1
    assert result.stores[0].status == "ok"
    assert result.stores[0].products_from == "product pages"


@pytest.mark.parametrize(
    ("spec", "reason"),
    [
        ((200, "<html>maintenance</html>"), "not JSON"),
        ({"data": {"products": None}}, "no products in the answer"),
    ],
    ids=["non_json", "no_products"],
)
def test_answer_that_is_not_graphql_reads_no_pages(spec, reason):
    items, result, fetcher = scrape_mg({magento_url(1): spec} | pages())
    assert items == []
    assert fetcher.count(search_url(1)) == 0
    assert fetcher.count(SITEMAP) == 0
    assert result.stores[0].status == "error"
    assert reason in result.stores[0].errors[-1]


def test_graphql_error_on_a_shopify_store_reads_no_pages():
    routes = {
        magento_url(1): errors("Cannot query field products"),
        f"{STORE}/products.json": {"products": [{"id": 1}]},
    } | pages()
    items, result, fetcher = scrape_mg(routes)
    assert items == []
    store = result.stores[0]
    assert store.status == "error"
    assert store.suggested_platform == "shopify"
    assert fetcher.count(SITEMAP) == 0


def test_404_without_a_sitemap_stays_not_found():
    items, result, _ = scrape_mg({magento_url(1): (404, "")})
    assert items == []
    assert result.stores[0].status == "not_found"


GRAPHQL_404 = f"{STORE}/graphql: HTTP 404"


def last_error(store):
    """The message of the MagentoError that ended the store."""
    line = store.errors[-1].rstrip().splitlines()[-1]
    prefix = "shopify_spy._magento.MagentoError: "
    assert line.startswith(prefix)
    return line.removeprefix(prefix)


def test_404_with_pages_without_product_data_names_both_reasons():
    routes = {magento_url(1): (404, "")} | pages(page=product_page({"@type": "WebPage"}))
    items, result, _ = scrape_mg(routes)
    assert items == []
    store = result.stores[0]
    assert store.status == "error"
    assert last_error(store) == (
        f"{GRAPHQL_404}; no schema.org Product JSON-LD or microdata on 2 of 2 product pages "
        f"checked ({SITEMAP}); without a Product by URL shape: 2 /{{slug}}.html; "
        "no more pages listed; then followed links from the homepage: "
        "1 pages checked, none with a Product: 1 answered 404"
    )


def test_404_with_only_off_site_pages_names_both_reasons():
    routes = {magento_url(1): (404, ""), SITEMAP: urlset("https://other.test/tee.html")}
    items, result, _ = scrape_mg(routes)
    assert items == []
    store = result.stores[0]
    assert store.status == "error"
    assert last_error(store) == (
        f"{GRAPHQL_404}; no product pages read (the sitemap lists no product page)"
    )


def test_404_with_an_unreadable_sitemap_names_both_reasons():
    child = f"{STORE}/sitemap-products.xml"
    routes = {magento_url(1): (404, ""), SITEMAP: sitemapindex(child), child: (500, "")}
    items, result, _ = scrape_mg(routes, retries=0)
    assert items == []
    store = result.stores[0]
    assert store.status == "error"
    assert last_error(store) == (
        f"{GRAPHQL_404}; no page listed; unreadable sitemaps: {STORE}/sitemap-products.xml"
    )


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ((401, ""), "empty"),
        ((403, ""), "forbidden"),
        ((429, ""), "rate_limited"),
        ((503, ""), "unavailable"),
        (FetchConnectionError("reset"), "no_response"),
    ],
    ids=["401", "403", "429", "503", "transport"],
)
def test_refusals_and_outages_read_no_pages(spec, expected):
    items, result, fetcher = scrape_mg({magento_url(1): spec} | pages(), retries=0)
    assert items == []
    assert SITEMAP not in requested(fetcher)
    assert fetcher.count(search_url(1)) == 0
    assert result.stores[0].status == expected


def test_page_size_retry_that_404s_reads_no_pages():
    routes = {magento_url(1): errors("Maximum pageSize is 30"), magento_url(1, 30): (404, "")}
    items, result, fetcher = scrape_mg(routes | pages())
    assert items == []
    assert result.stores[0].status == "error"
    assert "after a page-size retry" in result.stores[0].errors[-1]
    assert fetcher.count(SITEMAP) == 0


def test_failure_on_a_later_page_reads_no_pages():
    routes = {magento_url(1): page(100, 0, 300), magento_url(2): (404, "")} | pages()
    items, result, fetcher = scrape_mg(routes)
    assert len(items) == 100
    assert fetcher.count(SITEMAP) == 0
    assert fetcher.count(magento_count_url()) == 0
    assert result.stores[0].status == "partial"


STOCK = frozenset({"stock_status"})
NO_STOCK_MODULE = 'Cannot query field "stock_status" on type "ProductInterface".'


def test_store_without_the_stock_module_is_read_without_stock_status():
    routes = {
        magento_url(1): errors(NO_STOCK_MODULE),
        magento_url(1, dropped=STOCK): page(100, 0, 150),
        magento_url(2, dropped=STOCK): page(50, 100, 150),
    }
    items, result, fetcher = scrape_mg(routes)
    assert len(items) == 150
    assert not any("stock_status" in item for item in items)
    graphql = [url for url in requested(fetcher) if "/graphql" in url]
    assert graphql[0] == magento_url(1)
    assert not any("stock_status" in url for url in graphql[1:])
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_a_rejected_core_field_is_not_dropped():
    routes = {magento_url(1): errors('Cannot query field "uid" on type "ProductInterface".')}
    items, result, fetcher = scrape_mg(routes)
    assert items == []
    assert all("stock_status" in url for url in requested(fetcher) if "/graphql" in url)
    assert result.stores[0].status == "error"
    assert "uid" in result.stores[0].errors[-1]


def test_an_optional_field_is_dropped_once():
    routes = {
        magento_url(1): errors(NO_STOCK_MODULE),
        magento_url(1, dropped=STOCK): errors(NO_STOCK_MODULE),
    }
    items, result, fetcher = scrape_mg(routes)
    assert items == []
    assert fetcher.count(magento_url(1, dropped=STOCK)) == 1
    assert result.stores[0].status == "error"


@pytest.mark.parametrize(
    "retry", [(403, ""), (503, ""), FetchConnectionError("reset")], ids=["403", "503", "failed"]
)
def test_failed_retry_without_an_optional_field_is_an_error(retry):
    routes = {magento_url(1): errors(NO_STOCK_MODULE), magento_url(1, dropped=STOCK): retry}
    items, result, _ = scrape_mg(routes | pages(), retries=0)
    assert items == []
    assert result.stores[0].status == "error"
    assert "after a retry without stock_status" in result.stores[0].errors[-1]


def count(total):
    return {"data": {"products": {"total_count": total}}}


def test_larger_search_count_pages_the_search_listing_too(caplog):
    routes = {
        magento_url(1): page(3),
        magento_count_url(): count(5),
        search_url(1): answer([mg_product(i) for i in (0, 3, 1, 4, 2)], 5),
    }
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _ = scrape_mg(routes)
    assert [i["sku"] for i in items] == ["SKU0", "SKU1", "SKU2", "SKU3", "SKU4"]
    assert "5 search-visible vs 3 catalog-visible" in caplog.text
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_search_page_of_emitted_products_keeps_paging(caplog):
    routes = {
        magento_url(1): page(100, 0, 150),
        magento_url(2): page(50, 100, 150),
        magento_count_url(): count(160),
        search_url(1): page(100, 0, 160),
        search_url(2): page(60, 100, 160),
    }
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        items, result, _ = scrape_mg(routes)
    assert len(items) == 160
    assert len({i["uid"] for i in items}) == 160
    assert "repeated" not in caplog.text
    assert result.stores[0].complete


def test_failed_search_pass_is_partial():
    routes = {magento_url(1): page(3), magento_count_url(): count(5), search_url(1): (503, "")}
    items, result, _ = scrape_mg(routes, retries=0)
    assert len(items) == 3
    assert result.stores[0].status == "partial"
    assert not result.stores[0].complete
    assert result.stores[0].stop_note == (
        f"search listing stopped at {ENDPOINT} page 1 of the search listing: HTTP 503"
    )


def test_filter_and_search_listings_stopping_short_keep_both_reasons():
    # The filter listing reads to its end short of total_count with a repeat
    second = answer([mg_product(99)] + [mg_product(i) for i in range(100, 199)], 200)
    routes = {
        magento_url(1): page(100, 0, 200),
        magento_url(2): second,
        magento_count_url(): count(400),
        search_url(1): page(100, 0, 400),
        search_url(2): (502, ""),
    }
    items, result, _ = scrape_mg(routes, retries=0)
    assert len(items) == 199
    assert result.stores[0].stop_note == (
        f"filter listing stopped at {ENDPOINT} page 2: 199 products, fewer than total_count "
        "200, and some repeated, so the page order shifted; "
        f"search listing stopped at {ENDPOINT} page 2 of the search listing: HTTP 502"
    )


@pytest.mark.parametrize("total", [3, 2])
def test_search_count_not_larger_reads_no_search_page(total):
    routes = {magento_url(1): page(3), magento_count_url(): count(total)}
    items, result, fetcher = scrape_mg(routes)
    assert len(items) == 3
    assert fetcher.count(search_url(1)) == 0
    assert result.stores[0].complete


@pytest.mark.parametrize(
    "spec",
    [(500, ""), errors("Something broke"), {"data": {"products": {}}}],
    ids=["500", "graphql_error", "no_total_count"],
)
def test_failed_search_count_keeps_the_filter_result(spec, caplog):
    routes = {magento_url(1): page(3), magento_count_url(): spec}
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_mg(routes, retries=0)
    assert len(items) == 3
    assert fetcher.count(search_url(1)) == 0
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete
    assert "search count unavailable" in caplog.text


def test_search_count_disallowed_by_robots_keeps_the_filter_result():
    routes = {
        f"{STORE}/robots.txt": (200, "User-agent: *\nDisallow: /*search"),
        magento_url(1): page(3),
    }
    items, result, fetcher = scrape_mg(routes)
    assert len(items) == 3
    assert fetcher.count(magento_count_url()) == 0
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_rejected_filter_pages_the_search_listing():
    routes = {
        magento_url(1): errors(REJECTED_FILTER),
        search_url(1): page(100, 0, 150),
        search_url(2): page(50, 100, 150),
    }
    items, result, fetcher = scrape_mg(routes)
    assert len(items) == 150
    assert fetcher.count(magento_url(2)) == 0
    assert fetcher.count(magento_count_url()) == 0
    assert result.stores[0].complete


@pytest.mark.parametrize(
    "retry", [(404, ""), errors("Something else broke")], ids=["404", "graphql_error"]
)
def test_failed_search_retry_keeps_the_filter_error(retry):
    routes = {magento_url(1): errors(REJECTED_FILTER), search_url(1): retry}
    items, result, _ = scrape_mg(routes)
    assert items == []
    store = result.stores[0]
    assert store.status == "error"
    assert last_error(store) == (
        f"{STORE}/graphql: {REJECTED_FILTER}; "
        "no product pages read (no sitemap answered 2xx: HTTP 404)"
    )
    assert store.suggested_platform is None


def test_failed_search_retry_on_wordpress_gives_the_woocommerce_hint():
    routes = {
        magento_url(1): errors(REJECTED_FILTER),
        search_url(1): (404, ""),
        f"{STORE}/wp-json/": {"namespaces": ["wc/store/v1"]},
    } | pages()
    items, result, fetcher = scrape_mg(routes)
    assert items == []
    assert result.stores[0].suggested_platform == "woocommerce"
    assert fetcher.count(SITEMAP) == 0


# --- The product pages' reader after a stall (#167, #189) ---


def stalled_pages(*others):
    """A sitemap listing one product page that links an unlisted one of its shape,
    then ``others`` without a Product."""
    tee, mug = f"{STORE}/shop/tee.html", f"{STORE}/shop/mug.html"
    _, body, headers = product_page(node("tee"))
    routes = {
        magento_url(1): (404, ""),
        SITEMAP: urlset(tee, *others),
        tee: (200, body.replace("<body>", '<body><a href="/shop/mug.html">mug</a>'), headers),
        mug: product_page(node("mug")),
        f"{STORE}/": (200, "<html><body></body></html>", {"Content-Type": "text/html"}),
    }
    blank = (200, "<html><body></body></html>", {"Content-Type": "text/html"})
    return routes | {loc: blank for loc in others}, mug


@pytest.fixture
def small_drought(monkeypatch):
    monkeypatch.setattr(generic, "DRY_PAGES", 5)
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)


def test_page_fallback_reads_product_page_links_only_after_a_drought(small_drought):
    looks = [f"{STORE}/look-{k}" for k in range(40)]
    routes, mug = stalled_pages(*looks)
    items, result, fetcher = scrape_mg(routes)
    log = requested(fetcher)
    assert sorted(i["name"] for i in items) == ["Mug", "Tee"]
    assert log.index(mug) > log.index(looks[generic.DRY_PAGES - 1])
    assert result.stores[0].status == "partial"


def test_page_fallback_with_only_unlikely_pages_left_is_complete(small_drought):
    blogs = [f"{STORE}/blog/post-{k}" for k in range(30)]
    routes, mug = stalled_pages(*blogs)
    items, result, fetcher = scrape_mg(routes)
    [s] = result.stores
    assert len(items) == 1
    assert fetcher.count(mug) == 0
    assert (s.status, s.complete) == ("ok", True)
    assert "left unread as unlikely products: /blog/{slug}" in s.stop_note
