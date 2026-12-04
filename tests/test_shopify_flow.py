"""Shopify adapter flows through spy.scrape with a FakeFetcher (plan §3.2, §3.10, §4.7)."""

import asyncio
import logging

import pytest

import shopify_spy as spy
from shopify_spy import _shopify
from shopify_spy._fetch import FakeFetcher, FetchConnectionError
from shopify_spy._runner import QUEUE_SIZE
from shopify_spy._shopify import COLLECTION_CONCURRENCY, EMPTY_RUN, MAX_PAGES, YIELD_WINDOW
from tests.flow_support import (
    FAST,
    STORE,
    bulk_url,
    catalog,
    collection_url,
    product,
    product_page,
    products,
    redirect,
    requested,
    scrape,
    sitemapindex,
    urlset,
)

SITEMAP = f"{STORE}/sitemap.xml"


# --- Bulk /products.json ---


def test_bulk_full_page_requests_next_page():
    routes = {
        bulk_url(1): products(250),
        bulk_url(2): products(3, start=250),
        bulk_url(3): products(0),
    }
    items, result, fetcher = scrape(routes)
    assert len(items) == 253
    assert fetcher.count(bulk_url(2)) == 1
    assert fetcher.count(bulk_url(4)) == 0
    assert fetcher.count(SITEMAP) == 1  # checked at the empty page
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_bulk_empty_page_after_full_page_ends_the_catalog():
    # A catalog of exactly 500 products: page 3 is empty, and the sitemap lists no others
    routes = {
        bulk_url(1): products(250),
        bulk_url(2): products(250, 250),
        bulk_url(3): products(0),
        SITEMAP: product_sitemap(500),
    }
    items, result, fetcher = scrape(routes)
    assert len(items) == 500
    assert fetcher.count(bulk_url(4)) == 0
    assert product_documents(fetcher) == []
    assert result.stores[0].complete


def test_bulk_short_page_costs_the_empty_page_and_the_sitemap():
    routes = {**catalog(249), SITEMAP: product_sitemap(249)}
    items, result, fetcher = scrape(routes)
    assert len(items) == 249
    assert requested(fetcher) == [bulk_url(1), bulk_url(2), SITEMAP]
    assert result.stores[0].complete


@pytest.mark.parametrize("sizes", [(250, 240, 250), (3, 250, 10)], ids=["middle", "first"])
def test_bulk_short_page_before_the_end_keeps_paging(sizes):
    # Shopify can answer with fewer than 250 products before the end (issue #181)
    starts = [sum(sizes[:n]) for n in range(len(sizes))]
    routes = {
        bulk_url(n + 1): products(k, start) for n, (k, start) in enumerate(zip(sizes, starts))
    }
    routes[bulk_url(len(sizes) + 1)] = products(0)
    routes[SITEMAP] = product_sitemap(sum(sizes))
    items, result, fetcher = scrape(routes)
    assert len(items) == sum(sizes)
    assert fetcher.count(bulk_url(len(sizes) + 2)) == 0
    assert product_documents(fetcher) == []
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


@pytest.mark.parametrize("sitemap", [True, False], ids=["sitemap", "no_sitemap"])
def test_bulk_empty_pages_before_the_end_are_paged_past_while_the_sitemap_lists_more(sitemap):
    # creative-cables.com answers empty pages 6-7 and products again from page 8 (#181)
    routes = {
        bulk_url(1): products(250),
        bulk_url(2): products(0),
        bulk_url(3): products(0),
        bulk_url(4): products(10, 250),
        bulk_url(5): products(0),
    }
    if sitemap:
        routes[SITEMAP] = product_sitemap(260)
    items, result, fetcher = scrape(routes)
    # Without a sitemap to compare with, the first empty page ends the list
    assert len(items) == (260 if sitemap else 250)
    assert fetcher.count(SITEMAP) == 1
    # With every listed product read, the next empty page ends the list
    assert fetcher.count(bulk_url(5)) == (1 if sitemap else 0)
    assert fetcher.count(bulk_url(6)) == 0
    assert product_documents(fetcher) == []
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_bulk_pages_past_the_last_listed_product_to_an_empty_page():
    # Products the sitemap leaves out (hidden from search, or too new) can follow
    # the last one it lists
    routes = {
        bulk_url(1): products(250),
        bulk_url(2): products(0),
        bulk_url(3): products(5, 250),
        bulk_url(4): products(5, 255),
        bulk_url(5): products(0),
        SITEMAP: product_sitemap(255),
    }
    items, result, fetcher = scrape(routes)
    assert len(items) == 260
    assert fetcher.count(bulk_url(6)) == 0
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_bulk_empty_page_compares_with_a_nested_product_sitemap():
    # A headless storefront's index lists its products at /sitemap/products/1.xml,
    # which isn't a locale copy, so it's listed at the empty page
    child = f"{STORE}/sitemap/products/1.xml"
    routes = {
        bulk_url(1): products(250),
        bulk_url(2): products(0),
        bulk_url(3): products(10, 250),
        bulk_url(4): products(0),
        SITEMAP: sitemapindex(child),
        child: product_sitemap(260),
    }
    items, result, fetcher = scrape(routes)
    assert len(items) == 260
    assert fetcher.count(child) == 1
    assert product_documents(fetcher) == []
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_bulk_empty_run_ends_paging_and_the_sitemap_fills_the_rest():
    routes = {
        bulk_url(1): products(250),
        **{bulk_url(n): products(0) for n in range(2, 2 + EMPTY_RUN)},
        SITEMAP: product_sitemap(252),
        **{f"{STORE}/products/p{i}.json": {"product": product(i)} for i in (250, 251)},
    }
    items, result, fetcher = scrape(routes)
    assert len(items) == 252
    assert fetcher.count(bulk_url(1 + EMPTY_RUN)) == 1
    assert fetcher.count(bulk_url(2 + EMPTY_RUN)) == 0
    assert fetcher.count(SITEMAP) == 1  # its listing is reused, not walked again
    assert product_documents(fetcher) == [f"{STORE}/products/p{i}.json" for i in (250, 251)]
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_bulk_empty_run_resets_on_a_page_with_products():
    gap = [products(0)] * (EMPTY_RUN - 1)
    pages = [products(250), *gap, products(5, 250), *gap, products(5, 255)]
    routes = {bulk_url(n + 1): page for n, page in enumerate(pages)}
    routes[SITEMAP] = product_sitemap(260)
    items, result, _ = scrape(routes)
    assert len(items) == 260
    assert result.stores[0].complete


def localized_store(listed: int) -> dict:
    """A one-page catalog of 2 products whose sitemap index lists ``listed``
    products in its top-level product sitemap and a localized copy, plus an articles
    sitemap."""
    root = f"{STORE}/sitemap_products_1.xml?from=1&to=9"
    localized = f"{STORE}/en-ca/sitemap_products_1.xml?from=1&to=9"
    return {
        **catalog(2),
        SITEMAP: sitemapindex(root, f"{STORE}/sitemap_articles_1.xml", localized),
        root: product_sitemap(listed),
        localized: urlset(*(f"{STORE}/en-ca/products/p{i}" for i in range(listed))),
    }


def test_bulk_end_check_reads_only_top_level_product_sitemaps():
    _, result, fetcher = scrape(localized_store(2))
    assert requested(fetcher) == [
        bulk_url(1),
        bulk_url(2),
        SITEMAP,
        f"{STORE}/sitemap_products_1.xml?from=1&to=9",
    ]
    assert result.stores[0].complete


def test_localized_sitemaps_passed_over_by_the_check_are_read_for_the_rest():
    routes = {
        **localized_store(3),
        **{bulk_url(n): products(0) for n in range(3, 2 + EMPTY_RUN)},
        f"{STORE}/products/p2.json": {"product": product(2)},
    }
    items, result, fetcher = scrape(routes)
    assert len(items) == 3
    assert fetcher.count(f"{STORE}/en-ca/sitemap_products_1.xml?from=1&to=9") == 1
    assert fetcher.count(f"{STORE}/sitemap_articles_1.xml") == 0
    # The localized entry is the product already fetched, under its own handle
    assert product_documents(fetcher) == [f"{STORE}/products/p2.json"]
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_unreadable_localized_sitemap_read_for_the_rest_makes_the_store_partial():
    routes = {
        **localized_store(3),
        **{bulk_url(n): products(0) for n in range(3, 2 + EMPTY_RUN)},
        f"{STORE}/products/p2.json": {"product": product(2)},
        f"{STORE}/en-ca/sitemap_products_1.xml?from=1&to=9": (500, ""),
    }
    items, result, _ = scrape(routes, retries=0)
    assert len(items) == 3
    assert (result.stores[0].status, result.stores[0].complete) == ("partial", False)


