# Output

Each run writes its items to a new timestamped file in the output directory (`./output` by default), as JSONL unless `--format` says otherwise. The items' shape depends on the schema: `native` keeps each item as the store's API returned it, and `unified` gives one row per variant with the same columns on every platform.

## Files

```
output/
  data/
    allbirds-com_2024-01-15T10-30-00+00-00.jsonl
  status/
    allbirds-com_2024-01-15T10-30-00+00-00_status.json
  images/
    full/
      <image files>
```

File names start with the store's host and end with the run's UTC start time. The host is lowercased, loses a leading `www.`, is written as punycode if it isn't ASCII, and has its dots turned into hyphens, so the extension holds the name's only dot: `allbirds.com` gives `allbirds-com_…` and `allbirds.co.uk` gives `allbirds-co-uk_…`. An explicit port is appended (`127.0.0.1:8080` gives `127-0-0-1-8080_…`). A run over several stores is named after the first store's host and a count of the other hosts (`allbirds-com+4_…` for five stores), and `--name` (or `output.name` in the [config file](cli.md#configuration)) replaces the host part with a name of your own, which keeps its dots (`--name weekly.v2` gives `weekly.v2_…`). The name doesn't carry the platform, and an `auto` run's items keep the platform of the adapter that read them in their `platform` field, so one file can hold several platforms' items.

