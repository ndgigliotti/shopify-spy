"""PrestaShop: each category's product listing, read as JSON.

PrestaShop 1.7 and 8 serve a category page's listing as JSON when the request asks
for it the way the theme's own paging does (``?page=N&from-xhr`` with ``Accept:
application/json`` and ``X-Requested-With: XMLHttpRequest``). This is the core
faceted-search controller, not a theme feature, and it pages the category's products
(32 per page by default) with ``pagination.pages_count``.

The categories of the default ``/{lang}/{id}-{slug}`` shape linked from the homepage
are paged first, then those the sitemap lists (robots.txt's, else the sitemap
module's ``/1_index_sitemap.xml``, else the well-known paths), deduped by URL. The
sitemap is read in one language: the homepage's ``prestashop.language.iso_code``
when the store lists it, else that of the categories it links, else the first
listed. The sitemap module writes one ``{shop}_{lang}_{n}_sitemap.xml`` per
language (``{shop}_{lang}_{domain}_{n}_...`` on a multi-domain store), so only the
chosen language's files of the store's domain are read when the index follows that
naming. Only a store whose sitemap lists
default-shape categories can be complete: a homepage needn't link every category.

When no default-shape category gives a product (custom routes, or none listed), up
to ``PROBES`` other pages are requested as listings, taken in turn from three
sources: the sitemap module's entries at priority 0.8 without an image (where it
puts categories), the pages of sitemaps named for categories, and the homepage's
menu links. Listing JSON in the answer is what shows a page is a category; anything
else just moves on. Once one answers, the rest of its source is paged the same way,
and the store is never complete.

A product appears in every category that holds it, so items are deduped by
``id_product`` and each is emitted the first time it is seen. An item is the listing
entry without its cart URLs, plus ``store``, ``platform``, ``html_url``,
``image_urls``, ``currency`` (the homepage's ``prestashop.currency.iso_code``; the
listing has none) and ``source="category_listing"``. A category that fails or
answers without listing JSON makes the store incomplete; one that no longer exists
(404 or 410) doesn't.

When no listing gives a product (a theme or module that changes the controller,
robots.txt disallowing it, listings that all fail, or no category found), or the
homepage is PrestaShop 1.6's (``var static_token`` without ``var prestashop``; no
listing is requested), pages are read for their schema.org data instead, through
``generic.read_pages``: the listed product pages of the default shape when there
are any, else the pages generic would read (the sitemap's, else the homepage's
links), following links as generic does. Either sets ``products_from`` to "product
pages" once the first such item is emitted.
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
from shopify_spy._sitemap import UrlEntry
from shopify_spy._utils import canonicalize_url, dicts, hostname
from shopify_spy._woocommerce import GONE, _site

__all__ = [
    "CATEGORY_SHAPE",
    "PRODUCT_SHAPE",
    "PrestaShopError",
    "image_urls",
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
# Categories from one source (the homepage's, the sitemap's) answering without
# listing JSON (or disallowed) before that source is given up: one odd category
# shouldn't send a JSON store to product pages
FALLBACK_AFTER = 3
# Other pages requested as listings when no default-shape category gave a product
PROBES = 5
# Pages in a row of a probed source's rest that answer no listing JSON before the
# rest is given up
CANDIDATE_MISSES = 20
# The sitemap module's file for shop 1, which robots.txt doesn't always name
SITEMAP_PATHS = ("/1_index_sitemap.xml", *generic.SITEMAP_PATHS)
READING_SITEMAPS = "still reading the sitemaps; no category listing requested yet"

_LANGUAGE = re.compile(r"^[a-z]{2}(?:-[a-z]{2})?$")
_CATEGORY_SEGMENT = re.compile(r"^\d+-[^/]+$")
_PRODUCT_SEGMENT = re.compile(r"^\d+-[^/]*\.html$")
# A multi-domain store's module names each file for its domain too
# (1_en_www.shop.test_0_sitemap.xml)
_MODULE_SITEMAP = re.compile(r"^\d+_([a-z]{2}(?:-[a-z]{2})?)_(?:([^_/]+)_)?\d+_sitemap\.xml$")
# The theme's global JS object, also a detection marker
PRESTASHOP_VAR = re.compile(r"\bvar\s+prestashop\s*=\s*")
# 1.6's cart token, also a detection marker; 1.6 has no listing JSON
STATIC_TOKEN_VAR = re.compile(r"\bvar\s+static_token\s*=")
# Path segments of pages that aren't categories: CMS, modules, brands, the customer
# and cart pages, and the listings of all products (new, discounted, best-selling)
_NOT_CATEGORY = frozenset(
    {
        "content",
        "module",
        "modules",
        "brand",
        "brands",
        "manufacturer",
        "supplier",
        "cart",
        "order",
        "my-account",
        "login",
        "contact",
        "contact-us",
        "password-recovery",
        "stores",
        "sitemap",
        "search",
        "prices-drop",
        "new-products",
        "best-sales",
        "guest-tracking",
        "order-history",
        "identity",
        "addresses",
    }
)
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
    if not segments or not _PRODUCT_SEGMENT.match(segments[-1]):
        return False
    # 1.6's CMS route is content/{id}-{slug}.html
    return len(segments) == 1 or segments[-2] not in ("content", "module")


def is_product_url(url: str) -> bool:
    """Whether ``url`` is a product page: its last segment is ``{id}-{slug}.html``,
    after any segments (a language, a category or a nested category path, as URL
    modules write them) other than a CMS page's ``content``."""
    return (segments := _segments(url)) is not None and _is_product(segments)


