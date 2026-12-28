"""Tests for the CLI (shopify_spy.cli), ported from the Scrapy-era test_cli.py.

Those tests mocked Scrapy's CrawlerProcess and faked its stats. These drive real
scrapes through FakeFetcher routes, so every diagnosis comes from the library's own
accounting. Plan references (§, D) are to .context/httpx-library-rewrite.md.
"""

import asyncio
import csv
import dataclasses
import io
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pytest
from rich.console import Console

import shopify_spy._config as config_module
import shopify_spy._runner as engine
import shopify_spy._xlsx as xlsx_module
from shopify_spy import cli as cli_module
from shopify_spy._bigcommerce import NO_TOKEN_NOTE
from shopify_spy._config import Config, Platform, load_config, validate_config
from shopify_spy._fetch import FakeFetcher, FetchConnectionError, FetchTLSError, Seq
from shopify_spy._flatten import COLUMNS
from shopify_spy._generic import SITEMAP_PATHS
from shopify_spy._results import StoreResult, StoreStatus, run_finish_reason
from shopify_spy._utils import is_valid_url
from shopify_spy.cli import app, apply_cli_overrides, get_urls, summary_hints

from .conftest import runner, strip_ansi
from .flow_support import bc_token, bigcommerce_api, magento_url, product_page
from .test_prestashop_flow import overlapping as ps_overlapping
from .test_prestashop_flow import store as ps_store
from .test_xlsx import read_rows

DISALLOW_ALL = "User-agent: *\nDisallow: /\n"


# --- Route builders ---


def products_url(host: str, page: int = 1) -> str:
    return f"https://{host}/products.json?limit=250&page={page}"


def sitemap_url(host: str) -> str:
    return f"https://{host}/sitemap.xml"


def wc_url(host: str, page: int = 1) -> str:
    return (
        f"https://{host}/wp-json/wc/store/v1/products?per_page=100&page={page}&orderby=id&order=asc"
    )


def bulk(n: int, start: int = 0) -> dict:
    return {
        "products": [
            {"id": i, "handle": f"p{i}", "title": f"Product {i}"} for i in range(start, start + n)
        ]
    }


def urlset(*locs: str) -> tuple:
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<url><loc>{loc}</loc></url>" for loc in locs)
        + "</urlset>"
    )
    return (200, body, {"content-type": "application/xml"})


async def hang(request):
    await asyncio.sleep(60)


def shop(host: str, n: int) -> dict:
    """A Shopify store whose bulk endpoint returns n products on one page, then an
    empty page 2."""
    return {products_url(host): bulk(n), products_url(host, 2): bulk(0)}


def forbidden(host: str) -> dict:
    """A store that answers 403 to everything it is asked."""
    return {products_url(host): (403, ""), sitemap_url(host): (403, "")}


def unreachable(host: str, exc: Exception | None = None) -> dict:
    """A store whose connections fail (robots.txt included)."""
    exc = exc or FetchConnectionError("connection refused")
    return {
        f"https://{host}/robots.txt": exc,
        products_url(host): exc,
        sitemap_url(host): exc,
    }


def broken(host: str) -> dict:
    """A store whose request handling raises an unexpected exception."""

    def boom(request):
        raise RuntimeError("boom")

    return {products_url(host): boom}


def empty(host: str) -> dict:
    """A store that answers but has nothing to scrape."""
    return {products_url(host): {"products": []}, sitemap_url(host): urlset()}


# --- Harness ---


@dataclass
class Run:
    result: object
    out: Path
    log_dir: Path
    fetchers: list = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return self.result.exit_code

    @property
    def stdout(self) -> str:
        return strip_ansi(self.result.stdout)

    @property
    def stderr(self) -> str:
        return strip_ansi(self.result.stderr)

    @property
    def requests(self) -> list[str]:
        return [r.url for f in self.fetchers for r in f.requests]

    def status(self) -> dict:
        files = list(self.out.glob("status/*_status.json"))
        assert len(files) == 1, files
        return json.loads(files[0].read_text())

    def data_files(self) -> list[Path]:
        return list(self.out.glob("data/*"))

    def items(self) -> list[dict]:
        (path,) = self.data_files()
        return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    # No ambient config files
    monkeypatch.setattr(config_module, "CONFIG_SEARCH_PATHS", [])
    # Wide consoles so hints aren't wrapped mid-phrase
    monkeypatch.setattr(cli_module, "console", Console(width=300))
    monkeypatch.setattr(cli_module, "err_console", Console(stderr=True, width=300))
    # No retry backoff sleeps (D5); retry counts are unchanged
    original = engine.retry_policy_for
    monkeypatch.setattr(
        engine,
        "retry_policy_for",
        lambda caps, retries, backoff: original(caps, retries, False),
    )


_PLATFORM_ARGS = {"--platform", "-p", "--config", "-c"}


@pytest.fixture
def cli(tmp_path, monkeypatch):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    monkeypatch.setattr(cli_module, "_log_dir", lambda: log_dir)
    out = tmp_path / "out"

    def invoke(routes=None, *args, output=True, throttle=False):
        fetchers = []

        def factory():
            fetcher = FakeFetcher(routes or {})
            fetchers.append(fetcher)
            return fetcher

        monkeypatch.setattr(cli_module, "FETCHER_FACTORY", factory)
        argv = ["scrape", *([] if throttle else ["--no-throttle"]), *args]
        # A config file's platform must still apply, and CLI args beat the config
        if not _PLATFORM_ARGS & {str(a).split("=", 1)[0] for a in args}:
            argv += ["--platform", "shopify"]
        if output:
            argv += ["-o", str(out)]
        result = runner.invoke(app, argv)
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception
        return Run(result, out, log_dir, fetchers)

    return invoke


TIMESTAMP = r"\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d\+00-00"
RUN_FILE = re.compile(rf"(?P<name>.+)_(?P<ts>{TIMESTAMP})(?:-\d+)?(?:\.\w+|_status\.json)")


def stem(path: Path) -> str:
    """A run file's name before the timestamp, checking the rest of the file name."""
    match = RUN_FILE.fullmatch(path.name)
    assert match, path.name
    return match["name"]


def merge(*route_maps: dict) -> dict:
    merged = {}
    for routes in route_maps:
        merged.update(routes)
    return merged


# --- CLI tests ---


def test_cli_help():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "Scrape product and collection data" in strip_ansi(result.stdout)


def test_cli_version():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "shopify-spy" in strip_ansi(result.stdout)


def test_cli_scrape_help():
    result = runner.invoke(app, ["scrape", "--help"])
    assert result.exit_code == 0
    output = strip_ansi(result.stdout)
    assert "--products" in output
    assert "--no-products" in output
    assert "--url-file" in output
    assert "--platform" in output


def test_cli_scrape_help_platform_values():
    result = runner.invoke(app, ["scrape", "--help"])
    assert result.exit_code == 0
    output = strip_ansi(result.stdout)
    assert "shopify" in output
    assert "woocommerce" in output
    assert "magento" in output
    assert "bigcommerce" in output
    assert "generic" in output
    assert "squarespace" in output
    assert "prestashop" in output


def test_cli_scrape_help_new_flags():
    """New flags --insecure (D14) and --max-stores (D3) are listed."""
    result = runner.invoke(app, ["scrape", "--help"])
    output = strip_ansi(result.stdout)
    assert "--insecure" in output
    assert "--max-stores" in output


def test_cli_init_help():
    result = runner.invoke(app, ["init", "--help"])
    assert result.exit_code == 0
    assert "--force" in strip_ansi(result.stdout)


def test_cli_init_creates_file(tmp_path):
    config_file = tmp_path / "test-config.yaml"
    result = runner.invoke(app, ["init", str(config_file)])
    assert result.exit_code == 0
    assert config_file.exists()
    assert "scrape:" in config_file.read_text()


def test_cli_init_refuses_overwrite(tmp_path):
    config_file = tmp_path / "test-config.yaml"
    config_file.write_text("existing content")
    result = runner.invoke(app, ["init", str(config_file)])
    assert result.exit_code == 1
    assert "already exists" in strip_ansi(result.stdout)


def test_cli_init_force_overwrite(tmp_path):
    config_file = tmp_path / "test-config.yaml"
    config_file.write_text("existing content")
    result = runner.invoke(app, ["init", "--force", str(config_file)])
    assert result.exit_code == 0
    assert "scrape:" in config_file.read_text()


def test_cli_scrape_no_url():
    """Test that scrape fails when no URL provided (non-interactive)."""
    result = runner.invoke(app, ["scrape"])
    assert result.exit_code == 1
    assert "No URLs provided" in strip_ansi(result.stderr)


def test_cli_scrape_warns_collections_woocommerce():
    result = runner.invoke(app, ["scrape", "--platform", "woocommerce", "--collections"])
    assert "--collections has no effect with WooCommerce" in strip_ansi(result.stderr)


def test_cli_scrape_warns_no_products_woocommerce():
    result = runner.invoke(app, ["scrape", "--platform", "woocommerce", "--no-products"])
    assert "--no-products has no effect with WooCommerce" in strip_ansi(result.stderr)


@pytest.mark.parametrize(
    ("flag", "warning"),
    [
        ("--collections", "--collections has no effect with Magento"),
        ("--no-products", "--no-products has no effect with Magento (Magento always"),
    ],
)
def test_cli_scrape_warns_shopify_only_flags_magento(flag, warning):
    result = runner.invoke(app, ["scrape", "--platform", "magento", flag])
    assert warning in strip_ansi(result.stderr)


@pytest.mark.parametrize(
    ("flag", "warning"),
    [
        ("--collections", "--collections has no effect with the generic platform"),
        (
            "--no-products",
            "--no-products has no effect with the generic platform (the generic platform always",
        ),
    ],
)
def test_cli_scrape_warns_shopify_only_flags_generic(flag, warning):
    result = runner.invoke(app, ["scrape", "--platform", "generic", flag])
    assert warning in strip_ansi(result.stderr)


@pytest.mark.parametrize(
    ("flag", "warning"),
    [
        ("--collections", "--collections has no effect with Squarespace"),
        ("--no-products", "--no-products has no effect with Squarespace (Squarespace always"),
    ],
)
def test_cli_scrape_warns_shopify_only_flags_squarespace(flag, warning):
    result = runner.invoke(app, ["scrape", "--platform", "squarespace", flag])
    assert warning in strip_ansi(result.stderr)


def test_cli_init_lists_platforms(tmp_path):
    config_file = tmp_path / "test-config.yaml"
    runner.invoke(app, ["init", str(config_file)])
    platforms = (
        "# auto, shopify, woocommerce, magento, bigcommerce, generic,\n"
        "                  # squarespace, prestashop, wix\n"
    )
    assert platforms in config_file.read_text()


@pytest.mark.parametrize(
    ("flag", "warning"),
    [
        ("--collections", "--collections has no effect with PrestaShop"),
        ("--no-products", "--no-products has no effect with PrestaShop (PrestaShop always"),
    ],
)
def test_cli_scrape_warns_shopify_only_flags_prestashop(flag, warning):
    result = runner.invoke(app, ["scrape", "--platform", "prestashop", flag])
    assert warning in strip_ansi(result.stderr)


@pytest.mark.parametrize(
    ("flag", "warning"),
    [
        ("--collections", "--collections has no effect with BigCommerce"),
        ("--no-products", "--no-products has no effect with BigCommerce (BigCommerce always"),
    ],
)
def test_cli_scrape_warns_shopify_only_flags_bigcommerce(flag, warning):
    result = runner.invoke(app, ["scrape", "--platform", "bigcommerce", flag])
    assert warning in strip_ansi(result.stderr)


def test_cli_scrape_no_warn_wix_collections():
    result = runner.invoke(app, ["scrape", "--platform", "wix", "--collections"])
    assert "--collections has no effect" not in strip_ansi(result.stderr)


def test_cli_scrape_warns_no_products_wix():
    result = runner.invoke(app, ["scrape", "--platform", "wix", "--no-products"])
    assert "--no-products has no effect with Wix (Wix always" in strip_ansi(result.stderr)


def test_cli_scrape_no_warn_shopify_collections():
    result = runner.invoke(app, ["scrape", "--collections"])
    assert "--collections has no effect" not in strip_ansi(result.stderr)


def test_cli_scrape_no_warn_woocommerce_without_flags():
    result = runner.invoke(app, ["scrape", "--platform", "woocommerce"])
    assert "has no effect" not in strip_ansi(result.stderr)


def test_cli_scrape_help_shows_format():
    result = runner.invoke(app, ["scrape", "--help"])
    assert result.exit_code == 0
    output = strip_ansi(result.stdout)
    assert "--format" in output
    assert "-F" in output


def test_default_config_includes_format(tmp_path):
    config_file = tmp_path / "test-config.yaml"
    runner.invoke(app, ["init", str(config_file)])
    assert "format: jsonl" in config_file.read_text()


def test_cli_scrape_help_shows_limit():
    """--limit is listed, and its help says it is per store (§4.11)."""
    result = runner.invoke(app, ["scrape", "--help"])
    assert result.exit_code == 0
    output = " ".join(strip_ansi(result.stdout).split())
    assert "--limit" in output
    assert "per store" in output


# --- CLI helper function tests ---


def _overrides(config=None, **kwargs):
    base = dict(
        platform=None,
        products=None,
        collections=None,
        images=None,
        output=None,
        format=None,
        concurrent=None,
        throttle=None,
        limit=None,
        user_agent=None,
    )
    base.update(kwargs)
    data = config.model_dump(mode="json", by_alias=True, exclude_unset=True) if config else {}
    merged, cli_locs = apply_cli_overrides(data, **base)
    return validate_config(merged, cli_locs)


def test_apply_cli_overrides():
    overridden = _overrides(
        platform=Platform.woocommerce,
        products=False,
        collections=True,
        images=None,  # should not override
        output=Path("/custom"),
        concurrent=4,
        throttle=False,
        limit=10,
        user_agent="MyBot/1.0",
    )
    assert overridden.scrape.platform == "woocommerce"
    assert overridden.scrape.products is False
    assert overridden.scrape.collections is True
    assert overridden.scrape.images is False  # unchanged (default)
    assert overridden.scrape.limit == 10
    assert overridden.output.dir == Path("/custom")
    assert overridden.network.concurrent_requests == 4
    assert overridden.network.user_agent == "MyBot/1.0"
    assert overridden.throttle.enabled is False


