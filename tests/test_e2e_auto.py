"""End-to-end platform detection: one ``--platform auto`` run over local stores of every
platform, each served by its own e2e suite's handler plus a homepage with its markers.

Run with: uv run pytest -m e2e
"""

import copy
import csv
import http.server
import json
import subprocess
import sys
import threading
import time
import urllib.parse

import pytest

from tests import test_e2e_bigcommerce as bigcommerce
from tests import test_e2e_diagnosis as diagnosis
from tests import test_e2e_generic as generic
from tests import test_e2e_magento as magento
from tests import test_e2e_prestashop as prestashop
from tests import test_e2e_squarespace as squarespace
from tests import test_e2e_wix as wix
from tests.test_e2e_diagnosis import NO_THROTTLE_FLOORS

pytestmark = pytest.mark.e2e

SHOPIFY_PRODUCTS = [
    {
        "id": i,
        "handle": f"p{i}",
        "title": f"P{i}",
        "variants": [{"id": 10 + i, "title": "Default Title", "price": "5.00", "sku": f"P{i}"}],
    }
    for i in range(2)
]


class _Shopify(http.server.BaseHTTPRequestHandler):
    hits: list

    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        self.hits.append(self.path)
        path, _, query = self.path.partition("?")
        if path != "/products.json":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        page = SHOPIFY_PRODUCTS if "page=1" in query.split("&") else []
        body = json.dumps({"products": page}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _with_homepage(base, html):
    """``base`` with its homepage replaced by ``html``."""

    class Handler(base):
        def do_GET(self):  # noqa: N802
            if urllib.parse.urlsplit(self.path).path != "/":
                return super().do_GET()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

    return Handler


# store: (handler class, its class attributes)
STORES = {
    "shopify": (_Shopify, {"hits": []}),
    "woocommerce": (
        _with_homepage(diagnosis._Handler, b'<html><body class="home woocommerce"></body></html>'),
        {"scenario": "woo_variations_ok", "hits": {}, "agents": [], "arrivals": []},
    ),
    "magento": (
        _with_homepage(
            magento._Handler, b"<html><body data-mage-init='{\"x\": {}}'></body></html>"
        ),
        {"scenario": "ok"},
    ),
    # Its homepage already carries the Stencil platform meta and the Storefront token
    "bigcommerce": (
        bigcommerce._Handler,
        {
            "scenario": "ok",
            "state": {"token": bigcommerce.TOKEN, "homepages": 0, "unauthorized": 0},
        },
    ),
    # The Stencil platform meta without a Storefront token: read as generic
    "bigcommerce_no_token": (
        _with_homepage(
            generic._Handler,
            b'<html><head><meta name="platform" content="bigcommerce.stencil"></head></html>',
        ),
        {"scenario": "xmlsitemap_php", "hits": []},
    ),
    "squarespace": (
        _with_homepage(
            squarespace._Handler,
            b'<html><link href="https://static1.squarespace.com/static/x.css"></html>',
        ),
        {"scenario": "store", "hits": []},
    ),
    # Its homepage already carries the var prestashop marker
    "prestashop": (prestashop._Handler, {"scenario": "store", "hits": []}),
    # Its homepage already loads Wix's static.parastorage.com assets
    "wix": (wix._Handler, {"scenario": "ok", "state": wix.new_state()}),
    # A refused homepage and a 404 /products.json: the token probe confirms Wix
    "wix_probed": (wix._Handler, {"scenario": "homepage_403", "state": wix.new_state()}),
    # No markers on its 404 homepage and no confirming probe: read as generic
    "unmarked": (generic._Handler, {"scenario": "sitemap_xml", "hits": []}),
}
EXPECTED = {
    # store: (status, platform, detection, items)
    "shopify": ("ok", "shopify", "detected", 2),
    "woocommerce": ("ok", "woocommerce", "detected", 1),
    "magento": ("ok", "magento", "detected", len(magento.CATALOG)),
    "bigcommerce": ("ok", "bigcommerce", "detected", len(bigcommerce.CATALOG)),
    "bigcommerce_no_token": ("ok", "generic", "detected", 2),
    "squarespace": ("ok", "squarespace", "detected", len(squarespace.SLUGS)),
    "prestashop": ("ok", "prestashop", "detected", len(prestashop.PRODUCT_IDS)),
    "wix": ("ok", "wix", "detected", len(wix.CATALOG)),
    "wix_probed": ("ok", "wix", "detected", len(wix.CATALOG)),
    "unmarked": ("ok", "generic", "not_detected", 2),
}


@pytest.fixture
def stores():
    """Start every store in ``STORES``; yield {store: url} and {store: handler class}."""
    servers = []
    urls = {}
    for name, (base, attrs) in STORES.items():
        # Fresh copies, so each test's servers count their own requests
        attrs = copy.deepcopy(attrs)
        handler = type(f"A_{name}", (base,), attrs)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        urls[name] = f"http://127.0.0.1:{server.server_address[1]}"
    yield urls, {name: s.RequestHandlerClass for name, s in zip(STORES, servers)}
    for server in servers:
        server.shutdown()


def _scrape(out, urls, *options):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "shopify_spy.cli",
            "scrape",
            *urls,
            "--platform",
            "auto",
            "--output",
            str(out),
            *NO_THROTTLE_FLOORS,
            "--bail",
            "30",
            "--quiet",
            *options,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=out,
    )
    status_files = list(out.glob("status/*_status.json"))
    assert status_files, result.stdout + result.stderr
    return result, json.loads(status_files[0].read_text())


