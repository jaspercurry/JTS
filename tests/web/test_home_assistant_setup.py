# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.control.service_restart import RestartResult

import json
import threading
import urllib.error
import urllib.parse
import urllib.request

import httpx
import pytest

from jasper.platform.systemd import make_http_server
from jasper.tools import home_assistant_client as ha_mod
from jasper.web import home_assistant_setup as ha_setup
from jasper.control.service_restart import RestartOutcome
from jasper.web._common import RESTART_CLAUSE

# Taken before a fixture replaces it.
_REAL_VERIFY_SYNC = ha_setup.verify_sync


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("homeassistant.local", "http://homeassistant.local:8123"),
        ("homeassistant.local:8123", "http://homeassistant.local:8123"),
        ("homeassistant.local:8123/", "http://homeassistant.local:8123"),
        ("http://homeassistant.local:8123/", "http://homeassistant.local:8123"),
        ("http://homeassistant.local:8123/api", "http://homeassistant.local:8123"),
        ("http://homeassistant.local:8123/api/", "http://homeassistant.local:8123"),
        ("192.168.1.42:8123", "http://192.168.1.42:8123"),
        ("192.168.1.42", "http://192.168.1.42:8123"),
        ("https://my-ha.example.com", "https://my-ha.example.com"),
        ("https://my-ha.example.com:8443/api", "https://my-ha.example.com:8443"),
        ("  http://x:8123  ", "http://x:8123"),
        ("HTTP://x:8123", "http://x:8123"),
        ("ftp://x", ""),
        ("", ""),
        ("[::1", ""),
        (f"eyJhbGciOiJIUzI1NiJ9.{'a' * 100}.{'b' * 43}", ""),
    ],
)
def test_normalize_url(raw, expected):
    assert ha_setup._normalize_url(raw) == expected


def test_recent_urls_empty_when_unset():
    assert ha_setup._recent_urls({}) == []


def test_recent_urls_returns_parsed_list():
    state = {ha_setup.ENV_RECENT_URLS: json.dumps(["http://a:8123", "http://b:8123"])}
    assert ha_setup._recent_urls(state) == ["http://a:8123", "http://b:8123"]


def test_recent_urls_handles_garbage_value_gracefully():
    assert ha_setup._recent_urls({ha_setup.ENV_RECENT_URLS: "not-json"}) == []
    assert ha_setup._recent_urls({ha_setup.ENV_RECENT_URLS: '"a-string-not-list"'}) == []


def test_recent_urls_capped_at_max():
    state = {ha_setup.ENV_RECENT_URLS: json.dumps([f"http://{i}" for i in range(10)])}
    assert len(ha_setup._recent_urls(state)) == ha_setup.RECENT_URLS_MAX


def test_push_recent_url_moves_to_front():
    out = ha_setup._push_recent_url(["a", "b", "c"], "b")
    assert out == ["b", "a", "c"]


def test_push_recent_url_dedupes_new_first():
    out = ha_setup._push_recent_url(["a", "b"], "c")
    assert out == ["c", "a", "b"]


def test_push_recent_url_caps_at_max():
    out = ha_setup._push_recent_url(["a", "b", "c"], "d")
    assert out == ["d", "a", "b"]
    assert len(out) == ha_setup.RECENT_URLS_MAX


def test_state_machine_none_when_empty():
    assert ha_setup._state_machine({}) == "none"


def test_state_machine_partial_when_url_no_token():
    assert ha_setup._state_machine({ha_setup.ENV_URL: "http://x:8123"}) == "partial"


def test_state_machine_connected_when_url_and_token():
    assert ha_setup._state_machine({
        ha_setup.ENV_URL: "http://x:8123",
        ha_setup.ENV_TOKEN: "abc",
    }) == "connected"


def test_profile_link_appended_to_url():
    assert ha_setup._profile_link("http://x:8123") == "http://x:8123/profile/security"


def test_profile_link_empty_for_empty_url():
    assert ha_setup._profile_link("") == ""