def test_apply_cli_overrides_none_values():
    overridden = _overrides()
    assert overridden.scrape.platform == "auto"  # default
    assert overridden.scrape.products is True
    assert overridden.scrape.collections is False
    assert overridden.scrape.limit is None
    assert overridden.output.dir == Path("./output")
    assert overridden.throttle.enabled is True
    assert overridden.network.user_agent is None  # browser profiles


def test_apply_cli_overrides_format():
    assert _overrides(format="csv").output.format == "csv"


def test_apply_cli_overrides_format_none():
    assert _overrides(format=None).output.format == "jsonl"


def test_apply_cli_overrides_limit():
    assert _overrides(limit=5).scrape.limit == 5


def test_apply_cli_overrides_platform_none_keeps_config():
    """§3.10: --platform defaults to None, so the config file's platform wins."""
    config = Config(scrape={"platform": "woocommerce"})
    assert _overrides(config).scrape.platform == "woocommerce"
    assert _overrides(config, platform=Platform.shopify).scrape.platform == "shopify"


def test_insecure_and_max_stores_map_to_kwargs():
    """--insecure (D14) and --max-stores (D3) reach the library options."""
    kwargs = _overrides(insecure=True, max_stores=3).to_kwargs()
    assert kwargs["verify_tls"] is False
    assert kwargs["max_concurrent_stores"] == 3

    defaults = _overrides().to_kwargs()
    assert defaults["verify_tls"] is True
    assert defaults["max_concurrent_stores"] == 16


def test_proxy_flag_overrides_config_proxy():
    config = Config(network={"proxy": "http://cfg:1"})
    assert _overrides(config).to_kwargs()["proxy"] == "http://cfg:1"
    assert _overrides(config, proxy=None).to_kwargs()["proxy"] == "http://cfg:1"
    assert _overrides(config, proxy="http://cli:2").to_kwargs()["proxy"] == "http://cli:2"


def test_invalid_proxy_flag_is_a_clean_redacted_error(cli):
    proxy = "ftp://u:secret@h:1"  # kingfisher:ignore
    run = cli(None, "shop.test", "--proxy", proxy, "--peek", output=False)
    assert run.exit_code == 1
    assert "Error: proxy must be" in run.stderr
    assert "Traceback" not in run.stderr + run.stdout
    assert "secret" not in run.stderr + run.stdout


def _seen_kwargs(monkeypatch) -> dict:
    seen = {}
    real = cli_module.scrape_async

    def spy_scrape(urls, **kwargs):
        seen.update(kwargs)
        return real(urls, **kwargs)

    monkeypatch.setattr(cli_module, "scrape_async", spy_scrape)
    return seen


def test_proxy_flag_reaches_library(cli, monkeypatch):
    seen = _seen_kwargs(monkeypatch)
    cli(None, "shop.test", "--proxy", "http://u:p@gw:8000")
    assert seen["proxy"] == "http://u:p@gw:8000"


USER = "u1ser"
PASSWORD = "s3cret"


def _proxy_file(tmp_path, *lines: str) -> Path:
    path = tmp_path / "proxies.txt"
    path.write_text("".join(f"{line}\n" for line in lines))
    return path


def _no_credentials(run) -> None:
    for text in (run.stdout, run.stderr):
        assert USER not in text
        assert PASSWORD not in text


def test_proxy_file_flag_spreads_stores_over_the_list(cli, monkeypatch, tmp_path):
    seen = _seen_kwargs(monkeypatch)
    lines = ["# gateways", f"gw1:8000:{USER}:{PASSWORD}", f"http://{USER}:{PASSWORD}@gw2:8000;"]
    path = _proxy_file(tmp_path, *lines)
    routes = merge(shop("a.test", 1), shop("b.test", 1))
    run = cli(routes, "--proxy-file", str(path), "a.test", "b.test")
    assert run.exit_code == 0, run.stderr
    assert seen["proxies"] == lines
    entries = {entry["url"]: entry for entry in run.status()["urls"]}
    assert [
        (entries[url]["proxy"], entries[url]["proxy_line"], entries[url]["proxy_changes"])
        for url in ("a.test", "b.test")
    ] == [("http://gw1:8000", 2, 0), ("http://gw2:8000", 3, 0)]
    assert {r.proxy for r in run.fetchers[0].requests} == {
        f"http://{USER}:{PASSWORD}@gw1:8000",
        f"http://{USER}:{PASSWORD}@gw2:8000",
    }
    _no_credentials(run)
    assert PASSWORD not in json.dumps(run.status())


def test_missing_proxy_file_is_a_usage_error(cli, tmp_path):
    run = cli(shop("shop.test", 1), "--proxy-file", str(tmp_path / "nope.txt"), "shop.test")
    assert run.exit_code == 2
    assert not run.requests


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (f"gw:1\n{USER}:{PASSWORD}:gw:2\n".encode(), "line 2: not an accepted form"),
        (b"# only comments\n\n", ": no proxies"),
        (f"gw:1:{USER}:\xff{PASSWORD}".encode("latin-1"), "not UTF-8 text"),
        (f'{{"error": "bad key", "user": "{USER}:{PASSWORD}"}}'.encode(), "line 1: looks like"),
    ],
)
def test_bad_proxy_file_is_a_one_line_error(cli, tmp_path, content, message):
    path = tmp_path / "proxies.txt"
    path.write_bytes(content)
    run = cli(shop("shop.test", 1), "--proxy-file", str(path), "shop.test")
    assert run.exit_code == 1
    err = " ".join(run.stderr.split())
    assert err.startswith(f"Error: can't read the proxy file {path}") or err.startswith(
        f"Error: proxy file {path}"
    )
    assert message in err
    assert "Invalid config file" not in err
    assert "Traceback" not in err
    _no_credentials(run)
    assert not run.requests


@pytest.mark.skipif(sys.platform == "win32", reason="chmod can't make a file unreadable")
@pytest.mark.skipif(
    sys.platform != "win32" and os.geteuid() == 0,
    reason="root reads files regardless of mode",
)
def test_unreadable_proxy_file_is_a_one_line_error(cli, tmp_path):
    path = _proxy_file(tmp_path, f"gw:1:{USER}:{PASSWORD}")
    path.chmod(0)
    try:
        run = cli(shop("shop.test", 1), "--proxy-file", str(path), "shop.test")
    finally:
        path.chmod(0o600)
    assert run.exit_code == 1
    assert " ".join(run.stderr.split()) == (
        f"Error: can't read the proxy file {path}: Permission denied"
    )
    _no_credentials(run)
    assert not run.requests


def test_proxy_with_proxy_file_is_a_one_line_error(cli, tmp_path):
    path = _proxy_file(tmp_path, "gw:1")
    proxy = f"http://{USER}:{PASSWORD}@gw:2"
    run = cli(shop("shop.test", 1), "--proxy", proxy, "--proxy-file", str(path), "shop.test")
    assert run.exit_code == 1
    assert run.stderr.strip() == "Error: --proxy and --proxy-file can't be combined; drop one"
    _no_credentials(run)
    assert not run.requests


@pytest.mark.parametrize(
    ("network", "keys"),
    [
        ([f"proxy: http://{USER}:{PASSWORD}@gw:1", "proxy_file: FILE"], "proxy and proxy_file"),
        ([f"proxy: http://{USER}:{PASSWORD}@gw:1", f"proxies: [gw:2:{USER}:{PASSWORD}]"], None),
        (["proxy_file: FILE", f"proxies: [gw:2:{USER}:{PASSWORD}]"], "proxy_file and proxies"),
    ],
)
def test_config_with_two_proxy_settings_is_a_one_line_error(cli, tmp_path, network, keys):
    path = _proxy_file(tmp_path, "gw:1")
    config_file = tmp_path / "spy.yaml"
    body = "".join(f"  {line.replace('FILE', str(path))}\n" for line in network)
    config_file.write_text(f"network:\n{body}")
    run = cli(shop("shop.test", 1), "-c", str(config_file), "shop.test")
    assert run.exit_code == 1
    err = " ".join(run.stderr.split())
    expected = f"network.{keys.replace(' and ', ' and network.')}" if keys else "network.proxy"
    assert err.startswith(f"Error: the config file sets {expected}")
    assert "set only one of network.proxy, network.proxy_file and network.proxies" in err
    assert "Invalid config file" not in err
    assert run.stderr.count("Error") == 1
    _no_credentials(run)
    assert not run.requests


@pytest.mark.parametrize(
    ("in_config", "flag", "expected"),
    [
        ("proxy_file: FILE", ["--proxy", "http://cli:2"], ("http://cli:2", None)),
        ("proxies: [gw:3]", ["--proxy", "http://cli:2"], ("http://cli:2", None)),
        ("proxy: http://cfg:1", ["--proxy-file", "FILE"], (None, ["gw:1"])),
        ("proxies: [gw:3]", ["--proxy-file", "FILE"], (None, ["gw:1"])),
    ],
)
def test_proxy_flag_replaces_the_config_files_other_proxy_setting(
    cli, monkeypatch, tmp_path, in_config, flag, expected
):
    seen = _seen_kwargs(monkeypatch)
    path = _proxy_file(tmp_path, "gw:1")
    config_file = tmp_path / "spy.yaml"
    config_file.write_text(f"network:\n  {in_config.replace('FILE', str(path))}\n")
    args = [arg.replace("FILE", str(path)) for arg in flag]
    run = cli(shop("shop.test", 1), "-c", str(config_file), *args, "shop.test")
    assert run.exit_code == 0, run.stderr
    assert (seen["proxy"], seen["proxies"]) == expected


def test_proxy_file_flag_overrides_config():
    config = Config(network={"proxies": ["gw:3"]})
    overridden = _overrides(config, proxy_file=Path("p.txt"))
    assert (overridden.network.proxy_file, overridden.network.proxies) == (Path("p.txt"), None)
    assert _overrides(config).network.proxies == ["gw:3"]


@pytest.mark.parametrize("proxy_list", [True, False])
def test_environment_proxy_is_not_checked_with_a_proxy_list(ca_env, monkeypatch, proxy_list):
    """A list replaces the environment's proxies, so a malformed one doesn't matter."""
    monkeypatch.setenv("HTTPS_PROXY", "ftp://env:1")
    monkeypatch.setattr(cli_module, "FETCHER_FACTORY", None)
    config = Config(network={"proxies": ["gw:1"]} if proxy_list else {})
    if proxy_list:
        cli_module._check_options(config, peek=True)
    else:
        with pytest.raises(ValueError, match="HTTPS_PROXY|environment"):
            cli_module._check_options(config, peek=True)


def test_impersonate_flag_overrides_config():
    config = Config(network={"impersonate": "firefox"})
    assert _overrides(config).to_kwargs()["impersonate"] == "firefox"
    assert _overrides(config, impersonate="chrome").to_kwargs()["impersonate"] == "chrome"
    assert _overrides().to_kwargs()["impersonate"] is None


def test_impersonate_from_flag_and_config_reaches_library(cli, monkeypatch, tmp_path):
    seen = _seen_kwargs(monkeypatch)
    cli(shop("shop.test", 1), "shop.test", "--impersonate", "chrome")
    assert seen["impersonate"] == "chrome"

    seen.clear()
    cli(shop("shop.test", 1), "shop.test", "-I", "firefox")
    assert seen["impersonate"] == "firefox"

    seen.clear()
    config_file = tmp_path / "spy.yaml"
    config_file.write_text("network:\n  impersonate: chrome\n")
    cli(shop("shop.test", 1), "shop.test", "-c", str(config_file))
    assert seen["impersonate"] == "chrome"


def _scrape_without_fake(*args: str):
    """Run spy scrape on the real transport; these runs must exit before any request."""
    result = runner.invoke(app, ["scrape", "--peek", *args, "shop.test"])
    return result.exit_code, " ".join(strip_ansi(result.stderr).split())


def test_rotate_flag_overrides_config():
    config = Config(network={"rotate": False})
    assert _overrides(config).to_kwargs()["rotate"] is False
    assert _overrides(config, rotate=True).to_kwargs()["rotate"] is True
    assert _overrides().to_kwargs()["rotate"] is True


def test_no_rotate_reaches_library(cli, monkeypatch):
    seen = _seen_kwargs(monkeypatch)
    cli(shop("shop.test", 1), "shop.test", "--no-rotate")
    assert seen["rotate"] is False


def test_impersonate_defaults_to_none(cli, monkeypatch):
    seen = _seen_kwargs(monkeypatch)
    cli(shop("shop.test", 1), "shop.test")
    assert seen["impersonate"] is None


def test_blank_user_agent_flag_keeps_the_config_file(cli, monkeypatch, tmp_path):
    seen = _seen_kwargs(monkeypatch)
    config_file = tmp_path / "spy.yaml"
    config_file.write_text("network:\n  impersonate: safari\n  user_agent: ''\n")
    run = cli(shop("shop.test", 1), "-c", str(config_file), "-A", "", "shop.test")
    assert run.exit_code == 0, run.stderr
    assert (seen["impersonate"], seen["user_agent"]) == ("safari", None)


def test_user_agent_alone_reaches_library(cli, monkeypatch):
    seen = _seen_kwargs(monkeypatch)
    run = cli(shop("shop.test", 1), "shop.test", "-A", "MyBot/1.0")
    assert run.exit_code == 0, run.stderr
    assert (seen["impersonate"], seen["user_agent"]) == (None, "MyBot/1.0")


def test_unknown_impersonate_target_is_a_clean_error():
    code, err = _scrape_without_fake("--impersonate", "nosuchbrowser")
    assert code == 1
    assert "Error: " in err and "'nosuchbrowser'" in err
    assert all(name in err for name in ("chrome", "firefox", "safari"))
    assert "Traceback" not in err


def test_unreadable_ca_file_is_a_clean_error(ca_env, tmp_path):
    ca_env.setenv("CURL_CA_BUNDLE", str(tmp_path / "nonexistent.pem"))
    code, err = _scrape_without_fake()
    assert code == 1
    assert "Error: CURL_CA_BUNDLE in the environment: can't read the CA file" in err
    assert "Traceback" not in err


