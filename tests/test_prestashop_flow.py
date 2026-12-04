"""PrestaShop platform flows through spy.scrape with a FakeFetcher."""

import asyncio
import json
import logging

import pytest

from shopify_spy import _generic as generic
from shopify_spy._fetch import FetchConnectionError
from shopify_spy._prestashop import (
    CATEGORY_SHAPE,
    LISTING_HEADERS,
    PRODUCT_SHAPE,
    choose_sitemaps,
    image_urls,
    is_product_url,
    listing_url,
    read_homepage,
    sort_pages,
)
from tests.flow_support import STORE, product_page, redirect, requested, scrape

JPEG = b"\xff\xd8\xff\xe0fake-jpeg"
ROBOTS = f"{STORE}/robots.txt"
HOME = f"{STORE}/"
INDEX = f"{STORE}/1_index_sitemap.xml"
EN_SITEMAP = f"{STORE}/1_en_0_sitemap.xml"
FR_SITEMAP = f"{STORE}/1_fr_0_sitemap.xml"


def cdata_urlset(*locs):
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<url><loc><![CDATA[{loc}]]></loc></url>" for loc in locs)
        + "</urlset>"
    )
    return 200, body, {"Content-Type": "application/xml"}


def cdata_index(*locs):
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<sitemap><loc><![CDATA[{loc}]]></loc></sitemap>" for loc in locs)
        + "</sitemapindex>"
    )
    return 200, body, {"Content-Type": "application/xml"}


def category(id_, slug, lang="en"):
    return f"{STORE}/{lang}/{id_}-{slug}" if lang else f"{STORE}/{id_}-{slug}"


CLOTHES = category(3, "clothes")
ACCESSORIES = category(6, "accessories")
ART = category(9, "art")


def entry(i, cat="Clothes", **extra):
    page = f"{STORE}/en/clothes/{i}-product-{i}.html"
    return {
        "id_product": i,
        "name": f"Product {i}",
        "link_rewrite": f"product-{i}",
        "reference": f"SKU{i}",
        "url": page,
        "canonical_url": page,
        "price_amount": 19.12,
        "regular_price_amount": 23.9,
        "has_discount": True,
        "category_name": cat,
        "manufacturer_name": "Acme",
        "cover": {
            "bySize": {
                "small_default": {"url": f"https://img.test/{i}-small.jpg", "width": 98},
                "large_default": {"url": f"https://img.test/{i}-large.jpg", "width": 800},
                "home_default": {"url": f"https://img.test/{i}-home.jpg", "width": 250},
            },
            "large": {"url": f"https://img.test/{i}-large.jpg"},
        },
        "add_to_cart_url": f"{STORE}/en/cart?add=1&id_product={i}&token=tok",
        "main_variants": [
            {
                "id_product_attribute": 10 + i,
                "name": "Red",
                "type": "color",
                "url": f"{page}#/color-red",
                "add_to_cart_url": f"{STORE}/en/cart?add=1&id_product={i}&token=tok",
            }
        ],
        **extra,
    }


def listing(*entries, page=1, pages=1):
    return {
        "products": list(entries),
        "pagination": {"total_items": 99, "pages_count": pages, "current_page": page},
        "rendered_products": "<div>products</div>",
        "rendered_facets": "<div>facets</div>",
    }


def homepage(currency="EUR", language="en", links=(), script=True):
    data = {"currency": {"iso_code": currency, "sign": "€"}, "language": {"iso_code": language}}
    var = f"<script>var prestashop = {json.dumps(data)};</script>" if script else ""
    anchors = "".join(f'<a href="{link}">x</a>' for link in links)
    body = f"<html><head>{var}</head><body>{anchors}</body></html>"
    return 200, body, {"Content-Type": "text/html"}


def html():
    return 200, "<html><body>category</body></html>", {"Content-Type": "text/html"}


def store(pages, *, extra=(), home=None, robots=None):
    """A one-language store: robots.txt names the module's index, which lists
    ``EN_SITEMAP``; ``pages`` maps each category to its listing pages' specs."""
    routes = {
        ROBOTS: (200, robots or f"User-agent: *\nSitemap: {INDEX}\n"),
        INDEX: cdata_index(EN_SITEMAP),
        EN_SITEMAP: cdata_urlset(*pages, *extra),
        HOME: home or homepage(),
    }
    add_listings(routes, pages)
    return routes


def add_listings(routes, pages):
    for cat, specs in pages.items():
        for n, spec in enumerate(specs, 1):
            routes[listing_url(cat, n)] = spec


def overlapping():
    """Two categories over two pages each that share products 2 and 4."""
    return {
        CLOTHES: [listing(entry(1), entry(2), pages=2), listing(entry(3), page=2, pages=2)],
        ACCESSORIES: [
            listing(entry(2), entry(4), pages=2),
            listing(entry(4), entry(5), page=2, pages=2),
        ],
    }


def scrape_ps(routes, **options):
    return scrape(routes, platform="prestashop", **options)


def listing_requests(fetcher):
    return [r for r in fetcher.requests if "from-xhr" in r.url]


def prestashop_logs(caplog):
    return [
        r.message for r in caplog.records if r.name == "shopify_spy" and "PrestaShop" in r.message
    ]


# --- URL shapes ---


@pytest.mark.parametrize(
    ("url", "is_cat", "is_prod"),
    [
        (f"{STORE}/en/3-clothes", True, False),
        (f"{STORE}/3-clothes", True, False),
        (f"{STORE}/pt-br/3-roupas", True, False),
        (f"{STORE}/en/clothes/1-tee.html", False, True),
        (f"{STORE}/en/1-tee.html", False, True),
        (f"{STORE}/tv/12-sony.html", False, True),
        (f"{STORE}/12-sony.html", False, True),
        (f"{STORE}/en/content/1-delivery", False, False),
        (f"{STORE}/en/brand/2-acme", False, False),
        (f"{STORE}/en/supplier/2-acme", False, False),
        (f"{STORE}/index.php?id_category=3&controller=category", False, False),
        (f"{STORE}/en/", False, False),
        (f"{STORE}/cochecitos-180", False, False),
        # Nested category paths, as URL modules write them
        (f"{STORE}/shop/clothes/1-tee.html", False, True),
        (f"{STORE}/cochecitos/paseo/sillas-ligeras/1234-silla-x.html", False, True),
        (f"{STORE}/es/cochecitos/paseo/sillas-ligeras/1234-silla-x.html", False, True),
        # 1.6's CMS route
        (f"{STORE}/en/content/1-delivery.html", False, False),
        (f"{STORE}/content/1-delivery.html", False, False),
        (f"{STORE}/en/sunglasses/ray-ban/new-arrivals/", False, False),
        ("http://[::1", False, False),
    ],
)
def test_url_shapes(url, is_cat, is_prod):
    assert (url in sort_pages([url], None).categories) is is_cat
    assert is_product_url(url) is is_prod


def test_listing_url_adds_page_and_from_xhr():
    assert listing_url(CLOTHES, 2) == f"{CLOTHES}?page=2&from-xhr"
    assert listing_url(f"{CLOTHES}?q=1", 1) == f"{CLOTHES}?q=1&page=1&from-xhr"


def test_choose_sitemaps_keeps_one_module_language_and_the_rest():
    sources = [
        f"{STORE}/1_en_0_sitemap.xml",
        f"{STORE}/1_fr_0_sitemap.xml",
        f"{STORE}/1_fr_1_sitemap.xml",
        f"{STORE}/extra.xml",
    ]
    assert choose_sitemaps(sources, "fr") == sources[1:]
    assert choose_sitemaps(sources, None) == [sources[0], sources[3]]
    assert choose_sitemaps(sources, "de") == [sources[0], sources[3]]
    plain = [f"{STORE}/sitemap-en.xml", f"{STORE}/sitemap-fr.xml"]
    assert choose_sitemaps(plain, "fr") == plain


