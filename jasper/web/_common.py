# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared helpers for the JTS web setup pages: routes, guards, CSRF, flash
cookies and responses. The page shell lives in `chrome.py`.

A wizard is one `WizardHandler` subclass holding two route tables of bare
`handler_fn(handler)` callables:

    _GET_ROUTES = {"/": _get_index, "/state": _get_state}
    _POST_ROUTES = {"/save": _post_save, "/clear": _post_clear}

    class _Handler(WizardHandler):
        get_routes = _GET_ROUTES
        post_routes = _POST_ROUTES

`_make_handler()` returns that class, and one `Page` row in `__main__.PAGES`
gives it its public path (docs/web-ia.md §6). A route sees its path without that
prefix.

A route returns its answer and the seam writes it. A JSON route returns the
payload, or `(payload, status)`. A form route returns
`Flash(text, tone, to, restart)`: a 303 with a banner on the page it lands on.
Either kind stops with `raise Refused(message, status, code)`, which a JSON
route answers as `{"error": message}` and a form route as a danger banner, or as
the page again with what the person typed when it names a `render`. None means
the route wrote its own answer (a page, a stream).

A file write belongs in `saving()` or `save_env_edit()`, which refuse with "Could
not save". Put nothing else inside: `URLError` and `TimeoutError` are `OSError`s,
and a network fault must never read as a failed save.

Unknown paths 404 before any guard, never revealing CSRF state. A prefix family
such as `/pair/<addr>/stream` sets `get_resolve`, a `path -> callable or None`
hook. It runs ahead of every guard, on a request that has proved nothing, so it
may only inspect the path string (no I/O, no state lookup). Wear
`@resolve_samples({...})` on that hook: the generic route pins drive one sample
path per prefix family, so a family that names no sample is pinned by nothing.

`post_guard = "header"` runs `guard_mutating_request` ahead of any body read,
and those POST bodies wear `@json_body`. `post_guard = "per-body"` lets each body declare
`@form_guarded` (token in the form body) or `@read_guarded` (read-only probe:
no token, cross-site navigations refused). A GET that changes state is a table
entry wrapped in `read_guarded(...)`, which composes the permissive read guard
to the strict one.

Every `<form method="post">` includes `{csrf_field_html(csrf_token)}`. Every
page that uses fetch() for state changes on a wizard route includes
`{csrf_meta_html(csrf_token)}` and sends the token with `jsonHeaders()` or
`csrfHeaders({...})` from `deploy/assets/shared/js/http.js`. "It's LAN-only" is no
reason to skip it: a cross-origin page can still submit
`<form action="http://jts.local/...">`. A POST that nginx sends to
jasper-control needs no token. See ADR-0451.
"""
from __future__ import annotations

import contextlib
import functools
import html
import http
import json
import logging
import os
import re
import secrets
import traceback
import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from typing import Any, ClassVar, Literal, get_args

from ..control.service_restart import (
    RestartOutcome,
    bonded_follower_active,
)
from ..identity.identity_state import management_read_allowed, mutating_request_allowed
from jasper.platform.atomic_io import locked_transform_env_file
from jasper.platform.log_event import log_event
from ..grouping import config as grouping_config, effective_role
from jasper.platform.secret_redaction import redact_secrets

logger = logging.getLogger(__name__)

_LOCAL_WEB_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,253}$")
_IPV4_HOST_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")
_API_KEY_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-.~]+$")

# A cookie and not a `?msg=…` on the redirect target: a post-save URL of its own
# is one more browser-history entry, so Back returns to the same page.
FLASH_COOKIE_NAME = "jts_flash"

# The `.banner--<tone>` a flash renders with.
FlashTone = Literal["ok", "info", "danger"]
FLASH_TONES = get_args(FlashTone)

# Double-submit CSRF token: a cookie that a state-changing POST repeats in its
# form or header. SameSite=Strict keeps the cookie off a cross-site request, so
# the token check fails and the answer is a 403.
CSRF_COOKIE_NAME = "jts_csrf"
CSRF_FORM_FIELD = "csrf_token"
_CSRF_TOKEN_BYTES = 32  # 43 base64-url-safe characters

_CTX_ATTR = "_jts_request_ctx"


def value_for_env(
    state: dict[str, str],
    env_var: str,
    default: str = "",
) -> str:
    """Resolve wizard state using the same precedence as its daemon.

    Only for keys an operator may also set in jasper.env: a key the wizard
    alone owns must be read from ``state`` only.
    """
    value = state.get(env_var, "").strip()
    if value:
        return value
    return os.environ.get(env_var, "") or default


# Group-readable, so the daemons that need a wizard-written env file can read it
# (the default is 0o600). The file inherits the group of its setgid directory:
# `jasper-secrets` for /var/lib/jasper-secrets (jasper-voice and jasper-web only),
# `jasper-intsecrets` for /var/lib/jasper-intsecrets (Spotify and Home Assistant).
SECRET_ENV_MODE = 0o640


def bonded_follower_leader_addr() -> str:
    try:
        return effective_role.effective_follower_leader_addr(grouping_config.load_config()) or ""
    except Exception:  # noqa: BLE001 — fail-open
        return ""


def local_web_host(value: str) -> str:
    """Return a canonical .local host for speaker web links, or "".

    Speaker-to-speaker state may carry raw addresses; UI links must not expose
    an IP link from pair state.
    """
    host = str(value or "").strip().rstrip(".")
    if not host or not _LOCAL_WEB_HOST_RE.match(host) or _IPV4_HOST_RE.match(host):
        return ""
    return host if host.endswith(".local") else f"{host}.local"


def bonded_follower_leader_web_url(path: str = "/") -> str:
    """Return the pair leader's web URL for UI hints, or empty if unknown."""
    host = local_web_host(bonded_follower_leader_addr())
    if not host:
        return ""
    clean_path = path if path.startswith("/") else f"/{path}"
    return f"http://{host}{clean_path}"


