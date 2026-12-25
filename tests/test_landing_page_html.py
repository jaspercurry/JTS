# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Regression checks for the static landing page."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import textwrap
from html.parser import HTMLParser
from pathlib import Path

import pytest

from jasper.control.server import _GET_ROUTES, _POST_ROUTES
from jasper.identity.install_profile import system_capabilities_for_profile
from jasper.net.wifi import CONNECT_NEW_TIMEOUT_CEILING
from jasper.platform.source_intent_units import (
    USB_COUPLING_UNIT,
    unit_action_timeout_sec,
)
from jasper.web.landing import render_landing
from jasper.web.nav import hub_paths, render_hub

from . import nginx_site


_REPO = Path(__file__).resolve().parent.parent
_INDEX_PATH = _REPO / "deploy" / "index.html"
_LANDING_JS_PATH = _REPO / "deploy" / "assets" / "landing" / "js" / "main.js"
_NGINX_PATH = nginx_site.PROFILE_CONFS["full"]
_STREAMBOX_NGINX_PATH = nginx_site.PROFILE_CONFS["streambox"]
_PROFILE_BY_CONF = {v: k for k, v in nginx_site.PROFILE_CONFS.items()}


def _index_html() -> str:
    """The document nginx serves: the template with install.sh's placeholders
    (icon sprite, caps island, nav groups) substituted."""
    return render_landing(
        _INDEX_PATH.read_text(encoding="utf-8"),
        app_css_version="testsha",
        caps={},
    )


def _nginx_conf(conf_path: Path) -> str:
    return nginx_site.conf_text(_PROFILE_BY_CONF[conf_path])


def _landing_js() -> str:
    return _LANDING_JS_PATH.read_text(encoding="utf-8")


_nginx_servers = nginx_site.servers


def _proxy_upstream(block: str) -> str:
    match = re.search(r"proxy_pass +https?://([^/;\s]+)", block)
    assert match is not None, f"no proxy_pass in block: {block!r}"
    return match.group(1)


def _nginx_location_block(nginx: str, location: str) -> str:
    """The body of the first block matching an `location [<mod> ]<path>` header.

    Same parse as `_nginx_servers` — this is the by-header lookup on top of it.
    """
    modifier, _, path = location.removeprefix("location").strip().rpartition(" ")
    key = (modifier.strip(), path)
    for _ports, locations in _nginx_servers(nginx):
        if key in locations:
            return locations[key]
    raise AssertionError(f"missing nginx block: {location}")


def _conf_locations(conf: str) -> dict[frozenset[int], set[str]]:
    by_listener: dict[frozenset[int], set[str]] = {}
    for ports, locations in _nginx_servers(conf):
        by_listener.setdefault(ports, set()).update(
            f"{modifier} {path}".strip() for modifier, path in locations
        )
    return by_listener


def _volume_slider_script(js: str) -> str:
    start = js.index("// Volume slider.")
    end = js.index("// Stereo-pair banner.", start)
    return js[start:end]


def _volume_slider_dom_harness() -> str:
    """JS preamble shared by the volume-slider Node harnesses below: a
    minimal #vol-control/#vol-fill/#vol-percent DOM stand-in plus
    pointer-event/assert/delay helpers.
    """
    return """
function makeElement(id) {
  const el = {
    id,
    style: {},
    textContent: '',
    attrs: {},
    classes: new Set(),
    listeners: {},
    setAttribute(name, value) { this.attrs[name] = String(value); },
    removeAttribute(name) { delete this.attrs[name]; },
    getAttribute(name) { return this.attrs[name] || null; },
    addEventListener(type, fn) {
      (this.listeners[type] ||= []).push(fn);
    },
    getBoundingClientRect() {
      return { left: 100, top: 20, width: 200, height: 56 };
    },
    focus() { this.focused = true; },
    setPointerCapture(pointerId) { this.captured = pointerId; },
    releasePointerCapture(pointerId) { this.released = pointerId; },
  };
  el.classList = {
    toggle(name, force) {
      if (force) el.classes.add(name);
      else el.classes.delete(name);
    },
  };
  return el;
}

const elements = {
  'vol-control': makeElement('vol-control'),
  'vol-fill': makeElement('vol-fill'),
  'vol-percent': makeElement('vol-percent'),
};

elements['vol-control'].setAttribute('aria-valuenow', '50');
elements['vol-control'].setAttribute('aria-valuetext', '50%');
elements['vol-fill'].style.width = '50%';
elements['vol-percent'].textContent = '50%';

function pointerEvent(type, clientX) {
  return {
    type,
    clientX,
    pointerId: 7,
    pointerType: 'touch',
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
  };
}

function dispatch(type, e) {
  for (const fn of elements['vol-control'].listeners[type] || []) {
    fn(e);
  }
}

function assertEqual(actual, expected, message) {
  if (actual !== expected) {
    throw new Error(`${message}: expected ${expected}, got ${actual}`);
  }
}

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
"""