def test_bulk_empty_pages_stop_at_page_100():
    # A product every EMPTY_RUN pages keeps paging going up to page 100, which is empty
    pages = [products(250)]
    for n in range(1, MAX_PAGES):
        pages.append(products(1, 249 + n // EMPTY_RUN) if n % EMPTY_RUN == 0 else products(0))
    routes = {bulk_url(n + 1): page for n, page in enumerate(pages)}
    read = 250 + (MAX_PAGES - 1) // EMPTY_RUN
    hat = f"{STORE}/products/hat"
    routes[SITEMAP] = urlset(*(f"{STORE}/products/p{i}" for i in range(read)), hat)
    routes[f"{hat}.json"] = {"product": {"id": 9000, "handle": "hat"}}
    items, result, fetcher = scrape(routes)
    assert fetcher.count(bulk_url(MAX_PAGES)) == 1
    assert fetcher.count(bulk_url(MAX_PAGES + 1)) == 0
    assert fetcher.count(collection_url("all", 1)) == 0  # not capped: page 100 was empty
    assert product_documents(fetcher) == [f"{hat}.json"]
    assert len(items) == read + 1
    assert result.stores[0].complete


@pytest.mark.parametrize("limit", [251, None])
def test_bulk_page_overlapping_the_last_emits_only_new_products(limit):
    routes = {
        bulk_url(1): products(250),
        bulk_url(2): products(2, start=249),
        bulk_url(3): products(0),
    }
    items, _, _ = scrape(routes, max_items_per_store=limit)
    ids = [i["product"]["id"] for i in items]
    assert (len(ids), len(set(ids)), ids[-1]) == (251, 251, 250)


def test_bulk_product_without_a_handle_is_emitted():
    page = {"products": [product(0), product(1, handle=None), {"id": 2, "title": "No handle"}]}
    items, _, _ = scrape(catalog(page))
    assert [i["product"]["id"] for i in items] == [0, 1, 2]


def test_bulk_item_shape():
    items, _, _ = scrape(catalog(1))
    assert items == [
        {
            "product": product(0),
            "url": f"{STORE}/products/p0.json",
            "store": "shop.test",
            "platform": "shopify",
            "image_urls": [],
        }
    ]


def test_bulk_item_uses_post_redirect_host():
    www = "https://www.shop.test"
    routes = {bulk_url(1): redirect(bulk_url(1, www)), **catalog(2, www)}
    items, _, _ = scrape(routes)
    assert [i["url"] for i in items] == [f"{www}/products/p0.json", f"{www}/products/p1.json"]
    assert {i["store"] for i in items} == {"www.shop.test"}


def test_bulk_image_urls_when_images_enabled(tmp_path):
    p = product(
        0, variants=[{"id": 1, "price": "1", "featured_image": {"src": "https://cdn.test/v.jpg"}}]
    )
    items, _, _ = scrape(catalog({"products": [p]}), images=True, images_dir=tmp_path)
    assert sorted(items[0]["image_urls"]) == ["https://cdn.test/0.jpg", "https://cdn.test/v.jpg"]


# --- Fallback to the sitemap ---

FALLBACK_TRIGGERS = {
    "request_failure": FetchConnectionError("refused"),
    "non_2xx": (500, "oops"),
    "not_found": (404, ""),
    "non_json": (200, "<html>not json</html>"),
    "json_list": [],
    "json_string": (200, '"hello"'),
    "empty_products": {"products": []},
    "missing_products": {"other": 1},
    "products_not_list": {"products": {"a": 1}},
}


@pytest.mark.parametrize("trigger", FALLBACK_TRIGGERS.values(), ids=FALLBACK_TRIGGERS.keys())
def test_bulk_fallback_triggers(trigger):
    routes = {
        bulk_url(1): trigger,
        SITEMAP: urlset(f"{STORE}/products/hat"),
        f"{STORE}/products/hat.json": {"product": {"id": 7, "handle": "hat"}},
    }
    items, result, fetcher = scrape(routes)
    assert fetcher.count(SITEMAP) == 1
    # Only a 404 is tried on the store's myshopify.com domain
    assert fetcher.count(f"{STORE}/") == (trigger == (404, ""))
    assert items == [
        {
            "product": {"id": 7, "handle": "hat"},
            "url": f"{STORE}/products/hat.json",
            "store": "shop.test",
            "platform": "shopify",
            "image_urls": [],
        }
    ]
    assert result.stores[0].status == "ok"


def test_bulk_request_failure_is_retried_before_fallback():
    routes = {bulk_url(1): FetchConnectionError("refused"), SITEMAP: urlset()}
    _, _, fetcher = scrape(routes, retries=2)
    assert fetcher.count(bulk_url(1)) == 3
    assert fetcher.count(SITEMAP) == 1


def test_sitemap_item_image_urls(tmp_path):
    payload = {"product": {"id": 7, "handle": "hat", "images": [{"src": "https://cdn.test/h.jpg"}]}}
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: urlset(f"{STORE}/products/hat"),
        f"{STORE}/products/hat.json": payload,
    }
    items, _, _ = scrape(routes, images=True, images_dir=tmp_path)
    assert items[0]["image_urls"] == ["https://cdn.test/h.jpg"]
    assert items[0]["product"] == payload["product"]


def test_sitemap_index_children_followed():
    child = f"{STORE}/sitemap_products_1.xml"
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: sitemapindex(child),
        child: urlset(f"{STORE}/products/a", f"{STORE}/products/b"),
        f"{STORE}/products/a.json": {"product": {"id": 1, "handle": "a"}},
        f"{STORE}/products/b.json": {"product": {"id": 2, "handle": "b"}},
    }
    items, _, _ = scrape(routes)
    assert sorted(i["product"]["handle"] for i in items) == ["a", "b"]


def test_non_2xx_product_json_dropped_silently():
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: urlset(f"{STORE}/products/a", f"{STORE}/products/gone"),
        f"{STORE}/products/a.json": {"product": {"id": 1, "handle": "a"}},
        f"{STORE}/products/gone.json": (410, "gone"),
    }
    items, result, _ = scrape(routes)
    assert [i["product"]["handle"] for i in items] == ["a"]
    assert result.stores[0].status == "ok"
    assert result.stores[0].errors == []


# --- Collections ---


def collection_list(*counts: tuple[str, int | None]) -> dict:
    return {"collections": [{"handle": h, "products_count": n} for h, n in counts]}


COLLECTIONS = f"{STORE}/collections.json?limit=250&page=1"


def product_sitemap(n: int) -> tuple[int, str, dict[str, str]]:
    return urlset(*(f"{STORE}/products/p{i}" for i in range(n)))


def product_documents(fetcher: FakeFetcher) -> list[str]:
    """Requests for single product documents, /products/<handle>.json."""
    return [u for u in requested(fetcher) if "/products/" in u and u.endswith(".json")]


def per_handle_requests(fetcher) -> list[str]:
    """Requests for /collections/<handle>.json, which Shopify answers 429 (issue #64)."""
    return [u for u in requested(fetcher) if "/collections/" in u and "/products" not in u]


def test_products_false_reads_only_the_collection_list():
    routes = {COLLECTIONS: {"collections": [{"id": 3, "handle": "c"}]}}
    items, _, fetcher = scrape(routes, products=False, collections=True)
    assert requested(fetcher) == [COLLECTIONS]
    assert [i["collection"]["handle"] for i in items] == ["c"]


def _collections_routes():
    return {
        **catalog(2),
        COLLECTIONS: {"collections": [{"id": 3, "handle": "c"}]},
        SITEMAP: urlset(f"{STORE}/products/p0", f"{STORE}/products/p1", f"{STORE}/collections/c"),
        f"{STORE}/collections/c.json": {"collection": {"id": 3, "handle": "c"}},
    }


def test_collections_off_by_default_no_product_documents_after_complete_bulk():
    items, _, fetcher = scrape(_collections_routes())
    assert len(items) == 2
    assert product_documents(fetcher) == []
    assert fetcher.count(COLLECTIONS) == 0


def test_collections_come_from_the_list_after_complete_bulk():
    items, _, fetcher = scrape(_collections_routes(), collections=True)
    assert product_documents(fetcher) == []
    assert per_handle_requests(fetcher) == []
    assert items[2:] == [
        {
            "collection": {"id": 3, "handle": "c"},
            "url": f"{STORE}/collections/c.json",
            "store": "shop.test",
            "platform": "shopify",
            "image_urls": [],
        }
    ]
    assert len(items) == 3


