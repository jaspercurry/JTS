# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""AirPlay's inbound volume hook. See ADR-0206."""
from __future__ import annotations

import fcntl
import json
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tests.shairport_template_helpers import (
    SHAIRPORT_TEMPLATE,
    template_string_value,
)
from tests.install.test_install_core_audio_graph_loop import staged_file_copies

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "deploy" / "bin" / "jasper-airplay-volume"
INSTALLED_HOOK_PATH = "/usr/local/sbin/jasper-airplay-volume"
STATE_NAME = "airplay-volume.pct"
_AIRPLAY_DB_MIN = -30.0
_AIRPLAY_DB_MAX = 0.0

# The hook subprocess gets this narrow PATH, so the skip marker must use it too: the
# ambient PATH finds Homebrew's flock, and the gated tests then fail instead of skip.
_HOOK_PATH = "/usr/bin:/bin:/usr/local/bin"

_FLOCK = shutil.which("flock", path=_HOOK_PATH)
requires_flock = pytest.mark.skipif(
    _FLOCK is None,
    reason="the hook serialises with flock(1), not on its PATH here",
)


def test_flock_is_available_on_linux():
    """Without flock(1) the delivery tests below skip, and the run stays green."""
    if sys.platform.startswith("linux"):
        assert _FLOCK is not None


