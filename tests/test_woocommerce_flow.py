"""WooCommerce adapter flows through spy.scrape with a FakeFetcher (plan §3.3)."""

import asyncio
import json
import time

import pytest

from shopify_spy._fetch import FakeFetcher, FetchConnectionError, FetcherCapabilities
from shopify_spy._woocommerce import get_variations_url
from tests.flow_support import STORE, redirect, requested, scrape, woo_url


def woo_product(i, images=1):
    return {
        "id": i,
        "name": f"Product {i}",
        "permalink": f"{STORE}/product/p{i}/",
        "images": [{"id": j, "src": f"https://cdn.test/{i}-{j}.jpg"} for j in range(images)],
    }


def page(n, start=0):
    return [woo_product(i) for i in range(start, start + n)]


def scrape_woo(routes, **options):
    return scrape(routes, platform="woocommerce", **options)


def test_paginates_until_empty_page():
    routes = {woo_url(1): page(100), woo_url(2): page(3, 100), woo_url(3): []}
    items, result, fetcher = scrape_woo(routes)
    assert len(items) == 103
    assert fetcher.count(woo_url(3)) == 1
    assert fetcher.count(woo_url(4)) == 0
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_total_pages_header_ends_paging_without_an_empty_page():
    # Stores send X-WP-TotalPages; the page past it would cost a request (#180)
    def last_of(n, products):
        return (200, json.dumps(products), {"X-WP-TotalPages": str(n)})

    routes = {woo_url(1): last_of(2, page(100)), woo_url(2): last_of(2, page(3, 100))}
    items, result, fetcher = scrape_woo(routes)
    assert len(items) == 103
    assert fetcher.count(woo_url(3)) == 0
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_short_page_does_not_stop_pagination():
    # Unlike Shopify's bulk endpoint, only an empty page ends WooCommerce paging
    # without X-WP-TotalPages
    routes = {woo_url(1): page(2), woo_url(2): page(1, 2), woo_url(3): []}
    items, _, fetcher = scrape_woo(routes)
    assert len(items) == 3
    assert fetcher.count(woo_url(3)) == 1


def test_item_shape_without_images():
    items, _, _ = scrape_woo({woo_url(1): [woo_product(0)], woo_url(2): []})
    assert items == [
        {**woo_product(0), "store": "shop.test", "platform": "woocommerce", "image_urls": []}
    ]
    assert "url" not in items[0]


def test_item_image_urls_from_images_src(tmp_path):
    routes = {woo_url(1): [woo_product(0, images=2)], woo_url(2): []}
    items, _, _ = scrape_woo(routes, images=True, images_dir=tmp_path)
    assert items[0]["image_urls"] == ["https://cdn.test/0-0.jpg", "https://cdn.test/0-1.jpg"]
    assert "url" not in items[0]
    assert items[0]["store"] == "shop.test"


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ((500, "boom"), "status 500"),
        ((404, ""), "status 404"),
        ((429, ""), "status 429"),
        ((200, "<html>"), "not JSON"),
        ((200, "{}"), "no product list"),
        (FetchConnectionError("reset"), "reset"),
    ],
    ids=["server_error", "not_found", "rate_limited", "non_json", "not_a_list", "transport"],
)
def test_error_on_later_page_ends_store(failure, reason):
    routes = {woo_url(1): page(2), woo_url(2): failure, woo_url(3): page(2, 50)}
    items, result, fetcher = scrape_woo(routes)
    assert len(items) == 2
    assert fetcher.count(woo_url(3)) == 0
    assert fetcher.count(f"{STORE}/sitemap.xml") == 0  # no fallback
    [s] = result.stores
    assert (s.status, s.complete) == ("partial", False)
    assert s.stop_note.startswith(f"stopped at {woo_url(2)} (page 2): ")
    assert reason in s.stop_note


def test_later_page_repeating_earlier_products_is_partial():
    # A server that ignores `page` serves page 1 again
    routes = {woo_url(1): page(2), woo_url(2): page(2), woo_url(3): page(2, 50)}
    items, result, fetcher = scrape_woo(routes)
    assert len(items) == 2
    assert fetcher.count(woo_url(3)) == 0
    [s] = result.stores
    assert (s.status, s.complete) == ("partial", False)
    assert s.stop_note == (f"stopped at {woo_url(2)} (page 2): the page repeated earlier products")


