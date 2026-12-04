"""Generic platform flows through spy.scrape with a FakeFetcher."""

import asyncio
import logging
import re
import time

import pytest

import shopify_spy as spy
from shopify_spy import _generic as generic
from shopify_spy import _runner as runner
from shopify_spy._fetch import FakeFetcher, FetchConnectionError, Seq
from shopify_spy._frontier import UNLIKELY_SEGMENTS
from shopify_spy._generic import (
    DEAD_AFTER,
    DRY_PAGES,
    FETCH_CONCURRENCY,
    HINT_AFTER,
    PROBE_PAGES,
    READ_AHEAD,
    SAME_ANSWER_PAGES,
)
from shopify_spy._magento import STORE_CONFIG_PATH
from tests.flow_support import (
    BOT_CHECK,
    FAST,
    PERIMETERX_PAGE,
    STORE,
    product_page,
    redirect,
    requested,
    scrape,
    sitemapindex,
    urlset,
)

ROBOTS = f"{STORE}/robots.txt"
SITEMAP = f"{STORE}/sitemap.xml"
SHOPIFY = {"products": []}
WOOCOMMERCE = {"namespaces": ["wc/store/v1"]}
MAGENTO = {"data": {"storeConfig": {"store_name": "Default Store View"}}}
STORE_CONFIG = f"{STORE}{STORE_CONFIG_PATH}"


def url(i, store=STORE):
    return f"{store}/products/p{i}"


def node(i, store=STORE, **extra):
    return {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": f"Product {i}",
        "sku": f"SKU{i}",
        "url": url(i, store),
        "image": f"https://cdn.test/{i}.jpg",
        "offers": {
            "@type": "Offer",
            "price": "10.00",
            "priceCurrency": "USD",
            "availability": "https://schema.org/InStock",
        },
        **extra,
    }


def blank_page():
    return 200, "<html><body><div id='app'></div></body></html>", {"Content-Type": "text/html"}


def store(n, start=0, sitemap_url=SITEMAP, page=None):
    """A flat sitemap listing ``n`` product pages; ``page(i)`` overrides each page."""
    locs = [url(i) for i in range(start, start + n)]
    routes = {sitemap_url: urlset(*locs)}
    for i in range(start, start + n):
        routes[url(i)] = page(i) if page else product_page(node(i))
    return routes


def spread(n, segments=10):
    """``n`` page URLs over ``segments`` first path segments, interleaved, so that no
    URL shape gets the ``DEAD_AFTER`` pages that would drop it before the limit a
    test is about."""
    return [f"{STORE}/s{i % segments}/page{i}" for i in range(n)]


def pages_store(locs, page=lambda loc: blank_page()):
    """A flat sitemap listing ``locs``; ``page(loc)`` answers each."""
    return {SITEMAP: urlset(*locs), **{loc: page(loc) for loc in locs}}


def scrape_ld(routes, **options):
    return scrape(routes, platform="generic", **options)


def pages_requested(fetcher):
    return [u for u in requested(fetcher) if "/products/" in u]


def slow(spec, seconds):
    async def respond(request):
        await asyncio.sleep(seconds)
        return spec

    return respond


# --- Finding the sitemaps ---


