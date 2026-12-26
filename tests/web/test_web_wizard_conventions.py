# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import ast
import functools
import http
import json
import logging
import re
import tempfile
import textwrap
import urllib.parse
from contextlib import nullcontext
from email.message import Message
from http.server import BaseHTTPRequestHandler
from io import BytesIO
from pathlib import Path

import pytest

from jasper.web import (
    bluetooth_setup,
    chat_setup,
    correction_setup,
    google_setup,
    home_assistant_setup,
    rooms_setup,
    sound_setup,
    sources_setup,
    speaker_setup,
    spotify_setup,
    system_setup,
    tools_setup,
    transit_setup,
    voice_setup,
    wake_setup,
    weather_setup,
    wifi_setup,
)
from jasper.web import __main__ as web_main
from jasper.web._common import CSRF_COOKIE_NAME
from jasper.web.nav import NAV, hub_paths, render_hub

# One directory per process: a fixed /tmp path collides when two lanes run at the same time.
_SCRATCH = Path(tempfile.mkdtemp(prefix="jts-wizard-conventions-"))


WEB_SETUP_FILES = (
    *Path("jasper/web").glob("*_setup.py"),
    *Path("jasper/web").glob("*_page.py"),
)
WEB_PY_FILES = tuple(sorted(Path("jasper/web").glob("*.py")))


def _matches(pattern: str) -> list[str]:
    rx = re.compile(pattern)
    hits = []
    for path in WEB_SETUP_FILES:
        text = path.read_text()
        if rx.search(text):
            hits.append(str(path))
    return hits


def test_local_json_responses_use_the_shared_response_helper():
    offenders = set()
    for path in WEB_PY_FILES:
        if path.name == "_common.py":
            continue
        tree = ast.parse(path.read_text())
        content_type_senders = set()
        for function in (
            node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
        ):
            for call in (
                node for node in ast.walk(function) if isinstance(node, ast.Call)
            ):
                if (
                    isinstance(call.func, ast.Attribute)
                    and call.func.attr == "send_header"
                    and len(call.args) >= 2
                    and isinstance(call.args[0], ast.Constant)
                    and call.args[0].value == "Content-Type"
                ):
                    content_type_senders.add(function.name)
                    value = call.args[1]
                    if (
                        isinstance(value, ast.Constant)
                        and isinstance(value.value, str)
                        and value.value.startswith("application/json")
                    ):
                        offenders.add(path.name)
        for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
            if not isinstance(call.func, ast.Attribute):
                continue
            if call.func.attr not in content_type_senders:
                continue
            if any(
                isinstance(arg, ast.Constant)
                and isinstance(arg.value, str)
                and arg.value.startswith("application/json")
                for arg in call.args
            ):
                offenders.add(path.name)
    assert not offenders


# A state-changing handler checks the route first, so an unknown path returns 404 and does
# not reveal the CSRF state. Then it calls the shared guard.

_CSRF_GUARD_CALL_RE = re.compile(
    r"\bguard_mutating_request\s*\(|\bguard_mutating_host\s*\("
)


def _call_target_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _mutating_handlers():
    """AST, so that the docstring examples in _common.py do not count."""
    for path in WEB_PY_FILES:
        text = path.read_text()
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.FunctionDef) and node.name in (
                "do_POST", "do_DELETE",
            ):
                yield path, node.name, ast.get_source_segment(text, node)


class _WizardRequest:
    """Drive a real wizard Handler instance without opening a socket."""

    def __init__(
        self,
        handler_cls,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
    ) -> None:
        h = handler_cls.__new__(handler_cls)
        h.path = path
        h.headers = Message()
        h.headers["Content-Length"] = str(len(body))
        for key, value in (headers or {}).items():
            h.headers[key] = value
        h.rfile = BytesIO(body)
        h.wfile = BytesIO()
        h.client_address = ("127.0.0.1", 0)

        self.status: int | None = None
        self.sent_headers: list[tuple[str, str]] = []
        self.wfile = h.wfile
        self.rfile = h.rfile

        h.send_response = self._record_status
        h.send_response_only = self._record_status
        h.send_header = lambda name, value: self.sent_headers.append((name, value))
        h.end_headers = lambda: None
        h.send_error = functools.partial(BaseHTTPRequestHandler.send_error, h)
        h.address_string = lambda: "127.0.0.1"
        h.log_message = lambda *a, **k: None
        self._handler = h

    def _record_status(self, status, *args, **kwargs):  # noqa: ANN001
        if self.status is not None:
            raise AssertionError(
                f"handler responded twice: {self.status} then {int(status)} "
                "— a route body answered before or after its guard",
            )
        self.status = int(status)

    def do_GET(self):
        self._handler.command = "GET"
        self._handler.do_GET()

    def do_POST(self):
        self._handler.command = "POST"
        self._handler.do_POST()


