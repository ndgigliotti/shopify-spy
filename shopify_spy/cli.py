"""Command-line interface for Shopify Spy, built on the public library API."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
import re
import signal
import sys
import time
from collections.abc import Callable, Container
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, NoReturn

import platformdirs
import typer
from rich.console import Console
from rich.markup import escape
from typer.core import MarkupMode, TyperCommand, TyperGroup

from shopify_spy._api import DOCS_URL, AsyncScrapeRun, scrape_async
from shopify_spy._config import (
    MAX_RUN_NAME,
    Config,
    ConfigError,
    NetworkConfig,
    OutputFormat,
    OutputSchema,
    Platform,
    create_default_config,
    find_config_file,
    read_config_file,
    validate_config,
)
from shopify_spy._export import (
    EXTENSIONS,
    UNIFIED_ONLY_FORMATS,
    ItemWriter,
    schema_for,
    unified_records,
    write_status,
)
from shopify_spy._fetch import (
    DEFAULT_IMPERSONATE,
    IMPERSONATE_PROFILES,
    FetcherFactory,
    ca_locations,
    check_proxy_support,
    validate_impersonate,
    validate_proxy,
)
from shopify_spy._flatten import default_columns
from shopify_spy._proxies import parse_proxy_lines
from shopify_spy._results import (
    _PLATFORM_NAMES,
    RunResult,
    StoreResult,
    StoreStatus,
    fallback_hint,
    read_as_generic,
)
from shopify_spy._skill import SkillInstallError, bundled_skill_dir
from shopify_spy._skill import install as install_skill
from shopify_spy._utils import (
    blank_to_none,
    is_valid_url,
    normalize_url,
    read_url_file,
    split_valid_urls,
)
from shopify_spy._xlsx import require_xlsxwriter

if TYPE_CHECKING:
    # Typer 0.27 vendors Click as typer._click and no longer installs it
    import click

# Shown under --help so agents find the Python API, not just the CLI. Help text is
# plain: Rich mode escapes it, so it reads the same in both renderers.
LIBRARY_EPILOG = (
    "Also a Python library: import shopify_spy as spy; "
    "spy.scrape(urls) yields items as dicts (options: help(spy.scrape)). "
    "Run a script without installing anything: "
    "uv run --with 'shopify-spy>=0.8' python script.py"
)
# Whole pages, not headings: installed help keeps these links for good
DOCS_EPILOG = (
    f"Docs: {DOCS_URL}/cli.md (options, config, proxies), "
    f"{DOCS_URL}/platforms.md (how each platform is read), "
    f"{DOCS_URL}/output.md (files and item shapes), "
    f"{DOCS_URL}/troubleshooting.md (store statuses and exit codes), "
    f"{DOCS_URL}/library.md (the Python API)."
)

# Wide enough that piped help never wraps; an agent reads whole lines better than a
# 78-column reflow
_PLAIN_HELP_WIDTH = 10_000
CONTEXT_SETTINGS: dict[str, Any] = {
    "help_option_names": ["-h", "--help"],
    "max_content_width": _PLAIN_HELP_WIDTH,
    "terminal_width": _PLAIN_HELP_WIDTH,
}

SCRAPE_PANEL = "What to scrape"
OUTPUT_PANEL = "Output"
NETWORK_PANEL = "Network"
RUN_PANEL = "Run control"


def use_rich_help() -> bool:
    """Whether help and usage errors render with Rich: only when stdout is a terminal.

    Decided at render time, not import. Typer forces Rich when FORCE_COLOR, PY_COLORS
    or GITHUB_ACTIONS is set, which gives CI and agent harnesses boxed help truncated
    at 80 columns; this ignores them. Tests patch it to force either mode.
    """
    return sys.stdout.isatty()


def _escaped(obj: Any, *attrs: str) -> Any:
    shown = copy.copy(obj)
    for attr in attrs:
        if getattr(shown, attr, None):
            setattr(shown, attr, escape(getattr(shown, attr)))
    return shown


class _AdaptiveHelp:
    """Rich help in a terminal, plain Click help otherwise (see ``use_rich_help``)."""

    @property
    def rich_markup_mode(self) -> MarkupMode:
        # TYPER_USE_RICH=0 clears HAS_RICH and Typer then renders plain Click help,
        # which must not get the Rich-escaped text
        return "rich" if typer.core.HAS_RICH and use_rich_help() else None

    @rich_markup_mode.setter
    def rich_markup_mode(self, value: MarkupMode) -> None:
        """Ignored: Typer sets the mode at construction; it's decided per render."""

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        if self.rich_markup_mode is None:
            return super().format_help(ctx, formatter)  # type: ignore[misc]
        # Rich would read shopify-spy[excel] as a style tag and drop it
        shown = _escaped(self, "help", "epilog")
        shown.params = [_escaped(param, "help") for param in shown.params]
        return super(_AdaptiveHelp, shown).format_help(ctx, formatter)


class _HelpGroup(_AdaptiveHelp, TyperGroup):
    pass


class _HelpCommand(_AdaptiveHelp, TyperCommand):
    def format_options(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """List options under their Rich panel names, in the order Rich shows them."""
        sections: dict[str, list[tuple[str, str]]] = {"Arguments": [], "Options": []}
        for param in self.get_params(ctx):
            record = param.get_help_record(ctx)
            if record is None:
                continue
            # not isinstance(click.Argument): Typer 0.27 has its own vendored Click
            default = "Arguments" if param.param_type_name == "argument" else "Options"
            panel = getattr(param, "rich_help_panel", None) or default
            sections.setdefault(panel, []).append(record)
        for name, records in sections.items():
            if records:
                with formatter.section(name):
                    formatter.write_dl(records)


app = typer.Typer(
    name="shopify-spy",
    cls=_HelpGroup,
    help=(
        "Scrape product and collection data from Shopify, WooCommerce, Magento, "
        "BigCommerce and other stores."
    ),
    epilog=f"{LIBRARY_EPILOG}\n\n{DOCS_EPILOG}",
    no_args_is_help=True,
    context_settings=CONTEXT_SETTINGS,
)
console = Console()
# Warnings go to stderr so they don't mix with --peek's JSONL on stdout
err_console = Console(stderr=True)
logger = logging.getLogger("shopify_spy")

# Test hook: a transport factory to use instead of HTTP
FETCHER_FACTORY: FetcherFactory | None = None

# Help shows the built-in defaults; CLI options default to None so a config can
# override them
_DEFAULTS = Config()


def _on_off(value: bool) -> str:
    return "on" if value else "off"


def _dir_text(path: Path) -> str:
    text = path.as_posix()
    return text if path.is_absolute() or text.startswith((".", "~")) else f"./{text}"


_OUTPUT_DIR = _dir_text(_DEFAULTS.output.dir)
_IMAGES_DIR = f"<output>/{_DEFAULTS.output.images_subdir}/full/"

SCRAPE_EPILOG = "\n\n".join(
    [
        "Examples:",
        "spy scrape --peek https://example.com  (print one item as JSONL to learn its "
        "shape; writes nothing)",
        f"spy scrape --limit 10 https://example.com  (10 items into {_OUTPUT_DIR}/data/)",
        "spy scrape --output ./shops --format csv https://a.com https://b.com  "
        "(every item of two stores, as CSV)",
        "Results: items go to <output>/data/; each run also writes a status file (every "
        f"store's status and item count) to <output>/status/, and images to {_IMAGES_DIR}. "
        "Files are named after the store's host (the first host and a count of the others "
        "for several stores, or --name) and the run's UTC start time, as "
        "allbirds-com_2024-01-15T10-30-00+00-00.jsonl. --peek writes nothing.",
        "Exit status: 0 when any store produced items (failed stores are listed); 1 when "
        "none did, the output couldn't be written, or the input was invalid (no URLs or "
        "no valid --url-file lines, a bad --proxy, --proxy-file or --impersonate, an "
        "invalid config file, --verbose with --quiet, a missing excel extra, --impersonate "
        "with --user-agent, --proxy with --proxy-file); 2 for a usage error: an unknown "
        "option, an option value out of range such as --limit 0, a malformed URL "
        "argument, a missing --proxy-file, or a --url-file that can't be read or isn't "
        "UTF-8.",
        "Config: without --config, ./shopify-spy.yaml or else "
        "~/.config/shopify-spy/config.yaml is read if it exists, and its values replace "
        "the defaults shown above; options replace the file's values before they are "
        "checked.",
        LIBRARY_EPILOG,
        DOCS_EPILOG,
    ]
)


def version_callback(value: bool) -> None:
    """Print version and exit."""
    if value:
        from importlib.metadata import version

        console.print(f"shopify-spy {version('shopify-spy')}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            "-V",
            help="Show version and exit.",
            callback=version_callback,
            is_eager=True,
        ),
    ] = None,
) -> None:
    """Shopify Spy - Scrape product data from Shopify, WooCommerce, Magento, BigCommerce
    and other stores."""