def _ds(**kw):
    from jasper.net.mdns import DiscoveredService
    base = dict(
        name="Home._home-assistant._tcp.local.",
        server="abc-uuid.local.",
        addresses=("192.168.1.42",),
        port=8123,
        txt={},
    )
    base.update(kw)
    return DiscoveredService(**base)


def test_discover_sync_maps_browse_once_to_output_dict(monkeypatch):
    import jasper.net.mdns as mdns

    captured = {}

    def _fake(service_type, *, timeout):
        captured["service_type"] = service_type
        captured["timeout"] = timeout
        return [_ds(txt={"location_name": "My House", "version": "2026.6.1"})]

    monkeypatch.setattr(mdns, "browse_once", _fake)
    out = ha_setup.discover_sync(3.0)
    assert captured["service_type"] == ha_setup.HA_SERVICE_TYPE
    assert captured["timeout"] == 3.0
    assert out == [{
        "name": "Home._home-assistant._tcp.local.",
        "host": "abc-uuid.local",  # trailing mDNS dot stripped
        "port": "8123",
        "location_name": "My House",
        "version": "2026.6.1",
        "url": "http://192.168.1.42:8123",
    }]


def test_discover_sync_defaults_location_name_when_txt_absent(monkeypatch):
    import jasper.net.mdns as mdns
    monkeypatch.setattr(mdns, "browse_once", lambda st, *, timeout: [_ds(txt={})])
    out = ha_setup.discover_sync()
    assert len(out) == 1
    assert out[0]["location_name"] == "Home Assistant"
    assert out[0]["version"] == ""


def test_discover_sync_prefers_resolved_ipv4_address_over_srv_host(monkeypatch):
    """``browse_once`` is V4Only, so addresses[0] is IPv4."""
    import jasper.net.mdns as mdns
    monkeypatch.setattr(
        mdns, "browse_once",
        lambda st, *, timeout: [_ds(server="homeassistant.local.", addresses=("10.0.0.7",))],
    )
    out = ha_setup.discover_sync()
    assert out[0]["host"] == "homeassistant.local"
    assert out[0]["url"] == "http://10.0.0.7:8123"


def test_discover_sync_defaults_port_to_8123_when_srv_reports_none(monkeypatch):
    """``browse_once`` gives port 0 when zeroconf reported none."""
    import jasper.net.mdns as mdns
    monkeypatch.setattr(
        mdns, "browse_once",
        lambda st, *, timeout: [_ds(port=0)],
    )
    out = ha_setup.discover_sync()
    assert out[0]["port"] == "8123"
    assert out[0]["url"].endswith(":8123")


def test_discover_sync_returns_empty_when_browse_once_returns_empty(monkeypatch):
    import jasper.net.mdns as mdns
    monkeypatch.setattr(mdns, "browse_once", lambda st, *, timeout: [])
    assert ha_setup.discover_sync() == []


def test_discover_sync_never_raises_when_browse_once_raises(monkeypatch):
    """POST /discover must never answer 500."""
    import jasper.net.mdns as mdns

    def _boom(st, *, timeout):
        raise RuntimeError("zeroconf exploded")

    monkeypatch.setattr(mdns, "browse_once", _boom)
    assert ha_setup.discover_sync() == []


@pytest.fixture
def wizard_server(tmp_path, monkeypatch):
    state_path = str(tmp_path / "home_assistant.env")

    restarts: list[None] = []
    monkeypatch.setattr(
        ha_setup, "restart_voice_daemon",
        lambda: RestartResult(restarts.append(None) or RestartOutcome.RAN),
    )
    monkeypatch.setattr(
        ha_setup, "verify_sync",
        lambda url, token, *, verify_ssl=True: {
            "ok": True, "url": url, "instance_name": "Home", "version": "2026.5.1",
            "agents": [{"entity_id": "conversation.home_assistant", "name": "Home Assistant"}],
        },
    )
    monkeypatch.setattr(ha_setup, "discover_sync", lambda timeout=None: [])

    server = make_http_server(
        ("127.0.0.1", 0), ha_setup._make_handler({"state_path": state_path}),
    )
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    port = server.server_address[1]
    try:
        yield (f"http://127.0.0.1:{port}", state_path, restarts)
    finally:
        server.shutdown()
        server.server_close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_303(self, req, fp, code, msg, headers):  # noqa: ARG002
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)
    http_error_301 = http_error_302 = http_error_307 = http_error_308 = http_error_303