def test_sort_pages_without_language_segments_keeps_every_page():
    urls = [category(3, "tv", None), f"{STORE}/tv/12-sony.html", f"{STORE}/content/1-about"]
    pages = sort_pages(urls, "en")
    assert pages.language is None
    assert pages.categories == [urls[0]]
    assert pages.products == [urls[1]]
    assert pages.others == [urls[2]]


def test_read_homepage():
    _, body, _ = homepage("usd", "FR", links=["/fr/3-vetements", "https://other.test/x", "#top"])
    home = read_homepage(body, HOME)
    assert home.currency == "USD"
    assert home.language == "fr"
    assert home.links == [f"{STORE}/fr/3-vetements", HOME]


@pytest.mark.parametrize(
    "body",
    [
        "<script>var prestashop = {broken</script>",
        "<script>var prestashop = [1];</script>",
        '<script>var prestashop = {"currency": "EUR", "language": {"iso_code": 5}};</script>',
        '<script>var prestashop = {"currency": {"iso_code": "EURO"}};</script>',
        "<html></html>",
    ],
)
def test_read_homepage_without_usable_data(body):
    home = read_homepage(body, HOME)
    assert (home.currency, home.language) == (None, None)


def test_image_urls_widest_cover_first_then_other_images():
    item = entry(1, images=[{"large": {"url": "https://img.test/x.jpg"}}, entry(1)["cover"]])
    assert image_urls(item) == ["https://img.test/1-large.jpg", "https://img.test/x.jpg"]
    assert image_urls({"cover": {"large": {"url": "https://img.test/l.jpg"}}}) == [
        "https://img.test/l.jpg"
    ]
    assert image_urls({"cover": "x", "images": "y"}) == []
    zoom = {"url": "https://img.test/zoom.jpg", "width": 1200}
    cover = entry(1)["cover"] | {"bySize": entry(1)["cover"]["bySize"] | {"zoom": zoom}}
    assert image_urls({"cover": cover}) == ["https://img.test/zoom.jpg"]


# --- Sitemap and language ---


def two_language_store(index_children=(EN_SITEMAP, FR_SITEMAP), home=None):
    en_cat, fr_cat = category(3, "clothes"), category(3, "vetements", "fr")
    routes = {
        ROBOTS: (200, f"User-agent: *\nSitemap: {INDEX}\n"),
        INDEX: cdata_index(*index_children),
        HOME: home or homepage(language="en"),
    }
    en_locs = [en_cat, f"{STORE}/en/clothes/1-product-1.html", f"{STORE}/en/content/1-delivery"]
    fr_locs = [fr_cat, f"{STORE}/fr/vetements/1-produit-1.html", f"{STORE}/fr/brand/2-acme"]
    routes[index_children[0]] = cdata_urlset(*en_locs)
    routes[index_children[1]] = cdata_urlset(*fr_locs)
    add_listings(routes, {en_cat: [listing(entry(1))], fr_cat: [listing(entry(1, "Vêtements"))]})
    return routes, en_cat, fr_cat


def test_homepage_language_picks_the_module_sitemap_and_categories():
    routes, en_cat, fr_cat = two_language_store(home=homepage(language="fr"))
    items, result, fetcher = scrape_ps(routes)
    assert [i["category_name"] for i in items] == ["Vêtements"]
    assert fetcher.count(FR_SITEMAP) == 1
    assert fetcher.count(EN_SITEMAP) == 0
    assert [r.url for r in listing_requests(fetcher)] == [listing_url(fr_cat, 1)]
    assert result.stores[0].status == "ok"


def test_without_a_homepage_language_the_first_named_language_is_read():
    routes, en_cat, _ = two_language_store(home=homepage(script=False))
    _, result, fetcher = scrape_ps(routes)
    assert fetcher.count(FR_SITEMAP) == 0
    assert [r.url for r in listing_requests(fetcher)] == [listing_url(en_cat, 1)]
    assert result.stores[0].complete is True


def test_without_a_homepage_language_its_links_language_is_read():
    fr_cat = category(3, "vetements", "fr")
    home = homepage(script=False, links=[fr_cat])
    routes, _, _ = two_language_store(home=home)
    _, result, fetcher = scrape_ps(routes)
    assert fetcher.count(FR_SITEMAP) == 1
    assert fetcher.count(EN_SITEMAP) == 0
    assert [r.url for r in listing_requests(fetcher)] == [listing_url(fr_cat, 1)]
    assert result.stores[0].complete is True


def test_index_children_named_otherwise_are_all_read_and_filtered_by_language():
    children = (f"{STORE}/sitemap-a.xml", f"{STORE}/sitemap-b.xml")
    routes, _, fr_cat = two_language_store(children, home=homepage(language="fr"))
    _, _, fetcher = scrape_ps(routes)
    assert fetcher.count(children[0]) == 1
    assert fetcher.count(children[1]) == 1
    assert [r.url for r in listing_requests(fetcher)] == [listing_url(fr_cat, 1)]


def test_other_pages_and_product_pages_are_never_requested():
    routes, *_ = two_language_store()
    _, _, fetcher = scrape_ps(routes)
    assert not [u for u in requested(fetcher) if "content/" in u or "brand/" in u]
    assert not [u for u in requested(fetcher) if u.endswith(".html")]


def test_single_language_store_pages_every_category():
    tv, radio = category(3, "tv", None), category(4, "radio", None)
    pages = {tv: [listing(entry(1))], radio: [listing(entry(2))]}
    items, result, fetcher = scrape_ps(store(pages, extra=[f"{STORE}/tv/12-sony.html"]))
    assert [i["id_product"] for i in items] == [1, 2]
    assert [r.url for r in listing_requests(fetcher)] == [listing_url(tv, 1), listing_url(radio, 1)]
    assert result.stores[0].status == "ok"


def test_robots_txt_sitemap_is_used_before_the_module_name():
    other = f"{STORE}/custom-sitemap.xml"
    routes = store({CLOTHES: [listing(entry(1))]}, robots=f"User-agent: *\nSitemap: {other}\n")
    routes[other] = routes.pop(INDEX)
    items, _, fetcher = scrape_ps(routes)
    assert len(items) == 1
    assert fetcher.count(INDEX) == 0


def test_module_index_is_found_without_robots_txt():
    routes = store({CLOTHES: [listing(entry(1))]})
    del routes[ROBOTS]
    items, result, _ = scrape_ps(routes)
    assert len(items) == 1
    assert result.stores[0].complete is True


# --- Paging, headers, dedupe ---


def test_listing_requests_send_xhr_headers_and_no_other_parameter():
    _, _, fetcher = scrape_ps(store(overlapping()))
    requests = listing_requests(fetcher)
    assert [r.url for r in requests] == [
        listing_url(CLOTHES, 1),
        listing_url(CLOTHES, 2),
        listing_url(ACCESSORIES, 1),
        listing_url(ACCESSORIES, 2),
    ]
    for request in requests:
        assert request.method == "GET"
        assert request.headers == LISTING_HEADERS
    for name in ("resultsPerPage", "order=", "n="):
        assert not [r.url for r in fetcher.requests if name in r.url]


def test_overlapping_categories_give_each_product_once_in_first_seen_order():
    items, result, _ = scrape_ps(store(overlapping()))
    assert [i["id_product"] for i in items] == [1, 2, 3, 4, 5]
    [s] = result.stores
    assert s.status == "ok"
    assert s.items == 5
    assert s.complete is True


def test_paging_stops_at_an_empty_page_or_when_pages_count_is_unusable():
    pages = {
        CLOTHES: [listing(entry(1), pages=5), listing(page=2, pages=5)],
        ACCESSORIES: [
            {"products": [entry(2)], "pagination": {"pages_count": "many"}},
        ],
        ART: [{"products": [entry(3)], "pagination": {}}],
    }
    items, result, fetcher = scrape_ps(store(pages))
    assert [i["id_product"] for i in items] == [1, 2, 3]
    assert fetcher.count(listing_url(CLOTHES, 3)) == 0
    assert fetcher.count(listing_url(ACCESSORIES, 2)) == 0
    assert fetcher.count(listing_url(ART, 2)) == 0
    assert result.stores[0].status == "ok"


