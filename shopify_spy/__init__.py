"""Scrape product and collection data from Shopify, WooCommerce, Magento, BigCommerce,
Squarespace, Wix and other stores.

Scripts::

    import shopify_spy as spy

    run = spy.scrape(["a.com", "b.com"], on_failure="warn")
    spy.write_items(run, "products.jsonl")
    for store in run.result.failed:
        print(store.input_url, store.status, store.hint)

Async code and notebooks::

    async for item in spy.scrape_async("a.com"):
        ...
"""

import logging

from shopify_spy._api import (
    AsyncScrapeRun,
    ScrapeOptions,
    ScrapeRun,
    ScrapeWarning,
    scrape,
    scrape_async,
)
from shopify_spy._export import ItemWriter, write_items, write_status
from shopify_spy._results import RunResult, ScrapeFailed, StoreResult, StoreStatus
from shopify_spy._summary import ItemSummary, summarize
from shopify_spy._types import (
    BigCommerceProductItem,
    GenericProductItem,
    MagentoProductItem,
    PrestaShopProductItem,
    ShopifyCollectionItem,
    ShopifyProductItem,
    SquarespaceProductItem,
    WixProductItem,
    WooCommerceProductItem,
)
from shopify_spy._utils import read_url_file

# The library never prints; configure the "shopify_spy" logger to see its logs
logging.getLogger("shopify_spy").addHandler(logging.NullHandler())

__all__ = [
    "AsyncScrapeRun",
    "BigCommerceProductItem",
    "ItemSummary",
    "ItemWriter",
    "GenericProductItem",
    "MagentoProductItem",
    "PrestaShopProductItem",
    "RunResult",
    "ScrapeFailed",
    "ScrapeOptions",
    "ScrapeRun",
    "ScrapeWarning",
    "ShopifyCollectionItem",
    "ShopifyProductItem",
    "SquarespaceProductItem",
    "StoreResult",
    "StoreStatus",
    "WixProductItem",
    "WooCommerceProductItem",
    "read_url_file",
    "scrape",
    "scrape_async",
    "summarize",
    "write_items",
    "write_status",
]
