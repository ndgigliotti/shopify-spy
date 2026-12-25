"""Proxy lists: parsing a proxy file or list, and spreading a run's stores over it.

Proxy lines carry credentials, so nothing here puts a line's text in an error or
a log record: errors name the source, the 1-based line number and the reason
only, and logs name a proxy by its line number and ``scheme://host:port``.
"""

from __future__ import annotations

import logging
import secrets
import string
import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from shopify_spy._fetch import (
    FetchError,
    FetchProxyAuthError,
    FetchProxyUnreachable,
    proxy_label,
    validate_proxy,
)

logger = logging.getLogger("shopify_spy")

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
    fields = text.split(":", 3)
    # Before the @ test: a password here may hold @, and in user:pass@host:port an @
    # comes before the last field
    if len(fields) == 4 and _is_port(fields[1]) and "@" not in ":".join(fields[:3]):
        host, port, user, password = fields
        return f"http://{_quote(user)}:{_quote(password)}@{host}:{port}"
    if "@" in text or text.startswith("[") or len(fields) == 2:
        return f"http://{text}"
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
            if not proxies and text.startswith("{") and not text.startswith(SESSION):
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


# Bench reasons
REFUSED_CREDENTIALS = "refused its credentials (407)"
UNREACHABLE = "couldn't be reached"
TIMED_OUT = "timed out"
PROXY_FAILED = "failed (curl 97)"
TLS_FAILED = "TLS failed"

# Timeouts and other ambiguous failures through a line bench it only once this
# many distinct stores saw them with no response through it in between, so one
# store that hangs (or has a bad certificate) never benches a healthy line
PROXY_FAILURE_STORES = 2

_SESSION_CHARS = string.ascii_lowercase + string.digits
_SESSION_LENGTH = 8


def _session_id() -> str:
    return "".join(secrets.choice(_SESSION_CHARS) for _ in range(_SESSION_LENGTH))


@dataclass(frozen=True)
class ProxyRoute:
    """A proxy line and, on a ``{session}`` line, the session id sent through it."""

    line: ProxyLine
    session: str | None = field(default=None, repr=False)

    @property
    def url(self) -> str:
        return self.line.url(self.session)


def _route(line: ProxyLine) -> ProxyRoute:
    return ProxyRoute(line, _session_id() if line.has_session else None)


class ProxyPool:
    """A run's proxy lines and which of them are benched for the rest of the run."""

    def __init__(self, lines: Iterable[ProxyLine]) -> None:
        self.lines = tuple(lines)
        if not self.lines:
            raise ValueError("a proxy pool needs at least one line")
        self.benched: dict[int, str] = {}
        # Per line index, the stores whose requests failed ambiguously through it
        # since its last response
        self._failures: dict[int, set[int]] = {}

    def is_live(self, line: ProxyLine) -> bool:
        return line.index not in self.benched

    def assign(self, store_index: int, rotation: bool = True) -> StoreProxy:
        """The proxy state of the store at ``store_index`` in input order."""
        line = self.lines[store_index % len(self.lines)]
        if not self.is_live(line):
            line = self.next_live(line.index) or line
        return StoreProxy(self, store_index, _route(line), rotation=rotation)

    def next_live(self, after: int) -> ProxyLine | None:
        """The first live line after index ``after`` in list order, wrapping, never
        ``after`` itself; None if there is none."""
        n = len(self.lines)
        for step in range(1, n):
            line = self.lines[(after + step) % n]
            if self.is_live(line):
                return line
        return None

    def bench(self, line: ProxyLine, reason: str) -> None:
        """Stop using ``line`` for the rest of the run; a second call does nothing."""
        if not self.is_live(line):
            return
        self.benched[line.index] = reason
        self._failures.pop(line.index, None)
        logger.warning(
            "Benched the proxy on line %d (%s) for the rest of the run: %s",
            line.line,
            line.label,
            reason,
        )
        if len(self.benched) == len(self.lines):
            logger.warning("Every proxy in the list is benched")

    def failed(self, line: ProxyLine, store_index: int, reason: str) -> None:
        """A request of the store timed out or failed ambiguously through ``line``."""
        if not self.is_live(line):
            return
        stores = self._failures.setdefault(line.index, set())
        stores.add(store_index)
        if len(stores) >= PROXY_FAILURE_STORES:
            self.bench(line, reason)

    def answered(self, line: ProxyLine) -> None:
        """A response came back through ``line``, so it forwards."""
        self._failures.pop(line.index, None)

    def exhausted_error(self) -> FetchError:
        """The error a request gets once every line is benched, of the last bench's kind."""
        message = "every proxy in the list is benched"
        # benched keeps insertion order and bench never rewrites a line's reason
        if next(reversed(self.benched.values()), None) == REFUSED_CREDENTIALS:
            return FetchProxyAuthError(message)
        return FetchProxyUnreachable(message)


