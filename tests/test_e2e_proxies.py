"""End-to-end proxy lists (#156): the real CLI with --proxy-file against local stores
and local proxies that refuse credentials, refuse the store, add a header, record
gateway session ids or never answer.

Run with: uv run pytest -m e2e
"""

import base64
import http.server
import json
import os
import re
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse

import pytest

from tests.test_e2e_diagnosis import _ForwardingProxy
from tests.test_e2e_generic import _html, _simple, _urlset

pytestmark = pytest.mark.e2e

BAIL = 4
PASSWORD = "s3cretpw"
# A gateway username whose {session} is replaced per store
USERNAME = "acct7731-session-{session}"
SESSION_ID = re.compile(r"acct7731-session-([a-z0-9]{8}):")
HINT_407 = "the proxy refused its credentials (407); check the proxy URL"
PRODUCT_PAGES = 6
# Request starts at the store under --min-delay 0.3, less timer and thread jitter
MIN_GAP = 0.3 - 0.01


class _Store(http.server.BaseHTTPRequestHandler):
    """A local store. ``scenario`` picks how it answers; every request's path and
    monotonic arrival time is recorded."""

    scenario = ""
    arrivals: list

    def log_message(self, *args):
        pass

    def _send(self, status, body=b"", content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self.arrivals.append((self.path, time.monotonic()))
        path = urllib.parse.urlsplit(self.path).path
        if self.scenario == "forbid_first" and len(self.arrivals) == 1:
            return self._send(403)
        if path == "/robots.txt":
            return self._send(404)
        if self.scenario == "generic":
            return self._generic(path)
        if path != "/products.json":
            return self._send(404)
        query = urllib.parse.urlsplit(self.path).query.split("&")
        # Page 1 has products, so the adapter asks for page 2, which is empty
        count = 250 if self.scenario == "paged" else 1
        page = [{"id": i, "handle": f"p{i}", "title": f"P{i}"} for i in range(count)]
        return self._send(200, json.dumps({"products": page if "page=1" in query else []}).encode())

    def _generic(self, path):
        host = self.headers.get("Host", "")
        if path == "/sitemap.xml":
            pages = [f"/products/item-{i}" for i in range(PRODUCT_PAGES)]
            return self._send(200, _urlset(host, pages), "application/xml")
        if path.startswith("/products/"):
            # The store refuses the exit that proxy A's header marks
            if self.headers.get("X-Exit") == "a":
                return self._send(403, b"Forbidden", "text/html")
            return self._send(
                200, _html(_simple(path.removeprefix("/products/"), host)), "text/html"
            )
        return self._send(404)


@pytest.fixture
def stores():
    """Start a local store; returns (url, arrivals)."""
    servers = []

    def start(scenario="shopify"):
        handler = type(f"S_{scenario}", (_Store,), {"scenario": scenario, "arrivals": []})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}", handler.arrivals

    yield start
    for server in servers:
        server.shutdown()


class _Proxy(_ForwardingProxy):
    """A forwarding proxy that may instead answer 407 or 403 itself, or tag what it
    forwards with ``X-Exit: a``; ``seen`` records (target port, path,
    Proxy-Authorization) of every request it gets."""

    mode = "forward"
    seen: list

    def do_GET(self):  # noqa: N802
        target = urllib.parse.urlsplit(self.path)
        self.seen.append((target.port, target.path, self.headers.get("Proxy-Authorization")))
        if self.mode in ("407", "403", "429"):
            self.send_response(int(self.mode))
            if self.mode == "407":
                self.send_header("Proxy-Authenticate", 'Basic realm="proxy"')
            if self.mode == "429":
                self.send_header("Retry-After", "0")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.mode == "tag":
            self.headers["X-Exit"] = "a"
        super().do_GET()


@pytest.fixture
def proxies():
    """Start a local proxy in a mode; returns (port, seen)."""
    servers = []

    def start(mode="forward"):
        handler = type(f"P_{mode}", (_Proxy,), {"mode": mode, "records": [], "seen": []})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1], handler.seen

    yield start
    for server in servers:
        server.shutdown()


@pytest.fixture
def closed_port():
    """A port bound but never listened on, so connections are refused and no other
    xdist worker's server can take it during the test."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield sock.getsockname()[1]


class _Stalled(socketserver.StreamRequestHandler):
    """Reads a request's first line, then holds the connection without answering."""

    requests: list
    stop: threading.Event

    def handle(self):
        self.requests.append(self.rfile.readline().decode().strip())
        self.stop.wait()


@pytest.fixture
def stalled_proxy():
    """A proxy that accepts connections and reads requests but never answers; returns
    (port, request lines)."""
    handler = type("Stalled", (_Stalled,), {"requests": [], "stop": threading.Event()})
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], handler.requests
    handler.stop.set()
    server.shutdown()
    server.server_close()


def _proxy_line(port, user=None):
    userinfo = f"{user or 'u'}:{PASSWORD}@"
    return f"http://{userinfo}127.0.0.1:{port}"