@pytest.mark.parametrize("in_config", [False, True])
def test_impersonate_with_user_agent_is_a_clean_error(cli, tmp_path, in_config):
    if in_config:
        config_file = tmp_path / "spy.yaml"
        config_file.write_text("network:\n  impersonate: chrome\n  user_agent: MyBot/1.0\n")
        args = ["-c", str(config_file)]
    else:
        args = ["--impersonate", "chrome", "-A", "MyBot/1.0"]
    run = cli(shop("shop.test", 1), *args, "shop.test")
    assert run.exit_code == 1
    err = " ".join(run.stderr.split())
    assert "Error: --impersonate sets the user agent from the browser profile" in err
    assert "--user-agent, which turns impersonation off" in err
    assert "network.impersonate or network.user_agent" in err
    assert not run.requests


@pytest.mark.parametrize(
    ("in_config", "flag", "expected"),
    [
        ("impersonate: safari", ["-A", "MyBot/1.0"], (None, "MyBot/1.0")),
        ("user_agent: MyBot/1.0", ["-I", "safari"], ("safari", None)),
    ],
)
def test_flag_replaces_the_config_files_other_transport(
    cli, monkeypatch, tmp_path, in_config, flag, expected
):
    seen = _seen_kwargs(monkeypatch)
    config_file = tmp_path / "spy.yaml"
    config_file.write_text(f"network:\n  {in_config}\n")
    run = cli(shop("shop.test", 1), "-c", str(config_file), *flag, "shop.test")
    assert run.exit_code == 0, run.stderr
    assert (seen["impersonate"], seen["user_agent"]) == expected


def test_impersonate_is_not_checked_with_a_test_transport(cli):
    """FETCHER_FACTORY stands in for the transport, as fetcher_factory does in the library."""
    run = cli(shop("shop.test", 1), "--impersonate", "nosuchbrowser", "shop.test")
    assert run.exit_code == 0, run.stderr
    assert len(run.items()) == 1


def test_overrides_map_to_kwargs():
    kwargs = _overrides(
        limit=7, throttle=False, ignore_robots=True, bail=0, concurrent=2
    ).to_kwargs()
    assert kwargs["max_items_per_store"] == 7
    assert kwargs["throttle"] is False
    assert kwargs["respect_robots_txt"] is False
    assert kwargs["bail"] == 0  # 0 = off; the library treats it like None
    assert kwargs["concurrent_requests"] == 2


def test_min_delay_overrides_config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("throttle:\n  min_delay: 2\n")
    config = load_config(path)
    assert _overrides(config).to_kwargs()["throttle_min_delay"] == 2.0
    assert _overrides(config, min_delay=0.5).to_kwargs()["throttle_min_delay"] == 0.5


def test_negative_min_delay_exits_with_an_error(cli):
    run = cli(None, "--min-delay", "-1", "shop.test")
    assert run.exit_code != 0
    assert "min-delay" in run.result.output


def test_image_delay_overrides_config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("throttle:\n  image_delay: 2\n")
    config = load_config(path)
    assert _overrides(config).to_kwargs()["throttle_image_delay"] == 2.0
    assert _overrides(config, image_delay=0.5).to_kwargs()["throttle_image_delay"] == 0.5


def test_negative_image_delay_exits_with_an_error(cli):
    run = cli(None, "--image-delay", "-1", "shop.test")
    assert run.exit_code != 0
    assert "image-delay" in run.result.output


def test_get_urls_single_url():
    assert get_urls(["https://example.com"], None) == ["https://example.com"]


def test_get_urls_multiple_urls():
    urls = get_urls(["https://store1.com", "https://store2.com"], None)
    assert urls == ["https://store1.com", "https://store2.com"]


def test_get_urls_from_file(tmp_path):
    url_file = tmp_path / "urls.txt"
    url_file.write_text("https://store1.com\n\nhttps://store2.com\n")
    assert get_urls(None, url_file) == ["https://store1.com", "https://store2.com"]


def test_get_urls_file_skips_comments(tmp_path):
    url_file = tmp_path / "urls.txt"
    url_file.write_text("# stores\nstore1.com\n  # indented comment\nstore2.com\n")
    assert get_urls(None, url_file) == ["store1.com", "store2.com"]


def test_get_urls_blank_arguments_fall_back_to_file(tmp_path):
    url_file = tmp_path / "urls.txt"
    url_file.write_text("store.com\n")
    assert get_urls(["", " "], url_file) == ["store.com"]


def test_get_urls_strips_arguments():
    assert get_urls([" store.com ", "  "], None) == ["store.com"]


def test_get_urls_empty():
    assert get_urls(None, None) == []


def test_cli_scrape_flag_conflict_checked_before_urls():
    result = runner.invoke(app, ["scrape", "-v", "-q", "https://[bad"])
    assert result.exit_code == 1
    assert "Cannot use both --verbose and --quiet" in strip_ansi(result.stderr)
    assert "Skipping invalid URL" not in strip_ansi(result.stderr)


def test_cli_scrape_url_file_comments_not_scraped(cli, tmp_path):
    url_file = tmp_path / "urls.txt"
    url_file.write_text("# my stores\nstore.com\n")
    run = cli(shop("store.com", 1), "--url-file", str(url_file))
    assert run.exit_code == 0
    assert [u["url"] for u in run.status()["urls"]] == ["store.com"]
    assert "Skipping invalid URL" not in run.stderr


def write_url_file(tmp_path, *lines: str) -> str:
    path = tmp_path / "urls.txt"
    path.write_text("".join(f"{line}\n" for line in lines))
    return str(path)


def test_cli_scrape_skips_invalid_urls(cli, tmp_path):
    """Malformed --url-file lines are skipped with a warning; valid ones are scraped."""
    urls = write_url_file(tmp_path, "https://[bad", "https://", "store.com")
    run = cli(shop("store.com", 1), "-f", urls)

    assert "Skipping invalid URL: https://[bad" in run.stderr
    assert "Skipping invalid URL: https://" in run.stderr
    assert "Skipping" not in run.stdout
    assert run.exit_code == 0
    assert all(u.startswith("https://store.com/") for u in run.requests)
    assert run.status()["urls"][0]["url"] == "store.com"


@pytest.mark.parametrize(
    "url",
    [
        "store.com",
        "https://store.com",
        "http://store.com/collections/all",
        "store.com:8080",
        "localhost:8080",
        "//store.com",
        "https://[::1]:8443",
        "store.com/collections/all?ref=https://x.com",
        "http://localhost:8000",
        "https://127.0.0.1",
        "https://bücher.de",
        "https://my_store.example.com",
        "store.com:",
    ],
)
def test_is_valid_url_accepts(url):
    assert is_valid_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://[bad",
        "https://",
        "http://:80",
        "://store.com",
        "https://store.com:99999",
        "https://store.com:abc",
        "ftp://store.com",
        "http://exa mple.com",
        "http:/store.com",
        "https://store.com:0",
        "https://sto\x00re.com",
        "https://.",
        "https://@store.com",
        "https://user:pass@store.com",  # kingfisher:ignore
        "https://store.com\\",
        "https://[fe80::1%25eth0]",
    ],
)
def test_is_valid_url_rejects(url):
    assert not is_valid_url(url)


def test_cli_scrape_warning_escapes_markup(cli, tmp_path):
    """A URL that looks like Rich markup is printed literally instead of crashing."""
    run = cli(shop("store.com", 1), "-f", write_url_file(tmp_path, "https://[/bad]", "store.com"))

    assert run.exit_code == 0
    assert "Skipping invalid URL: https://[/bad]" in run.stderr
    assert run.status()["urls"][1]["url"] == "https://[/bad]"


def test_status_file_lists_skipped_urls(cli, tmp_path):
    """Skipped invalid URLs are recorded in the status file (with a "code", §4.3)."""
    run = cli(
        shop("store.com", 2), "-f", write_url_file(tmp_path, "https://store.com", "https://[bad")
    )

    assert run.status()["urls"][1] == {
        "url": "https://[bad",
        "items": 0,
        "status": "invalid URL",
        "code": "invalid_url",
        "platform": None,
        "detection": None,
        "detection_seconds": None,
        "products_from": None,
        "identity_changes": 0,
        "proxy": None,
        "proxy_line": None,
        "proxy_changes": 0,
        "hint": None,
        "stop_note": None,
        "complete": False,
        "finish_reason": None,
        "suggested_platform": None,
        "robots_unreachable": [],
    }


def test_peek_zero_items_summary_goes_to_stderr(cli):
    """With --peek, stdout is reserved for JSONL, so the zero-item summary uses stderr."""
    run = cli(unreachable("down.invalid"), "--peek", "https://down.invalid")

    assert run.exit_code == 1
    assert run.stdout == ""
    assert "Scraped 0 items" in run.stderr
    assert "No responses received" in run.stderr


def test_cli_scrape_all_urls_invalid(cli, tmp_path):
    """The run fails if every --url-file line is malformed, before any request."""
    run = cli({}, "-f", write_url_file(tmp_path, "https://[bad", "https://"))

    assert run.exit_code == 1
    assert "No valid URLs provided" in run.stderr
    assert run.fetchers == []


# --- --limit and platform ---


def test_limit_passed_to_woocommerce(cli):
    routes = {wc_url("store.com"): [{"id": i, "name": f"P{i}"} for i in range(10)]}
    run = cli(routes, "--platform", "woocommerce", "--limit", "3", "https://store.com")

    assert run.exit_code == 0
    assert len(run.items()) == 3
    assert run.status()["urls"][0]["items"] == 3
    assert stem(run.data_files()[0]) == "store-com"


def test_limit_passed_to_magento(cli):
    items = [{"uid": f"u{i}", "name": f"P{i}", "price_range": {}} for i in range(10)]
    body = {"data": {"products": {"total_count": 10, "items": items}}}
    run = cli(
        {magento_url(1, store="https://store.com"): body},
        "--platform",
        "magento",
        "--limit",
        "3",
        "https://store.com",
    )

    assert run.exit_code == 0
    assert len(run.items()) == 3
    assert stem(run.data_files()[0]) == "store-com"


def test_limit_passed_to_bigcommerce(cli):
    token = bc_token(cors=["https://store.com"])
    edges = [{"node": {"entityId": i, "name": f"P{i}", "path": f"/p{i}/"}} for i in range(10)]
    products = {"pageInfo": {"hasNextPage": False}, "edges": edges}
    run = cli(
        {
            "https://store.com/": (200, f"<script>var graphQLToken = '{token}';</script>"),
            ("POST", bigcommerce_api("https://store.com")): {
                "data": {"site": {"products": products}}
            },
        },
        "--platform",
        "bigcommerce",
        "--limit",
        "3",
        "https://store.com",
    )

    assert run.exit_code == 0
    assert len(run.items()) == 3
    assert stem(run.data_files()[0]) == "store-com"
    (log_file,) = run.log_dir.iterdir()
    assert stem(log_file) == "store-com"


def test_limit_passed_to_generic(cli):
    pages = [f"https://store.com/products/p{i}" for i in range(10)]
    routes = {"https://store.com/sitemap.xml": urlset(*pages)}
    for i, page in enumerate(pages):
        routes[page] = product_page({"@type": "Product", "name": f"P{i}", "url": page})
    run = cli(routes, "--platform", "generic", "--limit", "3", "https://store.com")

    assert run.exit_code == 0
    assert len(run.items()) == 3
    assert stem(run.data_files()[0]) == "store-com"


def test_platform_prestashop_pages_category_listings(cli):
    run = cli(ps_store(ps_overlapping()), "--platform", "prestashop", "https://shop.test")

    assert run.exit_code == 0
    assert [item["id_product"] for item in run.items()] == [1, 2, 3, 4, 5]
    assert {item["source"] for item in run.items()} == {"category_listing"}
    assert stem(run.data_files()[0]) == "shop-test"
    assert run.status()["urls"][0]["platform"] == "prestashop"


def test_limit_passed_to_shopify(cli):
    run = cli(shop("example.com", 10), "--limit", "5", "https://example.com")

    assert run.exit_code == 0
    assert len(run.items()) == 5
    assert run.status()["finish_reason"] == "item_limit"


def test_limit_is_per_store(cli):
    """--limit stops each store after N items, not the whole run (§4.11)."""
    routes = merge(shop("store1.com", 10), shop("store2.com", 10))
    run = cli(routes, "--limit", "2", "https://store1.com", "https://store2.com")

    status = run.status()
    assert status["items_scraped"] == 4
    assert [u["items"] for u in status["urls"]] == [2, 2]


def test_config_platform_used_without_flag(cli, tmp_path):
    """§3.10: scrape.platform in the config file wins when --platform is absent."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text("scrape:\n  platform: woocommerce\n")
    routes = {wc_url("store.com"): [{"id": 1, "name": "A"}]}
    run = cli(routes, "--config", str(config_file), "https://store.com")

    assert run.exit_code == 0
    assert "Platform: woocommerce" in run.stdout
    assert any("/wp-json/wc/store/v1/products" in u for u in run.requests)
    assert run.status()["items_scraped"] == 1


def test_cli_platform_overrides_config(cli, tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("scrape:\n  platform: woocommerce\n  limit: 4\n")
    run = cli(
        shop("store.com", 10),
        "--config",
        str(config_file),
        "--platform",
        "shopify",
        "--limit",
        "1",
        "https://store.com",
    )

    assert "Platform: shopify" in run.stdout
    assert run.status()["items_scraped"] == 1


def test_config_values_apply_without_flags(cli, tmp_path):
    """Config file values (limit, throttle off) apply when no flag overrides them."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text("scrape:\n  limit: 2\nthrottle:\n  enabled: false\n")
    run = cli(shop("store.com", 10), "--config", str(config_file), "store.com", throttle=True)

    assert run.status()["items_scraped"] == 2


# --- Per-store breakdown tests (multi-URL) ---


def test_multi_url_success_shows_per_url_counts(cli):
    routes = merge(shop("store1.com", 10), shop("store2.com", 5))
    run = cli(routes, "https://store1.com", "https://store2.com")

    assert run.exit_code == 0
    assert "Done!" in run.stdout
    assert "store1.com: 10 items" in run.stdout
    assert "store2.com: 5 items" in run.stdout