def test_later_page_redirecting_to_an_earlier_one_is_partial():
    routes = {woo_url(1): page(2), woo_url(2): redirect(woo_url(1))}
    items, result, _ = scrape_woo(routes)
    assert len(items) == 2
    [s] = result.stores
    assert (s.status, s.complete) == ("partial", False)
    reason = "redirected to a page already fetched"
    assert s.stop_note == f"stopped at {woo_url(2)} (page 2): {reason}"


def test_non_json_first_page_ends_store():
    items, result, fetcher = scrape_woo({woo_url(1): (200, "<html>maintenance</html>")})
    assert items == []
    assert fetcher.count(woo_url(2)) == 0
    assert result.stores[0].status == "empty"


def test_shopify_hint_after_404():
    routes = {woo_url(1): (404, ""), f"{STORE}/products.json": {"products": [{"id": 1}]}}
    items, result, _ = scrape_woo(routes)
    assert items == []
    store = result.stores[0]
    assert store.status == "not_found"
    assert store.hint is not None
    assert "shopify" in store.hint.lower()


def test_no_hint_when_products_json_absent():
    _, result, _ = scrape_woo({woo_url(1): (404, "")})
    assert result.stores[0].hint is None


def test_pages_are_sorted_by_id():
    # The fake answers only the orderby=id URLs that woo_url builds
    items, _, fetcher = scrape_woo({woo_url(1): page(2), woo_url(2): []})
    assert len(items) == 2
    assert fetcher.count(woo_url(2)) == 1


def test_falls_back_to_default_order_when_orderby_id_rejected():
    default = f"{STORE}/wp-json/wc/store/v1/products?per_page=100&page="
    routes = {
        woo_url(1): (400, '{"code": "rest_invalid_param"}'),
        f"{default}1": page(2),
        f"{default}2": page(1, 2),
        f"{default}3": [],
    }
    items, result, fetcher = scrape_woo(routes)
    assert len(items) == 3
    assert fetcher.count(f"{default}3") == 1
    assert fetcher.count(woo_url(2)) == 0
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_other_400_on_first_page_ends_store():
    # A WAF or bot block, not an unsupported orderby: no second request
    default = f"{STORE}/wp-json/wc/store/v1/products?per_page=100&page=1"
    items, result, fetcher = scrape_woo({woo_url(1): (400, "<html>Bad Request</html>")})
    assert items == []
    assert fetcher.count(default) == 0
    assert result.stores[0].responses_by_status == {400: 1}


def test_400_on_later_page_ends_store():
    routes = {woo_url(1): page(2), woo_url(2): (400, ""), woo_url(3): page(2, 50)}
    items, result, fetcher = scrape_woo(routes)
    assert len(items) == 2
    assert fetcher.count(woo_url(3)) == 0
    assert not result.stores[0].complete
    assert result.stores[0].stop_note == f"stopped at {woo_url(2)} (page 2): status 400"


def test_limit_stops_exactly():
    routes = {woo_url(1): page(100), woo_url(2): page(100, 100)}
    items, result, fetcher = scrape_woo(routes, max_items_per_store=5)
    assert len(items) == 5
    assert fetcher.count(woo_url(2)) == 0
    assert result.stores[0].finish_reason == "item_limit"


def variable(i, *variation_ids):
    entries = [{"id": v, "attributes": [{"name": "Size", "value": f"s{v}"}]} for v in variation_ids]
    return woo_product(i) | {"type": "variable", "variations": entries}


def variation(v, parent, price="100"):
    return {
        "id": v,
        "parent": parent,
        "type": "variation",
        "sku": f"SKU-{v}",
        "is_in_stock": True,
        "prices": {"price": price, "regular_price": price, "currency_minor_unit": 2},
        "attributes": [],
        "variation": f"Size: s{v}",
    }


def lost_note(lost, wanted, reasons):
    return (
        f"{lost} of {wanted} variations kept only their ID and attributes "
        f"(no price, SKU or stock): {reasons}"
    )


def variations_url(*parents, page=1):
    return get_variations_url(STORE, list(parents), page)


