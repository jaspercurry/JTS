# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-web's one server: which page answers a request, and what start-up does."""
from __future__ import annotations

import inspect
import json
import shutil
import socket
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from jasper.identity import install_profile
from jasper.platform import systemd
from jasper.volume import volume_process
from jasper.web import __main__ as web_main
from jasper.web._common import WizardHandler

_REPO = Path(__file__).resolve().parent.parent


# ----------------------------------------------------------------------
# The page table
# ----------------------------------------------------------------------


def test_every_page_builds_its_handler_under_a_path_of_its_own():
    """A factory resolves its module attributes only when called, which on a
    speaker is when jasper-web starts: build every one."""
    paths = [path for page in web_main.PAGES for path in page.paths]

    assert len(paths) == len(set(paths))
    assert all(path.startswith("/") and path.endswith("/") for path in paths)
    built = web_main._handlers_for("full", systemd.IdleShutdownTracker())
    assert list(built) == paths


def test_a_page_with_background_work_gets_the_trackers_hold(monkeypatch):
    takes_hold = {
        page.paths for page in web_main.PAGES
        if "idle_hold" in inspect.signature(page.make_handler).parameters
    }
    given: dict[tuple[str, ...], dict] = {}

    def _record(page: web_main.Page) -> web_main.Page:
        return replace(
            page, make_handler=lambda **kw: given.update({page.paths: kw}) or WizardHandler,
        )

    monkeypatch.setattr(web_main, "PAGES", tuple(map(_record, web_main.PAGES)))
    tracker = systemd.IdleShutdownTracker()
    web_main._handlers_for("full", tracker)

    assert takes_hold
    assert {paths: kw for paths, kw in given.items() if kw} == dict.fromkeys(
        takes_hold, {"idle_hold": tracker.hold},
    )


# Which capability each page's availability follows. Named as literals so
# moving a row between the groups — a product decision about what a tier
# grants — cannot pass as a refactor.
_WAKE_PATHS = frozenset({"/assistant/wake/"})
_EVERY_TIER_PATHS = frozenset({
    "/spotify/", "/sources/", "/bluetooth/", "/wifi/", "/speaker/", "/system/",
    "/sound/", "/sound/eq/", "/sound/speaker/", "/sound/output/", "/sound/pair/",
    "/assistant/voice/", "/assistant/tools/", "/assistant/chat/",
    "/assistant/google/", "/assistant/ha/", "/assistant/transit/",
    "/assistant/weather/",
})


@pytest.mark.parametrize("profile", ["full", "streambox"])
@pytest.mark.parametrize(
    ("grants", "expected"),
    [
        (frozenset(), _EVERY_TIER_PATHS),
        (("WAKE_DETECTION",), _EVERY_TIER_PATHS | _WAKE_PATHS),
    ],
)
def test_page_availability_follows_the_capability_not_the_profile(
    monkeypatch, profile, grants, expected,
):
    """A tier hosts exactly the pages its capabilities grant.

    The grant table is monkeypatched rather than read, so this pins the
    derivation and not today's rows: a tier without WAKE_DETECTION gets
    no wake page, whichever profile it is.
    """
    granted = frozenset(getattr(install_profile.Capability, n) for n in grants)
    monkeypatch.setattr(
        install_profile,
        "PROFILE_CAPABILITIES",
        {p: granted for p in install_profile.VALID_INSTALL_PROFILES},
    )

    assert set(
        web_main._handlers_for(profile, systemd.IdleShutdownTracker()),
    ) == expected


# ----------------------------------------------------------------------
# The host
# ----------------------------------------------------------------------


def _page(name: str) -> type[WizardHandler]:
    def _where(handler: WizardHandler) -> dict[str, str]:
        return {"page": name, "mount": handler.mount, "path": handler.path}

    class _Handler(WizardHandler):
        get_resolve = staticmethod(lambda _path: _where)

    return _Handler


@pytest.fixture
def host():
    """The host in front of a hub page and a page below it; its port."""
    server = systemd.make_http_server(("127.0.0.1", 0), web_main._make_host({
        "/sound/": _page("hub"), "/sound/eq/": _page("eq"),
    }))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()


