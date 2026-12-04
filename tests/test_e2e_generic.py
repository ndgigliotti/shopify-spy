"""End-to-end generic platform: the real CLI against local stores whose sitemaps list
product pages with schema.org Product JSON-LD (#93).

Run with: uv run pytest -m e2e
"""

import csv
import http.server
import json
import subprocess
import sys
import threading
import time
import urllib.parse

import pytest

from shopify_spy._generic import (
    DEAD_AFTER,
    DRY_PAGES,
    FETCH_CONCURRENCY,
    MAX_LINK_PAGES,
    PROBE_PAGES,
)
from tests.flow_support import PERIMETERX_PAGE

pytestmark = pytest.mark.e2e

IN_STOCK = "https://schema.org/InStock"
OUT_OF_STOCK = "https://schema.org/OutOfStock"
CLIENT_RENDERED_PAGES = 60
SALE_PAGES = 300  # mostly_categories: category pages listed before the products
SHOP_PRODUCTS = 10
BOT_CHECK_PAGES = 40  # bot_check: listed pages, of which the first 3 answer
BOT_CHECK_ANSWERED = 3
STALLED_CATEGORIES = 3 * DRY_PAGES  # stalled: root-level pages without a product link
LINKED_PRODUCTS = [f"/shop/x-{i}.html" for i in range(6)]  # linked_products: all listed
SHOPWARE_CATEGORIES = 60
SHOPWARE_PRODUCTS = [f"/blue-widget-{k}/{1000 + k}" for k in range(20)]


def _offer(price, availability=IN_STOCK, **extra):
    return {
        "@type": "Offer",
        "price": price,
        "priceCurrency": "USD",
        "availability": availability,
        **extra,
    }


def _simple(slug, host):
    return {
        "@context": "https://schema.org/",
        "@type": "Product",
        "name": slug.title(),
        "sku": f"SKU-{slug}",
        "brand": {"@type": "Brand", "name": "Acme"},
        "image": f"http://{host}/img/{slug}.jpg",
        "offers": _offer("19.90"),
    }


def _socks(host):
    """A Product whose list of offers is its variants."""
    return {
        "@context": "https://schema.org/",
        "@type": "Product",
        "name": "Socks",
        "image": f"http://{host}/img/socks.jpg",
        "offers": [
            _offer("5.00", sku="SOCK-S", name="Small"),
            _offer("6.00", OUT_OF_STOCK, sku="SOCK-L", name="Large"),
        ],
    }


def _tee(host):
    """Google's variant markup: a ProductGroup with hasVariant Products."""

    def variant(size, price, availability):
        return {
            "@type": "Product",
            "name": f"Tee {size}",
            "sku": f"TEE-{size}",
            "size": size,
            "offers": _offer(price, availability),
        }

    return {
        "@context": "https://schema.org/",
        "@type": "ProductGroup",
        "name": "Tee",
        "productGroupID": "TEE",
        "url": f"http://{host}/products/tee",
        "variesBy": ["https://schema.org/size"],
        "hasVariant": [variant("S", "20.00", IN_STOCK), variant("L", "24.00", OUT_OF_STOCK)],
    }


def _html(ld=None):
    script = f'<script type="application/ld+json">{json.dumps(ld)}</script>' if ld else ""
    return f"<html><head>{script}</head><body><div id='app'></div></body></html>".encode()


def _links_page(links, head=""):
    """A page without a Product whose body links to ``links`` (href or (href, rel))."""
    anchors = "".join(
        f'<a href="{link}">x</a>'
        if isinstance(link, str)
        else f'<a href="{link[0]}" rel="{link[1]}">x</a>'
        for link in links
    )
    return f"<html><head>{head}</head><body>{anchors}</body></html>".encode()


def _urlset(host, paths):
    locs = "".join(f"<url><loc>http://{host}{p}</loc></url>" for p in paths)
    return (
        '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{locs}</urlset>"
    ).encode()


def _index(host, paths):
    locs = "".join(
        f"<sitemap><loc>http://{host}{p.replace('&', '&amp;')}</loc></sitemap>" for p in paths
    )
    return (
        '<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{locs}</sitemapindex>"
    ).encode()