def test_variations_replace_their_entries():
    routes = {
        woo_url(1): [variable(1, 10, 11), woo_product(2), variable(3, 30)],
        variations_url(1, 3): [variation(11, 1, "250"), variation(10, 1), variation(30, 3)],
        woo_url(2): [],
    }
    items, result, fetcher = scrape_woo(routes)
    assert len(items) == 3
    first = items[0]["variations"]
    # The record, with the listing's attributes in place of its own empty list
    assert first[0] == variation(10, 1) | {"attributes": [{"name": "Size", "value": "s10"}]}
    assert [v["sku"] for v in first] == ["SKU-10", "SKU-11"]
    assert items[2]["variations"][0]["prices"]["price"] == "100"
    assert fetcher.count(variations_url(1, 3)) == 1
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete
    assert result.stores[0].stop_note is None


def test_no_variation_request_without_variations():
    items, _, fetcher = scrape_woo({woo_url(1): page(3), woo_url(2): []})
    assert len(items) == 3
    assert requested(fetcher) == [woo_url(1), woo_url(2)]


def test_variation_listing_pages():
    ids = list(range(1000, 1101))
    routes = {
        woo_url(1): [variable(1, *ids)],
        variations_url(1): [variation(v, 1) for v in ids[:100]],
        variations_url(1, page=2): [variation(ids[100], 1)],
        woo_url(2): [],
    }
    items, result, fetcher = scrape_woo(routes)
    assert all("prices" in v for v in items[0]["variations"])
    assert fetcher.count(variations_url(1, page=2)) == 1
    assert fetcher.count(variations_url(1, page=3)) == 0
    [s] = result.stores
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)


def test_variation_listing_ignoring_the_filter_stops():
    # A server that ignores type/parent pages its whole catalog; nothing matches, so stop
    routes = {
        woo_url(1): [variable(1, 10)],
        variations_url(1): page(100, 500),
        variations_url(1, page=2): page(100, 600),
        woo_url(2): [variable(2, 20)],
        variations_url(2): page(100, 500),
        woo_url(3): [],
    }
    items, result, fetcher = scrape_woo(routes)
    assert items[0]["variations"] == variable(1, 10)["variations"]
    assert fetcher.count(variations_url(1, page=2)) == 0
    assert fetcher.count(variations_url(2)) == 0  # and later pages don't ask again
    [s] = result.stores
    assert (s.status, s.complete) == ("partial", False)
    assert s.stop_note == lost_note(2, 2, "the store ignored the variation filter")


@pytest.mark.parametrize(
    ("failure", "refused", "reason"),
    [
        ((403, "<html>Forbidden</html>"), True, "status 403"),
        ((200, "<html>"), True, "not a JSON list"),
        ((200, "{}"), True, "not a JSON list"),
        ((500, ""), False, "status 500"),
        (FetchConnectionError("connection dropped"), False, "connection dropped"),
    ],
    ids=["forbidden", "non_json", "not_a_list", "server_error", "transport"],
)
def test_variation_listing_failure_keeps_the_entries(failure, refused, reason):
    routes = {
        woo_url(1): [variable(1, 10), woo_product(2)],
        variations_url(1): failure,
        woo_url(2): [variable(3, 30)],
        variations_url(3): [variation(30, 3)],
        woo_url(3): [],
    }
    items, result, fetcher = scrape_woo(routes)
    assert len(items) == 3
    assert items[0]["variations"] == variable(1, 10)["variations"]
    # A refusal holds for the store; a transient failure leaves later pages to try
    assert fetcher.count(variations_url(3)) == (0 if refused else 1)
    assert ("prices" in items[2]["variations"][0]) is not refused
    store = result.stores[0]
    assert store.status == "partial"
    assert store.complete is False
    assert store.responses_by_status == {200: 3}  # variation listings aren't counted
    # Skipped after a refusal, the later page's variation is lost too
    lost = 2 if refused else 1
    assert store.stop_note.startswith(lost_note(lost, 2, ""))
    assert reason in store.stop_note


def test_refused_variation_listing_is_not_retried_and_keeps_the_user_agent():
    routes = {
        woo_url(1): [variable(1, 10)],
        variations_url(1): (403, "<html>Forbidden</html>"),
        woo_url(2): [],
    }
    _, _, fetcher = scrape_woo(routes)
    assert fetcher.count(variations_url(1)) == 1
    assert len({r.identity.user_agent for r in fetcher.requests}) == 1