def _exchange(port: int, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(request)
        return b"".join(iter(lambda: client.recv(65536), b""))


def _request(path: str, method: str = "GET") -> bytes:
    return f"{method} {path} HTTP/1.1\r\nHost: jts.local\r\n\r\n".encode()


@pytest.mark.parametrize(
    ("path", "page", "mount", "rest"),
    [
        ("/sound/", "hub", "/sound/", "/"),
        ("/sound/state?a=1", "hub", "/sound/", "/state?a=1"),
        ("/sound/eq/", "eq", "/sound/eq/", "/"),
        ("/sound/eq/x/?b=/sound/", "eq", "/sound/eq/", "/x/?b=/sound/"),
        ("/sound/equal/", "hub", "/sound/", "/equal/"),
    ],
)
def test_the_longest_public_path_picks_the_page_and_comes_off(
    host, path, page, mount, rest,
):
    head, _, body = _exchange(host, _request(path)).partition(b"\r\n\r\n")
    assert head.split()[1] == b"200"
    assert json.loads(body) == {"page": page, "mount": mount, "path": rest}


def test_a_page_path_without_its_last_slash_moves_and_keeps_its_query(host):
    head = _exchange(host, _request("/sound/eq?a=1")).split(b"\r\n")
    assert head[0].split()[1] == b"301"
    assert b"Location: /sound/eq/?a=1" in head


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("path", ["/", "/assistant/wake/", "/soundx/", "sound/", "*"])
def test_a_path_no_page_owns_answers_404(host, path, method):
    assert _exchange(host, _request(path, method)).split()[1] == b"404"


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/assets/shared/a.js?v=1", b"200"),
        ("/assets/missing.js", b"404"),
        ("/assets/../install.sh", b"404"),
        ("/assets/%2e%2e/install.sh", b"404"),
        ("/assets//etc/hosts", b"404"),
    ],
)
def test_a_checkout_serves_its_assets_and_nothing_beside_them(
    host, monkeypatch, tmp_path, path, status,
):
    (tmp_path / "assets" / "shared").mkdir(parents=True)
    (tmp_path / "assets" / "shared" / "a.js").write_text("export {};")
    (tmp_path / "install.sh").write_text("")
    monkeypatch.setattr(web_main.CheckoutAssets, "directory", str(tmp_path / "assets"))

    assert _exchange(host, _request(path)).split()[1] == status
    monkeypatch.setattr(web_main.CheckoutAssets, "directory", str(tmp_path / "absent"))
    assert _exchange(host, _request(path)).split()[1] == b"404"


def test_a_connection_carries_one_request(host):
    """The host hands the connection to the page, so a second request on it
    would reach that page whatever its path says."""
    answer = _exchange(host, _request("/sound/eq/") + _request("/sound/"))
    assert answer.count(b"HTTP/1.") == 1


# ----------------------------------------------------------------------
# Start-up
# ----------------------------------------------------------------------


@pytest.fixture
def start_up(monkeypatch):
    """Run ``main()`` on a profile with fakes for systemd and the audio path; the
    events it makes, and the public paths its host serves."""
    events: list[str] = []
    served: list[set[str]] = []

    class _Tracker:
        @contextmanager
        def hold(self, _label=""):
            events.append("hold")
            try:
                yield
            finally:
                events.append("release")

        def start(self):
            events.append("tracker_start")

        def stop(self):
            pass

    async def _recover(_camilla):
        events.append("recover")

    def _make_server(_target, *, handler_cls):
        return SimpleNamespace(
            RequestHandlerClass=handler_cls, server_close=lambda: None,
            serve_forever=lambda: events.append("serve"),
        )

    make_host = web_main._make_host
    monkeypatch.setattr(
        web_main, "_make_host",
        lambda pages: served.append(set(pages)) or make_host(pages),
    )
    monkeypatch.setattr(web_main, "recover_web_audition", _recover)
    monkeypatch.setattr(web_main, "primary_controller", lambda: None)
    monkeypatch.setattr(
        volume_process, "install_env_canonical_target_provider", lambda: None,
    )
    for name, fake in {
        "IdleShutdownTracker": _Tracker, "adopt_systemd_sockets": list,
        "install_request_idle_bump": lambda *_: None, "make_http_server": _make_server,
        "notify_ready": lambda: None, "notify_stopping": lambda: None,
    }.items():
        monkeypatch.setattr(systemd, name, fake)

    def run(profile: str):
        monkeypatch.setenv("JASPER_INSTALL_PROFILE", profile)
        assert web_main.main([]) == 0
        return events, served

    run.events = events
    return run


def test_start_up_recovers_the_audition_under_a_hold_before_it_serves(start_up):
    events, served = start_up("streambox")
    assert events == ["hold", "recover", "release", "tracker_start", "serve"]
    assert served == [_EVERY_TIER_PATHS]


def test_an_unreadable_install_profile_serves_nothing(start_up):
    with pytest.raises(SystemExit) as exc:
        start_up("no-such-profile")
    assert exc.value.code == 1
    assert start_up.events == []


# ----------------------------------------------------------------------
# ruff F821 across the peering surface
# ----------------------------------------------------------------------


# Files where a lost edit during a peering refactor could re-introduce
# the bug class. Adding a new file? Add it here.
_PEERING_FILES = [
    "jasper/peering/",  # whole subtree
    "jasper/web/rooms_setup.py",
    "jasper/multiroom/peers.py",
    "jasper/web/__main__.py",
    "jasper/voice/wake_loop.py",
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
