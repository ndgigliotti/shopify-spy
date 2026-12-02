"""End-to-end prestashop platform: the real CLI against local PrestaShop-like stores
whose categories answer listing JSON, answer HTML, or are disallowed by robots.txt,
and stores whose categories are found only by their listing JSON (custom routes) or
only on the homepage (a broken sitemap).

Run with: uv run pytest -m e2e
"""

import http.server
import json
import subprocess
import sys
import threading
import urllib.parse

import pytest

from tests.test_e2e_diagnosis import NO_THROTTLE_FLOORS, _free_port

pytestmark = pytest.mark.e2e

# A trimmed PrestaShop robots.txt; it names no sitemap, so the module's index is tried
ROBOTS = "User-agent: *\nDisallow: /*?order=\nDisallow: /*&order=\n"
HOMEPAGE = (
    '<html><head><script>var prestashop = {"currency": {"iso_code": "EUR"}, '
    '"language": {"iso_code": "en"}};</script></head><body></body></html>'
)
# Category path: its listing's product ids, one list per page. Clothes and Accessories
# share products 1 and 3; Art answers HTML whatever the request asks for.
CATEGORIES = {"/en/3-clothes": [[1, 2], [3, 4]], "/en/6-accessories": [[3, 5], [6, 1]]}
HTML_CATEGORY = "/en/9-art"
PRODUCT_IDS = [1, 2, 3, 4, 5, 6]
# The same categories under id-less custom routes, which the sitemap module lists at
# priority 0.8 without an image, products at 0.9 with one
CUSTOM_CATEGORIES = {
    "/en/clothes": CATEGORIES["/en/3-clothes"],
    "/en/accessories": CATEGORIES["/en/6-accessories"],
}
# A broken sitemap module file: none of these is a category or product page
BROKEN_PAGES = ["/en/", "/en/index.php?controller=product", "/en/index.php?controller=category"]


def _product_path(i):
    return f"/en/clothes/{i}-product-{i}.html"


def _entry(i, host):
    url = f"http://{host}{_product_path(i)}"
    return {
        "id_product": i,
        "name": f"Product {i}",
        "link_rewrite": f"product-{i}",
        "url": url,
        "canonical_url": url,
        "price_amount": 10.0 + i,
        "category_name": "Clothes",
        "add_to_cart_url": f"http://{host}/en/cart?add=1&id_product={i}&token=tok",
    }


def _listing(ids, page, pages_count, host):
    body = {
        "products": [_entry(i, host) for i in ids],
        "pagination": {"current_page": page, "pages_count": pages_count},
    }
    return json.dumps(body).encode()


def _product_html(i, host):
    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": f"Product {i}",
        "sku": f"SKU{i}",
        "url": f"http://{host}{_product_path(i)}",
        "offers": {"@type": "Offer", "price": f"{10 + i}.00", "priceCurrency": "EUR"},
    }
    script = f'<script type="application/ld+json">{json.dumps(product)}</script>'
    return f"<html><head>{script}</head><body></body></html>".encode()


def _xml(tag, child, host, paths):
    locs = "".join(f"<{child}><loc><![CDATA[http://{host}{p}]]></loc></{child}>" for p in paths)
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<{tag} xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locs}</{tag}>'
    ).encode()


def _gsitemap(host):
    """The custom-route store's sitemap: categories at 0.8, products at 0.9 with images."""
    entries = [(p, "0.8", "") for p in CUSTOM_CATEGORIES] + [
        (
            _product_path(i),
            "0.9",
            f"<image:image><image:loc>http://{host}/{i}.jpg</image:loc></image:image>",
        )
        for i in PRODUCT_IDS
    ]
    urls = "".join(
        f"<url><loc>http://{host}{path}</loc><priority>{priority}</priority>{image}</url>"
        for path, priority, image in entries
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?><urlset '
        'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        f'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">{urls}</urlset>'
    ).encode()


def _language_pages(lang):
    categories = [*CATEGORIES, HTML_CATEGORY]
    products = [_product_path(i) for i in PRODUCT_IDS]
    return [p.replace("/en/", f"/{lang}/", 1) for p in [*categories, *products]]


