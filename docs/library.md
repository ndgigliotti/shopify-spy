# Use as a library

The CLI is built on a Python API that scripts and coding agents can use directly. `scrape()` yields items as plain dicts while the stores are scraped, so a script can scrape, filter and save in one pass. `help(spy.scrape)` documents every option. A `uv tool` or `pipx` install only provides the command, so install the package where your script runs: `uv add shopify-spy` in a project, or `uv run --with 'shopify-spy>=0.8' python script.py` for a one-off script. [Installation](install.md#as-a-library) covers the rest.

```python
import shopify_spy as spy

# Items arrive as plain dicts while stores are scraped
for item in spy.scrape("https://www.example.com", max_items_per_store=100):
    print(item["product"]["title"])

# Several stores; stream to a file and inspect failures afterwards
run = spy.scrape(["a.com", "b.com"], on_failure="warn")
spy.write_items(run, "products.jsonl")
for store in run.result.failed:
    print(store.input_url, store.status, store.hint)

# Learn the schema from one item
item = spy.scrape("a.com").first()
print(spy.summarize(item))  # title, prices as Decimal, URL: same fields on every platform

# Filter across platforms and write a CSV
rows = (spy.summarize(i) for i in spy.scrape(urls))
spy.write_items((r.asdict() for r in rows if r.min_price and r.min_price < 50), "cheap.csv")

# Retry stores that robots.txt blocked
result = spy.scrape(spy.read_url_file("stores.txt"), on_failure="ignore").collect()
blocked = [s.input_url for s in result.failed if s.status == "robots_blocked"]
spy.write_items(spy.scrape(blocked, respect_robots_txt=False), "products.jsonl", append=True)
```

Items are plain dicts with typed definitions (`ShopifyProductItem`, `ShopifyCollectionItem`, `WooCommerceProductItem`, `MagentoProductItem`, `BigCommerceProductItem`, `GenericProductItem`, `SquarespaceProductItem`, `PrestaShopProductItem`, `WixProductItem`), in the native shapes described under [Output](output.md#shopify-items). By default (`platform="auto"`) each store's platform is detected before it is scraped, so one call can mix platforms, and a store with no platform detected is read as `"generic"`, as is a detected BigCommerce store whose homepage exposes no Storefront API token (see [Auto](platforms.md#auto)). Pass `platform="shopify"`, `platform="woocommerce"`, `platform="magento"` or `platform="bigcommerce"` to skip detection for a store you know. `platform="magento"` reads the storefront GraphQL API, or the product pages as `"generic"` does (`source="product_page"`) when its first page can't be used (see [Magento stores](troubleshooting.md#magento-stores)). `platform="generic"` reads any other store from the schema.org Product data on its product pages, at one request per product, so set `max_items_per_store` for a sample (see [Generic stores](troubleshooting.md#generic-stores)). `platform="squarespace"` reads a Squarespace store's product pages the same way, or, with `respect_robots_txt=False`, its collections' `?format=json` data, which robots.txt disallows; each item's `source` (`product_page` or `format_json`) says which (see [Squarespace stores](troubleshooting.md#squarespace-stores)). `platform="prestashop"` pages a PrestaShop store's category listings as JSON (`source="category_listing"`), and reads its product pages as `"generic"` does (`source="product_page"`) when no listing gives a product (see [PrestaShop stores](troubleshooting.md#prestashop-stores)). `platform="wix"` reads a Wix store's catalog through the Wix Stores storefront API (`source` `catalog_api`), or its product pages when that API fails (`source` `product_page`; see [Wix stores](troubleshooting.md#wix-stores)). `summarize()` gives the same fields on every platform.

## A workflow for coding agents

With nothing to install, an agent can learn a store's item shape and then write a script that keeps only what the task needs:

1. `uvx shopify-spy scrape --peek URL` prints one item.
2. A script run with `uv run --with 'shopify-spy>=0.8' python script.py` filters and saves the items.
3. The [CLI](cli.md) is simpler for whole-catalog dumps and image downloads.

## How a run works

`scrape()` returns a run without fetching anything; stores are scraped while something iterates it, one item at a time. Items aren't kept, so memory stays flat however big the catalog; a consumer that stops pulling pauses the fetching after a small buffer, and a run can be iterated only once (call `scrape()` again for another pass). A second attempt, including `first()` or `collect()`, raises `RuntimeError` and leaves the first iteration running.

- Iterating the run yourself, or passing it to `write_items()`, streams. `run.collect()` and `list(run)` hold every item in memory.
- `run.result` (the per-store results) is available once iteration ends, and `run.stores` gives a snapshot mid-run.
- Leaving early (`break`, `run.close()`, or the end of a `with spy.scrape(...) as run:` block) stops the run and drops the items it had fetched but not yet handed over, so an iterator still open just ends. Stores that hadn't finished get the `finish_reason` `closed`.

## Failures

Failures are never silent. By default `scrape()` raises `ScrapeFailed`, listing each store's status, when every store failed. `on_failure="warn"` or `"ignore"` relax that, and `strict=True` raises when any store failed, counting `partial` stores as failures.

Each `StoreResult` has a `status`, an item count and sometimes a `hint`, such as a likely wrong `platform`. `platform` is the adapter that ran, which with `platform="auto"` is the detected one (`"auto"` when detection reached no verdict, `"generic"` for a detected BigCommerce store whose homepage exposes no Storefront API token), and `detection` is `"detected"`, `"not_detected"` (read as generic) or `"failed"` (the status says why); it is `None` when the platform was given. `detection_note` says what detection saw when it reached no verdict, such as `"the homepage had no platform markers; the WooCommerce probe confirmed nothing; cut short waiting on the Magento probe"`, or when it read the store as generic after a request was refused, failed or ran out of time, or why it read a detected BigCommerce store as generic (`"BigCommerce detected, but the homepage exposes no Storefront API token"`, with `detection` `"detected"`); it is `None` otherwise, and the `hint` carries it. `detection_seconds` is how long detection took when it ended on its own; it has its own `bail`-length limit, and the chosen platform's scrape then gets the full `bail`. `stop_note` says why part of the catalog couldn't be read, on any platform but PrestaShop, and on Shopify only for a store read from its product pages (a Squarespace collection page that couldn't be read doesn't set it either, so a partial store can have none): a pager or listing that stopped early (`"stopped at https://store.com/graphql page 6: not JSON (HTTP 200, 416335 bytes, application/json)"`), lost details (`"3239 of 3339 variations kept only their ID and attributes (no price, SKU or stock): too slow before the first item"`), listed product pages that gave no item (`"7 of 472 listed product pages gave no item: 7 answered 404"`), a generic store's listed pages that failed (`"8 listed pages failed: 3 answered 502, 4 answered 521, 1 answered 522; 5 answered 404"`), or a generic store's `"stopped after 100 pages without a new product; 40 listed pages unread"`. Several reasons are joined with `; `. It can sit on a complete store, explaining a gap that doesn't make it partial, such as product pages that answered 404; it is `None` when nothing is known missing, and the `hint` carries it when no other hint applies, or after the reason an `"auto"` store was read as `"generic"`, in place of the hint a store read from its product pages otherwise gets. `challenge` is the kind of Cloudflare challenge the store answered with (`"non-interactive"`, `"managed"`, `"interactive"`, `"turnstile"` or `"unknown"`; see [Challenge pages](troubleshooting.md#challenge-pages)), and `None` without one. `products_from` names the `myshopify.com` domain a [headless store](troubleshooting.md#headless-shopify-stores)'s products came from, or is `"product pages"` for a [PrestaShop store](troubleshooting.md#prestashop-stores) whose products came from its product pages rather than its category listings, a [Wix store](troubleshooting.md#wix-stores) read from its product pages after its catalog API gave none, a [Magento store](troubleshooting.md#magento-stores) read from its product pages because its storefront GraphQL query couldn't be used, or a [headless Shopify store](troubleshooting.md#headless-shopify-stores) read from its product pages because its product .json URLs answered 404 or 410, and is `None` otherwise. `robots_unreachable` lists the origins whose robots.txt couldn't be fetched (no answer, or a final 5xx, 429 or 430 with no rules in its body), so their rules weren't applied; see [robots.txt that couldn't be fetched](troubleshooting.md#robotstxt-that-couldnt-be-fetched). With `proxies=`, `proxy` is the `scheme://host:port` of the proxy the store last used (no credentials or session id), `proxy_line` its 1-based place in the list, and `proxy_changes` how many times the store switched proxy or session; they are `None`, `None` and `0` without a list, `proxy=` included. A store that only answered 429s or 430s, or that they held up until `bail` fired, is `rate_limited`, and one that only answered 5xx errors is `unavailable`; both are failures worth retrying later. [Troubleshooting](troubleshooting.md#store-statuses) lists every status and what to do about it.

## Options

The options match the CLI: `platform`, `products`, `collections`, `images` (with `images_dir`), `max_items_per_store`, `bail`, `concurrent_requests`, `request_timeout`, `retries`, `user_agent`, `respect_robots_txt`, `verify_tls`, `proxy`, `proxies`, `impersonate`, `rotate`, `max_concurrent_stores`, `throttle` and the `throttle_*` settings. `help(spy.scrape)` gives each one's meaning and default.

- `max_items_per_store` is per store; use `itertools.islice` for a total.
- `throttle_min_delay` (default 1.0) is the shortest gap between page and API requests to one host (at most 1 per second), and `throttle_image_delay` (default 0.25) the shortest gap between image downloads from one host (at most 4 per second). Neither applies with `throttle=False`. A robots.txt `Crawl-delay` or `Request-rate` is honored either way, capped at `throttle_max_delay`, unless `respect_robots_txt=False`. `throttle_jitter` (default 0.5, from 0 to 1) sets how much the gaps vary: a gap at the minimum is 1 to 1.5 times it, and 0 makes the spacing exact.
- A `Retry-After` longer than 60 seconds isn't retried early: the host is paused for it and the request ends as if its retries had run out, so a store with no successful response ends `rate_limited` for a 429 or 430 (`unavailable` for a 503). The pause is logged as a `Pausing requests to ...` warning on the `shopify_spy` logger, which shows once you configure logging (the package attaches a `NullHandler`, so nothing prints by default).
- `proxy=` sends every request through one proxy, overriding the environment variables. See [Proxies](cli.md#proxies) for the URL forms, credentials and when a proxy helps. Through a proxy, only literal IP addresses and `localhost` names are checked against the [non-public address rule](troubleshooting.md#refused-requests-to-non-public-addresses).
- `proxies=[...]` spreads the stores over a list of proxies, each store keeping one for its run; `proxies=Path("proxies.txt").read_text().splitlines()` reads a proxy file as the CLI's `--proxy-file` does. Items take the same forms as the file's lines, including `{session}` for a per-store gateway session, and a bad item raises `ValueError` naming its 1-based position, never its text. It can't be combined with `proxy=`. See [Proxy lists](cli.md#proxy-lists).
- Requests use a current browser's TLS and HTTP/2 settings and headers through curl_cffi, starting as `chrome`. `impersonate="safari"` picks another first profile. `user_agent=` sends plain requests through curl_cffi instead, with no browser profile and exactly that user agent. An unknown profile, or `user_agent=` with an `impersonate` profile, raises `ValueError`. See [Browser profiles](cli.md#browser-profiles).
- After a 403 or 429, a store may retry once as another profile (`rotate=False` turns that off); `StoreResult.identity_changes` counts the switches. With `proxies=`, a refusal also moves the store to another proxy or gateway session, counted in `StoreResult.proxy_changes`. A 429 changes only the proxy, since rate limits are counted per address; a 403 or a challenge page switches the profile in the same step. Once a switched-to proxy is refused too, later refusals switch only the profile. See [Retries and identities](troubleshooting.md#retries-and-identities).

## Images

`images=True, images_dir="images"` saves files under `images/full/`. Each item's `scraped_images` records have a `path` relative to `images_dir`, so the file is `Path(images_dir) / record["path"]`. [Images](output.md#images) describes the records and formats.

## Schemas

`write_items(run, "products.jsonl")` writes items as scraped. With `schema="unified"`, it writes the same one-row-per-variant records as the CLI's `--schema unified`, shared by every platform (see [Unified schema](output.md#unified-schema)), so items from Shopify, WooCommerce, Magento, BigCommerce, generic, Squarespace and Wix runs can go in one file.

- CSV and Excel are always unified; `schema="native"` raises `ValueError`.
- `fields=[...]` picks unified columns. A name that isn't one of them is logged and left empty.
- Other dicts, such as `summarize(item).asdict()`, get a column per key.
- `"products.xlsx"` writes the unified rows as typed cells (see [Excel output](output.md#excel-output)), keeping rows in a temporary folder next to the file until it closes.
- A write that fails partway leaves the file ending on the last whole item.
- `append=True` adds to a JSONL or CSV file. A CSV keeps its header, and rows follow its column order whatever order `fields` lists them in; `fields` naming other columns raises `ValueError` before anything is written.

## No side effects

Nothing is written unless `images=True`, no config file is read, and nothing is printed. Logs go to the `shopify_spy` logger, and `on_failure="warn"` issues a `ScrapeWarning`, which Python shows on stderr.

## Async code and notebooks

Async code uses `scrape_async()`, which takes the same options:

```python
async for item in spy.scrape_async("https://www.example.com"):
    ...

result = await spy.scrape_async(urls, platform="woocommerce")  # RunResult with .items
```

`scrape()` runs its own event loop, so it raises a clear error inside an already running loop (Jupyter, async frameworks); use `scrape_async()` there.