def test_a_pagination_loop_stops():
    pages = {CLOTHES: [listing(entry(1), pages=3), redirect(listing_url(CLOTHES, 1))]}
    items, result, fetcher = scrape_ps(store(pages))
    assert len(items) == 1
    assert fetcher.count(listing_url(CLOTHES, 3)) == 0
    assert result.stores[0].status == "ok"


def test_a_category_redirected_without_its_query_is_paged_at_the_target():
    # A link without the language segment redirects to the language URL and drops
    # ?page=N&from-xhr; the XHR headers still get listing JSON from the target
    bare = category(3, "clothes", lang=None)
    routes = store({}, extra=[bare])
    routes[listing_url(bare, 1)] = redirect(CLOTHES)
    routes[listing_url(bare, 2)] = redirect(CLOTHES)
    routes[CLOTHES] = listing(entry(1), pages=2)
    routes[listing_url(CLOTHES, 2)] = listing(entry(2), page=2, pages=2)
    items, result, fetcher = scrape_ps(routes)
    assert [i["id_product"] for i in items] == [1, 2]
    assert fetcher.count(listing_url(bare, 2)) == 0
    assert result.stores[0].status == "ok"
    assert result.stores[0].complete


def test_a_category_redirected_to_one_already_paged_stops():
    bare = category(3, "clothes", lang=None)
    pages = {CLOTHES: [listing(entry(1), pages=2), listing(entry(2), page=2, pages=2)]}
    routes = store(pages, extra=[bare])
    routes[listing_url(bare, 1)] = redirect(f"{CLOTHES}?page=1")
    routes[f"{CLOTHES}?page=1"] = listing(entry(1), pages=2)
    items, result, fetcher = scrape_ps(routes)
    assert [i["id_product"] for i in items] == [1, 2]
    assert fetcher.count(listing_url(CLOTHES, 2)) == 1
    assert fetcher.count(listing_url(bare, 2)) == 0
    assert result.stores[0].status == "ok"


def test_a_listing_that_ignores_the_page_stops_and_is_partial():
    page_one = listing(entry(1), pages=5)
    pages = {CLOTHES: [page_one, page_one]}
    items, result, fetcher = scrape_ps(store(pages))
    assert [i["id_product"] for i in items] == [1]
    assert fetcher.count(listing_url(CLOTHES, 3)) == 0
    assert result.stores[0].status == "partial"


def test_paging_without_current_page_follows_the_requested_page():
    pages = {
        CLOTHES: [
            {"products": [entry(1)], "pagination": {"pages_count": 2}},
            {"products": [entry(2)], "pagination": {"pages_count": 2}},
        ]
    }
    items, result, fetcher = scrape_ps(store(pages))
    assert [i["id_product"] for i in items] == [1, 2]
    assert fetcher.count(listing_url(CLOTHES, 3)) == 0
    assert result.stores[0].status == "ok"


def test_odd_entries_are_skipped_and_odd_pages_end_the_category():
    pages = {
        CLOTHES: [listing(None, "x", {"name": "no id"}, entry(1), {"id_product": True})],
        ACCESSORIES: [{"products": "x", "pagination": {}}],
    }
    items, result, _ = scrape_ps(store(pages))
    assert [i["id_product"] for i in items] == [1]
    assert result.stores[0].status == "partial"


def test_max_items_per_store_requests_no_listing_page_after_the_last_item():
    items, result, fetcher = scrape_ps(store(overlapping()), max_items_per_store=3)
    assert [i["id_product"] for i in items] == [1, 2, 3]
    assert [r.url for r in listing_requests(fetcher)] == [
        listing_url(CLOTHES, 1),
        listing_url(CLOTHES, 2),
    ]
    assert result.stores[0].items == 3


# --- Items ---


def test_item_is_the_entry_without_cart_urls_plus_store_fields():
    items, _, _ = scrape_ps(store({CLOTHES: [listing(entry(1))]}))
    [item] = items
    expected = {k: v for k, v in entry(1).items() if k != "add_to_cart_url"}
    expected["main_variants"] = [
        {k: v for k, v in entry(1)["main_variants"][0].items() if k != "add_to_cart_url"}
    ]
    assert item == {
        **expected,
        "store": "shop.test",
        "platform": "prestashop",
        "html_url": entry(1)["canonical_url"],
        "image_urls": [],
        "currency": "EUR",
        "source": "category_listing",
    }
    assert "add_to_cart_url" not in json.dumps(items)
    assert "token=" not in json.dumps(items)


def test_html_url_falls_back_to_url():
    no_canonical = {k: v for k, v in entry(1).items() if k != "canonical_url"}
    odd = entry(2, canonical_url=None, url=None, main_variants="x")
    items, _, _ = scrape_ps(store({CLOTHES: [listing(no_canonical, odd)]}))
    assert items[0]["html_url"] == entry(1)["url"]
    assert items[1]["html_url"] is None
    assert items[1]["main_variants"] == "x"


def test_images_download_the_widest_cover(tmp_path):
    cover_only = entry(2, cover={"large": {"url": "https://img.test/2-l.jpg"}})
    routes = store({CLOTHES: [listing(entry(1), cover_only)]})
    routes["https://img.test/1-large.jpg"] = (200, JPEG, {"Content-Type": "image/jpeg"})
    routes["https://img.test/2-l.jpg"] = (200, JPEG, {"Content-Type": "image/jpeg"})
    items, _, _ = scrape_ps(routes, images=True, images_dir=tmp_path)
    by_id = {i["id_product"]: i for i in items}
    assert by_id[1]["image_urls"][0] == "https://img.test/1-large.jpg"
    assert by_id[1]["scraped_images"][0]["url"] == "https://img.test/1-large.jpg"
    assert by_id[2]["image_urls"] == ["https://img.test/2-l.jpg"]
    assert by_id[2]["scraped_images"][0]["url"] == "https://img.test/2-l.jpg"


# --- Homepage ---


def test_homepage_is_requested_once():
    _, _, fetcher = scrape_ps(store(overlapping()))
    assert fetcher.count(HOME) == 1


def test_auto_reuses_the_detection_homepage():
    def routes():
        return store(overlapping(), home=homepage(currency="CHF"))

    items, result, fetcher = scrape(routes(), platform="auto")
    pinned_items, pinned, _ = scrape_ps(routes())
    [s], [p] = result.stores, pinned.stores
    assert (s.status, s.platform, s.detection) == ("ok", "prestashop", "detected")
    assert fetcher.count(HOME) == 1
    assert items == pinned_items
    assert {item["currency"] for item in items} == {"CHF"}
    # The reused homepage counts once, as the pinned run's own request does
    assert s.responses_by_status == p.responses_by_status


@pytest.mark.parametrize(
    "home", [(500, ""), homepage(script=False), FetchConnectionError("refused")]
)
def test_homepage_without_currency_leaves_it_null(home):
    items, result, _ = scrape_ps(store({CLOTHES: [listing(entry(1))]}, home=home))
    assert items[0]["currency"] is None
    [s] = result.stores
    assert s.status == "ok"
    assert s.complete is True


def test_without_a_sitemap_the_homepage_categories_are_paged():
    home = homepage(links=[CLOTHES, "/en/6-accessories", "/en/content/1-about", "/en/1-x.html"])
    routes = {HOME: home}
    add_listings(routes, overlapping())
    items, result, fetcher = scrape_ps(routes)
    assert [i["id_product"] for i in items] == [1, 2, 3, 4, 5]
    assert f"{STORE}/en/content/1-about" not in requested(fetcher)
    [s] = result.stores
    assert s.status == "partial"  # a homepage's links needn't reach every category
    assert s.complete is False