def test_refused_variation_listing_is_not_retried_by_a_browser_transport():
    # Browsers don't rotate identities, so their retry policy has no rotate statuses
    fetcher = FakeFetcher(
        {
            woo_url(1): [variable(1, 10)],
            variations_url(1): (403, "<html>Forbidden</html>"),
            woo_url(2): [],
        }
    )
    fetcher.capabilities = FetcherCapabilities(applies_identity_headers=False)
    scrape_woo(fetcher)
    assert fetcher.count(variations_url(1)) == 1


def test_variation_listing_pages_past_a_capped_per_page():
    # A store that caps per_page below 100: short pages aren't the last
    routes = {
        woo_url(1): [variable(1, 10, 11, 12)],
        variations_url(1): [variation(10, 1), variation(11, 1)],
        variations_url(1, page=2): [variation(12, 1)],
        woo_url(2): [],
    }
    items, _, fetcher = scrape_woo(routes)
    assert [v["sku"] for v in items[0]["variations"]] == ["SKU-10", "SKU-11", "SKU-12"]
    assert fetcher.count(variations_url(1, page=3)) == 0


def test_repeated_variation_listing_is_fetched_again():
    # Pages in the default order can repeat the last page's variable products
    default = f"{STORE}/wp-json/wc/store/v1/products?per_page=100&page="
    unsorted = get_variations_url(STORE, [1], by_id=False)
    routes = {
        woo_url(1): (400, '{"code": "rest_invalid_param"}'),
        f"{default}1": [variable(1, 10)],
        f"{default}2": [variable(1, 10), woo_product(2)],
        f"{default}3": [],
        unsorted: [variation(10, 1)],
    }
    items, _, fetcher = scrape_woo(routes)
    assert fetcher.count(unsorted) == 2
    assert all("prices" in i["variations"][0] for i in items if i["id"] == 1)


def test_variation_listing_follows_the_product_pages_host():
    other = "https://www.shop.test"
    routes = {
        woo_url(1): redirect(woo_url(1, other)),
        woo_url(1, other): [variable(1, 10)],
        get_variations_url(other, [1]): [variation(10, 1)],
        woo_url(2, other): [],
    }
    items, _, fetcher = scrape_woo(routes)
    assert "prices" in items[0]["variations"][0]
    assert fetcher.count(variations_url(1)) == 0


def test_odd_variation_ids_do_not_fail_the_store():
    product = variable(1, 10) | {"variations": [{"id": [9]}, {"id": 10, "attributes": []}]}
    routes = {
        woo_url(1): [product],
        variations_url(1): [variation({"x": 1}, 1), variation(10, 1)],
        woo_url(2): [],
    }
    items, result, _ = scrape_woo(routes)
    assert result.stores[0].status == "ok"
    assert items[0]["variations"][0] == {"id": [9]}
    assert items[0]["variations"][1]["sku"] == "SKU-10"


def test_variation_listing_blocked_by_robots():
    routes = {
        f"{STORE}/robots.txt": (200, "User-agent: *\nDisallow: /*type=variation"),
        woo_url(1): [variable(1, 10)],
        variations_url(1): [variation(10, 1)],
        woo_url(2): [],
    }
    items, result, fetcher = scrape_woo(routes)
    assert items[0]["variations"] == variable(1, 10)["variations"]
    assert fetcher.count(variations_url(1)) == 0
    assert result.stores[0].status == "partial"
    assert result.stores[0].robots_disallowed == 0
    assert result.stores[0].stop_note == lost_note(1, 1, "blocked by robots.txt")


def test_limit_skips_variations_of_cut_off_products():
    routes = {
        woo_url(1): [variable(1, 10), variable(2, 20), variable(3, 30)],
        variations_url(1, 2): [variation(10, 1), variation(20, 2)],
    }
    items, result, fetcher = scrape_woo(routes, max_items_per_store=2)
    assert len(items) == 2
    assert all("prices" in i["variations"][0] for i in items)
    assert [r for r in requested(fetcher) if "type=variation" in r] == [variations_url(1, 2)]
    assert result.stores[0].finish_reason == "item_limit"


