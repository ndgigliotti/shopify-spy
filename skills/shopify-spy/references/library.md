# Library recipes

Run a script with `uv run --with 'shopify-spy>=0.8' python script.py`, or put
the dependency in the script itself so `uv run script.py` works anywhere:

```python
# /// script
# dependencies = ["shopify-spy>=0.8"]
# ///
import shopify_spy as spy
```

`spy.scrape()` yields items as plain dicts while the stores are scraped, so a
script can scrape, filter and save in one pass without holding the catalog in
memory. It takes the same options as the CLI, under their own names
(`max_items_per_store=` for `--limit`, `respect_robots_txt=` for
`--ignore-robots`); `help(spy.scrape)` lists them.

## Scrape and filter

```python
import shopify_spy as spy

rows = []
for item in spy.scrape("https://www.example.com"):
    s = spy.summarize(item)
    if s.min_price is not None and s.min_price < 50:
        rows.append(s.asdict())
spy.write_items(rows, "under-50.csv")
```

`spy.summarize(item)` reads any platform's item and returns an `ItemSummary`
with `kind` (`product` or `collection`), `platform`, `id`, `title`,
`min_price` and `max_price` (`Decimal`, already converted from WooCommerce's
minor units), `currency` (`None` for Shopify, whose `/products.json` has no
currency), `html_url`, `store` and `image_urls`. `.asdict()` turns it into a
dict with prices as strings. Filter on it rather than on the native shape
when the task spans platforms. For fields it lacks (SKUs, stock, tags), filter
on the native item ([items.md](items.md)) or on unified rows.

## Learn the shape first

```python
import json

import shopify_spy as spy

item = spy.scrape("https://www.example.com").first()
print(json.dumps(item, indent=2, default=str)[:4000])
print(spy.summarize(item))
```

`first()` stops the run after one item. A run can be iterated only once:
call `spy.scrape()` again for the real pass.

## Save per-variant rows

```python
import shopify_spy as spy

run = spy.scrape("https://www.example.com")
spy.write_items(
    run,
    "variants.jsonl",
    schema="unified",
    fields=["store", "title", "variant_title", "sku", "price", "currency", "available"],
)
```

The unified schema gives one row per variant with the same columns on every
platform ([items.md](items.md#unified-schema)). CSV and XLSX files are always
unified; JSONL, JSON and XML are native unless `schema="unified"`. `fields=`
picks columns. `append=True` adds to an existing JSONL or CSV file.
`write_items()` returns the number of items written, not rows.

## Several stores, then check failures

```python
import shopify_spy as spy

urls = spy.read_url_file("stores.txt")
run = spy.scrape(urls, on_failure="warn", max_items_per_store=200)
count = spy.write_items(run, "products.jsonl")

print(count, "items")
for store in run.result.stores:
    if store.status == "ok":
        continue
    print(store.input_url, store.status, store.hint)
    if store.detection == "failed":
        print("  detection:", store.detection_note)

retry_later = [s.input_url for s in run.result.failed if s.status in ("rate_limited", "unavailable")]
```

- By default, `scrape()` raises `ScrapeFailed` only when every store failed.
  `on_failure="warn"` issues a warning instead and `on_failure="ignore"` says
  nothing; `strict=True` raises when any store failed, counting `partial`.
- `run.result` exists once iteration ends (here, after `write_items()`).
  Each `StoreResult` has `status`, `items`, `hint`, `platform` (the adapter
  that ran), `detection` (`detected`, `not_detected`, `failed`, or `None` when
  the platform was given), `detection_note` (what left detection without a
  verdict or in doubt, or why a detected BigCommerce store was read as
  `generic`) and `errors`.
- `run.result.failed` lists the stores whose status is a failure, and
  `run.result.ok` the rest, including `partial`, `empty` (no items) and
  `stopped` stores. Loop over `run.result.stores` to see every status.
- What to do for each status: [failures.md](failures.md).

## Cap the total, not each store

```python
import itertools

import shopify_spy as spy

with spy.scrape(urls, max_items_per_store=100) as run:
    items = list(itertools.islice(run, 500))
```

`max_items_per_store` is per store. Leaving the `with` block stops the run.

## Collections and images

```python
import shopify_spy as spy

for item in spy.scrape("https://www.example.com", platform="shopify", collections=True):
    if "collection" in item:
        print(item["collection"]["title"])

run = spy.scrape("https://www.example.com", images=True, images_dir="images")
spy.write_items(run, "products.jsonl")
```

Collections are Shopify only. With `images=True`, each item gets
`scraped_images` records whose `path` is relative to `images_dir`, and the
files land under `images/full/`.

## Async code and notebooks

`spy.scrape()` runs its own event loop and raises inside a running one
(Jupyter, async frameworks). Use `spy.scrape_async()` there; it takes the same
options.

```python
import shopify_spy as spy


async def cheapest(urls):
    best = {}
    async for item in spy.scrape_async(urls, max_items_per_store=50):
        s = spy.summarize(item)
        if s.min_price is not None and (s.store not in best or s.min_price < best[s.store].min_price):
            best[s.store] = s
    return best


async def everything(urls):
    result = await spy.scrape_async(urls)  # a RunResult; .items holds every item
    return result.items, result.failed
```

In a notebook cell, `best = await cheapest(urls)`.

## Logs

Nothing prints by default; logs go to the `shopify_spy` logger. To watch a run,
configure logging first, for example `logging.basicConfig(level="INFO")`.

More: `help(spy.scrape)` and
[Use as a library](https://github.com/ndgigliotti/shopify-spy/blob/v0.8.1/docs/library.md).
