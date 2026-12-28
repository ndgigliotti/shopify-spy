"""Diagnosis edge cases that are awkward to reach through a real scrape."""

import dataclasses
from collections import Counter

import pytest

from shopify_spy._bigcommerce import NO_TOKEN_NOTE
from shopify_spy._results import NOT_DETECTED_HINT, StoreResult, StoreStatus, diagnose
from shopify_spy._session import StoreStats


@pytest.mark.parametrize("finish_reason", ["closed", "shutdown"])
@pytest.mark.parametrize("by_status", [{429: 1}, {503: 1}])
def test_stopped_mid_retry_is_stopped_not_a_failure(finish_reason, by_status):
    """Ctrl-C or close() during a 429/5xx retry wait: the caller stopped it."""
    stats = StoreStats(responses=1, by_status=Counter(by_status), rate_limits=429 in by_status)
    status = diagnose(
        items=0, errored=False, truncated=False, finish_reason=finish_reason, stats=stats
    )
    assert status == StoreStatus.stopped


def test_proxy_407_is_no_response_not_empty():
    """A proxy's 407 (wrong credentials) means nothing reached the store: a failure."""
    stats = StoreStats(responses=2, by_status=Counter({407: 1, 404: 1}))
    status = diagnose(
        items=0, errored=False, truncated=False, finish_reason="finished", stats=stats
    )
    assert status == StoreStatus.no_response
    assert status.is_failure


@pytest.mark.parametrize(
    ("by_status", "rate_limits", "expected"),
    [
        # A bot-check page under a status that isn't a refusal still refuses
        ({307: 2}, 0, StoreStatus.forbidden),
        ({200: 1, 404: 1}, 0, StoreStatus.forbidden),
        # A challenge on a 429 stays the rate limit it also is
        ({429: 1}, 1, StoreStatus.rate_limited),
    ],
)
def test_bot_check_page_without_a_success_is_forbidden(by_status, rate_limits, expected):
    stats = StoreStats(
        responses=sum(by_status.values()),
        by_status=Counter(by_status),
        challenged=1,
        rate_limits=rate_limits,
    )
    status = diagnose(
        items=0, errored=False, truncated=False, finish_reason="finished", stats=stats
    )
    assert status == expected


def test_perimeterx_hint_names_the_page():
    store = dataclasses.replace(
        _result(StoreStatus.forbidden, False, {307: 1}), challenge="perimeterx"
    )
    assert store.hint.startswith("the store answered with a PerimeterX bot-check page")


def _result(status, via_proxy, by_status=None, suggested=None, products_from=None):
    return StoreResult(
        input_url="a.com",
        url="https://a.com",
        store="a.com",
        platform="shopify",
        items=0,
        status=status,
        complete=True,
        finish_reason="finished",
        suggested_platform=suggested,
        products_from=products_from,
        responses_by_status=by_status or {},
        via_proxy=via_proxy,
    )


@pytest.mark.parametrize(
    ("status", "via_proxy", "by_status", "hint"),
    [
        (StoreStatus.no_response, True, {407: 1}, "the proxy refused its credentials (407)"),
        (StoreStatus.no_response, True, {}, "requests went through a proxy"),
        (StoreStatus.tls_error, True, {}, "requests went through a proxy"),
        (StoreStatus.no_response, False, {}, None),
        (StoreStatus.not_found, True, {404: 1}, None),
    ],
)
def test_proxy_hint(status, via_proxy, by_status, hint):
    result = _result(status, via_proxy, by_status)
    if hint is None:
        assert result.hint is None
    else:
        assert result.hint.startswith(hint)


def test_platform_hint_wins_over_proxy_hint():
    result = _result(StoreStatus.no_response, True, suggested="woocommerce")
    assert result.hint.startswith("looks like WooCommerce")


def test_products_from_defaults_to_none():
    assert _result(StoreStatus.ok, False).products_from is None


def test_products_from_hint_names_the_host():
    result = _result(StoreStatus.ok, False, products_from="acme.myshopify.com")
    assert result.hint == (
        "products came from acme.myshopify.com; the store's own /products.json was not found"
    )


def test_prestashop_products_from_hint_names_the_product_pages():
    result = dataclasses.replace(
        _result(StoreStatus.ok, False, products_from="product pages"), platform="prestashop"
    )
    assert result.hint == "products came from product pages, not the category listings"