def test_robots_sitemap_read_before_well_known_paths():
    routes = {
        ROBOTS: (200, f"User-agent: *\nSitemap: {STORE}/maps/main.xml\n"),
        f"{STORE}/maps/main.xml": urlset(url(0)),
        url(0): product_page(node(0)),
        **store(2, start=10),
    }
    items, result, fetcher = scrape_ld(routes)
    assert [i["name"] for i in items] == ["Product 0"]
    assert fetcher.count(SITEMAP) == 0
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_relative_robots_sitemap_resolved_against_robots_url():
    routes = {
        ROBOTS: (200, "User-agent: *\nSitemap: /sitemaps/index.xml\n"),
        f"{STORE}/sitemaps/index.xml": sitemapindex(f"{STORE}/sitemaps/products.xml"),
        **store(2, sitemap_url=f"{STORE}/sitemaps/products.xml"),
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 2
    assert requested(fetcher)[:2] == [
        f"{STORE}/sitemaps/index.xml",
        f"{STORE}/sitemaps/products.xml",
    ]
    assert result.stores[0].complete


def test_robots_sitemaps_read_without_respecting_robots_txt():
    routes = {
        ROBOTS: (200, "User-agent: *\nDisallow: /\nSitemap: /maps/main.xml\n"),
        **store(2, sitemap_url=f"{STORE}/maps/main.xml"),
    }
    items, result, fetcher = scrape_ld(routes, respect_robots_txt=False)
    assert len(items) == 2
    assert fetcher.count(SITEMAP) == 0


def test_off_site_robots_sitemap_ignored():
    routes = {
        ROBOTS: (200, "Sitemap: https://elsewhere.test/sitemap.xml\n"),
        **store(1),
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count("https://elsewhere.test/sitemap.xml") == 0
    assert result.stores[0].complete


def test_unparseable_robots_sitemap_falls_back_to_well_known_paths():
    routes = {
        ROBOTS: (200, "Sitemap: /maps/main.xml\n"),
        f"{STORE}/maps/main.xml": (200, "<html>not a sitemap</html>"),
        **store(1),
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert requested(fetcher)[:2] == [f"{STORE}/maps/main.xml", SITEMAP]


def test_robots_sitemap_failing_to_respond_is_skipped():
    routes = {
        ROBOTS: (200, "Sitemap: /maps/a.xml\nSitemap: /maps/b.xml\n"),
        f"{STORE}/maps/a.xml": FetchConnectionError("connection reset"),
        **store(1, sitemap_url=f"{STORE}/maps/b.xml"),
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count(SITEMAP) == 0
    # A listed sitemap went unread, so products may be missing
    assert result.stores[0].status == "partial"


def test_every_robots_sitemap_failing_falls_back_partial():
    routes = {
        ROBOTS: (200, "Sitemap: /maps/a.xml\nSitemap: /maps/b.xml\n"),
        f"{STORE}/maps/a.xml": (503, ""),
        f"{STORE}/maps/b.xml": FetchConnectionError("connection reset"),
        **store(1),
    }
    items, result, _ = scrape_ld(routes)
    assert len(items) == 1
    assert result.stores[0].status == "partial"


@pytest.mark.parametrize("path", ["/sitemap.xml", "/sitemap_index.xml", "/xmlsitemap.php"])
def test_well_known_paths_tried_in_order(path):
    routes = store(1, sitemap_url=f"{STORE}{path}")
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 1
    tried = [u for u in requested(fetcher) if "/products/" not in u]
    order = ["/sitemap.xml", "/sitemap_index.xml", "/xmlsitemap.php"]
    assert tried == [f"{STORE}{p}" for p in order[: order.index(path) + 1]]
    assert result.stores[0].status == "ok"


def test_sitemap_redirecting_to_www():
    www = "https://www.shop.test"
    routes = {
        SITEMAP: redirect(f"{www}/sitemap.xml"),
        f"{www}/sitemap.xml": urlset(url(0, www), url(1, www)),
        url(0, www): product_page(node(0, www)),
        url(1, www): product_page(node(1, www)),
    }
    items, result, _ = scrape_ld(routes)
    assert [i["store"] for i in items] == ["www.shop.test", "www.shop.test"]
    assert result.stores[0].complete


# --- Product sitemaps ---


def index_store(children, read):
    """An index at /sitemap.xml over ``children``; those in ``read`` list a product."""
    routes = {SITEMAP: sitemapindex(*children)}
    for n, child in enumerate(children):
        routes[child] = urlset(url(n))
        routes[url(n)] = product_page(node(n))
    return routes


@pytest.mark.parametrize(
    ("children", "read"),
    [
        (
            [
                f"{STORE}/product-sitemap.xml",
                f"{STORE}/product_cat-sitemap.xml",
                f"{STORE}/product_tag-sitemap.xml",
                f"{STORE}/product_brand-sitemap.xml",
                f"{STORE}/page-sitemap.xml",
            ],
            [0],
        ),
        (
            [
                f"{STORE}/wp-sitemap-posts-product-1.xml",
                f"{STORE}/wp-sitemap-taxonomies-product_cat-1.xml",
                f"{STORE}/wp-sitemap-posts-page-1.xml",
            ],
            [0],
        ),
        (
            [
                f"{STORE}/xmlsitemap.php?type=categories&page=1",
                f"{STORE}/xmlsitemap.php?type=products&page=1",
                f"{STORE}/xmlsitemap.php?type=pages&page=1",
            ],
            [1],
        ),
        (
            [f"{STORE}/sitemap_Products_1.xml", f"{STORE}/sitemap_pages_1.xml"],
            [0],
        ),
        ([f"{STORE}/sitemap-a.xml", f"{STORE}/sitemap-b.xml"], [0, 1]),
    ],
    ids=["yoast", "wordpress-core", "bigcommerce", "case-insensitive", "no-product-children"],
)
def test_index_reads_only_product_sitemaps(children, read):
    items, result, fetcher = scrape_ld(index_store(children, read))
    assert sorted(i["name"] for i in items) == [f"Product {n}" for n in read]
    for n, child in enumerate(children):
        assert fetcher.count(child) == (n in read), child
    assert result.stores[0].complete


def test_off_site_child_sitemap_not_read():
    routes = {
        SITEMAP: sitemapindex("https://elsewhere.test/products.xml", f"{STORE}/products-1.xml"),
        f"{STORE}/products-1.xml": urlset(url(0)),
        url(0): product_page(node(0)),
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count("https://elsewhere.test/products.xml") == 0
    assert not result.stores[0].complete


OTHER = "https://sitemaps.other.test"


def test_a_cross_host_child_sitemap_is_read_when_no_child_is_on_site():
    child = f"{OTHER}/products.xml"
    routes = {
        SITEMAP: sitemapindex(child),
        child: urlset(url(0), url(1)),
        url(0): product_page(node(0)),
        url(1): product_page(node(1)),
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 2
    assert fetcher.count(child) == 1
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_a_cross_host_child_sitemap_yields_only_on_site_pages():
    child = f"{OTHER}/products.xml"
    routes = {
        SITEMAP: sitemapindex(child),
        child: urlset(url(0), f"{OTHER}/products/p9"),
        url(0): product_page(node(0)),
        f"{OTHER}/products/p9": product_page(node(9, OTHER)),
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count(f"{OTHER}/products/p9") == 0
    assert not result.stores[0].complete


def test_a_cross_host_sitemap_never_makes_its_host_the_store_s(pages_made):
    child = f"{OTHER}/products.xml"
    routes = {
        SITEMAP: sitemapindex(child),
        child: urlset(f"{STORE}/cat/all", url(0)),
        f"{STORE}/cat/all": links(f"{OTHER}/products/p9"),
        url(0): product_page(node(0)),
        f"{OTHER}/products/p9": product_page(node(9, OTHER)),
    }
    items, _, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count(f"{OTHER}/products/p9") == 0
    [pages] = pages_made
    assert not pages.listing.contains(child)


def test_a_cross_host_child_that_fails_leaves_the_listing_incomplete(pages_made):
    child = f"{OTHER}/products.xml"
    routes = {SITEMAP: sitemapindex(child), child: (404, "")}
    _, result, _ = scrape_ld(routes)
    [pages] = pages_made
    assert pages.listing.unread == [child]
    assert not pages.listing.contains(child)
    assert not result.stores[0].complete


def test_a_sister_domain_child_is_skipped_beside_an_on_site_one(caplog, pages_made):
    sister = "https://shop-sister.test/products-1.xml"
    routes = {
        SITEMAP: sitemapindex(sister, f"{STORE}/products-1.xml"),
        f"{STORE}/products-1.xml": urlset(url(0)),
        url(0): product_page(node(0)),
        sister: urlset("https://shop-sister.test/products/p0"),
    }
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 1
    assert fetcher.count(sister) == 0
    # As before: the off-site child counts as left out
    assert (s.status, s.complete) == ("partial", False)
    [pages] = pages_made
    assert pages.listing.skipped == [sister]
    assert f"Not reading sitemap {sister} on another host: {STORE} serves" in caplog.text


def test_a_cross_host_robots_sitemap_is_skipped_while_one_on_site_parses(caplog, pages_made):
    cross = f"{OTHER}/sitemap.xml"
    routes = {ROBOTS: (200, f"Sitemap: {cross}\n"), cross: urlset(url(5)), **store(1)}
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count(cross) == 0
    assert result.stores[0].complete
    [pages] = pages_made
    assert pages.listing.skipped == [cross]
    assert f"Not reading sitemap {cross} on another host: {STORE} serves" in caplog.text


def test_a_cross_host_robots_sitemap_is_read_when_nothing_on_site_parses():
    cross = f"{OTHER}/sitemap.xml"
    routes = {
        ROBOTS: (200, f"Sitemap: {cross}\n"),
        cross: urlset(url(0), url(1)),
        url(0): product_page(node(0)),
        url(1): product_page(node(1)),
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 2
    assert fetcher.count(cross) == 1
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_a_cross_host_robots_sitemap_its_host_disallows_is_not_fetched(pages_made):
    cross = f"{OTHER}/sitemap.xml"
    routes = {
        ROBOTS: (200, f"Sitemap: {cross}\n"),
        f"{OTHER}/robots.txt": (200, "User-agent: *\nDisallow: /\n"),
        cross: urlset(url(0)),
        url(0): product_page(node(0)),
    }
    _, _, fetcher = scrape_ld(routes)
    [pages] = pages_made
    assert pages.listing.roots == []
    assert fetcher.count(cross) == 0


def test_a_link_walk_names_the_skipped_sitemaps():
    cross = f"{OTHER}/sitemap.xml"
    blanks = [f"{STORE}/info/page{k}" for k in range(generic.HINT_AFTER)]
    routes = {
        ROBOTS: (200, f"Sitemap: {cross}\n"),
        **pages_store(blanks),
        HOME: links("/products/a"),
        **products_at("/products/a"),
    }
    items, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 1
    assert "sitemaps on another host not read: " + cross in s.stop_note


def test_unreadable_child_sitemap_is_partial():
    routes = {
        SITEMAP: sitemapindex(f"{STORE}/products-1.xml", f"{STORE}/products-2.xml"),
        f"{STORE}/products-1.xml": urlset(url(0)),
        f"{STORE}/products-2.xml": (503, ""),
        url(0): product_page(node(0)),
    }
    items, result, _ = scrape_ld(routes)
    assert len(items) == 1
    assert result.stores[0].status == "partial"


def test_off_site_non_product_child_sitemap_keeps_the_listing_complete():
    routes = {
        SITEMAP: sitemapindex(f"{STORE}/product-sitemap.xml", "https://blog.test/post-sitemap.xml"),
        **store(1, sitemap_url=f"{STORE}/product-sitemap.xml"),
    }
    items, result, _ = scrape_ld(routes)
    assert len(items) == 1
    assert result.stores[0].complete


def test_unreadable_non_product_robots_sitemap_keeps_the_listing_complete():
    routes = {
        ROBOTS: (200, "Sitemap: /product-sitemap.xml\nSitemap: /news-sitemap.xml\n"),
        f"{STORE}/news-sitemap.xml": (404, ""),
        **store(1, sitemap_url=f"{STORE}/product-sitemap.xml"),
    }
    items, result, _ = scrape_ld(routes)
    assert len(items) == 1
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_unreadable_product_robots_sitemap_is_partial():
    routes = {
        ROBOTS: (200, "Sitemap: /product-sitemap-1.xml\nSitemap: /product-sitemap-2.xml\n"),
        f"{STORE}/product-sitemap-2.xml": (503, ""),
        **store(1, sitemap_url=f"{STORE}/product-sitemap-1.xml"),
    }
    items, result, _ = scrape_ld(routes)
    assert len(items) == 1
    assert result.stores[0].status == "partial"


def test_a_child_sitemap_two_indexes_list_is_read_once_and_complete():
    routes = {
        ROBOTS: (200, "Sitemap: /a.xml\nSitemap: /b.xml\n"),
        f"{STORE}/a.xml": sitemapindex(f"{STORE}/products.xml"),
        f"{STORE}/b.xml": sitemapindex(f"{STORE}/products.xml"),
        **store(1, sitemap_url=f"{STORE}/products.xml"),
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count(f"{STORE}/products.xml") == 1
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_product_preference_across_robots_sitemaps():
    routes = {
        ROBOTS: (200, "Sitemap: /sitemap-pages.xml\nSitemap: /sitemap-products.xml\n"),
        f"{STORE}/sitemap-pages.xml": urlset(f"{STORE}/about"),
        f"{STORE}/about": blank_page(),
        **store(2, sitemap_url=f"{STORE}/sitemap-products.xml"),
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 2
    assert fetcher.count(f"{STORE}/about") == 0
    assert result.stores[0].complete


def test_product_preference_across_robots_sitemap_indexes():
    routes = {
        ROBOTS: (200, "Sitemap: /a.xml\nSitemap: /b.xml\n"),
        f"{STORE}/a.xml": sitemapindex(f"{STORE}/page-sitemap.xml"),
        f"{STORE}/b.xml": sitemapindex(f"{STORE}/product-sitemap.xml"),
        f"{STORE}/page-sitemap.xml": urlset(f"{STORE}/about"),
        **store(1, sitemap_url=f"{STORE}/product-sitemap.xml"),
    }
    items, _, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count(f"{STORE}/page-sitemap.xml") == 0


# --- Pages ---


def test_item_shape_without_images():
    items, result, _ = scrape_ld(store(1))
    assert items == [
        {
            **node(0),
            "store": "shop.test",
            "platform": "generic",
            "html_url": url(0),
            "image_urls": [],
        }
    ]
    assert result.stores[0].platform == "generic"


def test_html_url_drops_the_fragment():
    routes = {SITEMAP: urlset(f"{url(0)}#reviews"), url(0): product_page(node(0))}
    items, _, fetcher = scrape_ld(routes)
    assert items[0]["html_url"] == url(0)
    assert pages_requested(fetcher) == [url(0)]


def test_product_group_with_variants(tmp_path):
    group = {
        "@context": "https://schema.org",
        "@type": "ProductGroup",
        "name": "Tee",
        "url": url(0),
        "image": "https://cdn.test/tee.jpg",
        "variesBy": ["https://schema.org/size"],
        "hasVariant": [
            {"@type": "Product", "sku": "T-S", "size": "S", "image": "https://cdn.test/s.jpg"},
            {"@type": "Product", "sku": "T-M", "size": "M", "image": "https://cdn.test/tee.jpg"},
        ],
    }
    routes = {SITEMAP: urlset(url(0)), url(0): product_page(group)}
    items, _, _ = scrape_ld(routes, images=True, images_dir=tmp_path)
    [item] = items
    assert item["@type"] == "ProductGroup"
    assert item["hasVariant"] == group["hasVariant"]
    assert item["image_urls"] == ["https://cdn.test/tee.jpg", "https://cdn.test/s.jpg"]


def test_lone_variant_images_listed(tmp_path):
    group = {
        "@type": "ProductGroup",
        "url": url(0),
        "image": "https://cdn.test/tee.jpg",
        "hasVariant": {"@type": "Product", "sku": "S", "image": "https://cdn.test/s.jpg"},
    }
    routes = {SITEMAP: urlset(url(0)), url(0): product_page(group)}
    items, _, _ = scrape_ld(routes, images=True, images_dir=tmp_path)
    assert items[0]["image_urls"] == ["https://cdn.test/tee.jpg", "https://cdn.test/s.jpg"]


def test_stub_variant_images_not_listed(tmp_path):
    # Other colourways listed as bare variants aren't this product's
    group = {
        "@type": "ProductGroup",
        "url": url(0),
        "image": "https://cdn.test/tee.jpg",
        "hasVariant": {"@type": "Product", "url": url(1), "image": "https://cdn.test/red.jpg"},
    }
    routes = {SITEMAP: urlset(url(0)), url(0): product_page(group)}
    items, _, _ = scrape_ld(routes, images=True, images_dir=tmp_path)
    assert items[0]["image_urls"] == ["https://cdn.test/tee.jpg"]


def test_images_on(tmp_path):
    items, _, _ = scrape_ld(store(1), images=True, images_dir=tmp_path)
    assert items[0]["image_urls"] == ["https://cdn.test/0.jpg"]


def test_relative_images_resolved_against_the_page(tmp_path):
    page = node(0, image=["/media/0.jpg", "//cdn.test/0b.jpg", "https://cdn.test/0c.jpg"])
    routes = {SITEMAP: urlset(url(0)), url(0): product_page(page)}
    items, _, _ = scrape_ld(routes, images=True, images_dir=tmp_path)
    assert items[0]["image_urls"] == [
        f"{STORE}/media/0.jpg",
        "https://cdn.test/0b.jpg",
        "https://cdn.test/0c.jpg",
    ]
    assert items[0]["image"] == page["image"]


def test_page_without_product_gives_no_item():
    routes = store(3, page=lambda i: product_page(node(i)) if i else blank_page())
    items, result, _ = scrape_ld(routes)
    assert [i["name"] for i in items] == ["Product 1", "Product 2"]
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_unparseable_json_ld_skipped():
    broken = (200, '<script type="application/ld+json">{"@type": "Product",</script>')
    routes = store(2, page=lambda i: product_page(node(i)) if i else broken)
    items, result, _ = scrape_ld(routes)
    assert [i["name"] for i in items] == ["Product 1"]
    assert result.stores[0].status == "ok"


def category_page():
    return product_page(*(node(i, url=f"{STORE}/products/x{i}") for i in range(3)))


def test_listing_page_skipped():
    routes = {
        SITEMAP: urlset(f"{STORE}/collections/all", url(0), url(1)),
        f"{STORE}/collections/all": category_page(),
        url(0): product_page(node(0)),
        url(1): product_page(node(1)),
    }
    items, result, _ = scrape_ld(routes)
    assert sorted(i["name"] for i in items) == ["Product 0", "Product 1"]
    assert result.stores[0].status == "ok"


def test_listing_page_counts_as_a_page_without_an_item():
    routes = {
        SITEMAP: urlset(f"{STORE}/collections/all"),
        f"{STORE}/collections/all": category_page(),
    }
    _, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "error"
    assert (
        "no schema.org Product JSON-LD or microdata on 1 of 1 product pages checked" in s.errors[0]
    )
    assert (
        f"checked ({SITEMAP}); without a Product by URL shape: 1 /collections/{{slug}}; "
        "no more pages listed"
    ) in s.errors[0]


def test_single_unmatched_product_kept():
    routes = {SITEMAP: urlset(url(0)), url(0): product_page(node(0, url=None))}
    items, _, _ = scrape_ld(routes)
    assert items[0]["name"] == "Product 0"


def test_group_beside_its_variants_kept():
    group = {"@type": "ProductGroup", "name": "Tee", "hasVariant": [{"@type": "Product"}]}
    variants = [{"@type": "Product", "name": f"Tee {s}"} for s in "SM"]
    routes = {SITEMAP: urlset(url(0)), url(0): product_page(group, *variants)}
    items, _, _ = scrape_ld(routes)
    assert [i["@type"] for i in items] == ["ProductGroup"]


def test_off_site_loc_never_requested():
    routes = {**store(1), SITEMAP: urlset(url(0), "https://elsewhere.test/products/p1")}
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count("https://elsewhere.test/products/p1") == 0
    assert not result.stores[0].complete


def test_url_listed_twice_fetched_once():
    routes = {
        SITEMAP: sitemapindex(f"{STORE}/products-1.xml", f"{STORE}/products-2.xml"),
        f"{STORE}/products-1.xml": urlset(url(0), url(0)),
        f"{STORE}/products-2.xml": urlset(url(0), url(1)),
        url(0): product_page(node(0)),
        url(1): product_page(node(1)),
    }
    items, _, fetcher = scrape_ld(routes)
    assert len(items) == 2
    assert fetcher.count(url(0)) == 1


def test_max_items_per_store():
    items, result, fetcher = scrape_ld(store(30), max_items_per_store=3)
    assert len(items) == 3
    assert result.stores[0].finish_reason == "item_limit"
    assert len(pages_requested(fetcher)) < 30


def test_robots_disallowed_page_skipped():
    routes = {ROBOTS: (200, "User-agent: *\nDisallow: /products/p1\n"), **store(3)}
    items, result, fetcher = scrape_ld(routes)
    assert sorted(i["name"] for i in items) == ["Product 0", "Product 2"]
    assert fetcher.count(url(1)) == 0
    assert result.stores[0].status == "ok"


@pytest.mark.parametrize("status", [404, 410])
def test_gone_page_skipped(status):
    routes = store(3, page=lambda i: (status, "") if i == 1 else product_page(node(i)))
    items, result, _ = scrape_ld(routes)
    assert len(items) == 2
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_server_error_page_after_items_is_partial():
    routes = store(3, page=lambda i: (503, "") if i == 2 else product_page(node(i)))
    items, result, _ = scrape_ld(routes)
    assert len(items) == 2
    assert result.stores[0].status == "partial"


def test_transport_error_page_after_items_is_partial():
    err = FetchConnectionError("connection reset")
    routes = store(3, page=lambda i: err if i == 2 else product_page(node(i)))
    items, result, _ = scrape_ld(routes)
    assert len(items) == 2
    assert result.stores[0].status == "partial"


# --- No item: fast exits under the default bail ---


def assert_fast_exit(s):
    assert s.duration < 5
    assert not any("--bail" in e for e in s.errors)


def test_no_product_gives_up_after_probe_pages():
    locs = spread(PROBE_PAGES + 50)
    items, result, fetcher = scrape_ld(pages_store(locs))
    [s] = result.stores
    assert items == []
    assert s.status == "error"
    assert s.finish_reason == "error"
    # Pages already in flight at the PROBE_PAGES mark are counted too
    found = re.search(
        r"no schema.org Product JSON-LD or microdata on (\d+) of (\d+) product pages", s.errors[0]
    )
    assert found
    assert found[1] == found[2]
    assert PROBE_PAGES <= int(found[1]) < PROBE_PAGES + FETCH_CONCURRENCY
    assert f"product pages checked ({SITEMAP})" in s.errors[0]
    assert f"; stopped at the {PROBE_PAGES}-page limit for pages without a Product" in s.errors[0]
    assert len([u for u in requested(fetcher) if u in locs]) <= PROBE_PAGES + FETCH_CONCURRENCY
    assert_fast_exit(s)


def test_items_after_many_pages_without_product():
    """Pages in flight at the PROBE_PAGES mark can still give the first item."""
    # The products share the blank pages' shapes and are listed after them, so
    # ranking doesn't reach them sooner
    blanks = spread(PROBE_PAGES - 1, segments=7)
    products = [f"{STORE}/s{i % 7}/item{i}" for i in range(20)]
    routes = {
        SITEMAP: urlset(*blanks, *products),
        **{loc: blank_page() for loc in blanks},
        **{loc: product_page(node(i)) for i, loc in enumerate(products)},
    }
    items, result, _ = scrape_ld(routes)
    assert len(items) == 20
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ((403, ""), "9 answered 403"),
        ((429, ""), "9 answered 429"),
        ((503, ""), "9 answered 503"),
        (FetchConnectionError("connection refused"), "9 failed to respond"),
    ],
    ids=["403", "429", "503", "transport-error"],
)
def test_every_page_failing_is_an_error(spec, message):
    # Fewer pages than SAME_ANSWER_PAGES, which stops a run of identical answers
    _, result, _ = scrape_ld(store(9, page=lambda i: spec))
    [s] = result.stores
    assert s.status == "error"
    assert f"on 0 of 9 product pages checked ({SITEMAP}): {message}" in s.errors[0]
    assert_fast_exit(s)


def test_short_all_429_listing_is_an_error():
    """Retries finish before --bail, so the store doesn't end rate_limited."""
    _, result, _ = scrape_ld(store(3, page=lambda i: (429, "")))
    [s] = result.stores
    assert s.status == "error"
    assert "3 answered 429" in s.errors[0]
    assert s.rate_limited_requests == 3
    assert_fast_exit(s)


def test_every_page_disallowed_by_robots_is_an_error():
    routes = {ROBOTS: (200, "User-agent: *\nDisallow: /products/\n"), **store(12)}
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "error"
    assert "on 0 of 12 product pages checked" in s.errors[0]
    assert "12 disallowed by robots.txt" in s.errors[0]
    assert pages_requested(fetcher) == []
    assert_fast_exit(s)


def test_redirect_to_a_disallowed_page_counts_as_robots():
    locs = [url(i) for i in range(3)]
    routes = {
        ROBOTS: (200, "User-agent: *\nDisallow: /search\n"),
        SITEMAP: urlset(*locs),
        **{loc: redirect(f"{STORE}/search?q={i}") for i, loc in enumerate(locs)},
    }
    _, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "error"
    assert "3 disallowed by robots.txt" in s.errors[0]
    assert "redirected to a page already fetched" not in s.errors[0]


def test_no_on_site_page_is_empty():
    routes = {SITEMAP: urlset("https://elsewhere.test/a", "https://elsewhere.test/b")}
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "empty"
    assert s.errors == []
    assert pages_requested(fetcher) == []
    assert_fast_exit(s)


@pytest.mark.parametrize("spec", [(403, ""), (503, "")], ids=["403", "503"])
def test_unreadable_product_sitemap_is_an_error(spec):
    child = f"{STORE}/sitemap_products_1.xml"
    routes = {
        SITEMAP: sitemapindex(child, f"{STORE}/sitemap_pages_1.xml"),
        child: spec,
        f"{STORE}/sitemap_pages_1.xml": urlset(f"{STORE}/about"),
    }
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "error"
    assert f"no page listed; unreadable sitemaps: {child}" in s.errors[0]
    assert fetcher.count(f"{STORE}/about") == 0
    assert_fast_exit(s)


def test_empty_sitemap_is_empty():
    _, result, _ = scrape_ld({SITEMAP: urlset()})
    [s] = result.stores
    assert s.status == "empty"
    assert s.complete


def test_empty_sitemap_and_a_fruitless_link_walk_is_an_error():
    routes = {
        SITEMAP: urlset(),
        HOME: links("/c/one", "/c/two"),
        f"{STORE}/c/one": blank_page(),
        f"{STORE}/c/two": blank_page(),
    }
    _, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "error"
    assert f"no page listed ({SITEMAP}); then followed links from the homepage" in s.errors[0]
    assert "3 pages checked, none with a Product" in s.errors[0]


# --- No sitemap ---


@pytest.mark.parametrize(
    ("routes", "status"),
    [
        ({}, "not_found"),
        (
            {
                SITEMAP: (403, ""),
                f"{STORE}/sitemap_index.xml": (403, ""),
                f"{STORE}/xmlsitemap.php": (403, ""),
            },
            "forbidden",
        ),
        ({ROBOTS: (200, "User-agent: *\nDisallow: /\n")}, "robots_blocked"),
    ],
    ids=["404", "403", "robots"],
)
def test_no_readable_sitemap(routes, status):
    _, result, _ = scrape_ld(routes)
    assert result.stores[0].status == status


def test_html_catch_all_is_no_sitemap_found():
    fetcher = FakeFetcher({}, default_status=200)
    _, result, _ = scrape_ld(fetcher)
    [s] = result.stores
    assert s.status == "error"
    assert f"no sitemap found at {SITEMAP}" in s.errors[0]


# --- Bail ---


def test_bail_with_pages_checked_is_an_error():
    locs = spread(60)
    routes = pages_store(locs, page=lambda loc: slow(blank_page(), 0.1))
    _, result, fetcher = scrape_ld(routes, bail=0.4)
    [s] = result.stores
    assert s.status == "error"
    assert s.finish_reason == "bail"
    assert "product pages checked" in s.errors[0]
    assert "stopped at --bail (0.4s); raise --bail to check more pages" in s.errors[0]
    assert "page limit" not in s.errors[0]
    assert len([u for u in requested(fetcher) if u in locs]) < 60


def test_bail_with_no_page_back_times_out():
    routes = store(60, page=lambda i: slow(blank_page(), 5))
    _, result, _ = scrape_ld(routes, bail=0.3)
    [s] = result.stores
    assert s.status == "timed_out"
    assert s.errors == []


def test_bail_with_rate_limited_pages_is_an_error():
    # As without --bail (test_short_all_429_listing_is_an_error)
    routes = pages_store(spread(60), page=lambda loc: slow((429, loc), 0.2))
    _, result, _ = scrape_ld(routes, bail=0.5, retries=0)
    [s] = result.stores
    assert s.status == "error"
    assert s.finish_reason == "bail"
    assert "answered 429" in s.errors[0]
    assert "stopped at --bail (0.5s)" in s.errors[0]


def test_retry_after_wait_outlasts_bail():
    routes = {
        SITEMAP: urlset(url(0)),
        url(0): Seq([(429, "", {"Retry-After": "1"}), slow(product_page(node(0)), 0.1)]),
    }
    items, result, _ = scrape_ld(routes, bail=0.3, _backoff=True, retries=1)
    assert result.stores[0].status == "ok"
    assert len(items) == 1


# --- Hint probe ---


def test_hint_after_probe_pages():
    routes = pages_store(spread(PROBE_PAGES + 10))
    routes[f"{STORE}/products.json"] = SHOPIFY
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "error"
    assert s.suggested_platform == "shopify"
    assert fetcher.count(f"{STORE}/products.json") == 1
    assert fetcher.count(f"{STORE}/wp-json/") == 0
    assert fetcher.count(STORE_CONFIG) == 0


def test_magento_hint():
    routes = {**store(3, page=lambda i: blank_page()), STORE_CONFIG: MAGENTO}
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "error"
    assert s.suggested_platform == "magento"
    assert s.hint == "looks like Magento; use the magento platform"
    assert fetcher.count(f"{STORE}/products.json") == 1
    assert fetcher.count(f"{STORE}/wp-json/") == 1
    assert fetcher.count(STORE_CONFIG) == 1


@pytest.mark.parametrize(
    "answer",
    [
        (404, "<html>Not Found</html>"),
        {"errors": [{"message": "Cannot query field storeConfig"}]},
        {"data": {"storeConfig": None}},
    ],
)
def test_no_magento_hint_without_store_config(answer):
    routes = {**store(3, page=lambda i: blank_page()), STORE_CONFIG: answer}
    _, result, fetcher = scrape_ld(routes)
    assert result.stores[0].suggested_platform is None
    assert fetcher.count(STORE_CONFIG) == 1


def test_magento_probe_obeys_robots_txt():
    routes = {
        **store(3, page=lambda i: blank_page()),
        ROBOTS: (200, "User-agent: *\nDisallow: /*?"),
        STORE_CONFIG: MAGENTO,
    }
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "error"
    assert s.suggested_platform is None
    assert fetcher.count(STORE_CONFIG) == 0


def test_hint_at_the_end_of_a_short_listing():
    assert HINT_AFTER > 3
    routes = {**store(3, page=lambda i: blank_page()), f"{STORE}/products.json": SHOPIFY}
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "error"
    assert s.suggested_platform == "shopify"
    assert fetcher.count(f"{STORE}/products.json") == 1


def test_hint_on_bail():
    routes = pages_store(spread(60), page=lambda loc: slow(blank_page(), 0.1))
    routes[f"{STORE}/products.json"] = SHOPIFY
    _, result, _ = scrape_ld(routes, bail=0.5)
    [s] = result.stores
    assert s.status == "error"
    assert s.finish_reason == "bail"
    assert s.suggested_platform == "shopify"


def test_hint_with_no_sitemap():
    _, result, _ = scrape_ld({f"{STORE}/wp-json/": WOOCOMMERCE})
    [s] = result.stores
    assert s.status == "not_found"
    assert s.suggested_platform == "woocommerce"


def test_hint_with_html_catch_all():
    fetcher = FakeFetcher({f"{STORE}/products.json": SHOPIFY}, default_status=200)
    _, result, _ = scrape_ld(fetcher)
    assert result.stores[0].status == "error"
    assert result.stores[0].suggested_platform == "shopify"


def test_hanging_hint_probe_on_bail():
    routes = pages_store(spread(60), page=lambda loc: slow(blank_page(), 0.05))
    routes[f"{STORE}/products.json"] = slow(SHOPIFY, 5)
    _, result, _ = scrape_ld(routes, bail=0.5)
    [s] = result.stores
    assert s.status == "error"
    assert "--bail" in s.errors[0]
    assert s.suggested_platform is None
    assert s.duration < 3


def test_item_after_the_hint_probe_started():
    n = HINT_AFTER + 2

    def page(i):
        # The products answer after the blank pages, so the probe is running by then
        return blank_page() if i < n else slow(product_page(node(i)), 0.2)

    routes = store(n + 3, page=page)
    routes[f"{STORE}/products.json"] = slow(SHOPIFY, 5)
    items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 3
    assert s.status == "ok"
    assert s.suggested_platform is None
    assert fetcher.count(f"{STORE}/products.json") == 1
    # Cancelled with the first item, not waited for
    assert s.duration < 3


def test_no_hint_probe_when_items_come_first():
    routes = {**store(3), f"{STORE}/products.json": SHOPIFY}
    _, result, fetcher = scrape_ld(routes)
    assert result.stores[0].suggested_platform is None
    assert fetcher.count(f"{STORE}/products.json") == 0


# --- Shutdown ---


async def test_request_shutdown_during_pages():
    fetcher = FakeFetcher(store(200, page=lambda i: slow(product_page(node(i)), 0.01)))
    async with asyncio.timeout(6):
        run = spy.scrape_async(
            STORE, fetcher_factory=lambda: fetcher, **{**FAST, "platform": "generic"}
        )
        start = time.monotonic()
        count = 0
        async for _ in run:
            count += 1
            if count == 1:
                run.request_shutdown()
        elapsed = time.monotonic() - start
    [s] = run.result.stores
    assert s.finish_reason == "shutdown"
    assert s.status in ("partial", "ok")
    assert count < 200
    assert elapsed < 5


def microdata_page(name):
    return (
        200,
        '<html><body><div itemscope itemtype="https://schema.org/Product">'
        f'<h1 itemprop="name">{name}</h1>'
        '<div itemprop="offers" itemscope itemtype="https://schema.org/Offer">'
        '<meta itemprop="price" content="12.50"><meta itemprop="priceCurrency" content="EUR">'
        "</div></div></body></html>",
        {"Content-Type": "text/html"},
    )


def test_microdata_pages_become_items():
    routes = store(2, page=lambda i: microdata_page(f"Shoe {i}") if i else product_page(node(i)))
    items, result, _ = scrape_ld(routes)
    by_url = {i["html_url"]: i for i in items}
    assert by_url[url(1)]["name"] == "Shoe 1"
    assert by_url[url(1)]["offers"] == {"@type": "Offer", "price": "12.50", "priceCurrency": "EUR"}
    assert by_url[url(0)]["name"] == "Product 0"
    assert result.stores[0].status == "ok"


def test_adapter_stop_note_reaches_the_result_and_hint(monkeypatch):
    note = "stopped after 100 pages without a new product; 7 listed pages unread"

    async def adapter(ctx, emit):
        await emit({"id": 1})
        ctx.note("adapter", note)
        return False

    monkeypatch.setitem(runner.ADAPTERS, "generic", adapter)
    _, result, _ = scrape_ld({})
    [s] = result.stores
    assert s.status == "partial"
    assert (s.stop_note, s.hint) == (note, note)


# --- Ranked queue ---

HOME = f"{STORE}/"


def html(body):
    return 200, f"<html>{body}</html>", {"Content-Type": "text/html"}


def count(fetcher, part):
    return sum(part in u for u in requested(fetcher))


@pytest.fixture
def pages_made(monkeypatch):
    """The _Pages each generic store read with, in order."""
    made = []

    class Recorded(generic._Pages):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(generic, "_Pages", Recorded)
    return made


def test_products_listed_after_many_category_pages_are_read_first():
    cats = [f"{STORE}/c/cat{k}" for k in range(300)]
    products = [url(i) for i in range(20)]
    first, second = f"{STORE}/sitemap-1.xml", f"{STORE}/sitemap-2.xml"
    routes = {
        SITEMAP: sitemapindex(first, second),
        first: urlset(*cats),
        second: urlset(*products),
        **{loc: blank_page() for loc in cats},
        **{url(i): product_page(node(i)) for i in range(20)},
    }
    items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 20
    assert (s.status, s.complete) == ("ok", True)
    assert count(fetcher, "/c/") <= DEAD_AFTER + FETCH_CONCURRENCY


def test_a_shape_without_products_is_dropped(caplog):
    blogs = [f"{STORE}/blog/post{k}" for k in range(500)]
    locs = list(blogs)
    for i in range(30):
        locs.insert(i * 17, url(i))
    routes = {
        SITEMAP: urlset(*locs),
        **{loc: blank_page() for loc in blogs},
        **{url(i): product_page(node(i)) for i in range(30)},
    }
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 30
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)
    assert count(fetcher, "/blog/") <= DEAD_AFTER + FETCH_CONCURRENCY
    assert "Dropping URL shape /blog/{slug}" in caplog.text


@pytest.mark.parametrize("status", [404, 503])
def test_error_statuses_never_drop_a_shape(status):
    gone = [url(i) for i in range(DEAD_AFTER + 3)]
    goods = [url(i) for i in range(100, 103)]
    routes = {
        SITEMAP: urlset(*gone, *goods),
        # Bodies that differ, so the run of them isn't one repeated answer
        **{loc: (status, loc) for loc in gone},
        **{loc: product_page(node(int(loc.rsplit("p", 1)[1]))) for loc in goods},
    }
    items, _, fetcher = scrape_ld(routes)
    assert len(items) == 3
    assert all(fetcher.count(loc) for loc in goods)


def test_failed_pages_give_a_partial_store_a_stop_note():
    # As on schulrucksack.de: a few listed pages answered 5xx, a few were gone
    answers = {0: 502, 1: 521, 3: 404, 5: 502, 7: 404}
    routes = store(
        10, page=lambda i: (answers[i], f"error {i}") if i in answers else product_page(node(i))
    )
    items, result, _ = scrape_ld(routes, retries=0)
    [s] = result.stores
    assert len(items) == 5
    assert (s.status, s.complete) == ("partial", False)
    note = "3 listed pages failed: 2 answered 502, 1 answered 521; 2 answered 404"
    assert (s.stop_note, s.hint) == (note, note)


def test_failed_pages_note_counts_pages_that_failed_to_respond():
    routes = store(
        4,
        page=lambda i: (
            FetchConnectionError("connection reset") if i == 2 else product_page(node(i))
        ),
    )
    items, result, _ = scrape_ld(routes, retries=0)
    [s] = result.stores
    assert len(items) == 3
    assert (s.status, s.stop_note) == ("partial", "1 listed page failed: 1 failed to respond")


def test_gone_pages_alone_leave_a_generic_store_complete_without_a_note():
    routes = store(6, page=lambda i: (410, "gone") if i % 2 else product_page(node(i)))
    items, result, _ = scrape_ld(routes, retries=0)
    [s] = result.stores
    assert len(items) == 3
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)


def test_failed_pages_note_joins_a_drought_note():
    blanks = [f"{STORE}/u{k}/page0" for k in range(1500)]
    routes = {
        SITEMAP: urlset(url(0), url(1), url(2), *blanks),
        url(0): product_page(node(0)),
        url(1): (503, "busy"),
        url(2): (500, "oops"),
        **{loc: blank_page() for loc in blanks},
    }
    _, result, _ = scrape_ld(routes, retries=0)
    [s] = result.stores
    assert s.status == "partial"
    assert "2 listed pages failed: 1 answered 500, 1 answered 503" in s.stop_note
    assert f"stopped after {DRY_PAGES} pages without a new product" in s.stop_note


def test_a_root_level_shape_is_never_dropped():
    menu = [f"/dept-{k}" for k in range(DEAD_AFTER + 5)]
    goods = [f"/blue-widget-{k}" for k in range(3)]
    routes = {
        HOME: links(*menu, *goods),
        **{f"{STORE}{path}": blank_page() for path in menu},
        **products_at(*goods),
    }
    items, _, _ = scrape_ld(routes)
    assert len(items) == 3


DROPPED_PRODUCTS = "dropped 1 URL shape after 12 pages without a Product: /products/{slug}"


def test_dropped_shape_is_named_when_the_store_has_no_item():
    routes = {**store(40, page=lambda i: blank_page()), HOME: html("<body></body>")}
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "error"
    assert DROPPED_PRODUCTS in s.errors[0]
    assert DROPPED_PRODUCTS in s.hint
    assert len(pages_requested(fetcher)) <= DEAD_AFTER + FETCH_CONCURRENCY
    assert fetcher.count(HOME) <= 1


def test_dropped_shape_is_named_when_bail_ends_the_store():
    # The hanging hint probe holds the adapter open past the shape's close, so bail,
    # not the adapter, ends the store
    routes = store(40, page=lambda i: slow(blank_page(), 0.1))
    routes[f"{STORE}/products.json"] = slow(SHOPIFY, 5)
    _, result, _ = scrape_ld(routes, bail=0.5)
    [s] = result.stores
    assert (s.status, s.finish_reason) == ("error", "bail")
    assert s.duration < 3
    assert DROPPED_PRODUCTS in s.errors[0]
    assert DROPPED_PRODUCTS in s.hint
    found = re.search(
        r"on (\d+) of \d+ product pages checked \([^)]*\); without a Product by URL shape: "
        r"(\d+) /products/\{slug\}; (\d+) of those pages are in a URL shape read as likely "
        r"products \(/products/\{slug\}\), so the store's product pages may not publish "
        r"Product data; dropped 1 URL shape",
        s.errors[0],
    )
    assert found, s.errors[0]
    assert found[1] == found[2] == found[3]


# The clause reason() adds for a ranked reader without an item
CLAUSE = re.compile(r"; without a Product by URL shape: ([^;]*?)(?: and (\d+) more shapes?)?;")


def shapes_clause(error):
    """The (count, pattern) pairs the clause shows, and how many more shapes it names."""
    found = CLAUSE.search(error)
    assert found, error
    shown = [part.split(" ", 1) for part in found[1].split(", ")]
    return [(int(n), pattern) for n, pattern in shown], int(found[2] or 0)


def checked_count(error):
    return int(re.search(r"on (\d+) of \d+ product pages checked", error)[1])


LIKELY = "read as likely products"


def test_no_item_at_the_page_limit_names_the_shapes_read():
    _, result, _ = scrape_ld(pages_store(spread(PROBE_PAGES + 50)))
    [s] = result.stores
    assert f"stopped at the {PROBE_PAGES}-page limit" in s.errors[0]
    shown, more = shapes_clause(s.errors[0])
    assert len(shown) == 3
    assert more == 7
    assert " and 7 more shapes; " in s.errors[0]
    assert all(pattern.endswith("/{slug}") for _, pattern in shown)
    assert [n for n, _ in shown] == sorted((n for n, _ in shown), reverse=True)
    # Ten default-prior shapes of a few pages each: none dropped, no likely-product clause
    assert LIKELY not in s.errors[0]


def test_four_shapes_name_one_more_shape():
    locs = [
        f"{STORE}/{name}/page{j}"
        for name in ("a", "b", "c", "d")
        for j in range(4 - "abcd".index(name))
    ]
    _, result, _ = scrape_ld(pages_store(locs))
    [s] = result.stores
    shown, more = shapes_clause(s.errors[0])
    assert shown == [(4, "/a/{slug}"), (3, "/b/{slug}"), (2, "/c/{slug}")]
    assert more == 1
    assert (
        "; without a Product by URL shape: 4 /a/{slug}, 3 /b/{slug}, 2 /c/{slug} and 1 more shape; "
        in s.errors[0]
    )


def test_the_shapes_clause_counts_only_listed_pages_when_links_are_followed():
    listed = [f"{STORE}/c/a", f"{STORE}/c/b", f"{STORE}/d/x"]
    found = ["/e/one", "/e/two"]
    routes = {
        **pages_store(listed),
        HOME: links(*found),
        **{f"{STORE}{path}": blank_page() for path in found},
    }
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert all(fetcher.count(f"{STORE}{path}") for path in found)
    assert "then followed links from the homepage: 3 pages checked" in s.errors[0]
    shown, more = shapes_clause(s.errors[0])
    assert shown == [(2, "/c/{slug}"), (1, "/d/{slug}")]
    assert more == 0
    assert sum(n for n, _ in shown) == checked_count(s.errors[0]) == 3


def test_a_dropped_likely_product_shape_says_the_pages_may_not_publish_product_data(
    monkeypatch, caplog
):
    # fischersports: every /{slug}/{num} product page answers without a Product
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)
    products = [f"{STORE}/stick-model-{k}/9002973{k:06d}" for k in range(30)]
    categories = [f"{STORE}/hockey/goalie-sticks-{k}" for k in range(20)]
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        _, result, _ = scrape_ld(pages_store(categories + products))
    [s] = result.stores
    assert s.status == "error"
    assert "Dropping URL shape /{slug}/{num}" in caplog.text
    shown, _ = shapes_clause(s.errors[0])
    assert (DEAD_AFTER, "/{slug}/{num}") in shown
    assert (
        f"; {DEAD_AFTER} of those pages are in a URL shape {LIKELY} (/{{slug}}/{{num}}), "
        "so the store's product pages may not publish Product data; no more pages listed"
    ) in s.errors[0]


def test_blank_pagination_pages_alone_are_no_likely_product_clause():
    pagination = [f"{STORE}/damen-schuhe-{k}/2" for k in range(5)]
    _, result, _ = scrape_ld(pages_store(pagination + spread(PROBE_PAGES + 10)))
    [s] = result.stores
    assert f"stopped at the {PROBE_PAGES}-page limit" in s.errors[0]
    shown, _ = shapes_clause(s.errors[0])
    assert shown[0] == (5, "/{slug}/{num}")
    assert LIKELY not in s.errors[0]


def test_a_keep_run_names_no_url_shape(read_pages):
    read_pages(keep=is_product, product_shape=SHAPE)
    _, result, _ = scrape_ld(store(3, page=lambda i: blank_page()))
    [s] = result.stores
    assert s.status == "error"
    assert "no schema.org Product JSON-LD or microdata on 3 of 3" in s.errors[0]
    assert "by URL shape" not in s.errors[0]


def test_drought_stops_a_store_that_gives_no_new_item(caplog):
    # Each in a shape of its own, so the ones left are of shapes not read yet
    others = [f"{STORE}/look-{n}/page" for n in range(1000, 1400)]
    locs = [url(0), *others]
    routes = {
        SITEMAP: urlset(*locs),
        url(0): product_page(node(0)),
        **{loc: blank_page() for loc in others},
    }
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    pages = [u for u in requested(fetcher) if u in locs]
    assert len(items) == 1
    assert (s.status, s.complete, s.finish_reason) == ("partial", False, "finished")
    for text in (s.hint, s.stop_note):
        assert f"stopped after {DRY_PAGES} pages without a new product" in text
        assert f"; {len(locs) - len(pages)} listed pages unread" in text
        assert "at least" not in text
    # The homepage, queued once at the first drought, gives one more window; the
    # listed pages of shapes not read yet outrank it
    assert caplog.text.count("reading the homepage") == 1
    assert len(pages) <= 1 + 2 * DRY_PAGES + 2 * FETCH_CONCURRENCY


def test_a_drought_with_only_unlikely_pages_left_is_complete(caplog):
    z = [f"{STORE}/z/look-{n}" for n in range(1000, 1030)]
    unlikely = [
        f"{STORE}/{segment}/page{j}" for j in range(17) for segment in sorted(UNLIKELY_SEGMENTS)
    ]
    locs = [url(0), *z, *unlikely]
    routes = {
        SITEMAP: urlset(*locs),
        url(0): product_page(node(0)),
        **{loc: blank_page() for loc in z + unlikely},
    }
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    pages = [u for u in requested(fetcher) if u in locs]
    assert len(items) == 1
    assert DEAD_AFTER <= count(fetcher, "/z/") <= DEAD_AFTER + FETCH_CONCURRENCY
    assert "Dropping URL shape /z/{slug-id}" in caplog.text
    assert (s.status, s.complete, s.finish_reason) == ("ok", True, "finished")
    note = re.fullmatch(
        rf"stopped after {DRY_PAGES} pages without a new product; (\d+) listed pages left "
        r"unread as unlikely products: (/\w+/\{slug\}, ){2}/\w+/\{slug\} and \d+ more",
        s.stop_note,
    )
    assert note, s.stop_note
    assert int(note[1]) == len(locs) - len(pages)
    assert len(pages) <= 1 + DRY_PAGES + FETCH_CONCURRENCY


def unlikely_pages(per=5):
    """Listed pages in many unlikely shapes, ``per`` of each, so that none is dropped."""
    return [
        f"{STORE}/{segment}{'/a' * depth}/page{j}.{ext}"
        for segment in sorted(UNLIKELY_SEGMENTS)
        for depth in range(4)
        for ext in ("html", "htm")
        for j in range(per)
    ]


@pytest.mark.parametrize("linked", [False, True], ids=["listed-only", "linked-product"])
def test_a_drought_leaves_shapes_read_without_a_product_complete(monkeypatch, linked):
    monkeypatch.setattr(generic, "DRY_PAGES", 5)
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)
    recipes = [f"{STORE}/recipes/r{k}" for k in range(30)]
    category = f"{STORE}/c/all"
    routes = {
        **pages_store([url(0), url(1), *([category] if linked else []), *recipes]),
        url(0): product_page(node(0)),
        url(1): product_page(node(1)),
        category: links("/products/p9"),
        url(9): product_page(node(9)),
    }
    items, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == (3 if linked else 2)
    if linked:
        # A product the sitemap doesn't list shows it may leave out others
        assert (s.status, s.complete) == ("partial", False)
    else:
        assert (s.status, s.complete) == ("ok", True)
        assert "listed pages left unread as unlikely products: /recipes/{slug}" in s.stop_note


def test_a_drought_before_the_listing_ends_is_partial_even_with_unlikely_pages(monkeypatch):
    monkeypatch.setattr(generic, "READ_AHEAD", 30)
    monkeypatch.setattr(generic, "DRY_PAGES", 20)
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)
    unlikely = unlikely_pages()
    routes = {
        SITEMAP: urlset(url(0), *unlikely),
        url(0): product_page(node(0)),
        **{loc: blank_page() for loc in unlikely},
    }
    _, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert (s.status, s.complete) == ("partial", False)
    assert re.search(r"; at least \d+ listed pages unread", s.stop_note)


# --- Shopware's /{product-name}/{number} (#187) ---


def wild(i):
    return f"{STORE}/blue-widget-{i}/{1000 + i}"


def wild_store(*locs, products=()):
    return {
        SITEMAP: urlset(*locs),
        **{loc: blank_page() for loc in locs},
        **{loc: product_page(node(i, url=loc)) for i, loc in products},
    }


def test_a_non_product_section_under_the_wildcard_is_dropped_alone(monkeypatch, caplog):
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)
    guides = [f"{STORE}/size-guide/{n}" for n in range(1, 21)]
    goods = [(i, wild(i)) for i in range(5)]
    routes = wild_store(*guides, *(loc for _, loc in goods), products=goods)
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 5
    assert (s.status, s.complete) == ("ok", True)
    assert count(fetcher, "/size-guide/") == DEAD_AFTER
    assert "Dropping URL shape /size-guide/{num}" in caplog.text
    assert "Dropping URL shape /{slug}/{num}" not in caplog.text


def test_a_dropped_wildcard_section_alone_is_no_likely_product_clause(monkeypatch, caplog):
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)
    guides = [f"{STORE}/size-guide/{n}" for n in range(1, 21)]
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        _, result, _ = scrape_ld(wild_store(*guides))
    [s] = result.stores
    assert s.status == "error"
    assert "Dropping URL shape /size-guide/{num}" in caplog.text
    assert (DEAD_AFTER, "/{slug}/{num}") in shapes_clause(s.errors[0])[0]
    assert LIKELY not in s.errors[0]


def test_a_non_product_wildcard_section_beside_products_costs_dead_after_pages(monkeypatch):
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)
    press = [f"{STORE}/press-releases/{n}" for n in range(200)]
    goods = [(i, url(i)) for i in range(5)]
    routes = wild_store(*press, *(loc for _, loc in goods), products=goods)
    items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 5
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)
    assert count(fetcher, "/press-releases/") == DEAD_AFTER