def test_wizard_get_rejects_dns_rebinding_host():
    for handler_cls in (wifi_setup._make_handler(), system_setup._make_handler()):
        req = _WizardRequest(handler_cls, "/", headers={"Host": "evil.example"})
        req.do_GET()
        assert req.status == int(http.HTTPStatus.FORBIDDEN)
        assert b"host_not_allowed" in req.wfile.getvalue()


def test_wizard_get_rejects_cross_site_fetch_metadata():
    req = _WizardRequest(
        wifi_setup._make_handler(),
        "/",
        headers={
            "Host": "jts.local",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "cors",
        },
    )
    req.do_GET()
    assert req.status == int(http.HTTPStatus.FORBIDDEN)
    assert b"cross_site_request" in req.wfile.getvalue()


def test_wizard_get_unknown_route_404s_before_read_guard():
    for handler_cls in (wifi_setup._make_handler(), system_setup._make_handler()):
        req = _WizardRequest(
            handler_cls,
            "/not-a-route",
            headers={"Host": "evil.example"},
        )
        req.do_GET()
        assert req.status == int(http.HTTPStatus.NOT_FOUND)


def test_wizard_get_allows_normal_management_host():
    for handler_cls in (wifi_setup._make_handler(), system_setup._make_handler()):
        req = _WizardRequest(handler_cls, "/", headers={"Host": "jts.local"})
        req.do_GET()
        assert req.status == int(http.HTTPStatus.OK)


def test_wizard_get_allows_cross_site_top_level_navigation():
    req = _WizardRequest(
        system_setup._make_handler(),
        "/",
        headers={
            "Host": "jts.local",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
        },
    )
    req.do_GET()
    assert req.status == int(http.HTTPStatus.OK)


def test_state_changing_get_can_reject_cross_site_top_level_navigation():
    req = _WizardRequest(
        home_assistant_setup._make_handler({"state_path": str(_SCRATCH / "ha.env")}),
        "/reset",
        headers={
            "Host": "jts.local",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
        },
    )
    req.do_GET()
    assert req.status == int(http.HTTPStatus.FORBIDDEN)
    assert b"cross_site_request" in req.wfile.getvalue()


def test_wifi_polling_state_get_still_works_with_normal_host(monkeypatch):
    monkeypatch.setattr(
        wifi_setup.wifi,
        "gather_state",
        lambda: {
            "adapterPresent": True,
            "radioOn": True,
            "hasEthernet": False,
            "lockoutRisk": "low",
            "current": None,
            "saved": [],
        },
    )
    req = _WizardRequest(
        wifi_setup._make_handler(),
        "/state",
        headers={"Host": "jts.local"},
    )
    req.do_GET()
    assert req.status == int(http.HTTPStatus.OK)
    assert json.loads(req.wfile.getvalue().decode())["lockoutRisk"] == "low"


def _spotify_handler_cls():
    return spotify_setup._make_handler({
        "creds_path": str(_SCRATCH / "spotify_credentials.env"),
        "registry_path": str(_SCRATCH / "spotify-accounts.json"),
        "bounce_redirect_uri": (
            "https://jaspercurry.github.io/spotify-oauth-callback/?host=jts.local"
        ),
        "manual_redirect_uri": "http://127.0.0.1:8888/callback",
    })


def _google_handler_cls():
    return google_setup._make_handler({
        "creds_path": str(_SCRATCH / "google-credentials.env"),
        "redirect_uri": (
            "https://jaspercurry.github.io/google-oauth-callback/?host=jts.local"
        ),
        "registry_path": str(_SCRATCH / "google-accounts.json"),
    })


def test_oauth_callbacks_allow_cross_site_top_level_navigation():
    headers = {
        "Host": "jts.local",
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
    }
    cases = (
        (_spotify_handler_cls(), "/oauth-callback"),
        (_google_handler_cls(), "/callback"),
    )
    for handler_cls, path in cases:
        req = _WizardRequest(handler_cls, path, headers=headers)
        req.do_GET()
        assert req.status == int(http.HTTPStatus.SEE_OTHER)


def test_oauth_redirect_follow_index_allows_cross_site_top_level_navigation():
    headers = {
        "Host": "jts.local",
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
    }
    cases = (
        (_spotify_handler_cls(), "/"),
        (_google_handler_cls(), "/"),
    )
    for handler_cls, path in cases:
        req = _WizardRequest(handler_cls, path, headers=headers)
        req.do_GET()
        assert req.status == int(http.HTTPStatus.OK)


def test_oauth_callbacks_still_reject_cross_site_fetch_reads():
    headers = {
        "Host": "jts.local",
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "cors",
    }
    cases = (
        (_spotify_handler_cls(), "/oauth-callback"),
        (_google_handler_cls(), "/callback"),
    )
    for handler_cls, path in cases:
        req = _WizardRequest(handler_cls, path, headers=headers)
        req.do_GET()
        assert req.status == int(http.HTTPStatus.FORBIDDEN)
        assert b"cross_site_request" in req.wfile.getvalue()