def test_collection_items_use_the_lists_post_redirect_host():
    www = "https://www.shop.test"
    routes = {
        COLLECTIONS: redirect(f"{www}/collections.json?limit=250&page=1"),
        f"{www}/collections.json?limit=250&page=1": collection_list(("a b", 1)),
    }
    items, _, _ = scrape(routes, products=False, collections=True)
    assert [(i["url"], i["store"]) for i in items] == [
        (f"{www}/collections/a%20b.json", "www.shop.test")
    ]


def test_collection_items_from_every_page_once_each():
    first = collection_list(*((f"c{i}", 1) for i in range(250)))
    routes = {
        COLLECTIONS: first,
        # A handle repeated on a later page is emitted once; an entry without one is skipped
        COLLECTIONS[:-1] + "2": {"collections": [{"handle": "c0"}, {"id": 9}, {"handle": "z"}]},
    }
    items, _, fetcher = scrape(routes, products=False, collections=True)
    assert [i["collection"]["handle"] for i in items] == [f"c{i}" for i in range(250)] + ["z"]
    assert fetcher.count(COLLECTIONS[:-1] + "3") == 0


def test_collection_image_urls_when_images_enabled(tmp_path):
    entry = {"handle": "c", "image": {"src": "https://cdn.test/c.jpg"}}
    routes = {COLLECTIONS: {"collections": [entry]}}
    items, _, _ = scrape(routes, products=False, collections=True, images=True, images_dir=tmp_path)
    assert items[0]["image_urls"] == ["https://cdn.test/c.jpg"]


@pytest.mark.parametrize("failure", [(500, "boom"), (404, ""), (200, "<html>")])
def test_collection_list_failure_gives_no_collection_items(failure):
    routes = {**_collections_routes(), COLLECTIONS: failure}
    items, result, fetcher = scrape(routes, collections=True)
    assert [i for i in items if "collection" in i] == []
    assert len(items) == 2
    assert per_handle_requests(fetcher) == []  # no per-handle fallback
    assert product_documents(fetcher) == []
    assert (result.stores[0].status, result.stores[0].complete) == (spy.StoreStatus.partial, False)


# --- Partial bulk run (§3.10 fix) ---


def test_partial_bulk_fetches_only_unseen_handles():
    unseen = ["new-one", "another"]
    routes = {
        bulk_url(1): products(250),
        bulk_url(2): (500, "boom"),
        SITEMAP: urlset(
            "https://www.shop.test/products/p1",  # other host
            f"{STORE}/en-ca/products/p2",  # locale prefix
            f"{STORE}/products/P3",  # case
            f"{STORE}/products/p4?variant=1",  # query
            *(f"{STORE}/products/{h}" for h in unseen),
        ),
        **{f"{STORE}/products/{h}.json": {"product": {"id": h, "handle": h}} for h in unseen},
    }
    items, _, fetcher = scrape(routes)
    fetched = [u for u in requested(fetcher) if u.endswith(".json") and "/products/" in u]
    assert sorted(fetched) == sorted(f"{STORE}/products/{h}.json" for h in unseen)
    assert len(items) == 252
    assert sorted(i["product"]["handle"] for i in items[250:]) == sorted(unseen)


# --- Past the bulk limit: collections ---


@pytest.fixture
def capped(monkeypatch):
    """Routes for a bulk endpoint at Shopify's page limit, lowered to 3 pages (p0-p749)."""
    monkeypatch.setattr(_shopify, "MAX_PAGES", 3)
    return {bulk_url(n): products(250, (n - 1) * 250) for n in (1, 2, 3)}


def test_bulk_at_page_100_pages_collections_without_requesting_page_101():
    routes = {bulk_url(n): products(250, (n - 1) * 250) for n in range(1, 101)}
    _, _, fetcher = scrape(routes)
    assert fetcher.count(bulk_url(101)) == 0
    assert fetcher.count(collection_url("all", 1)) == 1


@pytest.mark.parametrize("status", [400, 500])
def test_bulk_failing_before_the_limit_does_not_page_collections(status):
    routes = {bulk_url(1): products(250), bulk_url(2): (status, ""), SITEMAP: urlset()}
    _, _, fetcher = scrape(routes)
    assert not [u for u in requested(fetcher) if "/collections" in u]


def test_capped_bulk_pages_collections_then_sitemap(capped):
    routes = {
        **capped,
        COLLECTIONS: collection_list(("small", 3), ("big", 300), ("empty", 0), ("all", 999)),
        collection_url("big", 1): products(250, 0),  # nothing new
        collection_url("big", 2): products(50, 750),  # 50 new
        collection_url("big", 3): products(0),
        collection_url("small", 1): products(3, 800),
        collection_url("small", 2): products(0),
        SITEMAP: urlset(*(f"{STORE}/products/p{i}" for i in range(805))),
        f"{STORE}/products/p803.json": {"product": {"id": 803, "handle": "p803"}},
        f"{STORE}/products/p804.json": {"product": {"id": 804, "handle": "p804"}},
    }
    items, result, fetcher = scrape(routes)
    handles = [i["product"]["handle"] for i in items]
    assert len(handles) == len(set(handles)) == 805
    fetched = requested(fetcher)
    assert fetched.index(collection_url("big", 1)) < fetched.index(collection_url("small", 1))
    assert fetcher.count(collection_url("empty", 1)) == 0
    assert fetcher.count(collection_url("all", 1)) == 1  # not paged again from the list
    assert [u for u in fetched if u.endswith(".json") and "/products/" in u] == [
        f"{STORE}/products/p803.json",
        f"{STORE}/products/p804.json",
    ]
    from_collection = next(i for i in items if i["product"]["handle"] == "p802")
    assert from_collection == {
        "product": product(802),
        "url": f"{STORE}/products/p802.json",
        "store": "shop.test",
        "platform": "shopify",
        "image_urls": [],
    }
    assert result.stores[0].complete


def test_few_missing_products_are_fetched_one_by_one_instead(capped):
    # 2 products missing: fewer than /collections/all's 3 pages would cost
    routes = {
        **capped,
        SITEMAP: urlset(*(f"{STORE}/products/p{i}" for i in range(752))),
        **{
            f"{STORE}/products/p{i}.json": {"product": {"id": i, "handle": f"p{i}"}}
            for i in (750, 751)
        },
    }
    items, result, fetcher = scrape(routes)
    assert len(items) == 752
    assert not [u for u in requested(fetcher) if "/collections" in u]
    assert result.stores[0].complete


def test_collections_stop_once_the_sitemaps_products_are_all_seen(capped, monkeypatch):
    monkeypatch.setattr(_shopify, "COLLECTION_CONCURRENCY", 1)
    routes = {
        **capped,
        SITEMAP: urlset(*(f"{STORE}/products/p{i}" for i in range(760))),
        COLLECTIONS: collection_list(*((f"c{i}", 600 - i) for i in range(5))),
        collection_url("c0", 1): products(10, 750),
    }
    items, _, fetcher = scrape(routes)
    assert len(items) == 760
    assert fetcher.count(collection_url("c1", 1)) == 0
    assert not [u for u in requested(fetcher) if "/products/p" in u]


def test_a_short_collections_all_still_leaves_the_collection_list(capped):
    # A merchant's own "all" collection can list far fewer products than the store has
    routes = {
        **capped,
        collection_url("all", 1): products(10, 750),
        collection_url("all", 2): products(0),
        COLLECTIONS: collection_list(("c", 1000)),
        collection_url("c", 1): products(5, 760),
        collection_url("c", 2): products(0),
    }
    items, _, _ = scrape(routes)
    assert len(items) == 765


def test_collection_list_skipped_once_collections_all_finds_every_listed_product(capped):
    routes = {
        **capped,
        SITEMAP: urlset(*(f"{STORE}/products/p{i}" for i in range(760))),
        collection_url("all", 1): products(250, 510),  # p750-p759 are new
        collection_url("all", 2): products(250, 760),
        COLLECTIONS: collection_list(("c", 1000)),
    }
    items, _, fetcher = scrape(routes)
    assert len(items) == 760
    assert fetcher.count(collection_url("all", 2)) == 0  # stopped mid-list
    assert fetcher.count(COLLECTIONS) == 0


def test_localized_sitemap_handles_are_not_counted_as_missing(capped):
    # Translated handles never match a product's own, so only 2 products are missing
    locs = [f"{STORE}/products/p{i}" for i in range(752)]
    locs += [f"{STORE}/fr/products/produit-{i}" for i in range(10)]
    routes = {**capped, SITEMAP: urlset(*locs)}
    _, _, fetcher = scrape(routes)
    assert not [u for u in requested(fetcher) if "/collections" in u]