def test_slow_variation_listing_does_not_use_up_bail():
    routes = {
        woo_url(1): [variable(1, 10)],
        variations_url(1): hang,
        woo_url(2): [variable(2, 20)],
        variations_url(2): [variation(20, 2)],
        woo_url(3): [],
    }
    started = time.monotonic()
    items, result, fetcher = scrape_woo(routes, bail=1)
    assert time.monotonic() - started < 5
    assert items[0]["variations"] == variable(1, 10)["variations"]
    # A single-parent listing has no narrower one to try, so it's asked for once
    assert fetcher.count(variations_url(1)) == 1
    # Bail no longer applies once an item is out, so the next page tries again
    assert "prices" in items[1]["variations"][0]
    [s] = result.stores
    assert (s.status, s.complete) == ("partial", False)
    assert s.stop_note == lost_note(1, 2, "too slow before the first item")


@pytest.mark.parametrize("status", [408, 429, 430])
def test_throttled_variation_listing_is_tried_again_later(status):
    routes = {
        woo_url(1): [variable(1, 10)],
        variations_url(1): (status, ""),
        woo_url(2): [variable(2, 20)],
        variations_url(2): [variation(20, 2)],
        woo_url(3): [],
    }
    items, result, _ = scrape_woo(routes)
    assert items[0]["variations"] == variable(1, 10)["variations"]
    assert "prices" in items[1]["variations"][0]
    assert result.stores[0].stop_note == lost_note(1, 2, f"status {status}")


def test_failure_past_the_first_listing_page_is_not_a_refusal():
    routes = {
        woo_url(1): [variable(1, 10, 11)],
        variations_url(1): [variation(10, 1)],  # 11 is hidden: no record
        variations_url(1, page=2): (400, '{"code": "rest_post_invalid_page_number"}'),
        woo_url(2): [variable(2, 20)],
        variations_url(2): [variation(20, 2)],
        woo_url(3): [],
    }
    items, result, _ = scrape_woo(routes)
    assert "prices" in items[0]["variations"][0]
    assert "prices" in items[1]["variations"][0]
    # 11 is hidden by the store, not lost
    [s] = result.stores
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)


def test_total_pages_header_ends_the_listing():
    routes = {
        woo_url(1): [variable(1, 10, 11)],
        variations_url(1): (200, json.dumps([variation(10, 1)]), {"X-WP-TotalPages": "1"}),
        woo_url(2): [],
    }
    _, result, fetcher = scrape_woo(routes)
    assert fetcher.count(variations_url(1, page=2)) == 0
    [s] = result.stores
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)


def test_a_listing_ending_on_an_empty_page_hides_the_missing_variation():
    routes = {
        woo_url(1): [variable(1, 10, 11)],
        variations_url(1): [variation(10, 1)],
        variations_url(1, page=2): [],
        woo_url(2): [],
    }
    _, result, _ = scrape_woo(routes)
    [s] = result.stores
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)


def test_a_listing_repeating_its_first_page_loses_the_rest():
    # A server that ignores `page` answers page 2 with page 1 again
    routes = {
        woo_url(1): [variable(1, 10, 11)],
        variations_url(1): [variation(10, 1)],
        variations_url(1, page=2): [variation(10, 1)],
        woo_url(2): [variable(2, 20)],
        variations_url(2): [variation(20, 2)],
        woo_url(3): [],
    }
    items, result, _ = scrape_woo(routes)
    assert "prices" in items[1]["variations"][0]  # later pages still ask
    [s] = result.stores
    assert (s.status, s.complete) == ("partial", False)
    assert s.stop_note == lost_note(1, 3, "the listing repeated a page")


def test_a_later_listing_page_failing_loses_its_variations():
    routes = {
        woo_url(1): [variable(1, 10, 11)],
        variations_url(1): [variation(10, 1)],
        variations_url(1, page=2): (500, ""),
        woo_url(2): [],
    }
    _, result, _ = scrape_woo(routes, retries=0)
    [s] = result.stores
    assert (s.status, s.complete) == ("partial", False)
    assert s.stop_note == lost_note(1, 2, "status 500")


async def hang(request):
    await asyncio.sleep(30)


def test_timed_out_batch_emits_the_first_product_then_retries_the_rest():
    routes = {
        woo_url(1): [variable(1, 10), variable(2, 20)],
        variations_url(1, 2): hang,
        variations_url(1): hang,
        variations_url(2): [variation(20, 2)],
        woo_url(2): [],
    }
    started = time.monotonic()
    items, result, fetcher = scrape_woo(routes, bail=1)
    assert time.monotonic() - started < 5
    assert [i["id"] for i in items] == [1, 2]
    assert items[0]["variations"] == variable(1, 10)["variations"]
    assert "prices" in items[1]["variations"][0]
    assert fetcher.count(variations_url(1)) == 1
    [s] = result.stores
    assert (s.status, s.complete) == ("partial", False)
    assert "1 of 2 variations" in s.stop_note
    assert "too slow before the first item" in s.stop_note