def sections(n, per):
    """Wildcard pages over ``n`` first segments, interleaved."""
    return [f"{STORE}/section-{k}/{100 * k + j}" for j in range(per) for k in range(n)]


def test_a_dropped_wildcard_shape_leaves_its_listed_pages_likely(monkeypatch, caplog):
    monkeypatch.setattr(generic, "DRY_PAGES", 20)
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)
    routes = wild_store(
        url(0), *sections(DEAD_AFTER + 1, 3), *unlikely_pages(), products=[(0, url(0))]
    )
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 1
    assert "Dropping URL shape /{slug}/{num}" in caplog.text
    assert (s.status, s.complete) == ("partial", False)
    assert "listed pages unread" in s.stop_note


def test_a_dropped_wildcard_shape_of_found_links_only_leaves_the_store_ok(monkeypatch, caplog):
    monkeypatch.setattr(generic, "DRY_PAGES", 20)
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)
    found = sections(DEAD_AFTER + 1, 2)
    blogs = [f"{STORE}/blog/post{k}" for k in range(30)]
    routes = wild_store(url(0), f"{STORE}/c/all", *blogs, products=[(0, url(0))])
    routes[f"{STORE}/c/all"] = links(*(u.removeprefix(STORE) for u in found))
    routes |= {loc: blank_page() for loc in found}
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 1
    assert "Dropping URL shape /{slug}/{num}" in caplog.text
    assert (s.status, s.complete) == ("ok", True)
    assert "listed pages left unread as unlikely products: /blog/{slug}" in s.stop_note


