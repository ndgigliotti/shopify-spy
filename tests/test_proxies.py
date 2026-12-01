"""Tests for proxy lists: parsing lines into proxy URLs without leaking credentials."""

import logging
import re
from pathlib import Path

import pytest

from shopify_spy._fetch import (
    PROXY_SCHEMES,
    FetchProxyAuthError,
    FetchProxyUnreachable,
    proxy_label,
)
from shopify_spy._proxies import (
    REFUSED_CREDENTIALS,
    UNREACHABLE,
    ProxyLine,
    ProxyPool,
    ProxyRoute,
    parse_proxy_lines,
    read_proxy_file,
)

USER = "u1ser"
PASSWORD = "s3cret:pw"


def parse_one(line: str) -> ProxyLine:
    (proxy,) = parse_proxy_lines([line], "proxies")
    return proxy


@pytest.mark.parametrize("scheme", PROXY_SCHEMES)
def test_url_lines_are_kept_as_given(scheme):
    proxy = parse_one(f"{scheme}://user:pass@gw.example:8080")
    assert proxy.url() == f"{scheme}://user:pass@gw.example:8080"
    assert proxy.label == f"{scheme}://gw.example:8080"
    assert not proxy.has_session


@pytest.mark.parametrize(
    ("line", "url"),
    [
        ("user:pass@gw.example:8080", "http://user:pass@gw.example:8080"),
        ("gw.example:8080", "http://gw.example:8080"),
        ("[::1]:8080", "http://[::1]:8080"),
        (
            "http://user:pass@[2001:db8::1]:8080",  # kingfisher:ignore
            "http://user:pass@[2001:db8::1]:8080",  # kingfisher:ignore
        ),
        ("gw.example:8080:user:pass", "http://user:pass@gw.example:8080"),
        ("gw.example:8080:user:pa:ss", "http://user:pa%3Ass@gw.example:8080"),
        ("gw.example:8080:us r:p/w#1", "http://us%20r:p%2Fw%231@gw.example:8080"),
        ("gw.example:8080:user:p@ss", "http://user:p%40ss@gw.example:8080"),
        ("user:123:4@gw.example:5", "http://user:123:4@gw.example:5"),
        (
            "login:password@10.0.0.1:3128;",  # kingfisher:ignore
            "http://login:password@10.0.0.1:3128",  # kingfisher:ignore
        ),
        ("socks5://login:password@host:1080", "socks5://login:password@host:1080"),
        ("  gw.example:8080  ", "http://gw.example:8080"),
    ],
)
def test_line_forms(line, url):
    assert parse_one(line).url() == url


def test_ipv6_label_is_bracketed():
    assert parse_one("http://u:p@[2001:db8::1]:8080").label == "http://[2001:db8::1]:8080"


def test_blank_and_comment_lines_are_skipped_but_counted():
    proxies = parse_proxy_lines(
        ["# exported list", "", "   ", "a.example:1", "#b.example:2", "c.example:3"], "proxies"
    )
    assert [(p.index, p.line, p.label) for p in proxies] == [
        (0, 4, "http://a.example:1"),
        (1, 6, "http://c.example:3"),
    ]


def test_crlf_line_endings():
    proxies = parse_proxy_lines(["a.example:1\r", "\r", "b.example:2;\r"], "proxies")
    assert [p.url() for p in proxies] == ["http://a.example:1", "http://b.example:2"]


def test_leading_byte_order_mark_is_stripped():
    assert parse_one("﻿a.example:1").url() == "http://a.example:1"


def test_byte_order_mark_reads_the_same_from_file_and_text(tmp_path):
    path = tmp_path / "proxies.txt"
    path.write_bytes("﻿a.example:1\r\nb.example:2:u:p\r\n".encode())
    from_file = parse_proxy_lines(read_proxy_file(path), "file")
    from_text = parse_proxy_lines(path.read_text(encoding="utf-8").splitlines(), "file")
    assert from_file == from_text
    assert [p.url() for p in from_file] == ["http://a.example:1", "http://u:p@b.example:2"]


