"""PrestaShop: each category's product listing, read as JSON.

PrestaShop 1.7 and 8 serve a category page's listing as JSON when the request asks
for it the way the theme's own paging does (``?page=N&from-xhr`` with ``Accept:
application/json`` and ``X-Requested-With: XMLHttpRequest``). This is the core
faceted-search controller, not a theme feature, and it pages the category's products
(32 per page by default) with ``pagination.pages_count``.

The categories come from the sitemap (robots.txt's, else the sitemap module's
``/1_index_sitemap.xml``, else the well-known paths), in one language: the
homepage's ``prestashop.language.iso_code`` when the store lists it, else the first
listed. The sitemap module writes one ``{shop}_{lang}_{n}_sitemap.xml`` per language,
so only the chosen language's files are read when the index follows that naming.
Without a sitemap, or when the sitemap has no URL of either default shape, the
homepage's category links are paged instead.

A product appears in every category that holds it, so items are deduped by
``id_product`` and each is emitted the first time it is seen. An item is the listing
entry without its cart URLs, plus ``store``, ``platform``, ``html_url``,
``image_urls``, ``currency`` (the homepage's ``prestashop.currency.iso_code``; the
listing has none) and ``source="category_listing"``. A category that fails or
answers without listing JSON makes the store incomplete; one that no longer exists
(404 or 410) doesn't.

When no listing gives a product (PrestaShop 1.6, a theme or module that changes the
controller, robots.txt disallowing it, listings that all fail), or the language lists
no category of the default shape, the listed product pages' schema.org data is read
instead, through ``generic.read_pages``. A store whose sitemap uses custom routes
(neither default shape) has the pages generic would read read that way. Either sets
``products_from`` to "product pages" once the first such item is emitted.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import urllib.parse
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from shopify_spy import _generic as generic
from shopify_spy._fetch import Response
from shopify_spy._session import Emit, RequestFailed, RequestKind, StoreContext
from shopify_spy._utils import canonicalize_url, dicts, hostname
from shopify_spy._woocommerce import GONE, _site

__all__ = [
    "CATEGORY_SHAPE",
    "PRODUCT_SHAPE",
    "PrestaShopError",
    "image_urls",
    "is_category_url",
    "is_product_url",
    "run",
]

logger = logging.getLogger("shopify_spy")

CATEGORY_SHAPE = "/<lang>/<id>-<slug>"
PRODUCT_SHAPE = "/<lang>/<category>/<id>-<slug>.html"
# Detection's homepage is reused when there is one; its 2xx says nothing about the
# catalog, so it isn't a success
HOMEPAGE = RequestKind("homepage", dedupe=False, success=False)
# What the theme's faceted-search script sends; the controller answers HTML without them
LISTING_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
}
# Categories answering without listing JSON (or disallowed) before the store falls
# back to product pages: one odd category shouldn't send a JSON store there
FALLBACK_AFTER = 3
# The sitemap module's file for shop 1, which robots.txt doesn't always name
SITEMAP_PATHS = ("/1_index_sitemap.xml", *generic.SITEMAP_PATHS)
READING_SITEMAPS = "still reading the sitemaps; no category listing requested yet"

_LANGUAGE = re.compile(r"^[a-z]{2}(?:-[a-z]{2})?$")
_CATEGORY_SEGMENT = re.compile(r"^\d+-[^/]+$")
_PRODUCT_SEGMENT = re.compile(r"^\d+-[^/]*\.html$")
_MODULE_SITEMAP = re.compile(r"^\d+_([a-z]{2}(?:-[a-z]{2})?)_\d+_sitemap\.xml$")
_PRESTASHOP_VAR = re.compile(r"\bvar\s+prestashop\s*=\s*")
_CURRENCY = re.compile(r"^[A-Za-z]{3}$")


class PrestaShopError(Exception):
    """Neither the category listings nor the product pages gave a product, or the
    store lists no page to read."""


def _segments(url: str) -> list[str] | None:
    try:
        path = urllib.parse.urlsplit(url).path
    except ValueError:
        return None
    return [s for s in path.split("/") if s]


def _is_category(segments: list[str]) -> bool:
    if not segments or len(segments) > 2 or segments[-1].endswith(".html"):
        return False
    if len(segments) == 2 and not _LANGUAGE.match(segments[0]):
        return False
    return bool(_CATEGORY_SEGMENT.match(segments[-1]))


def _is_product(segments: list[str]) -> bool:
    if not segments or len(segments) > 3 or not _PRODUCT_SEGMENT.match(segments[-1]):
        return False
    return len(segments) < 3 or bool(_LANGUAGE.match(segments[0]))


def is_category_url(url: str) -> bool:
    """Whether ``url`` is a category page of the default route: ``/{id}-{slug}``,
    after an optional language segment."""
    return (segments := _segments(url)) is not None and _is_category(segments)


def is_product_url(url: str) -> bool:
    """Whether ``url`` is a product page of the default route: ``/{id}-{slug}.html``,
    after an optional language segment and an optional category segment."""
    return (segments := _segments(url)) is not None and _is_product(segments)


def choose_sitemaps(sources: list[str], language: str | None) -> list[str]:
    """The sitemaps to read for one language: when some follow the sitemap module's
    ``{shop}_{lang}_{n}_sitemap.xml`` naming, those of ``language`` if any (else of
    the first-named language) and every one named otherwise; else all of them."""
    named = [(source, _module_language(source)) for source in sources]
    languages = [lang for _, lang in named if lang is not None]
    if not languages:
        return sources
    chosen = language if language in languages else languages[0]
    return [source for source, lang in named if lang in (None, chosen)]


def _module_language(source: str) -> str | None:
    try:
        name = urllib.parse.urlsplit(source).path.rsplit("/", 1)[-1]
    except ValueError:
        return None
    match = _MODULE_SITEMAP.match(name)
    return match.group(1) if match else None


@dataclass
class _Pages:
    """A language's listed pages, by kind, in first-seen order."""

    categories: list[str] = field(default_factory=list)
    products: list[str] = field(default_factory=list)
    others: list[str] = field(default_factory=list)
    language: str | None = None  # None when the store has no language segment