@app.command(cls=_HelpCommand, epilog=SCRAPE_EPILOG)
def scrape(
    urls: Annotated[
        list[str] | None,
        typer.Argument(help="Store URL(s) to scrape."),
    ] = None,
    url_file: Annotated[
        Path | None,
        typer.Option(
            "--url-file",
            "-f",
            help="File containing URLs to scrape (one per line; # starts a comment).",
            exists=True,
            dir_okay=False,
            rich_help_panel=SCRAPE_PANEL,
        ),
    ] = None,
    platform: Annotated[
        Platform | None,
        typer.Option(
            "--platform",
            "-p",
            help="The store's platform "
            f"(default: {_DEFAULTS.scrape.platform.value}). auto detects each store's platform "
            "before scraping it: a /products.json products list means Shopify, else the "
            "homepage's markers name the platform, else the WooCommerce Store API and Magento's "
            "GraphQL are probed, and Wix's token endpoint too behind a refused or failed "
            "homepage; a store with none detected is read as generic, and so is a detected "
            "BigCommerce store whose homepage exposes no Storefront API token, while one whose "
            "homepage request fails keeps its status. shopify, woocommerce, magento and "
            "bigcommerce read the platform's own API; magento reads the product pages when "
            "its GraphQL query answers 404, is disallowed by robots.txt or errors. "
            "squarespace reads a Squarespace store's "
            "product pages, or with --ignore-robots its collections' ?format=json data. "
            "prestashop pages a PrestaShop store's category listings as JSON, falling back to "
            "its product pages when no listing answers JSON. wix reads the Wix Stores "
            "catalog API, or the product pages when it fails. "
            "generic is for any other store (Shopware, custom sites): it reads schema.org product "
            "data (JSON-LD or microdata) from each product page the sitemaps list, one request "
            "per product, so it's slow; use --limit for a sample. A store that fails because it "
            "looks like Shopify, WooCommerce or Magento gets a hint naming that platform, in the "
            "end-of-run summary and the status file (not with auto, which already chose).",
            rich_help_panel=SCRAPE_PANEL,
        ),
    ] = None,
    products: Annotated[
        bool | None,
        typer.Option(
            "--products/--no-products",
            help="Scrape products. Shopify only; WooCommerce, Magento, BigCommerce, generic, "
            "Squarespace, PrestaShop and Wix always do "
            f"(default: {_on_off(_DEFAULTS.scrape.products)}).",
            rich_help_panel=SCRAPE_PANEL,
        ),
    ] = None,
    collections: Annotated[
        bool | None,
        typer.Option(
            "--collections/--no-collections",
            help="Scrape collections: Shopify collections, or Wix category names on each "
            f"product (default: {_on_off(_DEFAULTS.scrape.collections)}).",
            rich_help_panel=SCRAPE_PANEL,
        ),
    ] = None,
    images: Annotated[
        bool | None,
        typer.Option(
            "--images/--no-images",
            help=f"Download product images into {_IMAGES_DIR} "
            f"(default: {_on_off(_DEFAULTS.scrape.images)}). Downloads from one host are "
            "spaced by --image-delay.",
            rich_help_panel=SCRAPE_PANEL,
        ),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            "-n",
            help="Stop each store after N items (per store). Useful for sampling or testing "
            "(default: no limit).",
            rich_help_panel=SCRAPE_PANEL,
        ),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            help=f"Output directory for results (default: {_OUTPUT_DIR}).",
            rich_help_panel=OUTPUT_PANEL,
        ),
    ] = None,
    name: Annotated[
        str | None,
        typer.Option(
            "--name",
            help="File name before the timestamp, for the data, status and log files: "
            "1 to 100 of A-Z a-z 0-9 . _ + - (default: the store's host with dots as "
            "hyphens, or the first host and a count such as allbirds-com+2).",
            rich_help_panel=OUTPUT_PANEL,
        ),
    ] = None,
    format: Annotated[
        OutputFormat | None,
        typer.Option(
            "--format",
            "-F",
            help="Output format: json, jsonl, csv, xlsx or xml "
            f"(default: {_DEFAULTS.output.format}). xlsx needs the shopify-spy[excel] extra.",
            rich_help_panel=OUTPUT_PANEL,
        ),
    ] = None,
    schema: Annotated[
        OutputSchema | None,
        typer.Option(
            "--schema",
            help="Item shape (default: "
            f"{schema_for(_DEFAULTS.output.format, _DEFAULTS.output.schema_)}): native (as "
            "scraped) or unified (a row per variant, same columns on every platform). "
            "CSV and XLSX are always unified.",
            rich_help_panel=OUTPUT_PANEL,
        ),
    ] = None,
    peek: Annotated[
        bool,
        typer.Option(
            "--peek",
            help="Print 1 item to stdout as JSONL (its rows with --schema unified) and exit. "
            "No file output.",
            rich_help_panel=OUTPUT_PANEL,
        ),
    ] = False,
    concurrent: Annotated[
        int | None,
        typer.Option(
            "--concurrent",
            help="Most requests in flight to one host at once "
            f"(default: {_DEFAULTS.network.concurrent_requests}). While throttling, "
            "--min-delay spaces requests to one host, so they go out about one at a time; "
            "this caps how many can be in flight when responses are slow or with "
            "--no-throttle.",
            rich_help_panel=NETWORK_PANEL,
        ),
    ] = None,
    max_stores: Annotated[
        int | None,
        typer.Option(
            "--max-stores",
            help=f"Stores scraped at once (default: {_DEFAULTS.network.max_concurrent_stores}).",
            rich_help_panel=NETWORK_PANEL,
        ),
    ] = None,
    throttle: Annotated[
        bool | None,
        typer.Option(
            "--throttle/--no-throttle",
            help="Auto-throttle requests; --no-throttle drops the adaptive delay, "
            "--min-delay and --image-delay, but robots.txt Crawl-delay or Request-rate "
            "and Retry-After pauses still apply (the first two not with --ignore-robots) "
            f"(default: {_on_off(_DEFAULTS.throttle.enabled)}).",
            rich_help_panel=NETWORK_PANEL,
        ),
    ] = None,
    min_delay: Annotated[
        float | None,
        typer.Option(
            "--min-delay",
            min=0.0,
            metavar="SECONDS",
            help="Minimum seconds between page and API requests to one host while "
            "throttling; 1 means at most 1 request per second "
            f"(default: {_DEFAULTS.throttle.min_delay:g}).",
            rich_help_panel=NETWORK_PANEL,
        ),
    ] = None,
    image_delay: Annotated[
        float | None,
        typer.Option(
            "--image-delay",
            min=0.0,
            metavar="SECONDS",
            help="Minimum seconds between image downloads from one host while "
            "throttling; 0.25 means at most 4 per second "
            f"(default: {_DEFAULTS.throttle.image_delay:g}).",
            rich_help_panel=NETWORK_PANEL,
        ),
    ] = None,
    user_agent: Annotated[
        str | None,
        typer.Option(
            "--user-agent",
            "-A",
            help="Fixed User-Agent header, never swapped; turns impersonation off "
            "(plain requests through curl_cffi, no browser profile). Can't be combined "
            "with --impersonate.",
            rich_help_panel=NETWORK_PANEL,
        ),
    ] = None,
    impersonate: Annotated[
        str | None,
        typer.Option(
            "--impersonate",
            "-I",
            metavar="BROWSER",
            help="Browser profile to start with: requests use that browser's TLS and "
            "HTTP/2 settings and headers, and a 403 or 429 switches the store to the next "
            f"of {', '.join(IMPERSONATE_PROFILES)} (default: {DEFAULT_IMPERSONATE}). Any "
            "curl_cffi target, e.g. chrome150.",
            rich_help_panel=NETWORK_PANEL,
        ),
    ] = None,
    rotate: Annotated[
        bool | None,
        typer.Option(
            "--rotate/--no-rotate",
            help="After a 403 or 429, retry with another browser profile, once per "
            "refusal and only after the usual backoff; with --proxy-file, a refusal "
            "also moves the store to the next proxy, and a 429 changes only the proxy. "
            "--no-rotate keeps one identity and proxy for the whole run "
            f"(default: {_on_off(_DEFAULTS.network.rotate)}).",
            rich_help_panel=NETWORK_PANEL,
        ),
    ] = None,
    proxy: Annotated[
        str | None,
        typer.Option(
            "--proxy",
            help="Proxy URL for every request (http://, https:// or socks5://); "
            "overrides HTTPS_PROXY/HTTP_PROXY.",
            rich_help_panel=NETWORK_PANEL,
        ),
    ] = None,
    proxy_file: Annotated[
        Path | None,
        typer.Option(
            "--proxy-file",
            metavar="FILE",
            help="File of proxies, one per line (URL, user:pass@host:port, host:port or "
            "host:port:user:pass; # comments): each store keeps one, and a 403, 429 or "
            "challenge moves it to the next; {session} in a line gets a per-store id. "
            "Overrides HTTPS_PROXY/HTTP_PROXY; can't be combined with --proxy.",
            exists=True,
            dir_okay=False,
            # Exit 1 like network.proxy_file: read_proxy_file reports it without credentials.
            readable=False,
            rich_help_panel=NETWORK_PANEL,
        ),
    ] = None,
    insecure: Annotated[
        bool,
        typer.Option(
            "--insecure", help="Don't verify TLS certificates.", rich_help_panel=NETWORK_PANEL
        ),
    ] = False,
    ignore_robots: Annotated[
        bool,
        typer.Option(
            "--ignore-robots",
            "-i",
            help=(
                "Ignore robots.txt restrictions and its Crawl-delay or Request-rate "
                "(the default throttle still applies unless --no-throttle). Otherwise "
                "they're matched against the "
                "shopify-spy token (else *) whatever User-Agent is sent, and a custom "
                "--user-agent's group applies too; the more restrictive wins."
            ),
            rich_help_panel=NETWORK_PANEL,
        ),
    ] = False,
    bail: Annotated[
        int | None,
        typer.Option(
            "--bail",
            help=(
                "Abort a store with no items within N seconds, not counting Retry-After "
                "waits, so a rate-limited store can take minutes. Under auto, detection "
                "gets its own N seconds first, so a slow store can take up to twice as long "
                f"(default: {_DEFAULTS.scrape.bail}; 0 = off)."
            ),
            rich_help_panel=RUN_PANEL,
        ),
    ] = None,
    config_path: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Path to YAML configuration file.",
            exists=True,
            dir_okay=False,
            rich_help_panel=RUN_PANEL,
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Show debug output.", rich_help_panel=RUN_PANEL),
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option(
            "--quiet",
            "-q",
            help="Show only warnings and errors; a successful run prints nothing.",
            rich_help_panel=RUN_PANEL,
        ),
    ] = False,
) -> None:
    """Scrape products and collections from Shopify, WooCommerce, Magento, BigCommerce
    and other stores."""
    config_file = find_config_file(config_path)
    data = {} if config_file is None else _read_config(config_file)

    # Checked before the merge so a bad --proxy is a clean error that hides the URL,
    # and so the pair isn't blamed on the config file
    if proxy is not None and proxy_file is not None:
        _fail("--proxy and --proxy-file can't be combined; drop one", 1)
    if proxy is not None:
        _exit_on_invalid(lambda: validate_proxy(proxy))

    # Defaults -> config file -> command line, validated once after merging, so an
    # option overrides an invalid file value; --peek prints one item in total and
    # downloads no images
    data, cli_locs = apply_cli_overrides(
        data,
        platform=platform,
        products=products,
        collections=collections,
        images=images,
        output=output,
        name=name,
        format=format,
        schema=schema,
        concurrent=concurrent,
        throttle=throttle,
        min_delay=min_delay,
        image_delay=image_delay,
        limit=limit,
        user_agent=user_agent,
        impersonate=impersonate,
        rotate=rotate,
        ignore_robots=ignore_robots,
        bail=bail,
        insecure=insecure,
        max_stores=max_stores,
        proxy=proxy,
        proxy_file=proxy_file,
        peek=peek,
    )
    config = _validated(data, cli_locs)

    # --peek logs quietly, unless --verbose asks for debug logs on stderr
    if peek and not verbose:
        quiet = True

    # Validate flag combinations
    if verbose and quiet:
        err_console.print("[red]Error: Cannot use both --verbose and --quiet[/red]")
        raise typer.Exit(1)
    _exit_on_invalid(lambda: _check_options(config, peek))
    _warn_shopify_only(config, products=products, collections=collections)
    valid_urls, invalid_urls = _store_urls(urls, url_file)
    run_scrape(
        valid_urls, config, peek=peek, verbose=verbose, quiet=quiet, skipped_urls=invalid_urls
    )