def test_only_one_trailing_semicolon_is_stripped():
    with pytest.raises(ValueError, match="proxies line 1: "):
        parse_one("a.example:1;;")


@pytest.mark.parametrize(
    "line",
    [
        "http://{session}:p@gw:1",  # kingfisher:ignore
        "http://u-{session}:p-{session}@gw:1",  # kingfisher:ignore
    ],
)
def test_session_placeholder_in_credentials(line):
    proxy = parse_one(line)
    assert proxy.has_session
    assert proxy.url("ab12cd34") == line.replace("{session}", "ab12cd34")
    assert proxy.label == "http://gw:1"


def test_session_placeholder_survives_credential_encoding():
    proxy = parse_one("gw.example:8080:user-session-{session}:p:w")
    assert proxy.template == "http://user-session-{session}:p%3Aw@gw.example:8080"
    assert proxy.url("x1") == "http://user-session-x1:p%3Aw@gw.example:8080"


def test_template_is_not_in_repr():
    assert PASSWORD not in repr(parse_one(f"http://{USER}:{PASSWORD}@gw:1"))


# Each rejection path, with the credentials the error must never show
REJECTED = [
    pytest.param(f"{USER}:{PASSWORD}:gw.example:8080", "ambiguous", id="user:pass:host:port"),
    pytest.param(f"{USER}:pw:gw.example:8080", "ambiguous", id="user:pass:host:port-plain"),
    pytest.param(f"2001:db8::1:8080:{USER}:{PASSWORD}", "IPv6", id="unbracketed-ipv6"),
    pytest.param(f"http://{USER}:{PASSWORD}@2001:db8::1:8080", "usable", id="unbracketed-ipv6-url"),
    pytest.param(f"http://{USER}:{PASSWORD}@gw.example:0", "1-65535", id="port-0"),
    pytest.param(f"http://{USER}:{PASSWORD}@gw.example:65536", "usable", id="port-65536"),
    pytest.param(f"gw.example:70000:{USER}:{PASSWORD}", "accepted form", id="bad-port-colon"),
    pytest.param(f"{USER}:{PASSWORD}@gw.example:99999", "usable", id="bad-port-at"),
    pytest.param(f"socks4://{USER}:{PASSWORD}@gw.example:1080", "usable", id="unknown-scheme"),
    pytest.param(f"ftp://{USER}:{PASSWORD}@gw.example:21", "usable", id="ftp"),
    pytest.param(f"http://{USER}:{PASSWORD}@{{session}}.gw:1", "{session}", id="session-in-host"),
    pytest.param(f"http://{USER}:{PASSWORD}@gw:{{session}}", "usable", id="session-in-port"),
    pytest.param(f"gw.example:{{session}}:{USER}:{PASSWORD}", "accepted form", id="session-port"),
    pytest.param(f'{{"error": "bad login {USER} {PASSWORD}"}}', "JSON", id="json-body"),
    pytest.param(f"{USER}:{PASSWORD}@gw.example:1;;", "usable", id="double-semicolon"),
    pytest.param(f"http://{USER}:{PASSWORD}@", "usable", id="no-host"),
]


@pytest.mark.parametrize(("line", "reason"), REJECTED)
def test_rejected_lines_name_source_and_line_without_credentials(line, reason):
    with pytest.raises(ValueError) as caught:
        parse_proxy_lines(["# header", "", line], "--proxy-file proxies.txt")
    message = str(caught.value)
    assert message.startswith("--proxy-file proxies.txt line 3: ")
    assert reason in message
    assert "accepted forms: scheme://user:pass@host:port" in message
    for secret in (USER, "s3cret", PASSWORD, line):
        assert secret not in message
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__


def test_json_body_is_rejected_only_as_the_first_proxy_line():
    with pytest.raises(ValueError, match="line 2: looks like a JSON error response"):
        parse_proxy_lines(["# exported", '{"status": "error"}', "gw:1"], "proxies")
    with pytest.raises(ValueError, match="line 2: not an accepted form"):
        parse_proxy_lines(["gw:1", "{oops}"], "proxies")
    (proxy,) = parse_proxy_lines(["{session}:token@gw.example:7000"], "proxies")
    assert proxy.has_session


