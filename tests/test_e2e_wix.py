"""End-to-end wix platform: the real CLI against local Wix-like sites, each serving
visitor tokens and the storefront catalog API, plus sitemaps and product pages for
the fallback.

Run with: uv run pytest -m e2e
"""

import csv
import http.server
import json
import threading
import urllib.parse

import pytest

from shopify_spy._wix import API_PATH, PAGE_SIZE, STORES_APP_ID, TOKENS_PATH
from tests.flow_support import product_page, sitemapindex, urlset, wix_page, wix_product
from tests.test_e2e_diagnosis import _free_port, _run_entries

pytestmark = pytest.mark.e2e

TEE = wix_product(
    0,
    name="Tee",
    urlPart="tee",
    options=[
        {"id": "opt-size", "title": "Size", "selections": [{"id": 1, "value": "S"}]},
        {"id": "opt-color", "title": "Color", "selections": [{"id": 2, "value": "Red"}]},
    ],
    productItems=[
        {
            "id": "tee-s-red",
            "optionsSelections": [2, 1],
            "sku": "TEE-S-RED",
            "price": 12.0,
            "comparePrice": 15.0,
            "inventory": {"status": "in_stock", "quantity": 4},
        },
    ],
)
# One more than a page, so a full read takes two catalog requests
CATALOG = [TEE] + [wix_product(i) for i in range(1, PAGE_SIZE + 1)]
SLUGS = ["tee", "mug", "cap"]
HOMEPAGE = b'<html><link href="https://static.parastorage.com/services/x.css"></html>'


def _product_node(slug, host):
    return {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": slug.title(),
        "url": f"http://{host}/product-page/{slug}",
        "offers": {"@type": "Offer", "price": "20.00", "priceCurrency": "USD"},
    }


class _Handler(http.server.BaseHTTPRequestHandler):
    """One Wix site. ``state`` counts token requests and records each catalog
    request's (instance, offset); every token request hands out a new instance."""

    scenario = ""
    state: dict = {}

    def log_message(self, *args):
        pass

    def _send(self, status, body=b"", headers=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        for name, value in {"Content-Type": "text/html", **(headers or {})}.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, data):
        self._send(status, json.dumps(data), {"Content-Type": "application/json"})

    def do_GET(self):  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        host = self.headers.get("Host", "")
        s = self.scenario
        if path == "/":
            if s == "homepage_403":
                return self._send(403, b"<html>Forbidden</html>")
            return self._send(200, HOMEPAGE)
        if path == TOKENS_PATH:
            return self._tokens()
        if path == "/sitemap.xml":
            return self._send(
                *sitemapindex(
                    f"http://{host}/pages-sitemap.xml", f"http://{host}/store-products-sitemap.xml"
                )
            )
        if path == "/pages-sitemap.xml":
            return self._send(*urlset(f"http://{host}/about", f"http://{host}/shop"))
        if path == "/store-products-sitemap.xml":
            return self._send(*urlset(*(f"http://{host}/product-page/{s}" for s in SLUGS)))
        if path.startswith("/product-page/"):
            slug = path.removeprefix("/product-page/")
            return self._send(*product_page(_product_node(slug, host)))
        if path in ("/about", "/shop"):
            return self._send(200, b"<html></html>")
        return self._send(404)

    def _tokens(self):
        self.state["tokens"] += 1
        self.state["instance"] = f"test-instance-{self.state['tokens']}"
        apps = {"test-other-app": {"instance": "test-other-instance"}}
        if self.scenario != "no_stores_app":
            apps[STORES_APP_ID] = {"instance": self.state["instance"]}
        self._json(200, {"apps": apps, "metaSiteId": "test-site"})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path != API_PATH:
            return self._send(404)
        instance = self.headers.get("Authorization")
        offset, limit = body["variables"]["offset"], body["variables"]["limit"]
        self.state["posts"].append((instance, offset, limit, body.get("source")))
        if self.scenario == "api_fails":
            return self._json(200, {"errors": [{"message": "Cannot query field 'catalog'"}]})
        if instance != self.state["instance"]:
            return self._json(401, {"errors": [{"message": "token expired"}]})
        if self.scenario == "token_expires" and offset > 0 and self.state["tokens"] == 1:
            # The first instance expires after page 1
            self.state["instance"] = None
            return self._json(401, {"errors": [{"message": "token expired"}]})
        self._json(200, wix_page(CATALOG[offset : offset + limit], len(CATALOG)))


