"""URL shapes, priors, the ranked queue and link extraction for the generic adapter."""

import pytest

from shopify_spy._frontier import (
    LINKS_PER_PAGE,
    UNLIKELY_SEGMENTS,
    Entry,
    Frontier,
    Shape,
    extract_links,
    prior,
    shape,
    trim_query,
)

STORE = "https://shop.example"
UUID = "550e8400-e29b-41d4-a716-446655440000"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (
            "/shop/accessories/trainers/sb-x-moab-SB05246_BrackenGreen.html",
            Shape("shop", 4, "slug-id", "html"),
        ),
        ("/shop/tops/long-sleeve-tops", Shape("shop", 3, "slug", "")),
        ("/en-gb/shop/x-SB5400.html", Shape("shop", 2, "slug-id", "html")),
        ("/shop/x-SB5400.html", Shape("shop", 2, "slug-id", "html")),
        ("/shop/gift-card-GIFTV_Grey.html", Shape("shop", 2, "slug", "html")),
        ("/products/p12", Shape("products", 2, "slug", "")),
        ("/products/p100", Shape("products", 2, "slug", "")),
        ("/item/12345", Shape("item", 2, "num", "")),
        (f"/item/{UUID}", Shape("item", 2, "hex", "")),
        ("/files/0a1b2c3d4e", Shape("files", 2, "hex", "")),
        ("/blue-shirt.html", Shape("", 1, "slug", "html")),
        ("/red-hat-42.html", Shape("", 1, "slug", "html")),
        ("/", Shape("", 0, "empty", "")),
        ("/sale/", Shape("", 1, "slug", "")),
        ("/sale", Shape("", 1, "slug", "")),
        ("/blue-shirt-12345/", Shape("", 1, "slug-id", "")),
        ("/dp/B000123", Shape("dp", 2, "slug", "")),
        ("/a/b%20c", Shape("a", 2, "other", "")),
    ],
)
def test_shape(path, expected):
    assert shape(STORE + path) == expected


def test_shape_ignores_query_and_fragment():
    assert shape(f"{STORE}/products/p1?color=red#top") == shape(f"{STORE}/products/p2")


def test_pattern():
    assert Shape("sale", 3, "slug", "").pattern() == "/sale/*/{slug}"
    assert Shape("shop", 4, "slug-id", "html").pattern() == "/shop/*/*/{slug-id}.html"
    assert Shape("products", 2, "slug", "").pattern() == "/products/{slug}"
    assert Shape("", 1, "slug", "html").pattern() == "/{slug}.html"
    assert Shape("", 0, "empty", "").pattern() == "/"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/products/blue-shirt", 0.5),
        ("/dp/B000123", 0.5),
        ("/shop/x-SB5400.html", 0.5),
        ("/blog/how-to-wash", 0.05),
        ("/account/orders", 0.05),
        ("/blog/top-10-tips-2026", 0.05),
        ("/shop/tops/long-sleeve-tops", 0.2),
        ("/products", 0.2),
        ("/", 0.2),
    ],
)
def test_prior(path, expected):
    assert prior(shape(STORE + path)) == expected


def test_every_unlikely_segment_has_the_low_prior():
    assert {prior(shape(f"{STORE}/{s}/x")) for s in UNLIKELY_SEGMENTS} == {0.05}


def listed(path):
    return Entry(STORE + path, listed=True, from_sitemap=True)


def found(path, depth=1):
    return Entry(STORE + path, depth=depth)


def test_pop_follows_score_then_seq():
    frontier = Frontier()
    for path in ["/c/one", "/blog/a", "/products/p1", "/c/two", "/products/p2"]:
        assert frontier.push(listed(path))
    popped = [frontier.pop().url.removeprefix(STORE) for _ in range(5)]
    assert popped == ["/products/p1", "/products/p2", "/c/one", "/c/two", "/blog/a"]
    assert frontier.pop() is None


def test_learned_yield_outranks_the_prior():
    frontier = Frontier()
    for i in range(5):
        frontier.push(listed(f"/products/p{i}"))
        frontier.push(listed(f"/c/cat{i}"))
    products = shape(f"{STORE}/products/p0")
    for _ in range(4):
        frontier.record(products, product=False)
    stats = frontier.stats[products]
    assert stats.score == pytest.approx(2 * 0.5 / 6)
    assert frontier.pop().url == f"{STORE}/c/cat0"
    frontier.record(shape(f"{STORE}/c/cat0"), product=True)
    assert frontier.pop().url == f"{STORE}/c/cat1"