# --- Shopware's /{category}/.../{product-name}/{number} (#204) ---


def deep_store(*blanks, products=()):
    """A sitemap listing ``blanks`` (pages without a Product) and then ``products``."""
    return wild_store(*blanks, *(loc for _, loc in products), products=products)


def test_deep_shopware_products_listed_after_categories_are_read_first():
    landing = [
        f"{STORE}{path}"
        for k in range(20)
        for path in (f"/Markenwelten/SHOP-x{k}", f"/Aktionen/a{k}", f"/Dept-{k}/Sub-{k}")
    ]
    goods = [(k, f"{STORE}/Dept-{k}/Sub-{k}/Blue-Widget-{k}/{100000 + k}") for k in range(20)]
    goods += [(100 + k, f"{STORE}/Kampagnen/c{k}/Red-Widget-{k}/{200000 + k}") for k in range(5)]
    items, result, fetcher = scrape_ld(deep_store(*landing, products=goods))
    [s] = result.stores
    assert len(items) == 25
    assert s.status == "ok"
    product_urls = {loc for _, loc in goods}
    pages = [u for u in requested(fetcher) if u != SITEMAP and not u.endswith(".txt")]
    assert product_urls & set(pages[:5])


def test_a_deep_top_category_without_products_is_dropped_alone(monkeypatch, caplog):
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)
    parts = [f"{STORE}/Service/Ersatzteile/Blue-Part-{k}/{300000 + k}" for k in range(20)]
    goods = [(k, f"{STORE}/Haushalt/Kueche/Jura-Filter-{k}/{200000 + k}") for k in range(5)]
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ld(deep_store(*parts, products=goods))
    [s] = result.stores
    assert len(items) == 5
    assert (s.status, s.complete) == ("ok", True)
    assert count(fetcher, "/Service/") == DEAD_AFTER
    assert "Dropping URL shape /service/*/*/{num}" in caplog.text
    assert "Dropping URL shape /{slug}/*/*/{num}" not in caplog.text