def test_without_a_sitemap_or_homepage_category_it_is_an_error():
    _, result, fetcher = scrape_ps({HOME: homepage()})
    [s] = result.stores
    assert s.status == "error"
    assert f"no sitemap found at {INDEX}, {STORE}/sitemap.xml" in s.errors[0]
    assert "; its homepage links no category or product page" in s.errors[0]
    for path in ("/products.json", "/wp-json/", "/graphql"):
        assert not [u for u in requested(fetcher) if path in u]


@pytest.mark.parametrize(
    ("routes", "status"),
    [
        ({HOME: (403, "")}, "forbidden"),
        ({ROBOTS: (200, "User-agent: *\nDisallow: /\n")}, "robots_blocked"),
    ],
)
def test_a_store_that_refuses_the_homepage_and_sitemaps_reports_the_refusal(routes, status):
    _, result, _ = scrape_ps(routes)
    [s] = result.stores
    assert s.status == status
    assert s.errors == []


def test_without_a_sitemap_an_unread_homepage_is_named():
    html_sitemap = (200, "<html>not a sitemap</html>", {"Content-Type": "text/html"})
    _, result, _ = scrape_ps({HOME: (500, ""), INDEX: html_sitemap})
    [s] = result.stores
    assert s.status == "error"
    assert "xmlsitemap.php; its homepage wasn't read" in s.errors[0]


# --- Completeness ---


@pytest.mark.parametrize(
    ("spec", "status"),
    [
        (html(), "partial"),
        ((500, ""), "partial"),
        ((403, ""), "partial"),
        (FetchConnectionError("refused"), "partial"),
        ((404, ""), "ok"),
        ((410, ""), "ok"),
        (listing(), "ok"),
    ],
)
def test_a_category_that_isnt_read_after_an_item(caplog, spec, status):
    caplog.set_level(logging.INFO, logger="shopify_spy")
    items, result, _ = scrape_ps(store({CLOTHES: [listing(entry(1))], ACCESSORIES: [spec]}))
    assert len(items) == 1
    [s] = result.stores
    assert s.status == status
    assert s.complete is (status == "ok")
    if status == "partial":
        assert any(ACCESSORIES in message for message in prestashop_logs(caplog))


def test_a_later_page_without_listing_json_is_partial():
    pages = {CLOTHES: [listing(entry(1), pages=2), html()]}
    items, result, _ = scrape_ps(store(pages))
    assert len(items) == 1
    assert result.stores[0].status == "partial"


def test_robots_txt_disallowing_a_category_skips_it():
    robots = f"User-agent: *\nDisallow: /en/6-\nSitemap: {INDEX}\n"
    pages = {CLOTHES: [listing(entry(1))], ACCESSORIES: [listing(entry(2))]}
    items, result, fetcher = scrape_ps(store(pages, robots=robots))
    assert [i["id_product"] for i in items] == [1]
    assert fetcher.count(listing_url(ACCESSORIES, 1)) == 0
    assert result.stores[0].status == "ok"


def test_no_listing_or_listed_page_gives_a_product_is_an_error_led_by_the_listings():
    pages = {CLOTHES: [listing()], ACCESSORIES: [(403, "")], ART: [html()]}
    _, result, _ = scrape_ps(store(pages), retries=0)
    [s] = result.stores
    assert s.status == "error"
    assert message(s).startswith(
        "PrestaShopError: no category listing gave a product: 1 answered JSON with no "
        "product, 1 answered 403, 1 answered without listing JSON; no schema.org Product"
    )


def test_empty_sitemap_is_empty():
    _, result, fetcher = scrape_ps(store({}))
    [s] = result.stores
    assert s.status == "empty"
    assert listing_requests(fetcher) == []


def test_unreadable_language_sitemap_is_an_error():
    routes = store({})
    routes[EN_SITEMAP] = (200, "not xml")
    _, result, _ = scrape_ps(routes)
    [s] = result.stores
    assert s.status == "error"
    assert f"unreadable sitemaps: {EN_SITEMAP}" in s.errors[0]


def test_bail_while_paging_reports_the_category_outcomes():
    async def hang(request):
        await asyncio.sleep(5)

    pages = {CLOTHES: [html()], ACCESSORIES: [hang]}
    _, result, _ = scrape_ps(store(pages), bail=0.3)
    [s] = result.stores
    assert s.finish_reason == "bail"
    assert "no category listing gave a product: 1 answered without listing JSON" in s.errors[0]


def test_bail_while_paging_the_sitemap_keeps_the_homepage_outcomes():
    async def hang(request):
        await asyncio.sleep(5)

    pages = {CLOTHES: [html()], ACCESSORIES: [hang]}
    _, result, _ = scrape_ps(store(pages, home=homepage(links=[CLOTHES])), bail=0.3)
    [s] = result.stores
    assert s.finish_reason == "bail"
    assert (
        "no category listing gave a product: 1 answered without listing JSON; "
        "1 more to page from the sitemap"
    ) in s.errors[0]


def test_bail_while_reading_sitemaps_says_so():
    async def hang(request):
        await asyncio.sleep(5)

    routes = store({CLOTHES: [listing(entry(1))]})
    routes[EN_SITEMAP] = hang
    _, result, _ = scrape_ps(routes, bail=0.3)
    [s] = result.stores
    assert s.finish_reason == "bail"
    assert "still reading the sitemaps" in s.errors[0]


# --- Fallback to product pages ---

PRODUCT_1 = f"{STORE}/en/clothes/1-product-1.html"
PRODUCT_2 = f"{STORE}/en/2-product-2.html"
TEE = f"{STORE}/en/4-tee"
HAT = f"{STORE}/en/5-hat"


def node(name):
    return {
        "@type": "Product",
        "name": name,
        "offers": {"@type": "Offer", "price": "9.90", "priceCurrency": "EUR"},
    }


def with_product_pages(routes, *urls, spec=None):
    for url in urls:
        routes[url] = spec or product_page(node(url.rsplit("/", 1)[-1]))
    return routes


def message(s):
    """The store's error message, without the traceback."""
    return s.errors[0].strip().splitlines()[-1].removeprefix("shopify_spy._prestashop.")


def assert_from_product_pages(items, s, count, status="ok"):
    assert len(items) == count
    assert {(i["platform"], i["source"]) for i in items} == {("prestashop", "product_page")}
    assert s.status == status
    assert s.products_from == "product pages"
    assert s.hint == "products came from product pages, not the category listings"


def test_product_urls_without_a_category_read_the_product_pages():
    routes = with_product_pages(store({}, extra=[PRODUCT_1, PRODUCT_2]), PRODUCT_1, PRODUCT_2)
    items, result, fetcher = scrape_ps(routes)
    [s] = result.stores
    assert_from_product_pages(items, s, 2)
    assert s.complete is True
    assert listing_requests(fetcher) == []


def test_a_gone_product_page_in_the_fallback_is_noted_in_place_of_the_source_hint():
    routes = with_product_pages(store({}, extra=[PRODUCT_1, PRODUCT_2]), PRODUCT_1)
    routes[PRODUCT_2] = (404, "")
    items, result, _ = scrape_ps(routes)
    [s] = result.stores
    assert len(items) == 1
    assert (s.status, s.complete, s.products_from) == ("ok", True, "product pages")
    assert s.stop_note == "1 of 2 listed product pages gave no item: 1 answered 404"
    assert s.hint == s.stop_note


def test_an_empty_sitemap_falls_back_to_the_homepage_links_as_partial():
    routes = with_product_pages(store({}, home=homepage(links=[PRODUCT_1])), PRODUCT_1)
    items, result, _ = scrape_ps(routes)
    [s] = result.stores
    assert_from_product_pages(items, s, 1, status="partial")
    assert s.complete is False


def test_unreadable_sitemaps_are_named_when_the_homepage_links_give_nothing():
    routes = store({}, home=homepage(links=[PRODUCT_1]))
    routes[EN_SITEMAP] = (200, "not xml")
    with_product_pages(routes, PRODUCT_1, spec=html())
    _, result, _ = scrape_ps(routes)
    [s] = result.stores
    assert s.status == "error"
    assert f"; unreadable sitemaps: {EN_SITEMAP}" in message(s)