def pair_banner_html() -> str:
    """A notice for pages whose subject is parked while this speaker is a bonded
    follower; empty when it is not. Static text only (no untrusted values)."""
    if not bonded_follower_active():
        return ""
    return (
        '<div class="info-card info-card--accent" role="note">'
        "This speaker is part of a stereo pair. The assistant, sources, "
        "and leader-owned sound shaping run on the pair leader while paired "
        '(<a href="/sound/pair/">manage the pair</a>).</div>'
    )


# A deliberate skip is neither a restart nor a failure, so it adds no clause.
RESTART_CLAUSE = {
    RestartOutcome.RAN: " Voice daemon restarting.",
    RestartOutcome.SKIPPED: "",
    RestartOutcome.REFUSED: (
        " The voice daemon did not restart, so it is still running the old "
        "settings — save again, or check System."
    ),
}


def close_awaitable(awaitable: Any) -> None:
    """Release a coroutine no runner took ownership of, so the interpreter
    does not warn about one that was never awaited."""
    close = getattr(awaitable, "close", None)
    if callable(close):
        close()


# Upper bound on a wizard form body. nginx's own 1 MB cap does not cover a direct
# hit on the socket, where a bogus Content-Length must not allocate an unbounded
# read.
MAX_FORM_BODY_BYTES = 1024 * 1024