def _hook_env(runtime_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    return {"PATH": _HOOK_PATH, "RUNTIME_DIRECTORY": str(runtime_dir), **(extra or {})}


def _hook_argv(*args: str, port: int | None = None) -> list[str]:
    """The control-base argument is a test seam: shairport never passes it."""
    argv = ["sh", str(HOOK), *args]
    if port is not None:
        argv.append(f"http://127.0.0.1:{port}")
    return argv


def _run_hook(
    *args: str,
    runtime_dir: Path,
    port: int | None = None,
    wait_for_delivery: bool = True,
    env: dict[str, str] | None = None,
) -> None:
    subprocess.run(
        _hook_argv(*args, port=port),
        env=_hook_env(runtime_dir, env),
        check=True,
        timeout=60,
    )
    if port is not None and wait_for_delivery:
        _wait_for_delivery(runtime_dir)


@pytest.fixture
def losing_invocation(tmp_path):
    """Hold the hook's lock, so the invocation under test is a burst loser."""
    handle = (tmp_path / "airplay-volume.lock").open("w")
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        yield tmp_path
    finally:
        handle.close()


@pytest.mark.parametrize(
    ("db", "expected_percent"),
    [
        (f"{_AIRPLAY_DB_MAX:.6f}", 100),
        (f"{_AIRPLAY_DB_MIN:.6f}", 0),
        # shairport formats the float, so real values arrive with decimals.
        ("-15.000000", 50),
        ("-7.500000", 75),
        # Exactly 50.5 %, rounded half up.
        ("-14.850000", 51),
        # AirPlay's mute sentinel clamps to 0 %, the level at which the coordinator
        # asserts Camilla main_mute, so a sender's mute button silences the speaker.
        ("-144.000000", 0),
        ("-144", 0),
        ("5", 100),
        ("-60.000000", 0),
    ],
)
def test_hook_maps_airplay_db_onto_the_canonical_percent_scale(
    db, expected_percent, losing_invocation,
):
    _run_hook(db, runtime_dir=losing_invocation)

    published = (losing_invocation / STATE_NAME).read_text(encoding="utf-8")
    assert published.strip() == str(expected_percent)


@pytest.mark.parametrize("argument", ["loud", "", "12x", "--", "nan"])
def test_hook_publishes_nothing_for_a_malformed_argument(
    argument, losing_invocation,
):
    """It must never read as 0 dB, which is full volume."""
    _run_hook(argument, runtime_dir=losing_invocation)

    assert not (losing_invocation / STATE_NAME).exists()


def test_hook_ignores_a_missing_runtime_directory(tmp_path):
    """The hook can run before shairport's RuntimeDirectory exists."""
    _run_hook("-10.000000", runtime_dir=tmp_path / "absent")


class _Recorder(BaseHTTPRequestHandler):
    posts: list[tuple[str, dict]] = []
    # One arrival time per post, same index.
    times: list[float] = []
    statuses: list[int] = []
    delivered: int | None = None
    changed = threading.Condition()

    def do_POST(self) -> None:  # noqa: N802 — BaseHTTPRequestHandler contract
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8")
        type(self).times.append(time.monotonic())
        type(self).posts.append((self.path, json.loads(body)))
        status = type(self).statuses.pop(0) if type(self).statuses else 200
        payload = b'{"percent": 0}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        with type(self).changed:
            if 200 <= status < 300:
                type(self).delivered = type(self).posts[-1][1]["percent"]
            type(self).changed.notify_all()

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def control_stub():
    _Recorder.posts = []
    _Recorder.times = []
    _Recorder.statuses = []
    _Recorder.delivered = None
    server = HTTPServer(("127.0.0.1", 0), _Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _wait_for_delivery(runtime_dir: Path) -> None:
    expected = int((runtime_dir / STATE_NAME).read_text(encoding="utf-8"))
    with _Recorder.changed:
        assert _Recorder.changed.wait_for(lambda: _Recorder.delivered == expected, timeout=10)
    assert _FLOCK is not None
    subprocess.run(
        [_FLOCK, "-w", "10", str(runtime_dir / "airplay-volume.lock"), "true"],
        check=True, timeout=15,
    )


@requires_flock
def test_hook_posts_a_source_attributed_observation(control_stub, tmp_path):
    """`source` routes the write through `observe_source_volume`."""
    _run_hook("-7.500000", runtime_dir=tmp_path, port=control_stub.server_port)

    assert _Recorder.posts == [
        ("/volume/set", {"percent": 75, "source": "airplay"}),
    ]


@requires_flock
def test_session_start_marks_only_the_first_observation_as_initial(
    control_stub, tmp_path,
):
    """shairport fires `run_this_before_play_begins` ahead of the connect-time
    volume push."""
    _run_hook("--session-start", runtime_dir=tmp_path)
    _run_hook("-30.000000", runtime_dir=tmp_path, port=control_stub.server_port)
    _run_hook("-15.000000", runtime_dir=tmp_path, port=control_stub.server_port)

    assert [body for _, body in _Recorder.posts] == [
        {"percent": 0, "source": "airplay", "observation_initial": True},
        {"percent": 50, "source": "airplay"},
    ]


@requires_flock
def test_a_rejected_write_is_retried_rather_than_recorded_as_delivered(
    control_stub, tmp_path,
):
    """jasper-control answers 409 while active-speaker output is not ready. Counted
    as delivered, it would strand the fader at the old level for the whole drag."""
    _Recorder.statuses = [409]

    _run_hook("-15.000000", runtime_dir=tmp_path, port=control_stub.server_port)

    percents = [body["percent"] for _, body in _Recorder.posts]
    assert percents[:2] == [50, 50]


@requires_flock
def test_hook_survives_an_unreachable_control_daemon(tmp_path):
    """Port 1 is privileged and unbound, so curl fails at once."""
    _run_hook("-10.000000", runtime_dir=tmp_path, port=1, wait_for_delivery=False)


@requires_flock
def test_hook_releases_its_lock_so_the_next_message_is_not_dropped(
    control_stub, tmp_path,
):
    """Else the first message after a drag would be the last one the speaker hears."""
    _run_hook("-30.000000", runtime_dir=tmp_path, port=control_stub.server_port)
    _run_hook(
        f"{_AIRPLAY_DB_MAX:.6f}",
        runtime_dir=tmp_path,
        port=control_stub.server_port,
    )

    assert [body["percent"] for _, body in _Recorder.posts] == [0, 100]


def _db_for(percent: float) -> str:
    db = _AIRPLAY_DB_MIN + (_AIRPLAY_DB_MAX - _AIRPLAY_DB_MIN) * percent / 100
    return f"{db:.6f}"


def _fire_burst(
    percents,
    *,
    runtime_dir: Path,
    port: int,
    spacing: float | list[float],
    env: dict[str, str] | None = None,
) -> None:
    """Model shairport's parent wait; only publication delays the next message."""
    gaps = [spacing] * len(percents) if isinstance(spacing, float) else spacing
    next_at = time.monotonic()
    for percent, gap in zip(percents, gaps):
        delay = next_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        _run_hook(
            _db_for(percent),
            runtime_dir=runtime_dir,
            port=port,
            wait_for_delivery=False,
            env=env,
        )
        next_at = time.monotonic() + gap
    _wait_for_delivery(runtime_dir)


@requires_flock
@pytest.mark.parametrize("delayed_percent", [None, 90])
def test_hook_coalesces_a_drag_burst_and_still_lands_the_final_value(
    control_stub, tmp_path, monkeypatch, delayed_percent,
):
    """A delayed child must not publish an older value after the sender's last."""
    original_argv = _hook_argv

    def argv(*args, **kwargs):
        command = original_argv(*args, **kwargs)
        if delayed_percent is not None and args[0] == _db_for(delayed_percent):
            return ["sh", "-c", 'sleep 0.35; exec "$@"', "delayed-hook", *command]
        return command

    monkeypatch.setattr(sys.modules[__name__], "_hook_argv", argv)
    messages = list(range(0, 101, 5))

    _fire_burst(
        messages,
        runtime_dir=tmp_path,
        port=control_stub.server_port,
        spacing=0.05,
    )

    percents = [body["percent"] for _, body in _Recorder.posts]
    assert percents, "the drag produced no volume write at all"
    assert len(percents) < len(messages)
    assert percents[-1] == 100
    assert percents == sorted(percents)


# macOS's connect animation, as measured on jts3: ten volume messages 200 ms apart, from
# the bottom of the sender's slider up to where the user left it (63 %).
CONNECT_FADE_UP = [6, 13, 19, 25, 31, 38, 44, 50, 57, 63]
FADE_SPACING_S = 0.2


@requires_flock
def test_a_session_start_fade_up_is_adopted_once_at_its_settled_level(
    control_stub, tmp_path,
):
    """Following the animation took the master down ~28 dB and swelled it back over
    two seconds, audible on every connect."""
    _run_hook("--session-start", runtime_dir=tmp_path)

    _fire_burst(
        CONNECT_FADE_UP,
        runtime_dir=tmp_path,
        port=control_stub.server_port,
        spacing=FADE_SPACING_S,
    )

    assert [body["percent"] for _, body in _Recorder.posts] == [
        CONNECT_FADE_UP[-1],
    ]
    assert _Recorder.posts[0][1].get("observation_initial") is True


@requires_flock
def test_a_reconnect_restores_the_remembered_level_before_the_animation(
    control_stub, tmp_path,
):
    level = CONNECT_FADE_UP[-1]
    port = control_stub.server_port
    _run_hook(_db_for(level), runtime_dir=tmp_path, port=port)
    _run_hook("-144.000000", runtime_dir=tmp_path, port=port)
    assert [body["percent"] for _, body in _Recorder.posts] == [level, 0]
    opened = len(_Recorder.posts)

    _run_hook("--session-start", runtime_dir=tmp_path)
    started = time.monotonic()
    _fire_burst(
        CONNECT_FADE_UP,
        runtime_dir=tmp_path,
        port=port,
        spacing=FADE_SPACING_S,
    )
    finished = time.monotonic()

    session = _Recorder.posts[opened:]
    # The settled level equals the restored one, so it is not posted again.
    assert [body["percent"] for _, body in session] == [level]
    # Marked as the opening write, so a mute latched at the speaker is left alone
    # (ADR-0206).
    assert session[0][1].get("observation_initial") is True
    # Inside the ~2 s animation, not after the 1 s settle. A fraction of the burst's own
    # wall time, because a slow runner stretches both.
    assert _Recorder.times[opened] - started < (finished - started) / 2


# The same animation with two stalls, which makes CI's jitter deterministic (#4334). One
# gap per message. The hook settles after 20 unchanged reads
# (deploy/bin/jasper-airplay-volume). AIRPLAY_VOLUME_SETTLE_POLL_S, unset in production,
# scales the poll to 200 ms so the widest stall keeps ~1 s of headroom against spawn
# jitter; the ratios (window = 5x spacing, stall = 3.75x spacing) are production's.
STALLED_SETTLE_POLL_S = 0.2
STALLED_SETTLE_ENV = {"AIRPLAY_VOLUME_SETTLE_POLL_S": str(STALLED_SETTLE_POLL_S)}
STALLED_SETTLE_WINDOW_S = 20 * STALLED_SETTLE_POLL_S
STALLED_FADE_SPACING_S = STALLED_SETTLE_WINDOW_S / 5
STALLED_FADE_UP = [6, 19, 31, 44, 57, 63]
STALLED_FADE_GAPS_S = [
    STALLED_FADE_SPACING_S * ratio for ratio in (1.25, 1.2, 3.75, 1.3, 3.75, 1.25)
]


@requires_flock
def test_a_reconnect_holds_the_animation_across_a_stalled_burst(
    control_stub, tmp_path,
):
    """The settle window must outlast the widest gap between the sender's messages,
    not just the nominal one."""
    level = CONNECT_FADE_UP[-1]
    port = control_stub.server_port
    _run_hook(_db_for(level), runtime_dir=tmp_path, port=port)
    _run_hook("-144.000000", runtime_dir=tmp_path, port=port)
    opened = len(_Recorder.posts)

    _run_hook("--session-start", runtime_dir=tmp_path)
    _fire_burst(
        STALLED_FADE_UP,
        runtime_dir=tmp_path,
        port=port,
        spacing=STALLED_FADE_GAPS_S,
        env=STALLED_SETTLE_ENV,
    )

    assert [body["percent"] for _, body in _Recorder.posts[opened:]] == [level]


@requires_flock
def test_the_same_ramp_without_a_session_start_still_tracks_the_slider(
    control_stub, tmp_path,
):
    """An unmute at the sender replays the same ramp with no marker in front: a live
    volume change, not a connect snapshot."""
    _fire_burst(
        CONNECT_FADE_UP,
        runtime_dir=tmp_path,
        port=control_stub.server_port,
        spacing=FADE_SPACING_S,
    )

    percents = [body["percent"] for _, body in _Recorder.posts]
    assert len(percents) > 1
    assert percents[0] < percents[-1]
    assert percents[-1] == CONNECT_FADE_UP[-1]
    assert percents == sorted(percents)


def test_template_points_shairport_at_the_installed_hook(tmp_path):
    """The renderer substitutes only placeholders, so these values ship as they are."""
    conf = SHAIRPORT_TEMPLATE.read_text(encoding="utf-8")

    assert (
        template_string_value(conf, "run_this_when_volume_is_set")
        == INSTALLED_HOOK_PATH
    )
    assert template_string_value(conf, "run_this_before_play_begins") == (
        f"{INSTALLED_HOOK_PATH} --session-start"
    )
    copies = dict(staged_file_copies(tmp_path, "_stage_unit_files streambox"))
    assert copies[str(HOOK)] == INSTALLED_HOOK_PATH
    assert template_string_value(conf, "wait_for_completion") == "yes"


def test_template_leaves_the_lane_at_unity_so_camilla_is_the_only_fader():
    """shairport's own softvol would compound with the master and quantize in the
    lane's 16 bits."""
    conf = SHAIRPORT_TEMPLATE.read_text(encoding="utf-8")

    assert template_string_value(conf, "ignore_volume_control") == "yes"