def test_product_urls_without_a_category_or_product_data_is_an_error():
    routes = with_product_pages(store({}, extra=[PRODUCT_1]), PRODUCT_1, spec=html())
    _, result, _ = scrape_ps(routes)
    [s] = result.stores
    assert s.status == "error"
    assert message(s).startswith(
        f"PrestaShopError: no category page ({CATEGORY_SHAPE}) among 1 pages listed; "
        "no schema.org Product"
    )
    assert s.products_from is None


def test_three_categories_without_listing_json_fall_back_before_the_fourth(caplog):
    caplog.set_level(logging.INFO, logger="shopify_spy")
    four = {category(i, f"c{i}"): [html()] for i in range(3, 7)}
    routes = with_product_pages(store(four, extra=[PRODUCT_1]), PRODUCT_1)
    items, result, fetcher = scrape_ps(routes)
    [s] = result.stores
    assert_from_product_pages(items, s, 1)
    assert fetcher.count(listing_url(category(6, "c6"), 1)) == 0
    assert any("reading product pages instead" in m for m in prestashop_logs(caplog))


def test_an_empty_home_listing_then_three_html_categories_fall_back_after_the_third():
    pages = {category(2, "home"): [listing()]}
    pages |= {category(i, f"c{i}"): [html()] for i in range(3, 7)}
    routes = with_product_pages(store(pages, extra=[PRODUCT_1]), PRODUCT_1)
    items, result, fetcher = scrape_ps(routes)
    assert_from_product_pages(items, result.stores[0], 1)
    assert fetcher.count(listing_url(category(5, "c5"), 1)) == 1
    assert fetcher.count(listing_url(category(6, "c6"), 1)) == 0


def test_two_html_categories_fall_back_after_both():
    pages = {CLOTHES: [html()], ACCESSORIES: [html()]}
    routes = with_product_pages(store(pages, extra=[PRODUCT_1]), PRODUCT_1)
    items, result, fetcher = scrape_ps(routes)
    assert_from_product_pages(items, result.stores[0], 1)
    assert len(listing_requests(fetcher)) == 2


def test_gone_and_failed_categories_dont_count_toward_falling_back():
    specs = [html(), html(), (404, ""), html(), (500, ""), html()]
    pages = {category(i, f"c{i}"): [spec] for i, spec in enumerate(specs, 3)}
    routes = with_product_pages(store(pages, extra=[PRODUCT_1]), PRODUCT_1)
    items, result, fetcher = scrape_ps(routes, retries=0)
    assert_from_product_pages(items, result.stores[0], 1)
    assert [r.url for r in listing_requests(fetcher)] == [
        listing_url(category(i, f"c{i}"), 1) for i in range(3, 7)
    ]


def test_fewer_than_three_html_categories_fall_back_after_the_last():
    specs = [html(), (404, ""), (403, "")]
    pages = {category(i, f"c{i}"): [spec] for i, spec in enumerate(specs, 3)}
    routes = with_product_pages(store(pages, extra=[PRODUCT_1]), PRODUCT_1)
    items, result, fetcher = scrape_ps(routes, retries=0)
    assert_from_product_pages(items, result.stores[0], 1)
    assert len(listing_requests(fetcher)) == 3


@pytest.mark.parametrize("status", [403, 404, 429, 500])
def test_every_listing_refused_reads_the_product_pages(status):
    pages = {CLOTHES: [(status, "")], ACCESSORIES: [(status, "")]}
    routes = with_product_pages(store(pages, extra=[PRODUCT_1]), PRODUCT_1)
    items, result, fetcher = scrape_ps(routes, retries=0)
    assert_from_product_pages(items, result.stores[0], 1)
    assert len(listing_requests(fetcher)) == 2


@pytest.mark.parametrize("status", [403, 404, 429, 500])
def test_every_listing_and_product_page_refused_is_an_error_led_by_the_listings(status):
    pages = {CLOTHES: [(status, "")], ACCESSORIES: [(status, "")]}
    routes = with_product_pages(store(pages, extra=[PRODUCT_1]), PRODUCT_1, spec=(status, ""))
    _, result, _ = scrape_ps(routes, retries=0)
    [s] = result.stores
    assert s.status == "error"
    assert message(s).startswith(
        f"PrestaShopError: no category listing gave a product: 2 answered {status}; "
        "no schema.org Product"
    )
    assert s.products_from is None
    assert s.hint is None


def test_an_empty_home_listing_among_refused_ones_is_named_not_empty():
    pages = {category(2, "home"): [listing()], CLOTHES: [(403, "")], ACCESSORIES: [(403, "")]}
    routes = with_product_pages(store(pages, extra=[PRODUCT_1]), PRODUCT_1, spec=(403, ""))
    _, result, _ = scrape_ps(routes, retries=0)
    [s] = result.stores
    assert s.status == "error"
    assert message(s).startswith(
        "PrestaShopError: no category listing gave a product: 1 answered JSON with no "
        "product, 2 answered 403; "
    )


def test_robots_txt_disallowing_listings_reads_the_product_pages():
    robots = f"User-agent: *\nDisallow: /*from-xhr\nSitemap: {INDEX}\n"
    pages = {CLOTHES: [listing(entry(1))], ACCESSORIES: [listing(entry(2))]}
    routes = with_product_pages(store(pages, extra=[PRODUCT_1], robots=robots), PRODUCT_1)
    items, result, fetcher = scrape_ps(routes)
    assert_from_product_pages(items, result.stores[0], 1)
    assert listing_requests(fetcher) == []


def test_a_category_without_json_after_an_item_reads_no_product_page():
    pages = {CLOTHES: [listing(entry(1))], ACCESSORIES: [html()]}
    routes = with_product_pages(store(pages, extra=[PRODUCT_1]), PRODUCT_1)
    items, result, fetcher = scrape_ps(routes)
    assert len(items) == 1
    [s] = result.stores
    assert s.status == "partial"
    assert s.products_from is None
    assert fetcher.count(PRODUCT_1) == 0


def test_fallback_product_pages_without_product_data_is_an_error():
    pages = {CLOTHES: [html()]}
    routes = with_product_pages(store(pages, extra=[PRODUCT_1]), PRODUCT_1, spec=html())
    _, result, _ = scrape_ps(routes)
    [s] = result.stores
    assert s.status == "error"
    assert message(s).startswith(
        "PrestaShopError: no category listing gave a product: 1 answered without "
        "listing JSON; no schema.org Product JSON-LD or microdata on 1 of 1 product pages"
    )
    assert s.products_from is None


def test_fallback_without_default_product_urls_reads_the_other_pages():
    about = f"{STORE}/en/content/1-about"
    tee = f"{STORE}/en/tee-shirt"
    routes = store({CLOTHES: [html()]}, extra=[about, tee])
    routes[about] = html()
    with_product_pages(routes, tee)
    items, result, fetcher = scrape_ps(routes)
    [s] = result.stores
    assert_from_product_pages(items, s, 1)
    assert fetcher.count(about) == 1
    assert s.complete is True  # a page without a Product isn't a missed product


def test_fallback_without_product_pages_reads_the_category_pages_and_their_links():
    routes = store({CLOTHES: [html()], ACCESSORIES: [html()]})
    routes[CLOTHES] = (
        200,
        f'<html><a href="{PRODUCT_1}">x</a></html>',
        {"Content-Type": "text/html"},
    )
    with_product_pages(routes, PRODUCT_1)
    items, result, fetcher = scrape_ps(routes)
    [s] = result.stores
    assert_from_product_pages(items, s, 1)
    assert [i["html_url"] for i in items] == [PRODUCT_1]
    assert fetcher.count(CLOTHES) == 1