# These pins drive real handlers, so a wizard may hold its route table in a closure, on the
# class or at module level.

# Syntactically valid double-submit token (base64url, 32..128 chars).
_VALID_CSRF_TOKEN = "A" * 43
_CSRF_HEADERS = {
    "Cookie": f"{CSRF_COOKIE_NAME}={_VALID_CSRF_TOKEN}",
    "X-CSRF-Token": _VALID_CSRF_TOKEN,
}

_TABLED_WIZARD_FACTORIES = {
    "bluetooth_setup": lambda: bluetooth_setup._make_handler(),
    "chat_setup": chat_setup._make_handler,
    "correction_setup": lambda: correction_setup._make_handler_class(
        hostname="jts.local", idle_hold=nullcontext,
    ),
    "google_setup": _google_handler_cls,
    "home_assistant_setup": lambda: home_assistant_setup._make_handler(
        {"state_path": str(_SCRATCH / "ha.env")},
    ),
    "rooms_setup": rooms_setup._make_handler,
    "sound_setup": lambda: sound_setup._make_handler(
        profile_path=str(_SCRATCH / "sound-profile.json"),
        library_path=str(_SCRATCH / "sound-library.json"),
        config_dir=str(_SCRATCH / "sound-config"),
    ),
    "sources_setup": sources_setup._make_handler,
    "speaker_setup": lambda: speaker_setup._make_handler(
        {"state_path": str(_SCRATCH / "speaker.env")},
    ),
    "spotify_setup": _spotify_handler_cls,
    "system_setup": system_setup._make_handler,
    "tools_setup": lambda: tools_setup._make_handler({
        "catalog_path": str(_SCRATCH / "tools-catalog.json"),
        "state_path": str(_SCRATCH / "tool-state.env"),
        "prompt_overrides_path": str(_SCRATCH / "tool-prompt-overrides.json"),
    }),
    "transit_setup": lambda: transit_setup._make_handler({
        "state_path": str(_SCRATCH / "transit.env"),
        "routes_secret_path": str(_SCRATCH / "transit-routes.env"),
        "weather_path": str(_SCRATCH / "transit-weather.env"),
    }),
    "voice_setup": lambda: voice_setup._make_handler({
        "state_path": str(_SCRATCH / "voice-provider.env"),
        "keys_path": str(_SCRATCH / "voice-keys.env"),
        "discovery_cache_path": str(_SCRATCH / "voice-models.json"),
        "discovery_http_client": None,
        "pricing_path": str(_SCRATCH / "voice-pricing.json"),
        "assistant_loudness_profile_path": str(_SCRATCH / "voice-loudness.json"),
        "loudness_seed_fn": lambda *a, **k: None,
    }),
    "wake_setup": wake_setup._make_handler,
    "weather_setup": lambda: weather_setup._make_handler({
        "state_path": str(_SCRATCH / "weather.env"),
    }),
    "wifi_setup": wifi_setup._make_handler,
}

# The CSRF token is in a header, so the guard runs before any body read. The other wizards
# are form wizards: their token is in the body.
_HEADER_CSRF_WIZARDS = frozenset({
    "bluetooth_setup",
    "chat_setup",
    "correction_setup",
    "rooms_setup",
    "sound_setup",
    "sources_setup",
    "tools_setup",
    "wifi_setup",
})


def _route_table_paths(source_path: Path) -> dict[str, list[str]]:
    """AST, not import, so that a table local to a closure also counts."""
    tables: dict[str, list[str]] = {"_GET_ROUTES": [], "_POST_ROUTES": []}
    for node in ast.walk(ast.parse(source_path.read_text())):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if not isinstance(node.value, ast.Dict):
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in tables:
                tables[target.id].extend(
                    key.value for key in node.value.keys
                    if isinstance(key, ast.Constant) and isinstance(key.value, str)
                )
    return tables


def _sample_paths(handler_cls) -> list[str]:
    """One sample path per prefix family the page's `get_resolve` answers."""
    return list(getattr(getattr(handler_cls, "get_resolve", None), "resolve_samples", {}))


def _tabled_wizards():
    out = []
    for source_path in sorted(WEB_SETUP_FILES):
        tables = _route_table_paths(source_path)
        if not (tables["_GET_ROUTES"] or tables["_POST_ROUTES"]):
            continue
        module_name = source_path.stem
        factory = _TABLED_WIZARD_FACTORIES.get(module_name)
        assert factory is not None, (
            f"{source_path} grew a route table with no entry in "
            "_TABLED_WIZARD_FACTORIES — add one so its routes are covered"
        )
        handler_cls = factory()
        out.append((
            module_name,
            handler_cls,
            tables["_GET_ROUTES"] + _sample_paths(handler_cls),
            tables["_POST_ROUTES"],
        ))
    return out


