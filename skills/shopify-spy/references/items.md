# Item shapes

Native items (the default for JSONL, JSON and XML, and what `spy.scrape()`
yields) keep each platform's own shape, plus a few added fields. Every item has
`platform` (the adapter that read it, never `auto`), `store` (the host) and
`image_urls` (empty unless images were requested). Branch on `.platform`
before reading anything else, since one `auto` run can mix platforms. When a
task spans platforms, the unified rows or `spy.summarize()` are usually easier
than the native paths below.

## Shopify

Products from `/products.json`, wrapped in `product`; with `--collections`,
collection items have `collection` in its place.

- `.product.title`, `.product.handle`, `.product.vendor`, `.product.product_type`,
  `.product.tags`, `.product.body_html`, `.product.created_at`
- `.product.variants[]`: `.id`, `.title`, `.sku`, `.price` (decimal string),
  `.compare_at_price`, `.available`, `.option1` to `.option3`, `.grams`
- `.product.options[].name`, `.product.images[].src`
- `.url` is the scraped `.json` document; there is no currency field.
- `.collection.title`, `.collection.handle`, `.collection.products_count`

- `.source` is `product_page` on a headless store's items read from product
  pages, because its product `.json` URLs answered 404 or 410: the generic shape
  with `"platform": "shopify"`, and no `.product`.

```bash
jq 'select(.product) | {title: .product.title, prices: [.product.variants[].price]}'
```

## WooCommerce

Flat Store API records.

- `.id`, `.name`, `.slug`, `.permalink`, `.sku`, `.is_in_stock`, `.on_sale`
- `.prices.price`, `.prices.regular_price`, `.prices.sale_price`: strings in
  minor units; divide by `10^.prices.currency_minor_unit` (`"5200"` with `2`
  is 52.00). `.prices.currency_code` is the currency.
- `.categories[].name`, `.tags[].name`, `.images[].src`, `.average_rating`
- `.variations[]`: each variation's own record (`.prices`, `.sku`,
  `.is_in_stock`, `.attributes`)
- `.source` is `product_page` for partial items read from product pages when
  the Store API was unavailable: those have no categories or tags, and keep
  the page's schema.org data in `.json_ld`.

```bash
jq 'select(.platform == "woocommerce") | {name, price: ((.prices.price | tonumber) / pow(10; .prices.currency_minor_unit)), currency: .prices.currency_code}'
```

## Magento

Products from the storefront GraphQL `products` query, catalog-visible
products first, then any search-only ones the search listing adds.

- `.uid`, `.sku`, `.name`, `.url_key`, `.stock_status` (`IN_STOCK` or
  `OUT_OF_STOCK`; missing on a store without Magento's inventory GraphQL
  module), `.html_url`, `.categories[].name`
- `.price_range.minimum_price.final_price.value` and `.currency`; also
  `.regular_price` and `.maximum_price`. Prices are numbers in the default
  store view's currency.
- `.media_gallery[].url`, `.description.html`, `.short_description.html`
- `.__typename` is `ConfigurableProduct` for products with variants:
  `.configurable_options[].label` and `.variants[].product` (`.sku`,
  `.stock_status`, `.price_range`), with `.variants[].attributes[].label`

When the GraphQL query can't be used, items come from product pages instead:
the generic shape with `"platform": "magento"` and `"source": "product_page"`.

```bash
jq 'select(.platform == "magento") | {name, sku, price: .price_range.minimum_price.final_price.value}'
```

## BigCommerce

Product nodes from the Storefront GraphQL `site.products` query; lists are
GraphQL connections (`.edges[].node`).

- `.entityId`, `.sku`, `.name`, `.path`, `.html_url`, `.brand.name`, `.gtin`, `.mpn`
- `.prices.price.value` and `.prices.price.currencyCode`; also `.basePrice`,
  `.salePrice`, `.retailPrice` and `.priceRange.min` / `.priceRange.max`
- `.inventory.isInStock`, `.images.edges[].node.urlOriginal`
- `.variants.edges[].node`: `.entityId`, `.sku`, `.prices`, `.inventory`,
  `.isPurchasable`, `.options`

```bash
jq 'select(.platform == "bigcommerce") | {name, sku, price: .prices.price.value, variants: [.variants.edges[].node.sku]}'
```

## Generic

The schema.org `Product` or `ProductGroup` node from one product page's
JSON-LD or microdata, as the page wrote it, plus `.html_url` (the page).

- `."@type"`, `.name`, `.sku`, `.brand.name` (or a plain string), `.category`,
  `.description`, `.image` (a string or a list)