def test_timed_out_batch_reads_the_first_products_own_listing():
    routes = {
        woo_url(1): [variable(1, 10), variable(2, 20)],
        variations_url(1, 2): hang,
        variations_url(1): [variation(10, 1)],
        variations_url(2): [variation(20, 2)],
        woo_url(2): [],
    }
    items, result, _ = scrape_woo(routes, bail=1)
    assert [i["id"] for i in items] == [1, 2]
    assert all("prices" in i["variations"][0] for i in items)
    [s] = result.stores
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)


def test_timed_out_own_listing_counts_only_the_variations_it_missed():
    routes = {
        woo_url(1): [variable(1, 10, 11), variable(2, 20)],
        variations_url(1, 2): hang,
        variations_url(1): [variation(10, 1)],
        variations_url(1, page=2): hang,
        variations_url(2): [variation(20, 2)],
        woo_url(2): [],
    }
    items, result, _ = scrape_woo(routes, bail=1)
    assert [i["id"] for i in items] == [1, 2]
    assert "prices" in items[0]["variations"][0]
    assert "prices" not in items[0]["variations"][1]
    [s] = result.stores
    assert (s.status, s.complete) == ("partial", False)
    assert s.stop_note == lost_note(1, 3, "too slow before the first item")


def test_timed_out_batch_emits_a_product_in_hand_first():
    calls = []

    async def slow_once(request):
        calls.append(request)
        if len(calls) == 1:
            await asyncio.sleep(30)
        return 200, json.dumps([variation(10, 1), variation(20, 2)])

    routes = {
        woo_url(1): [variable(1, 10), woo_product(5), variable(2, 20)],
        variations_url(1, 2): slow_once,
        woo_url(2): [],
    }
    items, result, fetcher = scrape_woo(routes, bail=1)
    # The product without variations goes first, lifting bail; the retry fills the rest
    assert [i["id"] for i in items] == [5, 1, 2]
    assert all("prices" in items[i]["variations"][0] for i in (1, 2))
    assert fetcher.count(variations_url(1)) == 0
    [s] = result.stores
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)


def test_timed_out_batch_whose_retry_fails_counts_both_reasons():
    routes = {
        woo_url(1): [variable(1, 10), variable(2, 20)],
        variations_url(1, 2): hang,
        variations_url(1): hang,
        variations_url(2): (500, ""),
        woo_url(2): [],
    }
    items, result, _ = scrape_woo(routes, bail=1, retries=0)
    assert [i["id"] for i in items] == [1, 2]
    [s] = result.stores
    assert (s.status, s.complete) == ("partial", False)
    assert s.stop_note == lost_note(2, 2, "too slow before the first item, status 500")


def test_item_limit_inside_a_page_keeps_the_lost_variations_note():
    routes = {
        woo_url(1): [variable(1, 10), variable(2, 20)],
        variations_url(1): (403, ""),
    }
    items, result, _ = scrape_woo(routes, max_items_per_store=1)
    assert len(items) == 1
    [s] = result.stores
    assert s.finish_reason == "item_limit"
    assert s.stop_note == lost_note(1, 1, "status 403")


def test_item_limit_inside_a_timed_out_page_keeps_the_lost_variations_note():
    routes = {woo_url(1): [variable(1, 10), variable(2, 20)], variations_url(1): hang}
    items, result, _ = scrape_woo(routes, max_items_per_store=1, bail=1)
    assert len(items) == 1
    [s] = result.stores
    assert s.finish_reason == "item_limit"
    assert s.stop_note == lost_note(1, 1, "too slow before the first item")


def test_variation_ids_match_across_types():
    product = variable(1) | {"variations": [{"id": "10", "attributes": []}]}
    routes = {woo_url(1): [product], variations_url(1): [variation(10, 1)], woo_url(2): []}
    items, _, _ = scrape_woo(routes)
    assert items[0]["variations"][0]["sku"] == "SKU-10"