@dataclass(frozen=True)
class ProxySnapshot:
    """A store's route and trial, as ``StoreProxy.snapshot`` saved them."""

    current: ProxyRoute
    on_trial: ProxyRoute | None
    stopped: bool


class StoreProxy:
    """A store's proxy: one route for its run, switched only after a refusal or a bench.

    Like ``IdentityPool``, a switch tests whether a refusal is specific to the
    proxy (or the gateway session). If the switched-to route is refused before it
    is answered normally, the block isn't, and the store stops switching proxies.
    """

    def __init__(
        self, pool: ProxyPool, store_index: int, current: ProxyRoute, rotation: bool = True
    ) -> None:
        self.pool = pool
        self.store_index = store_index
        self.current = current
        self.rotation = rotation
        self.changes = 0  # proxy or session switches, refusal or bench
        self.stopped = False  # a switched-to route was refused
        # The route switched to, until it is answered normally
        self._on_trial: ProxyRoute | None = None

    def __repr__(self) -> str:
        return (
            f"StoreProxy(store_index={self.store_index}, line={self.current.line.line}, "
            f"changes={self.changes}, stopped={self.stopped})"
        )

    def _can_renew_session(self) -> bool:
        line = self.current.line
        return line.has_session and self.pool.is_live(line)

    def _rotation_target(self) -> ProxyLine | None:
        """The line a switch goes to: the current one for a fresh session, else the
        next live one; None if switching is off or there is nothing to switch to."""
        if not self.rotation or self.stopped:
            return None
        if self._can_renew_session():
            return self.current.line
        return self.pool.next_live(self.current.line.index)

    @property
    def rotates(self) -> bool:
        return self._rotation_target() is not None

    @property
    def on_trial(self) -> ProxyRoute | None:
        return self._on_trial

    def answered(self, route: ProxyRoute) -> None:
        """``route`` got a normal answer: a refusal it had escaped was about the proxy."""
        if route == self._on_trial:
            self._on_trial = None

    def refused(self, route: ProxyRoute) -> None:
        """``route`` was refused; refusing a switched-to route stops the switches."""
        if route == self._on_trial:
            self.stopped = True

    def rotate(self) -> bool:
        """Switch to a fresh session on a ``{session}`` line, else to the next live
        line; False if switching is off or there is nothing to switch to."""
        line = self._rotation_target()
        if line is None:
            return False
        self.current = _route(line)
        self._on_trial = self.current
        self.changes += 1
        return True

    def ensure_live(self) -> bool:
        """Move off a benched line to the next live one; False when none is live."""
        if self.pool.is_live(self.current.line):
            return True
        line = self.pool.next_live(self.current.line.index)
        if line is None:
            return False
        self.current = _route(line)
        self.changes += 1
        return True

    def snapshot(self) -> ProxySnapshot:
        return ProxySnapshot(self.current, self._on_trial, self.stopped)

    def restore(self, snapshot: ProxySnapshot) -> None:
        """Put back a snapshot's route and trial; switches and benches stay counted,
        and a route on a since-benched line is moved on by the next ``ensure_live``."""
        self.current = snapshot.current
        self._on_trial = snapshot.on_trial
        self.stopped = snapshot.stopped
