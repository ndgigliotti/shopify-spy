"""Proxy lists: parsing the lines of a proxy file or list into proxy URLs.

Proxy lines carry credentials, so nothing here puts a line's text in an error:
errors name the source, the 1-based line number and the reason only.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from shopify_spy._fetch import proxy_label, validate_proxy

SESSION = "{session}"
ACCEPTED_FORMS = "scheme://user:pass@host:port, user:pass@host:port, host:port, host:port:user:pass"


@dataclass(frozen=True)
class ProxyLine:
    """One proxy from a list."""

    # 0-based among proxy lines, for assignment only
    index: int
    # 1-based in the source, blank and comment lines counted: what errors, logs
    # and StoreResult.proxy_line show
    line: int
    # A proxy URL, possibly with {session} in its credentials
    template: str = field(repr=False)
    label: str
    has_session: bool

    def url(self, session: str | None = None) -> str:
        """The proxy URL with ``{session}`` replaced by ``session``."""
        if session is None:
            return self.template
        return self.template.replace(SESSION, session)


class _LineError(Exception):
    """A line's rejection reason, which never quotes the line."""


def _is_port(text: str) -> bool:
    return text.isascii() and text.isdigit() and 1 <= int(text) <= 65535


def _quote(text: str) -> str:
    return SESSION.join(urllib.parse.quote(part, safe="") for part in text.split(SESSION))


def _line_url(text: str) -> str:
    """The proxy URL a line stands for: a URL as given, or one of the scheme-less forms."""
    if "://" in text:
        return text
    if "@" in text or text.startswith("["):
        return f"http://{text}"
    fields = text.split(":", 3)
    if len(fields) == 2:
        return f"http://{text}"
    if len(fields) == 4 and _is_port(fields[1]):
        host, port, user, password = fields
        return f"http://{_quote(user)}:{_quote(password)}@{host}:{port}"
    raise _LineError(
        "not an accepted form (user:pass:host:port is ambiguous, "
        "and an IPv6 host needs URL form with brackets)"
    )


def _check_url(template: str) -> None:
    # validate_proxy's message holds the redacted URL, which may still show text
    # from a line it couldn't parse, so only its verdict is kept
    try:
        validate_proxy(template.replace(SESSION, "s0"))
    except ValueError:
        raise _LineError(
            "not a usable http://, https://, socks5:// or socks5h:// URL with a host"
        ) from None
    hostport = template.partition("://")[2].rpartition("@")[2]
    if SESSION in hostport:
        raise _LineError(f"{SESSION} may only appear in the username or password")
    port = urllib.parse.urlsplit(f"//{hostport}").port
    if port == 0:
        raise _LineError("port must be 1-65535")


def parse_proxy_lines(lines: Iterable[str], source: str) -> tuple[ProxyLine, ...]:
    """Parse proxy lines; raise ValueError naming ``source`` and the line, never its text.

    Blank lines and lines starting with ``#`` are skipped (whole-line comments only,
    since a password may hold ``#``). A leading byte-order mark, surrounding
    whitespace (CR included) and one trailing ``;`` are stripped.
    """
    proxies: list[ProxyLine] = []
    for number, raw in enumerate(lines, 1):
        text = (raw.removeprefix("\ufeff") if number == 1 else raw).strip()
        if not text or text.startswith("#"):
            continue
        try:
            if not proxies and text.startswith("{"):
                raise _LineError("looks like a JSON error response, not a proxy list")
            template = _line_url(text.removesuffix(";"))
            _check_url(template)
        except _LineError as exc:
            raise ValueError(
                f"{source} line {number}: {exc}; accepted forms: {ACCEPTED_FORMS}"
            ) from None
        proxies.append(
            ProxyLine(
                index=len(proxies),
                line=number,
                template=template,
                label=proxy_label(template.replace(SESSION, "s0")),
                has_session=SESSION in template,
            )
        )
    if not proxies:
        raise ValueError(f"{source}: no proxies")
    return tuple(proxies)


def read_proxy_file(path: Path) -> list[str]:
    """The lines of a proxy file (UTF-8, an optional byte-order mark dropped)."""
    try:
        return path.expanduser().read_text(encoding="utf-8-sig").splitlines()
    except UnicodeDecodeError:
        raise ValueError(f"can't read the proxy file {path}: not UTF-8 text") from None
    except OSError as exc:
        raise ValueError(f"can't read the proxy file {path}: {exc.strerror or exc}") from None