def _read_config(path: Path) -> Any:
    """The config file's parsed YAML, or print why it can't be read and exit 1."""
    import yaml

    try:
        return read_config_file(path)
    except yaml.YAMLError as exc:
        # The parser's message spans lines; it already names the file and position
        reason = " ".join(str(exc).split())
    except UnicodeDecodeError as exc:
        reason = f"{path} is not UTF-8 text ({exc.reason} at byte {exc.start})"
    except OSError as exc:
        reason = f"could not read {path}: {exc.strerror or exc}"
    _fail(f"Invalid config file: {reason}", 1)


def _validated(data: Any, cli_locs: dict[tuple[str, str], str]) -> Config:
    """The merged config, or exit: 2 for an invalid option value, 1 for the file's."""
    try:
        return validate_config(data, cli_locs)
    except ConfigError as exc:
        for line in exc.cli_errors:
            err_console.print(f"[red]Error: {escape(line)}[/red]", soft_wrap=True)
        if exc.file_error is not None:
            err_console.print(
                f"[red]Error: Invalid config file: {escape(str(exc.file_error))}[/red]"
            )
        raise typer.Exit(2 if exc.cli_errors else 1) from None


def _warn_shopify_only(config: Config, *, products: bool | None, collections: bool | None) -> None:
    """Warn about Shopify-only flags used with another platform; auto warns per store,
    in the log, when it detects one."""
    if config.scrape.platform in (Platform.shopify, Platform.auto):
        return
    name = _PLATFORM_NAMES[config.scrape.platform.value]
    # Wix reads --collections as category names
    if collections is True and config.scrape.platform != Platform.wix:
        err_console.print(
            f"[yellow]Warning: --collections has no effect with {name} "
            "(collections are not supported).[/yellow]"
        )
    if products is False:
        err_console.print(
            f"[yellow]Warning: --no-products has no effect with {name} "
            f"({name} always scrapes products).[/yellow]"
        )