def test_volume_slider_pointer_drag_updates_from_bar_coordinates(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the landing-page pointer harness")

    # The slider is a named init function in the module; the harness runs the
    # slice, then boots it exactly as main.js does.
    slider = _volume_slider_script(_landing_js()) + "\ninitVolume();\n"
    harness = textwrap.dedent(
        f"""
        const vm = require('node:vm');
        const script = {json.dumps(slider)};
        const posted = [];

        function makeElement(id) {{
          const el = {{
            id,
            style: {{}},
            textContent: '',
            attrs: {{}},
            classes: new Set(),
            listeners: {{}},
            setAttribute(name, value) {{ this.attrs[name] = String(value); }},
            removeAttribute(name) {{ delete this.attrs[name]; }},
            getAttribute(name) {{ return this.attrs[name] || null; }},
            addEventListener(type, fn) {{
              (this.listeners[type] ||= []).push(fn);
            }},
            getBoundingClientRect() {{
              return {{ left: 100, top: 20, width: 200, height: 56 }};
            }},
            focus() {{ this.focused = true; }},
            setPointerCapture(pointerId) {{ this.captured = pointerId; }},
            releasePointerCapture(pointerId) {{ this.released = pointerId; }},
          }};
          el.classList = {{
            toggle(name, force) {{
              if (force) el.classes.add(name);
              else el.classes.delete(name);
            }},
          }};
          return el;
        }}

        const elements = {{
          'vol-control': makeElement('vol-control'),
          'vol-fill': makeElement('vol-fill'),
          'vol-percent': makeElement('vol-percent'),
        }};

        elements['vol-control'].setAttribute('aria-valuenow', '50');
        elements['vol-control'].setAttribute('aria-valuetext', '50%');
        elements['vol-fill'].style.width = '50%';
        elements['vol-percent'].textContent = '50%';

        function event(type, clientX) {{
          return {{
            type,
            clientX,
            pointerId: 7,
            pointerType: 'touch',
            defaultPrevented: false,
            preventDefault() {{ this.defaultPrevented = true; }},
          }};
        }}

        function dispatch(type, e) {{
          for (const fn of elements['vol-control'].listeners[type] || []) {{
            fn(e);
          }}
        }}

        function assertEqual(actual, expected, message) {{
          if (actual !== expected) {{
            throw new Error(`${{message}}: expected ${{expected}}, got ${{actual}}`);
          }}
        }}

        function delay(ms) {{
          return new Promise((resolve) => setTimeout(resolve, ms));
        }}

        (async () => {{
          const context = {{
            document: {{
              visibilityState: 'visible',
              getElementById(id) {{ return elements[id]; }},
            }},
            fetch: async (url, options = {{}}) => {{
              if (url === '/volume/set') posted.push(JSON.parse(options.body));
              return {{ ok: true, json: async () => ({{ percent: 50 }}) }};
            }},
            // Both http.js imports are stripped from the slice; the module
            // runs bare, so the harness supplies a stand-in for each.
            jsonHeaders: () => ({{ 'Content-Type': 'application/json' }}),
            startPolling(fn) {{ fn(); return () => {{}}; }},
            setTimeout,
            Promise,
            Date,
            Math,
            JSON,
          }};

          vm.runInNewContext(script, context, {{ timeout: 1000 }});
          await delay(0);

          const down = event('pointerdown', 150);
          dispatch('pointerdown', down);
          assertEqual(down.defaultPrevented, true, 'pointerdown prevents page gesture');
          assertEqual(elements['vol-control'].captured, 7, 'pointer capture id');
          assertEqual(elements['vol-control'].getAttribute('aria-valuenow'), '25', 'pointerdown value');
          assertEqual(elements['vol-percent'].textContent, '25%', 'pointerdown label');
          assertEqual(elements['vol-fill'].style.width, '25%', 'pointerdown fill');

          const move = event('pointermove', 260);
          dispatch('pointermove', move);
          assertEqual(move.defaultPrevented, true, 'pointermove prevents page gesture');
          assertEqual(elements['vol-control'].getAttribute('aria-valuenow'), '80', 'pointermove value');
          assertEqual(elements['vol-percent'].textContent, '80%', 'pointermove label');
          assertEqual(elements['vol-fill'].style.width, '80%', 'pointermove fill');

          dispatch('pointerup', event('pointerup', 320));
          assertEqual(elements['vol-control'].released, 7, 'pointer release id');
          assertEqual(elements['vol-control'].getAttribute('aria-valuenow'), '100', 'pointerup clamps high');

          await delay(200);
          assertEqual(posted.at(-1).percent, 100, 'latest posted percent');
        }})().catch((err) => {{
          console.error(err && err.stack ? err.stack : err);
          process.exit(1);
        }});
        """
    )
    script_path = tmp_path / "volume_slider_pointer_test.cjs"
    script_path.write_text(harness, encoding="utf-8")

    result = subprocess.run(
        [node, str(script_path)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_volume_slider_lock_state_machine(tmp_path: Path) -> None:
    """Each refused write (409, jasper/control/handlers/volume.py) locks the
    fader for the reason the server gave, and only the server clears it: a
    /volume poll ends a measurement hold, a /system snapshot ends the
    speaker-setup lock.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the landing-page pointer harness")

    slider = _volume_slider_script(_landing_js()) + "\ninitVolume();\n"
    harness = textwrap.dedent(
        f"""
        const vm = require('node:vm');
        const script = {json.dumps(slider)};
        const posted = [];
        const pollers = [];
        let volumeGets = 0;
        {_volume_slider_dom_harness()}
        function keyEvent(key) {{
          return {{ key, preventDefault() {{ this.defaultPrevented = true; }} }};
        }}

        function heldBody() {{
          return {{
            error: 'a measurement is in progress (owner=audio_measurement)',
            owner: 'audio_measurement',
            measurement: {{
              active: true, owner: 'audio_measurement', mode: 'gate',
              expires_in_s: 42.0, held_for_s: 3.2,
            }},
          }};
        }}

        const refusals = [
          heldBody(),
          {{
            error: 'speaker output is not ready',
            active_speaker_setup: {{ volume_allowed: false }},
          }},
          {{ error: 'some other conflict' }},
        ];
        elements['volume-safety-note'] = makeElement('volume-safety-note');
        const locked = () => elements['vol-control'].classes.has('safety-muted');
        const noteHidden = () => elements['volume-safety-note'].hidden;

        (async () => {{
          const context = {{
            document: {{
              visibilityState: 'visible',
              getElementById(id) {{ return elements[id]; }},
            }},
            fetch: async (url, options = {{}}) => {{
              if (url === '/volume/set') {{
                const body = refusals[posted.length];
                posted.push(JSON.parse(options.body));
                return {{ ok: false, status: 409, json: async () => body }};
              }}
              if (url === '/volume') {{
                volumeGets += 1;
                // First tick is the boot poll; the second stands in for
                // the hold's own release() landing server-side.
                return {{
                  ok: true,
                  json: async () => ({{
                    percent: volumeGets < 2 ? 50 : 55,
                    measurement: {{
                      active: false, owner: null, mode: null,
                      expires_in_s: null, held_for_s: null,
                    }},
                  }}),
                }};
              }}
              return {{ ok: true, json: async () => ({{}}) }};
            }},
            jsonHeaders: () => ({{ 'Content-Type': 'application/json' }}),
            startPolling(fn) {{ pollers.push(fn); fn(); return () => {{}}; }},
            setTimeout,
            Promise,
            Date,
            Math,
            JSON,
          }};

          const onSnapshot = vm.runInNewContext(script, context, {{ timeout: 1000 }});
          await delay(0);

          // (a) named-owner 409 locks the fader and shows the incumbent.
          dispatch('pointerdown', pointerEvent('pointerdown', 150));
          await delay(200);
          assertEqual(posted.length, 1, 'one write attempted');
          assertEqual(
            elements['vol-percent'].textContent,
            'Held by audio_measurement for measurement',
            'held status text names the owner',
          );
          assertEqual(
            elements['vol-control'].classes.has('safety-muted'), true,
            'fader visually disabled while held',
          );
          assertEqual(
            elements['vol-control'].getAttribute('aria-disabled'), 'true',
            'fader marked aria-disabled while held',
          );

          // (b) the next poll tick reporting the hold gone re-enables the
          // fader and restores the percent — no local deadline involved.
          await pollers[0]();
          assertEqual(
            elements['vol-control'].classes.has('safety-muted'), false,
            'fader re-enabled the tick the server reports the hold gone',
          );
          assertEqual(
            elements['vol-control'].getAttribute('aria-disabled'), null,
            'aria-disabled cleared once unheld',
          );
          assertEqual(elements['vol-percent'].textContent, '55%', 'percent restored from the server');

          // (c) a 409 that names the speaker setup locks at once and says why;
          // the next snapshot that allows volume clears it.
          dispatch('keydown', keyEvent('ArrowUp'));
          await delay(200);
          assertEqual(posted.length, 2, 'second write attempted after unlock');
          assertEqual(locked(), true, 'setup refusal locks the fader');
          assertEqual(noteHidden(), false, 'setup refusal shows its note');
          onSnapshot({{ active_speaker_output_safety: {{ safety_muted: true }} }});
          assertEqual(locked(), true, 'a snapshot that still refuses keeps the lock');
          onSnapshot({{ active_speaker_output_safety: {{ safety_muted: false }} }});
          assertEqual(locked(), false, 'a snapshot that allows volume clears the lock');
          assertEqual(noteHidden(), true, 'and hides the note');

          // (d) any other 409 falls back to the ordinary write-failed dash.
          dispatch('keydown', keyEvent('ArrowUp'));
          await delay(200);
          assertEqual(posted.length, 3, 'third write attempted after unlock');
          assertEqual(
            elements['vol-percent'].textContent, '\u2014',
            'an unnamed conflict falls back to the write-failed dash',
          );
          assertEqual(locked(), false, 'an unnamed conflict does not lock the fader');
        }})().catch((err) => {{
          console.error(err && err.stack ? err.stack : err);
          process.exit(1);
        }});
        """
    )
    script_path = tmp_path / "volume_slider_measurement_hold_test.cjs"
    script_path.write_text(harness, encoding="utf-8")

    result = subprocess.run(
        [node, str(script_path)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_volume_slider_asks_slowly_at_rest_and_follows_a_moving_level(tmp_path: Path) -> None:
    """At rest the open page asks once in 2 s; a level another control moves
    shows within that time and is then followed on every 500 ms tick."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the landing-page pointer harness")

    slider = _volume_slider_script(_landing_js()) + "\ninitVolume();\n"
    harness = textwrap.dedent(
        f"""
        const vm = require('node:vm');
        {_volume_slider_dom_harness()}
        let clock = 0;
        let level = 50;
        let poll = null;
        const asked = [];
        const shown = () => elements['vol-percent'].textContent;
        async function run(ms) {{
          for (const end = clock + ms; clock < end;) {{ clock += 500; await poll(); }}
        }}
        (async () => {{
          vm.runInNewContext({json.dumps(slider)}, {{
            document: {{ visibilityState: 'visible', getElementById: (id) => elements[id] }},
            fetch: async () => {{
              asked.push(clock);
              return {{ ok: true, json: async () => ({{ percent: level }}) }};
            }},
            startPolling(fn) {{ poll = fn; }},
            Date: {{ now: () => clock }},
          }}, {{ timeout: 1000 }});
          await run(20000);
          assertEqual(asked.filter((at) => at > 10000).length, 5, 'asks in 10 s at rest');
          level = 60;
          await run(2000);
          for (let step = 0; step < 6; step += 1) {{
            assertEqual(shown(), level + '%', 'the moving level is shown');
            level += 1;
            await run(500);
          }}
        }})().catch((err) => {{ console.error(err.stack); process.exit(1); }});
        """
    )
    script_path = tmp_path / "volume_slider_poll_rate_test.cjs"
    script_path.write_text(harness, encoding="utf-8")
    result = subprocess.run([node, str(script_path)], capture_output=True, text=True, timeout=5, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


def test_landing_page_data_requires_match_capability_map() -> None:
    # Every data-requires="X" gate on the landing page and hubs must have a
    # key X in the capability map (system_capabilities_for_profile) —
    # otherwise initSettingsStatus reads caps["X"] === undefined, fails
    # closed, and the section is hidden forever with no error — and the map
    # bakes nothing no page gates on. (Cap keys are profile-independent —
    # only the boolean values differ — so checking one profile's keys is
    # enough.)
    pages = [_index_html()] + [
        render_hub(hub, caps={}, app_css_version="testsha") for hub in hub_paths()
    ]
    used = {
        gate for page in pages for gate in re.findall(r'data-requires="([^"]+)"', page)
    }
    assert used == set(system_capabilities_for_profile("full"))


def test_streambox_shows_no_link_its_nginx_conf_cannot_serve() -> None:
    # A capability grant is what unhides a section, so widening one can
    # reveal rows linking to wizards that profile's nginx conf never routes:
    # the household taps "Voice" and gets the catch-all. Pin the seam between
    # the two files, so the next widened grant is caught. The hubs hold most
    # of those rows now, so they are walked too.
    caps = system_capabilities_for_profile("streambox")
    conf = _nginx_conf(_STREAMBOX_NGINX_PATH)
    # An exact-match block serves that one path (`= /` is the landing page,
    # `= /sound/` the hub); a prefix block serves everything under it, except
    # the `/` catch-all, which is exactly what a dead link falls to. A link is
    # served if any listener serves it, so the listener groups are unioned.
    headers = {
        header for entries in _conf_locations(conf).values() for header in entries
    }
    exact = {h.removeprefix("= ") for h in headers if h.startswith("= ")}
    served = {h for h in headers if h.startswith("/") and h != "/"}

    class _Gates(HTMLParser):
        """Collect hrefs whose whole enclosing data-requires stack is granted."""

        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.stack: list[tuple[str, str | None]] = []
            self.visible: list[str] = []

        def handle_starttag(self, tag, attrs):
            attrib = dict(attrs)
            gate = attrib.get("data-requires")
            href = attrib.get("href", "")
            if (
                href.startswith("/")
                and (gate is None or caps.get(gate) is True)
                and all(caps.get(g) is True for _, g in self.stack if g)
            ):
                self.visible.append(href.split("#")[0].split("?")[0])
            # Void elements never close, so they must not push a frame.
            if tag not in ("meta", "link", "img", "br", "hr", "input", "use"):
                self.stack.append((tag, gate))

        def handle_endtag(self, tag):
            for index in range(len(self.stack) - 1, -1, -1):
                if self.stack[index][0] == tag:
                    del self.stack[index:]
                    return

    gates = _Gates()
    gates.feed(_index_html())
    for hub in hub_paths():
        gates.feed(render_hub(hub, caps=caps, app_css_version="testsha"))
    unserved = sorted({
        href
        for href in gates.visible
        if href not in exact and not any(href.startswith(p) for p in served)
    })
    assert not unserved, (
        "landing and hub rows visible on streambox link to paths "
        f"nginx-jasper-streambox.conf does not serve: {unserved}"
    )


@pytest.mark.parametrize(
    "conf_path", (_NGINX_PATH, _STREAMBOX_NGINX_PATH), ids=lambda p: p.stem,
)
def test_nginx_has_no_tls_listener_and_no_ca_route(conf_path: Path) -> None:
    """Every page, the measurement pages included, is plain HTTP: no :443
    server, no certificate, no CA download route."""
    nginx = _nginx_conf(conf_path)
    servers = _nginx_servers(nginx)

    assert {port for ports, _ in servers for port in ports} == {80}
    assert not re.search(r"(?m)^\s*ssl_certificate", nginx)
    assert not [
        path for _, locations in servers for _, path in locations
        if path.endswith(".crt")
    ]


def test_both_nginx_profiles_have_canonical_sound_route_parity() -> None:
    # Public prefix -> what nginx leaves of it for the measurement backend.
    measurement_routes = {
        "speaker/crossover/": "crossover/",
        "measurements/": "measurements/",
    }
    for path in (_NGINX_PATH, _STREAMBOX_NGINX_PATH):
        nginx = _nginx_conf(path)
        assert "\n+    location" not in nginx

        compat = _nginx_location_block(nginx, "location /sound/")
        assert "proxy_pass http://127.0.0.1:8784/;" in compat
        assert "127.0.0.1:8770" not in compat
        assert "return 302" not in compat
        for mode in ("eq", "speaker", "output"):
            block = _nginx_location_block(nginx, f"location /sound/{mode}/")
            assert "proxy_pass http://127.0.0.1:8784/;" in block
            assert "127.0.0.1:8770" not in block
            assert f"proxy_set_header X-JTS-Sound-Page {mode};" in block

        for public_prefix, backend_prefix in measurement_routes.items():
            block = _nginx_location_block(nginx, f"location /sound/{public_prefix}")
            assert f"proxy_pass http://127.0.0.1:8770/{backend_prefix};" in block
            assert "proxy_read_timeout 600s;" in block
            assert "127.0.0.1:8784" not in block

        # The alias namespace is deleted for good (audit §2, decision 4).
        assert not re.search(r"location\s+=?\s*/correction", nginx)


# The streambox profile ships no wake stack, so its conf mounts none of the
# wake surfaces; every other `location` must exist in both, on the same
# listener. Keyed by listener ports: all three are plain-HTTP mounts.
# Removal condition and the rest of the rule: ADR-0253 §7, ADR-0268.
_CONF_LOCATION_DIFF_ALLOWLIST = {
    frozenset({80}): frozenset({
        "/aec",
        "/assistant/wake/",
        "/mic",
    }),
}


def test_both_nginx_profiles_mount_the_same_locations() -> None:
    """One conf may not gain a route the other silently misses."""
    speaker = _conf_locations(_nginx_conf(_NGINX_PATH))
    streambox = _conf_locations(_nginx_conf(_STREAMBOX_NGINX_PATH))

    assert sorted(map(sorted, speaker)) == sorted(map(sorted, streambox)), (
        "the two confs do not declare the same listeners"
    )
    for ports in speaker:
        allowed = _CONF_LOCATION_DIFF_ALLOWLIST.get(ports, frozenset())
        assert speaker[ports] - streambox[ports] == allowed, (
            f"speaker-only locations on {sorted(ports)}: "
            f"{sorted(speaker[ports] - streambox[ports])}"
        )
        assert streambox[ports] - speaker[ports] == set(), (
            f"streambox-only locations on {sorted(ports)}: "
            f"{sorted(streambox[ports] - speaker[ports])}"
        )


def test_every_proxying_block_includes_the_shared_proxy_headers() -> None:
    """A block that proxies carries the shared header snippet, not its own."""
    include = "include /etc/nginx/snippets/jts-proxy-headers.conf;"
    for path in (_NGINX_PATH, _STREAMBOX_NGINX_PATH):
        missing = sorted(
            f"{sorted(ports)} " + f"{modifier} {location}".strip()
            for ports, locations in _nginx_servers(_nginx_conf(path))
            for (modifier, location), body in locations.items()
            if "proxy_pass" in body and include not in body
        )
        assert not missing, (
            f"{path.name} blocks proxy without the shared headers: {missing}"
        )


# Every Assistant page under the hub prefix, and the upstream it reaches.
# `/wake/` is full-profile only: the streambox never gets WAKE_DETECTION.
_ASSISTANT_PAGES = {
    "/voice/": "127.0.0.1:8767",
    "/google/": "127.0.0.1:8768",
    "/wake/": "127.0.0.1:8774",
    "/transit/": "127.0.0.1:8777",
    "/ha/": "127.0.0.1:8778",
    "/weather/": "127.0.0.1:8779",
    "/tools/": "127.0.0.1:8786",
    "/chat/": "127.0.0.1:8787",
}


@pytest.mark.parametrize(
    "conf_path", (_NGINX_PATH, _STREAMBOX_NGINX_PATH), ids=lambda p: p.stem,
)
def test_assistant_pages_proxy_at_their_hub_path(conf_path: Path) -> None:
    """Each Assistant page is proxied at `/assistant/<name>/` to its upstream."""
    conf = _nginx_conf(conf_path)
    served = set()
    for ports, locations in _nginx_servers(conf):
        if 80 not in ports:
            continue
        for name, upstream in _ASSISTANT_PAGES.items():
            page = locations.get(("", f"/assistant{name}"))
            if page is None:
                continue
            assert _proxy_upstream(page) == upstream
            served.add(name)

    assert served == set(_ASSISTANT_PAGES) - (
        set() if conf_path == _NGINX_PATH else {"/wake/"}
    )


# Public path -> the jasper-control route that answers it. A page polls or posts
# these, so none may pass through a socket-activated wizard and hold it awake.
_CONTROL_READS = {
    "/volume": "/volume",
    "/grouping": "/grouping",
    "/source/state": "/source/state",
    "/system/data.json": "/system/snapshot",
    "/system/diagnostics.json": "/system/diagnostics",
}
_CONTROL_POSTS = {
    path: path for path in _POST_ROUTES if path.startswith("/system/")
}
_CONTROL_WAKE_READS = {"/aec": "/aec", "/mic": "/mic"}
_CONTROL_WAKE_POSTS = {
    path: path for path in _POST_ROUTES if path.startswith("/aec/")
}


@pytest.mark.parametrize(("profile", "reads", "posts"), [
    ("full", _CONTROL_READS | _CONTROL_WAKE_READS, _CONTROL_POSTS | _CONTROL_WAKE_POSTS),
    ("streambox", _CONTROL_READS, _CONTROL_POSTS),
])
def test_what_an_open_page_calls_goes_straight_to_jasper_control(
    profile, reads, posts,
) -> None:
    assert set(reads.values()) <= set(_GET_ROUTES)
    for path, route in (reads | posts).items():
        assert nginx_site.upstream(profile, path) == f"127.0.0.1:8780{route}"


def test_nginx_waits_for_the_usb_latency_verdict() -> None:
    [(_, locations)] = nginx_site.servers(nginx_site.conf_text("full"))
    wait = re.search(
        r"proxy_read_timeout (\d+)s;", locations[("=", "/system/usb-latency")],
    )
    # jasper-control waits this long for the unit's start; the margin covers the
    # broker socket.
    assert wait and int(wait.group(1)) >= (
        unit_action_timeout_sec(USB_COUPLING_UNIT, "start") + 20
    )


@pytest.mark.parametrize(
    "conf_path", (_NGINX_PATH, _STREAMBOX_NGINX_PATH), ids=lambda p: p.stem,
)
def test_google_oauth_callback_path_is_pinned_outside_the_wizard_prefix(
    conf_path: Path,
) -> None:
    """`/google/callback` is an externally registered URL, not an in-repo one."""
    servers = _nginx_servers(_nginx_conf(conf_path))
    listeners = set()
    for ports, locations in servers:
        callback = locations.get(("=", "/google/callback"))
        if callback is None:
            continue
        assert "proxy_pass http://127.0.0.1:8768/callback;" in callback
        listeners |= set(ports)

    assert listeners == {80}


def test_both_nginx_profiles_allow_bounded_wifi_connect_rollback() -> None:
    for path in (_NGINX_PATH, _STREAMBOX_NGINX_PATH):
        nginx = _nginx_conf(path)
        wifi = _nginx_location_block(nginx, "location /wifi/")
        assert "proxy_pass http://127.0.0.1:8775/;" in wifi
        match = re.search(r"proxy_read_timeout (\d+)s;", wifi)
        assert match
        proxy_timeout = int(match.group(1))
        assert proxy_timeout >= CONNECT_NEW_TIMEOUT_CEILING + 20


@pytest.mark.parametrize("path", hub_paths())
def test_both_nginx_profiles_serve_the_hubs_from_disk(path: str) -> None:
    # A hub is a static page rendered at install time, so its exact-match
    # block reads from disk like `location = /` — and only the exact match,
    # or the `/sound/` prefix proxy would stop serving the pages under it.
    for conf in (_NGINX_PATH, _STREAMBOX_NGINX_PATH):
        nginx = _nginx_conf(conf)
        hub = _nginx_location_block(nginx, f"location = {path}")
        bare = _nginx_location_block(nginx, f"location = {path.rstrip('/')}")

        assert "root /usr/share/jasper-web;" in hub
        assert f"try_files {path}index.html =404;" in hub
        assert 'add_header Cache-Control "no-store";' in hub
        assert "proxy_pass" not in hub
        assert f"return 302 {path};" in bare


def test_nginx_serves_static_management_assets() -> None:
    nginx = _nginx_conf(_NGINX_PATH)

    assert "location /assets/" in nginx
    assert "root /usr/share/jasper-web;" in nginx
    assert "try_files $uri =404;" in nginx
    assert 'Cache-Control "public, max-age=31536000, immutable"' in nginx


@pytest.mark.parametrize(
    "conf_path", (_NGINX_PATH, _STREAMBOX_NGINX_PATH), ids=lambda p: p.stem,
)
def test_the_split_sound_pages_keep_their_trailing_slash(conf_path: Path) -> None:
    """`/sound/speaker/` and `/sound/output/` are prefix blocks with the slash,
    plus a `location =` 308 for the bare path (ADR-0253 §3).
    """
    for _ports, locations in _nginx_servers(_nginx_conf(conf_path)):
        assert locations[("=", "/sound/speaker/crossover")].strip() == (
            "return 308 /sound/speaker/crossover/;"
        )
        if ("", "/sound/") not in locations:
            continue
        for page in ("/sound/speaker/", "/sound/output/"):
            bare = page.rstrip("/")
            assert ("", page) in locations
            assert ("", bare) not in locations
            assert locations[("=", bare)].strip() == f"return 308 {page};"


@pytest.mark.parametrize(
    "conf_path", (_NGINX_PATH, _STREAMBOX_NGINX_PATH), ids=lambda p: p.stem,
)
def test_no_conf_still_mounts_the_old_sync_path(conf_path: Path) -> None:
    """The move is a move: no redirect and no compat block left behind."""
    stale = [
        (mod, path)
        for _ports, locations in _nginx_servers(_nginx_conf(conf_path))
        for mod, path in locations
        if path == "/sync" or path.startswith("/sync/")
    ]

    assert stale == []


def test_landing_page_stereo_pair_banner_wiring() -> None:
    """The pair banner: hidden by default, fed by GET /grouping (proxied by
    nginx to jasper-control), DOM-written via textContent only (untrusted
    leader_addr/channel never reach innerHTML), and the leader link is
    gated on a hostname-shaped value."""
    html = _index_html()
    js = _landing_js()
    assert '<section class="control-section pair-banner" id="pair-banner" hidden>' in html
    assert 'id="source-section"' in html
    assert 'id="volume-eyebrow"' in html
    assert '<a id="pair-manage-link" href="/sound/pair/">Manage pair</a>' in html
    assert "fetch('/grouping')" in js
    assert "'Pair volume'" in js
    assert 'from "/assets/shared/js/local-web-host.js"' in js
    assert "leaderLink.href = 'http://' + leaderHost + '/';" in js
    assert "leaderLink.href = 'http://' + g.leader_addr" not in js
    # The banner script writes text, never markup.
    pair_js = js.split("Stereo-pair banner", 1)[1].split("Source selector", 1)[0]
    assert "HOST_RE" not in pair_js
    assert "IPV4_RE" not in pair_js
    assert "function localWebHost" not in pair_js
    assert "innerHTML" not in pair_js
    # nginx exposes GET /grouping on the landing origin.
    nginx = _nginx_conf(_NGINX_PATH)
    assert "location = /grouping" in nginx


@pytest.mark.parametrize("profile", tuple(nginx_site.PROFILE_CONFS))
def test_nginx_serves_landing_no_store(profile: str) -> None:
    """The install-rendered landing page must never be cached past a re-install."""
    m = re.search(r"location\s*=\s*/\s*\{(.*?)\}", nginx_site.conf_text(profile), flags=re.S)
    assert m, f"{profile} conf missing the `location = /` landing block"
    assert "no-store" in m.group(1)