def test_item_limit_skips_reading_the_sitemap_first(capped):
    routes = {
        **capped,
        collection_url("all", 1): products(250, 750),
        collection_url("all", 2): products(250, 1000),
        SITEMAP: urlset(*(f"{STORE}/products/p{i}" for i in range(2000))),
    }
    items, _, fetcher = scrape(routes, max_items_per_store=800)
    assert len(items) == 800
    assert fetcher.count(SITEMAP) == 0


def test_collection_list_stops_when_pages_repeat(capped):
    page = collection_list(*((f"c{i}", 1) for i in range(250)))
    _, _, fetcher = scrape({**capped, COLLECTIONS: page, COLLECTIONS[:-1] + "2": page})
    assert fetcher.count(COLLECTIONS[:-1] + "3") == 0


def test_repeated_collection_list_page_makes_the_store_partial():
    page = collection_list(*((f"c{i}", 1) for i in range(250)))
    routes = {COLLECTIONS: page, COLLECTIONS[:-1] + "2": page}
    items, result, _ = scrape(routes, products=False, collections=True)
    assert len(items) == 250
    assert (result.stores[0].status, result.stores[0].complete) == (spy.StoreStatus.partial, False)


def test_collection_product_with_a_null_handle_does_not_hide_one_named_none(capped):
    page = {"products": [{"id": 1, "handle": "none"}, {"id": 2, "handle": None}]}
    routes = {**capped, collection_url("all", 1): page, collection_url("all", 2): products(0)}
    items, _, _ = scrape(routes)
    assert {"id": 1, "handle": "none"} in [i["product"] for i in items]


def test_collections_all_at_the_limit_goes_on_to_the_collection_list(capped):
    routes = {
        **capped,
        **{collection_url("all", n): products(250, 500 + n * 250) for n in (1, 2, 3)},
    }
    items, _, fetcher = scrape(routes)
    assert len(items) == 1500
    assert fetcher.count(collection_url("all", 4)) == 0
    assert fetcher.count(COLLECTIONS) == 1


def test_collection_paged_past_leading_pages_with_nothing_new(capped):
    # A collection in the bulk order repeats the bulk window before its new products
    routes = {
        **capped,
        COLLECTIONS: collection_list(("c", 1000)),
        collection_url("c", 1): products(250, 0),
        collection_url("c", 2): products(250, 250),
        collection_url("c", 3): products(10, 750),
        collection_url("c", 4): products(0),
    }
    items, _, _ = scrape(routes)
    assert len(items) == 760


def test_collection_short_page_before_the_end_keeps_paging(capped):
    # As in bulk paging (issue #181): only an empty page ends a collection
    routes = {
        **capped,
        collection_url("all", 1): products(240, 750),
        collection_url("all", 2): products(250, 990),
        collection_url("all", 3): products(0),
        COLLECTIONS: collection_list(("c", 300)),
        collection_url("c", 1): products(5, 1240),
        collection_url("c", 2): products(5, 1245),
        collection_url("c", 3): products(0),
    }
    items, _, fetcher = scrape(routes)
    assert len(items) == 1250
    assert fetcher.count(collection_url("all", 4)) == 0
    assert fetcher.count(collection_url("c", 4)) == 0


def test_collection_paging_stops_when_pages_repeat(capped):
    routes = {
        **capped,
        collection_url("all", 1): products(250, 750),
        collection_url("all", 2): products(250, 750),
        collection_url("all", 3): products(250, 1000),
    }
    items, _, fetcher = scrape(routes)
    assert len(items) == 1000
    assert fetcher.count(collection_url("all", 3)) == 0


def test_collection_page_listing_a_product_twice_emits_it_once(capped):
    page = {"products": [product(750), product(750), *products(248, 751)["products"]]}
    routes = {**capped, collection_url("all", 1): page, collection_url("all", 2): products(0)}
    items, _, _ = scrape(routes)
    handles = [i["product"]["handle"] for i in items]
    assert len(handles) == len(set(handles)) == 999


def test_collections_stop_once_they_find_less_than_a_product_per_request(capped):
    handles = [f"c{i}" for i in range(30)]
    routes = {
        **capped,
        COLLECTIONS: collection_list(*((h, 100 - i) for i, h in enumerate(handles))),
        **{collection_url(h, 1): products(1) for h in handles},  # nothing new
        **{collection_url(h, 2): products(0) for h in handles},
    }
    _, _, fetcher = scrape(routes)
    paged = [h for h in handles if fetcher.count(collection_url(h, 1))]
    assert paged == handles[: len(paged)]  # largest first
    assert len(paged) <= YIELD_WINDOW + COLLECTION_CONCURRENCY


@pytest.mark.parametrize("images", [False, True])
def test_collections_continue_while_they_find_a_product_per_request(capped, images, tmp_path):
    # Image downloads share the session but don't count against the collections. Each
    # collection costs two requests, its page and the empty page that ends it
    handles = [f"c{i}" for i in range(30)]
    routes = {
        **capped,
        COLLECTIONS: collection_list(*((h, 2) for h in handles)),
        **{collection_url(h, 1): products(2, 750 + 2 * i) for i, h in enumerate(handles)},
        **{collection_url(h, 2): products(0) for h in handles},
    }
    items, _, _ = scrape(routes, images=images, images_dir=tmp_path if images else None)
    assert len(items) == 810


def test_collection_handle_is_quoted_and_missing_count_still_paged(capped):
    routes = {
        **capped,
        COLLECTIONS: collection_list(("été", None)),
        collection_url("%C3%A9t%C3%A9", 1): products(1, 750),
        collection_url("%C3%A9t%C3%A9", 2): products(0),
    }
    items, _, _ = scrape(routes)
    assert len(items) == 751


def test_collections_use_the_post_redirect_host(capped):
    www = "https://www.shop.test"
    routes = {
        bulk_url(1): redirect(bulk_url(1, www)),
        **{bulk_url(n, www): products(250, (n - 1) * 250) for n in (1, 2, 3)},
        collection_url("all", 1, www): products(1, 750),
        collection_url("all", 2, www): products(0),
    }
    items, _, fetcher = scrape(routes)
    assert len(items) == 751
    assert not [u for u in requested(fetcher) if u.startswith(f"{STORE}/collections")]


def test_max_items_per_store_stops_in_collections(capped):
    routes = {
        **capped,
        collection_url("all", 1): products(250, 750),
        collection_url("all", 2): products(250, 1000),
    }
    items, result, fetcher = scrape(routes, max_items_per_store=800)
    assert len(items) == 800
    assert fetcher.count(collection_url("all", 2)) == 0
    assert fetcher.count(COLLECTIONS) == 0
    assert result.stores[0].finish_reason == "item_limit"


# --- Wrong-platform hint ---


def test_woocommerce_hint_after_404_and_no_sitemap_products():
    routes = {
        bulk_url(1): (404, ""),
        f"{STORE}/wp-json/": {"namespaces": ["wc/store/v1", "wp/v2"]},
    }
    items, result, _ = scrape(routes)
    assert items == []
    store = result.stores[0]
    assert store.status == "not_found"
    assert store.hint is not None
    assert "woocommerce" in store.hint.lower()


def test_no_hint_when_wp_json_absent():
    _, result, _ = scrape({bulk_url(1): (404, "")})
    assert result.stores[0].hint is None


# --- Item limit ---


def test_max_items_per_store_bulk_stops_exactly():
    items, result, fetcher = scrape(
        {bulk_url(1): products(250), bulk_url(2): products(250, 250)}, max_items_per_store=3
    )
    assert len(items) == 3
    assert fetcher.count(bulk_url(2)) == 0
    assert fetcher.count(SITEMAP) == 0
    assert result.stores[0].finish_reason == "item_limit"
    assert not result.stores[0].complete


def test_max_items_per_store_sitemap_stops_exactly():
    handles = [f"h{i}" for i in range(10)]
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: urlset(*(f"{STORE}/products/{h}" for h in handles)),
        **{f"{STORE}/products/{h}.json": {"product": {"id": h, "handle": h}} for h in handles},
    }
    items, result, _ = scrape(routes, max_items_per_store=2)
    assert len(items) == 2
    assert result.stores[0].finish_reason == "item_limit"