_opener = urllib.request.build_opener(_NoRedirect())


def _get(url: str) -> tuple[int, str]:
    try:
        with _opener.open(url) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode() if hasattr(e, "read") else ""


def _post(url: str, form: dict) -> tuple[int, str, str | None]:
    import http.cookiejar
    from tests._web_test_helpers import CSRF_COOKIE_NAME, CSRF_FORM_FIELD

    parsed = urllib.parse.urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    jar = http.cookiejar.CookieJar()
    cookie_opener = urllib.request.build_opener(
        _NoRedirect(), urllib.request.HTTPCookieProcessor(jar),
    )
    try:
        cookie_opener.open(base + "/").read()
    except urllib.error.HTTPError:
        pass
    token = ""
    for cookie in jar:
        if cookie.name == CSRF_COOKIE_NAME:
            token = cookie.value
            break

    payload = dict(form)
    if token:
        payload[CSRF_FORM_FIELD] = token
    body = urllib.parse.urlencode(payload).encode()
    req = urllib.request.Request(url, data=body, method="POST")

    def _maybe_append_flash(loc: str | None) -> str | None:
        # The flash travels in the jts_flash cookie, not in the Location header.
        for cookie in jar:
            if cookie.name == "jts_flash":
                flash = urllib.parse.unquote(cookie.value or "")
                if not loc:
                    return f"#{flash}"
                return f"{loc}#{flash}"
        return loc

    try:
        with cookie_opener.open(req) as r:
            return r.status, r.read().decode(), _maybe_append_flash(r.headers.get("Location"))
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location") if e.headers else None
        loc = _maybe_append_flash(loc)
        return e.code, e.read().decode() if hasattr(e, "read") else "", loc


def test_get_cold_renders_state_none(wizard_server):
    base_url, _, _ = wizard_server
    status, body = _get(f"{base_url}/")
    assert status == 200
    assert "Find Home Assistant on this network" in body
    assert "manual" in body.lower() or "manually" in body.lower()


def test_save_url_only_transitions_to_state_partial(wizard_server):
    base_url, state_path, restarts = wizard_server
    status, _, loc = _post(f"{base_url}/save", {
        "url": "homeassistant.local:8123",
        "token": "",
        "agent_id": "",
    })
    assert status == 303
    assert loc == "./"
    saved = _read_env(state_path)
    assert saved[ha_setup.ENV_URL] == "http://homeassistant.local:8123"
    assert ha_setup.ENV_TOKEN not in saved
    assert restarts == []


def test_get_after_url_save_renders_state_partial(wizard_server):
    base_url, state_path, _ = wizard_server
    _post(f"{base_url}/save", {"url": "homeassistant.local", "token": "", "agent_id": ""})
    status, body = _get(f"{base_url}/")
    assert status == 200
    assert "homeassistant.local:8123" in body
    assert "Long-Lived Access Token" in body
    assert "/profile/security" in body


def test_save_full_round_trip_writes_env_and_restarts(wizard_server):
    base_url, state_path, restarts = wizard_server
    status, _, loc = _post(f"{base_url}/save", {
        "url": "homeassistant.local",
        "token": "eyJ0eXAi.test-token",
        "agent_id": "",
    })
    assert status == 303
    assert "Connected to Home" in urllib.parse.unquote(loc)
    # The connected page shows "Configuring…" while the daemon restarts.
    assert "restarting=1" in loc
    saved = _read_env(state_path)
    assert saved[ha_setup.ENV_URL] == "http://homeassistant.local:8123"
    assert saved[ha_setup.ENV_TOKEN] == "eyJ0eXAi.test-token"
    recent = json.loads(saved[ha_setup.ENV_RECENT_URLS])
    assert recent == ["http://homeassistant.local:8123"]
    assert len(restarts) == 1