def test_magento_products_from_hint_names_the_graphql_api():
    result = dataclasses.replace(
        _result(StoreStatus.ok, False, products_from="product pages"), platform="magento"
    )
    assert result.hint == "products came from product pages, not the storefront GraphQL API"


def test_shopify_product_pages_hint_names_the_product_json_404s():
    result = _result(StoreStatus.ok, False, products_from="product pages")
    assert result.hint == (
        "products came from product pages; the store's product .json URLs answered 404 or 410"
    )


@pytest.mark.parametrize("platform", ["magento", "prestashop", "shopify"])
def test_stop_note_replaces_the_product_pages_hint(platform):
    note = "stopped after 100 pages without a new product; 40 listed pages unread"
    result = dataclasses.replace(
        _result(StoreStatus.ok, False, products_from="product pages"),
        platform=platform,
        stop_note=note,
    )
    assert result.hint == note


def test_stop_note_of_a_complete_store_is_its_hint():
    note = "1 of 40 variations kept only their ID and attributes (no price, SKU or stock): x"
    result = dataclasses.replace(_result(StoreStatus.ok, False), stop_note=note)
    assert result.hint == note


def _auto_result(status, items=0, detection="not_detected", **kwargs):
    return StoreResult(
        input_url="a.com",
        url="https://a.com",
        store="a.com",
        items=items,
        status=status,
        complete=True,
        detection=detection,
        **{"platform": "generic", "finish_reason": "finished", **kwargs},
    )


@pytest.mark.parametrize(
    ("status", "items"),
    [(StoreStatus.robots_blocked, 0), (StoreStatus.empty, 0), (StoreStatus.error, 3)],
)
def test_not_detected_hint_on_a_failed_or_empty_store(status, items):
    assert _auto_result(status, items).hint == NOT_DETECTED_HINT


def test_no_not_detected_hint_once_a_generic_store_has_items():
    assert _auto_result(StoreStatus.ok, items=3).hint is None


@pytest.mark.parametrize("finish_reason", ["shutdown", "closed"])
def test_no_not_detected_hint_after_a_shutdown(finish_reason):
    result = _auto_result(
        StoreStatus.timed_out,
        detection_note="the WooCommerce probe was refused (403)",
        finish_reason=finish_reason,
    )
    assert result.hint is None


def test_no_detection_hint_with_the_platform_given():
    assert _auto_result(StoreStatus.not_found, detection=None).hint is None


@pytest.mark.parametrize(
    ("status", "items", "finish_reason"),
    [
        (StoreStatus.ok, 3, "finished"),
        (StoreStatus.empty, 0, "finished"),
        (StoreStatus.timed_out, 0, "shutdown"),
        (StoreStatus.error, 3000, "finished"),
    ],
)
def test_no_hint_for_a_detected_store_that_didnt_fail_or_has_items(status, items, finish_reason):
    result = _auto_result(
        status, items, detection="detected", platform="magento", finish_reason=finish_reason
    )
    assert result.hint is None


def test_detected_store_timed_out_after_detection_names_its_time_and_platform():
    result = _auto_result(
        StoreStatus.timed_out,
        detection="detected",
        platform="magento",
        finish_reason="bail",
        detection_seconds=24.06,
    )
    assert result.hint == (
        "platform detection chose Magento in 24.1s, then scraping found no item within "
        "bail; raise bail, or name the store's platform to skip detection"
    )


def test_detected_store_that_failed_otherwise_names_the_platform():
    result = _auto_result(
        StoreStatus.not_found, detection="detected", platform="woocommerce", detection_seconds=1.2
    )
    assert result.hint == (
        "platform detection chose WooCommerce in 1.2s; name the store's platform if that's wrong"
    )


def test_generic_store_timed_out_after_detection_names_its_time():
    note = "the homepage didn't answer within 6.0s (half the remaining bail time)"
    result = _auto_result(
        StoreStatus.timed_out, finish_reason="bail", detection_seconds=12.0, detection_note=note
    )
    assert result.hint == (
        f"no platform detected in 12.0s; read as a generic store ({note}), then scraping "
        "found no item within bail; raise bail, or name its platform if you know it"
    )