def test_capped_store_with_collections_reads_the_list_once(capped):
    routes = {
        **capped,
        COLLECTIONS: collection_list(("small", 3), ("empty", 0)),
        collection_url("small", 1): products(3, 750),
        collection_url("small", 2): products(0),
        SITEMAP: urlset(
            *(f"{STORE}/products/p{i}" for i in range(755)), f"{STORE}/collections/small"
        ),
        **{
            f"{STORE}/products/p{i}.json": {"product": {"id": i, "handle": f"p{i}"}}
            for i in (753, 754)
        },
    }
    items, result, fetcher = scrape(routes, collections=True)
    assert fetcher.count(COLLECTIONS) == 1
    assert per_handle_requests(fetcher) == []
    # Products first, then the collections as a block, empty ones included
    assert [i["collection"]["handle"] for i in items[755:]] == ["small", "empty"]
    assert len(items) == 757
    assert result.stores[0].complete


def test_capped_store_reads_the_list_for_items_when_paging_skipped_it(capped):
    # Few products missing, so collections aren't paged and the list isn't read for them
    routes = {
        **capped,
        COLLECTIONS: collection_list(("c", 5)),
        SITEMAP: urlset(*(f"{STORE}/products/p{i}" for i in range(751))),
        f"{STORE}/products/p750.json": {"product": {"id": 750, "handle": "p750"}},
    }
    items, _, fetcher = scrape(routes, collections=True)
    assert fetcher.count(collection_url("all", 1)) == 0
    assert fetcher.count(COLLECTIONS) == 1
    assert [i["collection"]["handle"] for i in items if "collection" in i] == ["c"]


# --- Headless stores: /products.json on the myshopify.com domain (issue #92) ---

ACME = "https://acme.myshopify.com"
HOMEPAGE = f"{STORE}/"
HAT = f"{STORE}/products/hat.json"


def homepage(*hosts: str) -> tuple[int, str, dict[str, str]]:
    links = "".join(f'<a href="https://{h}/cart">cart</a>' for h in hosts)
    return 200, f"<html><body>{links}</body></html>", {"Content-Type": "text/html"}


def headless(**extra):
    """A store whose own /products.json is a 404 and whose homepage names acme."""
    return {
        bulk_url(1): (404, ""),
        HOMEPAGE: homepage("ACME.myshopify.com", "acme.myshopify.com"),
        **catalog(3, ACME),
        SITEMAP: urlset(f"{STORE}/products/hat"),
        HAT: {"product": {"id": 9000, "handle": "hat"}},
        **extra,
    }


def myshopify_requests(fetcher: FakeFetcher) -> list[str]:
    return [r.url for r in fetcher.requests if ".myshopify.com" in r.url]


def test_myshopify_products_keep_the_stores_own_domain():
    items, result, fetcher = scrape(headless(**{SITEMAP: product_sitemap(3)}))
    assert [(i["url"], i["store"]) for i in items] == [
        (f"{STORE}/products/p{i}.json", "shop.test") for i in range(3)
    ]
    assert fetcher.count(SITEMAP) == 1  # checked at the empty page
    assert product_documents(fetcher) == []
    store = result.stores[0]
    assert (store.status, store.complete) == ("ok", True)
    assert store.products_from == "acme.myshopify.com"
    assert store.hint is not None and "acme.myshopify.com" in store.hint


def test_myshopify_paging_stays_on_the_myshopify_domain():
    routes = headless(
        **{
            bulk_url(1, ACME): products(250),
            bulk_url(2, ACME): products(2, start=250),
            bulk_url(3, ACME): products(0),
            SITEMAP: product_sitemap(252),
        }
    )
    items, result, fetcher = scrape(routes)
    assert fetcher.count(bulk_url(2, ACME)) == 1
    assert len(items) == 252
    assert {i["store"] for i in items} == {"shop.test"}
    assert all(i["url"].startswith(f"{STORE}/products/") for i in items)
    assert result.stores[0].products_from == "acme.myshopify.com"


def test_myshopify_redirect_to_another_host_keeps_the_stores_own_domain():
    other = "https://other.test"
    routes = headless(
        **{
            bulk_url(1, ACME): redirect(bulk_url(1, other)),
            **catalog(3, other),
            SITEMAP: product_sitemap(3),
        }
    )
    items, result, fetcher = scrape(routes)
    assert [(i["url"], i["store"]) for i in items] == [
        (f"{STORE}/products/p{i}.json", "shop.test") for i in range(3)
    ]
    assert result.stores[0].products_from == "acme.myshopify.com"
    assert product_documents(fetcher) == []


def test_password_protected_myshopify_domain_falls_back_to_the_sitemap(caplog):
    routes = headless(
        **{
            bulk_url(1, ACME): redirect(f"{ACME}/password", 302),
            f"{ACME}/password": (200, "<html>Enter password</html>"),
        }
    )
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape(routes)
    assert [i["url"] for i in items] == [HAT]
    assert fetcher.count(SITEMAP) == 1
    assert result.stores[0].products_from is None
    assert "password protected" in caplog.text


def test_escaped_myshopify_references_name_the_same_handle():
    page = (
        '<a href="/account?return_to=https%3A%2F%2Facme.myshopify.com">in</a>'
        '<script>{"shop":"https:\\u002F\\u002Facme.myshopify.com"}</script>'
        '<a href="https://acme.myshopify.com/cart">cart</a>'
    )
    routes = headless(**{HOMEPAGE: (200, page, {"Content-Type": "text/html"})})
    items, result, _ = scrape(routes)
    assert len(items) == 4  # three from acme.myshopify.com, then the sitemap's hat
    assert result.stores[0].products_from == "acme.myshopify.com"


ROBOTS_HIDE_HOMEPAGE = (200, "User-agent: *\nDisallow: /$\n")
HOMEPAGE_FAILURES = {
    "two_handles": homepage("acme.myshopify.com", "other.myshopify.com"),
    "no_handle": homepage("shop.test"),
    "not_found": (404, "acme.myshopify.com"),
    "connection_error": FetchConnectionError("refused"),
    "robots_disallowed": None,
}


@pytest.mark.parametrize("page", HOMEPAGE_FAILURES.values(), ids=HOMEPAGE_FAILURES.keys())
def test_homepage_without_one_handle_goes_straight_to_the_sitemap(page):
    routes = headless(**{HOMEPAGE: page})
    if page is None:
        routes[HOMEPAGE] = homepage("acme.myshopify.com")
        routes[f"{STORE}/robots.txt"] = ROBOTS_HIDE_HOMEPAGE
    items, result, fetcher = scrape(routes)
    assert myshopify_requests(fetcher) == []
    assert [i["url"] for i in items] == [HAT]
    assert fetcher.count(SITEMAP) == 1
    assert result.stores[0].products_from is None


MYSHOPIFY_FAILURES = {
    "not_found": (404, ""),
    "unauthorized": (401, ""),
    "rate_limited": (429, ""),
    "connection_error": FetchConnectionError("refused"),
    "non_json": (200, "<html>not json</html>"),
    "back_to_own_domain": redirect(bulk_url(1)),
}


@pytest.mark.parametrize("answer", MYSHOPIFY_FAILURES.values(), ids=MYSHOPIFY_FAILURES.keys())
def test_failed_myshopify_bulk_falls_back_to_the_sitemap(answer):
    items, result, fetcher = scrape(headless(**{bulk_url(1, ACME): answer}), retries=0)
    assert fetcher.count(bulk_url(1, ACME)) == 1
    assert [i["url"] for i in items] == [HAT]
    assert fetcher.count(SITEMAP) == 1
    assert result.stores[0].status == "ok"
    assert result.stores[0].products_from is None


def test_myshopify_store_url_never_requests_its_homepage():
    routes = {
        bulk_url(1, ACME): (404, ""),
        f"{ACME}/": homepage("other.myshopify.com"),
        f"{ACME}/sitemap.xml": urlset(),
    }
    _, _, fetcher = scrape(routes, urls=ACME)
    assert fetcher.count(f"{ACME}/") == 0
    assert "other.myshopify.com" not in " ".join(r.url for r in fetcher.requests)


def test_woocommerce_hint_survives_a_homepage_without_a_handle():
    routes = {
        bulk_url(1): (404, ""),
        HOMEPAGE: homepage("shop.test"),
        f"{STORE}/wp-json/": {"namespaces": ["wc/store/v1", "wp/v2"]},
    }
    _, result, _ = scrape(routes)
    assert result.stores[0].status == "not_found"
    assert "woocommerce" in (result.stores[0].hint or "").lower()