def sort_pages(urls: list[str], language: str | None) -> _Pages:
    """Sort ``urls`` into categories, products and other pages of one language.

    The store has language segments only when some category has two segments: on a
    single-language store a product's first segment is its category, which can be
    two letters (``/tv/12-sony.html``). The language is ``language`` when the
    categories use it, else the first category's; pages of the categories' other
    languages are dropped.
    """
    split = [(url, segments) for url in urls if (segments := _segments(url)) is not None]
    languages = _category_languages([segments for _, segments in split])
    pages = _Pages()
    if languages:
        pages.language = language if language in languages else languages[0]
    others = set(languages) - {pages.language}
    for url, segments in split:
        if segments and segments[0] in others:
            continue
        if _is_category(segments):
            pages.categories.append(url)
        elif _is_product(segments):
            pages.products.append(url)
        else:
            pages.others.append(url)
    return pages


def _category_languages(paths: list[list[str]]) -> list[str]:
    """The language segments of the two-segment categories, in first-seen order."""
    languages = [segments[0] for segments in paths if len(segments) == 2 and _is_category(segments)]
    return list(dict.fromkeys(languages))


@dataclass
class _Homepage:
    """What the homepage says: its ``var prestashop`` currency and language, and its
    on-site links."""

    currency: str | None = None
    language: str | None = None
    links: list[str] = field(default_factory=list)


def read_homepage(text: str, url: str) -> _Homepage:
    """The homepage's currency, language and on-site links."""
    homepage = _Homepage(links=_links(text, url))
    data = _prestashop_var(text)
    if data is None:
        return homepage
    currency = data.get("currency")
    code = currency.get("iso_code") if isinstance(currency, dict) else None
    if isinstance(code, str) and _CURRENCY.match(code):
        homepage.currency = code.upper()
    language = data.get("language")
    code = language.get("iso_code") if isinstance(language, dict) else None
    if isinstance(code, str) and _LANGUAGE.match(code.lower()):
        homepage.language = code.lower()
    return homepage


def _prestashop_var(text: str) -> dict[str, Any] | None:
    """The object assigned by the page's ``var prestashop = {...}``, if it parses."""
    if (match := _PRESTASHOP_VAR.search(text)) is None:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(text, match.end())
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.hrefs += [value for name, value in attrs if name == "href" and value]


def _links(text: str, base: str) -> list[str]:
    """The page's on-site ``<a href>`` URLs, without fragments, in order."""
    parser = _LinkParser()
    with contextlib.suppress(AssertionError):  # HTMLParser on badly broken markup
        parser.feed(text)
    site = _site(hostname(base))
    links: list[str] = []
    for href in parser.hrefs:
        try:
            url = urllib.parse.urljoin(base, href.strip()).split("#", 1)[0]
        except ValueError:
            continue
        if url.startswith(("http://", "https://")) and _site(hostname(url)) == site:
            if url not in links:
                links.append(url)
    return links