TABLED_WIZARDS = _tabled_wizards()
TABLED_GET_ROUTES = [
    (name, cls, path) for name, cls, gets, _ in TABLED_WIZARDS for path in gets
]
# Read-only probes: the read guard protects them, not CSRF.
_READ_GUARDED_POST_ROUTES = frozenset({
    ("home_assistant_setup", "/discover"),
    ("home_assistant_setup", "/ready"),
    ("home_assistant_setup", "/verify"),
})
TABLED_POST_ROUTES = [
    (name, cls, path) for name, cls, _, posts in TABLED_WIZARDS for path in posts
    if (name, path) not in _READ_GUARDED_POST_ROUTES
]
READ_GUARDED_POST_ROUTES = [
    (name, cls, path) for name, cls, _, posts in TABLED_WIZARDS for path in posts
    if (name, path) in _READ_GUARDED_POST_ROUTES
]
TABLED_POST_WIZARDS = [
    (name, cls) for name, cls, _, posts in TABLED_WIZARDS if posts
]


_JSON_BODY_POST_ROUTES = [
    (name, cls, path)
    for name, cls, _, posts in TABLED_WIZARDS
    for path in posts or ()
    if getattr(cls.post_routes.get(path), "reads_json_body", False)
]


@pytest.mark.parametrize(
    ("module_name", "handler_cls", "path"),
    TABLED_POST_ROUTES,
    ids=[f"{name}{path}" for name, _, path in TABLED_POST_ROUTES],
)
def test_tabled_post_route_without_a_csrf_token_is_forbidden(
    module_name, handler_cls, path,
):
    req = _WizardRequest(
        handler_cls, path, headers={"Host": "jts.local"}, body=b'{"on": true}',
    )
    req.do_POST()
    assert req.status == int(http.HTTPStatus.FORBIDDEN)
    if module_name in _HEADER_CSRF_WIZARDS:
        # The guard runs before any body read, so a rejected POST cannot have changed anything.
        assert req.rfile.tell() == 0


@pytest.mark.parametrize(
    ("module_name", "handler_cls"),
    TABLED_POST_WIZARDS,
    ids=[name for name, _ in TABLED_POST_WIZARDS],
)
def test_tabled_wizard_unknown_post_path_404s_with_or_without_a_token(
    module_name, handler_cls,
):
    for token_headers in ({}, _CSRF_HEADERS):
        req = _WizardRequest(
            handler_cls,
            "/not-a-route",
            headers={"Host": "jts.local", **token_headers},
            body=b'{"on": true}',
        )
        req.do_POST()
        assert req.status == int(http.HTTPStatus.NOT_FOUND)
        assert any(
            name == "Content-Type" and value.startswith("text/html")
            for name, value in req.sent_headers
        )


@pytest.mark.parametrize(
    ("module_name", "handler_cls", "path"),
    READ_GUARDED_POST_ROUTES,
    ids=[f"{name}{path}" for name, _, path in READ_GUARDED_POST_ROUTES],
)
def test_read_guarded_post_route_rejects_cross_site_reads(
    module_name, handler_cls, path,
):
    req = _WizardRequest(
        handler_cls,
        path,
        headers={
            "Host": "jts.local",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "cors",
        },
    )
    req.do_POST()
    assert req.status == int(http.HTTPStatus.FORBIDDEN)
    assert b"cross_site_request" in req.wfile.getvalue()


@pytest.mark.parametrize(
    ("module_name", "handler_cls", "path"),
    TABLED_GET_ROUTES,
    ids=[f"{name}{path}" for name, _, path in TABLED_GET_ROUTES],
)
def test_tabled_get_route_rejects_cross_site_reads(module_name, handler_cls, path):
    req = _WizardRequest(
        handler_cls,
        path,
        headers={
            "Host": "jts.local",
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": "cors",
        },
    )
    req.do_GET()
    assert req.status == int(http.HTTPStatus.FORBIDDEN)
    assert b"cross_site_request" in req.wfile.getvalue()


@pytest.mark.parametrize(
    ("module_name", "handler_cls", "path"),
    _JSON_BODY_POST_ROUTES,
    ids=[f"{name}{path}" for name, _, path in _JSON_BODY_POST_ROUTES],
)
def test_a_malformed_json_body_never_reaches_a_route_body(
    module_name, handler_cls, path,
):
    req = _WizardRequest(
        handler_cls,
        path,
        headers={"Host": "jts.local", **_CSRF_HEADERS},
        body=b"{not json",
    )
    req.do_POST()
    assert req.status == int(http.HTTPStatus.BAD_REQUEST)


# The host logs the requests that no page gets.
_WIZARD_HANDLER_FACTORIES = [
    *((page.paths[0], page.make_handler) for page in web_main.PAGES),
    ("host", lambda: web_main._make_host({})),
    ("correction", lambda: correction_setup._Handler),
]