def _store_urls(urls: list[str] | None, url_file: Path | None) -> tuple[list[str], list[str]]:
    """The valid store URLs to scrape and the skipped --url-file lines, or exit."""
    # A malformed URL argument is a typo to fix; a long --url-file may hold a bad line
    for u in _url_args(urls):
        if not is_valid_url(u):
            _fail(f"Invalid store URL: {u}", 2)

    all_urls = get_urls(urls, url_file)
    if not all_urls:
        err_console.print("[red]Error: No URLs provided.[/red]")
        err_console.print("Provide a URL argument, --url-file, or run interactively.")
        raise typer.Exit(1)

    # Skip malformed --url-file lines and record them in the status file
    valid_urls, invalid_urls = split_valid_urls(all_urls)
    for u in invalid_urls:
        err_console.print(f"[yellow]Warning: Skipping invalid URL: {escape(u)}[/yellow]")
    if not valid_urls:
        err_console.print("[red]Error: No valid URLs provided.[/red]")
        raise typer.Exit(1)
    return valid_urls, invalid_urls


def _fail(message: str, code: int) -> NoReturn:
    """Print an error on one line and exit with ``code`` (2 for an input error)."""
    err_console.print(f"[red]Error: {escape(message)}[/red]", soft_wrap=True)
    raise typer.Exit(code)


def _exit_on_invalid(check: Callable[[], object]) -> None:
    """Run ``check``; print its ValueError or missing module as an error and exit 1."""
    try:
        check()
    except (ValueError, ModuleNotFoundError) as exc:
        err_console.print(f"[red]Error: {escape(str(exc))}[/red]")
        raise typer.Exit(1) from None


def _check_options(config: Config, peek: bool) -> None:
    schema_for(config.output.format, config.output.schema_)
    if config.output.format == "xlsx" and not peek:
        require_xlsxwriter()
    if config.network.impersonate is not None:
        _check_impersonate(config.network.impersonate, config.network.user_agent)
    proxy_list = _check_proxy_settings(config.network)
    if FETCHER_FACTORY is None:
        if not proxy_list:  # a list replaces the environment's proxies
            check_proxy_support(config.network.proxy)
        if config.network.verify_tls:
            ca_locations()  # a bad CA variable fails here, not once the run is under way


def _check_proxy_settings(network: NetworkConfig) -> bool:
    """Check the proxy settings; return whether a proxy list is set.

    Errors name the keys and line numbers, never a proxy's text.
    """
    keys = [
        f"network.{key}"
        for key in ("proxy", "proxy_file", "proxies")
        if getattr(network, key) is not None
    ]
    if len(keys) > 1:
        raise ValueError(
            f"the config file sets {' and '.join(keys)}; set only one of network.proxy, "
            "network.proxy_file and network.proxies"
        )
    lines = network.proxy_lines()
    if lines is not None:
        parse_proxy_lines(*lines)
    return lines is not None


def _check_impersonate(target: str, user_agent: str | None) -> None:
    if user_agent is not None:
        raise ValueError(
            "--impersonate sets the user agent from the browser profile, so it can't be "
            "combined with --user-agent, which turns impersonation off; drop one (or, in "
            "the config file, network.impersonate or network.user_agent)"
        )
    # A test transport ignores the profile, as the library does with fetcher_factory
    if FETCHER_FACTORY is None:
        validate_impersonate(target)


