# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Regression tests for the 'lost edit' bug class: a setup module never made
it into the import wiring, or a port local was referenced without ever being
defined. Python only resolves such names at call time, so the bug only
surfaces when systemd starts the daemon — at which point all wizards go
down.

ruff F821 (Layer 2, undefined-name detection: match/case, comprehensions,
walrus, nested scopes, etc.) across peering-touched code, including
`__main__.py` itself, catches this.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from . import nginx_site

_REPO = Path(__file__).resolve().parent.parent


# ----------------------------------------------------------------------
# Layer 1 — pattern checks on __main__.py
# ----------------------------------------------------------------------


def test_wizard_registry_has_unique_routes_and_ports():
    """The combined settings host should be driven by WIZARD_SPECS.

    This replaces the old hand-maintained `<name>_port` locals: adding
    a wizard should add one spec row, not several loose tuples that can
    drift during merge-heavy work.
    """
    from jasper.web import __main__ as web_main

    specs = web_main.WIZARD_SPECS
    labels = [spec.label for spec in specs]
    ports = [spec.port for spec in specs]

    assert len(labels) == len(set(labels))
    assert len(ports) == len(set(ports))


def test_registered_wizard_ports_are_socket_backed():
    """Every port in WIZARD_SPECS must have a ListenStream.

    jasper-web.socket is the socket-activation contract. If a new
    WizardSpec lands without a matching ListenStream, nginx will 502
    until the next manual unit-file fix.
    """
    from jasper.web import __main__ as web_main

    socket_text = (_REPO / "deploy" / "systemd" / "jasper-web.socket").read_text()
    for spec in web_main.WIZARD_SPECS:
        assert f"ListenStream=127.0.0.1:{spec.port}" in socket_text, (
            f"{spec.label} serves port {spec.port}, but "
            f"deploy/systemd/jasper-web.socket has no matching ListenStream."
        )


def test_every_registered_wizard_builds_its_server(monkeypatch):
    """A factory resolves its module attributes only when called, which on a
    speaker is when jasper-web starts the wizard: build every one."""
    from jasper.web import __main__ as web_main
    from jasper.web import bluetooth_setup

    # The real dispatcher opens a D-Bus loop thread.
    monkeypatch.setattr(bluetooth_setup, "DISPATCH", None)
    monkeypatch.setattr(bluetooth_setup, "_AsyncDispatcher", _NoDispatcher)
    for spec in web_main.WIZARD_SPECS:
        spec.make_server(("127.0.0.1", 0)).server_close()


class _NoDispatcher:
    def start(self) -> None:
        pass


def test_folded_pages_keep_their_ports_and_bluetooth_holds_the_idle_exit(
    monkeypatch,
):
    from types import SimpleNamespace

    from jasper.audio_control import volume_process
    from jasper.web import __main__ as web_main

    specs = {spec.label: spec for spec in web_main._specs_for_role("full")}
    assert {
        label: specs[label].port for label in ("/system", "/chat", "/bluetooth")
    } == {"/system": 8772, "/chat": 8787, "/bluetooth": 8769}

    built: dict[str, object] = {}
    tracker = SimpleNamespace(hold=object(), start=lambda: None)

    def make_server(target, **kwargs):
        built.update(kwargs)
        return SimpleNamespace(
            RequestHandlerClass=object, serve_forever=lambda: None,
        )

    def make_tracker(**kwargs):
        built["idle_threshold_sec"] = kwargs["idle_threshold_sec"]
        return tracker

    bluetooth = replace(specs["/bluetooth"], make_server=make_server)
    monkeypatch.setattr(web_main, "_specs_for_role", lambda role: (bluetooth,))
    monkeypatch.setattr(web_main, "_active_install_role", lambda: "full")
    monkeypatch.setattr(
        volume_process, "install_env_canonical_target_provider", lambda: None,
    )
    monkeypatch.setattr(web_main._systemd, "IdleShutdownTracker", make_tracker)
    monkeypatch.setattr(web_main._systemd, "adopt_systemd_sockets", lambda: [])
    monkeypatch.setattr(
        web_main._systemd, "install_request_idle_bump", lambda *args: None,
    )
    monkeypatch.setattr(web_main._systemd, "notify_ready", lambda: None)
    monkeypatch.setattr(web_main._systemd, "notify_stopping", lambda: None)

    assert web_main.main() == 0
    assert built == {"idle_hold": tracker.hold, "idle_threshold_sec": 1800.0}