class JsonBodyError(ValueError):
    """Validation failure from :func:`read_json_object`."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def read_json_object(
    handler: BaseHTTPRequestHandler,
    *,
    max_bytes: int,
) -> dict[str, Any]:
    """Read one bounded UTF-8 JSON object from a stdlib request handler.

    Missing and zero Content-Length represent an empty object. A stream
    ``OSError`` stays distinct from ``JsonBodyError``.
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")

    raw_length = handler.headers.get("Content-Length") or "0"
    try:
        length = int(raw_length)
    except (TypeError, ValueError) as exc:
        raise JsonBodyError(
            "invalid_content_length",
            "Content-Length must be an integer",
        ) from exc
    if length < 0:
        raise JsonBodyError(
            "negative_content_length",
            "Content-Length must not be negative",
        )
    if length > max_bytes:
        raise JsonBodyError(
            "body_too_large",
            f"JSON body exceeds {max_bytes} bytes",
        )
    if length == 0:
        return {}

    raw = handler.rfile.read(length)
    if len(raw) != length:
        raise JsonBodyError(
            "incomplete_body",
            f"incomplete JSON body: expected {length} bytes, received {len(raw)}",
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise JsonBodyError("invalid_utf8", "JSON body must be valid UTF-8") from exc
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise JsonBodyError("invalid_json", "invalid JSON body") from exc
    if not isinstance(parsed, dict):
        raise JsonBodyError("non_object", "JSON body must be an object")
    return parsed


_JSON_BODY_ERRORS = {
    "invalid_content_length": "invalid Content-Length",
    "negative_content_length": "invalid body length",
    "body_too_large": "invalid body length",
    "non_object": "body must be a JSON object",
    "incomplete_body": "incomplete body",
}


def read_json_body(
    handler: BaseHTTPRequestHandler,
    *,
    max_bytes: int,
) -> tuple[dict[str, Any] | None, str | None]:
    """Wrap :func:`read_json_object` as `(parsed, error)`; exactly one is None."""
    try:
        return read_json_object(handler, max_bytes=max_bytes), None
    except JsonBodyError as exc:
        fallback = (
            f"invalid JSON body: {exc.__cause__}"
            if exc.__cause__ else "invalid JSON body"
        )
        return None, _JSON_BODY_ERRORS.get(exc.code, fallback)


# An OAuth provider returns the single-use authorization code as `?code=…` on
# the callback request line, which the stdlib hands to `log_message` verbatim, so
# the query string never reaches the journal (non-negotiable 3).
_QUERY_STRING_RE = re.compile(r"\?\S*")


def route_path(request_path: str) -> str:
    """Normalise a request line into a route-table key, so `/save`, `/save/` and
    `/save?x=1` are one route. `;params` and an absolute-form request line are
    normalised away too: they reach the guarded route body, not a 404."""
    return urllib.parse.urlparse(request_path).path.rstrip("/") or "/"


def read_form(handler: BaseHTTPRequestHandler) -> dict[str, str]:
    """Parse a urlencoded form body into a single-value dict. Empty values are
    kept, so "user pasted nothing" differs from "field absent".

    {} on a missing or bad Content-Length and on a body larger than
    MAX_FORM_BODY_BYTES: the CSRF guard then rejects the empty form."""
    try:
        length = int(handler.headers.get("Content-Length") or "0")
    except (TypeError, ValueError):
        return {}
    if length <= 0 or length > MAX_FORM_BODY_BYTES:
        return {}
    raw = handler.rfile.read(length).decode("utf-8", errors="replace")
    return {
        k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()
    }


# Not http.cookies.SimpleCookie: one malformed pair makes it lose every cookie.
def _read_request_cookies(handler: BaseHTTPRequestHandler) -> dict[str, str]:
    raw = handler.headers.get("Cookie") or ""
    out: dict[str, str] = {}
    for part in raw.split(";"):
        name, _, value = part.partition("=")
        name = name.strip()
        if name:
            out[name] = value.strip()
    return out


def _format_set_cookie(
    name: str, value: str, *, max_age: int, http_only: bool = True,
) -> str:
    """Render a Set-Cookie header value. SameSite=Strict everywhere: a Lax cookie
    still goes with a cross-site top-level navigation."""
    parts = [
        f"{name}={value}",
        "Path=/",
        f"Max-Age={max_age}",
        "SameSite=Strict",
    ]
    if http_only:
        parts.append("HttpOnly")
    return "; ".join(parts)


def toned_flash(text: str, tone: FlashTone) -> str:
    """The flash value `chrome.canonical_banner` decodes."""
    return f"{tone}:{text}"


def read_flash(handler: BaseHTTPRequestHandler) -> str:
    """The flash on this request, or "". `send_html_response()` clears the cookie."""
    cookies = _read_request_cookies(handler)
    raw = cookies.get(FLASH_COOKIE_NAME, "")
    if not raw:
        return ""
    try:
        return urllib.parse.unquote(raw)
    except (UnicodeDecodeError, ValueError):
        return ""


def _flash_set_cookie_header(message: str) -> str:
    """15 s Max-Age covers a POST → 303 → GET round trip on a slow phone, without
    lingering long enough to appear on a later visit."""
    encoded = urllib.parse.quote(message, safe="")
    return _format_set_cookie(FLASH_COOKIE_NAME, encoded, max_age=15)


def _flash_clear_cookie_header() -> str:
    """Clears the flash on the response that renders it: the 15 s expiry alone
    depends on the browser clock."""
    return _format_set_cookie(FLASH_COOKIE_NAME, "", max_age=0)


def _is_valid_token(value: str) -> bool:
    # `compare_digest` raises TypeError on a non-ASCII str, and str.isalnum() is
    # Unicode-aware, so the isascii() check is load-bearing.
    if not 32 <= len(value) <= 128 or not value.isascii():
        return False
    return all(
        c.isalnum() or c in "-_" for c in value
    )


def _csrf_set_cookie_header(token: str) -> str:
    """30-day Max-Age: a wizard tab can stay open for hours between fetch and
    save, and the CSRF check must not start failing mid-session."""
    return _format_set_cookie(
        CSRF_COOKIE_NAME, token,
        max_age=30 * 24 * 3600, http_only=False,
    )


def _read_or_mint_csrf(
    handler: BaseHTTPRequestHandler,
) -> tuple[str, bool]:
    cookies = _read_request_cookies(handler)
    existing = cookies.get(CSRF_COOKIE_NAME, "")
    if _is_valid_token(existing):
        return existing, False
    return secrets.token_urlsafe(_CSRF_TOKEN_BYTES), True


def guard_mutating_host(handler: BaseHTTPRequestHandler) -> bool:
    """Return True iff a state-changing request's Host/Origin is allowed.

    A browser DNS-rebinding or cross-site shape can reach the nginx-fronted
    wizards exactly as it can reach jasper-control, so both apply the same
    allowlist before mutating Wi-Fi PSKs, HA tokens or API keys."""
    ok, reason = mutating_request_allowed(handler.headers)
    if not ok:
        log_event(
            logger,
            "http.reject",
            reason=reason,
            host=repr(handler.headers.get("Host")),
            origin=repr(handler.headers.get("Origin")),
            path=getattr(handler, "path", "?"),
            level=logging.WARNING,
        )
    return ok


def _header_value(handler: BaseHTTPRequestHandler, name: str) -> str:
    return (handler.headers.get(name) or "").strip().lower()


def _is_top_level_navigation(handler: BaseHTTPRequestHandler) -> bool:
    mode = _header_value(handler, "Sec-Fetch-Mode")
    dest = _header_value(handler, "Sec-Fetch-Dest")
    return mode == "navigate" and dest in ("", "document")


def guard_read_request(
    handler: BaseHTTPRequestHandler,
    *,
    allow_cross_site_navigation: bool = True,
) -> bool:
    """Return True iff a read request's Host / Fetch Metadata is allowed.

    Closes DNS-rebinding reads of setup pages and JSON polling endpoints without
    adding authentication to the trusted-LAN model. A cross-site browser
    fetch/subresource read fails closed, but a top-level document navigation is
    allowed by default so OAuth redirect-follow requests and ordinary links into
    the management UI do not dead-end on a 403. A state-changing GET route passes
    ``allow_cross_site_navigation=False``.
    """
    ok, reason = management_read_allowed(handler.headers)
    if ok:
        return True
    if (
        allow_cross_site_navigation
        and reason == "cross_site_request"
        and _is_top_level_navigation(handler)
    ):
        return True
    log_event(
        logger,
        "http.reject",
        reason=reason,
        host=repr(handler.headers.get("Host")),
        sec_fetch_site=repr(handler.headers.get("Sec-Fetch-Site")),
        path=getattr(handler, "path", "?"),
        level=logging.WARNING,
    )
    body = (
        b"<!doctype html><meta charset=utf-8>"
        b"<title>Forbidden</title>"
        b"<h1>Forbidden</h1>"
        b"<p>This JTS management page is only available from the "
        b"speaker's trusted LAN hostname or address.</p>"
        + f"<p><code>{html.escape(reason)}</code></p>".encode("utf-8")
    )
    handler.send_response(http.HTTPStatus.FORBIDDEN)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)
    return False


