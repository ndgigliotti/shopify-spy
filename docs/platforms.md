# Platforms

Each store is read by the adapter for its platform, chosen with `--platform` (`platform=` in the library). The default, `auto`, detects each store's platform; naming a platform skips detection. This page says how each adapter reads a store, what it returns, and where it stops. [Output](output.md) lists the fields, and [Troubleshooting](troubleshooting.md) covers what to do when a store fails.

| Platform | Reads | Products per request | Variants | Stock | GTIN/MPN | Ratings | Collections |
|---|---|---|---|---|---|---|---|
| `auto` | `/products.json`, then the homepage, then the detected platform's adapter | the detected platform's | the detected platform's | the detected platform's | the detected platform's | the detected platform's | Shopify; category names on Wix |
| `shopify` | `/products.json`, then the sitemap | 250 | yes | yes | no | no | yes |
| `woocommerce` | the Store API, then product pages | 100 | yes | yes | product pages only | yes | no |
| `magento` | storefront GraphQL, else product pages | 100; 1 from product pages | yes | yes | product pages only | product pages only | no |
| `bigcommerce` | Storefront GraphQL, with the homepage's token | 50 | yes | yes | yes | yes | no |
| `squarespace` | product pages; `?format=json` with `--ignore-robots` | 1; about 200 with `--ignore-robots` | with `--ignore-robots` | yes | product pages only | product pages only | no |
| `prestashop` | category listings as JSON, else product pages | the store's listing page size; 1 from product pages | color variants, without their own price | product pages only | product pages only | product pages only | no |
| `wix` | the storefront catalog API, with the site's visitor token | 100 | yes | yes | no | no | category names |
| `generic` | product pages from the sitemaps, and pages their links lead to | 1 | when the page lists them | when the page says | when the page says | when the page says | no |

"Products per request" is the most a page of results holds. The adapters that read product pages make one request per product, so a large catalog takes many requests and, at the default one-second minimum gap per host, a long time; use `--limit` for a sample.

## Choosing a platform

Leave the default, `auto`, to have each store's platform detected (see [Auto](#auto)), or pass the platform the store runs on: its own adapter reads far more than `generic`, in far fewer requests. A store read with the wrong platform usually fails with a 404. When a store yields nothing and its site answers like Shopify, WooCommerce or Magento, its hint names that platform, in the CLI's end-of-run summary, the [status file](troubleshooting.md#the-status-file) and `StoreResult.hint`. `generic` is for everything else: Shopware, custom sites, and BigCommerce stores whose theme doesn't expose a token. PrestaShop and Wix stores have their own adapters, `prestashop` and `wix`.

Every adapter obeys robots.txt by default, matched against the `shopify-spy` token's group (see [For site owners](site-owners.md)), and keeps to the throttle: at least one second between requests to a host, longer when the host slows down or asks for a `Crawl-delay` or `Request-rate`.

## Completeness

A store that produced items ends `ok`, or `partial` when part of its catalog was missed: a page of results or a listed product that failed, a list cut short, or a product a platform's API reported it couldn't return. The items read are kept either way, and `StoreResult.complete` is `False` for a partial store. A page that answers 404 or 410, or redirects to another path, is a product that no longer exists and doesn't count against the store. `StoreResult.stop_note` (and the status file's `stop_note`) says what was missed, and also names gaps that don't make a store partial, such as those gone product pages. A store that produced nothing ends with the status that explains why (see [Store statuses](troubleshooting.md#store-statuses)).

## Auto

`auto`, the default, detects each store's platform before scraping it, so one run can mix platforms. Detection costs a Shopify store no extra request and most other stores one, and every detection request keeps to robots.txt, retries and the throttle, as the adapters' do.