def test_drought_before_the_listing_ends_says_at_least():
    blanks = [f"{STORE}/u{k}/page{j}" for j in range(4) for k in range(1500)]
    routes = {
        SITEMAP: urlset(url(0), *blanks[:5999]),
        url(0): product_page(node(0)),
        **{loc: blank_page() for loc in blanks},
    }
    _, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "partial"
    found = re.search(r"; at least (\d+) listed pages unread", s.stop_note)
    assert found
    assert READ_AHEAD - FETCH_CONCURRENCY <= int(found[1]) <= READ_AHEAD


def test_sparse_products_in_one_shape_are_no_drought():
    routes = store(600, page=lambda i: product_page(node(i)) if i % 15 == 0 else blank_page())
    items, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 40
    assert (s.status, s.complete) == ("ok", True)


def test_a_repeated_product_is_not_new():
    # No identifier, so pages are keyed by URL
    locs = [f"{url(0)}?color=c{i}" for i in range(300)]
    routes = {SITEMAP: urlset(*locs), **{loc: product_page(node(0, sku=None)) for loc in locs}}
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "partial"
    assert f"stopped after {DRY_PAGES} pages without a new product" in s.stop_note
    # One more window after the homepage is seeded at the first drought
    assert len(pages_requested(fetcher)) <= 1 + 2 * DRY_PAGES + 2 * FETCH_CONCURRENCY


# --- One item per product (#166) ---


def test_a_product_under_two_locale_paths_is_one_item():
    paths = ["/shop/gift-card-GIFTV_Grey.html", "/us/shop/gift-card-GIFTV_Grey.html"]
    routes = {
        SITEMAP: urlset(*(f"{STORE}{p}" for p in paths)),
        **{f"{STORE}{p}": product_page(slug_node(p, sku="GIFTV_Grey")) for p in paths},
    }
    items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 1
    assert all(fetcher.count(f"{STORE}{p}") == 1 for p in paths)
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)


def group_node(path, group_id="904515-M"):
    return {
        "@context": "https://schema.org",
        "@type": "ProductGroup",
        "name": "Oval case",
        "productGroupID": group_id,
        "url": f"{STORE}{path}",
        "hasVariant": [
            {"@type": "Product", "sku": f"{group_id}-{c}", "offers": {"price": "9.00"}}
            for c in ("red", "blue")
        ],
    }


def test_colour_pages_of_one_group_are_one_item():
    paths = [f"/p/oval-case/54008069902{n}" for n in range(4)]
    routes = {
        SITEMAP: urlset(*(f"{STORE}{p}" for p in paths)),
        **{f"{STORE}{p}": product_page(group_node(p)) for p in paths},
    }
    items, _, _ = scrape_ld(routes)
    assert len(items) == 1


def test_a_parent_page_repeating_a_variant_sku_is_one_item():
    variant, parent = "/product/sticks/small-dog/", "/product/sticks/"
    routes = {
        SITEMAP: urlset(f"{STORE}{variant}", f"{STORE}{parent}"),
        **{f"{STORE}{p}": product_page(slug_node(p, sku="F5001")) for p in (variant, parent)},
    }
    items, _, _ = scrape_ld(routes)
    assert len(items) == 1


def test_variant_pages_with_their_own_skus_are_one_item_each():
    paths = [f"/en/shirt/{size}" for size in ("s", "m", "l")]
    routes = {
        SITEMAP: urlset(*(f"{STORE}{p}" for p in paths)),
        **{
            f"{STORE}{p}": product_page(slug_node("/en/shirt", sku=f"SHIRT-{p[-1]}")) for p in paths
        },
    }
    items, _, _ = scrape_ld(routes)
    assert sorted(i["sku"] for i in items) == ["SHIRT-l", "SHIRT-m", "SHIRT-s"]


def test_a_repeat_does_not_count_toward_the_item_limit(monkeypatch):
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)
    locs = [url(0), f"{STORE}/us/products/p0", url(1)]
    routes = {
        SITEMAP: urlset(*locs),
        **{loc: product_page(node(0, url=loc)) for loc in locs[:2]},
        url(1): product_page(node(1)),
    }
    items, result, _ = scrape_ld(routes, max_items_per_store=2)
    assert sorted(i["sku"] for i in items) == ["SKU0", "SKU1"]
    assert result.stores[0].finish_reason == "item_limit"


def test_listed_locale_copies_are_no_drought(monkeypatch):
    monkeypatch.setattr(generic, "DRY_PAGES", 5)
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)
    first = [url(i) for i in range(8)]
    second = [f"{STORE}/fr/products/p{i}" for i in range(8)]
    routes = {
        SITEMAP: urlset(*first, *second),
        **{loc: product_page(node(i % 8, url=loc)) for i, loc in enumerate(first + second)},
    }
    items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 8
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)
    assert all(fetcher.count(loc) == 1 for loc in first + second)


def test_a_filler_sku_on_many_products_is_retired(caplog):
    paths = [f"/products/item-{k}" for k in range(15)]
    routes = {
        SITEMAP: urlset(*(f"{STORE}{p}" for p in paths)),
        **{
            f"{STORE}{p}": product_page(slug_node(p, name=f"Item {k}", sku="FILLER"))
            for k, p in enumerate(paths)
        },
    }
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, _, _ = scrape_ld(routes)
    assert len(items) >= 6
    assert f"Identifier sku:FILLER names {generic.IDENTITY_NAMES} different products" in caplog.text


def test_a_shared_sku_on_nameless_products_does_not_dedupe():
    paths = [f"/products/item-{k}" for k in range(3)]
    routes = {
        SITEMAP: urlset(*(f"{STORE}{p}" for p in paths)),
        **{f"{STORE}{p}": product_page(slug_node(p, name=None, sku="FILLER")) for p in paths},
    }
    items, result, _ = scrape_ld(routes)
    assert len(items) == 3
    assert result.stores[0].status == "ok"


@pytest.mark.parametrize(
    "codes",
    [{"sku": "0"}, {"sku": "N/A"}, {"sku": " "}, {"sku": None, "mpn": "Acme", "brand": "acme"}],
    ids=["zero", "n/a", "blank", "mpn-brand"],
)
def test_placeholder_identifiers_do_not_dedupe(codes):
    paths = ["/products/a", "/products/b"]
    routes = {
        SITEMAP: urlset(*(f"{STORE}{p}" for p in paths)),
        **{f"{STORE}{p}": product_page(slug_node(p, name=p, **codes)) for p in paths},
    }
    items, _, _ = scrape_ld(routes)
    assert len(items) == 2


def test_a_link_differing_from_an_item_only_by_case_is_never_requested():
    routes = {
        SITEMAP: urlset(url(0), f"{STORE}/cat/all"),
        url(0): product_page(node(0, sku=None)),
        f"{STORE}/cat/all": links("/Products/P0"),
        f"{STORE}/Products/P0": product_page(node(0, sku=None)),
    }
    items, _, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count(f"{STORE}/Products/P0") == 0


def test_url_keys_ignore_path_case_for_found_pages_only():
    alt = f"{STORE}/products/p0-alt"
    upper = f"{STORE}/PRODUCTS/P0"
    routes = {
        SITEMAP: urlset(url(0), f"{STORE}/cat/all", upper),
        url(0): product_page(node(0, sku=None)),
        # A listed page whose key repeats is still emitted, as before
        upper: product_page(node(0, sku=None, url=upper)),
        f"{STORE}/cat/all": links("/products/p0-alt"),
        alt: product_page(node(0, sku=None, url=f"{STORE}/Products/P0")),
    }
    items, _, fetcher = scrape_ld(routes)
    assert sorted(i["html_url"] for i in items) == [upper, url(0)]
    assert fetcher.count(alt) == 1


# --- Refusals (#186) ---


def test_a_bot_check_page_stops_the_store():
    routes = store(40, page=lambda i: product_page(node(i)) if i < 6 else BOT_CHECK)
    items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    blocked = [u for u in pages_requested(fetcher) if int(u.rsplit("p", 1)[1]) >= 6]
    assert len(items) == 6
    assert 1 <= len(blocked) <= FETCH_CONCURRENCY
    assert (s.status, s.complete, s.challenge) == ("partial", False, "perimeterx")
    assert s.responses_by_status[307] == len(blocked)
    for text in (s.stop_note, s.hint):
        assert f"stopped at a PerimeterX bot-check page on {url(6)}" in text
        assert f"; {40 - 6 - len(blocked)} listed pages unread" in text