def headless(host: str, handle: str, n: int) -> dict:
    """A store whose own /products.json is a 404 and whose homepage names its
    myshopify.com domain, which lists n products."""
    return {
        products_url(host): (404, ""),
        f"https://{host}/": (200, f'<a href="https://{handle}.myshopify.com/cart">cart</a>'),
        products_url(f"{handle}.myshopify.com"): bulk(n),
        products_url(f"{handle}.myshopify.com", 2): bulk(0),
    }


def test_multi_url_names_the_myshopify_host_products_came_from(cli):
    routes = merge(headless("store1.com", "acme", 3), shop("store2.com", 5))
    run = cli(routes, "https://store1.com", "https://store2.com")

    assert run.exit_code == 0
    assert "store1.com: 3 items (from acme.myshopify.com)" in run.stdout
    assert "store2.com: 5 items\n" in run.stdout
    assert [u["products_from"] for u in run.status()["urls"]] == ["acme.myshopify.com", None]


def test_single_store_names_the_myshopify_host_products_came_from(cli):
    run = cli(headless("store1.com", "acme", 3), "https://store1.com")

    assert run.exit_code == 0
    lines = run.stdout.splitlines()
    done = next(i for i, line in enumerate(lines) if line.startswith("Done!"))
    assert lines[done + 1] == "  Products came from acme.myshopify.com."
    assert run.status()["urls"][0]["products_from"] == "acme.myshopify.com"


def test_single_store_without_products_from_has_no_source_line(cli):
    run = cli(shop("store1.com", 3), "https://store1.com")

    assert "Products came from" not in run.stdout


def test_multi_url_scrapes_each_url_separately(cli):
    """Each URL is scraped as its own store and reported under its own entry."""
    urls = ["https://store1.com", "https://store2.com", "https://store3.com"]
    routes = merge(*(shop(f"store{i}.com", i) for i in (1, 2, 3)))
    run = cli(routes, *urls)

    status = run.status()
    assert [u["url"] for u in status["urls"]] == urls
    assert [u["items"] for u in status["urls"]] == [1, 2, 3]
    for i in (1, 2, 3):
        assert any(u.startswith(f"https://store{i}.com/products.json") for u in run.requests)


def test_multi_url_store_that_failed(cli):
    """A store that raised is reported as failed, not a crash.

    (The old test used an invalid URL that broke Scrapy; invalid URLs are now
    skipped before the run, so the failure comes from the store itself.)
    """
    routes = merge(shop("store1.com", 4), broken("store2.com"))
    run = cli(routes, "https://store1.com", "https://store2.com")

    assert run.exit_code == 0
    assert "store1.com: 4 items" in run.stdout
    assert "store2.com: failed" in run.stdout
    assert "1 store(s) failed with an error" in run.stdout
    data = run.status()
    assert data["urls"][0]["items"] == 4
    assert data["urls"][1] == {
        "url": "https://store2.com",
        "items": 0,
        "status": "failed",
        "code": "error",
        "platform": "shopify",
        "detection": None,
        "detection_seconds": None,
        "products_from": None,
        "identity_changes": 0,
        "proxy": None,
        "proxy_line": None,
        "proxy_changes": 0,
        "hint": None,
        "stop_note": None,
        "complete": False,
        "finish_reason": "error",
        "suggested_platform": None,
        "robots_unreachable": [],
    }


def test_store_that_failed_before_items(cli):
    """A single failed store gets the error hint, not a robots.txt diagnosis."""
    run = cli(broken("store.com"), "https://store.com")

    assert run.exit_code == 1
    assert "1 store(s) failed with an error" in run.stdout
    assert "robots.txt" not in run.stdout
    assert run.status()["urls"][0]["status"] == "failed"


def test_store_that_failed_after_scraping_items(cli):
    """A store that raised after scraping items is reported as failed, not ok."""

    def page2(request):
        raise RuntimeError("boom")

    routes = merge(
        shop("store1.com", 4),
        {products_url("store2.com"): bulk(250), products_url("store2.com", 2): page2},
    )
    run = cli(routes, "https://store1.com", "https://store2.com")

    assert "store2.com: failed" in run.stdout
    assert "1 store(s) failed with an error" in run.stdout
    data = run.status()
    assert data["urls"][1] == {
        "url": "https://store2.com",
        "items": 250,
        "status": "failed",
        "code": "error",
        "platform": "shopify",
        "detection": None,
        "detection_seconds": None,
        "products_from": None,
        "identity_changes": 0,
        "proxy": None,
        "proxy_line": None,
        "proxy_changes": 0,
        "hint": None,
        "stop_note": None,
        "complete": False,
        "finish_reason": "error",
        "suggested_platform": None,
        "robots_unreachable": [],
    }
    assert data["finish_reason"] == "crawler_failed"


def test_per_store_line_prints_host_literally(cli):
    """Per-store lines print the host as is (an IPv6 literal has brackets).

    The old test used "https://[/bad]", which is now skipped before the run.
    """
    routes = merge(shop("store1.com", 1), broken("[::1]:8443"))
    run = cli(routes, "https://store1.com", "https://[::1]:8443")

    assert "[::1]:8443: failed" in run.stdout


def test_peek_reports_failed_store_on_stderr(cli):
    """With --peek, a store that already failed is reported on stderr."""

    async def slow(request):
        await asyncio.sleep(0.3)
        return bulk(1)

    routes = merge({products_url("store1.com"): slow}, broken("store2.com"))
    run = cli(routes, "--peek", "https://store1.com", "https://store2.com")

    assert "failed with an error" not in run.stdout
    assert "1 store(s) failed with an error" in run.stderr


def test_single_url_success_no_per_url_breakdown(cli):
    run = cli(shop("only-one.com", 7), "https://only-one.com")

    assert "Done!" in run.stdout
    assert "only-one.com" not in run.stdout


def test_multi_url_failure_shows_per_url_status(cli):
    routes = forbidden("blocked.com")  # missing.com: everything 404s
    run = cli(routes, "https://blocked.com", "https://missing.com")

    assert run.exit_code == 1
    assert "blocked.com: 403 Forbidden" in run.stdout
    assert "missing.com: 404 Not Found" in run.stdout


def test_single_url_failure_no_per_url_breakdown(cli):
    run = cli(forbidden("blocked.com"), "https://blocked.com")

    assert run.exit_code == 1
    assert "blocked.com: 403 Forbidden" not in run.stdout
    assert "HTTP 403" in run.stdout


def test_no_responses_not_reported_as_robots(cli):
    """Zero responses means a network problem, not a robots.txt block."""
    routes = merge(unreachable("down1.invalid"), unreachable("down2.invalid"))
    run = cli(routes, "https://down1.invalid", "https://down2.invalid")

    assert "robots.txt" not in run.stdout
    assert "No responses received" in run.stdout


# --- Diagnoses (ported from the _diagnose_crawler unit tests) ---


def _single_status(run: Run) -> str:
    (entry,) = run.status()["urls"]
    return entry["status"]


def test_diagnose_items(cli):
    run = cli(shop("store.com", 5), "store.com")
    assert run.status()["urls"][0] == {
        "url": "store.com",
        "items": 5,
        "status": "ok",
        "code": "ok",
        "platform": "shopify",
        "detection": None,
        "detection_seconds": None,
        "products_from": None,
        "identity_changes": 0,
        "proxy": None,
        "proxy_line": None,
        "proxy_changes": 0,
        "hint": None,
        "stop_note": None,
        "complete": True,
        "finish_reason": "finished",
        "suggested_platform": None,
        "robots_unreachable": [],
    }


def test_diagnose_403(cli):
    run = cli(forbidden("store.com"), "store.com")
    assert _single_status(run) == "403 Forbidden"
    # products.json and the sitemap, each tried 1 + 2 retries
    assert "Received 6 HTTP 403 (Forbidden) response(s)" in run.stdout


def test_diagnose_404(cli):
    run = cli({}, "store.com")
    assert _single_status(run) == "404 Not Found"
    assert "HTTP 404 (Not Found)" in run.stdout
    assert "Check the URL and --platform flag" in run.stdout


def test_robots_txt_404_does_not_hide_timeout(cli):
    """A store without a robots.txt (404) that then times out is reported as timed out."""
    routes = {
        "https://slow.com/robots.txt": (404, ""),
        products_url("slow.com"): {"products": []},
        sitemap_url("slow.com"): hang,
    }
    run = cli(routes, "--bail", "1", "https://slow.com")

    assert "Timed out after 1s" in run.stdout
    assert "HTTP 404" not in run.stdout
    assert _single_status(run) == "timed out"


def test_summary_has_a_hint_per_distinct_problem(cli):
    """One store's problem does not hide another's hint."""
    routes = merge(forbidden("blocked.com"), unreachable("down.invalid"))
    run = cli(routes, "https://blocked.com", "https://down.invalid")

    assert "blocked.com: 403 Forbidden" in run.stdout
    assert "down.invalid: no response" in run.stdout
    assert "Received 6 HTTP 403" in run.stdout
    assert "No responses received" in run.stdout


def test_summary_hint_once_per_problem_in_diagnosis_order(cli):
    """Each distinct problem gets one hint (counts summed), in diagnosis order."""
    urls = [
        "https://empty.com",
        "https://down.invalid",
        "https://robots.com",
        "https://missing.com",
        "https://blocked1.com",
        "https://blocked2.com",
        "https://broken.com",
    ]
    routes = merge(
        empty("empty.com"),
        unreachable("down.invalid"),
        {"https://robots.com/robots.txt": (200, DISALLOW_ALL)},
        forbidden("blocked1.com"),
        forbidden("blocked2.com"),
        broken("broken.com"),
    )
    run = cli(routes, *urls)

    assert run.exit_code == 1
    hints = [
        "1 store(s) failed with an error",
        "Received 12 HTTP 403",
        "HTTP 404 (Not Found)",
        "Likely blocked by robots.txt",
        "No responses received",
        "The store may be empty",
    ]
    positions = [run.stdout.find(h) for h in hints]
    assert all(p >= 0 for p in positions), positions
    assert positions == sorted(positions)
    assert run.stdout.count("HTTP 403") == 1


def test_timeout_shows_bail_hint(cli):
    """A no-item timeout prints the --bail hint, not another diagnosis."""
    routes = {products_url("slow.com"): {"products": []}, sitemap_url("slow.com"): hang}
    run = cli(routes, "--bail", "1", "https://slow.com")

    assert run.exit_code == 1
    assert "Timed out after 1s with no items" in run.stdout
    assert "--bail 0" in run.stdout
    data = run.status()
    assert data["urls"][0]["status"] == "timed out"
    assert data["finish_reason"] == "bail"


def test_timeout_does_not_hide_403(cli):
    """A store blocked with 403s until --bail fires is reported as blocked."""
    routes = merge(
        empty("empty.com"),
        {products_url("blocked.com"): (403, ""), sitemap_url("blocked.com"): hang},
    )
    run = cli(routes, "--bail", "1", "https://empty.com", "https://blocked.com")

    assert "blocked.com: 403 Forbidden" in run.stdout
    assert "Received 3 HTTP 403" in run.stdout
    assert "Timed out after" not in run.stdout


def test_diagnose_robots(cli):
    """products.json and the sitemap fallback both disallowed; the store never answered."""
    run = cli({"https://store.com/robots.txt": (200, DISALLOW_ALL)}, "store.com")

    assert _single_status(run) == "blocked by robots.txt"
    assert "--ignore-robots" in run.stdout


def test_diagnose_magento_query_string_rule(cli):
    routes = {"https://store.com/robots.txt": (200, "User-agent: *\nDisallow: /*?")}
    run = cli(routes, "--platform", "magento", "store.com")

    assert _single_status(run) == "blocked by robots.txt"
    assert "store.com: the store's robots.txt disallows URLs with query strings" in run.stdout
    assert "--ignore-robots" not in run.stdout  # the store's hint replaces the generic one


def test_ignore_robots_bypasses_block(cli):
    routes = merge({"https://store.com/robots.txt": (200, DISALLOW_ALL)}, shop("store.com", 2))
    run = cli(routes, "-i", "store.com")

    assert run.exit_code == 0
    assert run.status()["items_scraped"] == 2


def test_diagnose_robots_after_store_redirect(cli):
    """store.com 301s to www.store.com, whose robots.txt forbids the crawl."""

    def to_www(request):
        target = request.url.replace("https://store.com", "https://www.store.com")
        return (301, "", {"Location": target})

    routes = {
        products_url("store.com"): to_www,
        sitemap_url("store.com"): to_www,
        "https://www.store.com/robots.txt": (200, DISALLOW_ALL),
    }
    run = cli(routes, "store.com")

    assert _single_status(run) == "blocked by robots.txt"


def test_diagnose_robots_before_fallback_404(cli):
    """products.json disallowed, and the allowed sitemap fallback 404s."""
    routes = {"https://store.com/robots.txt": (200, "User-agent: *\nDisallow: /products.json\n")}
    run = cli(routes, "store.com")

    assert _single_status(run) == "blocked by robots.txt"


def test_diagnose_robots_incidental_disallow(cli):
    """A disallowed URL in a crawl where the store answered is not a block."""
    routes = {
        "https://store.com/robots.txt": (200, "User-agent: *\nDisallow: /products.json\n"),
        sitemap_url("store.com"): urlset(),
    }
    run = cli(routes, "store.com")

    assert _single_status(run) == "0 items"
    assert "robots.txt" not in run.stdout


def test_diagnose_robots_allowed_then_no_response(cli):
    """robots.txt answered and allowed the crawl, but the store never responded."""
    routes = unreachable("store.com")
    routes["https://store.com/robots.txt"] = (200, "User-agent: *\nAllow: /\n")
    run = cli(routes, "store.com")

    assert _single_status(run) == "no response"


def test_robots_block_not_blamed_for_other_store(cli):
    """One robots-blocked store does not hide an unreachable one."""
    routes = merge(
        {"https://blocked.com/robots.txt": (200, DISALLOW_ALL)},
        unreachable("down.invalid"),
    )
    run = cli(routes, "https://blocked.com", "https://down.invalid")

    assert "blocked.com: blocked by robots.txt" in run.stdout
    assert "down.invalid: no response" in run.stdout