def _csrf_token_valid(
    handler: BaseHTTPRequestHandler, form: dict[str, str] | None = None,
) -> bool:
    """Return True iff the request carries a CSRF token matching the double-submit
    cookie: in `form`, or in the `X-CSRF-Token` header for a fetch() POST.
    `secrets.compare_digest` for constant-time comparison."""
    cookies = _read_request_cookies(handler)
    cookie_token = cookies.get(CSRF_COOKIE_NAME, "")
    candidates: list[str] = []
    if form is not None:
        v = (form.get(CSRF_FORM_FIELD) or "").strip()
        if v:
            candidates.append(v)
    header_token = (handler.headers.get("X-CSRF-Token") or "").strip()
    if header_token:
        candidates.append(header_token)
    if not _is_valid_token(cookie_token):
        return False
    for token in candidates:
        if _is_valid_token(token) and secrets.compare_digest(cookie_token, token):
            return True
    return False


def guard_mutating_request(
    handler: BaseHTTPRequestHandler, form: dict[str, str] | None = None,
) -> bool:
    """Return True iff a state-changing request may proceed: its Host/Origin
    passes the management allowlist, then its CSRF token matches the cookie.

    A form body is parsed before this call, because its token is inside. That is
    acceptable only because unknown paths 404 first and nothing mutates until
    this returns True."""
    return guard_mutating_host(handler) and _csrf_token_valid(handler, form)