# Which capability each wizard's availability follows. Named as literals so
# moving a row between the groups — a product decision about what a tier
# grants — cannot pass as a refactor.
_WAKE_PATHS = frozenset({"/wake"})
_EVERY_TIER_PATHS = frozenset({
    "/spotify", "/sources", "/wifi", "/speaker", "/sound", "/rooms",
    "/voice", "/google", "/transit", "/ha", "/weather", "/tools",
    "/system", "/chat", "/bluetooth",
})


@pytest.mark.parametrize("profile", ["full", "streambox"])
@pytest.mark.parametrize(
    ("grants", "expected"),
    [
        (frozenset(), _EVERY_TIER_PATHS),
        (("WAKE_DETECTION",), _EVERY_TIER_PATHS | _WAKE_PATHS),
    ],
)
def test_wizard_availability_follows_the_capability_not_the_profile(
    monkeypatch, profile, grants, expected,
):
    """A tier hosts exactly the wizards its capabilities grant.

    The grant table is monkeypatched rather than read, so this pins the
    derivation and not today's rows: a tier without WAKE_DETECTION gets
    none of the wake wizards, whichever profile it is.
    """
    from jasper.playback_state import install_profile
    from jasper.web import __main__ as web_main

    granted = frozenset(getattr(install_profile.Capability, n) for n in grants)
    monkeypatch.setattr(
        install_profile,
        "PROFILE_CAPABILITIES",
        {p: granted for p in install_profile.VALID_INSTALL_PROFILES},
    )

    assert {
        spec.label for spec in web_main._specs_for_role(profile)
    } == expected


def test_streambox_nginx_routes_every_non_wake_wizard_port():
    from jasper.playback_state.install_profile import Capability
    from jasper.web import __main__ as web_main

    wake_ports = {
        spec.port
        for spec in web_main.WIZARD_SPECS
        if spec.requires is Capability.WAKE_DETECTION
    }
    wizard_ports = {spec.port for spec in web_main.WIZARD_SPECS}

    nginx_text = nginx_site.conf_text("streambox")
    nginx_ports = {
        int(m.group(1))
        for m in re.finditer(r"proxy_pass http://127\.0\.0\.1:(\d+)", nginx_text)
    }
    assert nginx_ports & wizard_ports == wizard_ports - wake_ports


def test_invalid_web_profile_fails_closed():
    from jasper.web import __main__ as web_main

    assert web_main._specs_for_role("invalid") == ()


# ----------------------------------------------------------------------
# Layer 2 — ruff F821 across the peering surface
# ----------------------------------------------------------------------


# Files where a lost edit during a peering refactor could re-introduce
# the bug class. Adding a new file? Add it here.
_PEERING_FILES = [
    "jasper/peering/",  # whole subtree
    "jasper/web/rooms_setup.py",
    "jasper/web/rooms_peers.py",
    "jasper/web/__main__.py",
    "jasper/voice_daemon.py",
    "jasper/control/server.py",
    "jasper/cli/doctor/",  # whole subtree — doctor is a package since the decomposition
]


def test_peering_surface_has_no_undefined_names():
    """Run ruff F821 (undefined-name) over every peering-touched file.

    The bug that motivated this would have shown up as a setup module
    reported as undefined in jasper/web/__main__.py.
    """
    ruff = shutil.which("ruff")
    if ruff is None:
        pytest.skip("ruff not installed; install via `pip install ruff`")
    paths = [str(_REPO / p) for p in _PEERING_FILES]
    result = subprocess.run(
        [ruff, "check", "--select=F821", "--no-cache", "--output-format=concise",
         *paths],
        capture_output=True, text=True, cwd=str(_REPO),
    )
    # Exit 0 = no findings, exit 1 = findings. Other codes = ruff error.
    if result.returncode == 0:
        return
    if result.returncode == 1:
        pytest.fail(
            "ruff F821 found undefined names in the peering surface:\n"
            + result.stdout,
        )
    pytest.skip(f"ruff failed to run (exit {result.returncode}): {result.stderr}")