def test_verify_ssl_env_var_constant_matches_module():
    assert ha_setup.ENV_URL == ha_mod.ENV_URL == "JASPER_HA_URL"
    assert ha_setup.ENV_TOKEN == ha_mod.ENV_TOKEN == "JASPER_HA_TOKEN"
    assert ha_setup.ENV_AGENT_ID == ha_mod.ENV_AGENT_ID == "JASPER_HA_AGENT_ID"
    assert ha_setup.ENV_VERIFY_SSL == ha_mod.ENV_VERIFY_SSL == "JASPER_HA_VERIFY_SSL"
    assert ha_setup.ENV_RECENT_URLS == ha_mod.ENV_RECENT_URLS == "JASPER_HA_RECENT_URLS"


@pytest.mark.parametrize(
    "value, expected", [(None, True), ("potato", True), (" FALSE ", False)],
)
def test_verify_ssl_stays_on_unless_the_state_says_false(value, expected):
    state = {} if value is None else {ha_setup.ENV_VERIFY_SSL: value}

    assert ha_mod.verify_ssl_from_state(state) is expected


def test_save_persists_verify_ssl_off_when_user_accepts_self_signed(wizard_server):
    """The checkbox is `accept_self_signed`, not `verify_ssl`, so its checked state
    matches the user's intent."""
    base_url, state_path, _ = wizard_server
    _post(f"{base_url}/save", {
        "url": "https://homeassistant.local:8123",
        "token": "test-token",
        "agent_id": "",
        "accept_self_signed_present": "1",
        "accept_self_signed": "on",  # CHECKED
    })
    saved = _read_env(state_path)
    assert saved[ha_setup.ENV_VERIFY_SSL] == "0"


def test_save_keeps_verify_ssl_strict_when_user_rejects_self_signed(wizard_server):
    """An absent key means strict verification, the safe default."""
    base_url, state_path, _ = wizard_server
    _post(f"{base_url}/save", {
        "url": "https://homeassistant.local:8123",
        "token": "test-token",
        "agent_id": "",
        "accept_self_signed_present": "1",
        # An unchecked box posts nothing.
    })
    saved = _read_env(state_path)
    assert ha_setup.ENV_VERIFY_SSL not in saved


def test_save_omits_verify_ssl_when_default_safe(wizard_server):
    """The state-1 form has no checkbox."""
    base_url, state_path, _ = wizard_server
    _post(f"{base_url}/save", {
        "url": "homeassistant.local",
        "token": "test-token",
        "agent_id": "",
    })
    saved = _read_env(state_path)
    assert ha_setup.ENV_VERIFY_SSL not in saved


def test_state_partial_renders_checkbox_for_https_url(wizard_server):
    base_url, state_path, _ = wizard_server
    _post(f"{base_url}/save", {
        "url": "https://homeassistant.local:8123",
        "token": "",
        "agent_id": "",
    })
    _, body = _get(f"{base_url}/")
    assert "Accept a self-signed certificate" in body
    assert "accept_self_signed" in body
    assert "accept_self_signed_present" in body


def test_state_partial_omits_checkbox_for_http_url(wizard_server):
    base_url, state_path, _ = wizard_server
    _post(f"{base_url}/save", {
        "url": "homeassistant.local",  # normalizes to http://
        "token": "",
        "agent_id": "",
    })
    _, body = _get(f"{base_url}/")
    assert "Accept a self-signed certificate" not in body


def test_save_with_invalid_token_keeps_url_drops_token(wizard_server, monkeypatch):
    base_url, state_path, restarts = wizard_server
    monkeypatch.setattr(
        ha_setup, "verify_sync",
        lambda url, token, *, verify_ssl=True: {"ok": False, "error": "Token wasn't accepted."},
    )
    status, body, _ = _post(f"{base_url}/save", {
        "url": "homeassistant.local",
        "token": "bad-token",
        "agent_id": "",
    })
    assert status == 422
    assert "Token wasn&#x27;t accepted" in body
    assert 'value="http://homeassistant.local:8123"' in body
    assert "bad-token" not in body
    saved = _read_env(state_path)
    assert saved[ha_setup.ENV_URL] == "http://homeassistant.local:8123"
    assert ha_setup.ENV_TOKEN not in saved
    assert restarts == []


