"""With robots.txt ignored, its Crawl-delay and Request-rate pace no request, on
every adapter path, including those that still read robots.txt for its Sitemap: lines."""

import pytest

from shopify_spy._policy import HostSlot
from tests.flow_support import (
    STORE,
    bulk_url,
    magento_url,
    product_page,
    products,
    scrape,
    urlset,
)
from tests.test_magento_flow import page as mg_page
from tests.test_squarespace_flow import SQUARESPACE_ROBOTS, collection, json_url, record
from tests.test_squarespace_flow import store as sq_store

ROBOTS = f"{STORE}/robots.txt"
LISTED = f"{STORE}/maps/main.xml"
PACING = ["Crawl-delay: 0.05", "Request-rate: 1/1s"]


@pytest.fixture
def delays(monkeypatch):
    """Every robots.txt delay set on a host slot during the test."""
    seen = []
    original = HostSlot.set_crawl_delay

    def spy(self, seconds):
        seen.append(seconds)
        original(self, seconds)

    monkeypatch.setattr(HostSlot, "set_crawl_delay", spy)
    return seen


def generic_store(pacing):
    page = f"{STORE}/products/p1"
    node = {"@context": "https://schema.org", "@type": "Product", "name": "P1"}
    return {
        ROBOTS: (200, f"User-agent: *\nDisallow: /\n{pacing}\nSitemap: {LISTED}\n"),
        LISTED: urlset(page),
        page: product_page(node),
    }


@pytest.mark.parametrize("pacing", PACING)
@pytest.mark.parametrize("platform", ["generic", "auto"])
def test_generic_reads_robots_sitemaps_without_their_pacing(delays, platform, pacing):
    items, result, fetcher = scrape(
        generic_store(pacing), platform=platform, respect_robots_txt=False
    )
    assert [i["name"] for i in items] == ["P1"]
    assert result.stores[0].platform == "generic"
    assert fetcher.count(LISTED) == 1
    assert delays == []


def test_generic_obeying_robots_applies_its_pacing(delays):
    routes = generic_store("Crawl-delay: 0.05")
    routes[ROBOTS] = (200, f"User-agent: *\nCrawl-delay: 0.05\nSitemap: {LISTED}\n")
    items, _, _ = scrape(routes, platform="generic")
    assert len(items) == 1
    assert delays and set(delays) == {0.05}


def test_squarespace_format_json_without_robots_pacing(delays):
    routes = sq_store(
        1,
        robots=SQUARESPACE_ROBOTS + "Crawl-delay: 0.05\n",
        json=collection(record("tee")),
    )
    items, _, fetcher = scrape(routes, platform="squarespace", respect_robots_txt=False)
    assert [i["source"] for i in items] == ["format_json"]
    assert fetcher.count(json_url("/shop")) == 1
    assert delays == []


def test_magento_query_rule_and_pacing_ignored(delays):
    routes = {ROBOTS: (200, "User-agent: *\nDisallow: /*?\nCrawl-delay: 0.05\n")}
    routes[magento_url(1)] = mg_page(3)
    items, result, _ = scrape(routes, platform="magento", respect_robots_txt=False)
    assert len(items) == 3
    assert not result.stores[0].query_disallowed
    assert delays == []


def test_shopify_without_robots_pacing(delays):
    routes = {ROBOTS: (200, "User-agent: *\nCrawl-delay: 0.05\n"), bulk_url(1): products(2)}
    items, _, _ = scrape(routes, platform="shopify", respect_robots_txt=False)
    assert len(items) == 2
    assert delays == []