def test_bail_during_the_fallback_reports_the_listing_reason():
    async def hang(request):
        await asyncio.sleep(5)

    routes = store({CLOTHES: [html()]}, extra=[PRODUCT_1, PRODUCT_2])
    routes[PRODUCT_1] = html()
    routes[PRODUCT_2] = hang
    _, result, _ = scrape_ps(routes, bail=0.3)
    [s] = result.stores
    assert s.finish_reason == "bail"
    assert s.errors[0].startswith(
        "no category listing gave a product: 1 answered without listing JSON; no schema.org Product"
    )


def test_fallback_stops_at_max_items_per_store():
    routes = with_product_pages(
        store({CLOTHES: [html()]}, extra=[PRODUCT_1, PRODUCT_2]), PRODUCT_1, PRODUCT_2
    )
    items, result, _ = scrape_ps(routes, max_items_per_store=1)
    assert len(items) == 1
    assert result.stores[0].products_from == "product pages"


# --- Homepage path fallback ---


def test_without_a_sitemap_html_homepage_categories_read_its_product_links():
    home = homepage(links=[CLOTHES, ACCESSORIES, PRODUCT_1, "/en/content/1-about"])
    routes = {HOME: home}
    add_listings(routes, {CLOTHES: [html()], ACCESSORIES: [html()]})
    with_product_pages(routes, PRODUCT_1)
    items, result, _ = scrape_ps(routes)
    assert_from_product_pages(items, result.stores[0], 1, status="partial")


def test_without_a_sitemap_or_homepage_product_link_the_fallback_is_an_error():
    routes = {HOME: homepage(links=[CLOTHES])}
    add_listings(routes, {CLOTHES: [html()]})
    _, result, fetcher = scrape_ps(routes)
    [s] = result.stores
    assert s.status == "error"
    assert message(s).startswith(
        "PrestaShopError: no category listing gave a product: 1 answered without listing "
        "JSON; no schema.org Product"
    )
    for path in ("/products.json", "/wp-json/", "/graphql"):
        assert not [u for u in requested(fetcher) if path in u]


def test_without_a_sitemap_homepage_product_links_alone_are_read():
    routes = with_product_pages({HOME: homepage(links=[PRODUCT_1])}, PRODUCT_1)
    items, result, fetcher = scrape_ps(routes)
    assert_from_product_pages(items, result.stores[0], 1, status="partial")
    assert listing_requests(fetcher) == []


# --- Custom routes ---


def test_slug_id_routes_read_the_listed_pages():
    pages = [f"{STORE}/cochecitos-180", f"{STORE}/carrito-x-1234.html"]
    routes = store({}, extra=pages)
    routes[pages[0]] = html()
    with_product_pages(routes, pages[1])
    items, result, fetcher = scrape_ps(routes)
    [s] = result.stores
    assert_from_product_pages(items, s, 1)
    assert listing_requests(fetcher) == []


def test_nested_id_less_routes_read_the_listed_pages():
    page = f"{STORE}/en/eyeglasses/all-eyeglass-frames/burberry-be2430.html"
    routes = with_product_pages(store({}, extra=[page]), page)
    items, result, fetcher = scrape_ps(routes)
    assert_from_product_pages(items, result.stores[0], 1)
    assert listing_requests(fetcher) == []


def custom_route_store():
    """An index naming a product sitemap and a category sitemap, with custom routes."""
    index = f"{STORE}/sitemap.xml"
    products_map = f"{STORE}/sitemap_products_1.xml"
    categories_map = f"{STORE}/sitemap_categories_1.xml"
    shirts, coats = f"{STORE}/shirts-12", f"{STORE}/coats-13"
    tee, parka = f"{STORE}/tee-shirt-1234.html", f"{STORE}/parka-99.html"
    routes = {
        ROBOTS: (200, f"User-agent: *\nSitemap: {index}\n"),
        index: cdata_index(products_map, categories_map),
        products_map: cdata_urlset(tee, parka),
        categories_map: cdata_urlset(shirts, coats),
        HOME: homepage(),
        shirts: html(),
        coats: html(),
    }
    return with_product_pages(routes, tee, parka), [tee, parka], [shirts, coats]


def test_custom_routes_probe_the_category_sitemap_then_read_the_product_sitemap_like_generic():
    routes, products_, categories = custom_route_store()
    items, result, fetcher = scrape_ps(routes)
    # The category sitemap's pages answer HTML: not categories, and not partial
    assert_from_product_pages(items, result.stores[0], 2)
    assert [r.url for r in listing_requests(fetcher)] == [listing_url(u, 1) for u in categories]
    for url in categories:
        assert fetcher.count(url) == 0
    _, _, generic_fetcher = scrape(custom_route_store()[0], platform="generic")

    def pages(f):
        return [
            u for u in requested(f) if not u.endswith(".xml") and u != HOME and "from-xhr" not in u
        ]

    assert pages(fetcher) == pages(generic_fetcher) == products_


def test_other_pages_without_product_data_name_both_shapes():
    about = f"{STORE}/en/content/1-about"
    routes = store({}, extra=[about])
    routes[about] = html()
    _, result, _ = scrape_ps(routes)
    [s] = result.stores
    assert s.status == "error"
    assert message(s).startswith(
        f"PrestaShopError: no category or product page ({CATEGORY_SHAPE} or "
        f"{PRODUCT_SHAPE}) among 1 pages listed; no schema.org Product"
    )
    assert "checked (" in message(s)
    assert "; without a Product by URL shape: 1 /content/{slug}; no more pages listed" in message(s)


def test_sitemap_without_either_shape_pages_the_homepage_categories(caplog):
    caplog.set_level(logging.INFO, logger="shopify_spy")
    # A broken module sitemap: the language's home and two index.php controller pages
    junk = [f"{STORE}/en/", f"{STORE}/en/index.php?controller=product", f"{STORE}/en/index.php"]
    home = homepage(links=[CLOTHES, ACCESSORIES, "/fr/3-vetements", "/en/content/1-about"])
    routes = store(overlapping(), home=home)
    routes[EN_SITEMAP] = cdata_urlset(*junk)
    items, result, fetcher = scrape_ps(routes)
    assert [i["id_product"] for i in items] == [1, 2, 3, 4, 5]
    assert {i["source"] for i in items} == {"category_listing"}
    assert not [u for u in requested(fetcher) if "/fr/" in u or "about" in u or "index.php" in u]
    [s] = result.stores
    # The sitemap lists no category, so the homepage's needn't be all of them
    assert (s.status, s.complete, s.products_from) == ("partial", False, None)
    assert any("from the homepage" in m for m in prestashop_logs(caplog))


def test_homepage_categories_without_listing_json_fall_back_to_the_sitemap_pages():
    page = f"{STORE}/carrito-x-1234.html"
    routes = store({CLOTHES: [html()]}, home=homepage(links=[CLOTHES, PRODUCT_1]))
    routes[EN_SITEMAP] = cdata_urlset(page)
    with_product_pages(routes, page, PRODUCT_1)
    items, result, fetcher = scrape_ps(routes)
    assert_from_product_pages(items, result.stores[0], 1)
    assert [i["html_url"] for i in items] == [page]
    assert fetcher.count(listing_url(CLOTHES, 1)) == 1
    assert fetcher.count(PRODUCT_1) == 0


# --- Discovery order: homepage categories, then the sitemap's ---


def test_homepage_categories_are_paged_before_the_sitemap_is_read(caplog):
    caplog.set_level(logging.INFO, logger="shopify_spy")
    routes = store(overlapping(), home=homepage(links=[ACCESSORIES]))
    items, result, fetcher = scrape_ps(routes)
    urls = requested(fetcher)
    assert urls.index(listing_url(ACCESSORIES, 2)) < urls.index(INDEX)
    assert [r.url for r in listing_requests(fetcher)] == [
        listing_url(ACCESSORIES, 1),
        listing_url(ACCESSORIES, 2),
        listing_url(CLOTHES, 1),
        listing_url(CLOTHES, 2),
    ]
    assert [i["id_product"] for i in items] == [2, 4, 5, 1, 3]
    [s] = result.stores
    # The sitemap's categories were all read too
    assert (s.status, s.complete) == ("ok", True)
    logs = prestashop_logs(caplog)
    assert any("paging 1 category listings (en) from the homepage" in m for m in logs)
    assert any("paging 1 category listings (en) from the sitemap" in m for m in logs)