- `.offers`: one `Offer` (`.price`, `.priceCurrency`, `.availability`), an
  `AggregateOffer` (`.lowPrice`, `.highPrice`) or a list of offers. Prices are
  strings or numbers as written.
- `.hasVariant[]` on a `ProductGroup`: Products with their own `.sku` and
  `.offers`. Many stores publish a single offer, so variants are often missing.

Each item's offers carry their own currency, and one store can return several
currencies (regional sections in its sitemap); filter on it.

```bash
jq 'select(.platform == "generic") | {name, html_url, offers}'
```

## Squarespace

The shape depends on `.source`.

- `product_page` (the default, robots.txt obeyed): the same schema.org node as
  a Generic item, with `platform` `squarespace`.
- `format_json` (only with `--ignore-robots`, which needs the user's go-ahead):
  the collection record. `.title`, `.urlId`, `.fullUrl`, `.html_url`, `.tags`,
  `.categories`, and `.structuredContent.variants[]` with `.sku`,
  `.attributes`, `.priceMoney.value` and `.priceMoney.currency` (decimal
  strings), `.salePriceMoney.value` (counts only when `.onSale`),
  `.qtyInStock` and `.unlimited`.

```bash
jq 'select(.platform == "squarespace") | {source, name: (.name // .title), html_url}'
```

## PrestaShop

The shape depends on `.source`.

- `category_listing`: the product entry from a category's listing JSON.
  `.id_product`, `.name`, `.reference`, `.price_amount` and
  `.regular_price_amount` (numbers), `.currency` (from the homepage, or null),
  `.category_name` (the product's default category), `.manufacturer_name`,
  `.description_short` (HTML), and `.main_variants[]` (color or texture
  combinations, without prices or stock). No stock, GTINs or ratings.
- `product_page` (when no listing answers JSON): the same schema.org node as a
  Generic item, with `platform` `prestashop`.

```bash
jq 'select(.platform == "prestashop") | {source, name, price_amount, currency, html_url}'
```

## Wix

The shape depends on `.source`.

- `catalog_api` (the default): the product from the Wix Stores catalog API.
  `.id`, `.name`, `.urlPart`, `.pageUrl`, `.sku`, `.brand`, `.description`
  (HTML), `.isInStock`, `.media`, `.options`, `.categoryIds`, and with
  `--collections` `.categories` (names). `.price`, `.discountedPrice` (the
  selling price when below `.price`) and `.comparePrice` (0 when unset) are
  numbers in `.currency`, the site's default currency.
- `.productItems[]`: each variant's `.sku`, `.price`, `.inventory.status`
  (`in_stock`, `out_of_stock`) and `.optionsSelections` (ids into the
  product's `.options[].selections`).
- `product_page` (when the catalog API failed or listed nothing): the same
  schema.org node as a Generic item, with `platform` `wix`.

```bash
jq 'select(.platform == "wix") | {source, name, sku, price: (.discountedPrice // .price), currency}'
```

## Unified schema

`--schema unified`, `--format csv`, `--format xlsx` or `schema="unified"` give
one row per variant (a product without variants still gets one row), with the
same flat columns on every platform; a column a platform lacks is blank.
Prices are decimals, WooCommerce's minor units already converted.

- What and where: `platform`, `kind`, `store`, `source`, `html_url`, `url`
- Product: `id`, `handle`, `title`, `vendor`, `product_type`, `categories`,
  `tags`, `options`, `description`, `short_description`, `created_at`,
  `updated_at`, `published_at`
- Product prices: `currency`, `min_price`, `max_price`, `on_sale`,
  `average_rating`, `review_count`
- Variant: `variant_id`, `variant_title`, `variant_count`, `sku`, `gtin`, `mpn`,
  `option1`, `option2`, `option3`, `price`, `compare_at_price`, `available`,
  `is_purchasable`, `grams`, `requires_shipping`, `taxable`, `variant_position`
- Images: `image_url`, `image_count`, `variant_image_url`, `image_paths`
  (with images on)
- Collections: `products_count`

`currency` is blank on Shopify rows. `min_price` and `max_price` repeat the
product's range on each of its rows. `compare_at_price` is set only when
`price` is below it.

```bash
jq -r 'select(.available) | [.store, .title, .variant_title, .sku, .price, .currency] | @tsv'
```

More: [Output](https://github.com/ndgigliotti/shopify-spy/blob/v0.8.1/docs/output.md#unified-schema),
which also covers each platform's native fields.