@app.command(cls=_HelpCommand)
def init(
    path: Annotated[
        Path | None,
        typer.Argument(help="Path for config file."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Overwrite existing file."),
    ] = False,
) -> None:
    """Create a default configuration file."""
    target = path or Path("./shopify-spy.yaml")
    target = target.expanduser().resolve()

    if target.exists() and not force:
        console.print(f"[yellow]File already exists: {escape(str(target))}[/yellow]")
        console.print("Use --force to overwrite.")
        raise typer.Exit(1)

    created = create_default_config(target)
    console.print(f"[green]Created config file: {escape(str(created))}[/green]")


skill_app = typer.Typer(
    cls=_HelpGroup,
    help=(
        "Install the shopify-spy agent skill, which teaches coding agents that read "
        ".agents/skills or .claude/skills how to use shopify-spy."
    ),
    no_args_is_help=True,
    context_settings=CONTEXT_SETTINGS,
)
app.add_typer(skill_app, name="skill")


@skill_app.command("install", cls=_HelpCommand)
def skill_install(
    global_: Annotated[
        bool,
        typer.Option(
            "--global",
            help="Install under the home directory instead, for every project.",
        ),
    ] = False,
) -> None:
    """Copy the skill to ./.agents/skills/shopify-spy and ./.claude/skills/shopify-spy,
    replacing a previous install. Exits 1, writing nothing, when either path holds
    something else."""
    from importlib.metadata import version

    try:
        installed = install_skill(Path.home() if global_ else Path.cwd())
    except (SkillInstallError, FileNotFoundError) as exc:
        _fail(str(exc), 1)
    installed_version = version("shopify-spy")
    for path in installed.paths:
        console.print(
            f"Installed the shopify-spy skill ({installed_version}) to {escape(str(path))}",
            soft_wrap=True,
        )
    for alias, path in installed.aliases.items():
        console.print(
            f"{escape(str(alias))} is the same directory as {escape(str(path))}, "
            "so the skill was written once",
            soft_wrap=True,
        )
    for leftover in installed.leftovers:
        err_console.print(
            f"[yellow]Warning: could not remove the staging directory "
            f"{escape(str(leftover))}; delete it by hand.[/yellow]",
            soft_wrap=True,
        )


@skill_app.command("show", cls=_HelpCommand)
def skill_show() -> None:
    """Print the skill's SKILL.md."""
    try:
        data = (bundled_skill_dir() / "SKILL.md").read_bytes()
    except OSError as exc:
        _fail(str(exc), 1)
    # Bytes, not text: no newline translation, so the output is the file on every OS
    stream = typer.get_binary_stream("stdout")
    stream.write(data)
    stream.flush()


def apply_cli_overrides(
    data: Any,
    *,
    platform: Platform | None,
    products: bool | None,
    collections: bool | None,
    images: bool | None,
    output: Path | None,
    format: OutputFormat | None,
    concurrent: int | None,
    schema: OutputSchema | None = None,
    throttle: bool | None,
    limit: int | None,
    user_agent: str | None,
    impersonate: str | None = None,
    rotate: bool | None = None,
    ignore_robots: bool = False,
    bail: int | None = None,
    insecure: bool = False,
    max_stores: int | None = None,
    proxy: str | None = None,
    proxy_file: Path | None = None,
    min_delay: float | None = None,
    image_delay: float | None = None,
    peek: bool = False,
    name: str | None = None,
) -> tuple[Any, dict[tuple[str, str], str]]:
    """Merge CLI options into the config file's raw data. ``None`` keeps the file's
    value.

    Returns the merged data and the option that set each ``(section, key)``, for
    ``validate_config`` to report errors against. Data whose top level or section
    isn't a mapping is left as it is there, for validation to reject as the file's.
    """
    if not isinstance(data, dict):
        return data, {}
    user_agent = blank_to_none(user_agent)
    name = blank_to_none(name)
    given = [
        ("scrape", "platform", "--platform", platform),
        ("scrape", "products", "--products", products),
        ("scrape", "collections", "--collections", collections),
        ("scrape", "images", "--images", images),
        ("scrape", "limit", "--limit", limit),
        ("scrape", "bail", "--bail", bail),
        ("output", "dir", "--output", output),
        ("output", "name", "--name", name),
        ("output", "format", "--format", format),
        ("output", "schema", "--schema", schema),
        ("network", "concurrent_requests", "--concurrent", concurrent),
        ("network", "max_concurrent_stores", "--max-stores", max_stores),
        ("network", "user_agent", "--user-agent", user_agent),
        ("network", "proxy", "--proxy", proxy),
        ("network", "proxy_file", "--proxy-file", proxy_file),
        ("network", "impersonate", "--impersonate", impersonate),
        ("network", "rotate", "--rotate", rotate),
        ("network", "respect_robots_txt", "--ignore-robots", False if ignore_robots else None),
        ("network", "verify_tls", "--insecure", False if insecure else None),
        ("throttle", "enabled", "--throttle", throttle),
        ("throttle", "min_delay", "--min-delay", min_delay),
        ("throttle", "image_delay", "--image-delay", image_delay),
    ]
    sets = [entry for entry in given if entry[3] is not None]
    # The two pick the transport, so one given here replaces the config file's other
    if user_agent is not None and impersonate is None:
        sets.append(("network", "impersonate", "--user-agent", None))
    if impersonate is not None and user_agent is None:
        sets.append(("network", "user_agent", "--impersonate", None))
    # Likewise a proxy, or a proxy list, given here replaces the file's others
    if proxy is not None:
        sets += [
            ("network", "proxy_file", "--proxy", None),
            ("network", "proxies", "--proxy", None),
        ]
    if proxy_file is not None:
        sets += [
            ("network", "proxy", "--proxy-file", None),
            ("network", "proxies", "--proxy-file", None),
        ]
    if peek:
        sets += [("scrape", "limit", "--peek", 1), ("scrape", "images", "--peek", False)]
    merged, options = _merge_options(data, sets)
    _settle_schema(merged, schema, format)
    return merged, options


def _merge_options(
    data: dict[str, Any], sets: list[tuple[str, str, str, Any]]
) -> tuple[dict[str, Any], dict[tuple[str, str], str]]:
    """Set each ``(section, key, option, value)`` in a copy of ``data``, skipping a
    section that isn't a mapping; return it and the option that set each key."""
    merged = dict(data)
    options: dict[tuple[str, str], str] = {}
    for section, key, option, value in sets:
        current = merged.get(section, {})
        if isinstance(current, dict):
            merged[section] = {**current, key: value}
            options[section, key] = option
    return merged, options


def _settle_schema(
    data: dict[str, Any], schema: OutputSchema | None, format: OutputFormat | None
) -> None:
    """Drop the file's schema where the options replace or rule it out."""
    if schema is None and format in UNIFIED_ONLY_FORMATS:
        _drop_native_schema(data)
    elif schema is not None and isinstance(out := data.get("output"), dict):
        # The file may name the field schema_; --schema replaces it, set as schema
        data["output"] = {k: v for k, v in out.items() if k != "schema_"}


def _drop_native_schema(data: dict[str, Any]) -> None:
    """Drop a config's native schema (meant for JSONL, say) so it doesn't block -F csv."""
    out = data.get("output")
    if isinstance(out, dict):
        data["output"] = {
            k: v for k, v in out.items() if not (k in ("schema", "schema_") and v == "native")
        }


def _url_args(urls: list[str] | None) -> list[str]:
    """URL arguments, stripped; blank ones (e.g. an empty shell variable) dropped."""
    return [u.strip() for u in urls or [] if u.strip()]


def get_urls(urls: list[str] | None, url_file: Path | None) -> list[str]:
    """URL arguments followed by --url-file's URLs, with an interactive fallback."""
    args = _url_args(urls)
    if url_file:
        try:
            return args + read_url_file(url_file)
        except UnicodeDecodeError as exc:
            _fail(f"--url-file {url_file} is not UTF-8 text ({exc.reason} at byte {exc.start})", 2)
        except OSError as exc:
            _fail(f"Could not read --url-file {url_file}: {exc.strerror or exc}", 2)
    if args:
        return args

    # Interactive prompt if stdin is a TTY
    if sys.stdin.isatty():
        # On stderr, so --peek's stdout holds only JSONL (typer.prompt(err=True)
        # still writes a space to stdout)
        try:
            url = err_console.input("Enter store URL: ").strip()
        except (EOFError, KeyboardInterrupt):
            raise typer.Abort() from None
        if url:
            return [url]

    return []


def _log_dir() -> Path:
    """Return the platform-appropriate log directory, creating it if needed."""
    path = platformdirs.user_state_path("shopify-spy") / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _setup_logging(log_file: Path | None, verbose: bool, quiet: bool) -> list[logging.Handler]:
    level = logging.DEBUG if verbose else logging.WARNING if quiet else logging.INFO
    fmt = logging.Formatter("%(asctime)s [%(name)s] %(levelname)s: %(message)s")
    handlers: list[logging.Handler] = []
    if log_file is not None:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    if verbose or log_file is None:
        # --verbose also logs to stderr; without a log file (--peek) warnings go there
        handlers.append(logging.StreamHandler(sys.stderr))
    for handler in handlers:
        handler.setLevel(level)
        handler.setFormatter(fmt)
        logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
    return handlers


def _restore_logging(handlers: list[logging.Handler], level: int, propagate: bool) -> None:
    for handler in handlers:
        logger.removeHandler(handler)
        handler.close()
    logger.setLevel(level)
    logger.propagate = propagate


def run_scrape(
    urls: list[str],
    config: Config,
    peek: bool = False,
    verbose: bool = False,
    quiet: bool = False,
    skipped_urls: list[str] | None = None,
) -> None:
    """Scrape the stores, write output files, and print a summary.

    skipped_urls are invalid inputs the caller dropped; they are recorded in the status file.
    """
    output_dir = config.output.dir.expanduser().resolve()
    log_file: Path | None = None
    status_file: Path | None = None
    writer: ItemWriter | None = None
    if not peek:
        writer, status_file, log_file = _prepare_files(config, output_dir, urls)

    kwargs: dict[str, Any] = config.to_kwargs()
    kwargs["on_failure"] = "ignore"
    if FETCHER_FACTORY is not None:
        kwargs["fetcher_factory"] = FETCHER_FACTORY

    if not peek and not quiet:
        _print_settings(len(urls), config, output_dir)

    saved = (logger.level, logger.propagate)
    handlers = _setup_logging(log_file, verbose, quiet)
    show_counter = not peek and not quiet
    close_error: Exception | None = None
    try:
        result, forced, write_error = asyncio.run(
            _scrape(
                urls,
                kwargs,
                writer=writer,
                peek=peek,
                peek_rows=config.output.schema_ == "unified",
                show_counter=show_counter,
            )
        )
    finally:
        if writer is not None:
            close_error = _close_writer(writer)
        _restore_logging(handlers, *saved)
    output_error = _output_error(write_error, close_error)

    if show_counter and result.total_items > 0:
        print("\r" + " " * 40 + "\r", end="", flush=True)

    stores = result.stores
    data_file: Path | None = None
    if writer is not None:
        assert status_file is not None
        if writer.count or writer.path.exists():
            data_file = writer.path
        write_status(
            status_file,
            stores,
            # A failed write stops the run early, like Ctrl-C
            finish_reason="shutdown" if forced or write_error else result.finish_reason,
            duration=result.duration,
            log_file=str(log_file) if log_file else None,
            skipped_urls=skipped_urls,
            output_error=output_error,
            items_written=writer.count,
            data_file=str(data_file) if data_file else None,
        )
        if output_error is not None:
            _exit_on_output_error(writer, output_error, close_error is None, log_file)

    # --peek reserves stdout for JSONL
    out = err_console if peek else console
    paths = _run_paths(data_file, status_file, log_file)
    multi = len(urls) > 1
    if result.total_items > 0:
        if not peek:
            _print_done(
                result.total_items,
                stores,
                show_counter=show_counter,
                multi=multi,
                paths=paths,
                quiet=quiet,
            )
        if failures := sum(s.status == StoreStatus.error for s in stores):
            out.print(f"[yellow]Warning: {failures} store(s) failed with an error.[/yellow]")
        for note in _robots_notes(stores):
            out.print(f"[yellow]{note}[/yellow]")
        return
    _exit_on_zero_items(out, stores, config, multi=multi, paths=paths)


def _prepare_files(
    config: Config, output_dir: Path, urls: list[str]
) -> tuple[ItemWriter, Path, Path]:
    """Create the output directories and reserve the run's file names; return the data
    writer and the status and log file paths."""
    _make_dir(output_dir)
    if config.scrape.images:
        _make_dir(output_dir / config.output.images_subdir)
    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%S+00-00")
    name = _run_name(urls, config.output.name)
    ext = EXTENSIONS[config.output.format]
    log_dir = _log_dir()
    stem = _reserve_stem(f"{name}_{timestamp}", output_dir, ext, log_dir)
    writer = ItemWriter(
        output_dir / "data" / f"{stem}{ext}", config.output.format, schema=config.output.schema_
    )
    return writer, output_dir / "status" / f"{stem}_status.json", log_dir / f"{stem}.log"


_UNSAFE_NAME_CHARS = re.compile(r"[^a-z0-9-]+")


def _run_name(urls: list[str], name: str | None) -> str:
    """The run's file name before the timestamp: ``name`` if given, else the first
    store's host, plus ``+N`` for N other hosts, cut to 100 characters."""
    if name is not None:
        return name
    # Count hosts before _name_host folds them: a.b.com and a-b.com are two stores
    first_urls: dict[tuple[str, int | None], str] = {}
    for url in urls:
        first_urls.setdefault(_host_key(url), url)
    suffix = f"+{len(first_urls) - 1}" if len(first_urls) > 1 else ""
    host = _name_host(next(iter(first_urls.values())))
    return host[: MAX_RUN_NAME - len(suffix)].rstrip("-") + suffix


def _host_key(url: str) -> tuple[str, int | None]:
    """A URL's lowercase host without a leading ``www.``, and its explicit port."""
    parsed = normalize_url(url)
    return (parsed.hostname or "").lower().removeprefix("www."), parsed.port


def _name_host(url: str) -> str:
    """A URL's host as a file name part: lowercase, no leading ``www.``, punycode, and
    every dot or other character outside ``[a-z0-9-]`` turned into ``-``, so the
    extension holds the name's only dot (and Windows never sees a ``:``)."""
    host, port = _host_key(url)
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        pass  # A label too long for the codec; the substitution below still makes it safe
    host = _UNSAFE_NAME_CHARS.sub("-", host).strip("-") or "store"
    return host if port is None else f"{host}-{port}"


def _print_settings(stores: int, config: Config, output_dir: Path) -> None:
    console.print(f"[bold]Scraping {stores} store(s)...[/bold]")
    console.print(f"  Platform: {config.scrape.platform.value}")
    if config.scrape.platform in (Platform.shopify, Platform.auto):
        console.print(f"  Products: {config.scrape.products}")
    if config.scrape.platform in (Platform.shopify, Platform.auto, Platform.wix):
        console.print(f"  Collections: {config.scrape.collections}")
    console.print(f"  Images: {config.scrape.images}")
    console.print(f"  Format: {config.output.format}")
    console.print(f"  Schema: {schema_for(config.output.format, config.output.schema_)}")
    console.print(f"  Output: {escape(str(output_dir))}")


def _exit_on_output_error(
    writer: ItemWriter, output_error: str, closed: bool, log_file: Path | None
) -> NoReturn:
    """Report that the data file couldn't be written and exit 1."""
    err_console.print(
        f"[red]Error: Could not write {escape(str(writer.path))}: {escape(output_error)}[/red]",
        soft_wrap=True,
    )
    if closed and writer.count:
        err_console.print(f"  The {writer.count} item(s) written before it are kept.")
    if log_file:
        err_console.print(f"  Log: {escape(str(log_file))}", soft_wrap=True)
    raise typer.Exit(1)


def _exit_on_zero_items(
    out: Console, stores: list[StoreResult], config: Config, *, multi: bool, paths: list[str]
) -> NoReturn:
    """Diagnose why nothing was scraped and exit 1."""
    out.print("[yellow]Warning: Scraped 0 items.[/yellow]")
    if multi:
        for s in stores:
            out.print(f"  {escape(_host(s.input_url))}: {_display_status(s)}")
    for hint in summary_hints(stores, config):
        out.print(f"  {hint}")
    for note in _robots_notes(stores):
        out.print(f"  [yellow]{note}[/yellow]")
    for line in paths:
        out.print(f"  {line}", soft_wrap=True)
    raise typer.Exit(1)


def _make_dir(path: Path) -> None:
    """Create an output directory, or print why it can't be and exit 1."""
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        _fail(f"Could not create {path}: {e.strerror or e}", 1)


def _reserve_stem(base: str, output_dir: Path, ext: str, log_dir: Path) -> str:
    """The first of ``base``, ``base-2``, ``base-3``, ... whose data, status and log
    files don't exist yet, reserved by creating its log file.

    The log directory is shared by every run, so creating the log file exclusively
    keeps two runs started in the same second from writing to the same files.
    """
    n = 0
    while True:
        n += 1
        stem = base if n == 1 else f"{base}-{n}"
        data = output_dir / "data" / f"{stem}{ext}"
        status = output_dir / "status" / f"{stem}_status.json"
        if data.exists() or status.exists():
            continue
        try:
            with open(log_dir / f"{stem}.log", "x", encoding="utf-8"):
                pass
        except FileExistsError:
            continue
        return stem


def _run_paths(
    data_file: Path | None, status_file: Path | None, log_file: Path | None
) -> list[str]:
    """The summary's lines naming the run's files (none for --peek)."""
    named = [("Data", data_file), ("Status", status_file), ("Log", log_file)]
    return [f"{label}: {escape(str(path))}" for label, path in named if path is not None]


def _robots_notes(stores: list[StoreResult]) -> list[str]:
    """A note for each origin whose robots.txt couldn't be fetched, by store.

    Left out for a store that got no response (or failed its TLS handshake): its
    robots.txt fetch failed with the rest, and its hint already says so.
    """
    return [
        f"{escape(_host(s.input_url))}: robots.txt couldn't be fetched for "
        f"{escape(origin)}; its rules weren't applied"
        for s in stores
        if s.status not in (StoreStatus.no_response, StoreStatus.tls_error)
        for origin in s.robots_unreachable
    ]


async def _scrape(
    urls: list[str],
    kwargs: dict[str, Any],
    *,
    writer: ItemWriter | None,
    peek: bool,
    show_counter: bool,
    peek_rows: bool = False,
) -> tuple[RunResult, bool, Exception | None]:
    """Run the scrape; first Ctrl-C stops gracefully, a second one forces it.

    Returns the result, whether the stop was forced, and the error that stopped the
    run if an item couldn't be written (there's no point scraping what can't be saved).
    """
    run: AsyncScrapeRun = scrape_async(urls, **kwargs)
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    interrupts = 0

    def on_sigint(signum: int, frame: object) -> None:
        nonlocal interrupts
        interrupts += 1
        if interrupts == 1:
            err_console.print(
                "\n[yellow]Stopping: finishing in-flight requests "
                "(Ctrl-C again to force)...[/yellow]"
            )
            loop.call_soon_threadsafe(run.request_shutdown)
        elif task is not None:
            loop.call_soon_threadsafe(task.cancel)

    previous = signal.signal(signal.SIGINT, on_sigint)
    forced = False
    write_error: Exception | None = None
    count = 0
    last_draw = 0.0
    try:
        async with run:
            async for item in run:
                if peek:
                    columns = default_columns(item) if peek_rows else None
                    for record in unified_records(item, columns) if columns else [item]:
                        # default=str: unified rows have Decimal prices
                        print(json.dumps(record, ensure_ascii=False, default=str), flush=True)
                    break
                assert writer is not None
                try:
                    writer.write(item)
                except Exception as e:
                    logger.exception("Could not write %s; stopping", writer.path)
                    write_error = e
                    break
                count += 1
                # Redraw at most ten times a second; printing every item is slow
                if show_counter and (now := time.monotonic()) - last_draw >= 0.1:
                    last_draw = now
                    print(f"\r  Scraped {count} items...", end="", flush=True)
    except asyncio.CancelledError:
        forced = True
        if task is not None:
            task.uncancel()
    finally:
        signal.signal(signal.SIGINT, previous)
    if show_counter and count:  # the throttled redraw can skip the final count
        print(f"\r  Scraped {count} items...", end="", flush=True)
    return run.result, forced, write_error


def _output_error(write_error: Exception | None, close_error: Exception | None) -> str | None:
    """Why the data file couldn't be written, naming both errors when there were two."""
    if write_error and close_error:
        return f"{write_error}; then closing the file failed: {close_error}"
    error = write_error or close_error
    return None if error is None else str(error)


def _close_writer(writer: ItemWriter) -> Exception | None:
    """Close the output file, returning the error instead of raising it so the status
    file is still written. XLSX is written here, which can take a while on big runs."""

    def on_sigint(signum: int, frame: object) -> None:
        err_console.print(f"\n[yellow]Still writing {escape(writer.path.name)}...[/yellow]")

    previous = signal.signal(signal.SIGINT, on_sigint)
    try:
        writer.close()
    except Exception as e:
        logger.exception("Could not write %s", writer.path)
        return e
    finally:
        signal.signal(signal.SIGINT, previous)
    return None


def _host(url: str) -> str:
    """Return the URL's host for display, or the URL itself if it is malformed."""
    try:
        return normalize_url(url).netloc or url
    except ValueError:
        return url


def _print_done(
    total: int,
    stores: list[StoreResult],
    *,
    show_counter: bool,
    multi: bool,
    paths: list[str],
    quiet: bool = False,
) -> None:
    """The end-of-run summary of a run that scraped items; with ``quiet``, only its
    warnings."""
    if quiet:
        _print_store_warnings(console, stores)
        return
    if show_counter:
        console.print("[green]Done![/green]")
    else:
        console.print(f"[green]Done! Scraped {total} item(s).[/green]")
    if not multi and stores:
        if read_as_generic(stores[0]):
            console.print(f"  {stores[0].detection_note}; read as generic.")
        elif stores[0].detection == "detected":
            console.print(f"  Platform: {stores[0].platform} (detected)")
        elif stores[0].detection == "not_detected":
            console.print("  No platform detected; read as generic.")
        if stores[0].products_from:
            console.print(f"  Products came from {escape(stores[0].products_from)}.")
    for line in paths:
        console.print(f"  {line}", soft_wrap=True)
    if multi:
        for s in stores:
            console.print(f"  {escape(_host(s.input_url))}: {_display_status(s)}")
    for hint in _store_hints(stores):
        console.print(f"  {hint}")


def _print_store_warnings(out: Console, stores: list[StoreResult]) -> None:
    """--quiet's part of the summary: each store that failed or produced nothing, and
    the stores' hints."""
    for s in stores:
        if s.failed or s.items == 0:
            out.print(
                f"[yellow]Warning: {escape(_host(s.input_url))}: {_display_status(s)}[/yellow]"
            )
    for hint in _store_hints(stores):
        out.print(f"  {hint}")


def _display_status(store: StoreResult) -> str:
    """Per-store summary text: the item count, or why there were none, then the
    platform when it was detected, and why a detected store was read as generic."""
    if store.status == StoreStatus.error:
        text = "failed"
    elif store.items > 0:
        source = f" (from {store.products_from})" if store.products_from else ""
        text = f"{store.items} items{escape(source)}"
    else:
        text = store.status.label
    if read_as_generic(store):
        return f"{text} (generic: {store.detection_note})"
    if store.detection == "detected":
        return f"{text} ({store.platform})"
    if store.detection == "not_detected":
        return f"{text} (generic: no platform detected)"
    return text


def _store_hints(stores: list[StoreResult]) -> list[str]:
    """``StoreResult.hint`` of each store that failed, produced nothing or has a stop
    note (a partial generic store's), with its host.

    A Shopify store's myshopify.com host hint is left out once it has items, since
    the summary already shows where they came from, even when the store then failed.
    So is why a detected store with items was read as generic.
    """
    hints = [
        # Without the detection note, the hint is just the stop note or challenge advice
        (s, dataclasses.replace(s, detection_note=None).hint)
        if s.items > 0 and read_as_generic(s)
        else (s, s.hint)
        for s in stores
    ]
    return [
        f"{escape(_host(s.input_url))}: {escape(hint)}"
        for s, hint in hints
        if hint is not None
        and (
            s.items == 0
            or (
                (s.failed or s.stop_note is not None)
                and (
                    s.products_from is None
                    or s.platform != "shopify"
                    or s.products_from == "product pages"
                )
            )
        )
    ]


def _responses(stores: list[StoreResult], status: StoreStatus, codes: Container[int]) -> int:
    """Responses with one of ``codes`` received by the stores that ended ``status``."""
    return sum(
        n
        for s in stores
        if s.status == status
        for code, n in s.responses_by_status.items()
        if code in codes
    )


def _rate_limited_hint(stores: list[StoreResult]) -> str:
    # Requests, not responses: robots.txt's 429 isn't in responses_by_status
    n = sum(s.rate_limited_requests for s in stores if s.status == StoreStatus.rate_limited)
    return (
        f"{n} request(s) ended on HTTP 429 (Too Many Requests). "
        "The store is rate limiting requests; retry later, with a lower "
        "[bold]--concurrent[/bold] and AutoThrottle on."
    )


def _timed_out_hint(config: Config) -> str:
    bail = config.scrape.bail
    if config.scrape.platform == Platform.auto:
        waits = f"waits; detection and scraping get {bail}s each"
    else:
        waits = "waits"
    return (
        f"Timed out after {bail}s with no items (not counting Retry-After {waits}). "
        "Use [bold]--bail 0[/bold] to disable."
    )


# The zero-item status hints, in the order the summary lists them, from the stores that share them
_STATUS_HINTS: dict[StoreStatus, Callable[[list[StoreResult], Config], str]] = {
    StoreStatus.error: lambda stores, _: (
        f"{sum(s.status == StoreStatus.error for s in stores)} store(s) failed with an error."
    ),
    StoreStatus.forbidden: lambda stores, _: (
        f"Received {_responses(stores, StoreStatus.forbidden, {403})} HTTP 403 (Forbidden) "
        "response(s). The server is actively blocking scrapers."
    ),
    StoreStatus.not_found: lambda stores, _: (
        f"Received {_responses(stores, StoreStatus.not_found, {404})} HTTP 404 (Not Found) "
        "response(s). Check the URL and --platform flag."
    ),
    StoreStatus.robots_blocked: lambda stores, _: (
        "Likely blocked by robots.txt. "
        "Retry with [bold]--ignore-robots[/bold] (-i) to ignore it, at your own risk."
    ),
    StoreStatus.rate_limited: lambda stores, _: _rate_limited_hint(stores),
    StoreStatus.unavailable: lambda stores, _: (
        f"Received {_responses(stores, StoreStatus.unavailable, range(500, 600))} HTTP 5xx "
        "(server error) response(s). The store may be down or under maintenance; retry later."
    ),
    StoreStatus.timed_out: lambda _, config: _timed_out_hint(config),
    StoreStatus.tls_error: lambda stores, _: (
        "TLS certificate verification failed. "
        "Retry with [bold]--insecure[/bold] to skip verification, or behind a "
        "company proxy point SSL_CERT_FILE or SSL_CERT_DIR at its CA."
    ),
    StoreStatus.no_response: lambda stores, _: (
        "No responses received. Check the URL and your network connection."
    ),
    StoreStatus.empty: lambda stores, _: (
        "The store may be empty or the endpoint returned no products."
    ),
    StoreStatus.stopped: lambda stores, _: "Stopped before every store finished.",
}


def summary_hints(stores: list[StoreResult], config: Config) -> list[str]:
    """Return one hint per distinct zero-item status, in ``_STATUS_HINTS`` order, then each
    store's own hint.

    A store with its own hint is left out of the status hints, so that a proxy that
    failed, for one, isn't also blamed on the network or a certificate. A detection
    hint or stop note names no fix for the cause, so its store keeps the status's
    advice.
    """
    store_hints = _store_hints(stores)
    stores = [s for s in stores if s.hint in (None, fallback_hint(s))]
    present = {s.status for s in stores}
    hints = [hint(stores, config) for status, hint in _STATUS_HINTS.items() if status in present]
    return hints + store_hints


if __name__ == "__main__":
    app()