1. **`/products.json`:** an answer with a `products` list means Shopify, and that response is the bulk pass's first page. With `--bail`, once it has taken a third of the store's remaining bail time, the homepage is requested alongside it, so a store slow to answer it 404 leaves the homepage time, and one platform's homepage markers other than Shopify's settle it without waiting for `/products.json`, while a Shopify answer from `/products.json` doesn't wait on the homepage, and a homepage rate limited (429 or 503) there is retried only once `/products.json` settles nothing, so the two retries don't compete for the store's host; when it redirects to a page, such as the homepage, that page isn't requested again in step 2.
2. **The homepage:** otherwise one homepage request is read for each platform's markers: `Shopify.theme` or `cdn.shopify.com` (Shopify), a `woocommerce` body class, a `wc-…-js` script or the WooCommerce plugin's path (WooCommerce), `Magento_` module paths, `mage/` scripts, `data-mage-init` or a theme's `/static/frontend/<Vendor>/<theme>/` asset path, which Hyvä themes have too (Magento), the `bigcommerce.stencil` or `bigcommerce.catalyst` platform meta tag (BigCommerce), `static1.squarespace.com` (Squarespace), the `var prestashop =` object of PrestaShop 1.7 and 8 or the `var static_token =` of PrestaShop 1.6 (PrestaShop) and `static.parastorage.com` or the `Wix.com Website Builder` generator meta tag (Wix). One platform's markers settle it, and BigCommerce takes its token from that same response. `cdn.shopify.com` (Shopify) and `cdn11.bigcommerce.com` (BigCommerce) count only when no platform's markers are there, since any page can embed a file hosted by either; with both, BigCommerce wins, as BigCommerce stores were seen embedding Shopify-hosted files and not the reverse.
3. **Endpoint probes:** only when the homepage has no markers, or several platforms' markers, are the WooCommerce Store API (`/wp-json/wc/store/v1/products?per_page=1`, which must answer a JSON list) and Magento's GraphQL `storeConfig` query tried, in that order; with several platforms' markers, only theirs. The first that answers like its platform wins, and with markers but no confirming probe, the first marked platform in the order Shopify, WooCommerce, Magento, BigCommerce, Squarespace, PrestaShop, Wix wins. BigCommerce, Squarespace and PrestaShop have no probe. A homepage that answers 403 or a challenge, fails or is slow (with `--bail`, it gets half the store's remaining bail time) while `/products.json` answered gets the WooCommerce and Magento probes too, then Wix's visitor-token endpoint (`/_api/v1/access-tokens`, which must answer an `apps` object and a `metaSiteId`). The Wix probe runs only there and when Wix's markers are among several platforms', not on a homepage without markers: an answering Wix homepage carries its markers, so it would cost every generic store a request.