def test_a_bot_check_page_cancels_the_pages_waiting_their_turn():
    # As on hannaandersson.com: one request at a time, paced, so the pages queued
    # behind the first bot-check page are still waiting for the host
    routes = store(40, page=lambda i: product_page(node(i)) if i < 2 else BOT_CHECK)
    items, result, fetcher = scrape_ld(
        routes,
        throttle=True,
        throttle_start_delay=0.02,
        throttle_min_delay=0.02,
        concurrent_requests=1,
        retries=0,
    )
    [s] = result.stores
    assert len(items) == 2
    assert pages_requested(fetcher) == [url(0), url(1), url(2)]
    assert (s.status, s.challenge) == ("partial", "perimeterx")
    assert s.stop_note == (
        f"stopped at a PerimeterX bot-check page on {url(2)}; 37 listed pages unread"
    )


def test_a_bot_check_page_before_any_item_fails_with_the_challenge_hint():
    routes = store(40, page=lambda i: BOT_CHECK)
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert len(pages_requested(fetcher)) <= FETCH_CONCURRENCY
    assert (s.status, s.challenge) == ("error", "perimeterx")
    assert "stopped at a PerimeterX bot-check page on" in s.errors[0]
    assert s.hint.startswith("the store answered with a PerimeterX bot-check page")
    # A store refusing its pages isn't probed for another platform
    assert not fetcher.count(STORE_CONFIG)


def test_a_bot_check_page_under_200_is_counted_as_one_not_as_its_status():
    page = (200, PERIMETERX_PAGE, {"Content-Type": "text/html"})
    _, result, _ = scrape_ld(store(1, page=lambda i: page))
    [s] = result.stores
    assert (s.status, s.challenge) == ("error", "perimeterx")
    assert (
        f"on 0 of 1 product pages checked ({SITEMAP}): 1 answered with a bot-check page;"
        in (s.errors[0])
    )
    assert "answered 200" not in s.errors[0]


def test_a_store_behind_a_bot_check_page_everywhere_is_forbidden():
    routes = {
        ROBOTS: BOT_CHECK,
        HOME: BOT_CHECK,
        **{f"{STORE}{path}": BOT_CHECK for path in generic.SITEMAP_PATHS},
    }
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert (s.status, s.challenge) == ("forbidden", "perimeterx")
    assert s.robots_unreachable == [STORE]
    assert s.hint.startswith("the store answered with a PerimeterX bot-check page")
    assert len(fetcher.requests) == 2 + len(generic.SITEMAP_PATHS)


def test_the_same_answer_on_page_after_page_stops_the_store():
    blocked = (403, "<html>Request blocked</html>")
    routes = store(60, page=lambda i: product_page(node(i)) if i < 3 else blocked)
    items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 3
    assert len(set(pages_requested(fetcher))) <= 3 + SAME_ANSWER_PAGES + FETCH_CONCURRENCY
    assert (s.status, s.complete, s.challenge) == ("partial", False, None)
    assert (
        f"stopped after {SAME_ANSWER_PAGES} pages in a row answered 403 with the same "
        "28-byte page; " in s.stop_note
    )


@pytest.mark.parametrize(
    "answer",
    [
        lambda i: (404, "<html>Not found</html>"),  # gone pages are no refusal
        lambda i: (410, ""),
        lambda i: (403, f"<html>blocked {i}</html>"),  # bodies that differ
        lambda i: (307, ""),
    ],
    ids=["404", "410", "403-varied", "307-every-other"],
)
def test_other_runs_of_non_answers_go_on(answer):
    # A product every other page breaks a run of identical answers
    def page(i):
        if i >= 30 or (i % 2 and answer(i)[0] == 307):
            return product_page(node(i))
        return answer(i)

    items, result, _ = scrape_ld(store(35, page=page))
    [s] = result.stores
    assert len(items) >= 5
    assert "in a row" not in (s.stop_note or "")


def test_robots_disallowed_pages_move_no_stop_rule(caplog, pages_made):
    old = [f"{STORE}/products/old-{i}" for i in range(60)]
    routes = {
        ROBOTS: (200, "User-agent: *\nDisallow: /products/old-\n"),
        SITEMAP: urlset(*old, *(url(i) for i in range(5))),
        **{loc: product_page(node(0)) for loc in old},
        **{url(i): product_page(node(i)) for i in range(5)},
    }
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ld(routes)
    [pages] = pages_made
    assert count(fetcher, "/products/old-") == 0
    assert len(items) == 5
    assert result.stores[0].status == "ok"
    assert "Dropping URL shape" not in caplog.text
    assert (pages.dry_fetched, pages.since_new, pages.counts.robots) == (0, 0, 60)


def test_a_productive_shape_overtakes_a_larger_one_listed_first(monkeypatch):
    a = [f"{STORE}/a/a{i}" for i in range(80)]
    b = [f"{STORE}/b/b{i}" for i in range(30)]
    routes = {
        SITEMAP: urlset(*a, *b),
        a[0]: product_page(node(0, url=a[0])),
        **{loc: blank_page() for loc in a[1:]},
        **{loc: product_page(node(i + 1, url=loc)) for i, loc in enumerate(b)},
    }
    fetcher = FakeFetcher(routes)
    a_before = []

    async def adapter(ctx, emit):
        async def counted(item):
            if "/b/" in item["html_url"]:
                a_before.append(count(fetcher, "/a/"))
            await emit(item)

        return await generic.read_pages(ctx, counted)

    monkeypatch.setitem(runner.ADAPTERS, "generic", adapter)
    items, result, _ = scrape_ld(fetcher)
    [s] = result.stores
    assert len(items) == 31
    assert (s.status, s.complete) == ("ok", True)
    assert len(a_before) == 30
    assert a_before[-1] <= 20