def _actual(status, urls):
    entries = {e["url"]: e for e in status["urls"]}
    return {
        name: tuple(entries[url][k] for k in ("status", "platform", "detection", "items"))
        for name, url in urls.items()
    }


def _store_of(item_store, urls):
    [name] = [n for n, url in urls.items() if url.removeprefix("http://") == item_store]
    return name


def test_auto_reads_each_store_with_its_platform(tmp_path, stores):
    stores, handlers = stores
    result, status = _scrape(tmp_path, list(stores.values()))
    assert _actual(status, stores) == EXPECTED, result.stderr
    hints = {e["url"]: e["hint"] for e in status["urls"]}
    assert hints[stores["bigcommerce_no_token"]] == (
        "BigCommerce detected, but the homepage exposes no Storefront API token; "
        "read as a generic store"
    )

    items = []
    for output in tmp_path.rglob("*.jsonl"):
        items += [json.loads(line) for line in output.read_text().splitlines()]
    platforms: dict = {}
    for item in items:
        platforms.setdefault(_store_of(item["store"], stores), set()).add(item["platform"])
    assert platforms == {name: {platform} for name, (_, platform, _, _) in EXPECTED.items()}

    # Detection's /products.json request is the bulk pass's page 1, and no homepage
    shopify_hits = handlers["shopify"].hits
    assert shopify_hits.count("/products.json?limit=250&page=1") == 1
    assert "/" not in shopify_hits
    # BigCommerce's Storefront token comes from detection's homepage request
    assert handlers["bigcommerce"].state["homepages"] == 1
    # One marker each settles detection, so no store gets an endpoint probe
    for name in ("squarespace", "prestashop"):
        assert not [h for h in handlers[name].hits if h.startswith(("/wp-json/", "/graphql"))]
    # The adapter reuses detection's homepage
    assert handlers["prestashop"].hits.count("/") == 1
    assert handlers["wix"].state["tokens"] == 1
    # The probe's token request, then the adapter's own
    assert handlers["wix_probed"].state["tokens"] == 2
    assert {
        (i["platform"], i["source"]) for i in items if "wix" in _store_of(i["store"], stores)
    } == {("wix", "catalog_api")}


def test_auto_csv_writes_unified_rows(tmp_path, stores):
    stores, _ = stores
    result, status = _scrape(tmp_path, list(stores.values()), "--format", "csv")
    assert _actual(status, stores) == EXPECTED, result.stderr

    rows = []
    for output in tmp_path.rglob("*.csv"):
        rows += list(csv.DictReader(output.open(newline="", encoding="utf-8")))
    by_store: dict = {}
    for row in rows:
        by_store.setdefault(_store_of(row["store"], stores), set()).add(row["platform"])
    assert by_store == {name: {platform} for name, (_, platform, _, _) in EXPECTED.items()}
    # One header across every platform: the unified schema
    headers = set()
    for output in tmp_path.rglob("*.csv"):
        with output.open(newline="", encoding="utf-8") as f:
            headers.add(tuple(next(csv.reader(f))))
    assert len(headers) == 1
    assert {r["html_url"] for r in rows if _store_of(r["store"], stores) == "shopify"} == {
        f"{stores['shopify']}/products/p{i}" for i in range(2)
    }


HANG_BAIL = 2


class _WooHang(http.server.BaseHTTPRequestHandler):
    """A WooCommerce homepage, a 404 for robots.txt and /products.json, and no answer to
    anything else, so the Store API scrape that detection picks finds nothing."""

    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        if path == "/":
            body = b'<html><body class="home woocommerce"></body></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
        elif path in ("/robots.txt", "/products.json"):
            body = b""
            self.send_response(404)
        else:
            time.sleep(HANG_BAIL * 4)
            return
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_timed_out_auto_store_has_detection_and_its_hint(tmp_path):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _WooHang)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        result, status = _scrape(tmp_path, [url], "--bail", str(HANG_BAIL), "--no-throttle")
    finally:
        server.shutdown()
    [entry] = status["urls"]
    assert (entry["status"], entry["platform"], entry["detection"], entry["finish_reason"]) == (
        "timed out",
        "woocommerce",
        "detected",
        "bail",
    ), result.stderr
    seconds = entry["detection_seconds"]
    assert isinstance(seconds, float)
    assert 0 <= seconds < HANG_BAIL
    assert entry["hint"] == (
        f"platform detection chose WooCommerce in {seconds:.1f}s, then scraping found no "
        "item within bail; raise bail, or name the store's platform to skip detection"
    )
