# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the /system/ dashboard server (jasper.web.system_setup)."""
from __future__ import annotations

import json
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from jasper.platform.systemd import make_http_server
from jasper.web import system_setup


_NODE = shutil.which("node")
_NAV_HARNESS = Path(__file__).resolve().parents[1] / "js" / "system_status_navigation_test.mjs"
_AUDIO_HARNESS = Path(__file__).resolve().parents[1] / "js" / "system_audio_sections_test.mjs"
_LATENCY_HARNESS = Path(__file__).resolve().parents[1] / "js" / "system_latency_control_test.mjs"
_TRANSPORT_PARK_HARNESS = (
    Path(__file__).resolve().parents[1] / "js" / "system_transport_park_test.mjs"
)
_DIAGNOSTICS_RENDER_HARNESS = (
    Path(__file__).resolve().parents[1] / "js" / "system_diagnostics_render_test.mjs"
)
_MAIN_JS = (
    Path(__file__).resolve().parents[2]
    / "deploy" / "assets" / "system-status" / "js" / "main.js"
)
_AUDIO_SECTIONS_JS = (
    Path(__file__).resolve().parents[2]
    / "deploy" / "assets" / "system-status" / "js" / "audio-sections.js"
)


def _http_get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_status_navigation_runtime_contract() -> None:
    if _NODE is None:
        pytest.skip("node not on PATH")
    proc = subprocess.run(
        [_NODE, str(_NAV_HARNESS), str(_MAIN_JS)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"ok": True}


def test_audio_sections_runtime_contract() -> None:
    if _NODE is None:
        pytest.skip("node not on PATH")
    proc = subprocess.run(
        [_NODE, str(_AUDIO_HARNESS), str(_AUDIO_SECTIONS_JS)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"ok": True}


def test_transport_park_card_runtime_contract() -> None:
    """The park card's model, its body, and where its section lands."""
    if _NODE is None:
        pytest.skip("node not on PATH")
    js_dir = (
        Path(__file__).resolve().parents[2]
        / "deploy" / "assets" / "system-status" / "js"
    )
    proc = subprocess.run(
        [
            _NODE,
            str(_TRANSPORT_PARK_HARNESS),
            str(js_dir / "sections.js"),
            str(js_dir / "views.js"),
        ],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"ok": True}


@pytest.fixture
def dashboard_server():
    srv = make_http_server(("127.0.0.1", 0), system_setup._make_handler())
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


def test_root_serves_canonical_shell(dashboard_server) -> None:
    """The page is the canonical design-system shell: the shared app.css
    link, the icon sprite, and the ES module entry."""
    status, body = _http_get(f"{dashboard_server}/")
    assert status == 200
    text = body.decode("utf-8")
    # Canonical shell from canonical_page().
    assert "<!doctype html>" in text
    assert "/assets/app.css?v=" in text  # shared stylesheet, cache-busted
    assert 'id="icon-back"' in text  # shared inline sprite
    assert '<div id="app"' in text  # mount point
    assert 'data-view="system"' in text
    assert "Loading the dashboard" in text  # boot placeholder (visible if modules fail to load)
    assert '<script type="module" src="/assets/system-status/js/main.js">' in text
    # Page CSS is a linked static file now (lintable + cacheable), not inlined.
    assert "/assets/system-status/system.css?v=" in text
    assert "<style>" not in text
    # The behaviour moved out of the HTML — no inline script, no old ids.
    assert "function render" not in text
    assert "data-converter" not in text
    assert 'id="spark-memory"' not in text
    assert 'id="airplay-card"' not in text
    assert "serviceMemoryMb" not in text


def test_audio_route_serves_same_shell_with_audio_view_marker(dashboard_server) -> None:
    status, body = _http_get(f"{dashboard_server}/audio/")
    assert status == 200
    text = body.decode("utf-8")
    assert "<title>Status</title>" in text
    assert 'id="app" data-view="audio"' in text
    assert '<script type="module" src="/assets/system-status/js/main.js">' in text
    assert "/assets/system-status/system.css?v=" in text


def test_render_page_fails_closed_to_known_view_marker() -> None:
    text = system_setup._render_page(view='audio" onmouseover="bad').decode()
    assert 'data-view="system"' in text
    assert "onmouseover" not in text


_ASSETS_DIR = Path(__file__).resolve().parents[2] / "deploy" / "assets"
_MODULE_DIR = _ASSETS_DIR / "system-status" / "js"

_SHARED_HTTP_JS = _ASSETS_DIR / "shared" / "js" / "http.js"
_SHARED_DOM_JS = _ASSETS_DIR / "shared" / "js" / "dom.js"


# The /system/ UI is a layered set of static ES modules. These guards scan
# the combined module text so they survive refactors that move a string from
# one module to another (only the layout, not the behaviour, should change).
# The text-node DOM builder (h()/svg()) is no longer a per-page module — it
# was promoted to the shared /assets/shared/js/dom.js owner — so it is folded
# in via _system_js() below rather than listed here.
_EXPECTED_MODULES = (
    "format", "charts", "components", "sections", "audio-sections", "audio-view",
    "views", "actions",
    "main",
)


def _system_js() -> str:
    parts = [(_MODULE_DIR / f"{name}.js").read_text() for name in _EXPECTED_MODULES]
    parts.append(_SHARED_HTTP_JS.read_text())
    parts.append(_SHARED_DOM_JS.read_text())
    return "\n".join(parts)


def test_static_modules_present() -> None:
    """The /system/ UI ships as static ES modules (served + revalidated by
    nginx, copied by install.sh). Every layer must exist in the repo."""
    for name in _EXPECTED_MODULES:
        assert (_MODULE_DIR / f"{name}.js").is_file(), f"missing module {name}.js"


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
def test_usb_latency_control_reports_recovery_and_apply_failure() -> None:
    subprocess.run(
        [
            _NODE,
            str(_LATENCY_HARNESS),
            str(_MODULE_DIR / "sections.js"),
            str(_MODULE_DIR / "actions.js"),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def test_diagnostics_render_runtime_contract() -> None:
    """SYS-2: the diagnostics table leads with its verdict and sorts rows
    fail, warn, skipped, ok."""
    if _NODE is None:
        pytest.skip("node not on PATH")
    proc = subprocess.run(
        [_NODE, str(_DIAGNOSTICS_RENDER_HARNESS), str(_MODULE_DIR / "actions.js")],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"ok": True}


def test_unknown_route_404(dashboard_server) -> None:
    status, _ = _http_get(f"{dashboard_server}/nope")
    assert status == 404
    status, _ = _http_get(f"{dashboard_server}/audio/nope")
    assert status == 404
