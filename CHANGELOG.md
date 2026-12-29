# Changelog

## 0.8.2

### Fixed

- During automatic detection, a failed or refused homepage request no longer
  undoes a browser profile or proxy change made by a concurrent `/products.json`
  probe ([#196](https://github.com/ndgigliotti/shopify-spy/issues/196)).

- With `--platform auto`, a store detected as BigCommerce whose homepage exposes no
  Storefront API token is read as `generic`, from its product pages, instead of
  ending `failed` with no items. Its `platform` is `generic` and its `detection`
  `detected`, and the summary, the hint and `StoreResult.detection_note` say
  `BigCommerce detected, but the homepage exposes no Storefront API token`.
  `--platform bigcommerce`, expired or rejected tokens and `/graphql` failures end
  as before ([Platform detection](docs/troubleshooting.md#platform-detection),
  [#217](https://github.com/ndgigliotti/shopify-spy/issues/217)).

- A host slowed by a rate limit speeds up again by elapsed time, not by request
  count, so a fast host no longer returns to the refused pace within about a
  minute. It takes about three minutes of normal answers to return to that pace,
  and about three more for each further halving of the delay
  ([Rate limiting](docs/troubleshooting.md#rate-limiting), [#215](https://github.com/ndgigliotti/shopify-spy/issues/215)).

- A 430, Shopify's rate-limit or security rejection, counts as a rate limit: it
  pauses and slows the host, honors `Retry-After` and is retried, without
  switching the browser profile or proxy (a challenge page is handled as before,
  whatever its status). A store that only answers 430 now ends `rate_limited`, a
  failure, rather than `empty`, and WooCommerce and Wix stores don't fall back to
  product pages on one
  ([Rate limiting](docs/troubleshooting.md#rate-limiting), [#215](https://github.com/ndgigliotti/shopify-spy/issues/215)).

- Quick redirects, 304s and 404s lower the auto-throttle delay as a 200 does, so
  a crawl with many of them no longer stays slow until the next 200. Errors still
  don't lower it, and neither does a bot-check page, whatever its status
  ([#215](https://github.com/ndgigliotti/shopify-spy/issues/215)).

## 0.8.1

### Fixed

- A generic store left `partial` by listed pages that answered an error status
  other than 404 or 410, or didn't respond, says so in its `stop_note` (and so its
  hint, the end-of-run summary and the status file), counting them by status with
  the gone pages beside them: `8 listed pages failed: 3 answered 502, 4 answered
  521, 1 answered 522; 5 answered 404`
  ([Generic stores](docs/troubleshooting.md#generic-stores), [#205](https://github.com/ndgigliotti/shopify-spy/issues/205)).

- A generic store emits each product once: a page whose Product carries a
  `productGroupID` (on a `ProductGroup`), SKU, GTIN or MPN already emitted for the
  store gives no item and doesn't count toward `--limit`, so locale copies
  (`/shop/x.html` and `/us/shop/x.html`), per-colour pages that each carry the
  whole group, and parent pages that repeat a variant's SKU no longer give an item
  each. Placeholder values (blank, `n/a`, zeros, the brand's name) don't identify a
  product, one that ten differently named products carry is taken for a
  theme's filler value and no longer used, and a Product without a name isn't
  known by its identifier. Pages without one keep the URL key,
  now compared with the path's case ignored, and a link differing from a page
  already queued only by case isn't requested
  ([Generic items](docs/output.md#generic-items), [#166](https://github.com/ndgigliotti/shopify-spy/issues/166)).

- A review widget's shop-wide rating block, written as a `Product` with no offers
  and no SKU named like its brand, is no longer read as a product; among several
  Products none of which names the page, the one with offers or a SKU is chosen
  ([#165](https://github.com/ndgigliotti/shopify-spy/issues/165)).

- A generic store that would stop after 100 pages without a new product, with
  listed pages that may be products left, first reads its homepage's links (once,
  reusing detection's copy) and the links its product pages gave of a URL shape
  that gave a product, which are held until then and cost no request on a store
  read to its end ([Generic](docs/platforms.md#generic), [#167](https://github.com/ndgigliotti/shopify-spy/issues/167)).

- Shopware's `/{product-name}/{number}` URLs (`/LURCH-Trinkhalm-Schwarz/00240978`,
  `/feingebaeck-ruehrer/1081.44`) share one URL shape, read as likely products, so
  a sitemap that lists its categories first reaches its products early. A first
  segment in it that gives 12 pages without a Product is dropped alone, and the
  whole shape only after 12 different ones did; `career` and `jobs` pages are read
  as unlikely products ([#187](https://github.com/ndgigliotti/shopify-spy/issues/187)).

- A sitemap on another host that a generic store's robots.txt or sitemap index
  names is read when no sitemap on the store's own site serves, and only its pages
  on the store's site are; one left unread because an on-site one served is logged,
  and named in a link walk's note ([#188](https://github.com/ndgigliotti/shopify-spy/issues/188)).

- A generic store stopped after 100 pages without a new product with only unlikely
  products left unread (blog, news or career pages, pages of a dropped URL shape,
  or of a shape whose pages read had no Product) now ends `ok` and complete when its
  sitemaps were read to their end and no product came from a page they don't list,
  with a note naming them ("N listed pages left unread as unlikely products:
  /blog/{slug}"), rather than `partial` ([#189](https://github.com/ndgigliotti/shopify-spy/issues/189)).

- Shopware product URLs under their category path
  (`/{category}/.../{product-name}/{number}`, with a number of three or more
  digits) share one URL shape per segment count, read as likely products, so a
  sitemap that lists campaign, brand and category pages first reaches its products
  early; a top category in it that gives 12 pages without a Product is dropped
  alone. Pages under `informationen`, `produktratgeber`, `ratgeber`, `legal`,
  `karriere`, `kontakt`, `hilfe`, `impressum`, `datenschutz` and `agb` are read as
  unlikely products. A generic store without an item now counts its listed pages
  without a Product by URL shape in its error ("without a Product by URL shape:
  12 /{slug}/{num}, 8 /hockey/{slug}"), and, once a shape read as likely products
  was dropped for giving none, says the store's product pages may not publish
  Product data, so a higher `--bail` is unlikely to help
  ([Generic stores](docs/troubleshooting.md#generic-stores), [#204](https://github.com/ndgigliotti/shopify-spy/issues/204)).

## 0.8.0

### Added

- A `wix` platform (`--platform wix`, `platform="wix"`) that reads Wix Stores
  catalogs through the storefront GraphQL API the site's own store pages use, 100
  products a request, with the Wix Stores app's visitor token, so items have their
  SKUs, options and variants (`productItems`), where `generic` read one product
  page a request without them. Items are `WixProductItem`s with
  `source="catalog_api"`, and the unified schema gives a row per variant. With
  `--collections`, each product gets its category names (`categories`). The API is
  undocumented: when it fails or refuses (a 403 or a challenge, not a 429), or
  lists no products, the product pages `/store-products-sitemap.xml` lists are read
  as `generic` reads them (`source="product_page"`), and `StoreResult.products_from`
  says `product pages`. `auto` reads Wix stores with it rather than `generic`: the
  homepage is read for Wix markers too (`static.parastorage.com` or the
  `Wix.com Website Builder` generator tag), and Wix's visitor-token endpoint
  (`/_api/v1/access-tokens`) is probed when Wix's markers are among several
  platforms', and behind a homepage that is refused, challenged or fails while
  `/products.json` answered
  ([Wix](docs/platforms.md#wix), [#147](https://github.com/ndgigliotti/shopify-spy/issues/147)).

- A `prestashop` platform (`--platform prestashop`, `platform="prestashop"`) for
  PrestaShop 1.7 and 8 stores. It pages each category's listing as JSON
  (`?page=N&from-xhr`, the request the theme's own paging sends), so a page of
  products costs one request rather than one each. The categories linked from the
  homepage are paged first, then those the sitemap lists in one language; on a
  store with custom routes, up to five other pages (the sitemap module's entries
  at priority 0.8, pages of a category sitemap, the homepage's menu links) are
  requested as listings, and the rest of the source of one that answers listing
  JSON is paged too. Each product is emitted once, the first time a category
  lists it, as the listing entry without its cart URLs plus the homepage's
  `currency` (`PrestaShopProductItem`, `source: "category_listing"`);
  `category_name` is its default category, and its color variants get a unified
  row each, at the product's price. A category that fails or answers without
  listing JSON after a product was emitted makes the store partial, and so does
  reading categories found only on the homepage or by their listing. When no
  listing gives a product (a theme or module that changes the listing,
  robots.txt disallowing it, listings that all fail), or the homepage is
  PrestaShop 1.6's (no listing is requested), the listed product pages are read
  as `generic` reads them, following links as it does (`source:
  "product_page"`), and `StoreResult.products_from` and the status file's
  `products_from` say `product pages`. `auto` detects PrestaShop from the
  homepage's `var prestashop` (1.7 and 8) or `var static_token` (1.6), reusing
  that homepage request for the currency
  ([PrestaShop](docs/platforms.md#prestashop),
  [#146](https://github.com/ndgigliotti/shopify-spy/issues/146)).

### Changed

- A run's data, status and log files are named after what was scraped rather
  than the platform option: the store's host, with its dots turned into hyphens so
  the extension holds the only dot, then the UTC timestamp as before. A run over
  several stores is named after the first host and a count of the other hosts,
  and the new `--name` option (`output.name` in the config file) sets a name of
  your own, which may keep its dots
  ([Files](docs/output.md#files), [#171](https://github.com/ndgigliotti/shopify-spy/issues/171)):

  | Run | Before | After |
  | --- | --- | --- |
  | `spy scrape https://allbirds.com` | `auto_spider_2024-01-15T10-30-00+00-00.jsonl` | `allbirds-com_2024-01-15T10-30-00+00-00.jsonl` |
  | `spy scrape https://allbirds.co.uk` | `auto_spider_…` | `allbirds-co-uk_…` |
  | five stores, `https://allbirds.com` first | `auto_spider_…` | `allbirds-com+4_…` |
  | `spy scrape --name weekly …` | (no option) | `weekly_…` |

  Upgrading: scripts that glob `*_spider_*` must change; they can read the
  summary's `Data:`, `Status:` and `Log:` lines or the status file's `data_file`
  instead. Names no longer sort by time across stores: sort on the timestamp in
  the name, or read the status files. Names no longer carry the platform, so a run
  whose files must hold one platform or shape (DuckDB's native JSONL queries fail
  on a glob that mixes platforms) should set `--name`, as in
  `--platform shopify --name shopify-weekly`, then glob `shopify-weekly_*.jsonl`;
  the items' `platform` field still tells items apart inside a file or in pandas
  and Python. A multi-store run's default name changes when its URL list does, so
  scheduled or multi-store runs should set `--name` or `output.name` for a stable
  glob such as `weekly_*.jsonl`.

### Fixed

- A bot-check page served under a status other than 403, 429 or 503 is now
  recognized as a challenge: PerimeterX's block page ("Access to this page has
  been denied", often a 307 with no `Location`) under any status, and Cloudflare's
  "Just a moment..." page under any status when it loads Cloudflare's challenge
  script. It ends the request as a Cloudflare challenge always has (no retry or
  profile switch without a proxy list), isn't counted as a successful response, so
  a store with no other answer ends `forbidden`, and `StoreResult.challenge` is
  `"perimeterx"` for PerimeterX's page. A robots.txt answered with one counts as
  couldn't be fetched. A store read from its product pages (`generic`, and the
  product-page fallbacks of `magento`, `wix`, `prestashop` and `squarespace`) now
  stops at the first bot-check page, and after 10 pages in a row answer the same
  error or redirect status with the same body (not a 404 or 410), rather than
  sending page after page until the 100-page limit; its `stop_note` says where it
  stopped and how many listed pages were left unread, and counts the page as one
  that "answered with a bot-check page" rather than by its status
  ([Challenge pages](docs/troubleshooting.md#challenge-pages),
  [#186](https://github.com/ndgigliotti/shopify-spy/issues/186)).

- A Shopify product list (`/products.json` or a collection) no longer ends at a page
  with fewer than 250 products. Shopify can answer a short page, or even an empty
  one, before the end of a list, and a short page used to end paging with the store
  reported complete, so a large catalog could be read in part without notice. At the
  first empty `/products.json` page the store's sitemap is now read and compared
  with the products found: while it lists products not read yet, paging goes on past
  empty pages (up to five in a row) until an empty page comes once they are all
  read, and the sitemap fetches whatever is still missing. A store costs a few more requests: the empty page and its sitemap
  ([#181](https://github.com/ndgigliotti/shopify-spy/issues/181)).

- A child sitemap that several sitemap indexes list (a store whose robots.txt
  names per-language indexes and a combined `/sitemap.xml`) is read once and no
  longer counted as unreadable, which made a `generic` or `prestashop` store
  partial though every sitemap was read.
- Detection no longer requests the homepage again when `/products.json`
  redirects to it, or to the page the homepage redirects to, and a host whose
  robots.txt redirects to another host's (`www` to the bare domain) no longer has
  that robots.txt fetched again on the first request there
  ([#179](https://github.com/ndgigliotti/shopify-spy/issues/179)).
- A `/products.json` slow to answer 404 no longer uses up detection's bail-length
  limit before the homepage is read: with `--bail`, once it has taken a third of
  the store's remaining bail time, the homepage is requested alongside it, and one
  platform's homepage markers other than Shopify's settle detection without
  waiting for it, while a Shopify answer from it doesn't wait on the homepage.
  The default `--bail` is unchanged
  ([#180](https://github.com/ndgigliotti/shopify-spy/issues/180)).
- A Shopify store that rate limits one browser profile could fail detection
  rate limited when `/products.json` was slow enough to have the homepage
  requested alongside it: both requests were refused, the homepage's retry took
  the host's turn when the Retry-After pause ended, and the `/products.json`
  retry on the switched profile waited a throttle gap past `--bail`. A homepage
  rate limited there (429 or 503) is now retried only once `/products.json`
  settles nothing, and a homepage still waiting for its turn when
  `/products.json` is rate limited leaves the host's next turn to that retry
  ([#192](https://github.com/ndgigliotti/shopify-spy/issues/192)).
- Detection no longer fails a store with an error when the homepage requested
  alongside a slow `/products.json` runs past its time cap before either request
  got a response: the two requests' empty counts were taken for each other, and
  the `/products.json` answer that followed raised `list.remove(x): x not in list`
  ([#192](https://github.com/ndgigliotti/shopify-spy/issues/192)).
- WooCommerce paging stops at the last page the Store API's `X-WP-TotalPages`
  header names, rather than spending a request on an empty page past it
  ([#180](https://github.com/ndgigliotti/shopify-spy/issues/180)).
- A BigCommerce Catalyst storefront, and a Wix site without the Wix Stores app,
  now has `suggested_platform` `generic` and a hint to use it, where a detected one
  had a hint doubting detection
  ([#180](https://github.com/ndgigliotti/shopify-spy/issues/180)).
- A Magento store whose `/graphql` answers 404 or 410, whose robots.txt
  disallows the GraphQL query (`Disallow: /*?`), or whose first page is a
  GraphQL error is read from its product pages as `generic` reads them
  (`source="product_page"`, `StoreResult.products_from` `product pages`),
  rather than ending with no items. A store that looks like Shopify or
  WooCommerce, or answers 401, 403, 429 or a 5xx without a GraphQL error,
  doesn't fall back. A store read from its product pages, Magento or
  PrestaShop, that stopped short has its `stop_note` as its hint
  ([#173](https://github.com/ndgigliotti/shopify-spy/issues/173)).
- A headless Shopify store whose own `/products.json` and listed product `.json`
  URLs answer 404, with no `myshopify.com` domain to read, is read from its
  product pages as `generic` reads them (`platform="shopify"`,
  `source="product_page"`, `StoreResult.products_from` `product pages`), rather
  than ending with no items after one `.json` request per product and a hint to
  raise bail. While nothing has been read, the page of a product whose `.json`
  answered 404 or 410 is requested after 5, 50 and 500 such answers and once
  after the listing ends; the switch happens only when that page answers, so a
  store with some products gone reads them as before. When `/sitemap.xml` can't
  be read and no bulk list gave a product, the product sitemaps robots.txt names
  are read instead
  ([#182](https://github.com/ndgigliotti/shopify-spy/issues/182)).
- A Magento store without the inventory GraphQL module, which rejects
  `stock_status`, is read without it rather than failing, and its items have no
  `stock_status`
  ([#174](https://github.com/ndgigliotti/shopify-spy/issues/174)).
- Magento products visible in the catalog only are read: the query pages
  `filter: {}` rather than `search: ""`, then counts the search listing and
  pages it too when it is larger, keeping only products not already read. A
  store with at least as many catalog-only products as search-only ones still
  misses its search-only ones
  ([#175](https://github.com/ndgigliotti/shopify-spy/issues/175)).
- A store that ended partial, or complete with a known gap, now says why in
  `StoreResult.stop_note` and the status file's new `stop_note` key, not only in
  the log: a pager or listing that stopped after its first page (WooCommerce,
  BigCommerce, Magento, Wix), WooCommerce variations left without their prices,
  SKU and stock, BigCommerce products that kept only part of their variants,
  Magento products that failed to resolve, GraphQL errors that left product
  fields missing, and listed product pages that gave no item (Squarespace, Wix,
  PrestaShop and WooCommerce product pages; a page that answered 404 or 410,
  redirected elsewhere or was disallowed by robots.txt still leaves the store
  complete). Reasons are joined with `; `, and the hint carries them when no
  other hint applies
  ([#178](https://github.com/ndgigliotti/shopify-spy/issues/178)).
- A WooCommerce variation listing that ran out of its share of `--bail` before
  the first item is asked for again once one product is out, with no time limit,
  rather than leaving that page's variations without their prices, SKU and
  stock. Variations a listing failed to return, after that retry or any other
  failure, make the store partial with a `stop_note` counting them, where it
  ended `ok`; a Store API page that repeats earlier products now ends the store
  partial too
  ([#176](https://github.com/ndgigliotti/shopify-spy/issues/176)).
- A BigCommerce catalog page that answers 2xx with a body that isn't JSON, such
  as one cut short in transit, is sent once more with the same cursor before the
  store stops (not with `--retries 0`), and the message names the status, byte
  count and content type
  ([#177](https://github.com/ndgigliotti/shopify-spy/issues/177)).

## 0.7.0

### Added

- An `auto` platform (`--platform auto`, `platform="auto"`) that detects each
  store's platform before scraping it, so one run can mix platforms. A
  `/products.json` that answers a products list means Shopify, and that response
  is the bulk pass's first page, so a Shopify store costs no extra request.
  Otherwise one homepage request is read for Shopify, WooCommerce, Magento,
  BigCommerce and Squarespace markers (BigCommerce reuses it for its token), and
  the WooCommerce Store API and Magento's GraphQL `storeConfig` are probed only
  when the markers are missing or conflict. Every detection request obeys
  robots.txt, retries and the throttle. A homepage request that is blocked,
  refused, rate limited or unanswered gives the store its usual status (a
  `/products.json` refusal alone moves on to the homepage). Detection has its own
  `--bail`-length limit (not counting the waits robots.txt `Crawl-delay` or
  `Request-rate` puts between its requests), and the chosen platform's scrape then
  gets the full `--bail`, as with `--platform`, so a slow store can take up to twice
  as long to give up
  ([Auto](docs/platforms.md#auto), [#41](https://github.com/ndgigliotti/shopify-spy/issues/41)).
- `StoreResult.detection`: `"detected"`, `"not_detected"` (read as generic),
  `"failed"` (no verdict; the status says why) or `None` when the platform was
  given. The status file has each store's `platform` and `detection`, and the
  end-of-run summary names each detected platform or says that none was
  detected ([#41](https://github.com/ndgigliotti/shopify-spy/issues/41)).
- `StoreResult.detection_note`: what detection saw when it reached no verdict or
  was cut short by `bail` (say, a homepage without markers and a probe that never
  answered), or when it read a store as generic after a refused or unanswered
  request. The store's hint carries it and suggests naming the platform
  ([#41](https://github.com/ndgigliotti/shopify-spy/issues/41)).
- `StoreResult.detection_seconds`: how long detection took when it ended on its
  own. A store that fails after detection gets a hint naming the platform chosen
  and that time, and after a `bail` suggests raising it or naming the platform
  ([#41](https://github.com/ndgigliotti/shopify-spy/issues/41)).
- An [Agent Skill](docs/install.md#agent-skill) at `skills/shopify-spy/` that
  teaches coding agents the workflow, gotchas and politeness rules for every
  platform. Install it with `spy skill install [--global]`, which copies the skill
  bundled in the package to `.agents/skills/` and `.claude/skills/`, with
  `gh skill install` or `npx skills add` pinned to the release tag, or as a
  Claude Code plugin from the repository's marketplace. `spy skill show` prints
  its `SKILL.md` ([#77](https://github.com/ndgigliotti/shopify-spy/issues/77)).
- A `detection_seconds` key in each store's status-file row, after `detection`:
  how long detection took, rounded to 0.1 s, or `null` when the platform was given
  or detection didn't end on its own (`--bail`, a shutdown or an error cut it
  short), so a script needn't read it from the hint
  ([#153](https://github.com/ndgigliotti/shopify-spy/issues/153)).
- Proxy lists: `--proxy-file FILE` (`network.proxy_file` or `network.proxies` in
  the config file, `proxies=[...]` in the library) spreads a run's stores over
  several proxies, one per store for its run, assigned round-robin. Lines may be
  URLs, `user:pass@host:port`, `host:port` or `host:port:user:pass`, with `#`
  comments and Proxy-Seller's trailing `;`; a `{session}` in a line's credentials
  gives each store its own session id on a rotating gateway. A 429 moves the
  store to the next proxy or a fresh session, since rate limits are counted per
  address; a 403 or challenge page, which can also be about the browser profile,
  moves it to another profile in the same step. Once a switched-to proxy is
  refused too, later refusals switch only the profile. `--no-rotate` turns both
  off. A proxy that refuses its credentials (407), can't be reached or times
  out for two stores is benched for the run. Pacing, robots.txt and concurrency
  stay per store host, so a list never raises the request rate to a store.
  `StoreResult` and the status file gain `proxy` (`scheme://host:port`, no
  credentials), `proxy_line` and `proxy_changes`; credentials and session ids
  never appear in logs, errors or output
  ([Proxy lists](docs/cli.md#proxy-lists), [#156](https://github.com/ndgigliotti/shopify-spy/issues/156)).
- Generic stores follow same-site links. A listed page without a Product, such
  as a category page, has its links read, and a store without a usable sitemap, or
  whose listed pages give no item, is read from its homepage's links (with
  `auto`, detection's homepage request is reused). Links go at most 3 deep (a
  category's next pages don't count), 250 new ones a page and 1,000 linked pages
  without a Product; `rel="nofollow"`, `sponsored` and `ugc` links, and the links on a page
  whose robots meta tag or `X-Robots-Tag` says `nofollow`, aren't followed, and
  robots.txt is obeyed. A page reached only by a link is emitted only when its
  product wasn't already. A store whose products all came from the homepage's
  links ends `partial`, since links can't show the whole catalog was reached
  ([Generic](docs/platforms.md#generic), [#143](https://github.com/ndgigliotti/shopify-spy/issues/143)).
- `StoreResult.stop_note`: why a generic store stopped short or what it left out,
  such as `stopped after 100 pages without a new product; 40 listed pages unread`.
  The store's hint carries it when no other hint applies, and so does the hint in
  the status file and the end-of-run summary ([#152](https://github.com/ndgigliotti/shopify-spy/issues/152)).
- A store that failed on a Cloudflare challenge gets a hint naming its kind, read
  from the page (a non-interactive, managed or interactive challenge, or a page
  embedding Turnstile), and that it needs a browser to pass, such as `the store
  answered with a Cloudflare managed challenge, which needs a browser to pass`. It
  suggests a different network or proxy, or naming the platform when only detection's
  homepage request was challenged. `StoreResult.challenge` and
  `StoreResult.challenged_homepage_only` hold the same facts. Requests are
  unchanged ([Challenge pages](docs/troubleshooting.md#challenge-pages),
  [#155](https://github.com/ndgigliotti/shopify-spy/issues/155)).

### Changed

- `auto` is the default platform, in the CLI, the config file and `scrape()`. Pass
  `--platform shopify` (`platform="shopify"`) to read a store as Shopify without
  detecting it, as the default did before ([#41](https://github.com/ndgigliotti/shopify-spy/issues/41)).
- A default run's data, log and status files are named `auto_spider_<timestamp>…`
  instead of `shopify_spider_<timestamp>…` ([#41](https://github.com/ndgigliotti/shopify-spy/issues/41)).
- A `shopify-spy.yaml` written by `spy init` before 0.7.0 says
  `platform: shopify`, so runs that read it keep reading every store as Shopify
  until that line is changed to `auto` or removed ([#41](https://github.com/ndgigliotti/shopify-spy/issues/41)).
- A store with no platform detected is read as `generic`, at one request per
  product page, where a default run used to end `not_found` after its
  `/products.json` 404. Pass `--platform` or `--limit` (`max_items_per_store`) to
  bound it ([#41](https://github.com/ndgigliotti/shopify-spy/issues/41)).
- `StoreResult.platform` is the adapter that ran: the detected platform under
  `auto`, `"generic"` when none was detected, or `"auto"` when detection failed
  ([#41](https://github.com/ndgigliotti/shopify-spy/issues/41)).
- Command-line options are merged with the config file before anything is
  checked, so `--limit 1` (or `--peek`) overrides a file's invalid `limit: 0`.
  An invalid option value, such as `--limit 0`, `--concurrent 0` or `--bail -1`,
  now prints one line naming the option and exits with status 2 instead of a
  traceback; an invalid file value that no option overrides still exits 1
  ([#127](https://github.com/ndgigliotti/shopify-spy/issues/127)).
- A malformed URL argument, such as `https://[bad`, is an error (exit status 2)
  instead of being skipped. Malformed `--url-file` lines are still skipped and
  recorded. URL arguments given with `--url-file` are now scraped too, before the
  file's, where they used to replace it ([#127](https://github.com/ndgigliotti/shopify-spy/issues/127)).
- A `--url-file` that isn't UTF-8 text or can't be read prints one line and exits
  with status 2, instead of a traceback ([#127](https://github.com/ndgigliotti/shopify-spy/issues/127)).
- The end-of-run summary prints the exact paths of the data, status and log files.
  The status file gains a top-level `data_file`, and each store entry gains
  `complete`, `finish_reason`, `suggested_platform` and `robots_unreachable`; the
  run-level `finish_reason` and the exit codes are unchanged ([#127](https://github.com/ndgigliotti/shopify-spy/issues/127)).
- A run started in the same second as another one with the same log directory
  gets file names ending `-2` (then `-3`, ...) instead of sharing files
  ([#127](https://github.com/ndgigliotti/shopify-spy/issues/127)).
- A robots.txt that couldn't be fetched (no answer, or a final 5xx or 429 with no
  rules in its body) is still treated as allowing everything, but is now reported
  apart from a missing one: a WARNING in the log, `StoreResult.robots_unreachable`,
  the status file and a note in the summary ([#127](https://github.com/ndgigliotti/shopify-spy/issues/127)).
- Generic stores read their listed pages from one queue ranked by URL shape (first
  path segment, number of segments and what the last one looks like), learned
  from which shapes give products in the run, instead of in listing order, so a
  sitemap that lists hundreds of category pages before its products reaches the
  products early. A shape that gives 12 pages without a Product is dropped and
  logged (one at the site's root, such as `/{slug}`, never is), without making
  the store partial; a store that ends with no item names
  the dropped shapes in its error and hint ([#152](https://github.com/ndgigliotti/shopify-spy/issues/152)).
- A generic store that has an item stops after 100 pages without a new product,
  and ends `partial` when listed pages were still unread, with a hint saying how
  many. It used to read the whole listing: one store spent 16 minutes on
  redirected and missing category pages after its first product ([#152](https://github.com/ndgigliotti/shopify-spy/issues/152)).
- Pages robots.txt disallows no longer count toward a generic or Squarespace
  store's 50-page limit for pages without a Product; they are still never
  requested and are still counted in the error message ([#152](https://github.com/ndgigliotti/shopify-spy/issues/152)).
- `--ignore-robots` (`respect_robots_txt=False`) applies no robots.txt
  `Crawl-delay` or `Request-rate`. Before, the generic platform's read of
  robots.txt for its `Sitemap:` lines, under `squarespace` and `auto` too, set
  that host's delay even though the rules were ignored. The default throttle and
  `Retry-After` still apply (see [Ignoring robots.txt](docs/troubleshooting.md#ignoring-robotstxt)).

### Fixed

- `--quiet` prints nothing on a successful run: no banner, settings, summary or
  log path. Warnings and errors still print ([#127](https://github.com/ndgigliotti/shopify-spy/issues/127)).
- `--peek --verbose` works, logging debug output to stderr, instead of failing
  with `Cannot use both --verbose and --quiet` ([#127](https://github.com/ndgigliotti/shopify-spy/issues/127)).
- `<output>/images` is only created with `--images`, so a file of that name no
  longer stops a run without images. A directory that can't be created prints one
  line and exits 1 ([#127](https://github.com/ndgigliotti/shopify-spy/issues/127)).
- A proxy that answers 407 to `CONNECT` gets the credentials hint (`the proxy
  refused its credentials (407); check the proxy URL`) in the summary, the status
  file and `StoreResult.hint`, and isn't retried ([#127](https://github.com/ndgigliotti/shopify-spy/issues/127)).
- A redirect chain that comes back to a URL a second time, such as a robots.txt
  that redirects to itself or bounces between `/robots.txt` and `/robots.txt/`,
  fails as a redirect loop after two requests to that URL instead of following 20
  hops. A robots.txt that loops is reported as [couldn't be fetched](docs/troubleshooting.md#robotstxt-that-couldnt-be-fetched)
  ([#151](https://github.com/ndgigliotti/shopify-spy/issues/151)).

## 0.6.1

### Added

- A robots.txt `Request-rate` (`1/5`, `1/5s`, `1/1m`) is honored like `Crawl-delay`,
  as a minimum gap between requests to the host; the longer of the two is used
  ([#138](https://github.com/ndgigliotti/shopify-spy/issues/138)).

### Fixed

- Generic and Squarespace product-page rows keep each offer's own currency, so
  offers of `10 USD` and `1200 JPY` are no longer both labelled `USD`. When a
  product's prices are in more than one currency, `summarize()` gives no
  `min_price`, `max_price` or `currency`, and its unified rows leave `min_price`
  and `max_price` blank. A WooCommerce item read from product pages whose offers
  mix currencies has no prices or currency
  ([#125](https://github.com/ndgigliotti/shopify-spy/issues/125)).
- A WooCommerce variation row takes the variation's own `on_sale` and
  `is_purchasable` (including `false`) instead of the parent product's
  ([#125](https://github.com/ndgigliotti/shopify-spy/issues/125)).
- A Shopify bulk page that repeats products from an earlier page no longer emits
  them again, so they don't count toward `--limit` (`max_items_per_store`)
  ([#125](https://github.com/ndgigliotti/shopify-spy/issues/125)).
- A Shopify store read from its sitemap (past the 25,000-product bulk limit, after
  bulk paging fails, or a headless store) fetches and emits each product once.
  A sitemap that lists the catalog again for each locale (`/en-ca/products/...`,
  as Shopify Markets does) used to fetch and emit every copy: a 24-locale store
  gave each product about 21 times, in 3,781 requests instead of 205. A copy under
  a translated handle is still fetched once but isn't emitted again
  ([#125](https://github.com/ndgigliotti/shopify-spy/issues/125)).
- An image URL an item lists twice (a Shopify product's `image` is also the first
  of its `images`) gets one `scraped_images` record, and a Shopify item lists it
  once in `image_urls`
  ([#125](https://github.com/ndgigliotti/shopify-spy/issues/125)).

## 0.6.0

### Added

- A [Platforms](docs/platforms.md) page: how each platform is read, what it
  returns, its limits and when a store is partial, with a comparison table.
- `--rotate/--no-rotate` (`network.rotate`, `rotate=`) turns the identity switch
  after a refusal on or off (default on), and the status file's
  `identity_changes` and `StoreResult.identity_changes` count the switches per
  store.
- The status file has each store's `hint`, the same text as `StoreResult.hint`
  (`null` when there is none)
  ([#120](https://github.com/ndgigliotti/shopify-spy/issues/120)).
- A `magento` platform (`--platform magento`, `platform="magento"`) for Magento
  Open Source and Adobe Commerce 2.4 stores, read through the storefront GraphQL
  API at `/graphql` without a token. Items are the GraphQL products plus `store`,
  `platform`, `html_url` and `image_urls` (`MagentoProductItem`), and the unified
  schema has a row per configurable variant. A store whose `/graphql` answers
  without products reports `failed` with Magento's message, and one whose robots.txt
  disallows URLs with query strings (`Disallow: /*?`) gets a hint saying so
  ([#89](https://github.com/ndgigliotti/shopify-spy/issues/89)).
- A `bigcommerce` platform (`--platform bigcommerce`, `platform="bigcommerce"`) for
  BigCommerce Stencil storefronts, read through the Storefront GraphQL API at
  `/graphql` with the public API token the storefront's homepage carries. Items are
  the GraphQL product nodes plus `store`, `platform`, `html_url` and `image_urls`
  (`BigCommerceProductItem`), and the unified schema has a row per variant. A store
  whose homepage has no unexpired token (such as the default Cornerstone theme)
  reports `failed` with that reason. The theme's own Stencil token is preferred
  over app tokens, a headless storefront's page that names its
  `store-<hash>.mybigcommerce.com/graphql` endpoint is read through it, and
  products with more than 250 variants are paged in full
  ([#90](https://github.com/ndgigliotti/shopify-spy/issues/90)).
- A `generic` platform (`--platform generic`, `platform="generic"`) for stores on
  platforms without their own adapter. It reads the product pages listed in the
  store's sitemaps (robots.txt `Sitemap:` lines, `/sitemap.xml`,
  `/sitemap_index.xml` or `/xmlsitemap.php`, product sitemaps first) and keeps each
  page's schema.org `Product` or `ProductGroup` JSON-LD, or its microdata on a page
  without a JSON-LD Product. Items are the schema.org node
  plus `store`, `platform`, `html_url` and `image_urls` (`GenericProductItem`), and
  the unified schema has a row per `hasVariant` Product or per offer. It is a
  best-effort fallback at one request per product. A store whose pages have no
  Product data reports `failed` with the number of pages checked and what stopped
  it: the end of the listing, 50 pages, or `--bail` (about 20 to 25 pages at the
  default on a throttled store). Its hint names Shopify, WooCommerce or Magento when
  the store answers like one
  ([#93](https://github.com/ndgigliotti/shopify-spy/issues/93)).
- A [For site owners](docs/site-owners.md) page: how a store can block Shopify Spy
  or slow it down with robots.txt, what it does by default and the limits of that
  ([#112](https://github.com/ndgigliotti/shopify-spy/issues/112)).
- A `squarespace` platform (`--platform squarespace`, `platform="squarespace"`)
  for Squarespace Commerce stores. Squarespace's robots.txt disallows its
  `?format=json` URLs, so by default it reads the product pages the store's sitemap
  lists, as `generic` does, and never requests a `format=json` URL; those items are
  `generic`-shaped with `platform: "squarespace"` and `source: "product_page"`. With
  `--ignore-robots` (`respect_robots_txt=False`), it reads each collection's
  `?format=json` pages instead, giving the Squarespace product records with every
  variant, price and stock (`SquarespaceProductItem`, `source: "format_json"`), and
  then reads the listed product pages its collections didn't give, as by default. The log says
  which source each store used, and the unified schema has a row per variant (a
  digital product, which has none, gets one row priced from its `structuredContent`). A
  store read with `--ignore-robots` ends `partial` when a collection page or one of
  those product pages can't be read
  ([#91](https://github.com/ndgigliotti/shopify-spy/issues/91)).

### Changed

- robots.txt is matched against the `shopify-spy` token's group (else `*`)
  whatever user agent is sent, so a site's `User-agent: shopify-spy` rules now
  apply with a custom `--user-agent` too. With one, that user agent's group also
  applies, and the more restrictive wins: a URL disallowed by either is skipped,
  and the longer `Crawl-delay` is used
  ([#80](https://github.com/ndgigliotti/shopify-spy/issues/80)).
- Requests go through curl_cffi with a current browser's TLS and HTTP/2 settings
  and headers by default, starting as `chrome`
  ([#95](https://github.com/ndgigliotti/shopify-spy/issues/95)). curl_cffi
  (`>=0.16.3,<0.18`) is a new required dependency. `--impersonate BROWSER` (`-I`,
  `network.impersonate`, `impersonate=`) picks the first profile: `chrome`,
  `safari`, `firefox` or any other curl_cffi target. curl_cffi replaces httpx as
  the transport ([#114](https://github.com/ndgigliotti/shopify-spy/issues/114)):
  setting your own `--user-agent` (`network.user_agent`, `user_agent=`) is the
  only way to send plain requests, through curl_cffi with impersonation off, with
  exactly that string and never switched. They stay on HTTP/1.1 and now send
  `Accept-Encoding: gzip, deflate, br`. It can't be combined with
  `--impersonate`, and a blank one counts as unset.
- CAs for the store and for an `https://` proxy are read from the environment
  during the run: the file in `SSL_CERT_FILE`, else `REQUESTS_CA_BUNDLE`, else
  `CURL_CA_BUNDLE`, and the directory in `SSL_CERT_DIR`, either one replacing
  certifi's bundle as `SSL_CERT_FILE` already did. `REQUESTS_CA_BUNDLE` and
  `CURL_CA_BUNDLE` are new, and `SSL_CERT_DIR` is trusted alongside
  `SSL_CERT_FILE` rather than ignored when both are set. A CA file that can't be
  read, or a directory with no hashed certificate, stops the run before it
  starts, naming the variable.
- After a 403 or 429, a store switches to another browser profile to test
  whether the refusal is about identity: only after the retry's usual backoff,
  within the existing retries, and never again for that store if the new profile
  is refused too. A host's refusals are remembered for the run, so no store
  switches to a profile it refused ([#67](https://github.com/ndgigliotti/shopify-spy/issues/67)). Challenge pages
  (Cloudflare's `cf-mitigated: challenge`), 401s, image downloads and
  `*.myshopify.com` refusals never switch, and a challenge page isn't retried. Each switch is logged at INFO.
- The unified schema (CSV, XLSX and `--schema unified`) has two new columns,
  `gtin` and `mpn`, after `sku`: a generic item's `gtin` (or `gtin13`, `gtin12`,
  `gtin14`, `gtin8`) and `mpn`, and a BigCommerce item's `gtin` (else `upc`) and
  `mpn`, the variant's own when it has them. They're blank for Shopify, Magento and
  WooCommerce Store API items, whose APIs have no such fields (Magento's only as
  store-defined custom attributes). Appending to a CSV written by an earlier version keeps that file's columns,
  without these. Generic items (and WooCommerce items read from product pages) also
  fill `average_rating` and `review_count` from `aggregateRating`, with a rating on
  another `bestRating` scale converted to one out of 5.
- The WooCommerce product-page fallback reads more pages: a Yoast `ProductGroup`
  (a variable product, priced from its variants' offers), schema.org microdata on a
  page without a JSON-LD Product, JSON-LD in an HTML comment or with empty values
  (`"description": ,`), `@type` written as an IRI or `schema:Product`, and a Product
  under a page's `mainEntity`. Images given as `{"@id": ...}` references or relative
  URLs are resolved, and names and descriptions escaped twice (`&amp;amp;`) are
  unescaped. Prices with a currency symbol or separators (`$19.99`, `1.234,56`) are
  read. A page's product is chosen as `generic` chooses it, so a page of several
  products, none of which names the page, is now skipped rather than read as the
  first.
- Throttling is more conservative by default. A robots.txt `Crawl-delay` (for the
  `shopify-spy` group, else `*`) spaces that host's requests, capped at the
  throttle's `max_delay` and applied even with `--no-throttle`. Throttled page and
  API requests to one host are at least 1 second apart (typically 1 to 1.5 seconds), set by the new
  `--min-delay` option, config `throttle.min_delay` and library option
  `throttle_min_delay`. Throttled image downloads from one host, the store's own
  included, are at least 0.25 seconds apart, set by the new `--image-delay`
  option, config `throttle.image_delay` and library option `throttle_image_delay`. The gaps vary randomly by up to half again (config `throttle.jitter`, library option `throttle_jitter`, 0 for exact spacing). A `Retry-After` longer than 60 seconds is no longer
  retried after 60 seconds: the host is paused for the whole `Retry-After` and the
  request ends as if its retries had run out, so a store with no successful
  response ends `rate_limited` for a 429 (`unavailable` for a 503).

### Removed

- The unreleased `impersonate` extra: curl_cffi is always installed.
- httpx and socksio (its `socks` extra) are no longer dependencies: curl_cffi
  sends every request, and SOCKS proxies go through its libcurl
  ([#114](https://github.com/ndgigliotti/shopify-spy/issues/114)).
- The built-in list of browser user agents (`user_agents.json`) and
  `scripts/update_user_agents.py`, which refreshed it. Without `--user-agent`,
  requests carry the browser profile's own user agent; with it, exactly the one
  you set, so Shopify Spy never picks one itself.

### Fixed

- A consumer that stopped pulling items from a Shopify store read from its sitemap
  no longer let every listed product be requested in the background: the product
  fetches now wait for the item queue, as the WooCommerce and generic page readers
  already did ([#126](https://github.com/ndgigliotti/shopify-spy/issues/126)).
- `aclose()` on an async run whose stores had all finished left the items already
  queued to be read; an iterator still open now ends after a close, as it did when
  stores were still running ([#126](https://github.com/ndgigliotti/shopify-spy/issues/126)).
- `await run.first()` on an async run another loop was already iterating raised
  the single-iteration `RuntimeError` but also closed the run, so the first loop got
  no more items; the run now keeps going
  ([#126](https://github.com/ndgigliotti/shopify-spy/issues/126)).
- A Shopify store read from its sitemap, where every listed product failed, was
  reported `empty` (a store with no products); it now ends `failed`, with how many
  listed products couldn't be read in `StoreResult.errors`.
- A POST (BigCommerce's `/graphql`) whose response libcurl can't decode is no longer
  sent a second time inside the transport to read the body raw. It fails once,
  without retries, since the same encoding would refuse every resend; GET requests
  still reread the body raw.
- A request already waiting out the gap since the host's previous request no longer
  leaves before a `Retry-After` pause the host got meanwhile: it waits out the pause
  too, then the slowed spacing, as the docs say.
- An unknown key in the config file, such as `scrape: {limt: 1}`, was ignored,
  silently dropping the setting; it is now an error naming the key, its section and
  the closest known key (`unknown key 'limt' in the scrape section; did you mean
  'limit'?`), and the CLI exits with status 1. An invalid config file is reported
  as an error instead of a traceback.
- The config example in the command-line docs said `impersonate: false` turns
  impersonation off, which fails validation; it now matches `spy init`'s file, where
  a `user_agent` turns browser profiles off and `rotate: false` keeps one.
- The CLI's prompt for a store URL, shown when none is given in a terminal, went
  to stdout, ahead of `--peek`'s JSONL; it goes to stderr.
- An output directory, config file or log path holding Rich markup, such as
  `--output 'run[/batch]'`, crashed the CLI with a `MarkupError` when it was printed;
  paths are printed as typed.
- The CLI's end-of-run summary prints each store's `StoreResult.hint`, so a store
  that never answered through a proxy (`--proxy`, `network.proxy` or a proxy
  environment variable) gets the hint to check the proxy, or its credentials after
  a 407, instead of the network or `--insecure` advice
  ([#81](https://github.com/ndgigliotti/shopify-spy/issues/81)). The summary of a
  run that scraped items also prints the hints of stores that failed or produced
  nothing, and a store's hint replaces the status hint it would otherwise share
  with other stores. The wrong-platform hint now reads the same in the CLI and the
  library (`looks like WooCommerce; use the woocommerce platform`).
- A Shopify store whose `/products.json` repeats a page (a server that ignores
  `page`) now reads the sitemap for the products past it, instead of ending
  `ok` with the rest missing.
- A Shopify store read with `--collections` whose `/collections.json` fails or
  repeats a page before the end of the list is now `partial`, keeping the
  collections read, instead of `ok`.
- A Shopify store read through its sitemap is now `partial` when a listed product
  failed (no response, or an error status other than 404 or 410), instead of `ok`.
  A listed product's `.json` that answers 2xx without a product (no `product`
  object with an `id`, such as `{"errors": ...}`) is no longer emitted as an item,
  and counts as failed, unless it was redirected to another page (a stale sitemap
  entry), which counts as gone like a 404. A child sitemap of the store's sitemap
  index that failed, answered an error status or didn't parse also makes the
  store `partial`, since its products went unread.
- `StoreResult.complete` is False for a store whose status is a failure, and for
  one that produced no item while its platform reported part of the catalog
  missed, such as a generic store whose sitemaps all answered 5xx. It was True
  for these when the store's run otherwise finished.
- A WooCommerce store read from its product pages picks the page's Product when
  its `@id` or `url` is written with `http://` on an `https://` page, beside a
  related product, and a listed product page with no Product data for it makes the
  store `partial` instead of being skipped (not the shop page Yoast lists in its
  product sitemap, nor a listed page that redirects to another path, as a
  deleted product sent to its category does).
- A Squarespace store whose listed `/<collection>/p/<slug>` page answers without
  Product data is `partial`, when product pages are read by default and when an
  `--ignore-robots` run falls back to them; before, only the pages read after the
  collections counted; a listed page that redirects to another path doesn't
  count. A generic store's sitemaps can list pages that aren't
  products, so they still don't count there.
- A `ProductGroup` that lists some variants in `hasVariant` while others name it
  in `isVariantOf` keeps all of them, skipping an `isVariantOf` one whose `@id`
  or `sku` a listed one has, for generic, Squarespace and WooCommerce product-page items; before, the
  `isVariantOf` ones were dropped when `hasVariant` was set.
- A BigCommerce product whose later variants page fails (or that stops at the
  2,500-variant bound) keeps the variants read so far and makes the store
  `partial`, instead of `ok`.
- A Magento store that caps the page size without an error (its first answer's
  `page_info.page_size` smaller than the 100 asked for) is paged with that size,
  and paging follows `page_info.total_pages`; before, such a store stopped after
  its first page and reported `ok`.
- A Magento page with a null product and a GraphQL error whose `path` names it
  keeps its other products and makes the store `partial`; a null without such an
  error (a hidden product) still leaves it `ok`.
- Appending to a CSV with `fields` in another order than the file's header wrote
  values under the wrong columns; rows now follow the header's order, and `fields`
  naming other columns raises `ValueError` before anything is written.
- Appending to a JSONL or CSV file whose last line had no newline ran the first new
  record on from it; a newline is written first.
- XML files declare `encoding="UTF-8"` instead of Scrapy's `utf8`, which
  ElementTree and other parsers reject once the file holds non-ASCII text. This is
  the one byte-level change from the Scrapy-era XML.
- Characters XML 1.0 forbids (control characters other than tab and newlines,
  U+FFFE, U+FFFF and lone surrogates) made XML files invalid; they become U+FFFD.

## 0.5.1

### Security

- Requests to loopback, private-network, link-local (including cloud metadata),
  shared, multicast and reserved addresses are refused, along with their
  robots.txt, unless the store's own URL is on such an address. This covers
  redirects, image URLs and every other URL a store supplies, given as a literal IP,
  a `localhost` name or a hostname that resolves to one. Through a proxy, only
  literal IPs and `localhost` names are checked. A warning names each refused URL
  ([#96](https://github.com/ndgigliotti/shopify-spy/issues/96)).
- The "unsupported format" image warning no longer includes the response's first
  bytes; they are logged at debug level.

### Added

- A Shopify store whose own `/products.json` is a 404, as on headless (Hydrogen)
  storefronts, is tried on the `myshopify.com` domain its homepage names before the
  sitemap. Items keep the store's own domain. `StoreResult.products_from`, the
  status file's new `products_from` key and the CLI's end-of-run summary name that
  domain. Requests to `*.myshopify.com` go one at a time across the run and never
  swap the user agent ([#92](https://github.com/ndgigliotti/shopify-spy/issues/92)).
  `scripts/contract_test.py` reports a DIFF in the status file against 0.5.0 because
  of the new key.

### Changed

- `--help` is plain text when stdout isn't a terminal, as when an agent or script
  reads it, even with `FORCE_COLOR`, `PY_COLORS` or `GITHUB_ACTIONS` set: no boxes,
  no truncation and no wrapping. A terminal still gets Rich panels. Usage errors
  follow the same rule. `-h` is an alias for `--help`
  ([#75](https://github.com/ndgigliotti/shopify-spy/issues/75)).
- `spy scrape --help` groups its options by task (what to scrape, output, network,
  run control), gives each option's default, marks `--products` and `--collections`
  as Shopify only, and ends with examples, where results go, the exit status and the
  config files read without `--config`. `scripts/contract_test.py` reports a DIFF for
  both `--help` outputs against 0.5.0 because of this.
- The reference documentation moved from the README into `docs/`: installation, the
  command line, output, the library and troubleshooting each have a page. The README
  keeps the quick start and links to them.
- The README leads with use from scripts and AI agents, installs with uv first
  (`uv tool install` for the CLI, `uv add` for the library), and has a Responsible
  use section. User-agent rotation is described as a retry detail.

### Fixed

- A product page whose JSON-LD has a trailing comma or a `//` or `/* */` comment
  no longer loses its product in the WooCommerce sitemap fallback
  ([#88](https://github.com/ndgigliotti/shopify-spy/issues/88)).
- The robots.txt hint now says `--ignore-robots` ignores robots.txt, not that it
  "bypasses" it.
- `help(spy.scrape)` and `help(spy.scrape_async)` no longer indent everything from
  "Args" on a level deeper than the summary on Python 3.13+. They now give each
  option's default and document `images_dir`.

## 0.5.0

### Added

- `--proxy URL`, `network.proxy` in the config file and `proxy=` on
  `scrape`/`scrape_async` send every request through one fixed proxy, overriding the
  environment. Credentials in the URL are masked in logs and errors.
- `--proxy` and `proxy=` take credentials as typed: a `/`, `?` or `#` in them no
  longer sends requests to the wrong host. In `HTTPS_PROXY` and the other variables
  they're an error that says to percent-encode them.
- With a proxy in use, a store with no response gets a hint to check the proxy, and a
  proxy's 407 (refused credentials) counts as `no_response` rather than an empty store.
- `socks5://` proxies work out of the box: socksio (httpx's `socks` extra) is now a
  default dependency.
- The README documents the `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY` and `NO_PROXY`
  environment variables, which were already honored.

### Changed

- A 429 (Too Many Requests) now swaps the store's user agent, as a 403 already did
  ([#62](https://github.com/ndgigliotti/shopify-spy/issues/62)), but only when the
  refused request carried the store's current one. A fixed `--user-agent` stays fixed.
- Time spent waiting out a server's `Retry-After` on a 429 or 503 no longer counts
  against `--bail`, so a rate-limited store isn't cut off mid-wait. A rate-limited
  store can take minutes or longer to fail (see the README's rate limiting notes). A
  429 without `Retry-After` is still capped by bail.
- Nix flake: the library package (`python3Packages.shopify-spy` from the overlay) no
  longer includes xlsxwriter, matching nixpkgs; add
  `ps.shopify-spy.optional-dependencies.excel` for Excel output. The CLI, the `python`
  output and the dev shell still include it.

### Fixed

- `--collections` gets collection items from Shopify stores again
  ([#64](https://github.com/ndgigliotti/shopify-spy/issues/64)). Shopify answers
  `/collections/<handle>.json` with 429 for every request, so the items now come from
  the paged `/collections.json` list, and the sitemap is no longer read for them.
  Their fields, values and `url` are unchanged. Only the order changes: collections
  now come as a block after the products, instead of mixed in with the sitemap's
  product fetches.
- A SOCKS proxy in the environment (`HTTPS_PROXY=socks5://...`) no longer crashes the
  run with an `ImportError` for the missing socksio package.

## 0.4.1

### Changed

- Browser user agents are updated to current versions (Chrome 156/157, Firefox
  153/160, Safari 27.2, Edge 157).

### Fixed

- Shopify stores no longer fail as `rate_limited` when a run picks a Linux user agent.
  Shopify answers every request from a plain `X11; Linux x86_64` browser user agent
  with 429, so the pool drops Chrome on Linux and keeps Ubuntu's Firefox for Linux.

### Known issues

- `--collections` gets no collection items on Shopify stores, which end as
  `rate_limited`: Shopify now refuses `/collections/<handle>.json` for every request.
  0.4.0 is affected too. Products are unaffected. See
  [#64](https://github.com/ndgigliotti/shopify-spy/issues/64).

## 0.4.0

### Added

- `spy` command, a short alias for `shopify-spy`.
- A Nix flake: `nix run github:ndgigliotti/shopify-spy`, `nix profile add`, an overlay
  adding `python3Packages.shopify-spy`, and a dev shell. Its build runs the test suite,
  and the package includes Excel support.
- `--schema native|unified` (config `output.schema`, `write_items(schema=...)`) separates the item
  shape from the file format. `native` writes items as scraped and stays the default for
  JSONL, JSON and XML. `unified` writes one record per variant with the same columns on
  both platforms, the ones CSV uses; in XML each row is an `<item>`. CSV and XLSX are always
  unified, so `--schema native` with either is an error. `--peek --schema unified` prints the rows.
- **Excel output:** `--format xlsx` and `write_items(..., "products.xlsx")` write the
  unified schema's rows (always unified, like CSV) as typed cells (numbers, booleans, UTC dates; text is never a
  formula), with a frozen, filterable header and a new sheet past Excel's row limit.
  Needs the `excel` extra (`pip install 'shopify-spy[excel]'`). See "Excel output" in
  the README.
- The status JSON has an `output_error` field (`null`, or why the data file couldn't
  be written) and an `items_written` field (how many items the data file holds).
- Text with a lone surrogate (a broken `\uXXXX` escape in a store's JSON) is written
  with U+FFFD in its place; JSONL, JSON and CSV output used to fail on it. A failed write now stops the run, keeps the items already written and
  still writes the status file; it used to end the command with a traceback and no
  status file.
- WooCommerce stores whose Store API is unavailable (an error status other than a
  429 rate limit, no product list, a failed request or robots.txt) are scraped
  from their product pages instead. Pages are found through the WordPress REST API's
  product list or the product sitemaps, and each page's schema.org Product data
  becomes a partial item in the Store API's shape, marked `"source": "product_page"`;
  a variable product's variations, with their own prices, SKUs and stock, come from
  the page's variation form (WooCommerce embeds it for up to 30 variations).
  Unified rows (CSV, XLSX) gain a `source` column: `store_api` or `product_page` for
  WooCommerce, blank for Shopify. XML output replaces characters that aren't valid in
  element names (`@type` becomes `_type`); valid keys are unchanged.

### Changed

- **CSV output has one row per variant, with one fixed set of columns for both
  platforms and a plain value in every cell.** It used to put the whole product in one
  JSON-encoded cell, which nothing could sort or filter on. Product columns repeat
  on each variant row, and descriptions are plain text. A `platform` column tells
  Shopify rows from WooCommerce ones, so one CSV can hold both. Booleans are `true`/`false`
  in every CSV. See "Unified schema" in the README for the columns. JSONL,
  JSON and XML keep each item's native shape unless `--schema unified` is given. `write_items()` does the same for scraped items, and its
  `fields` now names these columns; other dicts still get a column per key.
  `append=True` refuses a CSV written by 0.3.0, whose columns were item fields.
- Native items have a top-level `platform` field (`"shopify"` or `"woocommerce"`), so a
  file that mixes runs says where each item came from. JSONL, JSON and XML output gains
  this field.
- `summarize()` WooCommerce prices keep the currency's decimals (`19.90`, not `19.9`).
- **Shopify stores with more than 25,000 products** need far fewer requests. Once
  `/products.json` stops at Shopify's 25,000-product limit, the scraper reads the
  sitemap's product list, then pages `/collections/all` and the store's collections
  (each has its own limit), largest first, while that saves requests: not when fewer
  products are missing than a collection has pages, and not once every listed
  product is found or they find less than one new product per request. Only the
  products still missing are fetched one at a time from the sitemap. A
  65,718-product store now takes about 1,700 requests instead of 41,000
  ([#30](https://github.com/ndgigliotti/shopify-spy/issues/30)).
- WooCommerce variations have their own prices, SKU and stock. After each page of products,
  one request (per 100 variations) lists that page's variations, and each entry in a
  product's `variations` becomes the variation's full Store API record, keeping the
  listing's `attributes`. Unified rows take `sku`, `price`, `compare_at_price` and
  `available` from it instead of repeating the product's. If the store refuses the
  listing, the variations keep their old shape and values, and the store still succeeds.
- Unified rows (CSV, XLSX, `--schema unified`) fill `min_price` and `max_price` for
  Shopify products too: the lowest and highest variant price, on each of the product's
  rows, as `summarize()` gives them. They used to be WooCommerce-only. Collections leave
  them blank ([#52](https://github.com/ndgigliotti/shopify-spy/issues/52)).
  `summarize()` skips Shopify variant prices that aren't finite numbers (`NaN`,
  `Infinity`); a `NaN` price used to make it raise.
- **A store that only answered 429 (Too Many Requests) is `rate_limited`, and one that
  only answered 5xx errors is `unavailable`,** instead of `empty`. A store that hit
  `--bail` with no items after a 429 its retries didn't get past (robots.txt's
  included) is `rate_limited` instead of `timed_out`, even if other requests
  succeeded; `StoreResult.rate_limited_requests` counts those requests. Both are failures:
  the status file's `status` is `rate limited (429)` or `unavailable (5xx)`, the CLI
  prints a hint to retry later, and `scrape()` raises `ScrapeFailed` when every store
  fails. A 403 or robots.txt block still takes precedence
  ([#50](https://github.com/ndgigliotti/shopify-spy/issues/50)).

## 0.3.0

Shopify Spy no longer uses Scrapy. It now runs on httpx and asyncio, and the same
engine is available as a Python library. The CLI keeps its commands, flags and config
file; you don't need to change how you run it.

### Action needed only if you

- **Use Python 3.10:** Python 3.11 or later is now required.
- **Run `scrapy crawl shopify_spider` / `scrapy check`, or used the README's
  `CrawlerProcess` example:** these are gone. Use the CLI, or the new library:
  `for item in shopify_spy.scrape(url): ...` (see "Use as a library" in the README).

### New

- **Python library:** `scrape()` for scripts, `scrape_async()` for async code and
  notebooks, per-store `StoreResult`s with a `status` and `hint`, `ScrapeFailed` when
  every store fails, `write_items()`, `read_url_file()` and `summarize()`. Import
  them from `shopify_spy`; its submodules are private.
- `--insecure` turns off TLS certificate verification, which is now on by default.
- `--max-stores` limits how many stores are scraped at once (default 16).
- Zero-item diagnostics suggest the right `--platform` when a store looks like the
  other platform, and explain TLS failures.
- URL files may contain `#` comments.

### Fixed

- `--no-throttle` (and `throttle.enabled: false`) now turns throttling off.
- `scrape.platform` in a config file now takes effect when `--platform` isn't given.
- `--peek` prints one item in total (it printed one per store) and creates no files
  or directories.
- If `products.json` fails partway through a catalog, the sitemap fallback now
  fetches the remaining products instead of skipping them all.
- The run's `finish_reason` is `item_limit` only when a store actually reached
  `--limit`.
- Redirected images are downloaded instead of failing.
- URL files and config files are read as UTF-8 on every system, and a byte-order
  mark is accepted. On Windows they were read in the system's default encoding,
  which garbled non-ASCII text such as internationalized domain names.
- WooCommerce products are requested in product ID order, so a store whose default
  order shifts between pages no longer repeats some products and skips others.
  WooCommerce items now come out oldest first by ID (they were newest first).

### Changed

- CSV output JSON-encodes nested objects such as `product` (Scrapy wrote Python reprs
  like `{'id': 1}`); lists of strings such as `image_urls` are still comma-joined.
  Shopify CSVs always include the `collection` column when collections are scraped.
- Images keep their original format and extension instead of being re-encoded as
  JPEG; `checksum` is the MD5 of the original file. The extension comes from the
  file's own leading bytes; a download that isn't a JPEG, PNG, GIF, WebP, AVIF,
  HEIC/HEIF, JPEG XL, JPEG 2000, BMP, TIFF or ICO image (an error page, an SVG, a
  PDF) is counted as a failed image and not saved. A cached `.jpg` is reused only for
  JPEG URLs, so PNG/WebP images cached as re-encoded JPEGs are downloaded once more
  in their original format.
- Status files gain a `code` field per URL (the library's `StoreStatus`); the
  existing `status` strings are unchanged. Stores stopped by Ctrl-C before they
  produced anything now show `stopped` instead of `no response`.
- `--concurrent` limits requests per host across the whole run (it was per store).
- Retries back off exponentially and honor `Retry-After`. A 429 (Too Many Requests)
  or 503 pauses every request to that host for the wait and doubles its throttle
  delay, which then eases back down as requests succeed, instead of letting the
  host's other requests use up their retries; without `Retry-After`, those retries
  wait from 5 seconds up.
- Browser user agents are updated to current versions (Chrome 155–157, Firefox
  153/158, Safari 27, Edge 156).
- Log lines differ (no more Scrapy "Crawled (200)" lines); `--verbose` shows one line
  per request.
- `--limit` help text now says it applies per store (the behavior is unchanged).
- Duplicate store URLs in one run (`a.com`, `https://a.com/`) are scraped once.