def test_push_refuses_a_seen_url():
    frontier = Frontier()
    assert frontier.push(listed("/products/p1"))
    assert not frontier.push(found("/products/p1"))
    assert not frontier.push(Entry("HTTPS://SHOP.EXAMPLE/products/p1#reviews"))
    frontier.pop()
    assert not frontier.push(listed("/products/p1"))
    assert frontier.seen[f"{STORE}/products/p1"].listed
    assert not frontier.push(Entry("http://[::1"))


def test_close_drops_the_queue_and_refuses_the_shape():
    frontier = Frontier()
    for i in range(3):
        frontier.push(listed(f"/sale/x/s{i}"))
    frontier.push(found("/sale/y/s9"))
    frontier.push(listed("/products/p1"))
    assert (frontier.queued_listed, frontier.queued_found, len(frontier)) == (4, 1, 5)
    sale = shape(f"{STORE}/sale/x/s0")
    assert frontier.close(sale) == 4
    assert (frontier.dropped_listed, frontier.dropped_found) == (3, 1)
    assert (frontier.queued_listed, frontier.queued_found) == (1, 0)
    assert frontier.stats[sale].closed
    assert not frontier.push(listed("/sale/z/new"))
    assert frontier.pop().url == f"{STORE}/products/p1"
    assert frontier.pop() is None


def test_promote_makes_a_queued_link_listed():
    frontier = Frontier()
    entry = found("/products/p1")
    entry.depth, entry.pagination = 2, True
    frontier.push(entry)
    frontier.promote(entry)
    assert (frontier.queued_listed, frontier.queued_found) == (1, 0)
    assert (entry.listed, entry.from_sitemap, entry.depth, entry.pagination) == (
        True,
        True,
        0,
        False,
    )
    popped = frontier.pop()
    assert popped is entry
    assert not entry.queued


def test_drop_found_keeps_listed_entries_and_forgets_the_rest():
    frontier = Frontier()
    frontier.push(listed("/products/p1"))
    frontier.push(found("/products/p2"))
    frontier.push(found("/about/us/team"))
    assert frontier.drop_found() == 2
    assert (frontier.queued_listed, frontier.queued_found) == (1, 0)
    assert frontier.pop().url == f"{STORE}/products/p1"
    assert frontier.pop() is None
    # The sitemap can still queue a dropped link
    assert frontier.push(listed("/products/p2"))


def test_unranked_pops_in_push_order():
    frontier = Frontier(ranked=False)
    paths = ["/blog/a", "/shop/p/a", "/products/p1", "/store/p/b-12345", "/sale/p/c"]
    for path in paths:
        frontier.push(listed(path))
    assert not frontier.push(listed("/blog/a"))
    assert [frontier.pop().url.removeprefix(STORE) for _ in paths] == paths
    assert frontier.stats == {}


def test_seq_is_insertion_order():
    frontier = Frontier()
    entries = [listed(f"/products/p{i}") for i in range(3)]
    for entry in entries:
        frontier.push(entry)
    assert [e.seq for e in entries] == [0, 1, 2]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"{STORE}/products/p0?color=red&size=m", f"{STORE}/products/p0"),
        (f"{STORE}/index.php?route=product/product&product_id=7&utm_source=x",
         f"{STORE}/index.php?product_id=7&route=product%2Fproduct"),
        (f"{STORE}/c?page=2&sort=price", f"{STORE}/c?page=2"),
        ("HTTPS://Shop.Example/p?pid=1&sku=a&id=3#top", f"{STORE}/p?id=3&pid=1&sku=a"),
        (f"{STORE}/x?products_id=9&p=2&pg=3&start=4&offset=5",
         f"{STORE}/x?offset=5&p=2&pg=3&products_id=9&start=4"),
        (f"{STORE}?ref=nav", f"{STORE}/"),
    ],
)  # fmt: skip
def test_trim_query(url, expected):
    assert trim_query(url) == expected


def links(body, url=f"{STORE}/c/tops", headers=None):
    return extract_links(body, url, headers or {})


def test_links_resolve_and_keep_document_order():
    page = """<html><head><link rel="stylesheet" href="/s.css"></head><body>
      <a href="/products/a">A</a> <a href="b">B</a> <a href="https://shop.example/products/a">dup</a>
      <a href="//other.example/x">off-site</a> <a href="mailto:x@shop.example">mail</a>
      <a href="javascript:void(0)">js</a> <a href="#top">top</a> <a>none</a>
    </body></html>"""
    assert links(page) == (
        [
            (f"{STORE}/products/a", False),
            (f"{STORE}/c/b", False),
            ("https://other.example/x", False),
        ],
        False,
    )