def test_later_bad_line_reports_its_own_number():
    with pytest.raises(ValueError, match=r"^proxies line 3: "):
        parse_proxy_lines(["gw:1", "# ok", f"{USER}:{PASSWORD}:gw:1"], "proxies")


@pytest.mark.parametrize("lines", [[], ["", "# only comments", "  "]])
def test_empty_list_is_rejected(lines):
    with pytest.raises(ValueError, match=r"^network.proxies: no proxies$"):
        parse_proxy_lines(lines, "network.proxies")


def test_read_proxy_file_expands_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows expanduser reads this
    (tmp_path / "proxies.txt").write_text("gw:1\n# c\n")
    assert read_proxy_file(Path("~/proxies.txt")) == ["gw:1", "# c"]


def test_read_proxy_file_rejects_non_utf8_without_contents(tmp_path):
    path = tmp_path / "proxies.txt"
    path.write_bytes(b"gw:1:" + USER.encode() + b":\xff\xfe" + PASSWORD.encode())
    with pytest.raises(ValueError, match="can't read the proxy file .*: not UTF-8 text") as caught:
        read_proxy_file(path)
    assert USER not in str(caught.value)
    assert "s3cret" not in str(caught.value)


def test_read_proxy_file_rejects_unreadable(tmp_path):
    with pytest.raises(ValueError, match="can't read the proxy file .*missing.txt: "):
        read_proxy_file(tmp_path / "missing.txt")
    with pytest.raises(ValueError, match="can't read the proxy file "):
        read_proxy_file(tmp_path)


@pytest.mark.parametrize(
    ("url", "label"),
    [
        ("http://u:p@gw.example:8080", "http://gw.example:8080"),
        ("SOCKS5://u@GW.example:1080", "socks5://gw.example:1080"),
        ("https://tok/en?x#y@gw:443", "https://gw:443"),
        ("http://gw.example", "http://gw.example"),
        ("http://u:p@[::1]:3128", "http://[::1]:3128"),
        ("http://u:p@gw:bad", "http://"),
    ],
)
def test_proxy_label(url, label):
    assert proxy_label(url) == label


# ProxyPool and StoreProxy


def make_pool(*lines: str) -> ProxyPool:
    return ProxyPool(parse_proxy_lines(lines or ("127.0.0.1:8001", "127.0.0.1:8002"), "proxies"))


THREE = ("127.0.0.1:8001", "127.0.0.1:8002", "127.0.0.1:8003")
SESSION_LINE = "http://user-session-{session}:s3cret@127.0.0.1:8009"  # kingfisher:ignore


def test_empty_pool_is_rejected():
    with pytest.raises(ValueError):
        ProxyPool(())


def test_stores_are_assigned_round_robin_by_input_position():
    pool = make_pool(*THREE)
    assert [pool.assign(i).current.line.index for i in range(7)] == [0, 1, 2, 0, 1, 2, 0]


def test_assignment_skips_benched_lines_forward():
    pool = make_pool(*THREE)
    pool.bench(pool.lines[1], UNREACHABLE)
    assert [pool.assign(i).current.line.index for i in range(3)] == [0, 2, 2]
    pool.bench(pool.lines[2], UNREACHABLE)
    assert pool.assign(2).current.line.index == 0


def test_assignment_with_every_line_benched_fails_at_send():
    pool = make_pool()
    for line in pool.lines:
        pool.bench(line, UNREACHABLE)
    proxy = pool.assign(0)
    assert proxy.ensure_live() is False
    assert proxy.changes == 0


def test_next_live_wraps_and_never_returns_its_own_line():
    pool = make_pool(*THREE)
    assert pool.next_live(0).index == 1
    assert pool.next_live(2).index == 0
    pool.bench(pool.lines[0], UNREACHABLE)
    assert pool.next_live(2).index == 1
    pool.bench(pool.lines[2], UNREACHABLE)
    assert pool.next_live(1) is None