def choose_sitemaps(
    sources: list[str], language: str | None, sites: set[str] | None = None
) -> list[str]:
    """The sitemaps to read for one language: when some follow the sitemap module's
    ``{shop}_{lang}_{n}_sitemap.xml`` naming, those of ``language`` if any (else of
    the first-named language) and every one named otherwise; else all of them. A
    module file named for a domain outside ``sites`` (a multi-domain store's other
    shops) is left out, unless none is named for a domain inside it (a store reached
    by an alias the module didn't name its files for)."""
    named = [(source, _module_name(source)) for source in sources]
    if sites is not None:
        named = _of_sites(named, sites)
    languages = [name[0] for _, name in named if name is not None]
    if not languages:
        return [source for source, _ in named]
    chosen = language if language in languages else languages[0]
    return [source for source, name in named if name is None or name[0] == chosen]


_Named = list[tuple[str, tuple[str, str | None] | None]]


def _of_sites(named: _Named, sites: set[str]) -> _Named:
    """``named`` without the module files named for a domain outside ``sites``,
    unless none is named for one inside it."""
    own = [
        (source, name)
        for source, name in named
        if name is None or name[1] is None or _site(name[1].lower()) in sites
    ]
    return own if any(name is not None and name[1] is not None for _, name in own) else named


def _module_name(source: str) -> tuple[str, str | None] | None:
    """A module sitemap's language and domain (None if it names none), or None for
    a sitemap named otherwise."""
    try:
        name = urllib.parse.urlsplit(source).path.rsplit("/", 1)[-1]
    except ValueError:
        return None
    match = _MODULE_SITEMAP.match(name)
    return (match.group(1), match.group(2)) if match else None


def _is_category_sitemap(source: str) -> bool:
    """Whether a sitemap's file name or query names categories (an lgsitemaps
    ``category_1_1`` child, a ``?type=category`` one)."""
    try:
        parts = urllib.parse.urlsplit(source)
    except ValueError:
        return False
    return "categor" in f"{parts.path.rsplit('/', 1)[-1]}?{parts.query}".lower()