def _scrape(tmp_path, urls, lines, *args, bail=BAIL, min_delay=0):
    """Run the CLI at DEBUG with a proxy file; returns (process, entries by URL, log)."""
    proxy_file = tmp_path / "proxies.txt"
    proxy_file.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "shopify_spy.cli",
            "scrape",
            *urls,
            "--output",
            str(tmp_path / "out"),
            "--proxy-file",
            str(proxy_file),
            "--bail",
            str(bail),
            "--min-delay",
            str(min_delay),
            "--image-delay",
            "0",
            "--verbose",
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=tmp_path,
        env={**os.environ, "XDG_STATE_HOME": str(tmp_path / "state")},
    )
    status_files = list((tmp_path / "out").glob("status/*_status.json"))
    assert status_files, result.stdout + result.stderr
    status_text = status_files[0].read_text()
    status = json.loads(status_text)
    log_text = open(status["log_file"], encoding="utf-8").read()
    texts = (result.stdout, result.stderr, status_text, log_text)
    return texts, {e["url"]: e for e in status["urls"]}, log_text


def _proxy_fields(entry):
    return {k: entry[k] for k in ("status", "proxy_line", "proxy_changes", "identity_changes")}


def _gaps(arrivals):
    times = sorted(t for _, t in arrivals)
    return [b - a for a, b in zip(times, times[1:], strict=False)]


def _session_ids(seen, port):
    """The {session} ids a store's requests carried at a proxy, in order."""
    ids = []
    for target_port, _, auth in seen:
        if target_port == port and auth:
            decoded = base64.b64decode(auth.removeprefix("Basic ")).decode()
            ids.append(SESSION_ID.match(decoded).group(1))
    return ids


def _port(url):
    return int(url.rsplit(":", 1)[1])


def test_407_proxy_is_benched_for_the_next(tmp_path, stores, proxies):
    """(a) A proxy that refuses its credentials is benched; the store ends ok on the
    next line and the password is never shown."""
    url, _ = stores()
    refusing, _ = proxies("407")
    forwarding, seen = proxies()
    texts, entries, _ = _scrape(
        tmp_path, [url], [_proxy_line(refusing), _proxy_line(forwarding)], "--platform", "shopify"
    )
    assert _proxy_fields(entries[url]) == {
        "status": "ok",
        "proxy_line": 2,
        "proxy_changes": 1,
        "identity_changes": 0,
    }
    assert entries[url]["proxy"] == f"http://127.0.0.1:{forwarding}"
    assert seen
    for text in texts:
        assert PASSWORD not in text


def test_proxy_refused_by_the_store_switches_proxy_and_profile(tmp_path, stores, proxies):
    """(b) A 403 through the first proxy moves the store to the next proxy and switches
    its browser profile in the same step."""
    url, _ = stores()
    refused, _ = proxies("403")
    forwarding, _ = proxies()
    _, entries, log_text = _scrape(
        tmp_path, [url], [_proxy_line(refused), _proxy_line(forwarding)], "--platform", "shopify"
    )
    assert _proxy_fields(entries[url]) == {
        "status": "ok",
        "proxy_line": 2,
        "proxy_changes": 1,
        "identity_changes": 1,
    }
    assert (
        f"Switching proxy for 127.0.0.1: line 1 -> line 2 (http://127.0.0.1:{forwarding})"
        in log_text
    )
    assert "Switching browser profile for 127.0.0.1: " in log_text


def test_proxy_rate_limited_by_the_store_switches_proxy_only(tmp_path, stores, proxies):
    """(b2) A 429 through the first proxy moves the store to the next proxy and keeps
    its browser profile: a rate limit is counted per address."""
    url, _ = stores()
    limited, _ = proxies("429")
    forwarding, _ = proxies()
    # The 429 slows the store's host for a few seconds, which mustn't trip the bail
    _, entries, log_text = _scrape(
        tmp_path,
        [url],
        [_proxy_line(limited), _proxy_line(forwarding)],
        "--platform",
        "shopify",
        bail=20,
    )
    assert _proxy_fields(entries[url]) == {
        "status": "ok",
        "proxy_line": 2,
        "proxy_changes": 1,
        "identity_changes": 0,
    }
    assert (
        f"Switching proxy for 127.0.0.1: line 1 -> line 2 (http://127.0.0.1:{forwarding})"
        in log_text
    )
    assert "Switching browser profile" not in log_text


def test_closed_port_is_benched_for_the_next(tmp_path, stores, proxies, closed_port):
    """(c) A proxy nobody listens on is benched; the store ends ok on the next line."""
    url, _ = stores()
    forwarding, _ = proxies()
    _, entries, _ = _scrape(
        tmp_path,
        [url],
        [_proxy_line(closed_port), _proxy_line(forwarding)],
        "--platform",
        "shopify",
    )
    assert entries[url]["status"] == "ok"
    assert entries[url]["proxy_line"] == 2