def test_myshopify_requests_of_all_stores_go_one_at_a_time():
    two = "https://two.test"
    in_flight = peak = 0

    async def slow(request):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        if request.url.endswith("/robots.txt"):
            return 404, ""
        return products(2)

    other = "https://other.myshopify.com"
    routes = {
        bulk_url(1): (404, ""),
        bulk_url(1, two): (404, ""),
        HOMEPAGE: homepage("acme.myshopify.com"),
        f"{two}/": homepage("other.myshopify.com"),
        **{u: slow for h in (ACME, other) for u in (f"{h}/robots.txt", bulk_url(1, h))},
        **{bulk_url(2, h): products(0) for h in (ACME, other)},
    }
    items, result, fetcher = scrape(routes, urls=[STORE, two], respect_robots_txt=True)
    assert len(myshopify_requests(fetcher)) == 6
    assert peak == 1
    assert len(items) == 4
    assert [s.products_from for s in result.stores] == [
        "acme.myshopify.com",
        "other.myshopify.com",
    ]


@pytest.mark.parametrize("refused", ["robots", "products"])
@pytest.mark.parametrize("status", [403, 429])
def test_myshopify_refusal_keeps_the_stores_user_agent(status, refused):
    target = f"{ACME}/robots.txt" if refused == "robots" else bulk_url(1, ACME)
    routes = headless(**{target: (status, "")})
    if refused == "robots":
        routes[bulk_url(1, ACME)] = (404, "")
    _, _, fetcher = scrape(routes, retries=1)
    agents = {r.identity.user_agent for r in fetcher.requests}
    assert len(agents) == 1


def test_partial_myshopify_bulk_is_completed_from_the_sitemap():
    routes = headless(
        **{
            bulk_url(1, ACME): products(250),
            bulk_url(2, ACME): (500, ""),
            SITEMAP: urlset(f"{STORE}/products/p0", f"{STORE}/products/hat"),
        }
    )
    items, result, fetcher = scrape(routes, retries=0)
    assert fetcher.count(SITEMAP) == 1
    assert fetcher.count(f"{STORE}/products/p0.json") == 0
    assert len(items) == 251
    assert items[-1]["url"] == HAT
    store = result.stores[0]
    assert store.status == "ok"
    assert store.products_from == "acme.myshopify.com"


def test_myshopify_bulk_end_is_checked_against_the_stores_sitemap():
    # The sitemap lists hat, which acme.myshopify.com's list never returns: paging goes
    # past the empty page, then the sitemap fetches hat from the listing already read
    routes = headless(**{bulk_url(n, ACME): products(0) for n in range(3, 2 + EMPTY_RUN)})
    items, result, fetcher = scrape(routes)
    assert fetcher.count(bulk_url(1 + EMPTY_RUN, ACME)) == 1
    assert fetcher.count(bulk_url(2 + EMPTY_RUN, ACME)) == 0
    assert fetcher.count(SITEMAP) == 1
    assert [i["url"] for i in items][-1] == HAT
    store = result.stores[0]
    assert (store.status, store.complete, store.products_from) == (
        "ok",
        True,
        "acme.myshopify.com",
    )


def test_item_limit_during_myshopify_paging_keeps_products_from():
    items, result, _ = scrape(headless(), max_items_per_store=2)
    assert len(items) == 2
    store = result.stores[0]
    assert store.finish_reason == "item_limit"
    assert store.products_from == "acme.myshopify.com"


def test_shutdown_during_myshopify_paging_keeps_products_from():
    routes = headless(
        **{bulk_url(1, ACME): products(250), bulk_url(2, ACME): products(250, start=250)}
    )
    fetcher = FakeFetcher(routes)
    run = spy.scrape(STORE, fetcher_factory=lambda: fetcher, **FAST)
    for _ in run:
        run.request_shutdown()
    store = run.result.stores[0]
    assert store.finish_reason == "shutdown"
    assert store.products_from == "acme.myshopify.com"


def test_myshopify_wait_is_cut_to_half_the_bail_left():
    """A store stuck behind another store's 429 pause on the shared slot moves on to
    its sitemap instead of timing out."""
    two = "https://two.test"
    other = "https://other.myshopify.com"
    paused = asyncio.Event()
    order: list[str] = []

    def rate_limited(request):
        order.append("A 429")
        paused.set()
        return 429, "", {"Retry-After": "5"}

    async def b_homepage(request):
        await asyncio.wait_for(paused.wait(), 1)
        order.append("B homepage")
        return homepage("other.myshopify.com")

    routes = {
        **headless(**{bulk_url(1, ACME): rate_limited}),
        bulk_url(1, two): (404, ""),
        f"{two}/": b_homepage,
        bulk_url(1, other): products(3),
        f"{two}/sitemap.xml": urlset(f"{two}/products/cap"),
        f"{two}/products/cap.json": {"product": {"id": 8, "handle": "cap"}},
    }
    items, result, fetcher = scrape(routes, urls=[STORE, two], bail=2, retries=0, _backoff=True)
    assert order == ["A 429", "B homepage"]
    assert fetcher.count(bulk_url(1, other)) == 0
    assert f"{two}/products/cap.json" in [i["url"] for i in items]
    b = result.stores[1]
    assert b.status == "ok"
    assert b.products_from is None


def test_slow_homepage_is_cut_to_half_the_bail_left():
    async def slow_homepage(request):
        await asyncio.sleep(30)
        return homepage("acme.myshopify.com")

    items, result, fetcher = scrape(headless(**{HOMEPAGE: slow_homepage}), bail=2, retries=0)
    assert myshopify_requests(fetcher) == []
    assert [i["url"] for i in items] == [HAT]
    assert result.stores[0].status == "ok"


def test_collections_come_from_the_myshopify_domain():
    routes = headless(**{f"{ACME}/collections.json?limit=250&page=1": collection_list(("c", 1))})
    items, _, fetcher = scrape(routes, collections=True)
    assert fetcher.count(COLLECTIONS) == 0
    assert [(i["url"], i["store"]) for i in items if "collection" in i] == [
        (f"{STORE}/collections/c.json", "shop.test")
    ]


# --- Completeness: a store missing part of its catalog is partial ---


def test_repeated_bulk_page_falls_back_to_the_sitemap():
    # A server that ignores ?page= repeats page 1: product p250 is only in the sitemap
    routes = {
        bulk_url(1): products(250),
        bulk_url(2): products(250),
        SITEMAP: urlset(*(f"{STORE}/products/p{i}" for i in range(251))),
        f"{STORE}/products/p250.json": {"product": product(250)},
    }
    items, result, fetcher = scrape(routes)
    assert fetcher.count(bulk_url(3)) == 0
    assert len(items) == 251
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_locale_copies_in_the_sitemap_are_fetched_once():
    # Shopify Markets lists every product again in each locale's child sitemap
    locales = ["", "/en-ca", "/en-gb"]
    children = [f"{STORE}{loc}/sitemap_products_1.xml" for loc in locales]
    routes = {
        bulk_url(1): products(250),
        bulk_url(2): (500, "boom"),
        SITEMAP: sitemapindex(*children),
        **{
            child: urlset(*(f"{STORE}{loc}/products/p{i}" for i in range(248, 253)))
            for child, loc in zip(children, locales, strict=True)
        },
        **{
            f"{STORE}{loc}/products/p{i}.json": {"product": product(i)}
            for loc in locales
            for i in (250, 251, 252)
        },
    }
    items, result, fetcher = scrape(routes)
    fetched = [u for u in requested(fetcher) if "/products/" in u]
    assert sorted(fetched) == [f"{STORE}/products/p{i}.json" for i in (250, 251, 252)]
    ids = [i["product"]["id"] for i in items]
    assert sorted(ids) == list(range(253))
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_another_locale_copy_is_tried_when_the_first_fails():
    # Each locale's copies are in their own child sitemap, read after the last's fetches
    locales = ["", "/en-ca", "/en-gb"]
    children = [f"{STORE}{loc}/sitemap_products_1.xml" for loc in locales]

    def later(body):
        async def answer(_request):
            await asyncio.sleep(0.05)
            return body

        return answer

    routes = {
        bulk_url(1): products(250),
        bulk_url(2): (500, "boom"),
        SITEMAP: sitemapindex(*children),
        children[0]: urlset(f"{STORE}/products/p250"),
        **{
            child: later(urlset(f"{STORE}{loc}/products/p250"))
            for child, loc in zip(children[1:], locales[1:], strict=True)
        },
        f"{STORE}/products/p250.json": (503, "busy"),
        f"{STORE}/en-ca/products/p250.json": {"product": product(250)},
        f"{STORE}/en-gb/products/p250.json": {"product": product(250)},
    }
    items, result, fetcher = scrape(routes, retries=0)
    assert fetcher.count(f"{STORE}/en-gb/products/p250.json") == 0
    assert sorted(i["product"]["id"] for i in items) == list(range(251))
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_product_whose_every_copy_fails_makes_the_store_partial():
    routes = {
        bulk_url(1): products(250),
        bulk_url(2): (500, "boom"),
        SITEMAP: urlset(f"{STORE}/products/p250", f"{STORE}/en-ca/products/p250"),
        f"{STORE}/products/p250.json": (503, "busy"),
        f"{STORE}/en-ca/products/p250.json": (503, "busy"),
    }
    items, result, _ = scrape(routes, retries=0)
    assert len(items) == 250
    store = result.stores[0]
    assert (store.status, store.complete) == (spy.StoreStatus.partial, False)