def csrf_field_html(token: str) -> str:
    """Hidden <input> markup to include inside every <form method=post>."""
    return (
        f'<input type="hidden" name="{CSRF_FORM_FIELD}" '
        f'value="{html.escape(token)}">'
    )


def csrf_meta_html(token: str) -> str:
    """<meta> tag for pages whose JS calls fetch(); http.js sends its content as
    the `X-CSRF-Token` header."""
    return f'<meta name="jts-csrf" content="{html.escape(token)}">'


def reject_csrf(handler: BaseHTTPRequestHandler) -> None:
    """A 403, never a redirect: that would mask a real attack as a page glitch."""
    body = (
        b"<!doctype html><meta charset=utf-8>"
        b"<title>Session expired</title>"
        b"<h1>Session expired</h1>"
        b"<p>This form was submitted with a stale or missing session "
        b"token. Reload the page and try again.</p>"
        b'<p><a href=".">Reload</a></p>'
    )
    handler.send_response(http.HTTPStatus.FORBIDDEN)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


# A JSON route's answer: the body, or the body and a status that is not 200.
JsonAnswer = dict[str, Any] | tuple[dict[str, Any], int]


@dataclass(frozen=True)
class Flash:
    """A form route's answer: a 303 to `to`, which shows `text` as a banner.
    `restart` adds what the voice daemon did about a landed save."""

    text: str = ""
    tone: FlashTone = "ok"
    to: str = "./"
    restart: RestartOutcome | None = None


class Refused(Exception):
    """A route stops here. `to` and `render` are for a form route: where the
    danger banner shows, or the page's own render function bound to the
    submitted values (`send_rejected_form`)."""

    def __init__(
        self, message: str, status: int = http.HTTPStatus.BAD_REQUEST, code: str = "",
        *, to: str = "./", render: Callable[..., bytes] | None = None,
    ) -> None:
        super().__init__(message)
        self.message, self.status, self.code = message, status, code
        self.to, self.render = to, render


# Cap on the provider/OS text a failure flash quotes: the whole message is
# percent-quoted into one Set-Cookie header value.
_FLASH_DETAIL_CAP = 220


def failure_text(text: str, exc: BaseException | str) -> str:
    """`text`, and what `exc` says.

    A provider token-endpoint rejection, an `OSError`, or an OAuth callback's
    `error=` can quote the very credential it was handed, so `exc` is scrubbed
    and bounded before it reaches a flash cookie or a rendered banner."""
    return f"{text}: {redact_secrets(str(exc))[:_FLASH_DETAIL_CAP]}"