def test_bench_is_idempotent_and_logs_once_without_credentials(caplog):
    pool = make_pool("http://u1ser:s3cret@127.0.0.1:8001", "127.0.0.1:8002")  # kingfisher:ignore
    with caplog.at_level(logging.DEBUG, logger="shopify_spy"):
        pool.bench(pool.lines[0], REFUSED_CREDENTIALS)
        pool.bench(pool.lines[0], UNREACHABLE)
    assert pool.benched == {0: REFUSED_CREDENTIALS}
    assert [r.getMessage() for r in caplog.records] == [
        "Benched the proxy on line 1 (http://127.0.0.1:8001) for the rest of the run: "
        "refused its credentials (407)"
    ]
    assert "s3cret" not in caplog.text and "u1ser" not in caplog.text


def test_benching_the_last_line_says_every_proxy_is_benched(caplog):
    pool = make_pool()
    with caplog.at_level(logging.WARNING, logger="shopify_spy"):
        pool.bench(pool.lines[0], UNREACHABLE)
        assert "Every proxy in the list is benched" not in caplog.text
        pool.bench(pool.lines[1], UNREACHABLE)
        pool.bench(pool.lines[1], UNREACHABLE)
    assert caplog.text.count("Every proxy in the list is benched") == 1


@pytest.mark.parametrize(
    "reasons, error",
    [
        ((UNREACHABLE, REFUSED_CREDENTIALS), FetchProxyAuthError),
        ((REFUSED_CREDENTIALS, UNREACHABLE), FetchProxyUnreachable),
        ((REFUSED_CREDENTIALS, "timed out"), FetchProxyUnreachable),
    ],
)
def test_exhausted_error_follows_the_last_bench(reasons, error):
    pool = make_pool()
    for line, reason in zip(pool.lines, reasons, strict=True):
        pool.bench(line, reason)
    exc = pool.exhausted_error()
    assert type(exc) is error
    assert str(exc) == "every proxy in the list is benched"


def test_one_stores_failures_never_bench_a_line():
    pool = make_pool()
    line = pool.lines[0]
    for _ in range(5):
        pool.failed(line, 0, "timed out")
    assert pool.is_live(line)


def test_failures_from_two_stores_bench_a_line():
    pool = make_pool()
    line = pool.lines[0]
    pool.failed(line, 0, "timed out")
    pool.failed(line, 3, "failed (curl 97)")
    assert pool.benched == {0: "failed (curl 97)"}
    assert pool.is_live(pool.lines[1])


def test_a_response_resets_the_failure_count():
    pool = make_pool()
    line = pool.lines[0]
    pool.failed(line, 0, "timed out")
    pool.answered(line)
    pool.failed(line, 1, "timed out")
    assert pool.is_live(line)
    pool.failed(line, 2, "timed out")
    assert not pool.is_live(line)


def test_failures_are_counted_per_line():
    pool = make_pool()
    pool.failed(pool.lines[0], 0, "timed out")
    pool.failed(pool.lines[1], 1, "timed out")
    assert pool.benched == {}


def test_rotate_moves_to_the_next_live_line_and_counts():
    pool = make_pool(*THREE)
    proxy = pool.assign(1)
    pool.bench(pool.lines[2], UNREACHABLE)
    assert proxy.rotate() is True
    assert proxy.current.line.index == 0
    assert proxy.changes == 1


def test_refusing_the_switched_to_route_stops_switching():
    pool = make_pool()
    proxy = pool.assign(0)
    first = proxy.current
    proxy.refused(first)  # not on trial: nothing stops
    assert proxy.rotates
    assert proxy.rotate()
    second = proxy.current
    proxy.refused(first)  # a late refusal of the old route
    assert not proxy.stopped
    proxy.refused(second)
    assert proxy.stopped
    assert not proxy.rotates
    assert proxy.rotate() is False
    assert proxy.current == second
    assert proxy.changes == 1


def test_an_answer_clears_the_trial():
    pool = make_pool()
    proxy = pool.assign(0)
    first = proxy.current
    proxy.rotate()
    second = proxy.current
    proxy.answered(first)  # the old route's answer proves nothing about the new one
    proxy.answered(second)
    proxy.refused(second)
    assert not proxy.stopped
    assert proxy.rotate()
    assert proxy.current.line == first.line
    assert proxy.changes == 2


