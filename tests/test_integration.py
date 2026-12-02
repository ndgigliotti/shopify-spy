"""Live checks against real stores. Run with: uv run pytest -m integration"""

import pytest

import shopify_spy as spy

pytestmark = pytest.mark.integration


def test_shopify_store_live():
    item = spy.scrape("https://www.snowdevil.ca", platform="shopify", max_items_per_store=1).first()
    assert item["product"]["handle"]
    assert item["store"] == "www.snowdevil.ca"
    assert item["url"].endswith(".json")


def test_shopify_collections_live():
    result = spy.scrape(
        "https://www.snowdevil.ca",
        platform="shopify",
        products=False,
        collections=True,
        max_items_per_store=1,
    ).collect()
    (item,) = result.items
    handle = item["collection"]["handle"]
    assert item["url"] == f"https://www.snowdevil.ca/collections/{handle}.json"
    assert item["store"] == "www.snowdevil.ca"
    assert result.stores[0].status == "ok"


def test_woocommerce_store_live():
    item = spy.scrape(
        "https://porterandyork.com", platform="woocommerce", max_items_per_store=1
    ).first()
    assert item["name"]
    assert item["store"] == "porterandyork.com"
    assert spy.summarize(item).currency


def test_magento_store_live():
    item = spy.scrape("https://www.vitamix.com", platform="magento", max_items_per_store=1).first()
    assert item["name"]
    assert item["store"] == "www.vitamix.com"
    assert spy.summarize(item).currency


def test_bigcommerce_store_live():
    store = "https://eshopping-industrial-demo.mybigcommerce.com"
    item = spy.scrape(store, platform="bigcommerce", max_items_per_store=1).first()
    assert item["name"]
    assert item["store"] == "eshopping-industrial-demo.mybigcommerce.com"


def test_generic_store_live():
    # A BigCommerce demo store: its /xmlsitemap.php lists product pages with JSON-LD
    url = "https://cornerstone-light-demo.mybigcommerce.com"
    item = spy.scrape(url, platform="generic", max_items_per_store=1).first()
    assert item["name"]
    assert item["store"] == "cornerstone-light-demo.mybigcommerce.com"
    assert item["html_url"].startswith(f"{url}/")
    assert spy.summarize(item).currency


def test_squarespace_store_live():
    # Squarespace's demo store; robots.txt obeyed, so read from its product pages
    url = "https://hester-demo.squarespace.com"
    item = spy.scrape(url, platform="squarespace", max_items_per_store=1).first()
    assert item["name"]
    assert item["platform"] == "squarespace"
    assert item["source"] == "product_page"
    assert item["store"] == "hester-demo.squarespace.com"
    assert "/p/" in item["html_url"]


@pytest.mark.parametrize(
    "url", ["https://www.mollybracken.com", "https://www.conceptstorephoto.fr", "https://surf.inc"]
)
def test_prestashop_store_live(url):
    # PrestaShop 1.7/8 stores whose homepage links default-shape categories that
    # answer listing JSON
    result = spy.scrape(
        url,
        platform="prestashop",
        max_items_per_store=2,
        throttle_min_delay=2,
        retries=0,
        rotate=False,
    ).collect()
    (store,) = result.stores
    assert store.status == "ok"
    assert result.items
    for item in result.items:
        assert item["platform"] == "prestashop"
        assert item["source"] == "category_listing"
        assert item["name"]
        assert spy.summarize(item).min_price is not None


# The stores that answered the catalog API in the #147 live check, plus a GBP store
# served from Wix's own front end rather than Cloudflare. The API is undocumented,
# so this canary is the first sign of a change; it is paced to the live-check
# budget: 3 s between requests, no retry, one browser profile.
@pytest.mark.parametrize(
    "store",
    ["www.liliarnold.com", "www.coalandcanary.com", "www.izzywheels.com", "www.gaystheword.co.uk"],
)
def test_wix_store_live(store):
    url = f"https://{store}"
    result = spy.scrape(
        url,
        platform="wix",
        max_items_per_store=1,
        throttle_min_delay=3,
        retries=0,
        rotate=False,
    ).collect()
    (item,) = result.items
    assert item["name"]
    assert item["platform"] == "wix"
    assert item["source"] == "catalog_api"
    assert item["store"] == store
    assert item["html_url"].startswith(f"{url}/")
    assert spy.summarize(item).currency
    assert result.stores[0].status == "ok"