def _maybe_category(url: str) -> bool:
    """Whether ``url`` could be a category under a custom route: no query, not a
    language's home, no segment of a page that isn't one."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    segments = [s for s in parts.path.split("/") if s]
    if parts.query or not segments or segments[-1].endswith(".php"):
        return False
    if len(segments) == 1 and _LANGUAGE.match(segments[0]):
        return False
    return not any(segment.lower() in _NOT_CATEGORY for segment in segments)


@dataclass
class _Pages:
    """A language's listed pages, by kind, in first-seen order."""

    categories: list[str] = field(default_factory=list)
    products: list[str] = field(default_factory=list)
    others: list[str] = field(default_factory=list)
    listed: list[str] = field(default_factory=list)  # all three, in listed order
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
        pages.listed.append(url)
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
    """What the homepage says: its ``var prestashop`` currency and language, its
    on-site links and those of them inside a menu, and whether it is 1.6's."""

    currency: str | None = None
    language: str | None = None
    links: list[str] = field(default_factory=list)
    menu: list[str] = field(default_factory=list)
    prestashop_var: bool = False
    static_token: bool = False

    @property
    def marked(self) -> bool:
        return self.prestashop_var or self.static_token

    @property
    def legacy(self) -> bool:
        """1.6's: ``var static_token`` without ``var prestashop``."""
        return self.static_token and not self.prestashop_var


def read_homepage(text: str, url: str) -> _Homepage:
    """The homepage's currency, language, on-site links and version."""
    links, menu = _links(text, url)
    homepage = _Homepage(
        links=links,
        menu=menu,
        prestashop_var=PRESTASHOP_VAR.search(text) is not None,
        static_token=STATIC_TOKEN_VAR.search(text) is not None,
    )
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
    if (match := PRESTASHOP_VAR.search(text)) is None:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(text, match.end())
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}
)


class _LinkParser(HTMLParser):
    """``<a href>`` values, each with whether it sits in a ``<nav>`` or an element
    whose id or class names a menu (where themes put the category tree)."""

    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[tuple[str, bool]] = []
        self._open: list[tuple[str, bool]] = []  # open elements, with whether a menu
        self._menus = 0  # menus among them

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            in_menu = self._menus > 0
            self.hrefs += [(value, in_menu) for name, value in attrs if name == "href" and value]
        if tag in _VOID:
            return
        menu = tag == "nav" or any(
            name in ("id", "class") and value and "menu" in value.lower() for name, value in attrs
        )
        self._open.append((tag, menu))
        self._menus += menu

    def handle_endtag(self, tag: str) -> None:
        # Closing an element closes the unclosed ones inside it (<li> without </li>)
        for i in range(len(self._open) - 1, -1, -1):
            if self._open[i][0] == tag:
                self._menus -= sum(menu for _, menu in self._open[i:])
                del self._open[i:]
                return


def _links(text: str, base: str) -> tuple[list[str], list[str]]:
    """The page's on-site ``<a href>`` URLs, without fragments, in order, and those
    of them found inside a menu."""
    parser = _LinkParser()
    with contextlib.suppress(AssertionError):  # HTMLParser on badly broken markup
        parser.feed(text)
    site = _site(hostname(base))
    links: dict[str, bool] = {}
    for href, in_menu in parser.hrefs:
        try:
            url = urllib.parse.urljoin(base, href.strip()).split("#", 1)[0]
        except ValueError:
            continue
        if url.startswith(("http://", "https://")) and _site(hostname(url)) == site:
            links[url] = links.get(url, False) or in_menu
    return list(links), [url for url, in_menu in links.items() if in_menu]


def listing_url(category: str, page: int) -> str:
    """A category's listing JSON URL for ``page``."""
    separator = "&" if urllib.parse.urlsplit(category).query else "?"
    return f"{category}{separator}page={page}&from-xhr"


def _without_paging(url: str) -> str:
    """``url`` without the ``page`` and ``from-xhr`` parameters ``listing_url`` adds."""
    parts = urllib.parse.urlsplit(url)
    query = [
        (name, value)
        for name, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if name not in ("page", "from-xhr")
    ]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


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
LEGACY_REASON = "PrestaShop 1.6 homepage (var static_token, no var prestashop)"
PROBING = "requesting other pages as listings"