def test_not_detected_hint_names_what_detection_couldnt_check():
    note = "the homepage had no platform markers; the WooCommerce probe was refused (403)"
    result = _auto_result(StoreStatus.robots_blocked, detection_note=note)
    assert result.hint == f"{NOT_DETECTED_HINT} ({note}); name its platform if you know it"


@pytest.mark.parametrize(
    ("finish_reason", "lead"),
    [
        ("finished", "platform detection reached no verdict"),
        ("error", "platform detection reached no verdict"),
        ("bail", "platform detection didn't finish within bail"),
        ("shutdown", None),
        ("closed", None),
    ],
)
def test_failed_detection_hint(finish_reason, lead):
    note = "the homepage was refused (403)"
    result = _auto_result(
        StoreStatus.forbidden,
        detection="failed",
        detection_note=note,
        finish_reason=finish_reason,
    )
    if lead is None:
        assert result.hint is None
    else:
        assert result.hint == f"{lead} ({note}); name the store's platform to skip detection"


def test_proxy_hint_wins_over_not_detected_hint():
    result = _auto_result(StoreStatus.no_response, via_proxy=True)
    assert result.hint.startswith("requests went through a proxy")


def test_proxy_fields_default_to_no_list():
    result = _result(StoreStatus.ok, via_proxy=False)
    assert (result.proxy, result.proxy_line, result.proxy_changes) == (None, None, 0)


def test_proxy_fields_follow_identity_changes():
    names = [f.name for f in dataclasses.fields(StoreResult)]
    at = names.index("identity_changes")
    assert names[at + 1 : at + 4] == ["proxy", "proxy_line", "proxy_changes"]


@pytest.mark.parametrize(
    ("by_status", "hint"),
    [
        ({407: 1}, "the proxy refused its credentials (407); check the proxy URL"),
        ({}, "requests went through a proxy; check that it is reachable"),
    ],
)
def test_proxy_hint_is_unchanged_by_a_list(by_status, hint):
    result = dataclasses.replace(
        _result(StoreStatus.no_response, True, by_status),
        proxy="http://p0.test:8000",
        proxy_line=3,
        proxy_changes=2,
    )
    assert result.hint == hint


# --- Stop notes -----------------------------------------------------------------------

DROUGHT = "stopped after 100 pages without a new product; 40 listed pages unread"
DEAD = "dropped 1 URL shape after 12 pages without a Product: /products/{slug}"


def test_stop_note_defaults_to_none():
    assert _result(StoreStatus.ok, False).stop_note is None


def test_stop_note_is_the_hint_of_a_partial_store():
    result = _auto_result(StoreStatus.partial, items=3, detection=None, stop_note=DROUGHT)
    assert result.hint == DROUGHT


def test_partial_not_detected_store_with_items_gets_its_stop_note_alone():
    result = _auto_result(StoreStatus.partial, items=3, stop_note=DROUGHT)
    assert result.hint == DROUGHT


@pytest.mark.parametrize(
    ("kwargs", "hint"),
    [
        ({"suggested_platform": "woocommerce"}, "looks like WooCommerce"),
        ({"via_proxy": True, "status": StoreStatus.no_response}, "requests went through"),
        (
            {"query_disallowed": True, "status": StoreStatus.robots_blocked},
            "the store's robots.txt disallows URLs with query strings",
        ),
        (
            {"products_from": "acme.myshopify.com", "platform": "shopify"},
            "products came from acme.myshopify.com",
        ),
        (
            {"detection": "failed", "status": StoreStatus.forbidden},
            "platform detection reached no verdict",
        ),
        (
            {"detection": "detected", "platform": "magento", "status": StoreStatus.not_found},
            "platform detection chose Magento",
        ),
    ],
)
def test_earlier_hints_win_over_the_stop_note(kwargs, hint):
    result = _auto_result(
        **{"status": StoreStatus.error, "detection": None, **kwargs}, stop_note=DEAD
    )
    assert result.hint.startswith(hint)
    assert DEAD not in result.hint


def test_not_detected_hint_gets_the_stop_note_appended():
    result = _auto_result(StoreStatus.error, stop_note=DEAD)
    assert result.hint == f"{NOT_DETECTED_HINT}; {DEAD}"