def test_diagnose_no_response(cli):
    run = cli(unreachable("store.com"), "store.com")

    assert _single_status(run) == "no response"
    assert run.status()["urls"][0]["code"] == "no_response"


def test_diagnose_zero_items(cli):
    run = cli(empty("store.com"), "store.com")

    assert run.exit_code == 1
    assert _single_status(run) == "0 items"
    assert "The store may be empty" in run.stdout


@pytest.mark.parametrize("status", [429, 430])
def test_diagnose_rate_limited(cli, status):
    """A store that only answered 429 or 430 failed; it isn't empty."""
    routes = {products_url("store.com"): (status, ""), sitemap_url("store.com"): (status, "")}
    run = cli(routes, "store.com")

    assert run.exit_code == 1
    assert run.status()["urls"][0]["code"] == "rate_limited"
    assert _single_status(run) == "rate limited (429)"
    # products.json and the sitemap
    hint = (
        "2 request(s) ended on HTTP 429 (Too Many Requests) or 430 (Shopify's "
        "rate-limit or security rejection)"
    )
    assert hint in " ".join(run.stdout.split())
    assert "--concurrent" in run.stdout
    assert "The store may be empty" not in run.stdout


@pytest.mark.parametrize("status", [500, 502, 503])
def test_diagnose_5xx(cli, status):
    routes = {products_url("store.com"): (status, ""), sitemap_url("store.com"): (status, "")}
    run = cli(routes, "store.com")

    assert run.exit_code == 1
    assert run.status()["urls"][0]["code"] == "unavailable"
    assert _single_status(run) == "unavailable (5xx)"
    assert "HTTP 5xx (server error)" in run.stdout


def test_diagnose_403_before_429(cli):
    """A store that refused (403) and also rate limited is reported as forbidden."""
    run = cli({products_url("store.com"): Seq([(403, ""), (429, "")])}, "store.com")

    assert _single_status(run) == "403 Forbidden"
    assert "HTTP 429" not in run.stdout


@pytest.mark.parametrize("rate_limited", ["products", "sitemap"])
def test_diagnose_429_before_404(cli, rate_limited):
    """A 429 wins over the other request's 404: retrying later may get past both."""
    url = products_url("store.com") if rate_limited == "products" else sitemap_url("store.com")
    run = cli({url: (429, "")}, "store.com")  # the other one 404s

    assert _single_status(run) == "rate limited (429)"
    assert "HTTP 404" not in run.stdout


def test_diagnose_recovered_429_then_404_is_not_found(cli):
    """A 429 the retry got past (it answered 404) isn't why the store failed."""
    run = cli({products_url("store.com"): Seq([(429, ""), (404, "")])}, "store.com")

    assert _single_status(run) == "404 Not Found"


def test_diagnose_429_before_5xx(cli):
    run = cli({products_url("store.com"): Seq([(503, ""), (429, "")])}, "store.com")

    assert _single_status(run) == "rate limited (429)"


def test_diagnose_recovered_429_is_not_blocking(cli):
    """A 429 that a retry got past (a later 2xx) doesn't hide the empty store."""
    routes = {
        products_url("store.com"): Seq([(429, ""), {"products": []}]),
        sitemap_url("store.com"): urlset(),
    }
    run = cli(routes, "store.com")

    assert _single_status(run) == "0 items"


def test_diagnose_429_then_timeout_is_rate_limited(cli):
    """Some 2xx, but 429s until --bail fired: rate limited, not timed out."""
    routes = {
        products_url("store.com"): (429, ""),
        sitemap_url("store.com"): urlset("https://store.com/products/hat"),
        "https://store.com/products/hat.json": Seq([(429, ""), (429, ""), hang]),
    }
    run = cli(routes, "--bail", "1", "store.com")

    assert _single_status(run) == "rate limited (429)"
    assert "Timed out after" not in run.stdout


def test_diagnose_robots_429_then_timeout_is_rate_limited(cli):
    """robots.txt's 429 isn't counted per status, but its pause still ran out --bail."""
    routes = {
        "https://store.com/robots.txt": (429, ""),
        products_url("store.com"): hang,
        sitemap_url("store.com"): hang,
    }
    run = cli(routes, "--bail", "1", "store.com")

    assert run.status()["urls"][0]["code"] == "rate_limited"
    assert "1 request(s) ended on HTTP 429" in run.stdout
    assert run.status()["urls"][0]["items"] == 0


def test_diagnose_robots_429_then_ok(cli):
    routes = merge({"https://store.com/robots.txt": (429, "")}, shop("store.com", 2))
    run = cli(routes, "store.com")

    assert _single_status(run) == "ok"


def test_diagnose_recovered_429_does_not_hide_timeout(cli):
    """A 429 that a retry got past isn't why the store timed out."""
    routes = {
        products_url("store.com"): Seq([(429, ""), {"products": []}]),
        sitemap_url("store.com"): hang,
    }
    run = cli(routes, "--bail", "1", "store.com")

    assert _single_status(run) == "timed out"
    assert "HTTP 429" not in run.stdout


def test_diagnose_recovered_403_is_not_blocking(cli):
    """A 403 the UA swap recovered from (a later 2xx) doesn't hide the timeout."""
    routes = {
        products_url("store.com"): Seq([(403, ""), {"products": []}]),
        sitemap_url("store.com"): hang,
    }
    run = cli(routes, "--bail", "1", "store.com")

    assert _single_status(run) == "timed out"
    assert "HTTP 403" not in run.stdout


def test_diagnose_fallback_404_is_not_blocking(cli):
    """products.json 404 followed by a working sitemap is the normal fallback."""
    routes = {
        sitemap_url("store.com"): urlset("https://store.com/products/hat"),
        "https://store.com/products/hat.json": hang,
    }
    run = cli(routes, "--bail", "1", "store.com")

    assert _single_status(run) == "timed out"
    assert "HTTP 404" not in run.stdout


def test_diagnose_fallback_404_then_sitemap_items(cli):
    routes = {
        sitemap_url("store.com"): urlset("https://store.com/products/hat"),
        "https://store.com/products/hat.json": {"product": {"id": 1, "handle": "hat"}},
    }
    run = cli(routes, "store.com")

    assert run.exit_code == 0
    assert _single_status(run) == "ok"


def test_diagnose_tls_error_hints_insecure(cli):
    """D14: a certificate failure gets its own status and an --insecure hint."""
    run = cli(unreachable("store.com", FetchTLSError("certificate verify failed")), "store.com")

    assert run.exit_code == 1
    assert run.status()["urls"][0]["code"] == "tls_error"
    assert "TLS certificate verification failed" in run.stdout
    assert "--insecure" in run.stdout
    assert "robots.txt couldn't be fetched" not in run.stdout


def test_proxy_that_refuses_gets_proxy_hint(cli, tmp_path, monkeypatch, recording_proxy):
    """#81, #127: a proxy answering 407 to CONNECT gets the credentials hint (real
    transport)."""
    proxy = recording_proxy(reject_connect=True)
    config_file = tmp_path / "config.yaml"
    config_file.write_text("network:\n  retries: 0\n")
    monkeypatch.setattr(cli_module, "FETCHER_FACTORY", None)
    out = tmp_path / "proxied"
    result = runner.invoke(
        app,
        ["scrape", "--no-throttle", "-c", str(config_file), "--proxy", proxy.url]
        + ["-o", str(out), "https://store.test"],
    )
    run = Run(result, out, tmp_path / "logs")

    assert run.exit_code == 1
    assert run.status()["urls"][0]["code"] == "no_response"
    hint = "the proxy refused its credentials (407); check the proxy URL"
    assert f"store.test: {hint}" in run.stdout
    assert run.status()["urls"][0]["hint"] == hint
    assert "No responses received" not in run.stdout
    assert "robots.txt couldn't be fetched" not in run.stdout


def _failed_store(host, status, *, via_proxy=False, by_status=None):
    return StoreResult(
        input_url=host,
        url=f"https://{host}",
        store=host,
        platform="shopify",
        items=0,
        status=status,
        complete=True,
        finish_reason="finished",
        responses_by_status=by_status or {},
        via_proxy=via_proxy,
    )


def test_summary_hints_proxy_407():
    stores = [_failed_store("a.com", StoreStatus.no_response, via_proxy=True, by_status={407: 2})]
    assert summary_hints(stores, Config()) == [
        "a.com: the proxy refused its credentials (407); check the proxy URL"
    ]


def test_summary_hints_proxy_tls_error_skips_insecure():
    stores = [_failed_store("a.com", StoreStatus.tls_error, via_proxy=True)]
    hints = summary_hints(stores, Config())
    assert hints == ["a.com: requests went through a proxy; check that it is reachable"]


def test_summary_hints_without_proxy_keep_generic_hints():
    stores = [
        _failed_store("a.com", StoreStatus.no_response),
        _failed_store("b.com", StoreStatus.tls_error),
    ]
    hints = summary_hints(stores, Config())
    assert len(hints) == 2
    assert "--insecure" in hints[0]
    assert hints[1].startswith("No responses received")


def test_summary_hints_generic_hint_only_for_stores_without_one():
    stores = [
        _failed_store("a.com", StoreStatus.no_response, via_proxy=True),
        _failed_store("b.com", StoreStatus.no_response),
    ]
    hints = summary_hints(stores, Config())
    assert hints[0].startswith("No responses received")
    assert hints[1] == "a.com: requests went through a proxy; check that it is reachable"


def test_summary_hints_skip_products_from_hint_of_errored_store_with_items():
    store = dataclasses.replace(
        _failed_store("store.com", StoreStatus.error),
        items=50,
        products_from="acme.myshopify.com",
    )
    assert not any("products came from" in h for h in summary_hints([store], Config()))


def test_summary_hints_keep_challenge_hint_of_errored_wix_store_with_items():
    store = dataclasses.replace(
        _failed_store("store.com", StoreStatus.error),
        platform="wix",
        items=50,
        products_from="product pages",
        challenge="managed",
    )
    assert store.hint is not None
    assert summary_hints([store], Config()) == [f"store.com: {store.hint}"]


STOP_NOTE = "stopped after 100 pages without a new product; 40 listed pages unread"


def _partial_store(host, items=3):
    return dataclasses.replace(
        _failed_store(host, StoreStatus.partial),
        platform="generic",
        items=items,
        complete=False,
        stop_note=STOP_NOTE,
    )


def _printed_summary(monkeypatch, stores, *, quiet=False):
    out = io.StringIO()
    monkeypatch.setattr(cli_module, "console", Console(file=out, width=200))
    cli_module._print_done(
        sum(s.items for s in stores),
        stores,
        show_counter=False,
        multi=len(stores) > 1,
        paths=[],
        quiet=quiet,
    )
    return out.getvalue()


def test_summary_prints_a_partial_stores_stop_note_under_its_host(monkeypatch):
    stores = [_partial_store("a.com"), dataclasses.replace(_partial_store("b.com"), stop_note=None)]
    lines = _printed_summary(monkeypatch, stores).splitlines()
    assert lines.index(f"  a.com: {STOP_NOTE}") > lines.index("  a.com: 3 items")
    assert not any(line.startswith("  b.com: stopped") for line in lines)


def test_quiet_summary_prints_a_partial_stores_stop_note(monkeypatch):
    printed = _printed_summary(monkeypatch, [_partial_store("a.com")], quiet=True)
    assert printed.splitlines() == [f"  a.com: {STOP_NOTE}"]


def test_summary_hints_list_a_stop_note_of_a_store_with_items():
    assert summary_hints([_partial_store("a.com")], Config()) == [f"a.com: {STOP_NOTE}"]


def test_summary_prints_the_stop_note_of_a_shopify_store_read_from_product_pages(monkeypatch):
    store = dataclasses.replace(
        _partial_store("a.com"), platform="shopify", products_from="product pages"
    )
    assert summary_hints([store], Config()) == [f"a.com: {STOP_NOTE}"]
    assert f"  a.com: {STOP_NOTE}" in _printed_summary(monkeypatch, [store]).splitlines()


def test_summary_hints_list_a_stop_note_of_a_complete_store():
    note = "7 of 40 listed product pages gave no item: 7 answered 404"
    store = dataclasses.replace(
        _partial_store("a.com"), status=StoreStatus.ok, complete=True, stop_note=note
    )
    assert summary_hints([store], Config()) == [f"a.com: {note}"]


def test_mixed_run_prints_failed_store_hint(cli):
    routes = merge(shop("ok.com", 2), {"https://woo.com/wp-json/": {"namespaces": ["wc/store/v1"]}})
    run = cli(routes, "https://ok.com", "https://woo.com")

    assert run.exit_code == 0
    assert "woo.com: looks like WooCommerce; use the woocommerce platform" in run.stdout
    assert "ok.com: 2 items" in run.stdout


def test_wrong_platform_hint_printed(cli):
    """A Shopify run against a WooCommerce store prints the probe's hint (§4.3)."""
    routes = {"https://store.com/wp-json/": {"namespaces": ["wc/store/v1"]}}
    run = cli(routes, "store.com")

    assert run.exit_code == 1
    assert "store.com: looks like WooCommerce; use the woocommerce platform" in run.stdout


def test_wrong_platform_hint_woocommerce_run(cli):
    routes = {"https://store.com/products.json": bulk(1)}
    run = cli(routes, "--platform", "woocommerce", "store.com")

    assert "store.com: looks like Shopify; use the shopify platform" in run.stdout


# --- Platform detection (--platform auto) ---


def generic_store(host: str, n: int) -> dict:
    """An unmarked store read as generic: n schema.org product pages in its sitemap."""
    pages = {
        f"https://{host}/p/{i}": product_page({"@type": "Product", "name": f"Product {i}"})
        for i in range(n)
    }
    return {sitemap_url(host): urlset(*pages), **pages}


def test_auto_run_names_the_detected_platform(cli):
    run = cli(shop("store.com", 3), "--platform", "auto", "store.com")

    assert run.exit_code == 0
    assert "Platform: shopify (detected)" in run.stdout
    [entry] = run.status()["urls"]
    assert (entry["platform"], entry["detection"], entry["hint"]) == ("shopify", "detected", None)