def test_rotation_off_never_switches():
    pool = make_pool()
    proxy = pool.assign(0, rotation=False)
    assert not proxy.rotates
    assert proxy.rotate() is False
    assert proxy.changes == 0


def test_rotation_off_still_moves_off_a_benched_line():
    pool = make_pool()
    proxy = pool.assign(0, rotation=False)
    pool.bench(pool.lines[0], REFUSED_CREDENTIALS)
    assert proxy.ensure_live() is True
    assert proxy.current.line.index == 1
    assert proxy.changes == 1


def test_a_single_line_without_session_has_nothing_to_rotate_to():
    pool = make_pool("127.0.0.1:8001")
    proxy = pool.assign(0)
    assert not proxy.rotates
    assert proxy.rotate() is False


def test_ensure_live_keeps_a_live_route():
    pool = make_pool()
    proxy = pool.assign(0)
    route = proxy.current
    assert proxy.ensure_live() is True
    assert proxy.current is route
    assert proxy.changes == 0


SESSION_ID = re.compile(r"user-session-([a-z0-9]{8}):")


def session_of(route: ProxyRoute) -> str:
    match = SESSION_ID.search(route.url)
    assert match is not None
    return match.group(1)


def test_session_ids_differ_per_store_on_the_same_line():
    pool = make_pool(SESSION_LINE)
    a, b = pool.assign(0), pool.assign(1)
    assert a.current.line == b.current.line
    assert session_of(a.current) != session_of(b.current)
    assert "{session}" not in a.current.url


def test_rotate_on_a_session_line_renews_the_session_in_place():
    pool = make_pool(SESSION_LINE, "127.0.0.1:8002")
    proxy = pool.assign(0)
    before = proxy.current
    assert proxy.rotate()
    assert proxy.current.line == before.line
    assert session_of(proxy.current) != session_of(before)
    assert proxy.changes == 1
    proxy.refused(proxy.current)
    assert proxy.stopped


def test_a_single_session_line_rotates():
    pool = make_pool(SESSION_LINE)
    assert pool.assign(0).rotates


def test_a_benched_session_line_rotates_to_the_next_line():
    pool = make_pool(SESSION_LINE, "127.0.0.1:8002")
    proxy = pool.assign(0)
    pool.bench(pool.lines[0], UNREACHABLE)
    assert proxy.rotate()
    assert proxy.current.line.index == 1
    assert proxy.current.session is None


def test_moving_onto_a_session_line_gets_a_fresh_id():
    pool = make_pool("127.0.0.1:8001", SESSION_LINE)
    proxy = pool.assign(0)
    pool.bench(pool.lines[0], UNREACHABLE)
    assert proxy.ensure_live()
    session_of(proxy.current)


def test_route_repr_hides_the_session_and_credentials():
    pool = make_pool(SESSION_LINE)
    proxy = pool.assign(0)
    session = session_of(proxy.current)
    for text in (repr(proxy.current), repr(proxy), repr(proxy.snapshot())):
        assert session not in text
        assert "s3cret" not in text


def test_snapshot_restores_route_and_trial_but_not_changes():
    pool = make_pool(*THREE)
    proxy = pool.assign(0)
    first = proxy.current
    snapshot = proxy.snapshot()
    proxy.rotate()
    proxy.refused(proxy.current)
    assert proxy.stopped
    proxy.restore(snapshot)
    assert proxy.current == first
    assert not proxy.stopped
    assert proxy.changes == 1
    assert proxy.rotate()
    assert proxy.current.line.index == 1
    assert proxy.changes == 2


def test_restored_route_on_a_benched_line_moves_on_at_send():
    pool = make_pool()
    proxy = pool.assign(0)
    snapshot = proxy.snapshot()
    proxy.rotate()
    pool.bench(pool.lines[0], UNREACHABLE)
    proxy.restore(snapshot)
    assert pool.benched == {0: UNREACHABLE}
    assert proxy.ensure_live()
    assert proxy.current.line.index == 1
    assert proxy.changes == 2