def _key(url: str) -> str:
    try:
        return canonicalize_url(url)
    except ValueError:
        return url


def _is_priority(entry: UrlEntry, value: float) -> bool:
    try:
        return entry.priority is not None and float(entry.priority) == value
    except ValueError:
        return False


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
            # The homepage's categories were paged in the language of its links
            choose=lambda sources: choose_sitemaps(
                sources, self.homepage.language or self.linked.language, self.listing.sites
            ),
            on_entry=self._note_entry,
        )
        self.linked = _Pages()  # the homepage's links
        self.pages = _Pages()  # the sitemap's pages, else the homepage's links
        self.from_sitemap = False  # self.pages came from the sitemap
        self.source_of: dict[str, str] = {}  # each drained page's sitemap
        # Pages the sitemap module lists at its category priority without an image
        self.category_priority: set[str] = set()
        self.outcomes: Counter[str] = Counter()  # categories by _OUTCOMES key
        self.statuses: Counter[int] = Counter()  # categories by non-2xx status
        self.probe_misses = 0  # pages requested as listings that answered none
        self.listings = 0  # first pages that answered listing JSON
        self.requested: set[str] = set()  # categories and candidates requested, by key
        self.seen: set[str] = set()
        self.emitted = False
        self.incomplete = False  # a category page that should have been read wasn't
        self.sitemap_categories = False  # the sitemap's default-shape categories were paged
        self.probed = False  # other pages were requested as listings

    async def run(self) -> bool:
        await self._read_homepage()
        language = self.homepage.language
        self.linked = sort_pages(self.homepage.links, language)
        listings = not self.homepage.legacy
        if not listings:
            logger.info(
                "PrestaShop %s: %s; reading product pages, not category listings",
                self.ctx.url,
                LEGACY_REASON,
            )
        elif self.linked.categories:
            await self._page_categories(self.linked, "the homepage")
        if not self.emitted:
            tried = self.outcomes or self.statuses
            self.ctx.no_item_reason = (
                f"{self.reason()}; still reading the sitemaps" if tried else READING_SITEMAPS
            )
        locs = await self._drain()
        self.from_sitemap = bool(locs)
        self.pages = sort_pages(locs or self.homepage.links, language or self.linked.language)
        if listings:
            if self.from_sitemap and self.pages.categories:
                await self._page_categories(self.pages, "the sitemap")
                self.sitemap_categories = True
            if not self.emitted:
                await self._probe()
        if self.emitted:
            # A homepage's links needn't reach every category, and pages found to be
            # categories by probing don't show that every one was found
            return (
                self.sitemap_categories
                and not self.probed
                and self.listing.complete
                and not self.incomplete
            )
        return await self._without_listing_item()

    async def _page_categories(self, pages: _Pages, where: str) -> None:
        """Page the categories not requested yet, unless ``FALLBACK_AFTER`` of them
        refuse before any item."""
        todo = [category for category in pages.categories if _key(category) not in self.requested]
        if not todo:
            return
        logger.info(
            "PrestaShop %s: paging %d category listings%s from %s",
            self.ctx.url,
            len(todo),
            f" ({pages.language})" if pages.language else "",
            where,
        )
        if not self.emitted:
            self.ctx.no_item_reason = (
                f"{self.reason()}; {len(todo)} more to page from {where}"
                if self.outcomes or self.statuses
                else f"no category listing answered yet; {len(todo)} to page"
            )
        refused = self._refused()
        for category in todo:
            if not self.emitted and self._refused() - refused >= FALLBACK_AFTER:
                break
            await self._read_category(category)

    def _refused(self) -> int:
        """Categories whose first page was a 2xx without listing JSON or was
        disallowed by robots.txt: signs the store doesn't serve listings as JSON.
        A gone, failed or productless category says nothing either way."""
        return self.outcomes["not_json"] + self.outcomes["robots"]

    def _note_entry(self, source: str, entry: UrlEntry) -> None:
        # The sitemap module (gsitemap) lists categories at 0.8 and products at 0.9
        # with their images; other generators differ, so only its files count
        if not entry.image and _module_name(source) is not None and _is_priority(entry, 0.8):
            self.category_priority.add(entry.loc.split("#", 1)[0])

    def _candidates(self) -> list[tuple[str, list[str]]]:
        """Pages that may be categories under custom routes, by source, best first."""
        sitemap = self.pages.others if self.from_sitemap else []
        sources = [
            (
                "sitemap entries at the category priority",
                [url for url in sitemap if url in self.category_priority],
            ),
            (
                "category sitemap pages",
                [url for url in sitemap if _is_category_sitemap(self.source_of.get(url, ""))],
            ),
            ("homepage menu links", self._menu_links()),
        ]
        chosen: list[tuple[str, list[str]]] = []
        for name, urls in sources:
            kept: dict[str, str] = {}
            for url in urls:
                if _maybe_category(url) and (key := _key(url)) not in self.requested:
                    kept.setdefault(key, url)
            if kept:
                chosen.append((name, list(kept.values())))
        return chosen

    def _menu_links(self) -> list[str]:
        """The homepage's links that aren't of a default shape, those in a menu if
        any; ``.html`` pages are left out, as products and CMS pages end so."""
        others = [url for url in self.linked.others if not url.endswith(".html")]
        menu = set(self.homepage.menu)
        return [url for url in others if url in menu] or others

    def _probe_order(self) -> list[tuple[str, list[str], str]]:
        """Up to ``PROBES`` candidates, a source at a time in turn, each with its
        source's name and pages."""
        # A page several sources list is probed for the first, but stays in each
        # source's rest
        seen: set[str] = set()
        firsts: list[tuple[str, list[str], list[str]]] = []
        for name, urls in self._candidates():
            own = [url for url in urls if _key(url) not in seen]
            seen.update(map(_key, own))
            firsts.append((name, urls, own))
        order: list[tuple[str, list[str], str]] = []
        for i in range(PROBES):
            order += [(name, urls, own[i]) for name, urls, own in firsts if i < len(own)]
        return order[:PROBES]

    async def _probe(self) -> None:
        """Request up to ``PROBES`` candidates as listings, a source at a time in
        turn; once one answers listing JSON, page the rest of its source."""
        order = self._probe_order()
        if not order:
            return
        self.probed = True
        logger.info(
            "PrestaShop %s: no category listing gave a product; requesting %d other pages "
            "as listings",
            self.ctx.url,
            len(order),
        )
        self.ctx.no_item_reason = f"{self.reason()}; {PROBING}"
        for name, urls, url in order:
            if await self._read_category(url, candidate=True):
                break
        else:
            return
        rest = [u for u in urls if _key(u) not in self.requested]
        logger.info(
            "PrestaShop %s: %s answered listing JSON; paging the %d other %s",
            self.ctx.url,
            url,
            len(rest),
            name,
        )
        misses = 0
        for url in rest:
            if misses >= CANDIDATE_MISSES:
                logger.info(
                    "PrestaShop %s: %d %s in a row answered no listing JSON; stopping",
                    self.ctx.url,
                    misses,
                    name,
                )
                break
            misses = 0 if await self._read_category(url, candidate=True) else misses + 1

    async def _without_listing_item(self) -> bool:
        """Read pages for their schema.org data, or say why there are none."""
        if not self.pages.listed:
            return await self._nothing_listed()
        count = len(self.pages.listed)
        if self.homepage.legacy:
            reason = f"{LEGACY_REASON}; no category listing requested"
        elif self.outcomes or self.statuses:
            reason = self.reason()
        else:
            if self.pages.products:
                reason = f"no category page ({CATEGORY_SHAPE}) among {count} pages listed"
            else:
                reason = (
                    f"no category or product page ({CATEGORY_SHAPE} or {PRODUCT_SHAPE}) "
                    f"among {count} pages listed"
                )
            if self.probe_misses:
                reason = f"{reason}; {self._probe_note()}"
        if not self.from_sitemap and self.listing.unread:
            reason = f"{reason}; unreadable sitemaps: {', '.join(self.listing.unread)}"
        return await self._fall_back(reason)

    async def _nothing_listed(self) -> bool:
        if not self.listing.roots:
            if not (self.listing.answered or self.homepage_read):
                return False  # diagnose() reports the homepage's and sitemaps' 403 or robots.txt
            homepage = (
                "its homepage links no category or product page"
                if self.homepage_read
                else "its homepage wasn't read"
            )
            raise PrestaShopError(
                f"no sitemap found at {', '.join(self.listing.tried)}; {homepage}"
            )
        if (reason := self.listing.no_page_reason(None)) is not None:
            raise PrestaShopError(reason)
        return self.listing.complete  # the sitemap listed nothing: empty

    async def _fall_back(self, reason: str) -> bool:
        """Read the sitemap's product pages of the default shape, else the pages
        generic would read; ``reason`` says why the listings gave no product."""
        logger.info("PrestaShop %s: %s; reading product pages instead", self.ctx.url, reason)
        if self.from_sitemap and self.pages.products:
            return await self._read_pages(self.pages.products, reason, keep=is_product_url)
        return await self._read_pages(self._generic_pages(), reason)

    def _generic_pages(self) -> list[str]:
        """The pages generic would read: those of the product sitemaps when any
        sitemap read is one, else every listed one; without an on-site sitemap page,
        the homepage's links. Generic follows their links in turn."""
        if not self.from_sitemap:
            return self.pages.listed
        sources = list(dict.fromkeys(self.source_of.get(url, "") for url in self.pages.listed))
        chosen = set(generic._prefer_products(sources))
        return [url for url in self.pages.listed if self.source_of.get(url, "") in chosen]

    async def _read_pages(
        self, urls: list[str], reason: str, keep: Callable[[str], bool] | None = None
    ) -> bool:
        """Read ``urls``' schema.org Product data as generic does; a store whose pages
        give none fails with ``reason`` first."""
        self.ctx.no_item_reason = reason
        try:
            complete = await generic.read_pages(
                self.ctx,
                self._emit_page_item,
                platform="prestashop",
                source="product_page",
                keep=keep,
                product_shape=PRODUCT_SHAPE if keep is not None else None,
                listing=self.listing,
                urls=urls,
                reason_prefix=reason,
                # A store whose homepage carries PrestaShop's markers is one
                hint=not self.homepage.marked,
                homepage_read=self.homepage_read,
            )
        except generic.GenericError as exc:
            raise PrestaShopError(str(exc)) from exc
        # The homepage's links, read when the sitemap gave no page, needn't reach
        # every product
        return complete and self.from_sitemap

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

    async def _read_category(self, category: str, candidate: bool = False) -> bool:
        """Page a category; return whether its first page answered listing JSON.

        A ``candidate`` is a page that may not be a category: until its first page
        answers listing JSON, any other answer only shows it isn't one.
        """
        self.requested.add(_key(category))
        listings = self.listings
        page = 1
        url: str | None = category
        while url is not None:
            url = await self._read_page(url, page, candidate)
            page += 1
        return self.listings > listings

    async def _read_page(self, category: str, page: int, candidate: bool = False) -> str | None:
        """Emit a listing page's new products; return the category URL to read the
        next page from, or None when there is none to read."""
        url = listing_url(category, page)
        probing = candidate and page == 1
        session = self.ctx.session
        robots_before = session.stats.robots_disallowed
        try:
            response = await session.get(url, headers=LISTING_HEADERS)
        except RequestFailed as exc:
            logger.info("PrestaShop %s: category %s failed: %s", self.ctx.url, category, exc)
            if probing:
                return self._probe_missed()
            self.incomplete = True
            self._missed(page, "failed")
            return None
        if response is None:
            if probing:
                return self._probe_missed()
            if session.stats.robots_disallowed > robots_before:
                logger.info("PrestaShop %s: robots.txt disallows %s", self.ctx.url, url)
                self._missed(page, "robots")
            else:  # a redirect to a page already read: a pagination loop
                self._missed(page, "skipped")
            return None
        if not response.ok:
            logger.info(
                "PrestaShop %s: category %s answered %d", self.ctx.url, url, response.status
            )
            if probing:
                return self._probe_missed()
            # A 404 or 410 is a category that no longer exists
            self.incomplete = self.incomplete or response.status not in GONE
            if page == 1:
                self.statuses[response.status] += 1
            self._missed(page)
            return None
        return await self._read_listing(response, category, page, probing)

    async def _read_listing(
        self, response: Response, category: str, page: int, probing: bool = False
    ) -> str | None:
        data = response.json_or_none()
        if not is_listing(data):
            logger.info(
                "PrestaShop %s: category %s answered without listing JSON", self.ctx.url, category
            )
            if probing:
                return self._probe_missed()
            self.incomplete = True
            self._missed(page, "not_json")
            return None
        if page == 1:
            self.listings += 1
        entries = data["products"]
        if not await self._emit_entries(entries, response.url) and page == 1:
            self._missed(page, "no_product")
        if not entries:
            return None
        pagination = data["pagination"]
        pages_count = _int(pagination.get("pages_count"))
        current = _int(pagination.get("current_page"))
        if current is not None and current != page:
            # The controller ignored ``page`` (a module that pages with its own
            # parameter): every later page would repeat this one
            logger.info(
                "PrestaShop %s: category %s answered page %d for page %d",
                self.ctx.url,
                category,
                current,
                page,
            )
            self.incomplete = True
            return None
        moved = self._moved(category, response.url) if page == 1 else category
        if moved is None or pages_count is None or page >= pages_count:
            return None
        return moved

    def _moved(self, category: str, url: str) -> str | None:
        """The URL to read a category's later pages from, given the URL its first
        page answered from, or None when that is a category already requested.

        A link without the language segment redirects to the store's language URL,
        and the redirect drops the query: every later page of ``category`` would
        redirect to the page just read, so later pages are read from the target.
        """
        target = _without_paging(url)
        if (key := _key(target)) == _key(category):
            return category
        if key in self.requested:
            return None
        logger.info(
            "PrestaShop %s: category %s redirected to %s; reading its later pages there",
            self.ctx.url,
            category,
            target,
        )
        self.requested.add(key)
        return target

    def _missed(self, page: int, outcome: str | None = None) -> None:
        """A category page without an item: count its category's outcome (its first
        page's) and, until the first item, say why there is none."""
        if page == 1 and outcome is not None:
            self.outcomes[outcome] += 1
        if not self.emitted:
            self.ctx.no_item_reason = self.reason()

    def _probe_missed(self) -> None:
        """A candidate whose first page answered no listing JSON: not a category."""
        self.probe_misses += 1
        if not self.emitted:
            self.ctx.no_item_reason = f"{self.reason()}; {PROBING}"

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

    def _probe_note(self) -> str:
        return f"{self.probe_misses} other pages requested as listings answered none"

    def reason(self) -> str:
        """Why no category listing gave an item: the categories' outcomes, then the
        other pages requested as listings."""
        counts = [(self.outcomes[key], label) for key, label in _OUTCOMES.items()]
        counts[1:1] = [(n, f"answered {status}") for status, n in sorted(self.statuses.items())]
        outcomes = [f"{n} {label}" for n, label in counts if n]
        if self.probe_misses:
            outcomes.append(self._probe_note())
        reason = "no category listing gave a product"
        return f"{reason}: {', '.join(outcomes)}" if outcomes else reason