class _Handler(http.server.BaseHTTPRequestHandler):
    """One PrestaShop store; ``scenario`` is ``store`` (listing JSON), ``no_json``
    (every category answers HTML), ``robots_xhr`` (robots.txt disallows the
    listings), ``custom`` (id-less category routes, listing JSON) or ``homepage``
    (a broken sitemap; the homepage links the categories, which answer listing
    JSON)."""

    scenario = "store"
    hits: list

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
        url = urllib.parse.urlsplit(self.path)
        path, query = url.path, urllib.parse.parse_qs(url.query, keep_blank_values=True)
        host = self.headers.get("Host", "")
        if path == "/robots.txt":
            extra = "Disallow: /*from-xhr\n" if self.scenario == "robots_xhr" else ""
            return self._send(200, f"{ROBOTS}{extra}".encode(), "text/plain")
        if path == "/":
            if self.scenario == "homepage":
                links = "".join(f'<a href="{p}">x</a>' for p in CATEGORIES)
                return self._send(200, HOMEPAGE.replace("<body>", f"<body>{links}").encode())
            return self._send(200, HOMEPAGE.encode())
        if self.scenario == "custom" and path == "/1_en_0_sitemap.xml":
            return self._send(200, _gsitemap(host), "text/xml")
        if self.scenario == "homepage" and path == "/1_en_0_sitemap.xml":
            return self._send(200, _xml("urlset", "url", host, BROKEN_PAGES), "text/xml")
        if path == "/1_index_sitemap.xml":
            children = ["/1_en_0_sitemap.xml", "/1_fr_0_sitemap.xml"]
            return self._send(200, _xml("sitemapindex", "sitemap", host, children), "text/xml")
        if path in ("/1_en_0_sitemap.xml", "/1_fr_0_sitemap.xml"):
            lang = path.split("_")[1]
            return self._send(200, _xml("urlset", "url", host, _language_pages(lang)), "text/xml")
        listings = CUSTOM_CATEGORIES if self.scenario == "custom" else CATEGORIES
        if (
            path in listings
            and "from-xhr" in query
            and self.scenario in ("store", "custom", "homepage")
        ):
            pages = listings[path]
            page = int(query.get("page", ["1"])[0])
            body = _listing(pages[page - 1], page, len(pages), host)
            return self._send(200, body, "application/json")
        if path in (*CATEGORIES, HTML_CATEGORY):
            return self._send(200, b"<html><body>category</body></html>")
        for i in PRODUCT_IDS:
            if path == _product_path(i):
                return self._send(200, _product_html(i, host))
        return self._send(404)


@pytest.fixture
def stores():
    """Start one local store per scenario; returns its URL and its request log."""
    servers = []

    def start(scenario):
        handler = type(f"P_{scenario}", (_Handler,), {"scenario": scenario, "hits": []})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", _free_port()), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}", handler.hits

    yield start
    for server in servers:
        server.shutdown()


def _scrape(out, urls):
    """Run the CLI over ``urls`` without --quiet, so the summary lines print."""
    out.mkdir()
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "shopify_spy.cli",
            "scrape",
            *urls,
            "--platform",
            "prestashop",
            "--output",
            str(out),
            *NO_THROTTLE_FLOORS,
            "--bail",
            "30",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=out,
    )
    status_files = list(out.glob("status/*_status.json"))
    assert status_files, result.stdout + result.stderr
    status = json.loads(status_files[0].read_text())
    items = []
    for output in out.rglob("*.jsonl"):
        items += [json.loads(line) for line in output.read_text().splitlines()]
    return result, {e["url"]: e for e in status["urls"]}, items


def _items_of(items, url):
    return [i for i in items if i["store"] == url.removeprefix("http://")]


def _host(url):
    return url.removeprefix("http://")


def _check_listing_store(listed, store_hits):
    """Every distinct product once, in first-seen order, from the listings alone, in
    the homepage's language only."""
    assert [i["id_product"] for i in listed] == PRODUCT_IDS
    assert {(i["platform"], i["source"], i["currency"]) for i in listed} == {
        ("prestashop", "category_listing", "EUR")
    }
    assert not [i for i in listed if "add_to_cart_url" in i]
    requested = [
        f"{category}?page={page}&from-xhr"
        for category, pages in CATEGORIES.items()
        for page in range(1, len(pages) + 1)
    ]
    assert [store_hits.count(url) for url in requested] == [1] * len(requested)
    assert f"{HTML_CATEGORY}?page=1&from-xhr" in store_hits
    assert not [h for h in store_hits if h.endswith(".html")]
    assert "/1_fr_0_sitemap.xml" not in store_hits
    assert not [h for h in store_hits if h.startswith("/fr/")]