def test_three_refused_homepage_categories_dont_stop_the_sitemap_categories():
    odd = [category(i, f"x{i}") for i in range(10, 14)]
    pages = {CLOTHES: [listing(entry(1))]} | {url: [html()] for url in odd}
    routes = store(pages, home=homepage(links=odd))
    routes[EN_SITEMAP] = cdata_urlset(CLOTHES)
    items, _, fetcher = scrape_ps(routes)
    assert [i["id_product"] for i in items] == [1]
    assert fetcher.count(listing_url(odd[3], 1)) == 0


def off_site_sitemap_store(pages, links):
    """A store whose only sitemap index lists another shop's files."""
    routes = {
        ROBOTS: (200, "User-agent: *\n"),
        INDEX: cdata_index("https://other.test/1_fr_0_sitemap.xml"),
        HOME: homepage(links=links),
    }
    add_listings(routes, pages)
    return routes


def test_a_sitemap_of_another_domain_pages_the_homepage_categories():
    items, result, _ = scrape_ps(off_site_sitemap_store(overlapping(), [CLOTHES, ACCESSORIES]))
    assert [i["id_product"] for i in items] == [1, 2, 3, 4, 5]
    [s] = result.stores
    assert (s.status, s.complete, s.products_from) == ("partial", False, None)


def test_a_sitemap_of_another_domain_without_listing_json_reads_the_homepage_links():
    def routes():
        routes = off_site_sitemap_store({CLOTHES: [html()]}, [CLOTHES, PRODUCT_1])
        page = f'<html><a href="{PRODUCT_2}">x</a></html>'
        routes[CLOTHES] = (200, page, {"Content-Type": "text/html"})
        return with_product_pages(routes, PRODUCT_1, PRODUCT_2)

    items, result, _ = scrape_ps(routes())
    generic_items, _, _ = scrape(routes(), platform="generic")
    assert_from_product_pages(items, result.stores[0], 2, status="partial")
    # The links are followed as generic follows them: no fewer products
    assert {i["html_url"] for i in items} == {i["html_url"] for i in generic_items}


# --- Probing custom-route categories ---

IMAGE_NS = 'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1"'


def gsitemap(*entries):
    """A sitemap module file of ``(loc, priority, image)`` entries."""
    urls = "".join(
        f"<url><loc><![CDATA[{loc}]]></loc><priority>{priority}</priority>"
        + (f"<image:image><image:loc>{loc}.jpg</image:loc></image:image>" if image else "")
        + "</url>"
        for loc, priority, image in entries
    )
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" {IMAGE_NS}>{urls}</urlset>'
    )
    return 200, body, {"Content-Type": "application/xml"}


CHOCOLATES = f"{STORE}/en/chocolates"
COFFEE = f"{STORE}/en/specialty-coffee-beans"


def test_id_less_categories_at_the_category_priority_are_found_by_their_listing(caplog):
    caplog.set_level(logging.INFO, logger="shopify_spy")
    # Id-less routes: two products whose slugs start with a number look like
    # default-shape categories, and the CMS page is at 0.7
    box, calendar = f"{STORE}/en/4-coffee-box", f"{STORE}/en/2025-calendar"
    bar, delivery = f"{STORE}/en/dark-bar", f"{STORE}/en/delivery"
    entries = [
        (box, "0.9", True),
        (CHOCOLATES, "0.8", False),
        (calendar, "0.7", False),
        (bar, "0.9", True),
        (COFFEE, "0.80", False),
        (delivery, "0.7", False),
    ]
    pages = {
        box: [html()],
        calendar: [(404, "")],
        CHOCOLATES: [listing(entry(1), entry(2), pages=2), listing(entry(3), page=2, pages=2)],
        COFFEE: [listing(entry(2), entry(4))],
    }
    routes = store(pages)
    routes[EN_SITEMAP] = gsitemap(*entries)
    items, result, fetcher = scrape_ps(routes)
    assert [i["id_product"] for i in items] == [1, 2, 3, 4]
    assert {i["source"] for i in items} == {"category_listing"}
    assert [r.url for r in listing_requests(fetcher)] == [
        listing_url(box, 1),
        listing_url(calendar, 1),
        listing_url(CHOCOLATES, 1),
        listing_url(CHOCOLATES, 2),
        listing_url(COFFEE, 1),
    ]
    assert not [u for u in requested(fetcher) if u in (bar, delivery, box, calendar)]
    [s] = result.stores
    # Probing can't show every category was found
    assert (s.status, s.complete, s.products_from) == ("partial", False, None)
    assert any("answered listing JSON; paging the 1 other" in m for m in prestashop_logs(caplog))


# Slug-id categories and products nested under their category path, as a URL
# module writes them, plus a product of the default one-segment shape
STROLLERS, CHAIRS = f"{STORE}/cochecitos-180", f"{STORE}/sillas-181"
NESTED = f"{STORE}/cochecitos/paseo/ligeras/1234-silla-x.html"
FLAT = f"{STORE}/1240-carrito-y.html"


def slug_id_store(stroller_pages, chair_pages, extra=()):
    entries = [
        (STROLLERS, "0.8", False),
        (CHAIRS, "0.8", False),
        *[(url, "0.8", False) for url in extra],
        (NESTED, "0.9", True),
        (FLAT, "0.9", True),
    ]
    routes = store({STROLLERS: stroller_pages, CHAIRS: chair_pages})
    routes[EN_SITEMAP] = gsitemap(*entries)
    return routes


def test_slug_id_categories_are_found_by_their_listing():
    routes = slug_id_store([listing(entry(1))], [listing(entry(2))])
    items, result, fetcher = scrape_ps(routes)
    assert [i["id_product"] for i in items] == [1, 2]
    assert [r.url for r in listing_requests(fetcher)] == [
        listing_url(STROLLERS, 1),
        listing_url(CHAIRS, 1),
    ]
    assert fetcher.count(NESTED) == fetcher.count(FLAT) == 0
    assert result.stores[0].status == "partial"


def test_probing_is_bounded_and_nested_product_pages_are_the_fallback():
    extra = [f"{STORE}/coches-{i}" for i in range(190, 195)]
    routes = slug_id_store([html()], [(404, "")], extra=extra)
    with_product_pages(routes, NESTED, FLAT)
    items, result, fetcher = scrape_ps(routes)
    assert len(listing_requests(fetcher)) == 5
    # Pages that turn out not to be categories make the store neither partial nor
    # read from fewer product pages
    assert_from_product_pages(items, result.stores[0], 2)
    assert sorted(i["html_url"] for i in items) == sorted([NESTED, FLAT])
    assert result.stores[0].complete is True


def test_probes_that_answer_no_listing_are_named_in_the_error():
    routes = slug_id_store([html()], [html()])
    with_product_pages(routes, NESTED, FLAT, spec=html())
    _, result, _ = scrape_ps(routes)
    [s] = result.stores
    assert s.status == "error"
    assert message(s).startswith(
        f"PrestaShopError: no category page ({CATEGORY_SHAPE}) among 4 pages listed; "
        "2 other pages requested as listings answered none; no schema.org Product"
    )


def test_category_sitemap_pages_are_found_by_their_listing():
    index = f"{STORE}/sitemap.xml"
    cats, prods = f"{index}?type=category", f"{index}?type=product"
    reflex, lenses = f"{STORE}/reflex", f"{STORE}/lenses"
    routes = {
        ROBOTS: (200, f"User-agent: *\nSitemap: {index}\n"),
        index: cdata_index(prods, cats),
        prods: cdata_urlset(f"{STORE}/camera-x"),
        cats: cdata_urlset(reflex, lenses),
        HOME: homepage(),
    }
    add_listings(routes, {reflex: [listing(entry(1))], lenses: [listing(entry(2))]})
    items, result, fetcher = scrape_ps(routes)
    assert [i["id_product"] for i in items] == [1, 2]
    assert fetcher.count(f"{STORE}/camera-x") == 0
    assert result.stores[0].status == "partial"


