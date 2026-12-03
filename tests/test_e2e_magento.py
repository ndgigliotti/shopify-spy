"""End-to-end Magento tests: run the real CLI against local GraphQL servers.

Each server port plays one store scenario over GET ``/graphql?query=...``.
Run with: uv run pytest -m e2e
"""

import csv
import http.server
import json
import re
import threading
import urllib.parse

import pytest

from tests.test_e2e_diagnosis import _free_port, _run, _run_entries, _run_verbose

pytestmark = pytest.mark.e2e


def _price(value, regular=None):
    money = {
        "regular_price": {"value": value if regular is None else regular, "currency": "EUR"},
        "final_price": {"value": value, "currency": "EUR"},
    }
    return {"minimum_price": money, "maximum_price": money}


def _simple(i):
    return {
        "__typename": "SimpleProduct",
        "uid": f"S{i}",
        "sku": f"SIMPLE-{i}",
        "name": f"Simple {i}",
        "url_key": f"simple-{i}",
        "url_suffix": ".html",
        "stock_status": "IN_STOCK",
        "price_range": _price(10 + i),
        "media_gallery": [],
    }


def _variant(uid, sku, size, price, stock):
    return {
        "attributes": [{"code": "size", "label": size, "value_index": 1}],
        "product": {
            "uid": uid,
            "sku": sku,
            "stock_status": stock,
            "image": {"url": f"https://cdn.test/{sku}.jpg"},
            "price_range": {"minimum_price": _price(price, 50)["minimum_price"]},
        },
    }


CONFIGURABLE = {
    "__typename": "ConfigurableProduct",
    "uid": "C1",
    "sku": "TEE",
    "name": "Tee",
    "url_key": "tee",
    "url_suffix": ".html",
    "stock_status": "IN_STOCK",
    "price_range": _price(40, 50),
    "media_gallery": [],
    "configurable_options": [{"attribute_code": "size", "label": "Size", "values": []}],
    "variants": [
        _variant("C1-S", "TEE-S", "S", 40, "IN_STOCK"),
        _variant("C1-L", "TEE-L", "L", 50, "OUT_OF_STOCK"),
    ],
}
CATALOG = [_simple(i) for i in range(6)] + [CONFIGURABLE]
# Visible in the catalog only, so missing from the search listing
CATALOG_ONLY = [_simple(i) for i in range(6, 9)]
MAX_PAGE_SIZE = 3
PAGE_SLUGS = ["lamp", "shade"]
# Product pages: the fallback's source when the GraphQL query can't be used
PAGES = ("graphql_404_pages", "robots_query_strings_pages")


def _product_page(slug):
    node = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": slug.title(),
        "sku": slug.upper(),
        "offers": {"@type": "Offer", "price": "20.00", "priceCurrency": "EUR"},
    }
    script = f'<script type="application/ld+json">{json.dumps(node)}</script>'
    return f"<html><head>{script}</head><body></body></html>".encode()


class _Handler(http.server.BaseHTTPRequestHandler):
    scenario = ""

    def log_message(self, *args):
        pass

    def _send(self, status, body=b"", content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, data):
        self._send(status, json.dumps(data).encode())

    def do_GET(self):  # noqa: N802
        path, _, query = self.path.partition("?")
        s = self.scenario
        if path == "/robots.txt":
            if s == "robots_disallow":
                return self._send(200, b"User-agent: *\nDisallow: /graphql\n", "text/plain")
            if s in ("robots_query_strings", "robots_query_strings_pages"):
                return self._send(200, b"User-agent: *\nDisallow: /*?\n", "text/plain")
            return self._send(404)
        if s in PAGES and path != "/graphql":
            return self._product_pages(path)
        if path != "/graphql":
            return self._send(404)
        if s in ("graphql_404", "graphql_404_pages"):
            return self._send(404, b"<html>Not Found</html>", "text/html")
        if s == "graphql_503":
            return self._send(503, b"<html>Maintenance</html>", "text/html")
        if s == "errors_only":
            return self._json(200, {"errors": [{"message": "The GraphQL module is disabled"}]})
        self._products(urllib.parse.parse_qs(query).get("query", [""])[0])

    def _products(self, text):
        s = self.scenario
        size = int(re.search(r"pageSize: (\d+)", text).group(1))
        page = int(re.search(r"currentPage: (\d+)", text).group(1))
        if s == "page_size_3" and size > MAX_PAGE_SIZE:
            return self._json(
                200, {"errors": [{"message": f"Maximum pageSize is {MAX_PAGE_SIZE}"}]}
            )
        if s == "no_stock_module" and "stock_status" in text:
            message = 'Cannot query field "stock_status" on type "ProductInterface".'
            return self._json(200, {"errors": [{"message": message}]})
        catalog = CATALOG
        if s == "no_stock_module":
            catalog = [_without_stock(p) for p in CATALOG]
        if s == "catalog_only" and "filter: {}" in text:
            catalog = CATALOG + CATALOG_ONLY
        items = catalog[(page - 1) * size : page * size]
        self._json(200, {"data": {"products": {"total_count": len(catalog), "items": items}}})

    def _product_pages(self, path):
        host = f"http://{self.headers['Host']}"
        if path == "/sitemap.xml":
            locs = "".join(f"<url><loc>{host}/{slug}.html</loc></url>" for slug in PAGE_SLUGS)
            body = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locs}</urlset>'
            )
            return self._send(200, body.encode(), "application/xml")
        slug = path.strip("/").removesuffix(".html")
        if slug in PAGE_SLUGS:
            return self._send(200, _product_page(slug), "text/html")
        return self._send(404)