def test_not_detected_hint_with_a_note_gets_the_stop_note_appended():
    note = "the WooCommerce probe was refused (403)"
    result = _auto_result(StoreStatus.error, detection_note=note, stop_note=DEAD)
    assert result.hint == (
        f"{NOT_DETECTED_HINT} ({note}); name its platform if you know it; {DEAD}"
    )


def test_not_detected_bail_hint_gets_the_stop_note_appended():
    result = _auto_result(StoreStatus.error, finish_reason="bail", stop_note=DEAD)
    assert result.hint.startswith("no platform detected; read as a generic store, then")
    assert result.hint.endswith(f"; {DEAD}")


# --- A detected store read as generic -------------------------------------------------

READ_AS_GENERIC = f"{NO_TOKEN_NOTE}; read as a generic store"
READ_AS_GENERIC_FAILED = (
    f"{READ_AS_GENERIC} after 1.2s of detection; name the store's platform if the detection "
    "is wrong"
)


def _tokenless_result(status, items=0, **kwargs):
    kwargs = {"detection_note": NO_TOKEN_NOTE, "detection_seconds": 1.2, **kwargs}
    return _auto_result(status, items, detection="detected", **kwargs)


@pytest.mark.parametrize(
    ("status", "items", "finish_reason"),
    [
        (StoreStatus.ok, 3, "finished"),
        (StoreStatus.ok, 1, "item_limit"),
        (StoreStatus.partial, 3, "bail"),
        (StoreStatus.error, 3, "error"),
        (StoreStatus.empty, 0, "finished"),
        (StoreStatus.error, 0, "shutdown"),
        (StoreStatus.stopped, 0, "shutdown"),
        (StoreStatus.stopped, 0, "closed"),
    ],
)
def test_detected_store_read_as_generic_says_why(status, items, finish_reason):
    result = _tokenless_result(status, items, finish_reason=finish_reason)
    assert result.hint == READ_AS_GENERIC


@pytest.mark.parametrize(
    ("status", "finish_reason"),
    [(StoreStatus.robots_blocked, "finished"), (StoreStatus.error, "error")],
)
def test_detected_store_read_as_generic_that_failed_says_to_name_the_platform(
    status, finish_reason
):
    result = _tokenless_result(status, finish_reason=finish_reason)
    assert result.hint == READ_AS_GENERIC_FAILED


def test_detected_store_read_as_generic_that_timed_out_says_to_raise_bail():
    result = _tokenless_result(StoreStatus.timed_out, finish_reason="bail")
    assert result.hint == (
        f"{READ_AS_GENERIC} after 1.2s of detection, then scraping found no item within "
        "bail; raise bail"
    )


@pytest.mark.parametrize(
    ("status", "items", "hint"),
    [(StoreStatus.partial, 3, READ_AS_GENERIC), (StoreStatus.error, 0, READ_AS_GENERIC_FAILED)],
)
def test_detected_store_read_as_generic_gets_the_stop_note_appended(status, items, hint):
    result = _tokenless_result(status, items, stop_note=DROUGHT)
    assert result.hint == f"{hint}; {DROUGHT}"


@pytest.mark.parametrize(
    "kwargs",
    [
        {
            "status": StoreStatus.no_response,
            "via_proxy": True,
            "responses_by_status": {407: 1},
            "finish_reason": "bail",
        },
        {"status": StoreStatus.no_response, "via_proxy": True},
        {"status": StoreStatus.error, "challenge": "managed", "finish_reason": "bail"},
    ],
    ids=["proxy 407", "proxy unreachable", "challenge"],
)
def test_proxy_and_challenge_hints_come_before_why_a_store_was_read_as_generic(kwargs):
    result = _tokenless_result(**kwargs)
    # The same store read by its own platform: that hint has no reason to append
    other = dataclasses.replace(result, platform="bigcommerce", detection_note=None)
    assert other.hint.startswith(
        ("the proxy", "requests went through a proxy", "the store answered")
    )
    assert NO_TOKEN_NOTE not in other.hint
    assert result.hint == f"{other.hint}; {READ_AS_GENERIC}"


def test_challenge_only_detections_homepage_got_is_left_out_of_the_generic_reason():
    result = _tokenless_result(
        StoreStatus.error, challenge="managed", challenged_homepage_only=True
    )
    assert result.hint == READ_AS_GENERIC_FAILED