def test_products_only_reads_in_listing_order(read_pages):
    read_pages(keep=lambda loc: "/p/" in loc, product_shape="/<collection>/p/<slug>")
    locs = [
        loc
        for i in range(3)
        for loc in (f"{STORE}/shop/p/a{i}", f"{STORE}/store/p/b{i}-12345", f"{STORE}/sale/p/c{i}")
    ]
    routes = {
        SITEMAP: urlset(*locs),
        **{loc: product_page(node(i, url=loc)) for i, loc in enumerate(locs)},
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 9
    assert requested(fetcher) == [SITEMAP, *locs]


def test_products_named_by_a_query_parameter_are_each_new():
    locs = [f"{STORE}/index.php?route=product/product&product_id={i}" for i in range(120)]
    routes = {
        SITEMAP: urlset(*locs),
        **{loc: product_page(node(i, url=None)) for i, loc in enumerate(locs)},
    }
    items, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 120
    assert (s.status, s.complete) == ("ok", True)


def test_a_product_url_naming_the_homepage_is_not_its_key():
    items, result, _ = scrape_ld(store(120, page=lambda i: product_page(node(i, url=HOME))))
    [s] = result.stores
    assert len(items) == 120
    assert (s.status, s.complete) == ("ok", True)


# --- read_pages for another platform ---

SHAPE = "/products/<slug>"
OTHER_PAGES = [f"{STORE}/about", f"{STORE}/blog/post-1", "https://elsewhere.test/contact"]


def is_product(loc):
    return "/products/" in loc


@pytest.fixture
def read_pages(monkeypatch):
    """Route platform="generic" through read_pages with these options."""

    def use(**options):
        async def adapter(ctx, emit):
            return await generic.read_pages(ctx, emit, **options)

        monkeypatch.setitem(runner.ADAPTERS, "generic", adapter)

    return use


def test_read_pages_reads_only_kept_pages(read_pages):
    read_pages(platform="other", source="product_page", keep=is_product, product_shape=SHAPE)
    routes = {**store(2), SITEMAP: urlset(OTHER_PAGES[0], url(0), *OTHER_PAGES[1:], url(1))}
    items, result, fetcher = scrape_ld(routes)
    assert sorted(i["html_url"] for i in items) == [url(0), url(1)]
    assert {(i["platform"], i["source"]) for i in items} == {("other", "product_page")}
    assert requested(fetcher) == [SITEMAP, url(0), url(1)]
    [s] = result.stores
    assert s.status == "ok"
    assert s.complete  # neither the filtered pages nor the off-site one count against it


def test_read_pages_without_source_adds_no_source_key(read_pages):
    read_pages(platform="other")
    items, _, _ = scrape_ld(store(1))
    assert items[0]["platform"] == "other"
    assert "source" not in items[0]


def test_read_pages_with_every_page_filtered_is_an_error(read_pages):
    read_pages(keep=is_product, product_shape=SHAPE)
    _, result, fetcher = scrape_ld({SITEMAP: urlset(*OTHER_PAGES)})
    [s] = result.stores
    assert s.status == "error"
    assert f"no product page ({SHAPE}) among the 3 pages listed ({SITEMAP})" in s.errors[0]
    assert not any(page in requested(fetcher) for page in OTHER_PAGES)
    assert_fast_exit(s)


def test_read_pages_with_empty_sitemap_is_still_empty(read_pages):
    read_pages(keep=is_product, product_shape=SHAPE)
    _, result, _ = scrape_ld({SITEMAP: urlset()})
    assert result.stores[0].status == "empty"


async def test_read_pages_needs_product_shape_with_keep():
    with pytest.raises(ValueError, match="product_shape"):
        await generic.read_pages(None, None, keep=is_product)


def test_group_variants_from_has_variant_and_is_variant_of_are_all_exported():
    group = {
        "@type": "ProductGroup",
        "@id": f"{url(0)}#group",
        "name": "Tee",
        "url": url(0),
        "hasVariant": [{"@id": f"{url(0)}#s"}],
    }

    def size(sku):
        return {
            "@type": "Product",
            "@id": f"{url(0)}#{sku.lower()}",
            "sku": sku,
            "isVariantOf": {"@id": f"{url(0)}#group"},
            "offers": {"@type": "Offer", "price": "10.00", "priceCurrency": "USD"},
        }

    routes = {
        SITEMAP: urlset(url(0)),
        url(0): product_page({"@graph": [group, size("S"), size("L")]}),
    }
    items, _, _ = scrape_ld(routes)
    [item] = items
    assert [v["sku"] for v in item["hasVariant"]] == ["S", "L"]


def test_generic_pages_without_a_product_do_not_make_the_store_partial():
    # A generic sitemap can list category and info pages beside the products
    routes = store(2) | {
        SITEMAP: urlset(f"{STORE}/about", url(0), url(1)),
        f"{STORE}/about": blank_page(),
    }
    items, result, _ = scrape_ld(routes)
    assert len(items) == 2
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


# --- read_pages after a caller drained the listing ---

PREFIX = "no listing gave a product"


@pytest.fixture
def drained(monkeypatch):
    """Route platform="generic" through an adapter that drains a ``_Listing`` built
    with ``listing``'s options, then (with ``pick``) reads ``pick(locs)`` through
    read_pages with ``options``; return what it saw."""
    seen = {}

    def use(*, listing=None, pick=None, **options):
        async def adapter(ctx, emit):
            seen["listing"] = generic._Listing(ctx, **(listing or {}))
            seen["locs"] = [loc async for loc in seen["listing"].locs()]
            if pick is None:
                return True
            return await generic.read_pages(
                ctx, emit, listing=seen["listing"], urls=pick(seen["locs"]), **options
            )

        monkeypatch.setitem(runner.ADAPTERS, "generic", adapter)
        return seen

    return use


def test_read_pages_reads_only_the_given_urls(drained):
    drained(pick=lambda locs: locs[::2], platform="other", source="product_page")
    items, result, fetcher = scrape_ld(store(4))
    assert [i["html_url"] for i in items] == [url(0), url(2)]
    assert {(i["platform"], i["source"]) for i in items} == {("other", "product_page")}
    assert requested(fetcher) == [SITEMAP, url(0), url(2)]
    [s] = result.stores
    assert s.status == "ok"
    assert s.complete


def test_read_pages_with_urls_and_no_item_raises_even_without_a_sitemap(drained):
    page = f"{STORE}/x"
    drained(pick=lambda _: [page], reason_prefix=PREFIX)
    _, result, fetcher = scrape_ld({page: blank_page()})
    [s] = result.stores
    assert s.status == "error"
    assert (
        f"GenericError: {PREFIX}; no schema.org Product JSON-LD or microdata on 1 of 1 "
        "product pages checked; without a Product by URL shape: 1 /{slug}; no more pages listed"
    ) in s.errors[0]
    assert page in requested(fetcher)


def test_read_pages_with_urls_and_no_item_names_the_sitemaps(drained):
    drained(pick=lambda locs: locs)
    _, result, _ = scrape_ld(store(2, page=lambda i: blank_page()))
    [s] = result.stores
    assert s.status == "error"
    assert (
        f"2 of 2 product pages checked ({SITEMAP}); without a Product by URL shape: "
        "2 /products/{slug}; no more pages listed"
    ) in s.errors[0]


def test_reason_prefix_starts_the_bail_reason(drained):
    # Product pages, so no URL shape is dropped before bail fires
    drained(pick=lambda locs: locs, reason_prefix=PREFIX, keep=is_product, product_shape=SHAPE)
    routes = store(60, page=lambda i: slow(blank_page(), 0.1))
    _, result, _ = scrape_ld(routes, bail=0.4)
    [s] = result.stores
    assert (s.status, s.finish_reason) == ("error", "bail")
    assert s.errors[0].startswith(f"{PREFIX}; no schema.org Product")
    assert "stopped at --bail (0.4s)" in s.errors[0]


async def test_read_pages_with_empty_urls_is_a_caller_bug():
    with pytest.raises(ValueError, match="urls"):
        await generic.read_pages(None, None, urls=[])


def test_listing_paths_tried_when_robots_txt_names_no_sitemap(drained):
    first = f"{STORE}/1_index_sitemap.xml"
    seen = drained(listing={"paths": ("/1_index_sitemap.xml", *generic.SITEMAP_PATHS)})
    _, _, fetcher = scrape_ld({first: urlset(url(0)), SITEMAP: urlset(url(1))})
    assert seen["locs"] == [url(0)]
    assert requested(fetcher) == [first]


def test_listing_choose_keeps_every_sitemap_and_records_sources(drained):
    products, categories = f"{STORE}/products.xml", f"{STORE}/categories.xml"
    routes = {
        SITEMAP: sitemapindex(products, categories),
        products: urlset(url(0), url(1)),
        categories: urlset(f"{STORE}/c/shoes", url(0)),
    }
    seen = drained(listing={"choose": lambda sources: sources})
    scrape_ld(routes)
    assert seen["locs"] == [url(0), url(1), f"{STORE}/c/shoes", url(0)]
    # A loc listed twice keeps its first sitemap
    assert seen["listing"].source_of == {
        url(0): products,
        url(1): products,
        f"{STORE}/c/shoes": categories,
    }


def test_listing_default_choose_records_sources_of_product_sitemaps(drained):
    products, categories = f"{STORE}/products.xml", f"{STORE}/categories.xml"
    routes = {
        SITEMAP: sitemapindex(categories, products),
        products: urlset(url(0)),
        categories: urlset(f"{STORE}/c/shoes"),
    }
    seen = drained()
    scrape_ld(routes)
    assert seen["listing"].source_of == {url(0): products}


# --- Link following ---


def links(*hrefs, rel=None, head=""):
    attr = f' rel="{rel}"' if rel else ""
    anchors = "".join(f'<a href="{h}"{attr}>x</a>' for h in hrefs)
    return html(f"<head>{head}</head><body>{anchors}</body>")


def slug_node(path, **extra):
    return node(path, url=f"{STORE}{path}", **extra)


def products_at(*paths):
    return {f"{STORE}{p}": product_page(slug_node(p)) for p in paths}


def test_a_link_to_a_product_already_emitted_adds_no_item():
    routes = {
        SITEMAP: urlset(url(0), f"{STORE}/cat/all"),
        url(0): product_page(node(0)),
        f"{STORE}/cat/all": links("/products/p0-alt"),
        f"{STORE}/products/p0-alt": product_page(node(0)),
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count(f"{STORE}/products/p0-alt") == 1
    assert (result.stores[0].status, result.stores[0].complete) == ("ok", True)


def test_robots_disallowed_links_cost_nothing(pages_made):
    members = [f"/members/m{i}" for i in range(40)]
    goods = ["/products/a", "/products/b", "/products/c"]
    routes = {
        ROBOTS: (200, "User-agent: *\nDisallow: /members/\n"),
        HOME: links(*members, *goods),
        **products_at(*goods),
    }
    items, result, fetcher = scrape_ld(routes)
    [pages] = pages_made
    assert count(fetcher, "/members/") == 0
    assert len(items) == 3
    assert pages.found_pages == 1  # the homepage
    stats = pages.frontier.stats.get(generic.shape(f"{STORE}/members/m0"))
    assert stats is None or stats.fetched == 0
    assert pages.found_counts.robots == 40


def test_robots_figures_come_from_each_count():
    routes = {
        ROBOTS: (200, "User-agent: *\nDisallow: /account/\n"),
        SITEMAP: urlset(f"{STORE}/a/one", f"{STORE}/a/two"),
        f"{STORE}/a/one": blank_page(),
        f"{STORE}/a/two": slow(redirect(f"{STORE}/a/one"), 0.05),
        HOME: links("/account/login"),
    }
    _, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "error"
    assert fetcher.count(HOME) == 1
    listed, _, linked = s.errors[0].partition("; then followed links from the homepage")
    assert "1 redirected to a page already fetched" in listed
    assert "disallowed by robots.txt" not in listed
    assert "1 disallowed by robots.txt" in linked


@pytest.mark.parametrize(
    "page",
    [
        links("/products/a", rel="nofollow"),
        links("/products/a", rel="sponsored"),
        links("/products/a", rel="ugc noopener"),
        links("/products/a", head='<meta name="robots" content="noindex, nofollow">'),
        links("/products/a", head='<meta name="robots" content="none">'),
        (
            200,
            '<a href="/products/a">x</a>',
            {"Content-Type": "text/html", "X-Robots-Tag": "nofollow"},
        ),
    ],
    ids=["rel-nofollow", "sponsored", "ugc", "meta-nofollow", "meta-none", "x-robots-tag"],
)
def test_nofollow_links_are_not_followed(page):
    routes = {HOME: page, **products_at("/products/a")}
    items, _, fetcher = scrape_ld(routes)
    assert items == []
    assert fetcher.count(f"{STORE}/products/a") == 0


def test_listed_pages_are_read_whatever_nofollow_says():
    routes = {
        SITEMAP: urlset(f"{STORE}/cat/all", url(0)),
        f"{STORE}/cat/all": links("/products/a", rel="nofollow"),
        url(0): product_page(node(0)),
        **products_at("/products/a"),
    }
    items, _, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count(url(0)) == 1
    assert fetcher.count(f"{STORE}/products/a") == 0


OFF_SITE = ("https://other.example/products/x", "https://blog.shop.test/products/y")


@pytest.mark.parametrize("listed", [False, True], ids=["homepage", "listed-category"])
def test_off_site_links_are_not_followed(listed):
    page = links(*OFF_SITE, "/products/a")
    routes = {**products_at("/products/a")}
    if listed:
        routes |= {SITEMAP: urlset(f"{STORE}/cat/all"), f"{STORE}/cat/all": page}
    else:
        routes[HOME] = page
    items, _, fetcher = scrape_ld(routes)
    assert [i["html_url"] for i in items] == [f"{STORE}/products/a"]
    assert not [r.url for r in fetcher.requests if "other.example" in r.url or "blog." in r.url]


def test_link_depth_is_capped():
    routes = {
        HOME: links("/d1/x"),
        f"{STORE}/d1/x": links("/d2/x"),
        f"{STORE}/d2/x": links("/products/three", "/d3/x"),
        f"{STORE}/d3/x": links("/products/four", "/d3/x?page=2"),
        **products_at("/products/three", "/products/four"),
    }
    items, _, fetcher = scrape_ld(routes)
    assert [i["html_url"] for i in items] == [f"{STORE}/products/three"]
    assert fetcher.count(f"{STORE}/d3/x") == 1
    assert fetcher.count(f"{STORE}/products/four") == 0
    assert fetcher.count(f"{STORE}/d3/x?page=2") == 0


def test_a_page_queues_only_its_first_links(pages_made):
    routes = {HOME: links(*(f"/x/l{i}" for i in range(400)))}
    scrape_ld(routes)
    [pages] = pages_made
    seen = pages.frontier.seen
    assert f"{STORE}/x/l{generic.LINKS_PER_PAGE - 1}" in seen
    assert f"{STORE}/x/l{generic.LINKS_PER_PAGE}" not in seen


def test_links_already_queued_leave_the_cap_to_new_ones():
    menu = [f"/n/m{i}" for i in range(generic.LINKS_PER_PAGE + 50)]
    routes = {HOME: links(*menu)}
    for i, path in enumerate(menu):
        routes[f"{STORE}{path}"] = links(*menu, f"/products/x{i}")
        routes |= products_at(f"/products/x{i}")
    items, _, _ = scrape_ld(routes, max_items_per_store=3)
    assert len(items) == 3


def test_pagination_keeps_the_depth():
    sub = f"{STORE}/cat/sub"

    def page(n):
        nxt = [f"/cat/sub?page={n + 1}"] if n < 6 else []
        return links(f"/products/c{n}", *nxt)

    routes = {
        HOME: links("/cat"),
        f"{STORE}/cat": links("/cat/sub"),
        sub: page(1),
        **{f"{sub}?page={n}": page(n) for n in range(2, 7)},
        **products_at(*(f"/products/c{n}" for n in range(1, 7))),
    }
    items, _, fetcher = scrape_ld(routes)
    assert sorted(i["html_url"] for i in items) == [f"{STORE}/products/c{n}" for n in range(1, 7)]
    assert fetcher.count(f"{sub}?page=6") == 1


def test_a_pagination_page_without_new_links_ends_the_chain():
    sub = f"{STORE}/cat"
    routes = {
        HOME: links("/cat", "/products/a"),
        sub: links("/products/a", "/cat?page=2"),
        f"{sub}?page=2": links("/products/a", "/cat?page=3"),
        f"{sub}?page=3": links("/products/a", "/cat?page=4"),
        **products_at("/products/a"),
    }
    _, _, fetcher = scrape_ld(routes)
    assert fetcher.count(f"{sub}?page=2") == 1
    assert fetcher.count(f"{sub}?page=3") == 0


def test_link_page_limit_stops_following(monkeypatch, caplog):
    monkeypatch.setattr(generic, "MAX_LINK_PAGES", 60)
    routes = {HOME: links(*(f"/h{k}/index" for k in range(20)))}
    for k in range(20):
        leaves = [f"/h{k}/a/leaf{j}" for j in range(8)]
        routes[f"{STORE}/h{k}/index"] = links(f"/products/h{k}", *leaves)
        routes |= products_at(f"/products/h{k}")
        for j, leaf in enumerate(leaves):
            routes[f"{STORE}{leaf}"] = links(f"/products/h{k}-{j}")
            routes |= products_at(f"/products/h{k}-{j}")
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        _, result, fetcher = scrape_ld(routes)
    non_product = [u for u in requested(fetcher) if "/h" in u and "/products/" not in u]
    non_product += [u for u in requested(fetcher) if u == HOME]
    assert 60 <= len(non_product) <= 60 + FETCH_CONCURRENCY
    assert "Stopped following links at the 60-page limit" in caplog.text
    assert count(fetcher, "/leaf") < 160
    assert result.stores[0].status == "partial"


def test_link_page_limit_keeps_listed_and_promoted_pages(monkeypatch, caplog):
    monkeypatch.setattr(generic, "MAX_LINK_PAGES", 60)
    monkeypatch.setattr(generic, "READ_AHEAD", 10)
    # Category URLs with an id rank with the products, so their links are queued
    # while the listing is held back
    cats = {
        f"{STORE}/cat/{c}-1000": links(
            *(f"/f{c}{k}/x{j}" for k in range(10) for j in range(4)), "/products/p25"
        )
        for c in "ab"
    }
    routes = {
        SITEMAP: urlset(url(0), *cats, *(url(i) for i in range(1, 31))),
        **cats,
        **{url(i): product_page(node(i)) for i in range(31)},
    }
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert "Stopped following links at the 60-page limit" in caplog.text
    assert sorted(i["html_url"] for i in items) == sorted(url(i) for i in range(31))
    assert fetcher.count(url(25)) == 1
    assert (s.status, s.complete) == ("ok", True)


def test_sitemap_category_links_leave_the_sitemap_in_charge():
    cats = [f"{STORE}/cat/c{k}" for k in range(3)]
    goods = [f"/products/g{i}" for i in range(5)]
    routes = {
        SITEMAP: urlset(*cats),
        cats[0]: links(*goods[:2]),
        cats[1]: links(*goods[2:]),
        cats[2]: links(goods[0], "/products/gone"),
        **products_at(*goods),
    }
    items, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 5
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)


def test_a_drought_among_found_pages_ends_link_following(caplog):
    # One shape each, so a category isn't held behind the pages another one links to
    cats = [f"{STORE}/c{k}/all" for k in range(3)]
    routes = {
        SITEMAP: urlset(*(url(i) for i in range(20)), *cats),
        **{url(i): product_page(node(i)) for i in range(20)},
    }
    for k, cat in enumerate(cats):
        found = [f"/n{k}x{seg}/q{j}" for seg in range(15) for j in range(10)]
        routes[cat] = links(*found)
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    assert "Stopped following links after" in caplog.text
    assert len(items) == 20
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)
    pages = [u for u in requested(fetcher) if u != SITEMAP]
    assert len(pages) <= 23 + DRY_PAGES + FETCH_CONCURRENCY


def content_store(**extra):
    locs = [f"{STORE}/{seg}/page{j}" for j in range(20) for seg in ("about", "guides", "stories")]
    goods = [f"/products/g{i}" for i in range(4)]
    return locs, {**pages_store(locs, **extra), HOME: links(*goods), **products_at(*goods)}


def test_homepage_is_seeded_early_on_a_sitemap_without_products():
    locs, routes = content_store()
    items, result, fetcher = scrape_ld(routes)
    [s] = result.stores
    pages = [u for u in requested(fetcher) if u in locs or u == HOME]
    assert HOME in pages[: HINT_AFTER + 2 * FETCH_CONCURRENCY + 1]
    assert len(items) == 4
    assert s.status == "partial"
    assert "following links from the homepage" in s.stop_note


def test_homepage_seed_finds_products_before_bail():
    _, routes = content_store(page=lambda loc: slow(blank_page(), 0.05))
    items, _, _ = scrape_ld(routes, bail=2)
    assert len(items) == 4


def test_empty_sitemap_seeds_the_homepage():
    _, result, fetcher = scrape_ld({SITEMAP: urlset(), HOME: links("/about")})
    [s] = result.stores
    assert fetcher.count(HOME) == 1
    assert (s.status, s.complete) == ("empty", True)


def test_empty_sitemap_with_linked_products_is_partial():
    goods = ["/products/a", "/products/b"]
    routes = {SITEMAP: urlset(), HOME: links(*goods), **products_at(*goods)}
    items, result, _ = scrape_ld(routes)
    assert len(items) == 2
    assert result.stores[0].status == "partial"


def test_short_listing_seeds_the_homepage_once_drained():
    goods = ["/products/a", "/products/b"]
    locs = [f"{STORE}/info/i{k}" for k in range(3)]
    routes = {**pages_store(locs), HOME: links(*goods), **products_at(*goods)}
    items, result, fetcher = scrape_ld(routes)
    assert fetcher.count(HOME) == 1
    assert requested(fetcher).index(HOME) > max(requested(fetcher).index(loc) for loc in locs)
    assert len(items) == 2
    assert result.stores[0].status == "partial"