def test_base_href():
    page = '<base href="https://shop.example/en/"><a href="products/a">A</a>'
    assert links(page).urls == [(f"{STORE}/en/products/a", False)]


@pytest.mark.parametrize("rel", ["nofollow", "sponsored", "ugc", "noopener NoFollow"])
def test_rel_nofollow_is_skipped(rel):
    page = f'<a href="/products/a" rel="{rel}">A</a><a href="/products/b">B</a>'
    assert links(page).urls == [(f"{STORE}/products/b", False)]


@pytest.mark.parametrize("content", ["nofollow", "noindex, nofollow", "none", "NOFOLLOW"])
def test_meta_robots_nofollow(content):
    page = f'<a href="/products/a">A</a><meta name="robots" content="{content}">'
    assert links(page) == ([], True)


def test_meta_robots_index_follow_is_followed():
    page = '<meta name="robots" content="noindex"><a href="/products/a">A</a>'
    assert links(page) == ([(f"{STORE}/products/a", False)], False)


@pytest.mark.parametrize("value", ["nofollow", "noindex, nofollow", "googlebot: nofollow"])
def test_x_robots_tag_nofollow(value):
    assert links('<a href="/products/a">A</a>', headers={"x-robots-tag": value}) == ([], True)
    assert links('<a href="/products/a">A</a>', headers={"X-Robots-Tag": value}).nofollow_page


def test_link_cap_keeps_the_first_distinct_links():
    page = "".join(f'<a href="/p/{i % 400}">x</a>' for i in range(800))
    urls = links(page).urls
    assert len(urls) == LINKS_PER_PAGE
    assert urls[0] == (f"{STORE}/p/0", False)
    assert urls[-1] == (f"{STORE}/p/{LINKS_PER_PAGE - 1}", False)
    assert len(extract_links(page, STORE, {}, limit=3).urls) == 3


def test_facet_queries_collapse():
    page = "".join(f'<a href="/shop?color=c{i}&size=s">x</a>' for i in range(30))
    page += '<a href="/shop?product_id=3&utm_source=x">p</a>'
    assert links(page, url=f"{STORE}/c").urls == [
        (f"{STORE}/shop", False),
        (f"{STORE}/shop?product_id=3", False),
    ]


def test_self_link_is_dropped():
    page = '<a href="?color=red">me</a><a href="/c/tops">me</a><a href="/c/tops?page=2">2</a>'
    assert links(page, url=f"{STORE}/c/tops").urls == [(f"{STORE}/c/tops?page=2", True)]


@pytest.mark.parametrize(
    ("page_url", "href", "paged"),
    [
        (f"{STORE}/c/tops", "/c/tops?page=2", True),
        (f"{STORE}/c/tops?page=2", "/c/tops?page=3&sort=new", True),
        (f"{STORE}/c/tops?page=3", "/c/tops", True),
        (f"{STORE}/c/tops", "/c/tops/page/2/", True),
        (f"{STORE}/c/tops/page/2", "/c/tops/page/3", True),
        (f"{STORE}/c/tops", "/c/tops?start=24", True),
        (f"{STORE}/c/tops", "/c/shoes?page=2", False),
        (f"{STORE}/c/tops", "/c/tops/blue", False),
        (f"{STORE}/c/tops", "/c/tops?product_id=4", False),
    ],
)
def test_pagination(page_url, href, paged):
    assert links(f'<a href="{href}">x</a>', url=page_url).urls[0][1] is paged


def test_rel_next_and_prev_are_pagination():
    page = (
        '<link rel="next" href="/c/tops-more"><link rel="canonical" href="/c/x">'
        '<a rel="prev" href="/c/tops-less">p</a>'
    )
    assert links(page).urls == [(f"{STORE}/c/tops-more", True), (f"{STORE}/c/tops-less", True)]


@pytest.mark.parametrize(
    "href",
    [
        "/img/a.JPG", "/s.css", "/app.js", "/feed.xml", "/f/font.woff2", "/d/x.pdf",
        "/a/b/c/d/e/f/g/h/i", "/x/" + "a" * 520, "/c/a/c/b/c", "ftp://shop.example/x",
    ],
)  # fmt: skip
def test_unfollowable_links_are_dropped(href):
    assert links(f'<a href="{href}">x</a>').urls == []


def test_kept_link_limits():
    page = '<a href="/a/b/c/d/e/f/g/h">8</a><a href="/c/a/c/b">twice</a><a href="/p/x.html">h</a>'
    assert [u for u, _ in links(page).urls] == [
        f"{STORE}/a/b/c/d/e/f/g/h",
        f"{STORE}/c/a/c/b",
        f"{STORE}/p/x.html",
    ]