@pytest.mark.parametrize(
    "make_handler", [factory for _, factory in _WIZARD_HANDLER_FACTORIES],
    ids=[label for label, _ in _WIZARD_HANDLER_FACTORIES],
)
def test_page_access_log_drops_the_query_under_the_page_logger(make_handler, caplog):
    """An OAuth callback carries its single-use `?code=` on the request line,
    which the stdlib hands to `log_message` verbatim (non-negotiable 3)."""
    handler_cls = make_handler()
    h = handler_cls.__new__(handler_cls)
    h.address_string = lambda: "127.0.0.1"
    with caplog.at_level(logging.INFO):
        h.log_message(
            '"%s" %s %s', "GET /callback?code=SECRET123&state=x HTTP/1.1", "302", "-",
        )
    (record,) = caplog.records
    assert record.name == handler_cls.__module__
    assert record.name.startswith("jasper.web.") and "_common" not in record.name
    assert "SECRET123" not in record.getMessage()
    assert "/callback" in record.getMessage()


@pytest.mark.parametrize(("command", "code", "lines"), [
    ("GET", 200, 0), ("GET", 404, 1), ("POST", 200, 1),
])
def test_page_access_log_skips_only_a_read_that_worked(command, code, lines, caplog):
    handler_cls = web_main._make_host({})
    h = handler_cls.__new__(handler_cls)
    h.address_string = lambda: "127.0.0.1"
    h.command, h.requestline = command, f"{command} /state HTTP/1.1"
    with caplog.at_level(logging.INFO):
        h.log_request(code)
    assert len(caplog.records) == lines


# Source-level tripwires for the wizards that have no route table.
# Removal condition: delete them when every wizard is in _TABLED_WIZARD_FACTORIES.

UNTABLED_WIZARD_FILES = [
    path for path in sorted(WEB_SETUP_FILES)
    if path.stem not in _TABLED_WIZARD_FACTORIES
]

# `read_form` is absent on purpose: a form wizard's token is in the body, so the guard
# needs that read first.
_POST_WORK_MARKERS = (
    "self._read_json(",
    "self._handle_",
)
_POST_GUARD_MARKERS = ("guard_mutating_request(",)


def _dispatcher_source(path: Path, name: str) -> str | None:
    source = path.read_text()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(source, node)
    return None


@pytest.mark.parametrize(
    "path", UNTABLED_WIZARD_FILES, ids=[p.stem for p in UNTABLED_WIZARD_FILES],
)
def test_untabled_wizard_dispatchers_guard_reads_and_guard_before_work(path):
    get_source = _dispatcher_source(path, "do_GET")
    if get_source is not None:
        assert "guard_read_request" in get_source, (
            f"{path}::do_GET never calls guard_read_request() — the shared "
            "Host + Fetch Metadata read chokepoint in jasper/web/_common.py"
        )
    post_source = _dispatcher_source(path, "do_POST")
    if post_source is None:
        return
    guards = [post_source.index(m) for m in _POST_GUARD_MARKERS if m in post_source]
    work = [post_source.index(m) for m in _POST_WORK_MARKERS if m in post_source]
    if not work:
        return
    assert guards and min(guards) < min(work), (
        f"{path}::do_POST reads the body or dispatches a route before the "
        "CSRF guard runs"
    )


# `dispatch_post` calls the guard itself.
_CHOKEPOINT_CALLS = ("guard_mutating_request", "dispatch_post")


def test_every_wizard_mutating_handler_uses_the_csrf_chokepoint():
    """A form wizard's guard runs in the route body, so the request tests above cover it."""
    handlers = list(_mutating_handlers())
    assert handlers, "expected wizard do_POST handlers to scan"
    body_guarded = {
        f"{name}.py" for name, _, _, _ in TABLED_WIZARDS
        if name not in _HEADER_CSRF_WIZARDS
    }
    offenders = []
    for path, name, seg in handlers:
        if path.name in body_guarded:
            continue
        # An AST call, not a substring: a comment that names the guard must not count.
        handler_fn = ast.parse(textwrap.dedent(seg)).body[0]
        if not any(
            isinstance(node, ast.Call)
            and _call_target_name(node) in _CHOKEPOINT_CALLS
            for node in ast.walk(handler_fn)
        ):
            offenders.append(f"{path}::{name}")
    assert offenders == [], (
        "wizard mutating handlers that never reach guard_mutating_request() "
        "(the shared Host/Origin + CSRF chokepoint in jasper/web/_common.py):\n"
        + "\n".join(offenders)
    )


def test_mutating_handlers_route_check_before_csrf_guard():
    branch_re = re.compile(r"^\s*(?:if|elif)\b")
    offenders = []
    for path, name, seg in _mutating_handlers():
        if "dispatch_post(" in seg:
            continue  # the seam owns this order
        for line in seg.splitlines():
            if not branch_re.match(line):
                continue
            if _CSRF_GUARD_CALL_RE.search(line):
                offenders.append(
                    f"{path}::{name} guards CSRF before route-checking: "
                    + line.strip()
                )
            break  # only the first branch matters
    assert offenders == [], (
        "route-check unknown paths (404) BEFORE the CSRF guard so bogus "
        "paths don't reveal CSRF state:\n" + "\n".join(offenders)
    )