def test_auto_run_says_no_platform_was_detected(cli):
    run = cli(generic_store("store.com", 2), "--platform", "auto", "store.com")

    assert run.exit_code == 0
    assert "No platform detected; read as generic." in run.stdout
    [entry] = run.status()["urls"]
    assert (entry["platform"], entry["detection"], entry["hint"]) == (
        "generic",
        "not_detected",
        None,
    )


def test_explicit_platform_prints_no_detection_line(cli):
    run = cli(shop("store.com", 3), "--platform", "shopify", "store.com")

    assert "detected" not in run.stdout
    assert run.status()["urls"][0]["detection"] is None


def test_auto_multi_store_summary_names_each_platform(cli):
    routes = merge(shop("shop.com", 2), generic_store("plain.com", 1))
    run = cli(routes, "--platform", "auto", "https://shop.com", "https://plain.com")

    assert run.exit_code == 0
    assert "shop.com: 2 items (shopify)" in run.stdout
    assert "plain.com: 1 items (generic: no platform detected)" in run.stdout


def tokenless_bigcommerce(host: str, n: int) -> dict:
    """A BigCommerce store without a homepage token: n product pages in its sitemap."""
    home = '<html><head><meta name="platform" content="bigcommerce.stencil"></head></html>'
    return {
        **generic_store(host, n),
        f"https://{host}/": (200, home, {"content-type": "text/html"}),
    }


def test_auto_run_says_why_a_bigcommerce_store_was_read_as_generic(cli):
    run = cli(tokenless_bigcommerce("store.com", 2), "--platform", "auto", "store.com")

    assert run.exit_code == 0
    assert f"  {NO_TOKEN_NOTE}; read as generic." in run.stdout
    assert "(detected)" not in run.stdout
    assert "No platform detected" not in run.stdout
    assert run.stdout.count(NO_TOKEN_NOTE) == 1  # no hint repeats it once there are items
    [entry] = run.status()["urls"]
    assert (entry["platform"], entry["detection"], entry["suggested_platform"]) == (
        "generic",
        "detected",
        None,
    )
    assert entry["hint"] == f"{NO_TOKEN_NOTE}; read as a generic store"


def test_auto_summary_says_once_why_a_partial_store_was_read_as_generic(cli):
    routes = {**tokenless_bigcommerce("store.com", 2), "https://store.com/p/1": (503, "")}
    run = cli(routes, "--platform", "auto", "store.com")

    [entry] = run.status()["urls"]
    assert entry["stop_note"] is not None
    assert entry["hint"] == f"{NO_TOKEN_NOTE}; read as a generic store; {entry['stop_note']}"
    assert run.stdout.count(NO_TOKEN_NOTE) == 1
    assert f"store.com: {entry['stop_note']}" in run.stdout


def test_quiet_partial_store_keeps_the_fallback_reason_and_stop_note(cli):
    routes = {**tokenless_bigcommerce("store.com", 2), "https://store.com/p/1": (503, "")}
    run = cli(routes, "--quiet", "--platform", "auto", "store.com")

    [entry] = run.status()["urls"]
    assert entry["stop_note"] is not None
    warning = " ".join((run.stdout + run.stderr).split())
    assert warning.count(NO_TOKEN_NOTE) == 1
    assert entry["stop_note"] in warning


def test_auto_multi_store_summary_says_why_a_store_was_read_as_generic(cli):
    routes = merge(shop("shop.com", 2), tokenless_bigcommerce("bc.com", 1))
    run = cli(routes, "--platform", "auto", "https://shop.com", "https://bc.com")

    assert run.exit_code == 0
    assert "shop.com: 2 items (shopify)" in run.stdout
    assert f"bc.com: 1 items (generic: {NO_TOKEN_NOTE})" in run.stdout


def test_auto_tokenless_bigcommerce_store_blocked_by_robots_keeps_the_status_hint(cli):
    disallow = "".join(f"Disallow: {path}\n" for path in SITEMAP_PATHS)
    routes = {
        **tokenless_bigcommerce("store.com", 1),
        "https://store.com/robots.txt": (200, f"User-agent: *\n{disallow}"),
    }
    run = cli(routes, "--platform", "auto", "store.com")

    assert run.exit_code == 1
    assert "--ignore-robots" in run.stdout
    [entry] = run.status()["urls"]
    assert (entry["code"], entry["platform"], entry["detection"]) == (
        "robots_blocked",
        "generic",
        "detected",
    )
    assert entry["hint"].startswith(f"{NO_TOKEN_NOTE}; read as a generic store after ")
    assert entry["hint"].endswith("; name the store's platform if the detection is wrong")
    assert f"store.com: {entry['hint']}" in run.stdout


def test_auto_unmarked_store_blocked_by_robots_keeps_the_status_hint(cli):
    disallow = "".join(f"Disallow: {path}\n" for path in SITEMAP_PATHS)
    routes = {
        "https://store.com/robots.txt": (200, f"User-agent: *\n{disallow}"),
        "https://store.com/": (200, "<html></html>"),
    }
    run = cli(routes, "--platform", "auto", "store.com")

    assert run.exit_code == 1
    assert "--ignore-robots" in run.stdout
    assert "store.com: no platform detected; read as a generic store" in run.stdout
    [entry] = run.status()["urls"]
    assert (entry["code"], entry["platform"], entry["detection"]) == (
        "robots_blocked",
        "generic",
        "not_detected",
    )
    assert entry["hint"] == "no platform detected; read as a generic store"


def test_auto_unmarked_store_not_found_keeps_the_platform_hint(cli):
    run = cli({}, "--platform", "auto", "store.com")

    assert run.exit_code == 1
    assert "Check the URL and --platform flag." in run.stdout
    assert "store.com: no platform detected; read as a generic store" in run.stdout
    assert run.status()["urls"][0]["code"] == "not_found"


def test_auto_failed_detection_gets_the_detection_hint(cli):
    routes = merge(forbidden("store.com"), {"https://store.com/": (403, "")})
    run = cli(routes, "--platform", "auto", "store.com")

    assert run.exit_code == 1
    assert "no platform detected" not in run.stdout
    # The status's own advice stays beside the detection hint
    assert "actively blocking" in run.stdout
    assert "store.com: platform detection reached no verdict (" in run.stdout
    [entry] = run.status()["urls"]
    assert (entry["platform"], entry["detection"]) == ("auto", "failed")
    assert entry["hint"].startswith("platform detection reached no verdict (")


@pytest.mark.parametrize("flag", ["--collections", "--no-products"])
def test_auto_gives_no_upfront_shopify_only_warning(flag):
    result = runner.invoke(app, ["scrape", "--platform", "auto", flag])
    assert "has no effect" not in strip_ansi(result.stderr)


def test_auto_banner_shows_products_and_collections(cli):
    run = cli(shop("store.com", 1), "--platform", "auto", "store.com")

    assert "Platform: auto" in run.stdout
    assert "Products: True" in run.stdout
    assert "Collections: False" in run.stdout


def test_wix_banner_shows_collections_but_not_products(cli):
    run = cli(shop("store.com", 1), "--platform", "wix", "--collections", "store.com")

    assert "Platform: wix" in run.stdout
    assert "Collections: True" in run.stdout
    assert "Products:" not in run.stdout


def test_summary_hints_keep_status_hint_for_not_detected_store():
    store = dataclasses.replace(
        _failed_store("a.com", StoreStatus.robots_blocked),
        platform="generic",
        detection="not_detected",
    )
    hints = summary_hints([store], Config())
    assert hints[0].startswith("Likely blocked by robots.txt")
    assert hints[1] == "a.com: no platform detected; read as a generic store"


# --- Status file tests ---


def test_status_file_written_on_success(cli):
    run = cli(shop("store.com", 12), "https://store.com")

    data = run.status()
    assert data["items_scraped"] == 12
    assert data["finish_reason"] == "finished"
    assert data["duration_seconds"] >= 0
    assert data["log_file"] is not None
    assert data["urls"] == [
        {
            "url": "https://store.com",
            "items": 12,
            "status": "ok",
            "code": "ok",
            "platform": "shopify",
            "detection": None,
            "detection_seconds": None,
            "products_from": None,
            "identity_changes": 0,
            "proxy": None,
            "proxy_line": None,
            "proxy_changes": 0,
            "hint": None,
            "stop_note": None,
            "complete": True,
            "finish_reason": "finished",
            "suggested_platform": None,
            "robots_unreachable": [],
        }
    ]


def test_status_file_written_on_failure(cli):
    run = cli(forbidden("blocked.com"), "https://blocked.com")

    data = run.status()
    assert data["items_scraped"] == 0
    assert data["urls"][0]["status"] == "403 Forbidden"
    assert data["urls"][0]["code"] == "forbidden"
    assert run.data_files() == []  # no data file without items


def test_status_file_multi_url(cli):
    routes = merge(shop("ok.com", 10), forbidden("blocked.com"))
    run = cli(routes, "https://ok.com", "https://blocked.com")

    data = run.status()
    assert data["items_scraped"] == 10
    assert data["urls"][0]["status"] == "ok"
    assert data["urls"][1]["status"] == "403 Forbidden"


def test_status_file_records_hint(cli):
    routes = {"https://store.com/wp-json/": {"namespaces": ["wc/store/v1"]}}
    run = cli(routes, "store.com")

    [entry] = run.status()["urls"]
    assert entry["hint"] == "looks like WooCommerce; use the woocommerce platform"


def test_no_status_file_in_peek_mode(cli):
    run = cli(shop("store.com", 3), "--peek", "https://store.com")

    assert run.exit_code == 0
    assert not run.out.exists()


# --- Peek tests ---


def test_peek_prints_one_item_total(cli):
    """§3.10: --peek prints one item overall, even with several stores."""
    routes = merge(shop("store1.com", 5), shop("store2.com", 5))
    run = cli(routes, "--peek", "https://store1.com", "https://store2.com")

    assert run.exit_code == 0
    lines = run.result.stdout.splitlines()
    assert len(lines) == 1
    assert "product" in json.loads(lines[0])


def test_peek_creates_no_files_or_dirs(cli):
    """§3.10: --peek creates no output dirs (not even images/) and no log file."""
    run = cli(shop("store.com", 2), "--peek", "--images", "https://store.com")

    assert run.exit_code == 0
    assert not run.out.exists()
    assert list(run.log_dir.iterdir()) == []


def test_peek_downloads_no_images(cli):
    """§3.10: --peek disables image downloads."""
    product = {"id": 1, "handle": "hat", "images": [{"src": "https://cdn.store.com/hat.jpg"}]}
    run = cli(
        {products_url("store.com"): {"products": [product]}}, "--peek", "--images", "store.com"
    )

    item = json.loads(run.result.stdout)
    assert item["image_urls"] == []
    assert not any("cdn.store.com" in u for u in run.requests)


# --- Log file tests ---


def test_log_file_created(cli):
    run = cli(shop("store.com", 1), "https://store.com")

    (log_file,) = run.log_dir.iterdir()
    assert log_file.suffix == ".log"
    assert stem(log_file) == "store-com"
    assert "finished" in log_file.read_text()
    assert f"Log: {log_file}" in run.stdout


def test_no_log_file_in_peek_mode(cli):
    run = cli(shop("store.com", 1), "--peek", "https://store.com")

    assert run.exit_code == 0
    assert list(run.log_dir.iterdir()) == []


def test_status_file_log_path_matches(cli):
    run = cli(shop("store.com", 1), "https://store.com")

    (log_file,) = run.log_dir.iterdir()
    assert run.status()["log_file"] == str(log_file)


def test_zero_item_summary_names_log_file(cli):
    run = cli({}, "store.com")

    (log_file,) = run.log_dir.iterdir()
    assert f"Log: {log_file}" in run.stdout


# --- Output format tests ---


def test_csv_uses_fixed_columns(cli):
    """D2: CSV has fixed columns, so collection rows keep theirs."""
    routes = {
        **shop("store.com", 1),
        "https://store.com/collections.json?limit=250&page=1": {
            "collections": [{"id": 9, "handle": "all", "products_count": 1}]
        },
    }
    run = cli(routes, "-F", "csv", "--collections", "store.com")

    (path,) = run.data_files()
    assert path.suffix == ".csv"
    rows = list(csv.DictReader(path.read_text().splitlines()))
    assert len(rows) == 2
    collection_row = next(r for r in rows if r["kind"] == "collection")
    assert (collection_row["handle"], collection_row["products_count"]) == ("all", "1")
    assert collection_row["variant_id"] == ""


def test_csv_products_only_columns(cli):
    run = cli(shop("store.com", 2), "-F", "csv", "store.com")

    (path,) = run.data_files()
    # The same columns as the library's write_items()
    header = path.read_text().splitlines()[0].split(",")
    assert header == [c for c in COLUMNS if c != "image_paths"]


def test_csv_woocommerce_columns(cli):
    routes = {
        wc_url("shop.com"): [
            {
                "id": 1,
                "name": "A",
                "permalink": "https://shop.com/p/a",
                "prices": {"price": "500", "currency_minor_unit": 2},
            }
        ],
    }
    run = cli(routes, "-p", "woocommerce", "-F", "csv", "shop.com")

    (path,) = run.data_files()
    (row,) = csv.DictReader(path.read_text().splitlines())
    assert (row["platform"], row["id"], row["title"], row["price"]) == (
        "woocommerce",
        "1",
        "A",
        "5.00",
    )


def test_schema_native_with_csv_errors(cli):
    run = cli(shop("store.com", 1), "-F", "csv", "--schema", "native", "store.com")
    assert run.exit_code == 1
    assert "CSV is always unified" in run.stderr
    assert not run.out.exists() or not run.data_files()


def test_schema_unified_jsonl(cli):
    run = cli(shop("store.com", 2), "--schema", "unified", "store.com")
    assert run.exit_code == 0
    rows = run.items()
    assert {r["platform"] for r in rows} == {"shopify"}
    assert list(rows[0]) == [c for c in COLUMNS if c != "image_paths"]


def test_schema_from_config_file(cli, tmp_path):
    config = tmp_path / "c.yaml"
    config.write_text("output:\n  schema: unified\n")
    run = cli(shop("store.com", 1), "-c", str(config), "store.com")
    assert "variant_id" in run.items()[0]