@pytest.mark.parametrize("platform", ["generic", "auto"])
def test_no_sitemap_homepage_without_links_names_the_walk(platform):
    _, result, fetcher = scrape(
        {HOME: html("<body></body>"), f"{STORE}/about": blank_page()}, platform=platform
    )
    [s] = result.stores
    assert s.status == "error"
    assert "no sitemap found at" in s.errors[0]
    assert (
        "then followed links from the homepage: 1 pages checked, none with a Product" in s.errors[0]
    )
    assert fetcher.count(HOME) == 1


@pytest.mark.parametrize("platform", ["generic", "auto"])
def test_no_sitemap_walk_without_a_product_is_an_error(platform):
    routes = {HOME: links("/about"), f"{STORE}/about": blank_page()}
    _, result, fetcher = scrape(routes, platform=platform)
    [s] = result.stores
    assert s.status == "error"
    assert "no sitemap found at" in s.errors[0]
    assert (
        "then followed links from the homepage: 2 pages checked, none with a Product" in s.errors[0]
    )
    assert fetcher.count(HOME) == 1


def test_no_sitemap_walk_blocked_by_robots_is_not_robots_blocked():
    routes = {
        ROBOTS: (200, "User-agent: *\nDisallow: /cart\nDisallow: /account\n"),
        HOME: links("/cart", "/account", "/gone"),
    }
    _, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert s.status == "error"
    assert "no sitemap found at" in s.errors[0]
    assert "2 disallowed by robots.txt" in s.errors[0]


def test_a_listed_page_found_by_a_link_first_keeps_the_sitemaps_rules(monkeypatch):
    monkeypatch.setattr(generic, "READ_AHEAD", 10)
    first, second = f"{STORE}/sitemap-1.xml", f"{STORE}/sitemap-2.xml"
    blanks = spread(15, segments=5)
    late = f"{STORE}/products/late"
    routes = {
        SITEMAP: sitemapindex(first, second),
        first: urlset(f"{STORE}/cat/all", *blanks),
        second: urlset(*(url(i) for i in range(3)), late),
        f"{STORE}/cat/all": links("/products/late"),
        **{loc: blank_page() for loc in blanks},
        **{url(i): product_page(node(i)) for i in range(3)},
        late: (503, ""),
    }
    items, result, fetcher = scrape_ld(routes, retries=0)
    [s] = result.stores
    assert len(items) == 3
    assert (s.status, s.complete) == ("partial", False)
    assert fetcher.count(late) == 1


def test_products_named_by_a_query_parameter_are_found_by_links():
    paths = [f"/index.php?route=product/product&product_id={i}" for i in range(5)]
    routes = {
        HOME: links(*(p.replace("&", "&amp;") for p in paths)),
        **{f"{STORE}{p}": product_page(node(i, url=None)) for i, p in enumerate(paths)},
    }
    items, _, _ = scrape_ld(routes)
    assert len(items) == 5


def test_only_requests_count_as_fetched_pages(pages_made):
    moved = [f"{STORE}/m{i % 10}/{i}" for i in range(30)]
    routes = {SITEMAP: urlset(url(0), *moved), url(0): product_page(node(0))}
    for i, loc in enumerate(moved):
        routes[loc] = redirect(f"{STORE}/c/{i}")
        routes[f"{STORE}/c/{i}"] = links(f"/c/{i}", f"/products/q{i}")
        routes |= products_at(f"/products/q{i}")
    items, _, fetcher = scrape_ld(routes)
    [pages] = pages_made
    assert len(items) == 31
    for i in range(30):
        assert fetcher.count(f"{STORE}/c/{i}") == 1
    chains = [u for u in requested(fetcher) if u != SITEMAP and "/c/" not in u]
    assert pages.fetched == len(chains)


def test_homepage_reached_by_a_listed_redirect_is_not_requested_again(pages_made):
    locs = [f"{STORE}/s{k}/old" for k in range(6)]
    goods = ["/products/a", "/products/b"]
    routes = {
        **pages_store(locs),
        locs[0]: redirect(HOME),
        HOME: links(*goods),
        **products_at(*goods),
    }
    items, _, fetcher = scrape_ld(routes)
    [pages] = pages_made
    assert fetcher.count(HOME) == 1
    assert len(items) == 2
    # Read as the listed page's redirect target, not counted again as a skipped homepage
    assert pages.home_seeded
    assert pages.found_counts == generic._Counts()


def test_keep_reads_the_listing_lazily(read_pages):
    read_pages(keep=is_product, product_shape=SHAPE)
    children = [f"{STORE}/sitemap-products-{n}.xml" for n in range(60)]
    routes = {SITEMAP: sitemapindex(*children)}
    for n, child in enumerate(children):
        routes[child] = urlset(url(n))
        routes[url(n)] = product_page(node(n))
    items, _, fetcher = scrape_ld(routes, max_items_per_store=2)
    assert len(items) == 2
    # Listing order is kept, so no child sitemap is read ahead to rank the pages
    assert sum(fetcher.count(child) for child in children) < 20


def test_keep_reads_no_link_and_no_homepage(read_pages):
    read_pages(keep=is_product, product_shape=SHAPE)
    blanks = [f"{STORE}/products/b{i}" for i in range(30)]
    goods = [url(i) for i in range(5)]
    routes = {
        SITEMAP: urlset(*blanks, *goods),
        **{loc: links("/products/unlisted") for loc in blanks},
        **{url(i): product_page(node(i)) for i in range(5)},
    }
    items, _, fetcher = scrape_ld(routes)
    assert len(items) == 5
    assert pages_requested(fetcher) == [*blanks, *goods]
    assert fetcher.count(HOME) == 0


def keep_routes():
    gone = [f"{STORE}/products/gone{i}" for i in range(120)]
    locs = [url(0), *gone, *(url(i) for i in range(1, 6))]
    routes = {
        SITEMAP: urlset(*locs),
        **{loc: (404, "") for loc in gone},
        **{url(i): product_page(node(i)) for i in range(6)},
    }
    return locs, routes


def test_keep_has_no_drought(read_pages):
    read_pages(keep=is_product, product_shape=SHAPE)
    _, routes = keep_routes()
    items, result, _ = scrape_ld(routes)
    [s] = result.stores
    assert len(items) == 6
    # The gone pages leave the store complete, with a note that counts them
    assert (s.status, s.complete) == ("ok", True)
    assert s.stop_note == "120 of 126 listed product pages gave no item: 120 answered 404"


def test_products_only_pages_after_an_item_have_no_drought(monkeypatch):
    locs, routes = keep_routes()
    made = []

    async def adapter(ctx, emit):
        pages = generic._Pages(ctx, emit, generic._Listing(ctx), urls=locs, products_only=True)
        pages.emitted = True  # as _squarespace._read_missing does
        made.append(pages)
        await pages.run()
        return not pages.failed

    monkeypatch.setitem(runner.ADAPTERS, "generic", adapter)
    items, _, _ = scrape_ld(routes)
    assert len(items) == 6
    assert made[0].failed is False


# --- Links from product pages, and the homepage, after a stall (#167) ---


def linked_product(node_, *hrefs, head=""):
    """A product page that links ``hrefs``."""
    _, body, headers = product_page(node_)
    anchors = "".join(f'<a href="{h}">x</a>' for h in hrefs)
    body = body.replace("<head>", f"<head>{head}").replace("<body>", f"<body>{anchors}")
    return 200, body, headers


def looks(n):
    """Listed root-level pages without a Product: never dropped, so they outlast a
    drought, and once read without a Product, unlikely products."""
    return [f"{STORE}/look-{k}" for k in range(n)]


@pytest.fixture
def small_drought(monkeypatch):
    monkeypatch.setattr(generic, "DRY_PAGES", 5)
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)


def stalled_store(*hrefs, head="", before=(), home=None):
    """A sitemap listing ``before``, one product page linking ``hrefs``, and 40
    root-level pages without a Product; two unlisted products at url(1) and url(2)."""
    routes = {
        **pages_store([*before, url(0), *looks(40)]),
        url(0): linked_product(node(0), *hrefs, head=head),
        url(1): product_page(node(1)),
        url(2): product_page(node(2)),
        f"{STORE}/info/about-us": blank_page(),
        f"{STORE}/gadget.html": product_page(slug_node("/gadget.html")),
    }
    if home is not None:
        routes[HOME] = home
    return routes


def test_product_page_links_are_read_only_at_a_drought(small_drought, caplog):
    routes = stalled_store("/products/p1", "/products/p2", "/info/about-us", home=blank_page())
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ld(routes)
    log = requested(fetcher)
    first_look = log.index(looks(1)[0])
    assert sorted(i["sku"] for i in items) == ["SKU0", "SKU1", "SKU2"]
    assert log.index(url(1)) > first_look + generic.DRY_PAGES - 1
    assert fetcher.count(url(1)) == fetcher.count(url(2)) == fetcher.count(HOME) == 1
    # Its shape gave no product, so it stays held
    assert fetcher.count(f"{STORE}/info/about-us") == 0
    assert "reading the homepage and 2 links from product pages" in caplog.text
    [s] = result.stores
    assert s.status == "partial"


@pytest.mark.parametrize(
    ("hrefs", "head"),
    [
        (["/gadget.html"], ""),
        (["/products/p1"], '<meta name="robots" content="nofollow">'),
    ],
    ids=["root-level", "nofollow"],
)
def test_product_page_links_that_are_never_held(small_drought, hrefs, head):
    routes = stalled_store(*hrefs, head=head, home=blank_page())
    items, _, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count(f"{STORE}{hrefs[0]}") == 0


def test_a_product_page_at_the_link_depth_limit_holds_no_link(pages_made):
    routes = {
        HOME: links("/d1/x"),
        f"{STORE}/d1/x": links("/products/a", "/d2/x"),
        f"{STORE}/d2/x": links("/products/b"),
        f"{STORE}/products/a": linked_product(slug_node("/products/a"), "/products/held-a"),
        f"{STORE}/products/b": linked_product(slug_node("/products/b"), "/products/held-b"),
    }
    items, _, _ = scrape_ld(routes)
    [pages] = pages_made
    assert len(items) == 2
    assert f"{STORE}/products/held-a" in pages._held
    assert f"{STORE}/products/held-b" not in pages._held


def test_a_link_page_limit_reached_stops_at_the_drought_without_a_seed(small_drought, monkeypatch):
    monkeypatch.setattr(generic, "MAX_LINK_PAGES", 2)
    routes = stalled_store("/products/p1", before=[f"{STORE}/c/all"], home=blank_page())
    routes[f"{STORE}/c/all"] = links("/x/one", "/x/two", "/x/three")
    routes |= {f"{STORE}/x/{n}": blank_page() for n in ("one", "two", "three")}
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count(url(1)) == fetcher.count(HOME) == 0
    assert result.stores[0].stop_note.startswith("stopped after 5 pages without a new product")


@pytest.mark.parametrize("held", [True, False], ids=["held-link", "nothing-held"])
def test_a_homepage_seeded_before_the_first_item_leaves_the_held_links(
    small_drought, monkeypatch, held
):
    monkeypatch.setattr(generic, "READ_AHEAD", 1)  # listing order
    cats = [f"{STORE}/c/cat{k}" for k in range(generic.HINT_AFTER)]
    hrefs = ["/products/p1"] if held else []
    routes = stalled_store(*hrefs, before=cats, home=blank_page())
    items, result, fetcher = scrape_ld(routes)
    assert fetcher.count(HOME) == 1
    assert len(items) == (2 if held else 1)
    # Without a link to release, no second window
    windows = 2 if held else 1
    dry = generic.DRY_PAGES
    assert (windows - 1) * dry < count(fetcher, "/look-") <= windows * dry
    assert result.stores[0].status == "partial"


def test_a_homepage_already_requested_adds_nothing_at_a_drought(small_drought, monkeypatch):
    monkeypatch.setattr(generic, "READ_AHEAD", 1)
    start = f"{STORE}/start"
    routes = stalled_store(before=[start], home=blank_page())
    routes[start] = redirect(HOME)
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 1
    assert fetcher.count(HOME) == 1
    assert count(fetcher, "/look-") == generic.DRY_PAGES
    [s] = result.stores
    assert s.status == "partial"
    assert f"stopped after {generic.DRY_PAGES} pages without a new product" in s.stop_note


def test_no_second_late_seed_after_another_drought(small_drought, caplog):
    routes = stalled_store("/products/p1", home=links("/products/p2"))
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ld(routes)
    assert len(items) == 3
    assert caplog.text.count("reading the homepage") == 1
    assert count(fetcher, "/look-") == 2 * generic.DRY_PAGES
    assert result.stores[0].status == "partial"


def test_a_complete_sitemap_never_reads_the_held_links():
    paths = [f"/shop/x-{i}.html" for i in range(6)]
    hrefs = [*paths, "/about-us", "/shop/parent-x.html"]
    routes = {
        SITEMAP: urlset(*(f"{STORE}{p}" for p in paths)),
        **{
            f"{STORE}{p}": linked_product(slug_node(p, sku=f"X{i}"), *hrefs)
            for i, p in enumerate(paths)
        },
        f"{STORE}/about-us": blank_page(),
        f"{STORE}/shop/parent-x.html": product_page(slug_node("/shop/parent-x.html", sku="X0")),
    }
    items, result, fetcher = scrape_ld(routes)
    assert len(items) == 6
    assert requested(fetcher) == [SITEMAP, *(f"{STORE}{p}" for p in paths)]
    [s] = result.stores
    assert (s.status, s.complete, s.stop_note) == ("ok", True, None)