def new_state():
    return {"tokens": 0, "instance": None, "posts": []}


@pytest.fixture
def stores():
    """Start one local Wix site per scenario; call with a scenario for its URL.
    ``stores.state[scenario]`` holds the site's counters."""
    servers = []

    def start(scenario):
        state = new_state()
        handler = type(f"W_{scenario}", (_Handler,), {"scenario": scenario, "state": state})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", _free_port()), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        start.state[scenario] = state
        return f"http://127.0.0.1:{server.server_address[1]}"

    start.state = {}
    yield start
    for server in servers:
        server.shutdown()


EXPECTED = {
    # scenario: (status, items)
    "ok": ("ok", len(CATALOG)),
    "no_stores_app": ("failed", 0),
    "token_expires": ("ok", len(CATALOG)),
    "api_fails": ("ok", len(SLUGS)),
}


def _items_by_store(tmp_path, urls):
    [output] = tmp_path.rglob("*.jsonl")
    items = [json.loads(line) for line in output.read_text().splitlines()]
    by_store = {scenario: [] for scenario in urls}
    for item in items:
        [scenario] = [s for s, u in urls.items() if u.removeprefix("http://") == item["store"]]
        by_store[scenario].append(item)
    return by_store


def test_wix_diagnosis(tmp_path, stores):
    urls = {scenario: stores(scenario) for scenario in EXPECTED}
    entries = _run_entries(tmp_path, list(urls.values()), "--platform", "wix")
    actual = {s: (entries[u]["status"], entries[u]["items"]) for s, u in urls.items()}
    assert actual == EXPECTED
    items = _items_by_store(tmp_path, urls)
    state = stores.state

    # Two pages of 100, each with the Stores instance and the storefront client source
    ok = state["ok"]
    assert ok["tokens"] == 1
    assert ok["posts"] == [
        ("test-instance-1", 0, PAGE_SIZE, "WixStoresWebClient"),
        ("test-instance-1", PAGE_SIZE, PAGE_SIZE, "WixStoresWebClient"),
    ]
    assert {(i["platform"], i["source"]) for i in items["ok"]} == {("wix", "catalog_api")}
    assert sorted(i["id"] for i in items["ok"]) == sorted(p["id"] for p in CATALOG)
    assert entries[urls["ok"]]["complete"] is True

    # No Stores app: an error, and no catalog request
    assert entries[urls["no_stores_app"]]["code"] == "error"
    assert state["no_stores_app"]["posts"] == []

    # Page 2's 401 fetches a new token once and retries that page with it
    expired = state["token_expires"]
    assert expired["tokens"] == 2
    assert [(i, o) for i, o, _, _ in expired["posts"]] == [
        ("test-instance-1", 0),
        ("test-instance-1", PAGE_SIZE),
        ("test-instance-2", PAGE_SIZE),
    ]
    assert sorted(i["id"] for i in items["token_expires"]) == sorted(p["id"] for p in CATALOG)

    # GraphQL errors on page 1: the product pages the products sitemap lists
    failed = items["api_fails"]
    assert len(state["api_fails"]["posts"]) == 1
    assert {(i["platform"], i["source"]) for i in failed} == {("wix", "product_page")}
    assert sorted(i["name"] for i in failed) == sorted(s.title() for s in SLUGS)
    assert entries[urls["api_fails"]]["products_from"] == "product pages"


def test_wix_variant_rows_in_csv(tmp_path, stores):
    url = stores("ok")
    entries = _run_entries(tmp_path, [url], "--platform", "wix", "--format", "csv")
    assert entries[url]["status"] == "ok"
    [output] = tmp_path.rglob("*.csv")
    rows = list(csv.DictReader(output.open(newline="", encoding="utf-8")))
    assert len(rows) == len(CATALOG)
    [tee] = [r for r in rows if r["handle"] == "tee"]
    assert (tee["platform"], tee["source"], tee["title"]) == ("wix", "catalog_api", "Tee")
    assert (tee["variant_id"], tee["sku"], tee["variant_title"]) == (
        "tee-s-red",
        "TEE-S-RED",
        "S / Red",
    )
    assert (tee["option1"], tee["option2"], tee["options"]) == ("S", "Red", "Size, Color")
    assert (tee["price"], tee["compare_at_price"], tee["available"]) == ("12.0", "15.0", "true")
    assert tee["html_url"] == f"{url}/product-page/tee"
    assert tee["image_url"] == "https://static.wixstatic.com/media/image-0.jpg"