def test_wizards_do_not_reintroduce_json_posts_without_csrf_helper():
    assert _matches(
        r"headers:\s*\{\s*['\"]Content-Type['\"]\s*:\s*"
        r"['\"]application/json['\"]\s*\}",
    ) == []


# No HTML escape makes an untrusted string safe inside an inline on<event>= attribute. Use
# an escaped data-* attribute and a delegated handler. The two patterns below find the shape.

# Python f-string:  onclick="forget('{name}')"
_PY_INLINE_HANDLER_INTERP_RE = re.compile(
    r"""\bon[a-z]+=(?:"[^"\n]*\{[^"\n]*"|'[^'\n]*\{[^'\n]*')"""
)


def test_wizard_python_does_not_interpolate_into_inline_handler_js():
    offenders = []
    for path in WEB_PY_FILES:
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if _PY_INLINE_HANDLER_INTERP_RE.search(line):
                offenders.append(f"{path}:{lineno}: {line.strip()}")
    assert offenders == [], (
        "interpolated value inside a generated inline on<event>= handler — "
        "use an escaped data-* attribute + a delegated listener instead:\n"
        + "\n".join(offenders)
    )


# JS template literal:  onclick="forget('${name}')"
_JS_INLINE_HANDLER_INTERP_RE = re.compile(
    r"""\bon[a-z]+=(?:\\?"[^"\n]*\$\{|\\?'[^'\n]*\$\{)"""
)


def test_static_modules_do_not_interpolate_into_inline_handler_js():
    assert WEB_MODULE_FILES, "expected web ES modules to scan"
    offenders = []
    for path in WEB_MODULE_FILES:
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if _is_comment_line(line):
                continue
            if _JS_INLINE_HANDLER_INTERP_RE.search(line):
                offenders.append(f"{path}:{lineno}: {line.strip()}")
    assert offenders == [], (
        "interpolated value inside a module-built inline on<event>= handler — "
        "use an escaped data-* attribute + a delegated listener instead:\n"
        + "\n".join(offenders)
    )


WEB_MODULE_FILES = tuple(Path("deploy/assets").glob("*/js/**/*.js"))


def test_static_modules_do_not_reintroduce_json_posts_without_csrf_helper():
    """JSON POSTs go through jsonHeaders(), which attaches X-CSRF-Token."""
    assert WEB_MODULE_FILES, "expected web ES modules to scan"
    rx = re.compile(
        r"headers:\s*\{\s*['\"]Content-Type['\"]\s*:\s*"
        r"['\"]application/json['\"]\s*\}",
    )
    offenders = [str(p) for p in WEB_MODULE_FILES if rx.search(p.read_text())]
    assert offenders == []


# A browser can suppress native dialogs ("prevent this page from creating more dialogs"),
# which defeats the restart and reboot guards. Use /assets/shared/js/dialog.js.
_NATIVE_DIALOG_RE = re.compile(r"(?<![\w.$])(?:window\.)?(?:confirm|alert|prompt)\s*\(")


def _is_comment_line(line: str) -> bool:
    stripped = line.lstrip()
    return stripped.startswith(("//", "*", "/*"))


def test_static_modules_do_not_use_native_browser_dialogs():
    assert WEB_MODULE_FILES, "expected web ES modules to scan"
    offenders = []
    for path in WEB_MODULE_FILES:
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if _is_comment_line(line):
                continue
            if _NATIVE_DIALOG_RE.search(line):
                offenders.append(f"{path}:{lineno}: {line.strip()}")
    assert offenders == [], (
        "native confirm()/alert()/prompt() in canonical ES modules — use "
        "jtsConfirm/jtsAlert from /assets/shared/js/dialog.js instead:\n"
        + "\n".join(offenders)
    )


# No identifier character or dot before the name, and a string argument after it: that keeps
# out jtsConfirm, obj.alert and prose.
_NATIVE_DIALOG_CALL_RE = re.compile(
    r"(?<![\w.$])(?:window\.)?(?:confirm|alert|prompt)\s*\(\s*['\"`]"
)


def test_wizards_do_not_use_native_browser_dialogs():
    offenders = []
    for path in WEB_SETUP_FILES:
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if _is_comment_line(line):
                continue
            if _NATIVE_DIALOG_CALL_RE.search(line):
                offenders.append(f"{path}:{lineno}: {line.strip()}")
    assert offenders == [], (
        "native confirm()/alert()/prompt() in a wizard — use jtsConfirm/jtsAlert "
        "from /assets/shared/js/dialog.js instead:\n" + "\n".join(offenders)
    )