def _without_stock(product):
    product = {k: v for k, v in product.items() if k != "stock_status"}
    if "variants" in product:
        product["variants"] = [
            v | {"product": {k: x for k, x in v["product"].items() if k != "stock_status"}}
            for v in product["variants"]
        ]
    return product


@pytest.fixture
def stores():
    """Start one local Magento server per scenario; call with a scenario for its URL."""
    servers = []

    def start(scenario):
        handler = type(f"M_{scenario}", (_Handler,), {"scenario": scenario})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", _free_port()), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield start
    for server in servers:
        server.shutdown()


EXPECTED = {
    "ok": "ok",
    "page_size_3": "ok",
    "graphql_404": "404 Not Found",
    "graphql_503": "unavailable (5xx)",
    "robots_disallow": "blocked by robots.txt",
    "robots_query_strings": "blocked by robots.txt",
    "errors_only": "failed",
}


def test_magento_diagnosis(tmp_path, stores):
    urls = {scenario: stores(scenario) for scenario in EXPECTED}
    # Unthrottled, so a 404 store's product-page fallback (several sitemap requests,
    # each one start delay apart) finds nothing within the bail
    statuses = _run(tmp_path, list(urls.values()), "--platform", "magento", "--no-throttle")
    assert {scenario: statuses[url] for scenario, url in urls.items()} == EXPECTED
    [output] = tmp_path.rglob("*.jsonl")
    items = [json.loads(line) for line in output.read_text().splitlines()]
    port = urls["page_size_3"].rsplit(":", 1)[1]
    capped = sorted(i["uid"] for i in items if i["store"].endswith(f":{port}"))
    assert capped == sorted(p["uid"] for p in CATALOG)


def test_magento_fallbacks_and_listings(tmp_path, stores):
    scenarios = (*PAGES, "no_stock_module", "catalog_only")
    urls = {scenario: stores(scenario) for scenario in scenarios}
    # Unthrottled, so the 404 store's probes and sitemap reach a page within the bail
    entries = _run_entries(tmp_path, list(urls.values()), "--platform", "magento", "--no-throttle")
    assert {s: entries[urls[s]]["status"] for s in scenarios} == dict.fromkeys(scenarios, "ok")
    [output] = tmp_path.rglob("*.jsonl")
    items = {s: [] for s in scenarios}
    ports = {urllib.parse.urlsplit(url).port: s for s, url in urls.items()}
    for line in output.read_text().splitlines():
        item = json.loads(line)
        items[ports[int(item["store"].rsplit(":", 1)[1])]].append(item)

    # GraphQL 404, or a robots.txt rule against query strings: the product pages
    for scenario in PAGES:
        assert entries[urls[scenario]]["products_from"] == "product pages"
        assert {(i["platform"], i["source"]) for i in items[scenario]} == {
            ("magento", "product_page")
        }
        assert sorted(i["name"] for i in items[scenario]) == ["Lamp", "Shade"]

    # No inventory module: read without stock_status
    unstocked = items["no_stock_module"]
    assert sorted(i["uid"] for i in unstocked) == sorted(p["uid"] for p in CATALOG)
    assert not any("stock_status" in i for i in unstocked)
    assert entries[urls["no_stock_module"]]["complete"] is True

    # Catalog-only products come from the filter listing, each once
    listed = [i["uid"] for i in items["catalog_only"]]
    assert sorted(listed) == sorted(p["uid"] for p in CATALOG + CATALOG_ONLY)


def test_magento_query_string_rule_hint(tmp_path, stores):
    url = stores("robots_query_strings")
    host = urllib.parse.urlsplit(url).netloc
    result, status = _run_verbose(tmp_path, [url], "--platform", "magento")
    assert status["urls"][0]["status"] == "blocked by robots.txt"
    hint = "the store's robots.txt disallows URLs with query strings"
    assert f"{host}: {hint}" in result.stdout
    assert status["urls"][0]["hint"].startswith(hint)


def test_magento_variant_rows_in_csv(tmp_path, stores):
    url = stores("ok")
    statuses = _run(tmp_path, [url], "--platform", "magento", "--format", "csv")
    assert statuses[url] == "ok"
    [output] = tmp_path.rglob("*.csv")
    rows = list(csv.DictReader(output.open(newline="", encoding="utf-8")))
    assert len(rows) == 8
    assert [
        (r["variant_id"], r["variant_title"], r["sku"], r["price"], r["compare_at_price"])
        + (r["available"], r["html_url"])
        for r in rows
        if r["id"] == "C1"
    ] == [
        ("C1-S", "S", "TEE-S", "40", "50", "true", f"{url}/tee.html"),
        ("C1-L", "L", "TEE-L", "50", "", "false", f"{url}/tee.html"),
    ]
