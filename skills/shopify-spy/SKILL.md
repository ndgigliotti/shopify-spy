---
name: shopify-spy
description: >-
  Scrape product, price, variant, stock, image and collection data from online
  stores with the shopify-spy CLI or Python library: Shopify, WooCommerce,
  Magento, BigCommerce, Squarespace, PrestaShop, Wix, and any other store whose
  product pages carry schema.org Product data (custom sites). Use it for
  catalog dumps, price lists and price comparison, competitor or assortment
  monitoring, product feeds, downloading product images, or turning a store's
  catalog into JSONL, CSV, Excel or a pandas table. It reads public JSON and
  GraphQL endpoints, honors robots.txt and throttles itself.
license: MIT
compatibility: Needs network access, and Python 3.11+ with uv (or an installed shopify-spy package).
metadata:
  version: "0.8.2"
---

# shopify-spy

shopify-spy reads a store's catalog from its public endpoints (Shopify's
`/products.json`, the WooCommerce Store API, Magento's, BigCommerce's and
Wix's storefront GraphQL, product-page schema.org data) and yields one item per
product. It ships two interfaces: the `spy` CLI and the `shopify_spy` Python
library. Nothing needs installing first:

```bash
uvx shopify-spy scrape --peek https://www.example.com   # one item as JSONL, writes nothing
uv run --with 'shopify-spy>=0.8' python script.py       # a library script
```

Run the CLI as `uvx shopify-spy ...` (or `uvx --from shopify-spy spy ...`),
never `uvx spy`, which fetches an unrelated package. Once installed, `spy` and
`shopify-spy` are the same command. `spy scrape --help` and `help(spy.scrape)`
list every option with its default; read them rather than guessing a flag.

## Workflow

1. **Look at one item.** `uvx shopify-spy scrape --peek URL 2>/dev/null` prints
   one item as JSONL on stdout and creates no files. Its `platform` field says
   which adapter read it, and the shape differs per platform. Add
   `--schema unified` to see the same item as flat per-variant rows instead.
2. **Write a library script** that scrapes, filters and saves only what the
   task needs, in one pass. `spy.summarize(item)` gives the same fields (title,
   prices as `Decimal`, URL) on every platform. Recipes:
   [references/library.md](references/library.md).
3. **Use the CLI for whole-catalog dumps and images**: `--format csv`,
   `--schema unified`, `--images`, `--url-file`. Recipes:
   [references/cli.md](references/cli.md).
4. **Check how each store did.** A run that produced items can still have
   failed stores. Read the status file (CLI) or `run.result.stores` (library)
   and act on each status: [references/failures.md](references/failures.md).

CLI or library: use the library when the task filters, joins, reshapes or
computes on items, or when it must react to failures in code. Use the CLI when
the task wants every item in a file, wants images on disk, or is a one-off
look. Don't parse the CLI's terminal output; read its status file instead.

## Platforms

Leave `--platform` out (`auto`, the default; `platform="auto"` in the library)
and each store's platform is detected before it is scraped, so one run can mix
platforms. Naming one skips detection: `shopify`, `woocommerce`, `magento`,
`bigcommerce`, `squarespace`, `prestashop`, `wix` or `generic`. Name it when you
know it, or when a store's hint or `detection: failed` says to.

- `shopify`, `woocommerce`, `magento` and `bigcommerce` read the platform's own
  API: many products per request, with variants and stock. When Magento's
  GraphQL query 404s, is disallowed by robots.txt or answers an error, it reads
  product pages instead (`products_from` is `product pages`), and so does a
  headless Shopify store whose product .json URLs answer 404.
- `prestashop` pages each category's listing as JSON, many products per
  request but without stock, and falls back to product pages when no listing
  answers JSON. A product is emitted once, with its default `category_name`.
- `wix` reads the Wix Stores catalog API, 100 products a request. When that
  API fails or refuses, it reads the product pages the store's sitemap lists,
  one request per product, and `products_from` says `product pages`.
- `generic` (any other store) and `squarespace` read product pages, one
  request per product, so a big catalog takes hours. Sample with `--limit N`
  (`max_items_per_store=N`) unless the user wants everything. `generic` reads
  the pages its sitemaps list, emits each product once (by group ID, SKU, GTIN
  or MPN, else URL), and follows same-site links when they give nothing; it
  stops after 100 pages without a new product (after one more try from the
  homepage's and product pages' links), and at once at a bot-check page or 10
  pages in a row with the same non-answer, and ends `partial`, with `stop_note`
  saying why and what it left unread. Listed pages that answered an error
  status or didn't respond also make it `partial`, with `stop_note` counting
  them (`8 listed pages failed: 3 answered 502, 4 answered 521, 1 answered 522; 5 answered 404`). When only unlikely pages (blog, news,
  careers, legal or German info pages such as `impressum`, or shapes that gave
  no product) were left, it ends `ok` with a `stop_note` naming them.
- On any platform but Shopify (unless read from product pages) and PrestaShop,
  `stop_note` (also in the status file) says why part of a catalog couldn't be
  read: a page that stopped the pager, WooCommerce variations without prices,
  product pages that answered 404.
  It can be set on an `ok` store too; report it to the user with the items.
- A store with no platform detected is read as `generic`. So is a BigCommerce
  store whose homepage exposes no API token, when `--platform` is left out: its
  `platform` is `generic`, `detection` is `detected`, and the hint says why.
- `--no-products` applies to Shopify stores only. `--collections` reads
  Shopify collections, or adds each Wix product's category names.

## Politeness

These are the user's requests to someone else's server. Keep them light.

- Honor robots.txt. Never add `--ignore-robots` (`respect_robots_txt=False`)
  or `--insecure` (`verify_tls=False`) on your own: say why the store needs it
  and ask the user first.
- Don't turn off throttling to go faster: no `--no-throttle`, no lower
  `--min-delay` or `--image-delay`, no higher `--concurrent`. The defaults keep
  to about one request per second per host.
- A `rate_limited` or `unavailable` store is a store to retry later, not in a
  loop. Raise `--min-delay` if it keeps happening.
- Leave `--user-agent` and `--impersonate` at their defaults unless the user
  asks for a specific value.
- Sample with `--limit` while exploring; scrape the full catalog once you know
  what the task needs.

## Proxies

Never ask the user for a proxy password, and never put one on a command line,
in a script or in a config file: it would land in the transcript. Requests
already honor `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY` and `NO_PROXY`; if the
user wants a proxy with credentials, they set the variable themselves before
starting the agent, with `/`, `?` and `#` in the credentials percent-encoded.

A proxy list (`--proxy-file FILE`, `proxies=[...]` in the library) spreads the
stores over several proxies and retries a refused store through another one.
It keeps the same pace per store, but it is opt-in persistence against a store
that refused: use one only when the user asks for it. The user writes the file;
pass its path and never read, print or copy it, since it holds credentials.
The status file's `proxy`, `proxy_line` and `proxy_changes` say which proxy
each store ended on.
See [Proxies](https://github.com/ndgigliotti/shopify-spy/blob/v0.8.2/docs/cli.md#proxies).

## References

- [references/library.md](references/library.md): Python recipes (scrape and
  filter, `summarize()`, `write_items()`, several stores, failures, async).
- [references/cli.md](references/cli.md): CLI recipes, where the files land,
  reading the status file with jq.
- [references/items.md](references/items.md): each platform's item shape as
  key paths, and the unified columns, for filters and jq queries.
- [references/failures.md](references/failures.md): each store status and what
  to do about it.
