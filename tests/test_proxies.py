"""Tests for proxy lists: parsing lines into proxy URLs without leaking credentials."""

from pathlib import Path

import pytest

from shopify_spy._fetch import PROXY_SCHEMES, proxy_label
from shopify_spy._proxies import ProxyLine, parse_proxy_lines, read_proxy_file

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
        ("http://user:pass@[2001:db8::1]:8080", "http://user:pass@[2001:db8::1]:8080"),
        ("gw.example:8080:user:pass", "http://user:pass@gw.example:8080"),
        ("gw.example:8080:user:pa:ss", "http://user:pa%3Ass@gw.example:8080"),
        ("gw.example:8080:us r:p/w#1", "http://us%20r:p%2Fw%231@gw.example:8080"),
        ("login:password@10.0.0.1:3128;", "http://login:password@10.0.0.1:3128"),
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


@pytest.mark.parametrize("line", ["http://{session}:p@gw:1", "http://u-{session}:p-{session}@gw:1"])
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


def test_later_bad_line_reports_its_own_number():
    with pytest.raises(ValueError, match=r"^proxies line 3: "):
        parse_proxy_lines(["gw:1", "# ok", f"{USER}:{PASSWORD}:gw:1"], "proxies")


@pytest.mark.parametrize("lines", [[], ["", "# only comments", "  "]])
def test_empty_list_is_rejected(lines):
    with pytest.raises(ValueError, match=r"^network.proxies: no proxies$"):
        parse_proxy_lines(lines, "network.proxies")


def test_read_proxy_file_expands_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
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