def menu_homepage(menu, others):
    data = {"currency": {"iso_code": "EUR"}, "language": {"iso_code": "en"}}
    nav = "".join(f'<li><a href="{url}">x</a>' for url in menu)
    rest = "".join(f'<a href="{url}">x</a>' for url in others)
    body = (
        f"<html><head><script>var prestashop = {json.dumps(data)};</script></head><body>"
        f'<div id="_desktop_top_menu"><ul class="top-menu">{nav}</ul></div>'
        f"<footer>{rest}</footer></body></html>"
    )
    return 200, body, {"Content-Type": "text/html"}


def test_homepage_menu_links_are_found_by_their_listing_without_a_sitemap():
    about = f"{STORE}/en/about-us"
    home = menu_homepage([CHOCOLATES, f"{STORE}/en/", COFFEE], [about, f"{STORE}/en/login"])
    routes = {HOME: home}
    add_listings(routes, {CHOCOLATES: [listing(entry(1))], COFFEE: [listing(entry(2))]})
    items, result, fetcher = scrape_ps(routes)
    assert [i["id_product"] for i in items] == [1, 2]
    assert [r.url for r in listing_requests(fetcher)] == [
        listing_url(CHOCOLATES, 1),
        listing_url(COFFEE, 1),
    ]
    assert about not in requested(fetcher)
    assert result.stores[0].status == "partial"


def test_a_winning_source_pages_the_pages_an_earlier_source_also_lists():
    a, b, c, d, x = (f"{STORE}/{name}" for name in ("a-cat", "b-cat", "c-cat", "d-cat", "x-cat"))
    routes = store(
        {a: [html()], b: [html()], x: [listing(entry(1))]}, home=menu_homepage([b, x, c, d], [])
    )
    routes[EN_SITEMAP] = gsitemap(*[(url, "0.8", False) for url in (a, b, c, d)])
    add_listings(routes, {c: [listing(entry(2))], d: [listing(entry(3))]})
    items, _, fetcher = scrape_ps(routes)
    # x wins for the menu, whose other pages the sitemap's source listed first
    assert [i["id_product"] for i in items] == [1, 2, 3]
    assert [r.url for r in listing_requests(fetcher)] == [
        listing_url(url, 1) for url in (a, x, b, c, d)
    ]


def test_bail_while_probing_says_so():
    async def hang(request):
        await asyncio.sleep(5)

    routes = slug_id_store([hang], [listing(entry(1))])
    _, result, _ = scrape_ps(routes, bail=0.3)
    [s] = result.stores
    assert s.finish_reason == "bail"
    assert "requesting other pages as listings" in s.errors[0]


# --- PrestaShop 1.6 and multi-domain sitemaps ---


def test_a_1_6_homepage_requests_no_listing(caplog):
    caplog.set_level(logging.INFO, logger="shopify_spy")
    legacy = (200, "<html><script>var static_token = '';</script></html>", {})
    routes = store({CLOTHES: [listing(entry(1))]}, extra=[PRODUCT_1], home=legacy)
    with_product_pages(routes, PRODUCT_1)
    items, result, fetcher = scrape_ps(routes)
    assert_from_product_pages(items, result.stores[0], 1)
    assert listing_requests(fetcher) == []
    assert any("PrestaShop 1.6 homepage" in m for m in prestashop_logs(caplog))


def test_multi_domain_module_sitemaps_read_the_stores_own_language_file():
    own = f"{STORE}/1_en_www.shop.test_0_sitemap.xml"
    other = f"{STORE}/1_en_www.shop-other.test_0_sitemap.xml"
    french = f"{STORE}/1_fr_www.shop.test_0_sitemap.xml"
    routes = store({CLOTHES: [listing(entry(1))]})
    routes[INDEX] = cdata_index(other, own, french)
    routes[own] = routes.pop(EN_SITEMAP)
    items, result, fetcher = scrape_ps(routes)
    assert len(items) == 1
    assert fetcher.count(other) == fetcher.count(french) == 0
    assert result.stores[0].complete is True


def test_a_sister_domain_module_file_is_not_read_beside_the_stores_own(caplog):
    sister = "https://www.shop-other.test/1_en_0_sitemap.xml"
    routes = store({CLOTHES: [listing(entry(1))]})
    routes[INDEX] = cdata_index(sister, EN_SITEMAP)
    routes[sister] = cdata_urlset("https://www.shop-other.test/en/3-clothes")
    with caplog.at_level(logging.INFO, logger="shopify_spy"):
        items, result, fetcher = scrape_ps(routes)
    assert len(items) == 1
    assert fetcher.count(sister) == 0
    assert f"Not reading sitemap {sister} on another host" in caplog.text
    # As before: the sister domain's file counts as left out
    assert result.stores[0].complete is False


def test_choose_sitemaps_drops_other_domains_module_files():
    own, other = f"{STORE}/1_en_shop.test_0_sitemap.xml", f"{STORE}/1_en_x.test_0_sitemap.xml"
    assert choose_sitemaps([other, own], "en", {"shop.test"}) == [own]
    assert choose_sitemaps([other, own], "en") == [other, own]
    # Reached by an alias the files don't name: none is left out
    assert choose_sitemaps([other, own], "en", {"alias.test"}) == [other, own]


def test_read_homepage_menu_links_and_version():
    _, body, _ = menu_homepage(["/en/chocolates"], ["/en/about-us"])
    home = read_homepage(body, HOME)
    assert home.links == [CHOCOLATES, f"{STORE}/en/about-us"]
    assert home.menu == [CHOCOLATES]
    assert (home.marked, home.legacy) == (True, False)
    legacy = read_homepage("<nav><a href='/x'>x</a></nav><script>var static_token = '';", HOME)
    assert legacy.menu == [f"{STORE}/x"]
    assert (legacy.marked, legacy.legacy) == (True, True)
    assert read_homepage("<html></html>", HOME).marked is False


# --- The fallback's product pages after a stall (#167, #189) ---


@pytest.fixture
def small_drought(monkeypatch):
    monkeypatch.setattr(generic, "DRY_PAGES", 5)
    monkeypatch.setattr(generic, "FETCH_CONCURRENCY", 1)


def stalled_fallback(*others):
    """A store whose category has no listing JSON, so it falls back to the listed
    pages: one product page linking an unlisted one of its shape, then ``others``."""
    tee, mug = f"{STORE}/en/shop/tee", f"{STORE}/en/shop/mug"
    routes = store({CLOTHES: [html()]}, extra=[tee, *others])
    _, body, headers = product_page(node("tee"))
    routes[tee] = (200, body.replace("<body>", '<body><a href="/en/shop/mug">x</a>'), headers)
    routes[mug] = product_page(node("mug"))
    routes |= {loc: html() for loc in others}
    return routes, mug


def test_fallback_reads_product_page_links_only_after_a_drought(small_drought):
    looks = [f"{STORE}/en/look-{k}" for k in range(40)]
    routes, mug = stalled_fallback(*looks)
    items, result, fetcher = scrape_ps(routes)
    log = requested(fetcher)
    assert len(items) == 2
    assert log.index(mug) > log.index(looks[generic.DRY_PAGES - 1])
    # _read_homepage read it first: the late seed doesn't ask again
    assert fetcher.count(HOME) == 1
    assert result.stores[0].status == "partial"


def test_fallback_with_only_unlikely_pages_left_is_complete(small_drought):
    blogs = [f"{STORE}/en/blog/post-{k}" for k in range(30)]
    routes, mug = stalled_fallback(*blogs)
    items, result, fetcher = scrape_ps(routes)
    [s] = result.stores
    assert len(items) == 1
    assert fetcher.count(mug) == 0
    assert (s.status, s.complete) == ("ok", True)
    assert "left unread as unlikely products: /blog/{slug}" in s.stop_note