A store with no platform detected is read as `generic`, at one request per product page, so `--limit` (`max_items_per_store`) or an explicit platform bounds it. A homepage request that robots.txt blocks, or that the store answers with a 403, 429 or 5xx, or never answers, ends the store with its usual [status](troubleshooting.md#store-statuses) rather than a guess (a `/products.json` refusal alone moves detection on to the homepage), and a store that refuses or challenges its homepage while its endpoints confirm nothing needs an explicit `--platform` (see [Platform detection](troubleshooting.md#platform-detection)). The [status file](troubleshooting.md#the-status-file)'s `platform`, `detection` and `detection_seconds` keys (`StoreResult.platform`, `StoreResult.detection` and `StoreResult.detection_seconds`) say which adapter ran, how it was chosen and how long detection took, and each item's `platform` is that adapter's, never `auto`.

- **Shopify-only options:** `--no-products` applies to stores detected as Shopify, and `--collections` to stores detected as Shopify or Wix (category names); a store detected as another platform is scraped for its products, with a warning in the log.
- **No platform hints:** the wrong-platform hints of [Choosing a platform](#choosing-a-platform) aren't given, since detection already chose.
- **An explicit platform** skips detection and sends the same requests as before `auto` existed.

## Shopify

Shopify stores are read from `/products.json`, 250 products a page, the endpoint Shopify serves on every storefront.

- **End of the list:** a page with fewer than 250 products doesn't end paging, since Shopify can answer one, or even an empty page, before the end. At the first empty page the adapter reads the store's sitemap. If the sitemap lists products not read yet, paging goes on past empty pages until an empty page comes once they are all read, or until five empty pages come in a row, and the sitemap fetches whatever is still missing.
- **Large catalogs:** `/products.json` stops at 25,000 products. Past that, the adapter pages `/collections/all` and the store's collections, largest first, then fetches what's still missing from the sitemap, one product per request (see [Large Shopify catalogs](troubleshooting.md#large-shopify-catalogs)).
- **Headless stores:** when the store's own domain answers 404, the products come from its `myshopify.com` domain if the homepage names one, else from the sitemap. When the sitemap's product .json URLs answer 404 too while a product's page answers, the listed product pages are read as [`generic`](#generic) reads them (see [Generic items](output.md#generic-items)), one request per product, and `StoreResult.products_from` says `product pages` (see [Headless Shopify stores](troubleshooting.md#headless-shopify-stores)).
- **Collections:** `--collections` adds the store's collections from `/collections.json`, as items of their own (`kind` `collection`). Shopify is the only platform with collection items; on Wix, `--collections` adds category names to each product.
- **What you get:** the full product JSON, with every variant's price, `compare_at_price`, `available` and weight. `products.json` has no barcodes, ratings or stock counts.
- **Partial:** a bulk page that fails or repeats partway sends the adapter to the sitemap, and the store is `partial` if the sitemap can't fill the gap: a child sitemap that can't be read, or a listed product that fails or answers without a product. A collection list cut short makes a `--collections` store partial. A store whose sitemap lists products, none of which can be read, ends `failed`.

## WooCommerce

WooCommerce stores are read from the public Store API (`/wp-json/wc/store/v1/products`), 100 products a page up to the last page its `X-WP-TotalPages` header names (or an empty page without one), then each variable product's variations. WooCommerce has served it without authentication since version 6.4.

- **Fallback:** when the Store API is unavailable, the products come from the product pages' schema.org data, one request per product (see [Items from product pages](output.md#items-from-product-pages)). Those items have no categories or tags, and variations only when the page lists them.
- **What you get:** prices in the store's currency, with WooCommerce's minor units converted; each variation's own SKU, price and stock; ratings and review counts.
- **Partial:** a Store API page after the first that fails or repeats earlier products, or variations left without their own prices, SKU and stock because the variation listing failed or was refused, make the store partial. In the fallback, a listed product page that fails or has no Product for it does too. The shop page Yoast lists in its product sitemap doesn't count.

## Magento

Magento stores are read from the storefront GraphQL API at `/graphql`, which Magento Open Source and Adobe Commerce 2.4 serve without a token. The `products` query goes out as a GET, 100 products a page, for the default store view in its currency.

- **Listing:** the query pages the catalog-visible products (`filter: {}`), which takes in those whose visibility is "Catalog" only. Once it ends, one more request asks how many products the search listing (`search: ""`) has, and when that number is larger, the search listing is paged too and only products not already read are kept, so products visible in search only aren't lost. A store that rejects the filter listing with a GraphQL error on the first page is paged with the search listing instead.
- **Search-only products:** the check compares totals, so it reads the search listing only when search-only products outnumber catalog-only ones. A store with as many or more catalog-only products than search-only ones gets no search pass, and its search-only products are missed.
- **Product pages:** when the first page can't be used, because `/graphql` answers 404 or 410, robots.txt disallows the query, or the answer is a GraphQL error, the product pages are read as [`generic`](#generic) reads them (see [Generic items](output.md#generic-items)), and `StoreResult.products_from` says `product pages`. A 401, 403, 429, 5xx or connection failure doesn't fall back, and neither does a store that looks like Shopify or WooCommerce.
- **robots.txt:** the query is in the URL, so a robots.txt rule against query strings (`Disallow: /*?`, common on Magento) blocks the catalog query. The adapter keeps to it and reads the product pages instead; when they give nothing, the store's hint says so (see [Magento stores](troubleshooting.md#magento-stores)).
- **Page size:** a store that caps the page size gets the size it names, in an error or in the answer's `page_info`; paging stops at `page_info.total_pages`.
- **Stock:** `stock_status` comes from Magento's inventory GraphQL module. A store without it rejects the field, so the query is sent again without it, and its items have no `stock_status`.
- **What you get:** each configurable product's variants, with their own SKU, price and stock. GTINs and MPNs live in store-defined attributes, which aren't read.
- **Partial:** a null product with a GraphQL error naming it, or a result order that shifts between pages.

## BigCommerce

BigCommerce stores are read from the Storefront GraphQL API at `/graphql` with the public token that Stencil themes put in the homepage, 50 products a page, in the store's default currency.

- **Token:** a theme that doesn't expose a token, such as BigCommerce's default Cornerstone, can't be read with this platform; try `generic`. Headless storefronts that name their `mybigcommerce.com` endpoint are read there. A token that expires partway is refreshed from the homepage (see [BigCommerce stores](troubleshooting.md#bigcommerce-stores)).
- **What you get:** variants with their own SKU, price, stock, GTIN (else UPC) and MPN; brands, categories, ratings and review counts.
- **Variants:** a product with more than 250 variants has the rest read 250 at a time, up to 2,500. A product whose variants stop early keeps those read, and the store is partial.

## Squarespace

Squarespace Commerce stores are read from the `/<collection>/p/<slug>` product pages their sitemap lists. Squarespace's robots.txt, the same on every site, disallows `?format=json`, so that's what the adapter reads by default.

- **By default:** each product page's schema.org data, one request per product, often one offer per product without every variant or stock counts (`"source": "product_page"`). The pages are read in the sitemap's order, without `generic`'s ranking, dropped URL shapes, link following or 100-page stop, since every page read is a product page.
- **With `--ignore-robots`:** each collection's `?format=json` pages, about 200 products a request, with every variant's price, sale price and stock (`"source": "format_json"`). Listed products the collections don't give are read from their product pages. `--ignore-robots` applies to every request of the run, and is the user's choice (see [Squarespace stores](troubleshooting.md#squarespace-stores)).
- **Digital products** have no variants and are priced from the product itself.
- **Partial:** a listed product page that fails or has no Product data, since every page read is a product page, or, with `--ignore-robots`, a collection page that can't be read.

## PrestaShop

PrestaShop 1.7 and 8 stores are read from their category listings as JSON: each category page asked for with `?page=N&from-xhr` and the `Accept` and `X-Requested-With` headers the theme's own paging sends, which the core faceted-search controller answers with a page of products at the store's page size. The categories of the default `/<lang>/<id>-<slug>` shape that the homepage links are paged first, then those the sitemap lists (robots.txt's `Sitemap:` lines, then the sitemap module's `/1_index_sitemap.xml`, then the usual paths) that weren't paged yet, in one language: the homepage's, else that of the categories it links, else the first one listed. A store whose sitemap lists no such category is partial, since a homepage needn't link every category.

- **Custom routes:** when no default-shape category gives a product, up to five other pages are requested as listings, taken in turn from the sitemap module's entries at priority 0.8 without an image (where it lists categories), the pages of a sitemap named for categories, and the homepage's menu links. A page that answers listing JSON is a category, and the rest of its source is paged too; one that answers anything else isn't, and doesn't make the store partial. Stores read this way are partial, since nothing shows every category was found.

- **What you get:** each product once, the first time a category lists it, as the listing entry (see [PrestaShop items](output.md#prestashop-items)): its price, regular price and discount, reference, manufacturer, default category name, short description, cover image and color variants, with the currency from the homepage. The listing has no stock, GTINs or ratings, and `categories` holds only the product's default category.
- **Fallback:** when no category listing gives a product (a theme or module that changes the listing, robots.txt disallowing `from-xhr`, listings that all fail, no category found), the schema.org data of the product pages the sitemap lists (`<id>-<slug>.html` after any path) is read as `generic` reads it, one request per product (`"source": "product_page"`). Without such pages, the pages `generic` would read are read the same way, with their links followed: the sitemap's, product sitemaps first, else the homepage's links. A source's categories are given up after three of them answer without listing JSON. A PrestaShop 1.6 homepage (`var static_token` without `var prestashop`) goes to the fallback at once, as 1.6 has no listing JSON.
- **Partial:** once a product has been emitted, a category that answers without listing JSON, fails, stops answering JSON on a later page, or answers another page than the one asked for. A category that answers 404 or 410 no longer exists and doesn't count. In the fallback, a listed product page that fails or has no Product data, or pages taken from the homepage's links because the sitemap listed none.

The status file's `products_from` is `product pages` when the items came from product pages (see [PrestaShop stores](troubleshooting.md#prestashop-stores)).

## Wix

Wix Stores sites are read from the storefront catalog API that the site's own store pages use, at `/_api/wix-ecommerce-storefront-web/api`, 100 products a request, with the Wix Stores app's visitor token from `/_api/v1/access-tokens`. No language or currency is chosen, so the site's default is read. The API is Wix's own and undocumented, so it can change without notice.

- **Token:** a site without the Wix Stores app ends `error`, with `suggested_platform` `generic` and a hint to use it. A token that expires partway is fetched again once.
- **Product pages instead:** when the catalog API fails (a 404, an answer that isn't the catalog, a GraphQL error, a 5xx after retries, a token rejected again after a refresh, or robots.txt disallowing it) or refuses (a 403 or a challenge), the product pages `/store-products-sitemap.xml` lists (`/product-page/<slug>`) are read instead, one request per product, with the schema.org parsing `generic` uses but without its link following or early stop. So are they when the API's first page lists no products, as a catalog it can't read might. These items have `source` `product_page` and no SKUs or variants unless the page lists them, and once one is read, `StoreResult.products_from` and the summary say "product pages". A 429 doesn't fall back: the store ends `rate_limited`. See [Wix stores](troubleshooting.md#wix-stores).
- **What you get:** each product as the API gives it, with its options and `productItems` (variants with their own SKU, price and stock).
- **Collections:** `--collections` pages the catalog's categories first and adds `categories` to each product, the names of its `categoryIds`. A category request that fails is logged as a warning, and the products come without `categories`.
- **Partial:** a page of results that fails after the first, or a token rejected again after a refresh.

## Generic

`generic` reads the product pages the store's sitemaps list and keeps the schema.org Product data each page publishes for search engines, as JSON-LD or else microdata (see [Generic items](output.md#generic-items)). It finds the sitemaps through robots.txt's `Sitemap:` lines, then `/sitemap.xml`, `/sitemap_index.xml` and `/xmlsitemap.php`. A listed page without a Product, such as a category page, has its same-site links followed, and a store without a usable sitemap is read by following links from its homepage.

- **Order:** the listed pages and the links found go into one queue, ranked by the shape of each URL (its first path segment, how many segments it has and what the last one looks like). Shapes that have given Product pages in the run are read first, so a sitemap that lists hundreds of category pages before its products reaches the products early. A shape that has given 12 pages without a Product is dropped, which the log notes; a shape at the site's root (`/{slug}`, `/{slug}.html`) isn't, since stores put products, categories and info pages there alike.
- **Links:** only links on the store's own site are followed, up to 3 links from a listed page or the homepage (a category's next pages don't count as a step), 250 new links a page and 1,000 linked pages without a Product. Links marked `rel="nofollow"` (or `sponsored`, `ugc`), and every link on a page whose robots meta tag or `X-Robots-Tag` header says `nofollow`, aren't followed. The homepage is read for links when the store has no sitemap, when its sitemaps list no page, or when the first 5 pages read give no item.
- **Cost:** one request per page, product or not. Before the first item, a store stops after 50 pages without a Product, or at `--bail`; after it, a store stops after 100 pages without a new product. Either way, it stops at once at a bot-check page, or after 10 pages in a row answer the same error or redirect status with the same body (see [Generic stores](troubleshooting.md#generic-stores)). Pages robots.txt disallows are never requested and count toward neither limit.
- **What you get:** what the page publishes, which varies by store: often one offer or a price range rather than every variant, and rarely tags or stock counts. A `ProductGroup`'s variants come from both `hasVariant` and the variants that name it in `isVariantOf`. A store with regional sections in its sitemaps can return items in several currencies.
- **Not read:** pages built in the browser (client-rendered stores) and links that only scripts create, since no JavaScript is run, and RDFa-only markup.
- **Partial:** a sitemap or listed page that can't be read, a store stopped after 100 pages without a new product while listed pages were still unread, or one whose products were all found by following links from the homepage, since links can't show the whole catalog was reached. The store's hint says which. A page that answers but has no Product doesn't make a store partial, since sitemaps also list category, blog and info pages, and neither does a dropped URL shape.