def test_cli_csv_overrides_config_native_schema(cli, tmp_path):
    config = tmp_path / "c.yaml"
    config.write_text("output:\n  schema: native\n")
    run = cli(shop("store.com", 1), "-c", str(config), "-F", "csv", "store.com")
    assert run.exit_code == 0
    (path,) = run.data_files()
    assert path.read_text().startswith("platform,")


def test_peek_with_unified_schema_prints_rows(cli):
    run = cli(shop("store.com", 1), "--peek", "--schema", "unified", "store.com", output=False)
    record = json.loads(run.stdout.splitlines()[0])
    assert record["platform"] == "shopify"


def test_peek_with_csv_format_stays_native(cli):
    run = cli(shop("store.com", 1), "--peek", "-F", "csv", "store.com", output=False)
    assert "product" in json.loads(run.stdout.splitlines()[0])


def test_xlsx_output(cli):
    run = cli(shop("store.com", 2), "-F", "xlsx", "store.com")

    (path,) = run.data_files()
    assert path.suffix == ".xlsx"
    rows = read_rows(path)
    assert list(rows[0]) == [c for c in COLUMNS if c != "image_paths"]
    assert len(rows) == 2


def test_xlsx_without_xlsxwriter_fails_before_scraping(cli, monkeypatch):
    monkeypatch.setitem(sys.modules, "xlsxwriter", None)
    run = cli(shop("store.com", 1), "-F", "xlsx", "store.com")

    assert run.exit_code == 1
    assert "pip install 'shopify-spy[excel]'" in run.stderr
    assert not run.data_files()


def test_failed_output_write_still_writes_status(cli, monkeypatch):
    def fail(self):
        raise OSError("disk full")

    # Building the workbook fails; ItemWriter removes the partial file
    monkeypatch.setattr(xlsx_module.XlsxWriter, "close", fail)
    run = cli(shop("store.com", 2), "-F", "xlsx", "store.com")

    assert run.exit_code == 1
    assert "Could not write" in run.stderr and "disk full" in run.stderr
    status = run.status()
    assert (status["items_scraped"], status["output_error"]) == (2, "disk full")
    assert status["items_written"] == 0


@pytest.mark.parametrize("fmt", ["jsonl", "json", "csv", "xml", "xlsx"])
def test_failed_item_write_stops_the_run_and_writes_status(cli, monkeypatch, fmt):
    original = cli_module.ItemWriter.write

    def fail_second(self, item):
        if self.count == 1:
            raise OSError("disk full")
        original(self, item)

    monkeypatch.setattr(cli_module.ItemWriter, "write", fail_second)
    run = cli(shop("store.com", 5), "-F", fmt, "store.com")

    assert run.exit_code == 1
    assert "Could not write" in run.stderr and "disk full" in run.stderr
    assert "The 1 item(s) written before it are kept." in run.stderr
    status = run.status()
    assert (status["finish_reason"], status["output_error"]) == ("shutdown", "disk full")
    # The run stopped instead of scraping items it couldn't save
    assert status["items_written"] == 1 < status["items_scraped"] < 5
    (path,) = run.data_files()
    assert path.suffix == f".{fmt}"


def test_failed_write_and_close_report_both_errors(cli, monkeypatch):
    def fail_write(self, item):
        raise OSError("disk full")

    def fail_close(self):
        raise OSError("still full")

    monkeypatch.setattr(cli_module.ItemWriter, "write", fail_write)
    monkeypatch.setattr(cli_module.ItemWriter, "close", fail_close)
    run = cli(shop("store.com", 2), "-F", "jsonl", "store.com")

    assert run.exit_code == 1
    error = "disk full; then closing the file failed: still full"
    assert run.status()["output_error"] == error
    assert error in run.stderr
    assert "kept" not in run.stderr


def test_unwritable_output_path_fails_at_the_first_item(cli, monkeypatch):
    def fail(self, item):
        raise PermissionError("permission denied")

    monkeypatch.setattr(cli_module.ItemWriter, "_open", fail)
    run = cli(shop("store.com", 3), "-F", "xlsx", "store.com")

    assert run.exit_code == 1
    assert run.status()["output_error"] == "permission denied"
    assert run.status()["items_written"] == 0
    assert "kept" not in run.stderr
    assert not run.data_files()


# --- finish_reason tests (status file) ---


def test_finish_reason_normal(cli):
    run = cli(shop("store.com", 1), "store.com")
    assert run.status()["finish_reason"] == "finished"


def test_finish_reason_item_limit(cli):
    run = cli(shop("store.com", 5), "--limit", "5", "store.com")
    assert run.status()["finish_reason"] == "item_limit"


def test_finish_reason_crawler_failed(cli):
    routes = merge(shop("ok.com", 5), broken("broken.com"))
    run = cli(routes, "ok.com", "broken.com")
    assert run.status()["finish_reason"] == "crawler_failed"


def test_finish_reason_bail_takes_priority(cli):
    """bail takes priority even when another store finished normally."""
    routes = merge(
        shop("ok.com", 3),
        {products_url("slow.com"): {"products": []}, sitemap_url("slow.com"): hang},
    )
    run = cli(routes, "--bail", "1", "ok.com", "slow.com")

    data = run.status()
    assert data["finish_reason"] == "bail"
    assert run.exit_code == 0


def _store(items: int, finish_reason: str) -> StoreResult:
    return StoreResult(
        input_url="s.com",
        url="https://s.com",
        store="s.com",
        platform="shopify",
        items=items,
        status=StoreStatus.ok if items else StoreStatus.empty,
        complete=finish_reason == "finished",
        finish_reason=finish_reason,
    )


def test_finish_reason_item_limit_derivation():
    """The run-level reason the CLI writes, derived from store results."""
    assert run_finish_reason([_store(5, "item_limit")]) == "item_limit"
    assert run_finish_reason([_store(3, "finished")]) == "finished"
    assert run_finish_reason([_store(3, "finished"), _store(0, "bail")]) == "bail"
    assert run_finish_reason([_store(3, "error"), _store(0, "bail")]) == "crawler_failed"


def test_finish_reason_item_limit_needs_a_store_at_its_limit():
    # Plan §3.10: the Scrapy CLI compared the run total with the per-store limit, so
    # two stores with 3 items each and --limit 5 reported "item_limit"
    stores = [_store(3, "finished"), _store(3, "finished")]
    assert run_finish_reason(stores) == "finished"


