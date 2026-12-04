"""Documented item shapes. Items are plain dicts; these TypedDicts describe them."""

from typing import Any, Literal, NotRequired, TypedDict


class ScrapedImage(TypedDict):
    url: str
    path: str  # relative to images_dir, e.g. "full/<sha1>.jpg"
    checksum: str  # md5 of the file
    status: str  # "downloaded" or "uptodate"


class ShopifyProductItem(TypedDict):
    """A Shopify product. ``url`` points at the product's ``.json`` document.

    A headless store whose product ``.json`` URLs answer 404 while its product pages
    answer gives ``GenericProductItem`` instead, with ``platform="shopify"`` and
    ``source="product_page"``.
    """

    product: dict[str, Any]  # the full Shopify product payload
    url: str
    store: str  # host
    platform: Literal["shopify"]
    image_urls: list[str]  # empty unless images are enabled
    scraped_images: NotRequired[list[ScrapedImage]]  # only when images are enabled


class ShopifyCollectionItem(TypedDict):
    collection: dict[str, Any]
    url: str
    store: str
    platform: Literal["shopify"]
    image_urls: list[str]
    scraped_images: NotRequired[list[ScrapedImage]]


class WooCommerceProductItem(TypedDict, total=False):
    """A WooCommerce Store API product: the API's fields plus ``store``, ``platform``
    and ``image_urls`` (and ``scraped_images`` with images enabled). Prices are strings
    in minor units (see ``prices.currency_minor_unit``). There is no ``url`` key.

    Each ``variations`` entry is the variation's own Store API record (``prices``,
    ``sku``, ``is_in_stock``, ...) with the listing's ``attributes``; only ``id`` and
    ``attributes`` if the store refused the variation listing.

    When the Store API is unavailable, items come from product pages instead:
    ``source`` is ``"product_page"``, only the fields schema.org JSON-LD carries are
    set (plus ``attributes`` and ``variations`` from a variable product's variation
    form), and ``json_ld`` holds the page's Product object."""

    id: int
    name: str
    permalink: str
    prices: dict[str, Any]
    images: list[dict[str, Any]]
    variations: list[dict[str, Any]]
    store: str
    platform: Literal["woocommerce"]
    image_urls: list[str]
    scraped_images: list[ScrapedImage]
    source: str  # only on fallback items: "product_page"
    json_ld: dict[str, Any]  # only on fallback items


class MagentoProductItem(TypedDict, total=False):
    """A Magento product from the storefront GraphQL ``products`` query: its fields
    as the query returns them, plus ``store``, ``platform``, ``html_url`` and
    ``image_urls`` (and ``scraped_images`` with images enabled). Prices are numbers
    in the default store view's currency. There is no ``url`` key.

    ``html_url`` is the product page, ``<scheme>://<host>/<url_key><url_suffix>``, or
    None without a ``url_key``. ``image_urls`` lists the ``media_gallery`` URLs that
    aren't disabled, ordered by ``position``. A ``ConfigurableProduct`` also has
    ``configurable_options`` and ``variants``, each with the variant's
    ``attributes`` and its own ``product`` (``uid``, ``sku``, ``stock_status``,
    ``image``, ``price_range``). ``stock_status`` is absent, on the product and its
    variants, on a store without Magento's inventory GraphQL module.

    Products read from product pages, when the GraphQL query can't be used, are
    ``GenericProductItem``s with ``platform="magento"`` and ``source="product_page"``."""

    uid: str
    sku: str
    name: str
    url_key: str
    url_suffix: str
    price_range: dict[str, Any]
    media_gallery: list[dict[str, Any]]
    variants: list[dict[str, Any]]
    store: str
    platform: Literal["magento"]
    html_url: str | None
    image_urls: list[str]
    scraped_images: list[ScrapedImage]