def listing_url(category: str, page: int) -> str:
    """A category's listing JSON URL for ``page``."""
    separator = "&" if urllib.parse.urlsplit(category).query else "?"
    return f"{category}{separator}page={page}&from-xhr"


def is_listing(data: Any) -> bool:
    """Whether a response's JSON is a category listing."""
    return (
        isinstance(data, dict)
        and isinstance(data.get("products"), list)
        and isinstance(data.get("pagination"), dict)
    )


def image_urls(entry: dict[str, Any]) -> list[str]:
    """The entry's ``cover`` at its largest size, then each ``images`` entry's
    largest not already listed."""
    urls: list[str] = []
    for image in [entry.get("cover"), *dicts(entry.get("images"))]:
        if (url := _largest(image)) is not None and url not in urls:
            urls.append(url)
    return urls


def _largest(image: Any) -> str | None:
    """An image's widest ``bySize`` URL, else its ``large`` one."""
    if not isinstance(image, dict):
        return None
    sizes = image.get("bySize")
    best: tuple[float, str] | None = None
    for size in sizes.values() if isinstance(sizes, dict) else []:
        if isinstance(size, dict) and isinstance(url := size.get("url"), str):
            width = _number(size.get("width"))
            if best is None or width > best[0]:
                best = (width, url)
    if best is not None:
        return best[1]
    large = image.get("large")
    url = large.get("url") if isinstance(large, dict) else None
    return url if isinstance(url, str) else None


