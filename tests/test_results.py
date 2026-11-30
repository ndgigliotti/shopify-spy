"""Diagnosis edge cases that are awkward to reach through a real scrape."""

from collections import Counter

import pytest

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


def _auto_result(status, items=0, detection="not_detected", **kwargs):
    return StoreResult(
        input_url="a.com",
        url="https://a.com",
        store="a.com",
        platform="generic",
        items=items,
        status=status,
        complete=True,
        detection=detection,
        **{"finish_reason": "finished", **kwargs},
    )


@pytest.mark.parametrize(
    ("status", "items"),
    [(StoreStatus.robots_blocked, 0), (StoreStatus.empty, 0), (StoreStatus.error, 3)],
)
def test_not_detected_hint_on_a_failed_or_empty_store(status, items):
    assert _auto_result(status, items).hint == NOT_DETECTED_HINT


def test_no_not_detected_hint_once_a_generic_store_has_items():
    assert _auto_result(StoreStatus.ok, items=3).hint is None


@pytest.mark.parametrize("detection", [None, "detected"])
def test_no_detection_hint_without_a_doubtful_or_missing_verdict(detection):
    assert _auto_result(StoreStatus.not_found, detection=detection).hint is None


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