def test_wizard_python_strings_do_not_inline_dialog_helper_calls():
    uses_helper = re.compile(r"\bjts(?:Confirm|Alert|ConfirmSubmit)\s*\(")
    offenders = []
    for path in WEB_SETUP_FILES:
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if _is_comment_line(line):
                continue
            if uses_helper.search(line):
                offenders.append(f"{path}:{lineno}: {line.strip()}")
    assert offenders == [], (
        "dialog helper calls in Python-rendered wizard strings — move the "
        "interaction to a static ES module that imports /assets/shared/js/dialog.js:\n"
        + "\n".join(offenders)
    )


# app.css hides only the `[hidden]` attribute. It has no `.hidden` class rule, so an element
# that is hidden by class stays visible.
_HIDDEN_CLASSLIST_RE = re.compile(
    r"classList\.(?:add|remove|toggle)\(\s*['\"]hidden['\"]"
)
_CLASS_ATTR_RE = re.compile(r"""class=(["'])(.*?)\1""")


def test_static_modules_hide_elements_with_the_attribute_not_a_class():
    assert WEB_MODULE_FILES, "expected web ES modules to scan"
    offenders = []
    for path in WEB_MODULE_FILES:
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if _HIDDEN_CLASSLIST_RE.search(line):
                offenders.append(f"{path}:{lineno}: {line.strip()}")
    assert offenders == [], (
        "classList('hidden') with no local `.hidden` CSS rule for this page "
        "— app.css only implements the native `hidden` attribute; use "
        "`el.hidden = true/false` instead:\n" + "\n".join(offenders)
    )


def test_wizard_markup_hides_elements_with_the_attribute_not_a_class():
    offenders = []
    for path in WEB_PY_FILES:
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            for _quote, class_value in _CLASS_ATTR_RE.findall(line):
                if "hidden" in class_value.split():
                    offenders.append(f"{path}:{lineno}: {line.strip()}")
                    break
    assert offenders == [], (
        'class="...hidden..." with no local `.hidden` CSS rule for this '
        "page — app.css only implements the native `hidden` attribute; "
        "render a bare `hidden` attribute instead:\n" + "\n".join(offenders)
    )


_SHARED_ESCAPE_MODULE = Path("deploy/assets/shared/js/escape.js")
_LOCAL_ESCAPER_DEF_RE = re.compile(r"function\s+(?:escapeHtml|escapeText)\b")


# h() and svg() make untrusted strings into text nodes, so this XSS defence has one home.
_SHARED_DOM_MODULE = Path("deploy/assets/shared/js/dom.js")
_LOCAL_DOM_BUILDER_DEF_RE = re.compile(r"function\s+(?:h|svg)\b")


_SHARED_HTTP_MODULE = Path("deploy/assets/shared/js/http.js")
_LOCAL_HTTP_HELPER_DEF_RE = re.compile(
    r"(?:function\s+(?:csrfHeaders|jsonHeaders)\b"
    r"|(?:var|let|const)\s+(?:csrfHeaders|jsonHeaders)\s*=)"
)


@pytest.mark.parametrize(
    ("shared_module", "local_def_re", "label"),
    [
        pytest.param(
            _SHARED_ESCAPE_MODULE,
            _LOCAL_ESCAPER_DEF_RE,
            "the shared HTML escaper — import escapeHtml (or escapeAttr / the "
            "escapeText alias) from /assets/shared/js/escape.js instead",
            id="html_escaper",
        ),
        pytest.param(
            _SHARED_DOM_MODULE,
            _LOCAL_DOM_BUILDER_DEF_RE,
            "the shared text-node DOM builder — import h/svg from "
            "/assets/shared/js/dom.js instead (it is the one home for the "
            "XSS-safety primitive)",
            id="dom_builder",
        ),
        pytest.param(
            _SHARED_HTTP_MODULE,
            _LOCAL_HTTP_HELPER_DEF_RE,
            "the shared CSRF/JSON fetch helpers — import csrfHeaders / "
            "jsonHeaders from /assets/shared/js/http.js instead",
            id="csrf_helpers",
        ),
    ],
)
def test_modules_do_not_redefine_a_shared_js_primitive(shared_module, local_def_re, label):
    assert WEB_MODULE_FILES, "expected web ES modules to scan"
    offenders = []
    for path in WEB_MODULE_FILES:
        if path.resolve() == shared_module.resolve():
            continue
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if local_def_re.search(line):
                offenders.append(f"{path}:{lineno}: {line.strip()}")
    assert offenders == [], (
        f"these modules redefine {label}:\n" + "\n".join(offenders)
    )


# Shrink-only ratchet: a new page never adds an entry (ADR-0253 section 4).
_INLINE_STYLE_ALLOWLIST = {}

_INLINE_STYLE_RE = re.compile(r"""style=["']""")


def test_web_pages_inline_style_counts_match_the_shrink_only_allowlist():
    counts = {}
    for path in WEB_PY_FILES:
        n = len(_INLINE_STYLE_RE.findall(path.read_text()))
        if n:
            counts[path.name] = n
    assert counts == _INLINE_STYLE_ALLOWLIST, (
        "inline style= counts drifted from the shrink-only allowlist "
        "(inline-style guard; see ADR-0253 and #4635) — lower an entry as "
        f"its page is cleaned up, never raise one without a ledger row: {counts}"
    )