class BigCommerceProductItem(TypedDict, total=False):
    """A BigCommerce product from the Storefront GraphQL ``site.products`` query: the
    GraphQL ``node`` as returned, with its ``edges``/``node`` connections, plus
    ``store``, ``platform``, ``html_url`` and ``image_urls`` (and ``scraped_images``
    with images enabled). Prices are ``Money`` objects (``value``, ``currencyCode``) in
    the store's default currency. There is no ``url`` key.

    ``html_url`` is the product page, ``<scheme>://<host><path>``, or None without a
    ``path``. ``image_urls`` lists the ``images`` ``urlOriginal`` values, the default
    image first. ``variants`` holds every variant (up to 2,500), each with its own
    ``sku``, ``gtin``, ``mpn``, ``upc``, ``prices``, ``inventory``, ``defaultImage``
    and option values."""

    entityId: int
    sku: str
    name: str
    path: str
    prices: dict[str, Any]
    images: dict[str, Any]
    variants: dict[str, Any]
    store: str
    platform: Literal["bigcommerce"]
    html_url: str | None
    image_urls: list[str]
    scraped_images: list[ScrapedImage]


GenericProductItem = TypedDict(
    "GenericProductItem",
    {
        "@context": Any,
        "@type": str | list[str],
        "name": str,
        "sku": str,
        "offers": Any,
        "image": Any,
        "brand": Any,
        "hasVariant": list[dict[str, Any]],
        "store": str,
        "platform": Literal["generic", "squarespace", "prestashop", "wix", "magento", "shopify"],
        "html_url": str,
        "image_urls": list[str],
        "scraped_images": list[ScrapedImage],
        "source": Literal["product_page"],
    },
    total=False,
)
# The functional form, since keys like "@type" aren't identifiers, can't take a docstring
GenericProductItem.__doc__ = """A schema.org ``Product`` or ``ProductGroup`` node from a product
page's JSON-LD, as found but with its ``{"@id": ...}`` references to the page's
other nodes resolved (only the common properties are listed), plus ``store``,
``platform``, ``html_url`` and ``image_urls`` (and ``scraped_images`` with images
enabled). schema.org has none of those four properties, so they can't collide.

The ``squarespace`` platform gives this shape too when it reads product pages (with
robots.txt obeyed, or when no ``?format=json`` collection gave a product), with
``platform="squarespace"`` and ``source="product_page"``, and so does the ``wix``
platform when its catalog API fails, with ``platform="wix"``; ``generic`` items have
no ``source``. The ``prestashop`` platform gives it when no category listing gave a
product, or the sitemap uses custom routes, with ``platform="prestashop"`` and
``source="product_page"``. The ``magento`` platform gives it when the storefront
GraphQL query can't be used (a 404, a robots.txt rule or a GraphQL error on its first
page), with ``platform="magento"`` and ``source="product_page"``. The ``shopify``
platform gives it for a headless store whose listed product ``.json`` URLs answer
404 or 410 while a product's page answers, with ``platform="shopify"`` and
``source="product_page"``.

``html_url`` is the page the node came from, without its fragment. ``image_urls``
lists ``image`` and then each ``hasVariant`` entry's images not already listed.
A ``ProductGroup`` keeps its ``hasVariant`` Products inside it. Prices are in
``offers``: an Offer, an AggregateOffer or a list of Offers."""


class SquarespaceProductItem(TypedDict, total=False):
    """A Squarespace product record from a collection's ``?format=json`` page, read
    with robots.txt ignored: the record unchanged (only the common fields are listed),
    plus ``store``, ``platform``, ``html_url``, ``image_urls`` and ``source`` (and
    ``scraped_images`` with images enabled). The record format is undocumented.

    Each ``structuredContent.variants`` entry has its ``id``, ``sku``, ``attributes``
    (option name to value), ``onSale``, ``priceMoney`` and ``salePriceMoney``
    (``{"currency", "value"}``, the value a decimal string), ``unlimited``,
    ``qtyInStock`` and ``mainImage``. A digital product (``productType`` 2) has no
    variants; its ``priceMoney``, ``salePriceMoney`` and ``onSale`` are on
    ``structuredContent`` itself. Dates (``addedOn``,
    ``updatedOn``, ``publishOn``) are epoch milliseconds. ``html_url`` is the store
    origin plus ``fullUrl``. ``image_urls`` lists the record's ``items`` images (else
    its ``assetUrl``) and then each variant's ``mainImage`` not already listed.

    Product pages give ``GenericProductItem`` instead, with ``source="product_page"``."""

    id: str
    title: str
    urlId: str
    fullUrl: str
    body: str
    excerpt: str
    tags: list[str]
    categories: list[str]
    addedOn: int
    updatedOn: int
    publishOn: int
    assetUrl: str
    items: list[dict[str, Any]]
    structuredContent: dict[str, Any]
    store: str
    platform: Literal["squarespace"]
    html_url: str | None
    image_urls: list[str]
    scraped_images: list[ScrapedImage]
    source: Literal["format_json"]


