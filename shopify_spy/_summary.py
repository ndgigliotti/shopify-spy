"""``summarize()``: the same handful of fields from any item, without changing it.

Provisional API. Each platform's items have their own shape (Shopify wraps the
payload in "product"/"collection"; WooCommerce is flat, with prices in minor units;
Magento is flat, with prices in ``price_range``; BigCommerce is a GraphQL node, with
prices in ``prices``; a generic item is the page's schema.org node, with prices in
``offers``; Squarespace is a ``?format=json`` record, with prices in
``structuredContent.variants``, or on ``structuredContent`` for a product without
variants, or a schema.org node; PrestaShop is a category listing entry, with its
price in ``price_amount``, or a schema.org node; Wix is a catalog API product, with
prices on it and on its ``productItems``, or a schema.org node); this reads any of
them.
"""

from __future__ import annotations

import dataclasses
import html
import logging
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, TypeGuard

from shopify_spy import _jsonld as jsonld
from shopify_spy._bigcommerce import image_list
from shopify_spy._magento import _dig, gallery_urls
from shopify_spy._prestashop import image_urls as prestashop_images
from shopify_spy._squarespace import image_urls as squarespace_images
from shopify_spy._utils import dicts
from shopify_spy._wix import image_urls as wix_images

logger = logging.getLogger("shopify_spy")


@dataclass(frozen=True)
class ItemSummary:
    kind: str  # "product" or "collection"
    # "shopify", "woocommerce", "magento", "bigcommerce", "generic", "squarespace",
    # "prestashop" or "wix"
    platform: str
    id: Any
    title: str | None
    min_price: Decimal | None
    max_price: Decimal | None
    currency: str | None  # None for Shopify, whose products.json has no currency
    html_url: str | None
    store: str | None
    image_urls: list[str] = field(default_factory=list)

    def asdict(self) -> dict[str, Any]:
        """Fields as a plain dict (prices as strings), ready for ``write_items``."""
        data = dataclasses.asdict(self)
        for key in ("min_price", "max_price"):
            if data[key] is not None:
                data[key] = str(data[key])
        return data


def _decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def html_url(item: dict[str, Any], kind: str, handle: Any) -> str | None:
    """A Shopify product or collection page, on the scheme the item was fetched over."""
    store = item.get("store")
    scheme = urllib.parse.urlsplit(item.get("url") or "").scheme or "https"
    return f"{scheme}://{store}/{kind}s/{handle}" if store and handle else None


def woo_money(prices: dict[str, Any]) -> Callable[[Any], Decimal | None]:
    """Converts a Store API amount, in minor units, to a Decimal."""
    minor = _decimal(prices.get("currency_minor_unit") or 0)
    if minor is None or not minor.is_finite() or minor != minor.to_integral_value() or minor < 0:
        logger.warning(
            "Unreadable currency_minor_unit %r; prices are left in minor units",
            prices.get("currency_minor_unit"),
        )
        minor = Decimal(0)
    unit = Decimal(10) ** int(minor)

    def money(value: Any) -> Decimal | None:
        amount = _decimal(value)
        if amount is None:
            return None
        try:
            # Keep the currency's decimals: 1990 cents is 19.90, not 19.9
            return (amount / unit).quantize(1 / unit)
        except InvalidOperation:  # infinite, or too many digits to round
            return amount / unit

    return money


def _images(item: dict[str, Any], payload: dict[str, Any]) -> list[str]:
    # image_urls is only filled when images are downloaded; fall back to the payload
    urls = item.get("image_urls") or [
        image.get("src")
        for image in [*(payload.get("images") or []), payload.get("image")]
        if isinstance(image, dict)
    ]
    return list(dict.fromkeys(u for u in urls if isinstance(u, str)))


def is_magento(item: dict[str, Any]) -> bool:
    """Whether ``item`` is a scraped Magento product (``summarize().asdict()`` has a
    ``platform`` but no ``price_range``)."""
    return item.get("platform") == "magento" and isinstance(item.get("price_range"), dict)


def is_bigcommerce(item: dict[str, Any]) -> bool:
    """Whether ``item`` is a scraped BigCommerce product (``summarize().asdict()`` has
    a ``platform`` but no ``entityId``)."""
    return item.get("platform") == "bigcommerce" and "entityId" in item