# Pages are scanned, not rendered, because most need a live daemon. A page with a
# client-rendered header (`chrome.js`) is checked on its <title> only.
_PAGE_MODULE = {
    "/sources/": "sources_setup",
    "/spotify/": "spotify_setup",
    "/bluetooth/": "bluetooth_setup",
    "/sound/eq/": "sound_setup",
    "/sound/speaker/": "sound_setup",
    "/sound/output/": "sound_setup",
    "/sound/speaker/crossover/": "correction_crossover_flow",
    "/sound/measurements/": "correction_measurements",
    "/assistant/voice/": "voice_page",
    "/assistant/wake/": "wake_setup",
    "/assistant/chat/": "chat_setup",
    "/assistant/tools/": "tools_setup",
    "/assistant/weather/": "weather_setup",
    "/assistant/transit/": "transit_page",
    "/assistant/google/": "google_setup",
    "/assistant/ha/": "home_assistant_setup",
    "/wifi/": "wifi_setup",
    "/sound/pair/": "rooms_setup",
    "/system/": "system_setup",
    "/speaker/": "speaker_setup",
}

# Shrink-only ratchet: a new page never adds an entry (ADR-0253 section 4).
_TITLE_ALLOWLIST = {}


def _scope(fn: ast.FunctionDef) -> tuple[dict, list]:
    """The nodes each name in `fn` can hold, and (title, back link) of each `canonical_page()`."""
    args = fn.args
    positional = [*args.posonlyargs, *args.args]
    names: dict[str, list] = {}
    for param, default in zip(
        positional[len(positional) - len(args.defaults):], args.defaults
    ):
        names[param.arg] = [default]
    for param, default in zip(args.kwonlyargs, args.kw_defaults):
        if default is not None:
            names[param.arg] = [default]
    calls = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "canonical_page":
            kwargs = {k.arg: k.value for k in node.keywords}
            calls.append((node.args[0], kwargs.get("back_href")))
    return names, calls


def _literals(names: dict, node, resolve: bool = True) -> set[str]:
    """An interpolated part becomes NUL, so an f-string URL still gives a comparable path."""
    if isinstance(node, ast.Constant):
        return {node.value} if isinstance(node.value, str) else set()
    if isinstance(node, ast.JoinedStr):
        return {"".join(
            v.value if isinstance(v, ast.Constant) else "\x00" for v in node.values
        )}
    if isinstance(node, ast.IfExp):
        return _literals(names, node.body, resolve) | _literals(
            names, node.orelse, resolve
        )
    if not (isinstance(node, ast.Name) and resolve):
        return set()
    found: set[str] = set()
    for value in names.get(node.id, ()):
        found |= _literals(names, value, resolve=False)
    return found


@functools.lru_cache(maxsize=None)
def _page_strings(module: str) -> tuple[frozenset, frozenset, frozenset]:
    """(<title>s, header titles, back-link paths) a page module can render."""
    tree = ast.parse(Path(f"jasper/web/{module}.py").read_text())
    scopes = [
        _scope(fn)
        for fn in ast.walk(tree)
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    found = {"title": set(), "header": set()}
    backs: set[str] = set()
    for names, calls in scopes:
        for title, back in calls:
            found["title"] |= _literals(names, title)
            if back is not None:
                found["header"] |= _literals(names, title)
                backs |= _literals(names, back)
    paths = {urllib.parse.urlsplit(b).path or "/" for b in backs}
    return frozenset(found["title"]), frozenset(found["header"]), frozenset(paths)


@functools.lru_cache(maxsize=None)
def _hub_strings(path: str) -> tuple[frozenset, frozenset, frozenset]:
    page = render_hub(path, caps={}, app_css_version="testsha")
    return (
        frozenset(re.findall(r"<title>([^<]*)</title>", page)),
        frozenset(re.findall(r'<h1 class="app-header__title">([^<]*)</h1>', page)),
        frozenset(re.findall(r'<a class="icon-button" href="([^"]*)"', page)),
    )


def test_nav_row_labels_match_their_pages_or_the_shrink_only_allowlist():
    mismatched = {}
    for row in NAV:
        titles, headers, backs = (
            _hub_strings(row.path)
            if row.path in hub_paths()
            else _page_strings(_PAGE_MODULE[row.path])
        )
        bad = set()
        if row.label not in titles:
            bad.add("title")
        if headers and row.label not in headers:
            bad.add("header")
        if backs and row.parent not in backs:
            bad.add("back")
        if bad:
            mismatched[(row.path, row.label)] = bad

    assert mismatched == _TITLE_ALLOWLIST, (
        "landing label, <title>, header title and back link must agree "
        "(docs/web-ia.md §2) — drop an allowlist entry as its page is fixed: "
        f"{mismatched}"
    )