def test_unknown_config_key_exits_1_naming_it(cli, tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("scrape:\n  limt: 1\n")
    run = cli({}, "--config", str(config_file), "https://shop.example.com")
    assert run.exit_code == 1
    err = strip_ansi(run.stderr)
    assert "scrape.limt" in err and "did you mean 'limit'?" in err
    assert "Traceback" not in err
    assert not run.fetchers


def test_url_prompt_goes_to_stderr(monkeypatch, capsys):
    # --peek prints JSONL on stdout, so a prompt there would come before the item
    class Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", Terminal("https://shop.example.com\n"))
    assert get_urls(None, None) == ["https://shop.example.com"]
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "store URL" in captured.err


def test_paths_with_markup_characters_print_as_typed(cli, tmp_path):
    out = tmp_path / "run[/batch]" / "[bold]x"
    run = cli(shop("shop.test", 1), "shop.test", "-o", str(out), output=False)
    assert run.exit_code == 0, run.stderr
    assert f"Output: {out}" in run.stdout.replace("\n", "")


def test_init_paths_with_markup_characters_print_as_typed(tmp_path):
    config_file = tmp_path / "run[/batch]" / "config.yaml"
    for args in ([], ["--force"]):
        result = runner.invoke(app, ["init", *args, str(config_file)])
        assert result.exit_code == 0, result.output
        assert str(config_file) in strip_ansi(result.stdout).replace("\n", "")
    result = runner.invoke(app, ["init", str(config_file)])
    assert result.exit_code == 1
    assert str(config_file) in strip_ansi(result.stdout).replace("\n", "")


# --- Input errors and precedence (#127) ---


def error_lines(run) -> list[str]:
    return [line for line in run.stderr.splitlines() if line.strip()]


@pytest.mark.parametrize(
    ("option", "value", "message"),
    [
        ("--limit", "0", "Input should be greater than or equal to 1"),
        ("--concurrent", "0", "Input should be greater than or equal to 1"),
        ("--max-stores", "0", "Input should be greater than or equal to 1"),
        ("--bail", "-1", "Input should be greater than or equal to 0"),
    ],
)
def test_invalid_option_value_is_a_one_line_usage_error(cli, option, value, message):
    run = cli(shop("store.com", 1), option, value, "store.com")
    assert run.exit_code == 2
    assert error_lines(run) == [f"Error: Invalid value for {option}: {message}"]
    assert "Traceback" not in run.stderr + run.stdout
    assert "ValidationError" not in run.stderr + run.stdout
    assert run.fetchers == []


@pytest.mark.parametrize("content", [b"\xff\xfeshop.com\n", b"shop.com\n\xff\n"])
def test_non_utf8_url_file_is_a_one_line_usage_error(cli, tmp_path, content):
    path = tmp_path / "urls.txt"
    path.write_bytes(content)
    run = cli(shop("shop.com", 1), "-f", str(path))
    assert run.exit_code == 2
    [line] = error_lines(run)
    assert line.startswith(f"Error: --url-file {path} is not UTF-8 text (")
    assert "Traceback" not in run.stderr + run.stdout
    assert run.fetchers == []


def test_unreadable_url_file_is_a_one_line_usage_error(cli, tmp_path, monkeypatch):
    path = tmp_path / "urls.txt"
    path.write_text("shop.com\n")

    def refuse(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(cli_module, "read_url_file", refuse)
    run = cli(shop("shop.com", 1), "-f", str(path))
    assert run.exit_code == 2
    assert error_lines(run) == [f"Error: Could not read --url-file {path}: Permission denied"]


def config_with(tmp_path, text: str) -> str:
    path = tmp_path / "spy.yaml"
    path.write_text(text)
    return str(path)


def test_cli_limit_overrides_an_invalid_config_limit(cli, tmp_path):
    config = config_with(tmp_path, "scrape:\n  limit: 0\n")
    run = cli(shop("store.com", 3), "-c", config, "--limit", "1", "store.com")
    assert run.exit_code == 0, run.stderr
    assert len(run.items()) == 1


def test_invalid_config_limit_without_an_override_is_a_config_error(cli, tmp_path):
    config = config_with(tmp_path, "scrape:\n  limit: 0\n")
    run = cli(shop("store.com", 3), "-c", config, "store.com")
    assert run.exit_code == 1
    assert "Error: Invalid config file:" in run.stderr
    assert "Traceback" not in run.stderr


def test_invalid_cli_value_with_a_valid_config_is_a_usage_error(cli, tmp_path):
    config = config_with(tmp_path, "scrape:\n  limit: 5\n")
    run = cli(shop("store.com", 3), "-c", config, "--limit", "0", "store.com")
    assert run.exit_code == 2
    assert error_lines(run) == [
        "Error: Invalid value for --limit: Input should be greater than or equal to 1"
    ]


def test_schema_option_overrides_a_config_schema_field_name(cli, tmp_path):
    config = config_with(tmp_path, "output:\n  schema_: unified\n")
    run = cli(shop("store.com", 1), "-c", config, "--schema", "native", "store.com")
    assert run.exit_code == 0, run.stderr


def test_invalid_cli_value_and_config_value_are_both_reported(cli, tmp_path):
    config = config_with(tmp_path, "network:\n  concurrent_requests: 0\n")
    run = cli(shop("store.com", 3), "-c", config, "--limit", "0", "store.com")
    assert run.exit_code == 2
    assert "Error: Invalid value for --limit" in run.stderr
    assert "Error: Invalid config file:" in run.stderr
    assert "concurrent_requests" in run.stderr


@pytest.mark.parametrize("text", ["- a\n", "shop.com other.com\n"])
@pytest.mark.parametrize("extra", [[], ["--limit", "1"]])
def test_non_mapping_config_file_is_a_config_error(cli, tmp_path, text, extra):
    run = cli(shop("store.com", 1), "-c", config_with(tmp_path, text), *extra, "store.com")
    assert run.exit_code == 1
    assert "Error: Invalid config file:" in run.stderr
    assert "Traceback" not in run.stderr + run.stdout


@pytest.mark.parametrize("raw", [b"scrape: [\n", b"scrape:\n  limit: \xff\n"])
def test_unparsable_config_file_is_a_config_error(cli, tmp_path, raw):
    path = tmp_path / "spy.yaml"
    path.write_bytes(raw)
    run = cli(shop("store.com", 1), "-c", str(path), "store.com")
    assert run.exit_code == 1
    [line] = error_lines(run)
    assert line.startswith("Error: Invalid config file: ")
    assert "Traceback" not in run.stderr + run.stdout


def test_peek_overrides_an_invalid_config_limit(cli, tmp_path):
    config = config_with(tmp_path, "scrape:\n  limit: 0\n")
    run = cli(shop("store.com", 3), "-c", config, "--peek", "store.com", output=False)
    assert run.exit_code == 0, run.stderr
    assert len(run.stdout.splitlines()) == 1


@pytest.mark.parametrize("with_file", [False, True])
def test_malformed_url_argument_is_a_usage_error(cli, tmp_path, with_file):
    extra = ["-f", write_url_file(tmp_path, "store.com")] if with_file else []
    run = cli(shop("store.com", 1), *extra, "https://[bad")
    assert run.exit_code == 2
    assert error_lines(run) == ["Error: Invalid store URL: https://[bad"]
    assert run.fetchers == []
    assert not run.out.exists()


@pytest.mark.parametrize("blank", ["", " "])
def test_blank_url_argument_falls_back_to_url_file(cli, tmp_path, blank):
    run = cli(shop("store.com", 1), blank, "-f", write_url_file(tmp_path, "store.com"))
    assert run.exit_code == 0, run.stderr
    assert run.status()["urls"][0]["url"] == "store.com"


def test_padded_url_argument_is_stripped(cli):
    run = cli(shop("store.com", 1), " store.com ")
    assert run.exit_code == 0, run.stderr
    assert run.status()["urls"][0]["url"] == "store.com"


def test_positional_urls_and_url_file_are_combined(cli, tmp_path):
    routes = merge(shop("a.com", 1), shop("b.com", 1), shop("c.com", 1))
    run = cli(routes, "a.com", "b.com", "-f", write_url_file(tmp_path, "c.com"))
    assert run.exit_code == 0, run.stderr
    assert [u["url"] for u in run.status()["urls"]] == ["a.com", "b.com", "c.com"]


def test_get_urls_combines_arguments_and_file(tmp_path):
    path = write_url_file(tmp_path, "c.com")
    assert get_urls(["a.com", " "], Path(path)) == ["a.com", "c.com"]


def test_peek_with_verbose_logs_debug_to_stderr(cli):
    run = cli(shop("store.com", 3), "--peek", "--verbose", "store.com", output=False)
    assert run.exit_code == 0, run.stderr
    [line] = run.stdout.splitlines()
    assert isinstance(json.loads(line), dict)
    assert "DEBUG" in run.stderr


def test_verbose_with_quiet_still_conflicts(cli):
    run = cli(shop("store.com", 1), "-v", "-q", "store.com")
    assert run.exit_code == 1
    assert "Cannot use both --verbose and --quiet" in run.stderr


# --- --quiet, output paths and run artifacts (#127) ---


def test_quiet_success_prints_nothing(cli):
    run = cli(shop("store.com", 3), "--quiet", "store.com")
    assert run.exit_code == 0
    assert run.stdout == ""
    assert run.stderr == ""
    assert len(run.items()) == 3


def test_quiet_still_prints_the_failed_store_warning(cli):
    run = cli(merge(shop("a.com", 2), broken("b.com")), "--quiet", "a.com", "b.com")
    assert run.exit_code == 0
    assert "Warning: 1 store(s) failed with an error." in run.stdout + run.stderr
    assert "Done" not in run.stdout
    assert "Scraping" not in run.stdout


def test_quiet_still_prints_a_store_without_items_and_its_hint(cli):
    routes = merge(shop("a.com", 2), {"https://woo.com/wp-json/": {"namespaces": ["wc/store/v1"]}})
    run = cli(routes, "--quiet", "a.com", "woo.com")
    assert run.exit_code == 0
    assert "Warning: woo.com: " in run.stdout
    assert "woo.com: looks like WooCommerce; use the woocommerce platform" in run.stdout
    assert "a.com" not in run.stdout
    assert "Done" not in run.stdout


def test_quiet_still_prints_the_zero_item_warning(cli):
    run = cli(forbidden("store.com"), "--quiet", "store.com")
    assert run.exit_code == 1
    assert "Warning: Scraped 0 items." in run.stdout
    assert "HTTP 403" in run.stdout
    assert "Log: " in run.stdout


def test_no_images_ignores_a_file_where_images_would_go(cli):
    run = cli(shop("store.com", 1), "store.com")  # creates the output directory
    images = run.out / "images"
    images.write_text("not a directory")
    run = cli(shop("store.com", 1), "--no-images", "store.com")
    assert run.exit_code == 0, run.stderr
    assert images.is_file()


def test_images_creates_the_images_directory(cli):
    run = cli(shop("store.com", 1), "--images", "store.com")
    assert run.exit_code == 0, run.stderr
    assert (run.out / "images").is_dir()


def test_images_with_a_file_in_the_way_is_an_error(cli, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "images").write_text("not a directory")
    run = cli(shop("store.com", 1), "--images", "store.com")
    assert run.exit_code == 1
    [line] = error_lines(run)
    assert line.startswith(f"Error: Could not create {out / 'images'}: ")
    assert run.fetchers == []


# --- Run file names ---

WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{dev}{n}" for dev in ("COM", "LPT") for n in range(10)
}


def assert_portable_file_name(file_name: str) -> None:
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", file_name), file_name
    assert not set('<>:"/\\|?*') & set(file_name)
    assert file_name.split(".", 1)[0].upper() not in WINDOWS_RESERVED


@pytest.mark.parametrize(
    ("urls", "expected"),
    [
        (["https://store.com"], "store-com"),
        (["store.com/collections/all"], "store-com"),
        (["https://allbirds.co.uk"], "allbirds-co-uk"),
        (["https://www.Store.com"], "store-com"),
        (["https://bücher.de"], "xn--bcher-kva-de"),
        (["http://127.0.0.1:8080"], "127-0-0-1-8080"),
        (["http://[::1]:8080"], "1-8080"),
        (["https://a-b.com"], "a-b-com"),
        (["a.com", "b.com", "c.com"], "a-com+2"),
        (
            [f"https://allbirds.{tld}" for tld in ("com", "co.uk", "ca", "de", "com.au")],
            "allbirds-com+4",
        ),
        (["a.com", "a.com/shop"], "a-com"),
        (["a.com", "www.a.com", "b.com"], "a-com+1"),
        (["a.b.com", "a-b.com"], "a-b-com+1"),
        (["https://" + "a" * 250 + ".com"], "a" * 100),
        (["https://" + "a" * 250 + ".com", "b.com"], "a" * 98 + "+1"),
        (["https://" + "a" * 98 + ".com", "b.com"], "a" * 98 + "+1"),
        # Labels too long for the idna codec fall back to the raw host
        (["https://" + "ü" * 70], "store"),
        (["https://" + "ü" * 70 + ".de"], "de"),
    ],
)
def test_run_name_is_the_normalized_host(urls, expected):
    name = cli_module._run_name(urls, None)
    assert name == expected
    assert len(name) <= 100
    assert re.fullmatch(r"[a-z0-9][a-z0-9+-]*", name)
    for suffix in (".jsonl", "_status.json", ".log"):
        assert_portable_file_name(f"{name}_2024-01-15T10-30-00+00-00-2{suffix}")


@pytest.mark.parametrize("name", ["weekly", "weekly.v2", "a" * 100, "Shop_1+2"])
def test_run_name_keeps_a_chosen_name(name):
    assert cli_module._run_name(["https://store.com", "b.com"], name) == name
    assert_portable_file_name(f"{name}_2024-01-15T10-30-00+00-00.jsonl")


def run_files(run: Run) -> list[Path]:
    return [*run.data_files(), *run.out.glob("status/*"), *run.log_dir.iterdir()]


def test_run_files_share_the_store_host_stem(cli):
    run = cli(shop("store.com", 1), "https://store.com")
    assert run.exit_code == 0
    [data] = run.data_files()
    [status] = run.out.glob("status/*_status.json")
    [log] = run.log_dir.iterdir()
    assert {stem(p) for p in (data, status, log)} == {"store-com"}
    assert data.name.removesuffix(".jsonl") == status.name.removesuffix("_status.json")
    assert data.name.removesuffix(".jsonl") == log.name.removesuffix(".log")
    assert run.status()["data_file"] == str(data)
    assert run.status()["log_file"] == str(log)


def test_run_files_name_the_first_host_and_a_count(cli):
    run = cli(merge(shop("a.com", 1), shop("b.com", 1)), "https://a.com", "https://b.com")
    assert run.exit_code == 0
    assert {stem(p) for p in run_files(run)} == {"a-com+1"}


def test_name_option_names_the_run_files(cli):
    run = cli(shop("store.com", 1), "--name", "weekly", "https://store.com")
    assert run.exit_code == 0
    files = run_files(run)
    assert len(files) == 3
    assert {stem(p) for p in files} == {"weekly"}


def test_config_file_names_the_run_files(cli, tmp_path):
    config_file = tmp_path / "spy.yaml"
    config_file.write_text("output:\n  name: weekly\n")
    run = cli(shop("store.com", 1), "-c", str(config_file), "-p", "shopify", "store.com")
    assert run.exit_code == 0
    assert {stem(p) for p in run_files(run)} == {"weekly"}


@pytest.mark.parametrize(
    ("option", "expected"), [(["--name", "daily"], "daily"), (["--name", ""], "weekly")]
)
def test_name_option_beats_the_config_file_unless_blank(cli, tmp_path, option, expected):
    config_file = tmp_path / "spy.yaml"
    config_file.write_text("output:\n  name: weekly\n")
    run = cli(shop("store.com", 1), "-c", str(config_file), "-p", "shopify", *option, "store.com")
    assert run.exit_code == 0
    assert {stem(p) for p in run_files(run)} == {expected}


@pytest.mark.parametrize("config", [None, "output:\n  name: ''\n"])
def test_blank_name_gives_the_host(cli, tmp_path, config):
    args = ["--name", ""]
    if config is not None:
        config_file = tmp_path / "spy.yaml"
        config_file.write_text(config)
        args = ["-c", str(config_file), "-p", "shopify"]
    run = cli(shop("store.com", 1), *args, "store.com")
    assert run.exit_code == 0
    assert {stem(p) for p in run_files(run)} == {"store-com"}


def test_platform_is_not_in_the_run_file_names(cli):
    run = cli(shop("store.com", 1), "--platform", "shopify", "https://store.com")
    assert run.exit_code == 0
    assert {stem(p) for p in run_files(run)} == {"store-com"}


@pytest.mark.parametrize(
    "value",
    [
        "a/b",
        "a\\b",
        "a:b",
        "a b",
        "-x",
        ".hidden",
        "..",
        "weekly\n",
        "nul.x",
        "CON.weekly",
        "com1",
        "a" * 101,
        "wöchentlich",
    ],
)
def test_invalid_name_option_is_a_usage_error(cli, value):
    run = cli(shop("store.com", 1), "--name", value, "https://store.com")
    assert run.exit_code == 2
    [line] = error_lines(run)
    assert line.startswith("Error: Invalid value for --name: ")
    assert not run.out.exists()
    assert list(run.log_dir.iterdir()) == []
    assert run.fetchers == []


def test_invalid_name_in_the_config_file_is_an_error(cli, tmp_path):
    config_file = tmp_path / "spy.yaml"
    config_file.write_text('output:\n  name: "a b"\n')
    run = cli(shop("store.com", 1), "-c", str(config_file), "-p", "shopify", "store.com")
    assert run.exit_code == 1
    assert run.stderr.startswith("Error: Invalid config file")
    assert "output.name" in run.stderr
    assert run.stderr.count("Error") == 1
    assert not run.out.exists()
    assert run.fetchers == []


def test_peek_with_a_name_writes_nothing(cli):
    run = cli(shop("store.com", 1), "--peek", "--name", "x", "https://store.com")
    assert run.exit_code == 0
    assert not run.out.exists()
    assert list(run.log_dir.iterdir()) == []


def test_reserve_stem_gives_a_second_run_in_the_same_second_its_own_name(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    base = "store-com_2026-01-01T00-00-00+00-00"
    first = cli_module._reserve_stem(base, tmp_path, ".jsonl", log_dir)
    second = cli_module._reserve_stem(base, tmp_path, ".jsonl", log_dir)
    assert (first, second) == (base, f"{base}-2")
    assert (log_dir / f"{base}.log").exists()
    assert (log_dir / f"{base}-2.log").exists()


def test_reserve_stem_skips_a_name_taken_in_the_output_directory(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (tmp_path / "status").mkdir()
    (tmp_path / "status" / "run_status.json").write_text("{}")
    assert cli_module._reserve_stem("run", tmp_path, ".jsonl", log_dir) == "run-2"


def test_run_prints_the_exact_paths_of_its_files(cli):
    run = cli(shop("store.com", 2), "store.com")
    assert run.exit_code == 0
    [data] = run.data_files()
    [status] = run.out.glob("status/*_status.json")
    [log] = run.log_dir.glob("*.log")
    assert f"Data: {data}" in run.stdout
    assert f"Status: {status}" in run.stdout
    assert f"Log: {log}" in run.stdout
    assert run.status()["data_file"] == str(data)


@pytest.mark.parametrize("routes", [shop("store.com", 2), forbidden("store.com")])
def test_run_paths_stay_on_one_line_in_a_narrow_console(cli, monkeypatch, routes):
    monkeypatch.setattr(cli_module, "console", Console(width=40))
    run = cli(routes, "store.com")
    [status] = run.out.glob("status/*_status.json")
    [log] = run.log_dir.glob("*.log")
    assert f"Status: {status}" in run.stdout
    assert f"Log: {log}" in run.stdout


def test_runs_in_the_same_second_get_distinct_files(cli, monkeypatch):
    class FrozenTime:
        @staticmethod
        def now(tz=None):
            return datetime(2026, 1, 1, tzinfo=tz)

    monkeypatch.setattr(cli_module, "datetime", FrozenTime)
    cli(shop("store.com", 1), "store.com")
    run = cli(shop("store.com", 1), "store.com")
    assert len(run.data_files()) == 2
    assert len(list(run.out.glob("status/*_status.json"))) == 2
    assert len(list(run.log_dir.glob("*.log"))) == 2
    assert any(p.stem.endswith("-2") for p in run.data_files())


def test_status_file_records_store_finish_reason_and_completeness(cli):
    run = cli(shop("store.com", 5), "--limit", "2", "store.com")
    [entry] = run.status()["urls"]
    assert entry["complete"] is False
    assert entry["finish_reason"] == "item_limit"
    assert entry["suggested_platform"] is None
    assert entry["robots_unreachable"] == []
    assert run.status()["finish_reason"] == "item_limit"


@pytest.mark.parametrize("quiet", [[], ["--quiet"]])
def test_unreachable_robots_is_noted_in_the_summary_and_status(cli, quiet):
    routes = merge(shop("store.com", 2), {"https://store.com/robots.txt": (503, "<html></html>")})
    run = cli(routes, *quiet, "store.com")
    assert run.exit_code == 0
    note = (
        "store.com: robots.txt couldn't be fetched for https://store.com; its rules weren't applied"
    )
    assert note in run.stdout
    assert run.status()["urls"][0]["robots_unreachable"] == ["https://store.com"]


def test_dead_store_gets_no_robots_note(cli):
    run = cli(unreachable("dead.com"), "dead.com")
    assert run.exit_code == 1
    assert run.status()["urls"][0]["code"] == "no_response"
    assert run.status()["urls"][0]["robots_unreachable"] == ["https://dead.com"]
    assert "robots.txt couldn't be fetched" not in run.stdout