@pytest.mark.parametrize("url, shown", [
    ("://not-a-url", "://not-a-url"),
    ("ftp://homeassistant.local", "ftp://homeassistant.local"),
    ("ftp://user:typed-token@homeassistant.local", ""),
    ("ftp://homeassistant.local?api_password=typed-token", ""),
    ("ftp://" + "typed-token" * 16, ""),
])
def test_save_rejects_garbage_url(wizard_server, monkeypatch, url, shown):
    base_url, state_path, _ = wizard_server
    monkeypatch.setattr(
        ha_setup, "verify_sync",
        lambda url, token, *, verify_ssl=True: pytest.fail("verify should not be called"),
    )
    status, body, _ = _post(f"{base_url}/save", {
        "url": url,
        "token": "typed-token",
        "agent_id": "",
    })
    assert status == 422
    assert "banner--danger" in body
    assert f'value="{shown}"' in body
    assert "typed-token" not in body
    assert ha_setup.read_env_file(state_path) == {}


def test_disconnect_clears_token_keeps_recent_urls(wizard_server):
    base_url, state_path, restarts = wizard_server
    _post(f"{base_url}/save", {
        "url": "homeassistant.local",
        "token": "valid-token",
        "agent_id": "",
    })
    restarts.clear()
    status, _, _ = _post(f"{base_url}/disconnect", {})
    assert status == 303
    saved = _read_env(state_path)
    assert ha_setup.ENV_URL not in saved
    assert ha_setup.ENV_TOKEN not in saved
    assert ha_setup.ENV_RECENT_URLS in saved
    assert len(restarts) == 1


@pytest.mark.parametrize("outcome", list(RestartOutcome))
def test_disconnect_describes_the_restart_it_actually_got(
    wizard_server, monkeypatch, outcome,
):
    base_url, *_ = wizard_server
    _post(f"{base_url}/save", {
        "url": "homeassistant.local", "token": "valid-token", "agent_id": "",
    })
    monkeypatch.setattr(ha_setup, "restart_voice_daemon", lambda: RestartResult(outcome))
    status, _, loc = _post(f"{base_url}/disconnect", {})
    assert status == 303
    flash = urllib.parse.unquote((loc or "").split("#", 1)[-1])
    assert flash.partition(":")[2] == "Disconnected." + RESTART_CLAUSE[outcome]


def test_reset_clears_url_keeps_recent_urls(wizard_server):
    base_url, state_path, _ = wizard_server
    _post(f"{base_url}/save", {"url": "homeassistant.local", "token": "", "agent_id": ""})
    _post(f"{base_url}/save", {
        "url": "homeassistant.local",
        "token": "good-token",
        "agent_id": "",
    })
    status, _ = _get(f"{base_url}/reset")
    assert status == 303
    saved = _read_env(state_path)
    assert ha_setup.ENV_URL not in saved
    assert ha_setup.ENV_TOKEN not in saved
    assert ha_setup.ENV_RECENT_URLS in saved


def test_discover_endpoint_returns_json_list(wizard_server, monkeypatch):
    base_url, _, _ = wizard_server
    monkeypatch.setattr(ha_setup, "discover_sync", lambda timeout=None: [
        {
            "name": "Home._home-assistant._tcp.local.",
            "host": "abc-uuid.local.",
            "port": "8123",
            "location_name": "Home",
            "version": "2026.5.1",
            "url": "http://192.168.1.42:8123",
        },
    ])
    body = urllib.parse.urlencode({}).encode()
    req = urllib.request.Request(f"{base_url}/discover", data=body, method="POST")
    with urllib.request.urlopen(req) as r:
        data = json.loads(r.read())
    assert "instances" in data
    assert len(data["instances"]) == 1
    assert data["instances"][0]["location_name"] == "Home"
    assert data["instances"][0]["url"] == "http://192.168.1.42:8123"