@contextlib.contextmanager
def saving(
    text: str = "Could not save", *, to: str = "./",
    render: Callable[..., bytes] | None = None,
) -> Iterator[None]:
    """Refuse with `text` when the file write inside fails. Only a file write:
    see the module docstring. ValueError is a value the file cannot hold."""
    try:
        yield
    except (OSError, ValueError) as exc:
        logger.error(
            "settings file write failed\n%s", redact_secrets(traceback.format_exc()),
        )
        raise Refused(
            failure_text(text, exc), http.HTTPStatus.INTERNAL_SERVER_ERROR,
            to=to, render=render,
        ) from exc


def save_env_edit(
    path: str, before: Mapping[str, str], after: Mapping[str, str], *,
    mode: int, owner: str, belongs: Callable[[str], bool] | None = None,
    **refusal: Any,
) -> None:
    """Apply the edit `before` → `after` to an env file as it is inside its
    lock: a key another writer added meanwhile survives, and an emptied file is
    deleted. `belongs` splits one edited view over two files: a key it refuses
    leaves this file, and a key of `after` that this file lacks joins it.
    A failed write refuses as `saving(**refusal)` does."""

    def transform(fresh: dict[str, str]) -> dict[str, str] | None:
        result = {
            k: v for k, v in fresh.items()
            if (k in after or k not in before) and (belongs is None or belongs(k))
        }
        for key, value in after.items():
            if belongs is None:
                write = before.get(key) != value
            else:
                write = belongs(key) and (before.get(key) != value or key not in result)
            if write:
                result[key] = value
        return result or None

    with saving(**refusal):
        locked_transform_env_file(path, transform, mode=mode, owner=owner)


def flash_refusals(fn: Callable[..., Flash | None]) -> Callable[..., Flash | None]:
    """Answer a `Refused` as a browser navigation needs it: a banner, not JSON.
    `form_guarded` wears it; so does a GET that ends in a banner."""
    @functools.wraps(fn)
    def route(handler: BaseHTTPRequestHandler, *args: Any) -> Flash | None:
        try:
            return fn(handler, *args)
        except Refused as exc:
            if exc.render is None:
                return Flash(exc.message, "danger", exc.to)
            send_rejected_form(handler, exc.render, flash=exc.message)
            return None
    return route


def form_guarded(
    fn: Callable[[BaseHTTPRequestHandler, dict[str, str]], Flash | None],
) -> Callable[[BaseHTTPRequestHandler], Flash | None]:
    """Wrap a form route body for a route table. The CSRF token rides in the
    body, so the read has to happen before the guard."""
    answered = flash_refusals(fn)

    @functools.wraps(fn)
    def route(handler: BaseHTTPRequestHandler) -> Flash | None:
        form = read_form(handler)
        if not guard_mutating_request(handler, form):
            reject_csrf(handler)
            return None
        return answered(handler, form)
    return route


def read_guarded(
    fn: Callable[[BaseHTTPRequestHandler], Any],
) -> Callable[[BaseHTTPRequestHandler], Any]:
    """`form_guarded`'s sibling for a POST that only reads: no CSRF token, but
    cross-site top-level navigations are refused, so a cross-site auto-submitting
    form cannot reach the body."""
    @functools.wraps(fn)
    def route(handler: BaseHTTPRequestHandler) -> Any:
        if not guard_read_request(handler, allow_cross_site_navigation=False):
            return None
        return fn(handler)
    return route


def json_body(fn: Callable[[Any, dict[str, Any]], Any]) -> Callable[[Any], Any]:
    """Wrap a JSON route body for a route table. The handler's `_read_json()`
    refuses a bad body; a wizard may instead coerce it to {} (wifi_setup,
    sources_setup)."""
    @functools.wraps(fn)
    def route(handler: Any) -> Any:
        return fn(handler, handler._read_json())
    route.reads_json_body = True  # type: ignore[attr-defined]
    return route


# The handler is `Any`: a table typed against `BaseHTTPRequestHandler` fails
# contravariance against each wizard's own narrower `_Handler`.
RouteFn = Callable[[Any], Any]
RouteTable = Mapping[str, RouteFn]
Resolver = Callable[[str], RouteFn | None]
Runner = Callable[[Any, RouteFn, str], Any]