def test_every_proxy_407_ends_no_response(tmp_path, stores, proxies):
    """(d) With every line benched for a 407 the store ends with the 407 hint, and the
    store itself is never reached."""
    url, arrivals = stores()
    first, _ = proxies("407")
    second, _ = proxies("407")
    texts, entries, _ = _scrape(
        tmp_path, [url], [_proxy_line(first), _proxy_line(second)], "--platform", "shopify"
    )
    assert entries[url]["status"] == "no response"
    assert entries[url]["hint"] == HINT_407
    assert arrivals == []
    for text in texts:
        assert PASSWORD not in text


def test_pacing_holds_after_a_switch(tmp_path, stores, proxies):
    """(e) After a proxy switch the store still sees its requests --min-delay apart."""
    url, arrivals = stores("paged")
    refused, _ = proxies("403")
    forwarding, _ = proxies()
    _, entries, _ = _scrape(
        tmp_path,
        [url],
        [_proxy_line(refused), _proxy_line(forwarding)],
        "--platform",
        "shopify",
        min_delay=0.3,
    )
    assert entries[url]["status"] == "ok"
    assert entries[url]["proxy_changes"] == 1
    assert len(arrivals) >= 3
    assert min(_gaps(arrivals)) >= MIN_GAP


def test_session_ids_stay_off_every_output(tmp_path, stores, proxies, closed_port):
    """(f) Each store sends its own {session} id, a 403 puts a new id on the wire, and
    neither the ids nor the username appear in any output, the closed port's
    connection error included."""
    benched_url, _ = stores()
    refusing_url, refusing_arrivals = stores("forbid_first")
    recording, seen = proxies()
    lines = [_proxy_line(closed_port, USERNAME), _proxy_line(recording, USERNAME)]
    texts, entries, log_text = _scrape(
        tmp_path, [benched_url, refusing_url], lines, "--platform", "shopify"
    )
    # The first store is assigned the closed port and moves to line 2 when it's benched;
    # the second starts on line 2 and gets a fresh session there after its 403
    assert _proxy_fields(entries[benched_url]) == {
        "status": "ok",
        "proxy_line": 2,
        "proxy_changes": 1,
        "identity_changes": 0,
    }
    assert _proxy_fields(entries[refusing_url]) == {
        "status": "ok",
        "proxy_line": 2,
        "proxy_changes": 1,
        "identity_changes": 1,
    }
    assert "Switching proxy session for 127.0.0.1 on line 2" in log_text

    benched_ids = _session_ids(seen, _port(benched_url))
    refusing_ids = _session_ids(seen, _port(refusing_url))
    assert benched_ids
    assert set(benched_ids).isdisjoint(refusing_ids)
    # The refused request and the next one through the proxy carry different ids
    assert refusing_arrivals[0][0] == "/robots.txt"
    assert len(refusing_ids) >= 2
    assert refusing_ids[1] != refusing_ids[0]

    for text in texts:
        assert "acct7731" not in text
        assert PASSWORD not in text
        for session_id in {*benched_ids, *refusing_ids}:
            assert session_id not in text


def test_pacing_holds_across_two_proxies(tmp_path, stores, proxies):
    """(g) Product pages refused through proxy A are read through B, and the store sees
    every request, through either proxy, --min-delay apart."""
    url, arrivals = stores("generic")
    tagging, tagged = proxies("tag")
    forwarding, forwarded = proxies()
    _, entries, _ = _scrape(
        tmp_path,
        [url],
        [_proxy_line(tagging), _proxy_line(forwarding)],
        "--platform",
        "generic",
        min_delay=0.3,
    )
    assert _proxy_fields(entries[url]) == {
        "status": "ok",
        "proxy_line": 2,
        "proxy_changes": 1,
        "identity_changes": 1,
    }
    assert entries[url]["items"] == PRODUCT_PAGES
    assert any(path.startswith("/products/") for _, path, _ in tagged)
    assert any(path.startswith("/products/") for _, path, _ in forwarded)
    assert min(_gaps(arrivals)) >= MIN_GAP


def test_stalled_proxy_is_benched_under_bail(tmp_path, stores, proxies, stalled_proxy):
    """(h) A proxy that never answers is benched after two stores bail on it, long before
    the default timeout; the store assigned to it next goes straight to line 2."""
    stalled, stalled_requests = stalled_proxy
    forwarding, _ = proxies()
    urls = [stores()[0] for _ in range(5)]
    _, entries, log_text = _scrape(
        tmp_path,
        urls,
        [_proxy_line(stalled), _proxy_line(forwarding)],
        "--platform",
        "shopify",
        "--max-stores",
        "1",
        bail=2,
    )
    statuses = [(entries[u]["status"], entries[u]["proxy_line"]) for u in urls]
    assert statuses[1] == statuses[3] == statuses[4] == ("ok", 2)
    assert statuses[0][0] == statuses[2][0] == "timed out"
    assert entries[urls[4]]["proxy_changes"] == 0
    assert len(re.findall(r"Benched the proxy on line \d+", log_text)) == 1
    assert "Benched the proxy on line 1 " in log_text
    assert stalled_requests
    assert not any(f":{_port(urls[4])}/" in line for line in stalled_requests)