def _check_fallback(fallback, url):
    """Every listed product page read once, as a product_page item."""
    assert {(i["platform"], i["source"]) for i in fallback} == {("prestashop", "product_page")}
    assert sorted(i["html_url"] for i in fallback) == sorted(
        f"{url}{_product_path(i)}" for i in PRODUCT_IDS
    )


def test_cli_pages_listings_and_falls_back_to_product_pages(tmp_path, stores):
    started = {s: stores(s) for s in ("store", "no_json", "robots_xhr")}
    urls = {s: url for s, (url, _) in started.items()}
    hits = {s: log for s, (_, log) in started.items()}
    result, entries, items = _scrape(tmp_path / "all", list(urls.values()))

    actual = {
        s: tuple(entries[u][k] for k in ("code", "status", "items", "complete", "products_from"))
        for s, u in urls.items()
    }
    assert actual == {
        # Art answered HTML after the listings gave items: ok, but not complete
        "store": ("partial", "ok", len(PRODUCT_IDS), False, None),
        "no_json": ("ok", "ok", len(PRODUCT_IDS), True, "product pages"),
        "robots_xhr": ("ok", "ok", len(PRODUCT_IDS), True, "product pages"),
    }, result.stdout + result.stderr

    _check_listing_store(_items_of(items, urls["store"]), hits["store"])
    for scenario in ("no_json", "robots_xhr"):
        _check_fallback(_items_of(items, urls[scenario]), urls[scenario])
    # Listings answering HTML: the product pages are read after the third category
    assert len([h for h in hits["no_json"] if "from-xhr" in h]) == 3
    # Disallowed by robots.txt: no listing URL is requested at all
    assert not [h for h in hits["robots_xhr"] if "from-xhr" in h]

    output = " ".join(result.stdout.split())
    assert f"{_host(urls['no_json'])}: {len(PRODUCT_IDS)} items (from product pages)" in output
    assert f"{_host(urls['store'])}: {len(PRODUCT_IDS)} items" in output
    assert f"{_host(urls['store'])}: {len(PRODUCT_IDS)} items (from" not in output
    assert "not the category listings" not in output


def test_cli_says_one_store_read_product_pages(tmp_path, stores):
    url, _ = stores("no_json")
    result, entries, items = _scrape(tmp_path / "one", [url])
    assert entries[url]["items"] == len(PRODUCT_IDS), result.stdout + result.stderr
    assert entries[url]["hint"] == "products came from product pages, not the category listings"
    assert "Products came from product pages." in result.stdout
    assert {i["source"] for i in items} == {"product_page"}


def test_cli_finds_custom_route_and_homepage_only_categories(tmp_path, stores):
    started = {s: stores(s) for s in ("custom", "homepage")}
    urls = {s: url for s, (url, _) in started.items()}
    hits = {s: log for s, (_, log) in started.items()}
    result, entries, items = _scrape(tmp_path / "found", list(urls.values()))
    actual = {
        s: tuple(entries[u][k] for k in ("status", "items", "complete", "products_from"))
        for s, u in urls.items()
    }
    # Neither source shows every category was found
    assert actual == {
        "custom": ("ok", len(PRODUCT_IDS), False, None),
        "homepage": ("ok", len(PRODUCT_IDS), False, None),
    }, result.stdout + result.stderr
    for scenario, url in urls.items():
        listed = _items_of(items, url)
        assert [i["id_product"] for i in listed] == PRODUCT_IDS
        assert {i["source"] for i in listed} == {"category_listing"}
        assert not [h for h in hits[scenario] if h.endswith(".html")]
    # The custom routes' categories are found by their listing, in sitemap order
    assert [h for h in hits["custom"] if "from-xhr" in h] == [
        f"{category}?page={page}&from-xhr"
        for category, pages in CUSTOM_CATEGORIES.items()
        for page in range(1, len(pages) + 1)
    ]
    # The homepage's categories are paged before the sitemap is read
    homepage_hits = hits["homepage"]
    assert homepage_hits.index("/en/3-clothes?page=1&from-xhr") < homepage_hits.index(
        "/1_index_sitemap.xml"
    )
    assert not [h for h in homepage_hits if "index.php" in h]