def is_generic(item: dict[str, Any]) -> bool:
    """Whether ``item`` is a scraped schema.org product, from the ``generic`` platform or
    a Squarespace, PrestaShop, Wix, Magento or Shopify product page
    (``summarize().asdict()`` has a ``platform`` but no ``@type``)."""
    platforms = ("generic", "squarespace", "prestashop", "wix", "magento", "shopify")
    return item.get("platform") in platforms and "@type" in item


def is_prestashop(item: dict[str, Any]) -> bool:
    """Whether ``item`` is a scraped PrestaShop category listing entry
    (``summarize().asdict()`` has a ``platform`` but no ``source``). It keys on
    ``source``, not ``id_product``, so an entry without one never reads as WooCommerce."""
    return item.get("platform") == "prestashop" and item.get("source") == "category_listing"


def is_squarespace(item: dict[str, Any]) -> bool:
    """Whether ``item`` is a scraped Squarespace ``?format=json`` product
    (``summarize().asdict()`` has a ``platform`` but no ``structuredContent``)."""
    return item.get("platform") == "squarespace" and isinstance(item.get("structuredContent"), dict)


def is_wix(item: dict[str, Any]) -> bool:
    """Whether ``item`` is a scraped Wix catalog product (``summarize().asdict()`` has a
    ``platform`` but neither ``productItems`` nor ``urlPart``)."""
    return item.get("platform") == "wix" and ("productItems" in item or "urlPart" in item)


def summarize(item: dict[str, Any]) -> ItemSummary:
    """Summarize a Shopify, WooCommerce, Magento, BigCommerce, generic, Squarespace or
    PrestaShop or Wix item from ``scrape()``."""
    if isinstance(item.get("product"), dict) or isinstance(item.get("collection"), dict):
        return _shopify(item)
    if is_magento(item):
        return _magento(item)
    if is_bigcommerce(item):
        return _bigcommerce(item)
    if is_squarespace(item):
        return _squarespace(item)
    if is_prestashop(item):
        return _prestashop(item)
    if is_wix(item):
        return _wix(item)
    if is_generic(item):
        return _generic(item)
    return _woocommerce(item)


def _shopify(item: dict[str, Any]) -> ItemSummary:
    kind = "product" if isinstance(item.get("product"), dict) else "collection"
    data: dict[str, Any] = item[kind]
    low, high = shopify_price_range(data)
    return ItemSummary(
        kind=kind,
        platform="shopify",
        id=data.get("id"),
        title=data.get("title"),
        min_price=low,
        max_price=high,
        currency=None,
        html_url=html_url(item, kind, data.get("handle")),
        store=item.get("store"),
        image_urls=_images(item, data),
    )


