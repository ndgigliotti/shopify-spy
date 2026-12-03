## Project Overview

Shopify Spy is a Python library and CLI for extracting product and collection data from Shopify, WooCommerce, Magento, BigCommerce, Squarespace, PrestaShop, Wix and other stores through their public JSON and GraphQL endpoints and product-page JSON-LD (curl_cffi + asyncio).

## Common Commands

```bash
uv sync --no-config         # Install dependencies (dev group included)
uv run --no-config pytest -n 8 # Run tests in parallel (integration and e2e deselected by default)
uv run --no-config ruff check . && uv run --no-config ruff format .  # Lint and format
uv run --no-config kingfisher scan . --no-validate --no-update-check --branch HEAD --baseline-file .kingfisher-baseline.yaml --exclude .venv --exclude __pycache__ --exclude .pytest_cache --exclude build --exclude dist  # Secret scan as CI runs it; mark fake credentials `# kingfisher:ignore`
```

Always pass `--no-config`: a user-level uv config can write an `exclude-newer` block into `uv.lock`, which must not be committed.

For one-off scrapes and live checks, write a script against the library (`import shopify_spy as spy`; `help(spy.scrape)`) rather than driving the CLI.

## Architecture

Layers, top to bottom; lower layers never import higher ones, and only the CLI imports `typer`, `rich` or `yaml`. The public API is what `__init__.py` exports; `_` modules are private. The library is a first-class interface: an option or behavior change updates the CLI, `_SCRAPE_DOC` in `_api.py`, and the README, every `docs/` page and the `skills/shopify-spy/` agent skill that cover it together (`docs/output.md` for schema, column and format changes; `docs/troubleshooting.md` for statuses, exit codes and hints).

- **CLI** (`cli.py`, `_config.py`, `_skill.py`): Typer app built on `scrape_async`. YAML config precedence: defaults -> config file -> CLI args; `Config.to_kwargs()` maps config to library options. `FETCHER_FACTORY` is the test hook for a fake transport.
- **Public API** (`_api.py`, `_export.py`, `_summary.py`, `_types.py`): `scrape()` (sync; steps a private event loop whose clock excludes paused time) and `scrape_async()`; `on_failure` raises `ScrapeFailed` by default. Writers match the old Scrapy exporters byte for byte (JSONL/JSON/XML).
- **Runner** (`_runner.py`, `_results.py`): one driver task owns all store tasks and feeds a bounded queue; per-store error isolation, `max_items_per_store`, bail, graceful shutdown; `StoreResult`/`StoreStatus`/`RunResult`. Never hold a TaskGroup or timeout across a `yield`.
- **Adapters** (`_shopify.py`, `_woocommerce.py`, `_magento.py`, `_bigcommerce.py`, `_generic.py`, `_squarespace.py`, `_prestashop.py`, `_wix.py`, `_sitemap.py`, `_images.py`): `run(ctx, emit)` coroutines. Shopify tries bulk `/products.json`, falls back to the sitemap; WooCommerce pages the Store API; Magento pages the storefront GraphQL `products` query; BigCommerce reads the homepage's Storefront API token and pages `site.products` over POST `/graphql`; `_generic.py` (`generic`) reads schema.org Product data (JSON-LD or microdata) from sitemap-listed product pages; `_squarespace.py` reads those pages with robots.txt obeyed, else `?format=json` collections; `_prestashop.py` pages category listing JSON, falling back to product pages; `_wix.py` takes the Wix Stores visitor token and pages `catalog.products` over POST, falling back to product pages.
- **Session** (`_session.py`, `_policy.py`, `_proxies.py`): per-store `StoreSession` (dedupe, robots.txt, retries that may switch proxy, then browser profile, on a 403 or 429, hop-by-hop redirects, stats) over a run-wide `HostRegistry` (robots cache, concurrency and AutoThrottle slots keyed by origin, never by proxy) and, with a proxy list, a run-wide `ProxyPool`.
- **Transport** (`_fetch.py`): `Fetcher` protocol; `CurlCffiFetcher` (browser profiles, or plain with `impersonate=None` for a custom user agent), plus `FakeFetcher`/`ReplayFetcher` for tests.

A new runtime dependency also goes in `nix/package.nix` (checked by `nix flake check`).

Design history and remaining roadmap: `.context/httpx-library-rewrite.md`.

## Testing

`pytest` by default deselects tests marked `integration` (see `pyproject.toml` `addopts`). Integration tests call real stores. Run them explicitly with:

```bash
uv run --no-config pytest -m integration
```

Tests marked `e2e` (`tests/test_e2e_*.py`) run the CLI against local HTTP servers that each play one store scenario (robots.txt blocks, redirects, retried 403s, hangs, a store past the 25,000-product bulk limit) and check the per-store status and output. They are also deselected by default. Servers bind port 0, ports meant to refuse connections stay bound for the whole test, and output goes under `tmp_path`, so tests stay safe under pytest-xdist. Run them after changing the diagnosis, the session layer or an adapter:

```bash
uv run --no-config pytest -n 8 -m e2e
```

Before a release, `scripts/contract_test.py` diffs the CLI against the previous release on local stores (usage in its docstring).

## Git Conventions

Feature branches: `feat/<description>`