# The scenarios whose one sitemap, /sitemap.xml, lists these pages
_SITEMAP_XML = {
    "sitemap_xml": ["/products/hat", "/products/cap"],
    "client_rendered": [f"/products/item-{i}" for i in range(CLIENT_RENDERED_PAGES)],
    "page_503": ["/products/hat", "/products/cap", "/products/scarf"],
    "robots_blocks_products": [f"/products/p{i}" for i in range(5)],
    "bot_check": [f"/products/p{i}" for i in range(BOT_CHECK_PAGES)],
    "stalled": ["/shop/prod-a.html", *(f"/cat-{k}" for k in range(STALLED_CATEGORIES))],
    "linked_products": LINKED_PRODUCTS,
    # Shopware's order: root and two-segment categories, then /{product-name}/{number}
    "shopware": [
        *(f"/cat-{k}" for k in range(SHOPWARE_CATEGORIES // 2)),
        *(f"/dept{k}/sub{k}" for k in range(SHOPWARE_CATEGORIES // 2)),
        *SHOPWARE_PRODUCTS,
    ],
}


def _sitemaps(scenario, host):
    """The scenario's sitemap documents by request path (query included)."""
    if scenario == "robots_sitemap":
        return {
            "/sitemaps/index.xml": _index(host, ["/product-sitemap.xml", "/page-sitemap.xml"]),
            "/product-sitemap.xml": _urlset(
                host,
                ["/products/hat", "/products/socks", "/products/tee", "/blog/hello"],
            ),
            "/page-sitemap.xml": _urlset(host, ["/about"]),
        }
    if (paths := _SITEMAP_XML.get(scenario)) is not None:
        return {"/sitemap.xml": _urlset(host, paths)}
    if scenario == "xmlsitemap_php":
        # BigCommerce's children are the same script with a type and page query
        return {
            "/xmlsitemap.php": _index(
                host,
                [
                    "/xmlsitemap.php?type=products&page=1",
                    "/xmlsitemap.php?type=categories&page=1",
                ],
            ),
            "/xmlsitemap.php?type=products&page=1": _urlset(
                host, ["/products/hat", "/products/cap"]
            ),
            "/xmlsitemap.php?type=categories&page=1": _urlset(host, ["/shop-all"]),
        }
    if scenario == "cross_host_child":
        # The store's index names its one child on another host (localhost for
        # 127.0.0.1), which lists the store's own pages
        own = host.replace("localhost", "127.0.0.1")
        other = own.replace("127.0.0.1", "localhost")
        return {
            "/sitemap.xml": _index(own, []).replace(
                b"</sitemapindex>",
                f"<sitemap><loc>http://{other}/products-1.xml</loc></sitemap>"
                "</sitemapindex>".encode(),
            ),
            "/products-1.xml": _urlset(own, ["/products/hat", "/products/cap"]),
        }
    if scenario == "mostly_categories":
        # sweatybetty.com's order: category pages that answer 404 or carry no
        # Product, then the products, of a shape with no better prior than theirs
        sales = [f"/sale/cat{k}" for k in range(SALE_PAGES)]
        products = [f"/shop/tops/run-tee{chr(97 + k)}.html" for k in range(SHOP_PRODUCTS)]
        return {"/sitemap.xml": _urlset(host, sales + products)}
    return {}  # no_sitemap, no_sitemap_two_deep, endless_space


def _page(scenario, slug, host):
    if scenario == "client_rendered":
        return _html()
    if slug == "socks":
        return _html(_socks(host))
    if slug == "tee":
        return _html(_tee(host))
    return _html(_simple(slug, host))


def _mostly_categories(path, _query, host):
    if path.startswith("/sale/"):
        # Every other category page is gone, as most of sweatybetty's were
        return None if int(path.removeprefix("/sale/cat")) % 2 else _links_page([])
    if path.startswith("/shop/"):
        return _html(_simple(path.rsplit("/", 1)[1].removesuffix(".html"), host))
    return None


def _robots_blocks_products(path, _query, host):
    if path == "/":
        return _links_page([f"/products/p{i}" for i in range(5)])
    if path.startswith("/products/"):
        return _html(_simple(path.removeprefix("/products/"), host))
    return None


def _two_deep(path, _query, host):
    """no_sitemap_two_deep: the homepage links to two categories, which link to the
    four products; the /private/ links are nofollow, by rel and by meta robots."""
    if path == "/":
        return _links_page(
            [
                "/collections/a",
                "/collections/b",
                "/collections/hidden",
                ("/private/one", "nofollow"),
            ]
        )
    if path == "/collections/a":
        return _links_page(["/products/hat", "/products/cap", "/"])
    if path == "/collections/b":
        return _links_page(["/products/scarf", "/products/glove", "/collections/a"])
    if path == "/collections/hidden":
        return _links_page(["/private/two"], '<meta name="robots" content="nofollow">')
    if path.startswith("/products/"):
        return _html(_simple(path.removeprefix("/products/"), host))
    return None


def _endless(path, query, host):
    """endless_space: a calendar with a next and a previous month on every page, and
    facet pages that link to 20 more facets each, without end. Every facet page has
    its own first segment, so no URL shape gets enough pages to be dropped."""
    if path == "/":
        return _links_page(["/products/hat", "/calendar/2026/1", "/f0/all"])
    if path in ("/products/hat", "/products/cap"):
        return _html(_simple(path.removeprefix("/products/"), host))
    if path.startswith("/calendar/"):
        year, month = (int(x) for x in path.split("/")[2:4])
        n = year * 12 + month - 1
        nxt, prev = divmod(n + 1, 12), divmod(n - 1, 12)
        days = [f"/calendar/{year}/{month}/{d}" for d in range(1, 29)]
        return _links_page(
            [f"/calendar/{nxt[0]}/{nxt[1] + 1}", f"/calendar/{prev[0]}/{prev[1] + 1}", *days]
        )
    if path.endswith("/all"):
        facet = path.split("/")[1]
        page = int(urllib.parse.parse_qs(query).get("page", ["1"])[0])
        facets = [f"/{facet}-{k}/all" for k in range(20)]
        extra = ["/products/cap"] if facet == "f0" else []
        return _links_page([*extra, *facets, f"{path}?color=red", f"{path}?page={page + 1}"])
    return None


def _stalled(path, _query, host):
    """stalled: one listed product page links two unlisted products, the homepage a
    third; the listed categories link none."""
    if path == "/":
        return _links_page(["/shop/prod-d.html", "/cat-0"])
    if path == "/shop/prod-a.html":
        page = _html(_simple("prod-a", host))
        return page.replace(
            b"<body>", b'<body><a href="/shop/prod-b.html">b</a><a href="/shop/prod-c.html">c</a>'
        )
    if path.startswith("/shop/prod-"):
        return _html(_simple(path.removeprefix("/shop/").removesuffix(".html"), host))
    if path.startswith("/cat-"):
        return _links_page([])
    return None


def _linked_products(path, _query, host):
    """linked_products: every product is listed, and each page links the others, an
    unlisted /about-us and an unlisted parent page repeating the first one's SKU."""
    links = "".join(
        f'<a href="{p}">x</a>' for p in [*LINKED_PRODUCTS, "/about-us", "/shop/parent-x.html"]
    ).encode()
    if path == "/shop/parent-x.html":
        return _html(_simple("x-0", host))
    if path in LINKED_PRODUCTS:
        slug = path.removeprefix("/shop/").removesuffix(".html")
        return _html(_simple(slug, host)).replace(b"<body>", b"<body>" + links)
    if path == "/about-us":
        return _links_page([])
    return None


def _shopware(path, _query, host):
    if path in SHOPWARE_PRODUCTS:
        return _html(_simple(path.split("/")[1], host))
    if path.startswith(("/cat-", "/dept")):
        return _links_page([])
    return None


_SCENARIO_PAGES = {
    "stalled": _stalled,
    "linked_products": _linked_products,
    "shopware": _shopware,
    "mostly_categories": _mostly_categories,
    "no_sitemap_two_deep": _two_deep,
    "endless_space": _endless,
    "robots_blocks_products": _robots_blocks_products,
}


class _Handler(http.server.BaseHTTPRequestHandler):
    scenario = ""
    hits: list
    sent: list  # bot_check: the answered pages sent
    answered: threading.Event  # bot_check: set once they all are

    def log_message(self, *args):
        pass

    def _send(self, status, body=b"", content_type="text/html"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self.hits.append(self.path)
        path = urllib.parse.urlsplit(self.path).path
        host = self.headers.get("Host", "")
        s = self.scenario
        if path == "/robots.txt":
            if s == "robots_sitemap":
                return self._send(
                    200, b"User-agent: *\nSitemap: /sitemaps/index.xml\n", "text/plain"
                )
            if s == "robots_blocks_products":
                return self._send(200, b"User-agent: *\nDisallow: /products/\n", "text/plain")
            return self._send(404)
        if (doc := _sitemaps(s, host).get(self.path)) is not None:
            return self._send(200, doc, "application/xml")
        if (page := self._scenario_page(path, host)) is not None:
            return self._send(200, page)
        if path == "/blog/hello":
            return self._send(200, _html())
        if path.startswith("/products/"):
            return self._product(path.removeprefix("/products/"), host)
        return self._send(404)

    def _product(self, slug, host):
        s = self.scenario
        if s == "page_503" and slug == "scarf":
            return self._send(503)
        if s != "bot_check":
            return self._send(200, _page(s, slug, host))
        if int(slug.removeprefix("p")) >= BOT_CHECK_ANSWERED:
            # Held until the answered pages are out and read: the store cancels the
            # fetches still waiting when the block page comes back, so under load
            # an early one would leave nothing read
            self.answered.wait(timeout=10)
            time.sleep(0.5)
            # PerimeterX's block page, as a 307 with no Location
            return self._send(307, PERIMETERX_PAGE.encode())
        self._send(200, _page(s, slug, host))
        self.sent.append(slug)
        if len(self.sent) >= BOT_CHECK_ANSWERED:
            self.answered.set()
        return None

    def _scenario_page(self, path, host):
        """A page of the link-following scenarios, or None for the shared routes."""
        route = _SCENARIO_PAGES.get(self.scenario)
        return route(path, urllib.parse.urlsplit(self.path).query, host) if route else None


@pytest.fixture
def stores():
    """Start one local store per scenario; returns its URL and its request log."""
    servers = []

    def start(scenario):
        attrs = {"scenario": scenario, "hits": [], "sent": [], "answered": threading.Event()}
        handler = type(f"J_{scenario}", (_Handler,), attrs)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}", handler.hits

    yield start
    for server in servers:
        server.shutdown()


def _scrape(tmp_path, urls, extra_args=()):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "shopify_spy.cli",
            "scrape",
            *urls,
            "--platform",
            "generic",
            "--format",
            "csv",
            "--output",
            str(tmp_path),
            "--no-throttle",
            "--bail",
            "30",
            "--quiet",
            *extra_args,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=tmp_path,
    )
    status_files = list(tmp_path.glob("status/*_status.json"))
    assert status_files, result.stdout + result.stderr
    status = json.loads(status_files[0].read_text())
    # A run without items writes no CSV
    csv_files = list(tmp_path.rglob("*.csv"))
    rows = [r for f in csv_files for r in csv.DictReader(f.open(newline="", encoding="utf-8"))]
    return result, status, rows


EXPECTED = {
    # scenario: (status code, status label, items)
    "robots_sitemap": ("ok", "ok", 3),
    "sitemap_xml": ("ok", "ok", 2),
    "xmlsitemap_php": ("ok", "ok", 2),
    "client_rendered": ("error", "failed", 0),
    "no_sitemap": ("not_found", "404 Not Found", 0),
    "page_503": ("partial", "ok", 2),
}


def test_cli_scrapes_generic_stores(tmp_path, stores):
    started = {scenario: stores(scenario) for scenario in EXPECTED}
    urls = {scenario: url for scenario, (url, _) in started.items()}
    hits = {scenario: log for scenario, (_, log) in started.items()}
    result, status, rows = _scrape(tmp_path, list(urls.values()))
    entries = {e["url"]: e for e in status["urls"]}
    actual = {
        s: (entries[u]["code"], entries[u]["status"], entries[u]["items"]) for s, u in urls.items()
    }
    assert actual == EXPECTED, result.stderr
    assert status["items_scraped"] == 9

    # Only product sitemaps are read, and the relative robots.txt line resolves
    assert "/sitemaps/index.xml" in hits["robots_sitemap"]
    assert "/page-sitemap.xml" not in hits["robots_sitemap"]
    assert "/xmlsitemap.php?type=products&page=1" in hits["xmlsitemap_php"]
    assert "/xmlsitemap.php?type=categories&page=1" not in hits["xmlsitemap_php"]
    pages = [h for h in hits["client_rendered"] if h.startswith("/products/")]
    assert len(pages) <= PROBE_PAGES + FETCH_CONCURRENCY

    # A row per simple product, per offer in a list, and per hasVariant Product
    assert len(rows) == 1 + 2 + 2 + 2 + 2 + 2
    assert {r["platform"] for r in rows} == {"generic"}
    assert {r["kind"] for r in rows} == {"product"}
    by_store: dict = {}
    for row in rows:
        key = f"{row['handle']}/{row['sku']}" if row["variant_title"] else row["handle"]
        by_store.setdefault(row["store"], {})[key] = row
    store = by_store[urls["robots_sitemap"].removeprefix("http://")]
    assert set(store) == {"hat", "socks/SOCK-S", "socks/SOCK-L", "tee/TEE-S", "tee/TEE-L"}

    hat = store["hat"]
    assert (hat["title"], hat["sku"], hat["vendor"]) == ("Hat", "SKU-hat", "Acme")
    assert (hat["price"], hat["currency"], hat["available"]) == ("19.90", "USD", "true")
    assert hat["html_url"] == f"{urls['robots_sitemap']}/products/hat"
    assert hat["image_url"] == f"{urls['robots_sitemap']}/img/hat.jpg"

    small, large = store["socks/SOCK-S"], store["socks/SOCK-L"]
    assert (small["variant_title"], small["price"], small["available"]) == ("Small", "5.00", "true")
    assert (large["variant_title"], large["price"], large["available"]) == (
        "Large",
        "6.00",
        "false",
    )
    assert (small["min_price"], small["max_price"]) == ("5.00", "6.00")

    small, large = store["tee/TEE-S"], store["tee/TEE-L"]
    assert (small["title"], small["options"]) == ("Tee", "size")
    assert (small["variant_title"], small["option1"]) == ("S", "S")
    assert (small["price"], small["available"]) == ("20.00", "true")
    assert (large["variant_title"], large["option1"]) == ("L", "L")
    assert (large["price"], large["available"]) == ("24.00", "false")

    assert set(by_store[urls["page_503"].removeprefix("http://")]) == {"hat", "cap"}
    assert set(by_store[urls["xmlsitemap_php"].removeprefix("http://")]) == {"hat", "cap"}


def _store_hits(hits):
    """The requests besides robots.txt and the sitemaps."""
    return [h for h in hits if h != "/robots.txt" and not h.startswith("/sitemap")]


def test_ranking_reads_products_before_a_dead_category_shape(tmp_path, stores):
    url, hits = stores("mostly_categories")
    result, status, rows = _scrape(tmp_path, [url], ["--limit", "3"])
    (entry,) = status["urls"]
    assert (entry["code"], entry["items"], entry["finish_reason"]) == ("ok", 3, "item_limit"), (
        result.stderr
    )
    assert len(rows) == 3
    store = _store_hits(hits)
    assert len(store) <= 40, store
    # /sale/{slug} is dropped after DEAD_AFTER pages; only those in flight follow
    assert len([h for h in store if h.startswith("/sale/")]) <= DEAD_AFTER + FETCH_CONCURRENCY


def test_no_sitemap_follows_links_two_deep(tmp_path, stores):
    url, hits = stores("no_sitemap_two_deep")
    result, status, rows = _scrape(tmp_path, [url])
    (entry,) = status["urls"]
    assert (entry["code"], entry["items"], entry["complete"]) == ("partial", 4, False), (
        result.stderr
    )
    assert {r["handle"] for r in rows} == {"hat", "cap", "scarf", "glove"}
    assert "following links from the homepage" in entry["hint"]
    assert "/collections/hidden" in hits
    assert not [h for h in hits if h.startswith("/private/")]


def test_endless_link_space_ends(tmp_path, stores):
    url, hits = stores("endless_space")
    result, status, rows = _scrape(tmp_path, [url])
    (entry,) = status["urls"]
    assert (entry["code"], entry["items"], entry["complete"]) == ("partial", 2, False), (
        result.stderr
    )
    assert {r["handle"] for r in rows} == {"hat", "cap"}
    assert "following links from the homepage" in entry["hint"]
    assert "stopped following links" in entry["hint"]
    assert len(hits) <= MAX_LINK_PAGES + FETCH_CONCURRENCY + 10


def test_robots_blocks_the_product_path(tmp_path, stores):
    url, hits = stores("robots_blocks_products")
    result, status, rows = _scrape(tmp_path, [url])
    (entry,) = status["urls"]
    assert (entry["code"], entry["items"]) == ("error", 0), result.stderr
    assert rows == []
    assert not [h for h in hits if h.startswith("/products/")]


def test_a_bot_check_page_stops_the_store(tmp_path, stores):
    url, hits = stores("bot_check")
    result, status, rows = _scrape(tmp_path, [url])
    (entry,) = status["urls"]
    assert (entry["code"], entry["complete"]) == ("partial", False), result.stderr
    # Unthrottled, a product page still in flight when the bot-check page comes back
    # is cancelled with the rest
    assert 1 <= entry["items"] <= 3
    assert len(rows) == entry["items"]
    blocked = [h for h in hits if h.startswith("/products/p") and int(h[11:]) >= 3]
    assert 1 <= len(blocked) <= FETCH_CONCURRENCY
    assert "stopped at a PerimeterX bot-check page on " in entry["stop_note"]
    assert entry["hint"] == entry["stop_note"]


def test_a_stalled_store_reads_product_page_links_and_the_homepage(tmp_path, stores):
    url, hits = stores("stalled")
    result, status, rows = _scrape(tmp_path, [url])
    (entry,) = status["urls"]
    assert entry["items"] == 4, result.stderr
    assert {r["handle"] for r in rows} == {f"prod-{c}.html" for c in "abcd"}
    # Read only once the listed categories stopped giving products
    cats_before = [h for h in hits[: hits.index("/shop/prod-b.html")] if h.startswith("/cat-")]
    assert len(cats_before) >= DRY_PAGES
    assert hits.count("/") == 1


def test_a_complete_sitemap_sends_no_request_beyond_its_pages(tmp_path, stores):
    url, hits = stores("linked_products")
    result, status, rows = _scrape(tmp_path, [url])
    (entry,) = status["urls"]
    assert (entry["code"], entry["items"], entry["complete"]) == ("ok", 6, True), result.stderr
    assert entry["stop_note"] is None
    assert sorted(hits) == sorted(["/robots.txt", "/sitemap.xml", *LINKED_PRODUCTS])


def test_shopware_products_listed_after_categories_are_read_early(tmp_path, stores):
    url, hits = stores("shopware")
    result, status, rows = _scrape(tmp_path, [url])
    (entry,) = status["urls"]
    assert (entry["code"], entry["items"]) == ("ok", len(SHOPWARE_PRODUCTS)), result.stderr
    pages = _store_hits(hits)
    assert set(pages[:10]) & set(SHOPWARE_PRODUCTS), pages[:10]


def test_a_child_sitemap_on_another_host_is_read(tmp_path, stores):
    url, hits = stores("cross_host_child")
    result, status, rows = _scrape(tmp_path, [url])
    (entry,) = status["urls"]
    assert (entry["code"], entry["items"]) == ("ok", 2), result.stderr
    assert {r["handle"] for r in rows} == {"hat", "cap"}
    assert {r["store"] for r in rows} == {url.removeprefix("http://")}
    assert "/products-1.xml" in hits