def resolve_samples(samples: RouteTable) -> Callable[[Resolver], Resolver]:
    """Name one concrete path per prefix family that a resolve hook answers, for
    the generic route pins:
    `@resolve_samples({"/pair/AA:BB:CC:DD:EE:FF/stream": _get_pair_stream})`.
    Dispatch ignores it.
    """
    def mark(hook: Resolver) -> Resolver:
        hook.resolve_samples = dict(samples)  # type: ignore[attr-defined]
        return hook
    return mark


def prefix_route(prefix: str, suffix: str, fn: RouteFn) -> Resolver:
    """One prefix family as data: `/pair/<mac>/stream` is
    `prefix_route("/pair/", "/stream", _get_pair_stream)`. The body re-derives
    its own path parameter and rejects a malformed one."""
    def resolve(path: str) -> RouteFn | None:
        return fn if path.startswith(prefix) and path.endswith(suffix) else None
    return resolve


def first_match(*resolvers: Resolver) -> Resolver:
    """The first of several families to claim the path, else None."""
    def resolve(path: str) -> RouteFn | None:
        return next((r for r in (h(path) for h in resolvers) if r is not None), None)
    return resolve


def _route_for(
    handler: Any, table: RouteTable, resolve: Resolver | None,
) -> tuple[RouteFn | None, str]:
    """The route and the normalised path it was found by; sends the 404 itself."""
    path = route_path(handler.path)
    route = table.get(path)
    if route is None and resolve is not None:
        route = resolve(path)
    if route is None:
        handler.send_error(http.HTTPStatus.NOT_FOUND)
    return route, path


def _answer(handler: Any, route: RouteFn) -> None:
    try:
        answer = route(handler)
    except Refused as exc:
        answer = {"error": exc.message}, exc.status
        if exc.code:
            answer[0]["code"] = exc.code
    if isinstance(answer, Flash):
        text, tone = answer.text, answer.tone
        if answer.restart is not None:
            text += RESTART_CLAUSE[answer.restart]
            if answer.restart is RestartOutcome.REFUSED:
                tone = "danger"
        send_see_other(handler, answer.to, flash=text, tone=tone)
    elif isinstance(answer, tuple):
        send_json_response(handler, answer[0], status=answer[1])
    elif answer is not None:
        send_json_response(handler, answer)


def dispatch_get(
    handler: Any, table: RouteTable, *, resolve: Resolver | None = None,
) -> None:
    route, _ = _route_for(handler, table, resolve)
    if route is not None and guard_read_request(handler):
        _answer(handler, route)


def dispatch_post(
    handler: Any,
    table: RouteTable,
    *,
    guard: Literal["header", "per-body"] = "header",
    resolve: Resolver | None = None,
    run: Runner | None = None,
) -> None:
    """Route a wizard POST. `guard="per-body"` guards nothing here: each route
    body wears `@form_guarded` / `@read_guarded`.

    `run=` is for a dispatcher that owns a policy no route body can (sound_setup
    blocks content DSP on a bonded follower): it gets `(handler, route, path)`
    after the header guard, calls the route itself and returns its answer. Under
    `guard="per-body"` there is no guard for it to run behind, so the pairing is
    refused rather than silently unguarded."""
    if run is not None and guard != "header":
        raise ValueError('run= requires guard="header"')
    route, path = _route_for(handler, table, resolve)
    if route is None:
        return
    if guard == "header" and not guard_mutating_request(handler):
        reject_csrf(handler)
        return
    if run is not None:
        _answer(handler, lambda h: run(h, route, path))
        return
    _answer(handler, route)


class WizardHandler(BaseHTTPRequestHandler):
    """One wizard page's handler. Callables are read off the class, so a function
    attribute stays unbound."""

    #: The public prefix this request came in under; `path` starts after it.
    mount = "/"
    get_routes: ClassVar[RouteTable] = {}
    post_routes: ClassVar[RouteTable] = {}
    post_guard: ClassVar[Literal["header", "per-body"]] = "header"
    get_resolve: ClassVar[Resolver | None] = None
    post_run: ClassVar[Runner | None] = None
    max_json_bytes: ClassVar[int] = 4096

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        logging.getLogger(type(self).__module__).info(
            "%s - %s", self.address_string(), _QUERY_STRING_RE.sub("", fmt % args),
        )

    def do_GET(self) -> None:  # noqa: N802
        dispatch_get(self, self.get_routes, resolve=type(self).get_resolve)

    def do_POST(self) -> None:  # noqa: N802
        dispatch_post(
            self, self.post_routes, guard=self.post_guard, run=type(self).post_run,
        )

    def _read_json(self) -> dict[str, Any]:
        parsed, err = read_json_body(self, max_bytes=self.max_json_bytes)
        if parsed is None:
            raise Refused(err or "")
        return parsed