def test_verify_endpoint_lists_conversation_agents(wizard_server, monkeypatch):
    """POST /verify takes no body: it reads the URL and the token from the env file."""
    bodies = {
        "/api/": {"message": "API running."},
        "/api/config": {"location_name": "Chez Jasper", "version": "2026.5.1"},
        "/api/states": [
            {"entity_id": "conversation.home_assistant",
             "attributes": {"friendly_name": "Home Assistant"}},
            {"entity_id": "conversation.no_name", "attributes": {}},
            {"entity_id": "light.bedroom",
             "attributes": {"friendly_name": "Bedroom"}},
        ],
    }
    unexpected: list[str] = []

    def handler(request):
        # An AssertionError here is swallowed by verify_sync's blanket
        # except, so unexpected paths are collected and asserted below.
        assert request.url.host == "homeassistant.local"
        assert request.headers["Authorization"] == "Bearer good-token"
        if request.url.path not in bodies:
            unexpected.append(request.url.path)
            return httpx.Response(404)
        return httpx.Response(200, json=bodies[request.url.path])

    real_ha_client = ha_setup._ha_mod.HAClient
    monkeypatch.setattr(
        ha_setup._ha_mod, "HAClient",
        lambda **kw: real_ha_client(
            **kw, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ),
    )
    monkeypatch.setattr(ha_setup, "verify_sync", _REAL_VERIFY_SYNC)

    base_url, _, _ = wizard_server
    _post(f"{base_url}/save", {
        "url": "homeassistant.local",
        "token": "good-token",
        "agent_id": "",
    })
    body = urllib.parse.urlencode({}).encode()
    req = urllib.request.Request(f"{base_url}/verify", data=body, method="POST")
    with urllib.request.urlopen(req) as r:
        data = json.loads(r.read())

    assert data["ok"] is True
    assert data["url"] == "http://homeassistant.local:8123"
    assert data["instance_name"] == "Chez Jasper"
    assert data["version"] == "2026.5.1"
    assert data["agents"] == [
        {"entity_id": "conversation.home_assistant", "name": "Home Assistant"},
        {"entity_id": "conversation.no_name", "name": "no_name"},
    ]
    assert unexpected == []


def test_ready_endpoint_returns_yes_when_ha_reachable(wizard_server, monkeypatch):
    """The connected page polls /ready during the restart after a save."""
    monkeypatch.setattr(
        ha_setup, "ready_sync",
        lambda url, token, *, verify_ssl=True: {"ok": True},
    )
    base_url, _, _ = wizard_server
    _post(f"{base_url}/save", {
        "url": "homeassistant.local",
        "token": "good-token",
        "agent_id": "",
    })
    body = urllib.parse.urlencode({}).encode()
    req = urllib.request.Request(f"{base_url}/ready", data=body, method="POST")
    with urllib.request.urlopen(req) as r:
        data = json.loads(r.read())
    assert data == {"ok": True}


def test_ready_endpoint_returns_no_when_unconfigured(wizard_server):
    base_url, _, _ = wizard_server
    body = urllib.parse.urlencode({}).encode()
    req = urllib.request.Request(f"{base_url}/ready", data=body, method="POST")
    with urllib.request.urlopen(req) as r:
        data = json.loads(r.read())
    assert data == {"ok": False}


def test_state_connected_html_masks_token(wizard_server):
    """Secrets: the page never holds the full token, only prefix…suffix."""
    base_url, _, _ = wizard_server
    _post(f"{base_url}/save", {
        "url": "homeassistant.local",
        "token": "eyJ0eXAi-very-secret-token-content-here-xyz",
        "agent_id": "",
    })
    status, body = _get(f"{base_url}/")
    assert status == 200
    assert "Connected" in body or "Disconnect" in body
    assert "eyJ0eXAi-very-secret-token-content-here-xyz" not in body
    assert "eyJ0" in body  # prefix shown
    assert "…" in body
    # These JS constants would put the token in the page.
    assert "VOICE_HA_TOKEN" not in body
    assert "VOICE_HA_URL" not in body


def _read_env(path: str) -> dict:
    out = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return out
