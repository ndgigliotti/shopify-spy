# Failures

Every store ends with a status. A run that produced items can still have
failed stores, so check each one:

- **CLI:** the status file's `.urls[]` entries (`code`, `hint`,
  `suggested_platform`, `detection`), and the end-of-run summary, which prints
  each failed store's status and hint. Details are in the log file
  (`Log: ...`, or the status file's `log_file`).
- **Library:** `run.result.stores`, each a `StoreResult` with `status`, `hint`,
  `suggested_platform`, `detection`, `detection_note` and `errors` (the
  messages the log file has). `run.result.failed` leaves out `partial`,
  `empty` and `stopped` stores, so check `status` on every store.

Read the hint first: it is specific to the store and usually names the fix.

## What to do

| `code` | What to do |
|---|---|
| `ok` | Nothing; items were scraped. |
| `partial` | Items were kept, but part of the catalog couldn't be read. Use them, tell the user the catalog may be incomplete, and say why: `stop_note` (in the status file and `StoreResult`) names the page a pager stopped at or the details lost, such as WooCommerce variations without prices; a Shopify or PrestaShop store, or a Squarespace collection page, doesn't set it, so read the log there. A later run may get the rest. A generic store whose `stop_note` says "N listed pages failed" had pages answer an error status or not respond; a later run may read them. One whose `stop_note` says it stopped after 100 pages without a new product won't give more with a larger `--limit` or `--bail`; when the note says the pages left were unlikely products, the store is `ok` and complete. One whose `stop_note` says it stopped at a bot-check page, or after 10 pages in a row gave the same answer, was refused: report that, and don't retry it in a loop. |
| `empty` | The store answered but listed no products. Check the URL is the store itself, not a page on another site. |
| `timed_out` | No item within `--bail` seconds (30 by default). For a slow or large store, retry with a larger `--bail` (`bail=` in the library), or name the platform to skip detection. |
| `forbidden` | The store refused (403), also after one retry as another browser profile, or answered with a bot-check page (a Cloudflare challenge or PerimeterX block page, under any status; `challenge` names it). Report it; don't try to get around it. |
| `not_found` | 404s only. Check the URL, then the platform: a store read with the wrong platform usually ends here. Follow the hint or `suggested_platform`. |
| `robots_blocked` | robots.txt disallows what the scrape needs. Stop and tell the user. `--ignore-robots` (`respect_robots_txt=False`) reads it anyway, but only the user can decide that; ask first. |
| `rate_limited` | 429s, or Shopify's 430s. Retry later, once, not in a loop; with throttling on and, if it repeats, a higher `--min-delay`. Never lower the delay or turn throttling off. |
| `unavailable` | 5xx errors, often an outage. Retry later, once. |
| `tls_error` | The certificate failed verification. Behind a company proxy, the user can point `SSL_CERT_FILE` at its CA. `--insecure` (`verify_tls=False`) turns checking off; ask the user first. |
| `no_response` | DNS, connection or proxy failure. Check the URL resolves. If a proxy is in use, the hint says to check it; the user fixes the proxy variable or proxy file, never you. With a proxy list, every proxy having failed (bad credentials, unreachable) ends the remaining stores here; the log names each benched line. |
| `error` | Read `errors` or the log file. Common: a Magento GraphQL answer without products whose product pages gave none, a BigCommerce GraphQL answer without products, a BigCommerce homepage without a Storefront API token when `bigcommerce` was named (leave the platform out, or try `generic`) or with only expired ones, a Wix site without the Wix Stores app (try `generic`), a generic store without schema.org Product data, which can't be read (its error counts the pages read by URL shape, and when it says the product pages may not publish Product data, a larger `--bail` won't help), or a PrestaShop store whose category listings and product pages both gave no product. |
| `stopped` | Interrupted or closed early before any item. Run it again if that wasn't intended. |
| `invalid_url` | The status file skipped a malformed line in `--url-file`. Fix the line. |

## Platform problems

- **A wrong-platform hint** (`looks like WooCommerce; use the woocommerce
  platform`, or a `suggested_platform`): run that store again with that
  `--platform`.
- **`detection` is `failed`:** detection reached no verdict, and the status
  says why (often `forbidden` or `timed_out`). If you or the user know the
  platform, name it; `detection_note` says what detection saw.
- **`detection` is `not_detected`:** the store was read as `generic`, one
  request per product page, found from its sitemaps or by following links. If it runs on a platform with its own adapter,
  name it; it reads far more in far fewer requests.
- **`detection` is `detected` but `platform` is `generic`:** a BigCommerce store
  whose homepage exposes no Storefront API token, so its product pages were read
  instead, one request per product. The hint (and `detection_note`) says so even
  when the store is `ok`. The items are fine; don't name `bigcommerce`, which
  fails on such a store. Sample a big catalog with `--limit`.
- **Generic or Squarespace store failed with no Product data:** the pages are
  built in the browser or have no schema.org data. There is no other route;
  say so rather than reaching for another tool.
- **PrestaShop `products_from` is `product pages`:** no category listing
  answered JSON with a product (or the store runs PrestaShop 1.6), so product
  pages were read instead, one request per product, as `generic` reads them.
  The items are fine; a big catalog takes longer, so sample with `--limit`.
- **Magento `products_from` is `product pages`:** the GraphQL query 404ed,
  robots.txt disallowed it, or it answered a GraphQL error, so product pages
  were read instead, one request per product, as `generic` reads them. The
  items are `GenericProductItem`s; sample a big catalog with `--limit`. When
  the product pages stopped short or left a gap, as for a PrestaShop store read
  this way, the hint is the `stop_note` saying what was left unread.
- **Shopify `products_from` is `product pages`:** a headless store whose
  `/products.json` and listed product `.json` URLs answered 404 or 410 while a
  product's page answered, so the product pages were read instead, one request
  per product, as `generic` reads them. The items are `GenericProductItem`s
  with `platform` `shopify`; sample a big catalog with `--limit`. A gap left by
  the pages makes the hint the `stop_note`, as for Magento.
- **Magento `robots_blocked`:** many Magento stores disallow URLs with query
  strings, which covers the GraphQL query. The product pages are read instead;
  this status means they gave nothing either. The hint says so. Same rule: ask
  the user before `--ignore-robots`.

## Usage errors

A wrong flag, a value out of range or a malformed URL argument stops the CLI
before anything is scraped, with the reason on one line. Read the message and
`spy scrape --help`, fix the command, and run it again. Exit codes are listed
under
[Exit status](https://github.com/ndgigliotti/shopify-spy/blob/v0.8.2/docs/troubleshooting.md#exit-status).

More: [Troubleshooting](https://github.com/ndgigliotti/shopify-spy/blob/v0.8.2/docs/troubleshooting.md#store-statuses).