def test_translated_copy_of_a_product_already_read_is_not_emitted():
    routes = {
        bulk_url(1): products(250),
        bulk_url(2): (500, "boom"),
        SITEMAP: urlset(f"{STORE}/fr/products/produit-5", f"{STORE}/products/p250"),
        f"{STORE}/fr/products/produit-5.json": {"product": product(5, handle="produit-5")},
        f"{STORE}/products/p250.json": {"product": product(250)},
    }
    items, result, fetcher = scrape(routes)
    assert fetcher.count(f"{STORE}/fr/products/produit-5.json") == 1
    assert sorted(i["product"]["id"] for i in items) == list(range(251))
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_failed_collection_list_page_makes_the_store_partial():
    routes = {
        COLLECTIONS: collection_list(*((f"c{i}", 1) for i in range(250))),
        COLLECTIONS[:-1] + "2": (503, "busy"),
    }
    items, result, _ = scrape(routes, products=False, collections=True)
    assert len(items) == 250
    store = result.stores[0]
    assert (store.status, store.complete) == (spy.StoreStatus.partial, False)


def test_failed_listed_product_makes_the_store_partial():
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: urlset(f"{STORE}/products/a", f"{STORE}/products/b"),
        f"{STORE}/products/a.json": {"product": {"id": 1, "handle": "a"}},
        f"{STORE}/products/b.json": (503, "busy"),
    }
    items, result, _ = scrape(routes)
    assert [i["product"]["handle"] for i in items] == ["a"]
    store = result.stores[0]
    assert (store.status, store.complete) == (spy.StoreStatus.partial, False)


@pytest.mark.parametrize(
    "document",
    [{"errors": "Not Found"}, {"product": None}, {"product": {"title": "no id"}}, []],
    ids=["errors", "null", "no_id", "list"],
)
def test_listed_document_that_is_not_a_product_is_not_emitted(document):
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: urlset(f"{STORE}/products/a", f"{STORE}/products/b"),
        f"{STORE}/products/a.json": {"product": {"id": 1, "handle": "a"}},
        f"{STORE}/products/b.json": document,
    }
    items, result, _ = scrape(routes)
    assert [i["product"]["handle"] for i in items] == ["a"]
    store = result.stores[0]
    assert (store.status, store.complete) == (spy.StoreStatus.partial, False)


def test_every_listed_product_failing_is_an_error_not_empty():
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: urlset(f"{STORE}/products/a", f"{STORE}/products/b"),
        f"{STORE}/products/a.json": (503, "busy"),
        f"{STORE}/products/b.json": {"errors": "Not Found"},
    }
    items, result, _ = scrape(routes)
    assert items == []
    store = result.stores[0]
    assert (store.status, store.complete) == (spy.StoreStatus.error, False)
    assert any("listed products could be read (2 failed)" in e for e in store.errors)


def test_unreadable_store_is_not_complete():
    routes = {bulk_url(1): (503, ""), SITEMAP: (503, "")}
    items, result, _ = scrape(routes)
    assert items == []
    store = result.stores[0]
    assert (store.status, store.complete) == (spy.StoreStatus.unavailable, False)


def test_failed_child_sitemap_makes_the_store_partial():
    first, second = (f"{STORE}/sitemap_products_{n}.xml" for n in (1, 2))
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: sitemapindex(first, second),
        first: urlset(f"{STORE}/products/a"),
        second: (503, "busy"),
        f"{STORE}/products/a.json": {"product": {"id": 1, "handle": "a"}},
    }
    items, result, _ = scrape(routes)
    assert [i["product"]["handle"] for i in items] == ["a"]
    store = result.stores[0]
    assert (store.status, store.complete) == (spy.StoreStatus.partial, False)


def test_listed_product_redirected_off_its_document_counts_as_gone():
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: urlset(f"{STORE}/products/a", f"{STORE}/products/old"),
        f"{STORE}/products/a.json": {"product": {"id": 1, "handle": "a"}},
        f"{STORE}/products/old.json": redirect(f"{STORE}/collections/sale"),
        f"{STORE}/collections/sale": (200, "<html></html>"),
    }
    items, result, _ = scrape(routes)
    assert [i["product"]["handle"] for i in items] == ["a"]
    store = result.stores[0]
    assert (store.status, store.complete) == (spy.StoreStatus.ok, True)


async def test_paused_consumer_bounds_sitemap_fetches():
    """A consumer that stops pulling stops the product fetches within the queue
    and the fetch window, rather than letting every listed product be requested."""
    handles = [f"p{i}" for i in range(400)]
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: urlset(*(f"{STORE}/products/{h}" for h in handles)),
        **{
            f"{STORE}/products/{h}.json": {"product": {"id": i, "handle": h}}
            for i, h in enumerate(handles)
        },
    }
    fetcher = FakeFetcher(routes)
    run = spy.scrape_async(STORE, fetcher_factory=lambda: fetcher, max_items_per_store=110, **FAST)
    async with asyncio.timeout(5), run:
        items = aiter(run)  # held, so the run isn't closed when the loop is left
        await anext(items)
        await asyncio.sleep(0.5)
        fetched = sum(r.url.endswith(".json") and "/products/" in r.url for r in fetcher.requests)
    # The queue, the delivery slot, the consumed item and one window of fetches
    assert fetched <= QUEUE_SIZE + 2 + _shopify.FETCH_CONCURRENCY


# --- Sitemaps robots.txt names ---

ROBOTS = f"{STORE}/robots.txt"
PRODUCTS_SITEMAP = f"{STORE}/products-sitemap.xml"
PAGES_SITEMAP = f"{STORE}/pages-sitemap.xml"
ROBOTS_SITEMAPS = (200, f"User-agent: *\nSitemap: {PRODUCTS_SITEMAP}\nSitemap: {PAGES_SITEMAP}\n")


def test_robots_sitemap_lists_the_products_when_sitemap_xml_is_missing():
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: (404, ""),
        ROBOTS: ROBOTS_SITEMAPS,
        PRODUCTS_SITEMAP: urlset(f"{STORE}/products/a", f"{STORE}/products/b"),
        PAGES_SITEMAP: urlset(f"{STORE}/pages/about"),
        f"{STORE}/products/a.json": {"product": {"id": 1, "handle": "a"}},
        f"{STORE}/products/b.json": {"product": {"id": 2, "handle": "b"}},
    }
    items, result, fetcher = scrape(routes)
    assert sorted(i["product"]["handle"] for i in items) == ["a", "b"]
    assert fetcher.count(PAGES_SITEMAP) == 0
    store = result.stores[0]
    assert (store.status, store.complete) == ("ok", True)
    assert store.products_from is None


def test_robots_sitemap_not_read_when_sitemap_xml_answers():
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: urlset(f"{STORE}/products/a"),
        ROBOTS: ROBOTS_SITEMAPS,
        PRODUCTS_SITEMAP: urlset(f"{STORE}/products/b"),
        f"{STORE}/products/a.json": {"product": {"id": 1, "handle": "a"}},
    }
    items, _, fetcher = scrape(routes)
    assert [i["product"]["handle"] for i in items] == ["a"]
    assert fetcher.count(PRODUCTS_SITEMAP) == 0


def test_robots_sitemap_naming_sitemap_xml_on_another_host_is_not_read_again():
    # robots.txt names the missing /sitemap.xml on the site's www host, which a
    # walk would find gone (or deduped), making an empty store look partial
    www_sitemap = SITEMAP.replace("://", "://www.", 1)
    routes = {
        bulk_url(1): (404, ""),
        SITEMAP: (404, ""),
        ROBOTS: (200, f"User-agent: *\nSitemap: {www_sitemap}\n"),
    }
    items, result, fetcher = scrape(routes)
    assert items == []
    assert fetcher.count(www_sitemap) == 0
    _, unnamed, _ = scrape({**routes, ROBOTS: (200, "User-agent: *\n")})
    store, expected = result.stores[0], unnamed.stores[0]
    assert (store.status, store.complete) == (expected.status, expected.complete)