class PrestaShopProductItem(TypedDict, total=False):
    """A PrestaShop product from a category's listing JSON (``?page=N&from-xhr``): the
    listing entry without its ``add_to_cart_url`` (nor its ``main_variants`` entries'),
    only the common fields listed, plus ``store``, ``platform``, ``html_url``,
    ``image_urls``, ``currency`` and ``source`` (and ``scraped_images`` with images
    enabled). The entry format is the theme's product presenter, undocumented.

    A product listed in several categories is emitted once, the first time it is
    seen; ``category_name`` is its default category. ``price_amount`` and
    ``regular_price_amount`` are numbers in the store's currency, which the listing
    doesn't name: ``currency`` is the homepage's ``prestashop.currency.iso_code``, or
    None. ``cover`` and each ``images`` entry have ``bySize`` URLs by size name, with
    ``width``; ``image_urls`` lists the widest ``cover`` and then each ``images``
    entry's widest not already listed. ``main_variants`` lists the color or texture
    combinations, each with ``id_product_attribute``, ``name`` and ``url``, without
    prices of their own. ``html_url`` is ``canonical_url``, else ``url``.

    Product pages give ``GenericProductItem`` instead, with ``source="product_page"``."""

    id_product: int | str
    name: str
    link_rewrite: str
    reference: str
    url: str
    canonical_url: str
    price_amount: float | int | str
    regular_price_amount: float | int | str
    has_discount: bool
    discount_type: str | None
    discount_amount: str | None
    discount_percentage: str | None
    category_name: str
    manufacturer_name: str | None
    description_short: str
    cover: dict[str, Any] | None
    labels: dict[str, Any]
    main_variants: list[dict[str, Any]]
    store: str
    platform: Literal["prestashop"]
    html_url: str | None
    image_urls: list[str]
    scraped_images: list[ScrapedImage]
    currency: str | None
    source: Literal["category_listing"]


class WixProductItem(TypedDict, total=False):
    """A Wix Stores product from the storefront GraphQL ``catalog.products`` query:
    the product as returned (only the queried fields), plus ``store``, ``platform``,
    ``html_url``, ``image_urls`` and ``source`` (and ``categories`` with collections,
    ``scraped_images`` with images enabled). The API is undocumented.

    Prices are numbers in the site's default ``currency``: ``discountedPrice`` is the
    selling price when below ``price``, and ``comparePrice`` is 0 when unset.
    ``options`` lists each option's ``selections`` (``id``, ``value``), and each
    ``productItems`` entry (a variant; none on a product without options) names its
    selection ids in ``optionsSelections``, with its own ``sku``, ``price``,
    ``comparePrice`` and ``inventory``. ``inventory`` is ``{"status", "quantity"}``;
    ``"in_stock"`` holds whatever the quantity, often 0 when stock isn't tracked.
    ``media`` entries' ``url`` is a file name on ``static.wixstatic.com/media/``.
    ``creationDate`` and ``lastUpdated`` are epoch milliseconds (``lastUpdated`` 0
    when unset).

    ``html_url`` is ``pageUrl`` resolved against the store, else
    ``/product-page/<urlPart>``. ``image_urls`` lists the photo ``media`` URLs.
    ``categories`` lists the names of the product's ``categoryIds``. Product pages
    give ``GenericProductItem`` instead, with ``source="product_page"``."""

    id: str
    name: str
    description: str
    urlPart: str
    pageUrl: str | None
    sku: str
    brand: str | None
    productType: str
    ribbon: str
    price: float
    comparePrice: float
    discountedPrice: float
    currency: str
    isInStock: bool
    isVisible: bool
    inventory: dict[str, Any]
    media: list[dict[str, Any]]
    options: list[dict[str, Any]]
    productItems: list[dict[str, Any]]
    categoryIds: list[str]
    creationDate: int
    lastUpdated: int
    store: str
    platform: Literal["wix"]
    html_url: str | None
    image_urls: list[str]
    categories: list[str]
    scraped_images: list[ScrapedImage]
    source: Literal["catalog_api"]