When another run started in the same second already took that name, in this output directory or in the log directory, the name gets `-2` (then `-3`, and so on) after the timestamp. The name is reserved in the log directory, which the runs of one user share, so two runs that share an output directory but not a log directory (another user, or another `XDG_STATE_HOME`) can still pick the same name if they start together. `data/` holds the items, `status/` holds a [status file](troubleshooting.md#the-status-file) for each run, and `images/` holds the downloads from `--images`; it is only created with `--images`, so with images off a file of that name doesn't stop a run. `--peek` writes none of these. Each store's row in the status file says which adapter read it (`platform`), how it was chosen (`detection`) and how long platform detection took (`detection_seconds`, `null` when the platform was given or detection didn't end on its own, as when `--bail` cut it short); the other keys are listed under [The status file](troubleshooting.md#the-status-file).

Names sort by host, not by time; sort on the timestamp in the name, or read the status files, to order runs. A scheduled or multi-store run should set `--name` for a stable glob such as `weekly_*.jsonl`, since a multi-store run's default name changes with its URL list. Set `--name` too when a run's files must hold one platform or shape (`--platform shopify --name shopify-weekly`, then glob `shopify-weekly_*.jsonl`): the `platform` field tells items apart once they are read, not which files to glob.

At the end of a run, the summary prints the exact paths of the data file (when one was written), the status file and the log file, as `Data: ...`, `Status: ...` and `Log: ...`. `--quiet` leaves them out of a successful run; the status file's `data_file` and `log_file` hold the same paths.

XML files declare `UTF-8`. Characters XML 1.0 can't hold, such as control characters other than tab and newlines, become U+FFFD (`�`) there; the other formats keep them.

## Schemas

- **`native`** (the default for JSONL, JSON and XML): each item as the store's API returned it, described under [Shopify items](#shopify-items), [WooCommerce items](#woocommerce-items), [Magento items](#magento-items), [BigCommerce items](#bigcommerce-items), [generic items](#generic-items), [Squarespace items](#squarespace-items), [PrestaShop items](#prestashop-items) and [Wix items](#wix-items). It keeps every field.
- **`unified`** (`--schema unified`, or `output.schema` in the config): one record per variant with the same columns on every platform, described under [Unified schema](#unified-schema). CSV and XLSX are always unified, and `--schema native` with them is an error. In XML each row is an `<item>`.

## Shopify items

Each line holds the full product or collection JSON from Shopify's API, plus four added fields. `platform` tells it apart from a WooCommerce, Magento, BigCommerce, generic, Squarespace, PrestaShop or Wix item, and `image_urls` is empty unless `--images` is given.

```json
{
  "product": { "title": "...", "variants": [...], "images": [...], ... },
  "url": "https://store.com/products/item.json",
  "store": "store.com",
  "platform": "shopify",
  "image_urls": ["https://cdn.shopify.com/.../product.jpg"]
}
```

With `--collections`, collection items have a `collection` object in place of `product`, with the same four added fields.

- **From product pages:** a [headless store](troubleshooting.md#headless-shopify-stores) whose listed product .json URLs answer 404 while its product pages answer is read from the pages' schema.org data instead, in the generic shape with `"platform": "shopify"` and `"source": "product_page"` (see [Generic items](#generic-items)). Those items have no `product` key.

## WooCommerce items

Each line holds the full product JSON from the WooCommerce Store API, plus three added fields (`image_urls` is empty unless `--images` is given):

```json
{
  "id": 123,
  "name": "Product Name",
  "slug": "product-name",
  "permalink": "https://store.com/product/product-name/",
  "sku": "SKU-001",
  "prices": { "price": "5200", "currency_code": "USD", "currency_minor_unit": 2 },
  "images": [{ "id": 1, "src": "https://..." }],
  "store": "store.com",
  "platform": "woocommerce",
  "image_urls": ["https://..."]
}
```

Prices are strings in minor currency units: divide by `10^currency_minor_unit` to get the decimal value. Each entry in `variations` is the variation's own Store API record (its `prices`, `sku`, `is_in_stock` and so on), with the product listing's `attributes` for it. If the variation listing fails or the store refuses it, the entries keep only `id` and `attributes`, as the product listing gives them, the store is `partial`, and `stop_note` counts them, as in `3 of 40 variations kept only their ID and attributes (no price, SKU or stock): status 403`. A listing that runs out of its share of `--bail` before the store's first item is asked for again, without the time limit, once an item is out. A variation the listing doesn't return although it ended normally is one the store hides, and isn't counted.

### Items from product pages

When a store's Store API is unavailable on its first page, Shopify Spy reads its product pages instead and turns each page's schema.org `Product` (or `ProductGroup`) data, JSON-LD or microdata, into a partial item in the same shape. These items have `"source": "product_page"`.

- **When it happens:** the first Store API page returns an error status other than a 429 or 430 rate limit, the request fails, the answer isn't a product list, or robots.txt disallows it.
- **How pages are found:** through the WordPress REST API's product list (`/wp-json/wp/v2/product`), or the product sitemaps (WordPress core's `/wp-sitemap.xml`, Yoast's or Rank Math's `/sitemap_index.xml`).
- **What they carry:** only `id`, `name`, `slug`, `permalink`, `sku`, `description`, `images`, `prices`, `on_sale` and `is_in_stock` (plus the added `store`, `platform` and `image_urls`), and the page's structured data in `json_ld` (with its `{"@id": ...}` references resolved). There are no categories or tags.
- **Product groups:** a `ProductGroup` (Yoast's markup for a variable product) without offers of its own takes its price range from its variants' offers, and is in stock when any variant is.
- **Mixed currencies:** when the offers read (the product's, or its variants' for a group) have amounts in more than one currency, the item has no amounts in `prices`, no `price_range` and no `currency_code`, and `on_sale` is `null`, since one `prices` can't hold them. Its variations' own prices from the variation form have no `currency_code` either.
- **Cleanup:** relative image URLs are resolved against the page's URL, names and descriptions are unescaped until they stop changing (pages escape them, sometimes twice), names lose the site name an SEO plugin may append (`Hat - My Shop`), and a SKU that's really the product ID (WooCommerce's placeholder for a missing SKU) is set to `null`.
- **Variations:** a variable product also gets `attributes` and `variations` from the page's variation form, each variation with its own `prices`, `on_sale` (when it has its own price), `sku` and `is_in_stock`, so the unified schema has a row per variation. WooCommerce embeds that form's data only for products with up to 30 variations (by default), so larger ones keep just the price range.
- **Pages that don't work:** a page without schema.org `Product` data for the page gives no item (the page's product is chosen as for [generic items](#generic-items), so a page of several products none of which names it isn't read) and, since every page read is a listed product, marks the store `partial`, as does any other page that fails to load. Deleted (404 or 410) pages, pages that redirect to another path (a deleted product sent to its category), pages robots.txt disallows, and the shop page Yoast lists among the products (a page whose `<body>` has WordPress's `archive` class) are skipped without marking it. `stop_note` counts the listed pages that gave no item, the shop page aside, by outcome (`2 of 40 listed product pages gave no item: 1 answered 404, 1 redirected elsewhere`), and names a product listing or sitemap that couldn't be read to its end.
- **XML:** keys that aren't valid element names (such as JSON-LD's `@type`) have their invalid characters replaced with `_`.

## Magento items

Each line holds a product as the storefront GraphQL `products` query at `/graphql` returns it, plus four added fields (`image_urls` is empty unless `--images` is given):

```json
{
  "__typename": "ConfigurableProduct",
  "uid": "MTIz",
  "sku": "TEE",
  "name": "Tee",
  "url_key": "tee",
  "url_suffix": ".html",
  "stock_status": "IN_STOCK",
  "price_range": {
    "minimum_price": { "regular_price": { "value": 30, "currency": "EUR" }, "final_price": { "value": 20, "currency": "EUR" } },
    "maximum_price": { "regular_price": { "value": 30, "currency": "EUR" }, "final_price": { "value": 30, "currency": "EUR" } }
  },
  "media_gallery": [{ "url": "https://...", "label": null, "position": 1, "disabled": false }],
  "configurable_options": [{ "attribute_code": "size", "label": "Size", "values": [...] }],
  "variants": [{ "attributes": [{ "code": "size", "label": "S", "value_index": 1 }], "product": { "uid": "...", "sku": "TEE-S", ... } }],
  "store": "store.com",
  "platform": "magento",
  "html_url": "https://store.com/tee.html",
  "image_urls": ["https://..."]
}
```

- **Fields:** `uid`, `sku`, `name`, `url_key`, `url_suffix`, `stock_status`, `description` and `short_description` (as `{"html": ...}`), `categories` (names), `price_range` and `media_gallery`. Prices are decimal numbers in the store view's currency. `stock_status` comes from Magento's inventory GraphQL module and is missing, on the product and its variants, on a store without it (a blank `available` in the unified schema).
- **`html_url`** is the product page, `<scheme>://<host>/<url_key><url_suffix>`, or `null` without a `url_key`.
- **`image_urls`** lists the `media_gallery` URLs that aren't disabled, in `position` order.
- **Variants:** a `ConfigurableProduct` also has `configurable_options` and `variants`; each variant has its `attributes` (option values) and its own `product`, with `uid`, `sku`, `stock_status`, `image` and `price_range`. Other product types (simple, virtual, bundle, ...) have neither.
- **Store view:** only the default store view is scraped, in its currency. A multi-store site's other views (picked by a `Store` header or a URL path such as `/ch-de/`) aren't.
- **From product pages:** when the GraphQL query can't be used (a 404, a robots.txt rule against the query, or a GraphQL error on the first page), items come from the product pages' schema.org data instead, in the generic shape with `"platform": "magento"` and `"source": "product_page"` (see [Generic items](#generic-items)).

## BigCommerce items

Each line holds a product node as the Storefront GraphQL `site.products` query at `/graphql` returns it, with its `edges`/`node` connections, plus four added fields (`image_urls` is empty unless `--images` is given):

```json
{
  "id": "UHJvZHVjdDoxMTI=",
  "entityId": 112,
  "sku": "TEE",
  "name": "Tee",
  "path": "/tee/",
  "prices": {
    "price": { "value": 20, "currencyCode": "USD" },
    "basePrice": { "value": 30, "currencyCode": "USD" },
    "priceRange": { "min": { "value": 20, "currencyCode": "USD" }, "max": { "value": 30, "currencyCode": "USD" } }
  },
  "inventory": { "isInStock": true },
  "images": { "edges": [{ "node": { "urlOriginal": "https://cdn11.bigcommerce.com/...", "altText": "", "isDefault": true } }] },
  "productOptions": { "edges": [{ "node": { "entityId": 1, "displayName": "Size", "isVariantOption": true } }] },
  "variants": { "pageInfo": { "hasNextPage": false, "endCursor": "YXJyYXljb25uZWN0aW9uOjE=" }, "edges": [{ "node": { "entityId": 78, "sku": "TEE-S", "prices": {...}, "options": {...} } }] },
  "store": "store.com",
  "platform": "bigcommerce",
  "html_url": "https://store.com/tee/",
  "image_urls": ["https://cdn11.bigcommerce.com/..."]
}
```

- **Fields:** `id`, `entityId`, `sku`, `gtin`, `mpn`, `upc`, `name`, `path`, `description` (HTML), `createdAt`, `brand`, `categories`, `prices` (`price`, `basePrice`, `salePrice`, `retailPrice` and `priceRange`), `inventory`, `availabilityV2`, `reviewSummary`, `images`, `productOptions` and `variants`. Prices are `{"value", "currencyCode"}` objects in the store's default currency; other currencies and channels aren't scraped.
- **`html_url`** is the product page, `<scheme>://<host><path>`, or `null` without a `path`.
- **`image_urls`** lists the `images` `urlOriginal` values, the default image first.
- **Variants:** each variant node has its `entityId`, `sku`, `gtin`, `mpn`, `upc`, `isPurchasable`, `prices`, `inventory`, `defaultImage` and `options` (each with its `values`). Every variant is read, 250 per query, up to 2,500 a product; `variants.pageInfo.hasNextPage` is `true` only on a product whose variants weren't all read (past that bound, or after a failed variants query), the log has a warning for it, the store is `partial`, and `stop_note` counts such products (`1 product kept only part of its variants`).

## Generic items

With `--platform generic`, each line holds the schema.org `Product` or `ProductGroup` node from one product page's JSON-LD (or its microdata), as the page has it except that references to other nodes on the page (`{"@id": ...}`, as Yoast gives a product's images) are replaced by those nodes, plus four added fields (`image_urls` is empty unless `--images` is given):

```json
{
  "@context": "https://schema.org",
  "@type": "ProductGroup",
  "name": "Tee",
  "productGroupID": "TEE",
  "brand": { "@type": "Brand", "name": "Acme" },
  "image": ["https://store.com/tee.jpg"],
  "variesBy": ["https://schema.org/size"],
  "hasVariant": [
    { "@type": "Product", "sku": "TEE-S", "size": "S", "offers": { "@type": "Offer", "price": "20.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock" } },
    { "@type": "Product", "sku": "TEE-M", "size": "M", "offers": { "@type": "Offer", "price": "22.00", "priceCurrency": "USD", "availability": "https://schema.org/OutOfStock" } }
  ],
  "store": "store.com",
  "platform": "generic",
  "html_url": "https://store.com/products/tee",
  "image_urls": ["https://store.com/tee.jpg"]
}
```

- **How pages are found:** from the store's sitemaps: the `Sitemap:` lines in robots.txt, else the first of `/sitemap.xml`, `/sitemap_index.xml` and `/xmlsitemap.php` that is a sitemap. When a sitemap index has product sitemaps (a file name or query string containing `product`, such as BigCommerce's `/xmlsitemap.php?type=products&page=1`), only those are read. A sitemap on another host that robots.txt or the store's sitemap index names is read only when no sitemap on the store's own site serves, and only its pages on the store's site are. Pages on other hosts are skipped. A listed page without a Product, such as a category page, has its same-site links followed, and the homepage's links are followed when the store has no usable sitemap or its listed pages give no item; links marked `nofollow` aren't (see [Generic](platforms.md#generic)). A product page's links are followed only when a run that has items would otherwise stop after 100 pages without a new product with pages that may be products still listed: then the homepage's links and the product pages' links of a URL shape that gave a product are read, once.
- **One item per product:** a page whose product was emitted already gives no item and doesn't count toward `--limit`. A product is known by its `productGroupID` (for a `ProductGroup`), else its `sku`, else its first GTIN (`gtin`, `gtin13`, `gtin12`, `gtin14`, `gtin8`), else its `mpn`, so the same product under several locale paths (`/shop/x.html` and `/us/shop/x.html`), per-colour pages that each carry the whole group, and a parent page that repeats a variant's SKU give one item, from whichever page was read first. Placeholder values (blank, `n/a`, `null`, `none`, `-`, only zeros, `does not apply`, the brand's name) don't identify a product, a value that ten differently named products carry (a theme's filler SKU) stops being used, and a `Product` without a `name` isn't known by its identifier, since a filler value there could never be told apart. A page without an identifier is known by its node's `url`, else the page, ignoring query parameters such as `?color=` and the path's case: a page reached only by a link is emitted only when that product wasn't emitted already, while a listed page is emitted as it is.
- **Microdata:** a page whose JSON-LD has no Product for it is read for schema.org microdata (`itemscope`, `itemtype` and `itemprop` attributes), which gives a node of the same shape: `{"@type": "Product", "name": ..., "offers": {"@type": "Offer", ...}}`, with a property given more than once as a list. Values come from `content`, `href`, `src`, `datetime` or `value` attributes, else the element's text; `itemref` isn't followed. A rating's `ratingValue` is kept only with its `bestRating` or `worstRating`, since some themes give a percentage (Magento's Luma) or `0` for no reviews.
- **Which pages count:** a page whose JSON-LD (or microdata) has a `Product` or `ProductGroup` for that page: one whose `url` or `@id` is the page (an `http://` one names an `https://` page too), else the only one that is the page but for its query string (a `?variant=1` URL), else the page's only product or only group, else its only product with `offers` or a `sku`. A `Product` with neither `offers` nor a `sku` whose name is its brand's, which some review widgets add to every page for the shop's rating, isn't a product and is skipped. The node can be at the top level, in an `@graph`, or a page's `mainEntity`, and a type can be written `Product`, `https://schema.org/Product` or `schema:Product`. A listing page with several products, none of them the page's own, is skipped, as are pages with no Product data and deleted (404 or 410) pages. A listed page that answers another error status or fails to respond makes the store `partial`, and `stop_note` counts such pages by status, with the deleted ones beside them (`8 listed pages failed: 3 answered 502, 4 answered 521, 1 answered 522; 5 answered 404`; see [Generic stores](troubleshooting.md#generic-stores)).
- **Fields:** whatever the page's node has. Common ones are `name`, `sku`, `brand`, `category`, `description`, `image` and `offers` (an `Offer`, an `AggregateOffer` with `lowPrice`/`highPrice`, or a list of offers). Prices are strings or numbers as the page wrote them.
- **Normalized:** the node keeps the page's values, but property names and `@type` lose a `schema:` or `https://schema.org/` prefix, and variants written as separate Products that name the group in `isVariantOf` are added to its `hasVariant`, beside the ones it lists itself (one with the same `@id`, on either `http` or `https`, or `sku` as a listed entry is skipped). JSON-LD wrapped in an HTML comment (`<!-- ... -->`), with comments, trailing commas or empty values (`"description": ,`, read as `null`) is read too.
- **`html_url`** is the page the node came from, without its fragment.
- **Images:** `image_urls` and the unified `image_url` and `variant_image_url` columns resolve a relative `image` (`/media/tee.jpg`) against the page's URL; the node's own `image` stays as written.
- **Variants:** a `ProductGroup` keeps its `hasVariant` Products inside it, each with its own `sku` and `offers` (the unified schema skips entries with neither). Many stores publish a single Product with one offer or a price range instead, so variants are often missing.
- **Currencies:** pages come from the store's sitemaps and the links on its pages, so a store with regional sections (such as vitamix.com's `/ca/en_us/` pages) can give items in several currencies. A product listed under each region with the same identifier is kept once, in the currency of the page read first. Each item's price carries its own currency (the offers' `priceCurrency`, and the unified `currency` column). A single item can mix currencies too; its unified rows then keep each offer's currency and leave the price range blank (see [Unified schema](#unified-schema)).
- **Fidelity:** a store's schema.org data is written for search engines, not as a catalog, so it can leave out fields the native platforms have (tags, stock counts, variant options). See [Generic stores](troubleshooting.md#generic-stores).
- **XML:** keys that aren't valid element names (such as `@type`) have their invalid characters replaced with `_`.

## Squarespace items

With `--platform squarespace`, an item's shape depends on where it was read from, which its `source` field records. Squarespace's robots.txt disallows `?format=json` URLs for every crawler, so which source is read depends on whether robots.txt is obeyed (see [Squarespace stores](troubleshooting.md#squarespace-stores)), and the log says which at INFO level.

**From product pages** (`"source": "product_page"`, the default): each item is the page's schema.org `Product` or `ProductGroup` node, exactly as a [generic item](#generic-items) is, with `"platform": "squarespace"` and `source` added. Only the `/<collection>/p/<slug>` pages the store's sitemap lists are read, and no URL with a `format` query parameter is requested.

**From collection data** (`"source": "format_json"`, with `--ignore-robots`): each item is a product record from a collection's `?format=json` page, as Squarespace returned it, plus five added fields (`image_urls` is empty unless `--images` is given). The record has every variant, with its price, sale price and stock:

```json
{
  "id": "5f1c2a3b4c5d6e7f8a9b0c1d",
  "title": "Tee",
  "urlId": "tee",
  "fullUrl": "/shop/p/tee",
  "tags": ["summer"],
  "categories": ["Shirts"],
  "addedOn": 1735787045000,
  "updatedOn": 1767323045000,
  "publishOn": 1735787045000,
  "body": "<p>A cotton tee.</p>",
  "assetUrl": "https://images.squarespace-cdn.com/.../tee.jpg",
  "items": [{ "assetUrl": "https://images.squarespace-cdn.com/.../tee.jpg" }],
  "structuredContent": {
    "productType": 1,
    "variantOptionOrdering": ["Color", "Size"],
    "variants": [
      { "id": "v1", "sku": "TEE-RED-S", "attributes": { "Color": "Red", "Size": "S" }, "onSale": true, "priceMoney": { "currency": "USD", "value": "20.00" }, "salePriceMoney": { "currency": "USD", "value": "15.00" }, "unlimited": false, "qtyInStock": 4 },
      { "id": "v2", "sku": "TEE-RED-M", "attributes": { "Color": "Red", "Size": "M" }, "onSale": false, "priceMoney": { "currency": "USD", "value": "20.00" }, "salePriceMoney": { "currency": "USD", "value": "0.00" }, "unlimited": false, "qtyInStock": 0 }
    ]
  },
  "store": "store.com",
  "platform": "squarespace",
  "html_url": "https://store.com/shop/p/tee",
  "image_urls": [],
  "source": "format_json"
}
```

- **How collections are found:** the collections are the parents of the product pages the sitemap lists (`/shop` for `/shop/p/tee`), and each collection's `?format=json` pages are read, following `pagination.nextPageUrl`. A product in two collections is emitted once. Records without `structuredContent.variants` (a collection's non-product entries) are skipped.
- **Fields:** the record format is undocumented and varies a little between stores; `SquarespaceProductItem` lists the common fields. Prices (`priceMoney.value`, `salePriceMoney.value`) are decimal strings, and `salePriceMoney` counts only when `onSale` is true. A digital product (`structuredContent.productType` 2) has no variants: its `priceMoney`, `salePriceMoney` and `onSale` are on `structuredContent` itself. `addedOn`, `updatedOn` and `publishOn` are epoch milliseconds. `body` is HTML.
- **`html_url`** is the store's origin plus `fullUrl`.
- **Images:** `image_urls` lists the record's `items` images (else its `assetUrl`), then each variant's `mainImage` not already listed.
- **Fallback:** when no collection gives a product, the listed product pages are read instead, and when the collections give some, the listed product pages no record's `fullUrl` matches are read after them, so a run with `--ignore-robots` can give `product_page` items too.
- **XML:** keys that aren't valid element names (such as a product-page item's `@type`) have their invalid characters replaced with `_`.

## PrestaShop items

With `--platform prestashop`, an item's shape depends on where it was read from, which its `source` field records, and the log says which at INFO level.

**From category listings** (`"source": "category_listing"`): each item is a product entry from a category's listing JSON, as PrestaShop returned it, without its `add_to_cart_url` (nor its `main_variants` entries'), plus six added fields (`image_urls` is empty unless `--images` is given):

```json
{
  "id_product": 1,
  "name": "Hummingbird printed t-shirt",
  "link_rewrite": "hummingbird-printed-t-shirt",
  "reference": "demo_1",
  "url": "https://store.com/en/men/1-hummingbird-printed-t-shirt.html",
  "canonical_url": "https://store.com/en/men/1-hummingbird-printed-t-shirt.html",
  "price_amount": 19.12,
  "regular_price_amount": 23.9,
  "has_discount": true,
  "discount_type": "percentage",
  "discount_percentage": "-20%",
  "category_name": "Men",
  "manufacturer_name": "Studio Design",
  "description_short": "<p>Regular fit, round neckline, short sleeves.</p>",
  "cover": {
    "bySize": {
      "home_default": { "url": "https://store.com/2-home_default/hummingbird-printed-t-shirt.jpg", "width": 250, "height": 250 },
      "large_default": { "url": "https://store.com/2-large_default/hummingbird-printed-t-shirt.jpg", "width": 800, "height": 800 }
    },
    "large": { "url": "https://store.com/2-large_default/hummingbird-printed-t-shirt.jpg" }
  },
  "main_variants": [
    { "id_product_attribute": 1, "name": "White", "type": "color", "url": "https://store.com/en/men/1-1-hummingbird-printed-t-shirt.html#/1-size-s/8-color-white" }
  ],
  "store": "store.com",
  "platform": "prestashop",
  "html_url": "https://store.com/en/men/1-hummingbird-printed-t-shirt.html",
  "image_urls": [],
  "currency": "EUR",
  "source": "category_listing"
}
```

- **Once per product:** a product listed in several categories is emitted the first time a category lists it, so `category_name` is its default category, not every category it is in.
- **Fields:** the entry format is the theme's product presenter, undocumented, and varies a little between stores and versions; `PrestaShopProductItem` lists the common fields. `price_amount` and `regular_price_amount` are numbers in the store's currency, which the listing doesn't name: `currency` is the homepage's `prestashop.currency.iso_code`, or `null` when the homepage doesn't say. `description_short` is HTML. The listing has no stock, GTINs or ratings.
- **Variants:** `main_variants` lists the product's color or texture combinations, without prices or stock of their own.
- **`html_url`** is `canonical_url`, else `url`.
- **Images:** `image_urls` lists the widest `cover` size (else `cover.large`), then each `images` entry's widest not already listed.

**From product pages** (`"source": "product_page"`): when no category listing gives a product, or the homepage is PrestaShop 1.6's, each item is the page's schema.org `Product` or `ProductGroup` node, exactly as a [generic item](#generic-items) is, with `"platform": "prestashop"` and `source` added (see [PrestaShop](platforms.md#prestashop)).

## Wix items

With `--platform wix`, an item's shape depends on where it was read from, which its `source` field records (see [Wix stores](troubleshooting.md#wix-stores)).

**From the catalog API** (`"source": "catalog_api"`): each item is a product from the storefront GraphQL `catalog.products` query, as Wix returned it, plus five added fields (`image_urls` is empty unless `--images` is given):

```json
{
  "id": "product-1",
  "name": "Tee",
  "description": "<p>A cotton tee.</p>",
  "urlPart": "tee",
  "sku": "TEE",
  "brand": "Acme",
  "productType": "physical",
  "price": 20,
  "comparePrice": 0,
  "discountedPrice": 20,
  "currency": "USD",
  "isInStock": true,
  "inventory": { "status": "in_stock", "quantity": null },
  "media": [{ "url": "abc123_tee~mv2.jpg", "mediaType": "PHOTO", "width": 1000, "height": 1000 }],
  "options": [{ "id": "size", "title": "Size", "optionType": "drop_down", "selections": [{ "id": 1, "value": "S" }, { "id": 2, "value": "M" }] }],
  "productItems": [
    { "id": "v1", "optionsSelections": [1], "sku": "TEE-S", "price": 20, "comparePrice": 0, "inventory": { "status": "in_stock", "quantity": 4 } },
    { "id": "v2", "optionsSelections": [2], "sku": "TEE-M", "price": 22, "comparePrice": 0, "inventory": { "status": "out_of_stock", "quantity": 0 } }
  ],
  "categoryIds": ["c1"],
  "creationDate": 1735787045000,
  "lastUpdated": 1767323045000,
  "store": "store.com",
  "platform": "wix",
  "html_url": "https://store.com/product-page/tee",
  "image_urls": [],
  "source": "catalog_api"
}
```

- **Fields:** `id`, `name`, `description` (HTML), `urlPart`, `pageUrl`, `sku`, `brand`, `productType`, `ribbon`, `price`, `comparePrice`, `discountedPrice`, `currency`, `isInStock`, `isVisible`, `inventory`, `media`, `options`, `productItems`, `categoryIds`, `creationDate` and `lastUpdated`; `WixProductItem` lists them. The API is undocumented, so only these public catalog fields are asked for. Prices are numbers in the site's default currency: `discountedPrice` is the selling price when it is below `price`, and `comparePrice` is 0 when unset. `creationDate` and `lastUpdated` are epoch milliseconds (`lastUpdated` is 0 on a product never updated).
- **Variants:** each `productItems` entry is a variant, naming its option values by selection `id` in `optionsSelections`, with its own `sku`, `price`, `comparePrice`, `weight` and `inventory`. A product without options has no entries. `inventory.status` `in_stock` holds whatever the `quantity`, which is often 0 or `null` when the store doesn't track stock.
- **`html_url`** is `pageUrl` resolved against the store, else `/product-page/<urlPart>`.
- **Images:** `image_urls` lists the photo `media` entries, a bare file name resolved against `https://static.wixstatic.com/media/`.
- **Categories:** with `--collections`, each item also gets `categories`, the names of its `categoryIds` in order.

**From product pages** (`"source": "product_page"`, when the catalog API fails or lists no products): each item is the page's schema.org `Product` or `ProductGroup` node, exactly as a [generic item](#generic-items) is, with `"platform": "wix"` and `source` added. Only the `/product-page/<slug>` pages that `/store-products-sitemap.xml` lists are read.

## Images

With `--images`, each item gets a `scraped_images` field recording each download, one record per distinct image URL (a Shopify product's `image` is also the first of its `images`, and is listed once in `image_urls`):

```json
{
  "image_urls": ["https://cdn.shopify.com/.../product.jpg"],
  "scraped_images": [
    {
      "url": "https://cdn.shopify.com/.../product.jpg",
      "path": "full/abc123def.jpg",
      "checksum": "d41d8cd98f00b204e9800998ecf8427e",
      "status": "downloaded"
    }
  ]
}
```

Images are saved in their original format, named by the SHA-1 of their URL, with the extension of the format their bytes are in. The `path` is relative to the images directory (`output/images/` by default). Files younger than 90 days are reused, with `"status": "uptodate"`.

Supported formats are JPEG, PNG, GIF, WebP, AVIF, HEIC/HEIF, JPEG XL, JPEG 2000, BMP, TIFF and ICO. Anything else, such as an SVG or an error page served in place of an image, is logged and counted as a failed image instead of being saved (its first bytes are logged at debug level).

## Unified schema

The unified schema has one row per variant and a plain value in every cell (no embedded JSON), so you can sort and filter it in a spreadsheet or load it as a table. CSV and Excel (XLSX) always use it; JSONL, JSON and XML use it with `--schema unified`. The product's columns repeat on each of its variant rows, and a product without variants still gets one row. Every platform shares the same columns, so one file can hold Shopify, WooCommerce, Magento, BigCommerce, generic, Squarespace, PrestaShop and Wix items. Squarespace, PrestaShop, Wix, Magento and Shopify items read from product pages fill the Generic column; the Squarespace column is for `format_json` items, the PrestaShop column for `category_listing` items, and the Wix column for `catalog_api` items. A column a platform lacks is blank on its rows (empty in CSV and XML, `null` in JSON).

| Column | Shopify | WooCommerce | Magento | BigCommerce | Generic | Squarespace (`format_json`) | PrestaShop (`category_listing`) | Wix (`catalog_api`) |
|---|---|---|---|---|---|---|---|---|
| `platform` | `shopify` | `woocommerce` | `magento` | `bigcommerce` | `generic` | `squarespace` | `prestashop` | `wix` |
| `kind` | `product` or `collection` (`--collections`) | `product` | `product` | `product` | `product` | `product` | `product` | `product` |
| `store`, `sku`, `image_count` | yes | yes | yes | yes | yes | yes | `store` and `sku` (`reference`) | yes |
| `id` | `id` | `id` | `uid` | `entityId` | `productID`, `productGroupID`, `sku` or `@id` | `id` | `id_product` | `id` |
| `tags` | yes | yes | | | | yes |  | |
| `handle` | `handle` | `slug` | `url_key` | `path` without its slashes | the last segment of the page's path | `urlId` | `link_rewrite` | `urlPart` |
| `title` | `title` | `name` | `name` | `name` | `name` | `title` | `name` | `name` |
| `vendor` | `vendor` | brand names | | `brand.name` | `brand` names | | `manufacturer_name` | `brand` |
| `product_type` | `product_type` | | | | | |  | `productType` |
| `categories` | | category names | category names | category names | `category` | `categories` | `category_name` | category names (`--collections`) |
| `options` | option names, such as `Color, Size` | names of the attributes that define variations | `configurable_options` labels (the attribute code for an option without one) | `displayName` of the `productOptions` that define variants | the `variesBy` properties of a `ProductGroup`, such as `size` | `structuredContent.variantOptionOrdering`, else the variants' `attributes` names |  | `options` titles |
| `created_at`, `updated_at`, `published_at` | yes | | | `created_at` (`createdAt.utc`) | | `addedOn`, `updatedOn`, `publishOn`, in UTC |  | `creationDate`, `lastUpdated`, in UTC |
| `description` | `body_html` as plain text | `description` as plain text | `description.html` as plain text | `description` as plain text | `description` as plain text | `body` as plain text, else `excerpt` |  | `description` as plain text |
| `short_description` | | as plain text | `short_description.html` as plain text | | | | `description_short` as plain text | |
| `html_url` | the product or collection page | `permalink` | `html_url` | `html_url` | `html_url` | `html_url` | `html_url` | `html_url` |
| `image_url` | the first image | the first image | the first `media_gallery` image by position, not disabled | the default image, else the first | the first `image` | the first `items` image, else `assetUrl` | the widest `cover` size, else `cover.large` | the first photo `media` |
| `products_count` | collections only | | | | | |  | |
| `currency` | | `currency_code` | the minimum final price's `currency` | the price range's `currencyCode` | the currency of the row's `price`: its offers' `priceCurrency`, else the product's (a variant that takes the product's price takes its currency too) | the first variant's `priceMoney.currency` | the homepage's currency | `currency` |
| `min_price`, `max_price` | the lowest and highest variant price (products only) | the price range | the minimum and maximum final price | `priceRange` (else `price`) | the lowest and highest offer price, across variants (an `AggregateOffer`'s `lowPrice` and `highPrice`); blank when they're in more than one currency | the lowest and highest variant price (the sale price when `onSale`) | `price_amount` | the lowest and highest `productItems` price, else the product's |
| `on_sale`, `is_purchasable` | | yes (a variation's own, when its record has them) | | `is_purchasable` (the variant's) | | `on_sale`: any variant's `onSale` | `on_sale`: `has_discount` | |
| `average_rating`, `review_count` | | yes; for items from product pages, as for generic | | `summationOfRatings / numberOfReviews`, to 2 decimals (blank without reviews), and `numberOfReviews` | the `aggregateRating`'s `ratingValue`, out of 5 (one on another `bestRating` scale is converted), and its `reviewCount` or `ratingCount` | |  | |
| `variant_count` | variants | variations | `variants` | `variants` | `hasVariant` entries with `offers` or a `sku`, or the offers in a list of offers | `structuredContent.variants` | `main_variants` | `productItems` |
| `variant_id` | the variant's ID | the variation's ID | the variant product's `uid` | the variant's `entityId` | the variant's `productID`, `sku` or `@id`; an offer's `sku`, `@id` or `url` | the variant's `id` | the variant's `id_product_attribute` | the entry's `id` |
| `variant_title` | such as `Red / S` | the variation's attribute values, such as `Red / S` | the variant's option labels, such as `Red / S` | the variant's option values, such as `Red / S` | the variant's `variesBy` values, such as `Red / S`, else its `name`; an offer's `name` | the variant's `attributes` values, such as `Red / S` | the variant's `name`, such as `Red` | the entry's option values, such as `Red / S` |
| `gtin`, `mpn` | | for items from product pages only, as for generic | blank: only store-defined custom attributes hold them | the variant's `gtin` (else its `upc`) and `mpn`, else the product's | the variant's (or its offer's) `gtin`, `gtin13`, `gtin12`, `gtin14` or `gtin8` and `mpn`, else the product's (or its offer's; an offer's row doesn't take another offer's) | |  | |
| `option1`-`option3` | the variant's option values | the variation's attribute values, in the product's attribute order | the variant's option labels, in `configurable_options` order | the variant's option values, in `productOptions` order | the variant's `variesBy` values, in `variesBy` order | the variant's `attributes` values, in `options` order | `option1`: the variant's `name` | the entry's option values, in `options` order |
| `price` | the variant's price | `price` | the final price (the variant's, else the product's minimum) | `prices.price` (the variant's, else the product's) | the lowest offer price (the variant's or offer's, else the product's) | `salePriceMoney.value` when `onSale`, else `priceMoney.value` | `price_amount` (the product's, on every variant row) | `discountedPrice` when below `price`, else `price` (the entry's, else the product's) |
| `compare_at_price` | the variant's `compare_at_price` | `regular_price`, only when `price` is below it | the regular price, only when `price` is below it | the first of `basePrice` and `retailPrice` (MSRP) that `price` is below | a `ListPrice` or `StrikethroughPrice`, only when `price` is below it | `priceMoney.value`, only when `price` is below it | `regular_price_amount`, only when `has_discount` and `price` is below it | the higher of `comparePrice` and, while `discountedPrice` is below it, the regular `price`, only when above the selling price |
| `available` | the variant's `available` | `is_in_stock` | `stock_status` is `IN_STOCK` | `inventory.isInStock` | `availability` isn't `OutOfStock`, `SoldOut` or `Discontinued` (an `AggregateOffer` without one has an in-stock offer's among its `offers`, if any) | `unlimited`, or `qtyInStock` above 0 |  | `inventory.status` is `in_stock`, else `inventory.quantity` above 0, else `isInStock` |
| `grams`, `requires_shipping`, `taxable`, `variant_position` | the variant's | | | | | |  | |
| `variant_image_url` | the variant's | | the variant product's `image.url` | the variant's `defaultImage.urlOriginal` | the variant's first `image` | the variant's `mainImage.assetUrl` |  | |
| `url` | the scraped JSON document | | | | | |  | |
| `source` | | `store_api`, or `product_page` for the partial items read from product pages | | | `product_page` on Squarespace items read from product pages (by default, or in an `--ignore-robots` run, for products its collections didn't give) and on PrestaShop, Wix and Shopify items read from product pages | `format_json` | `category_listing` | `catalog_api` |
| `image_paths` | with `--images`: the downloaded files | with `--images`: the downloaded files | with `--images`: the downloaded files | with `--images`: the downloaded files | with `--images`: the downloaded files | with `--images`: the downloaded files | with `--images`: the downloaded files | with `--images`: the downloaded files |

- **Prices** are decimal amounts, with WooCommerce's minor units converted. JSON-LD prices written with a currency symbol or separators are read: of a dot and a comma, the last is the decimal point (`1.234,56`, `1,299.00`), and a lone comma is decimal (`19,99`) unless three digits follow it (`1,299`). A price that can't be read is left blank. `min_price` and `max_price` are the product's price range on each of its rows. In JSON, prices are strings.
- **Mixed currencies:** a generic product whose own offers and its variants' offers have amounts in more than one currency (compared ignoring case, so `usd` and `USD` are one) has blank `min_price` and `max_price`, since no one range spans them; a currency named with no amount doesn't count. Each row's `price` and `currency` still describe its own offers, or the product's when it has no price, so a row can have a `currency` while its `min_price` and `max_price` are blank. A row whose own offers mix currencies has a blank `price`, `compare_at_price` and `currency`. WooCommerce items read from product pages are blanked the same way (see [Items from product pages](#items-from-product-pages)).
- **WooCommerce variation rows** have the variation's own `sku`, `price`, `compare_at_price` and `available`, and its own `on_sale` and `is_purchasable` (including `false`). If the variation listing failed, they're the product's (see `stop_note`).
- **Magento variant rows** have the variant's own `sku`, `price`, `compare_at_price` and `available`. A product without `variants` gets one row with its own.
- **Shopify items read from product pages** (a headless store's) get the generic rows below, with `platform` `shopify` and `source` `product_page`.
- **BigCommerce variant rows** have the variant's own `sku`, `price`, `compare_at_price`, `available` and `is_purchasable`; a variant without its own price has the product's. A product without variant edges gets one row with its own `sku`, price and stock.
- **Generic variant rows:** a `ProductGroup` gets a row per `hasVariant` Product, with the variant's own `sku`, `price`, `currency` and `available`; a variant without a price keeps the product's price and currency. Entries with neither `offers` nor a `sku`, which some stores use to link the product's other colours, get no row. A Product with a list of offers gets a row per offer, with each offer's `sku`, `price`, `currency` (else the product's) and `available`. A single `Offer` or an `AggregateOffer` gives one row.
- **Squarespace variant rows:** a `format_json` item gets a row per `structuredContent.variants` entry, with the variant's own `sku`, `price`, `compare_at_price` (the regular price while it is on sale), `available` and image. A product with no variants, such as a digital product, gets one row, priced from `structuredContent` when it has a `priceMoney` there (`variant_count` 1, no `variant_id` or `sku`), else unpriced (`variant_count` 0). Squarespace items read from product pages get the generic rows above, with `platform` `squarespace` and `source` `product_page`.
- **PrestaShop variant rows:** a `category_listing` item gets a row per `main_variants` entry, with the variant's `id_product_attribute` and `name` and the product's `sku` and price, since the listing gives variants no price, SKU or stock of their own; `available` is blank. A product without `main_variants` gets one row. PrestaShop items read from product pages get the generic rows above, with `platform` `prestashop` and `source` `product_page`.
- **Wix variant rows:** a `catalog_api` item gets a row per `productItems` entry, with its option values decoded through the product's `options`, and the entry's own `sku`, `price`, `compare_at_price` and `available`; an entry without a price has the product's. A product without `productItems` gets one row with its own `sku`, price and stock. Wix items read from product pages get the generic rows above, with `platform` `wix` and `source` `product_page`.
- **`gtin` and `mpn`** come from BigCommerce's own fields and from schema.org data. Shopify's `products.json` has no barcodes, WooCommerce's Store API, Squarespace's `?format=json`, PrestaShop's category listings and Wix's catalog API have no GTINs or MPNs, and Magento's storefront GraphQL has them only as custom attributes each store defines and names, which aren't read, so they're blank on those rows (WooCommerce, Squarespace, PrestaShop, Wix and Shopify items read from product pages have their JSON-LD's).
- **Left out:** WooCommerce's `type` (`simple`, `variable`, ...) and descriptive attributes are only in the native schema. So are Magento's `__typename` and option `value_index` codes, BigCommerce's `availabilityV2`, `salePrice` and option `entityId`s, Wix's `ribbon`, `isVisible` and variant `weight`, and JSON-LD properties without a column (`color`, `weight`, ...). Without `--images`, the `image_paths` column is left out; with it, the column lists the downloaded files, relative to the images directory.
- **JSON-LD text:** pages often escape their JSON-LD text, sometimes twice (`&amp;amp;`), so `title`, `vendor`, `categories`, `description` and the variant titles are unescaped until they stop changing; names are put on one line.
- **Values:** booleans are `true`/`false` in JSON, CSV and unified XML. In CSV and XML, an empty cell means no value.
- **Old CSV files:** appending to a CSV written by 0.3.0 or earlier, which had a column per item field, is refused; start a new file.

## Excel output

`--format xlsx` (with the [`excel` extra](install.md#excel-support) installed) writes the unified schema's rows to an Excel workbook, every platform in one sheet. It avoids the CSV's problems in Excel:

- Text is UTF-8-safe and never evaluated as a formula.
- Prices, counts and ratings are numbers, and booleans are `TRUE`/`FALSE`.
- `created_at`, `updated_at` and `published_at` are dates in UTC (Excel has no time zones).
- IDs, `gtin` and `mpn` stay text, since Excel would show them in scientific notation and drop a GTIN's leading zero.
- The header row is frozen and has filters.
- Text longer than Excel's cell limit (32,767 characters) is cut, with a warning in the log.
- Past Excel's 1,048,576 rows, items continue on a new sheet (`items 2`, ...), keeping a product's variant rows together.

The file is written when the run ends, including after Ctrl-C (the CLI ignores Ctrl-C while it writes). So a killed process leaves no usable file, and there is no `append`. If building the workbook fails, the partial file is removed. During the run, rows are kept in a temporary folder next to the output file (`products.xlsx.tmp-…`), which needs disk space for roughly the uncompressed data. It is deleted at the end, but a killed process leaves it behind, and it can be deleted.

For long runs, write JSONL and convert it afterwards:

```python
import json
import shopify_spy as spy

with open("products.jsonl", encoding="utf-8") as f:
    spy.write_items((json.loads(line) for line in f), "products.xlsx")
```

## Working with the output

**With jq:**

```bash
# Shopify: extract product titles
cat output/data/*.jsonl | jq 'select(.product) | .product.title'

# WooCommerce: extract product names and prices
cat output/data/*.jsonl | jq 'select(.prices) | {name: .name, price: .prices.price, currency: .prices.currency_code}'

# Magento: extract product names, SKUs and prices
cat output/data/*.jsonl | jq 'select(.platform == "magento") | {name, sku, price: .price_range.minimum_price.final_price.value}'

# BigCommerce: extract product names, SKUs and prices
cat output/data/*.jsonl | jq 'select(.platform == "bigcommerce") | {name, sku, price: .prices.price.value}'

# Generic: extract product names, pages and offers
cat output/data/*.jsonl | jq 'select(.platform == "generic") | {name, html_url, offers}'

# Squarespace (--ignore-robots): each variant's SKU, price and stock
cat output/data/*.jsonl | jq 'select(.source == "format_json") | {title, variant: .structuredContent.variants[] | {sku, price: .priceMoney.value, unlimited, qtyInStock}}'

# PrestaShop: product names, prices and currency from the category listings
cat output/data/*.jsonl | jq 'select(.source == "category_listing") | {name, price: .price_amount, currency}'

# Wix: each variant's SKU, price and stock
cat output/data/*.jsonl | jq 'select(.source == "catalog_api") | {name, variant: .productItems[] | {sku, price, inventory}}'

# Unified schema (--schema unified): the same fields on every platform, a line per variant
cat output/data/*.jsonl | jq -r '[.platform, .title, .variant_title, .price] | @tsv'
```

**With DuckDB**, which reads JSONL and CSV directly. Each run writes a new timestamped file, so a glob over `output/data/` queries every run at once, such as each variant's price over time. Point a query at one store's or one named job's files, of one shape: a JSONL query that reads `product` fails if the glob also matches WooCommerce, Magento, BigCommerce, generic, Squarespace, PrestaShop, Wix or unified files, or files whose `auto` run detected another platform. A one-store glob such as `allbirds-com_*.jsonl` misses that store's items from multi-store runs (`allbirds-com+N_…`), so a recurring multi-store job should set `--name`.

```bash
# Native JSONL from one Shopify store's runs
duckdb -c "select regexp_extract(filename, '\d{4}-\d\d-\d\dT[\d-]+', 0) as run, v.id, v.price
           from (select filename, unnest(product.variants) as v
                 from read_json('output/data/allbirds-com_*.jsonl', filename=true))
           order by v.id, run"

# Native JSONL from a named job: spy scrape --platform shopify --name shopify-weekly ...
duckdb -c "select count(distinct product.id) as products from read_json('output/data/shopify-weekly_*.jsonl')"

# Unified CSV from any platform
duckdb -c "select platform, store, count(*) as variants, min(price), max(price)
           from read_csv('output/data/*.csv', union_by_name=true)
           group by all"
```

**With Python:**

```python
import json

with open("output/data/allbirds-com_2024-01-15T10-30-00+00-00.jsonl", encoding="utf-8") as f:
    for line in f:
        item = json.loads(line)
        if "product" in item:  # Shopify, except a headless store's product pages
            print(item["product"]["title"])
        # print(item["name"])  # WooCommerce, Magento, BigCommerce, PrestaShop, Wix, generic or Squarespace product pages
```

**With pandas:**

```python
import glob
import pandas as pd

# Native JSONL: one item per row
df = pd.read_json("output/data/allbirds-com_2024-01-15T10-30-00+00-00.jsonl", lines=True)
products = pd.json_normalize(df.loc[df["platform"] == "shopify", "product"])  # Shopify

# Unified CSV: a row per variant, every run in one frame
runs = sorted(glob.glob("output/data/*.csv"))
df = pd.concat((pd.read_csv(f).assign(run=f) for f in runs), ignore_index=True)
df.groupby(["platform", "store"])["price"].agg(["count", "min", "max"])
```

**With polars:**

```python
import polars as pl

df = pl.read_ndjson("output/data/allbirds-com_2024-01-15T10-30-00+00-00.jsonl")  # native
rows = pl.read_csv("output/data/allbirds-com_2024-01-15T10-30-00+00-00.csv")  # unified
```

To filter or reshape items while they're scraped, rather than after, write a script against the [library](library.md).