def shopify_price_range(product: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    """The lowest and highest variant price of a Shopify product, or (None, None)."""
    # NaN can't be compared, so min() and max() would raise on it
    prices = [
        p
        for v in dicts(product.get("variants"))
        if (p := _decimal(v.get("price"))) is not None and p.is_finite()
    ]
    return (min(prices), max(prices)) if prices else (None, None)


def _woocommerce(item: dict[str, Any]) -> ItemSummary:
    prices = item.get("prices") if isinstance(item.get("prices"), dict) else {}
    money = woo_money(prices)
    price_range = prices.get("price_range") if isinstance(prices.get("price_range"), dict) else {}
    price = money(prices.get("price"))
    low = money(price_range.get("min_amount"))
    high = money(price_range.get("max_amount"))
    return ItemSummary(
        kind="product",
        platform="woocommerce",
        id=item.get("id"),
        # The Store API returns names as HTML (17&#8243; for 17″); the item keeps it raw
        title=html.unescape(name) if isinstance(name := item.get("name"), str) else name,
        min_price=low if low is not None else price,
        max_price=high if high is not None else price,
        currency=prices.get("currency_code"),
        html_url=item.get("permalink"),
        store=item.get("store"),
        image_urls=_images(item, item),
    )


def magento_price(
    price_range: Any, bound: str = "minimum_price", kind: str = "final_price"
) -> tuple[Decimal | None, str | None]:
    """The amount and currency at ``price_range[bound][kind]``, or Nones if absent."""
    level = price_range.get(bound) if isinstance(price_range, dict) else None
    money = level.get(kind) if isinstance(level, dict) else None
    if not isinstance(money, dict):
        return None, None
    currency = money.get("currency")
    return _decimal(money.get("value")), currency if isinstance(currency, str) else None


def _magento(item: dict[str, Any]) -> ItemSummary:
    low, currency = magento_price(item.get("price_range"))
    high, high_currency = magento_price(item.get("price_range"), "maximum_price")
    urls = item.get("image_urls") or gallery_urls(item)
    return ItemSummary(
        kind="product",
        platform="magento",
        id=item.get("uid"),
        title=item.get("name"),
        min_price=low,
        max_price=high,
        currency=currency or high_currency,
        html_url=item.get("html_url"),
        store=item.get("store"),
        image_urls=[u for u in urls if isinstance(u, str)],
    )


def generic_prices(item: dict[str, Any]) -> tuple[Decimal | None, Decimal | None, str | None]:
    """The lowest and highest price and the currency across a generic product's
    ``offers`` and its variants' ``offers``, or Nones (all three when the amounts
    are in more than one currency, since no one range spans them)."""
    found = [jsonld.offers(item.get("offers"))]
    found += [jsonld.offers(v.get("offers")) for v in jsonld.variants(item)]
    if jsonld.mixed_currencies(*found):
        return None, None, None
    # An offer set without a price of its own (an AggregateOffer) gives its bounds
    amounts = [a for o in found for a in (o.current or o.bounds)]
    # The amounts' code, else the first named (with no amounts, or unlabelled ones)
    currency = next((c for o in found for c in o.currencies), None) or next(
        (o.currency for o in found if o.currency), None
    )
    if not amounts:
        return None, None, currency
    return min(amounts), max(amounts), currency


def _generic(item: dict[str, Any]) -> ItemSummary:
    low, high, currency = generic_prices(item)
    return ItemSummary(
        kind="product",
        platform=item["platform"],
        id=jsonld.first_text(item, ("productID", "productGroupID", "sku", "@id")),
        title=jsonld.name(item.get("name")),
        min_price=low,
        max_price=high,
        currency=currency,
        html_url=item.get("html_url"),
        store=item.get("store"),
        # Not ``item["image_urls"]``, which is filled only with --images
        image_urls=jsonld.product_image_urls(item, item.get("html_url")),
    )


def bigcommerce_price(prices: Any, *keys: str) -> tuple[Decimal | None, str | None]:
    """The amount and currency of the BigCommerce ``Money`` at ``prices[keys...]``
    (say ``"price"``, or ``"priceRange", "min"``), or Nones if absent."""
    money = _dig(prices, *keys)
    if not isinstance(money, dict):
        return None, None
    currency = money.get("currencyCode")
    return _decimal(money.get("value")), currency if isinstance(currency, str) else None


def _bigcommerce(item: dict[str, Any]) -> ItemSummary:
    prices = item.get("prices")
    price, price_currency = bigcommerce_price(prices, "price")
    low, low_currency = bigcommerce_price(prices, "priceRange", "min")
    high, high_currency = bigcommerce_price(prices, "priceRange", "max")
    urls = item.get("image_urls") or image_list(item)
    return ItemSummary(
        kind="product",
        platform="bigcommerce",
        id=item.get("entityId"),
        title=item.get("name"),
        min_price=low if low is not None else price,
        max_price=high if high is not None else price,
        currency=low_currency or high_currency or price_currency,
        html_url=item.get("html_url"),
        store=item.get("store"),
        image_urls=[u for u in urls if isinstance(u, str)],
    )


def squarespace_variants(item: dict[str, Any]) -> list[dict[str, Any]]:
    """The ``structuredContent.variants`` of a Squarespace record that are dicts; when
    there are none, ``structuredContent`` itself if it has a ``priceMoney``, as one
    implicit variant (a digital product, ``productType`` 2, has no variants and is
    priced on ``structuredContent``)."""
    content = item.get("structuredContent")
    if not isinstance(content, dict):
        return []
    variants = dicts(content.get("variants"))
    if not variants and isinstance(content.get("priceMoney"), dict):
        return [content]
    return variants


def squarespace_price(variant: dict[str, Any]) -> tuple[Decimal | None, Decimal | None, str | None]:
    """A Squarespace variant's selling price (its sale price when ``onSale``), its
    regular price and its currency, or Nones."""
    money = variant.get("priceMoney") if isinstance(variant.get("priceMoney"), dict) else {}
    regular = _decimal(money.get("value"))
    price = regular
    sale = variant.get("salePriceMoney")
    if variant.get("onSale") is True and isinstance(sale, dict):
        sale_price = _decimal(sale.get("value"))
        price = sale_price if sale_price is not None else regular
    currency = money.get("currency")
    return price, regular, currency if isinstance(currency, str) else None


def squarespace_price_range(item: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    """The lowest and highest variant selling price of a Squarespace record, or Nones."""
    prices = [
        p
        for v in squarespace_variants(item)
        if (p := squarespace_price(v)[0]) is not None and p.is_finite()
    ]
    return (min(prices), max(prices)) if prices else (None, None)


def _squarespace(item: dict[str, Any]) -> ItemSummary:
    low, high = squarespace_price_range(item)
    variants = squarespace_variants(item)
    title = item.get("title")
    urls = item.get("image_urls") or squarespace_images(item)
    return ItemSummary(
        kind="product",
        platform="squarespace",
        id=item.get("id"),
        title=title if isinstance(title, str) else None,
        min_price=low,
        max_price=high,
        currency=next((c for v in variants if (c := squarespace_price(v)[2])), None),
        html_url=item.get("html_url"),
        store=item.get("store"),
        image_urls=[u for u in urls if isinstance(u, str)],
    )


def _prestashop(item: dict[str, Any]) -> ItemSummary:
    # A listing entry has one price; its variants carry none of their own
    price = _decimal(item.get("price_amount"))
    title, currency = item.get("name"), item.get("currency")
    urls = item.get("image_urls") or prestashop_images(item)
    return ItemSummary(
        kind="product",
        platform="prestashop",
        id=item.get("id_product"),
        title=title if isinstance(title, str) else None,
        min_price=price,
        max_price=price,
        currency=currency if isinstance(currency, str) else None,
        html_url=item.get("html_url"),
        store=item.get("store"),
        image_urls=[u for u in urls if isinstance(u, str)],
    )


def wix_price(data: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    """A Wix product's or ``productItems`` entry's selling price (``discountedPrice``
    when below ``price``) and its compare-at price, or Nones.

    The compare-at price is the higher of ``comparePrice`` and, while discounted, the
    regular ``price``, when above the selling price.
    """
    price = _decimal(data.get("price"))
    discounted = _decimal(data.get("discountedPrice"))
    compares = [_decimal(data.get("comparePrice"))]
    if _finite(discounted) and (not _finite(price) or discounted < price):
        compares.append(price)
        price = discounted
    above = [c for c in compares if _finite(price) and _finite(c) and c > price]
    return price, max(above, default=None)


def _finite(value: Decimal | None) -> TypeGuard[Decimal]:
    return value is not None and value.is_finite()


def wix_price_range(item: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    """The lowest and highest selling price across a Wix product's ``productItems``,
    else the product's own, or Nones."""
    prices = [p for e in dicts(item.get("productItems")) if _finite(p := wix_price(e)[0])]
    if not prices and _finite(own := wix_price(item)[0]):
        prices = [own]
    return (min(prices), max(prices)) if prices else (None, None)


def _wix(item: dict[str, Any]) -> ItemSummary:
    low, high = wix_price_range(item)
    name, currency = item.get("name"), item.get("currency")
    urls = item.get("image_urls") or wix_images(item)
    return ItemSummary(
        kind="product",
        platform="wix",
        id=item.get("id"),
        title=name if isinstance(name, str) else None,
        min_price=low,
        max_price=high,
        currency=currency if isinstance(currency, str) else None,
        html_url=item.get("html_url"),
        store=item.get("store"),
        image_urls=[u for u in urls if isinstance(u, str)],
    )