def _number(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _product_id(entry: Any) -> str | None:
    """A listing entry's ``id_product`` as a dedupe key, or None if it has none."""
    if not isinstance(entry, dict):
        return None
    value = entry.get("id_product")
    if isinstance(value, bool) or not isinstance(value, (int, str)) or value == "":
        return None
    return str(value)


def _without_cart_url(entry: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in entry.items() if key != "add_to_cart_url"}


def _item(entry: dict[str, Any], ctx: StoreContext, currency: str | None) -> dict[str, Any]:
    item = _without_cart_url(entry)
    variants = entry.get("main_variants")
    if isinstance(variants, list):
        item["main_variants"] = [
            _without_cart_url(v) if isinstance(v, dict) else v for v in variants
        ]
    html_url = next(
        (url for key in ("canonical_url", "url") if isinstance(url := entry.get(key), str)),
        None,
    )
    return item | {
        "store": urllib.parse.urlsplit(ctx.url).netloc,
        "platform": "prestashop",
        "html_url": html_url,
        "image_urls": image_urls(entry) if ctx.images else [],
        "currency": currency,
        "source": "category_listing",
    }


async def run(ctx: StoreContext, emit: Emit) -> bool:
    """Emit an item for every product the category listings give, else for every
    listed product page with schema.org Product data; return whether every category
    (or page) was read from a sitemap read to the end."""
    return await _Store(ctx, emit).run()


# Why a category's first page gave no item, in the order the reason names them;
# answered statuses come between the first and the rest
_OUTCOMES = {
    "no_product": "answered JSON with no product",  # no entry has id_product
    "not_json": "answered without listing JSON",  # a 2xx
    "failed": "failed to respond",  # no response after retries
    "robots": "disallowed by robots.txt",
    "skipped": "redirected to a page already read",
}


class _Store:
    """One store's categories, paged as listing JSON."""

    def __init__(self, ctx: StoreContext, emit: Emit) -> None:
        self.ctx = ctx
        self._emit = emit
        self.homepage = _Homepage()
        self.homepage_read = False
        self.listing = generic._Listing(
            ctx,
            paths=SITEMAP_PATHS,
            choose=lambda sources: choose_sitemaps(sources, self.homepage.language),
        )
        self.pages = _Pages()
        self.source_of: dict[str, str] = {}  # each drained page's sitemap
        self.outcomes: Counter[str] = Counter()  # categories by _OUTCOMES key
        self.statuses: Counter[int] = Counter()  # categories by non-2xx status
        self.seen: set[str] = set()
        self.emitted = False
        self.incomplete = False  # a category page that should have been read wasn't

    async def run(self) -> bool:
        await self._read_homepage()
        self.ctx.no_item_reason = READING_SITEMAPS
        locs = await self._drain()
        listed = locs if self.listing.roots else self.homepage.links
        self.pages = sort_pages(listed, self.homepage.language)
        if self.listing.roots and not (self.pages.categories or self.pages.products):
            self._take_homepage_categories()
        if self.pages.categories:
            return await self._page_categories()
        count = len(self.pages.products) + len(self.pages.others)
        if self.pages.products:
            return await self._fall_back(
                f"no category page ({CATEGORY_SHAPE}) among {count} pages listed"
            )
        if not self.listing.roots:
            raise PrestaShopError(f"no sitemap found at {', '.join(self.listing.tried)}")
        if self.pages.others:
            reason = (
                f"no category or product page ({CATEGORY_SHAPE} or {PRODUCT_SHAPE}) "
                f"among {count} pages listed"
            )
            logger.info("PrestaShop %s: %s; reading the listed pages instead", self.ctx.url, reason)
            return await self._read_pages(self._custom_pages(), reason)
        if (reason := self.listing.no_page_reason(None)) is not None:
            raise PrestaShopError(reason)
        return self.listing.complete  # the sitemap listed nothing: empty

    def _take_homepage_categories(self) -> None:
        """Page the homepage's default-shape categories when the sitemap has neither
        default shape: a sitemap module can list only a few pages while the store's
        URLs follow the default routes. The sitemap's pages stay the fallback."""
        linked = sort_pages(self.homepage.links, self.homepage.language)
        if linked.categories:
            logger.info(
                "PrestaShop %s: the sitemap lists no category or product page of the "
                "default shapes; paging the homepage's category links",
                self.ctx.url,
            )
            self.pages.categories = linked.categories
            self.pages.language = linked.language

    async def _page_categories(self) -> bool:
        """Page every category, or fall back to product pages once the listings
        look like they won't give a product."""
        logger.info(
            "PrestaShop %s: paging %d category listings%s",
            self.ctx.url,
            len(self.pages.categories),
            f" ({self.pages.language})" if self.pages.language else "",
        )
        self.ctx.no_item_reason = (
            f"no category listing answered yet; {len(self.pages.categories)} to page"
        )
        for category in self.pages.categories:
            if not self.emitted and self._refused() >= FALLBACK_AFTER:
                break
            await self._read_category(category)
        if not self.emitted:
            return await self._fall_back(self.reason())
        complete = self.listing.complete if self.listing.roots else self.homepage_read
        return complete and not self.incomplete

    def _refused(self) -> int:
        """Categories whose first page was a 2xx without listing JSON or was
        disallowed by robots.txt: signs the store doesn't serve listings as JSON.
        A gone, failed or productless category says nothing either way."""
        return self.outcomes["not_json"] + self.outcomes["robots"]

    async def _fall_back(self, reason: str) -> bool:
        """Read the language's product pages, else the pages generic would read;
        ``reason`` says why the listings gave no product."""
        logger.info("PrestaShop %s: %s; reading product pages instead", self.ctx.url, reason)
        if self.pages.products:
            return await self._read_pages(self.pages.products, reason, keep=is_product_url)
        if pages := self._custom_pages():
            return await self._read_pages(pages, reason)
        # read_pages without a URL would walk the sitemaps again or, on the homepage
        # path, probe other platforms and return False, which diagnose() reads as empty
        if self.listing.roots:
            where = ", ".join(self.listing.roots)
        else:
            where = f"no sitemap found at {', '.join(self.listing.tried)}"
        raise PrestaShopError(f"{reason}; no product page to read ({where})")

    def _custom_pages(self) -> list[str]:
        """The listed pages generic would read: those of the product sitemaps when
        any sitemap read is one, else every one."""
        if not self.listing.roots:
            return []
        sources = list(dict.fromkeys(self.source_of.get(url, "") for url in self.pages.others))
        chosen = set(generic._prefer_products(sources))
        return [url for url in self.pages.others if self.source_of.get(url, "") in chosen]

    async def _read_pages(
        self, urls: list[str], reason: str, keep: Callable[[str], bool] | None = None
    ) -> bool:
        """Read ``urls``' schema.org Product data as generic does; a store whose pages
        give none fails with ``reason`` first."""
        self.ctx.no_item_reason = reason
        if not self.listing.roots:
            # The homepage stands in for the sitemap: its links were all there was
            self.listing.complete = self.homepage_read
        try:
            return await generic.read_pages(
                self.ctx,
                self._emit_page_item,
                platform="prestashop",
                source="product_page",
                keep=keep,
                product_shape=PRODUCT_SHAPE if keep is not None else None,
                listing=self.listing,
                urls=urls,
                reason_prefix=reason,
            )
        except generic.GenericError as exc:
            raise PrestaShopError(str(exc)) from exc

    async def _emit_page_item(self, item: dict[str, Any]) -> None:
        # Set before the first item is handed off, so it survives the StopStore that
        # emitting may raise, and never on a fallback that gives nothing
        self.ctx.products_from = "product pages"
        await self._emit(item)

    async def _read_homepage(self) -> None:
        url = f"{self.ctx.url}/"
        response = self.ctx.take_prefetched(url, count=True)
        if response is None:
            try:
                response = await self.ctx.session.get(url, kind=HOMEPAGE)
            except RequestFailed as exc:
                logger.info("PrestaShop %s: homepage request failed: %s", self.ctx.url, exc)
                return
        if response is None or not response.ok:
            status = "robots.txt" if response is None else f"HTTP {response.status}"
            logger.info("PrestaShop %s: homepage not read (%s)", self.ctx.url, status)
            return
        self.homepage_read = True
        self.homepage = read_homepage(response.text, response.url)

    async def _drain(self) -> list[str]:
        """The listing's on-site locs, without fragments or repeats, in order."""
        seen: set[str] = set()
        locs: list[str] = []
        async with contextlib.aclosing(self.listing.locs()) as listed:
            async for loc in listed:
                url = loc.split("#", 1)[0]
                try:
                    key = canonicalize_url(url)
                except ValueError:
                    continue
                if key not in seen:
                    seen.add(key)
                    locs.append(url)
                    self.source_of[url] = self.listing.source_of.get(loc, "")
        return locs

    async def _read_category(self, category: str) -> None:
        page = 1
        while await self._read_page(category, page):
            page += 1

    async def _read_page(self, category: str, page: int) -> bool:
        """Emit a listing page's new products; return whether to read the next page."""
        url = listing_url(category, page)
        session = self.ctx.session
        robots_before = session.stats.robots_disallowed
        try:
            response = await session.get(url, headers=LISTING_HEADERS)
        except RequestFailed as exc:
            logger.info("PrestaShop %s: category %s failed: %s", self.ctx.url, category, exc)
            self.incomplete = True
            self._missed(page, "failed")
            return False
        if response is None:
            if session.stats.robots_disallowed > robots_before:
                logger.info("PrestaShop %s: robots.txt disallows %s", self.ctx.url, url)
                self._missed(page, "robots")
            else:  # a redirect to a page already read: a pagination loop
                self._missed(page, "skipped")
            return False
        if not response.ok:
            logger.info(
                "PrestaShop %s: category %s answered %d", self.ctx.url, url, response.status
            )
            # A 404 or 410 is a category that no longer exists
            self.incomplete = self.incomplete or response.status not in GONE
            if page == 1:
                self.statuses[response.status] += 1
            self._missed(page)
            return False
        return await self._read_listing(response, category, page)

    async def _read_listing(self, response: Response, category: str, page: int) -> bool:
        data = response.json_or_none()
        if not is_listing(data):
            logger.info(
                "PrestaShop %s: category %s answered without listing JSON", self.ctx.url, category
            )
            self.incomplete = True
            self._missed(page, "not_json")
            return False
        entries = data["products"]
        if not await self._emit_entries(entries, response.url) and page == 1:
            self._missed(page, "no_product")
        if not entries:
            return False
        pagination = data["pagination"]
        pages_count = _int(pagination.get("pages_count"))
        current = _int(pagination.get("current_page"))
        return pages_count is not None and (page if current is None else current) < pages_count

    def _missed(self, page: int, outcome: str | None = None) -> None:
        """A category page without an item: count its category's outcome (its first
        page's) and, until the first item, say why there is none."""
        if page == 1 and outcome is not None:
            self.outcomes[outcome] += 1
        if not self.emitted:
            self.ctx.no_item_reason = self.reason()

    async def _emit_entries(self, entries: list[Any], url: str) -> bool:
        """Emit the entries not seen before; return whether any had an ``id_product``."""
        keyed = [(key, entry) for entry in entries if (key := _product_id(entry)) is not None]
        if len(keyed) < len(entries):
            logger.debug(
                "%d listing entries without id_product on %s", len(entries) - len(keyed), url
            )
        for key, entry in keyed:
            if key in self.seen:
                continue
            self.seen.add(key)
            if not self.emitted:
                self.emitted = True
                self.ctx.no_item_reason = None
            await self._emit(_item(entry, self.ctx, self.homepage.currency))
        return bool(keyed)

    def reason(self) -> str:
        """Why no category listing gave an item: the categories' outcomes."""
        counts = [(self.outcomes[key], label) for key, label in _OUTCOMES.items()]
        counts[1:1] = [(n, f"answered {status}") for status, n in sorted(self.statuses.items())]
        outcomes = [f"{n} {label}" for n, label in counts if n]
        reason = "no category listing gave a product"
        return f"{reason}: {', '.join(outcomes)}" if outcomes else reason