def begin_request(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    """Read the flash and CSRF cookies once per request and stash them on the
    handler for `send_html_response`. The `flash` and `csrf_token` keys are for
    the page's render function."""
    flash = read_flash(handler)
    csrf, minted = _read_or_mint_csrf(handler)
    ctx: dict[str, Any] = {
        "flash": flash,
        "csrf_token": csrf,
        "_csrf_mint": minted,
        "_flash_set": bool(flash),
    }
    setattr(handler, _CTX_ATTR, ctx)
    return ctx


def _request_ctx(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    return getattr(handler, _CTX_ATTR, {}) or {}


def send_html_response(
    handler: BaseHTTPRequestHandler,
    body: bytes,
    *,
    status: int = 200,
) -> None:
    """Send an HTML page. `no-store`, so Back never shows an old form snapshot;
    mints the CSRF cookie and clears the flash as `begin_request()` found them."""
    ctx = _request_ctx(handler)
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    if ctx.get("_csrf_mint"):
        handler.send_header(
            "Set-Cookie", _csrf_set_cookie_header(ctx["csrf_token"]),
        )
    if ctx.get("_flash_set"):
        handler.send_header("Set-Cookie", _flash_clear_cookie_header())
    handler.end_headers()
    handler.wfile.write(body)


def send_see_other(
    handler: BaseHTTPRequestHandler,
    location: str,
    *,
    flash: str = "",
    tone: FlashTone = "ok",
) -> None:
    handler.send_response(http.HTTPStatus.SEE_OTHER)
    handler.send_header("Location", location)
    handler.send_header("Content-Length", "0")
    handler.send_header("Cache-Control", "no-store")
    if flash:
        handler.send_header(
            "Set-Cookie", _flash_set_cookie_header(toned_flash(flash, tone)),
        )
    handler.end_headers()


def send_rejected_form(
    handler: BaseHTTPRequestHandler,
    render: Callable[..., bytes],
    *,
    flash: str,
) -> None:
    """Answer a rejected form POST by re-rendering the page: a 303 would throw
    away everything the user typed (docs/web-ia.md §4). `render` is the page's own
    render function bound to the submitted values.

    Never bind a key, PSK, or token into `render`: leave that field blank and say
    in `flash` that it needs re-entering. `typed_back` puts a text field back."""
    ctx = begin_request(handler)
    send_html_response(
        handler,
        render(csrf_token=ctx["csrf_token"], status_msg=toned_flash(flash, "danger")),
        status=http.HTTPStatus.UNPROCESSABLE_ENTITY,
    )


def typed_back(submitted: Mapping[str, str] | None, name: str) -> str:
    """The text a rejected form had in field `name`, not escaped; blank when it
    has the shape of a credential."""
    value = (submitted or {}).get(name, "")
    return value if redact_secrets(value) == value else ""


def mask_secret(value: str) -> str:
    """Render a secret as `prefix…suffix` for display: enough of the prefix to
    verify the key family (sk-… for OpenAI, AIzaSy… for Google, xai-… for xAI),
    with the bulk hidden so a screenshot does not leak it. Empty in, empty out."""
    if not value:
        return ""
    if len(value) <= 8:
        return "…" * len(value)
    return f"{value[:4]}…{value[-4:]}"


def api_key_token_is_valid(value: str) -> bool:
    return bool(_API_KEY_TOKEN_RE.fullmatch(value))


def send_proxy_json(
    handler: BaseHTTPRequestHandler, body: bytes, *, status: int = 200,
) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def send_json_response(
    handler: BaseHTTPRequestHandler,
    payload: Any,
    *,
    status: int = 200,
) -> None:
    body = json.dumps(payload).encode("utf-8")
    send_proxy_json(handler, body, status=status)