@pytest.mark.parametrize("ending", ["empty_page", "error_page"])
def test_robots_sitemap_not_read_when_bulk_lists_products(ending):
    # Bulk paging checks its end against /sitemap.xml alone: a 404 there ends it at
    # the empty page, and a bulk list that read products never reads robots.txt's
    routes = {
        bulk_url(1): products(250),
        bulk_url(2): products(0) if ending == "empty_page" else (503, ""),
        SITEMAP: (404, ""),
        ROBOTS: ROBOTS_SITEMAPS,
        PRODUCTS_SITEMAP: product_sitemap(260),
    }
    items, result, fetcher = scrape(routes, retries=0)
    assert len(items) == 250
    assert fetcher.count(PRODUCTS_SITEMAP) == 0
    assert product_documents(fetcher) == []
    store = result.stores[0]
    expected = ("ok", True) if ending == "empty_page" else ("partial", False)
    assert (store.status, store.complete) == expected


# --- Headless stores: product pages when the product .json URLs 404 (#182) ---

HEADLESS_HINT = (
    "products came from product pages; the store's product .json URLs answered 404 or 410"
)


def page_node(name: str) -> dict:
    return {
        "@type": "Product",
        "name": name,
        "offers": {"@type": "Offer", "price": "9.90", "priceCurrency": "USD"},
    }


def listed(n: int) -> list[str]:
    return [f"{STORE}/products/p{i}" for i in range(n)]


def headless_store(n: int, page=None, **extra) -> dict:
    """A store whose /products.json and listed product .json URLs all 404, and
    whose homepage names no myshopify.com domain; its product pages answer ``page``
    (by default a schema.org Product)."""
    routes = {bulk_url(1): (404, ""), SITEMAP: urlset(*listed(n))}
    for i, loc in enumerate(listed(n)):
        routes[loc] = page if page is not None else product_page(page_node(f"Product {i}"))
    return routes | extra


def page_requests(fetcher: FakeFetcher) -> list[str]:
    return [u for u in requested(fetcher) if "/products/" in u and not u.endswith(".json")]


def assert_from_pages(items, store, count):
    assert len(items) == count
    assert {(i["platform"], i["source"]) for i in items} == {("shopify", "product_page")}
    assert (store.status, store.complete) == ("ok", True)
    assert store.products_from == "product pages"
    assert store.hint == HEADLESS_HINT


@pytest.mark.parametrize("n", [8, 3])
def test_headless_store_reads_its_product_pages(n):
    # Fewer products than FETCH_CONCURRENCY are all queued before any answer, so
    # the check runs after the listing ends
    items, result, fetcher = scrape(headless_store(n))
    assert_from_pages(items, result.stores[0], n)
    assert len(product_documents(fetcher)) == n
    assert sorted(i["name"] for i in items) == sorted(f"Product {i}" for i in range(n))


def test_headless_store_stops_requesting_product_json_once_the_check_confirms():
    items, result, fetcher = scrape(headless_store(100))
    assert_from_pages(items, result.stores[0], 100)
    assert len(product_documents(fetcher)) <= (
        _shopify.HEADLESS_CHECK_AFTER[0] + _shopify.FETCH_CONCURRENCY
    )
    pages = page_requests(fetcher)
    assert len(pages) == 101  # every page once, and the probed one twice
    assert set(pages) == set(listed(100))


def test_headless_store_reads_each_product_page_once_across_locales():
    locs = [*listed(4), *(f"{STORE}/en-ca/products/p{i}" for i in range(4))]
    routes = headless_store(4, **{SITEMAP: urlset(*locs)})
    items, result, fetcher = scrape(routes)
    assert_from_pages(items, result.stores[0], 4)
    assert not any("/en-ca/" in u for u in page_requests(fetcher))


def test_store_with_working_bulk_requests_no_product_page():
    items, result, fetcher = scrape(headless_store(3) | catalog(3))
    assert len(items) == 3 and all("source" not in i for i in items)
    assert page_requests(fetcher) == []
    assert result.stores[0].products_from is None


@pytest.mark.parametrize(("n", "gone"), [(8, 6), (60, 40)])
def test_store_with_some_products_gone_keeps_reading_product_json(n, gone):
    routes = headless_store(n, page=(404, ""))
    for i in range(gone, n):
        routes[f"{STORE}/products/p{i}.json"] = {"product": {"id": i, "handle": f"p{i}"}}
    items, result, fetcher = scrape(routes)
    assert len(items) == n - gone
    assert all("source" not in i for i in items)
    # Something was read by the time a check came due, or the one probe 404ed
    assert len(page_requests(fetcher)) <= (0 if n < _shopify.FETCH_CONCURRENCY else 1)
    store = result.stores[0]
    assert store.products_from is None
    assert (store.status, store.complete) == ("ok", True)


def test_store_whose_products_are_all_gone_is_empty_after_a_few_checks():
    items, result, fetcher = scrape(headless_store(60, page=(404, "")))
    assert items == []
    # The checks at 5 and 50 404s while queuing, and one after the listing ends
    assert len(page_requests(fetcher)) <= 3
    assert len(set(page_requests(fetcher))) == len(page_requests(fetcher))
    store = result.stores[0]
    assert store.status == "empty"
    assert store.products_from is None


def test_small_store_whose_products_are_all_gone_is_checked_once():
    items, result, fetcher = scrape(headless_store(3, page=(404, "")))
    assert items == []
    assert len(page_requests(fetcher)) == 1
    assert result.stores[0].status == "empty"


@pytest.mark.parametrize("target", ["/password", "/collections/all"])
def test_product_page_redirected_elsewhere_does_not_switch(target):
    routes = headless_store(8, page=redirect(f"{STORE}{target}", 302))
    routes[f"{STORE}{target}"] = (200, "<html></html>", {"Content-Type": "text/html"})
    items, result, fetcher = scrape(routes)
    assert items == []
    assert len(page_requests(fetcher)) == 1
    assert result.stores[0].status == "empty"
    assert result.stores[0].products_from is None


def test_failed_product_page_check_does_not_switch():
    items, result, fetcher = scrape(
        headless_store(8, page=FetchConnectionError("refused")), retries=0
    )
    assert items == []
    assert len(page_requests(fetcher)) == 1
    assert result.stores[0].status == "empty"


def test_product_read_while_the_check_waits_ends_it():
    async def slow_product(request):
        await asyncio.sleep(0.2)
        return {"product": {"id": 1, "handle": "p0"}}

    routes = headless_store(40, page=(404, ""))
    routes[f"{STORE}/products/p0.json"] = slow_product
    items, result, fetcher = scrape(routes)
    assert [i["product"]["handle"] for i in items] == ["p0"]
    assert page_requests(fetcher) == []
    assert result.stores[0].products_from is None


def test_headless_store_without_product_data_on_its_pages_is_an_error():
    page = (200, "<html><body>rendered in the browser</body></html>", {"Content-Type": "text/html"})
    items, result, _ = scrape(headless_store(8, page=page))
    assert items == []
    store = result.stores[0]
    assert store.status == "error"
    error = store.errors[0].strip().splitlines()[-1]
    assert error.removeprefix("shopify_spy._shopify.ShopifyError: ").startswith(
        "8 listed product .json URLs answered 404 or 410; "
    )
    assert "no schema.org Product JSON-LD or microdata" in error
    for text in (store.hint or "", *store.errors):
        assert "raise bail" not in text and "raise --bail" not in text


def test_headless_store_with_its_products_in_a_robots_txt_sitemap():
    routes = headless_store(
        3,
        **{
            SITEMAP: (404, ""),
            ROBOTS: ROBOTS_SITEMAPS,
            PRODUCTS_SITEMAP: urlset(*listed(3)),
            PAGES_SITEMAP: urlset(f"{STORE}/pages/about"),
        },
    )
    items, result, fetcher = scrape(routes)
    assert_from_pages(items, result.stores[0], 3)
    assert fetcher.count(PAGES_SITEMAP) == 0


def test_item_limit_on_product_pages_keeps_products_from():
    items, result, _ = scrape(headless_store(8), max_items_per_store=2)
    assert len(items) == 2
    store = result.stores[0]
    assert store.products_from == "product pages"
    assert store.finish_reason == "item_limit"


def test_bail_on_product_pages_names_the_product_json_404s():
    probed = False

    async def page(request):
        # The check's request answers at once, the pages read after it never do
        # before bail
        nonlocal probed
        if probed:
            await asyncio.sleep(2)
        probed = True
        return (200, "<html></html>", {"Content-Type": "text/html"})

    items, result, _ = scrape(headless_store(8, page=page), bail=0.5)
    assert items == []
    store = result.stores[0]
    assert store.finish_reason == "bail"
    assert any(
        e.startswith("8 listed product .json URLs answered 404 or 410") and "--bail" in e
        for e in store.errors
    )
