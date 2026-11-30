"""PrestaShop platform flows through spy.scrape with a FakeFetcher."""

import asyncio
import json
import logging

import pytest

from shopify_spy._fetch import FetchConnectionError
from shopify_spy._prestashop import (
    LISTING_HEADERS,
    choose_sitemaps,
    image_urls,
    is_category_url,
    is_product_url,
    listing_url,
    read_homepage,
    sort_pages,
)
from tests.flow_support import STORE, redirect, requested, scrape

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
        (f"{STORE}/shop/clothes/1-tee.html", False, False),
        ("http://[::1", False, False),
    ],
)
def test_url_shapes(url, is_cat, is_prod):
    assert is_category_url(url) is is_cat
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
    assert s.status == "ok"
    assert s.complete is True


def test_without_a_sitemap_or_homepage_category_it_is_an_error():
    _, result, fetcher = scrape_ps({HOME: homepage()})
    [s] = result.stores
    assert s.status == "error"
    assert f"no sitemap found at {INDEX}, {STORE}/sitemap.xml" in s.errors[0]
    for path in ("/products.json", "/wp-json/", "/graphql"):
        assert not [u for u in requested(fetcher) if path in u]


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


def test_no_category_gives_a_product_is_an_error_naming_the_outcomes():
    pages = {CLOTHES: [listing()], ACCESSORIES: [(403, "")], ART: [html()]}
    _, result, _ = scrape_ps(store(pages), retries=0)
    [s] = result.stores
    assert s.status == "error"
    assert (
        "no category listing gave a product: 1 answered JSON with no product, "
        "1 answered 403, 1 answered without listing JSON"
    ) in s.errors[0]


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


def test_bail_while_reading_sitemaps_says_so():
    async def hang(request):
        await asyncio.sleep(5)

    routes = store({CLOTHES: [listing(entry(1))]})
    routes[EN_SITEMAP] = hang
    _, result, _ = scrape_ps(routes, bail=0.3)
    [s] = result.stores
    assert s.finish_reason == "bail"
    assert "still reading the sitemaps" in s.errors[0]
