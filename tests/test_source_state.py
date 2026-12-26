# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from jasper.local_sources import source_state

from tests._librespot_state import write_librespot_state


def _mock_subprocess(
    stdout: bytes = b"",
    returncode: int = 0,
    stderr: bytes = b"",
):
    """An asyncio.create_subprocess_exec replacement with pre-canned output."""
    proc = MagicMock()
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    proc.returncode = returncode

    async def fake(*args, **kwargs):
        return proc

    return fake


def _mock_busctl_router(responses: dict[bytes, tuple[bytes, int]]):
    """Like _mock_subprocess, but routes by the busctl property requested."""
    async def fake(*args, **kwargs):
        args_blob = b" ".join(
            a.encode() if isinstance(a, str) else a for a in args
        )
        for marker, (out, rc) in responses.items():
            if marker in args_blob:
                proc = MagicMock()
                proc.communicate = AsyncMock(return_value=(out, b""))
                proc.returncode = rc
                return proc
        proc = MagicMock()
        proc.communicate = AsyncMock(return_value=(b"", b""))
        proc.returncode = 0
        return proc

    return fake


async def test_spotify_playing_missing_state_file(tmp_path):
    """librespot writes the state file only after its first session."""
    path = tmp_path / "librespot.state.env"
    assert await source_state.spotify_playing(str(path)) is False


async def test_spotify_playing_state_file_says_playing(tmp_path):
    path = write_librespot_state(
        tmp_path / "librespot.state.env",
        playing=True, paused=False, stopped=False,
    )
    assert await source_state.spotify_playing(str(path)) is True


async def test_spotify_playing_state_file_says_paused(tmp_path):
    path = write_librespot_state(
        tmp_path / "librespot.state.env",
        playing=False, paused=True, stopped=False,
    )
    assert await source_state.spotify_playing(str(path)) is False


async def test_spotify_observation_distinguishes_bad_read_from_stopped(tmp_path):
    path = tmp_path / "librespot.state.env"
    path.write_text("{not-an-assignment")
    assert await source_state.spotify_playing_observed(str(path)) is None
    # The bool probe stays fail-soft.
    assert await source_state.spotify_playing(str(path)) is False


# AirPlay is active only with PlaybackStatus=="Playing" AND a non-empty xesam:title.
# A phantom SETUP from an idle Apple device reports Playing with empty Metadata.

# The real shape, captured from a populated session.
_METADATA_GENUINE = (
    b'v a{sv} 5 "mpris:trackid" o "/org/.../A" '
    b'"xesam:title" s "Some Track" '
    b'"xesam:album" s "Some Album" '
    b'"xesam:artist" as 1 "Some Artist" '
    b'"mpris:length" x 164610000\n'
)
_METADATA_PHANTOM = b"v a{sv} 0\n"


async def test_airplay_playing_genuine_session_passes_both_checks():
    with patch(
        "asyncio.create_subprocess_exec",
        new=_mock_busctl_router({
            b"PlaybackStatus": (b'v s "Playing"\n', 0),
            b"Metadata":       (_METADATA_GENUINE, 0),
        }),
    ):
        assert await source_state.airplay_playing() is True


async def test_airplay_playing_phantom_session_returns_false():
    """Without the metadata gate, a phantom SETUP from macOS made volume routing flap
    every ~30 s during Spotify Connect playback."""
    with patch(
        "asyncio.create_subprocess_exec",
        new=_mock_busctl_router({
            b"PlaybackStatus": (b'v s "Playing"\n', 0),
            b"Metadata":       (_METADATA_PHANTOM, 0),
        }),
    ):
        assert await source_state.airplay_playing() is False


async def test_airplay_playing_returns_false_when_paused():
    """PlaybackStatus alone disqualifies the session, so there is no second busctl call."""
    with patch(
        "asyncio.create_subprocess_exec",
        new=_mock_busctl_router({
            b"PlaybackStatus": (b'v s "Paused"\n', 0),
        }),
    ):
        assert await source_state.airplay_playing() is False


async def test_airplay_playing_handles_busctl_missing():
    with patch(
        "asyncio.create_subprocess_exec",
        side_effect=FileNotFoundError("busctl"),
    ):
        assert await source_state.airplay_playing() is False


async def test_airplay_observation_reports_transport_failure_as_unknown():
    with patch(
        "asyncio.create_subprocess_exec",
        side_effect=FileNotFoundError("busctl"),
    ):
        assert await source_state.airplay_playing_observed() is None


async def test_airplay_playing_handles_busctl_nonzero_returncode():
    """An unclassified nonzero exit is unknown to mux but fail-soft to callers."""
    with patch(
        "asyncio.create_subprocess_exec",
        new=_mock_subprocess(stdout=b"", returncode=1),
    ):
        assert await source_state.airplay_playing_observed() is None
        assert await source_state.airplay_playing() is False


async def test_airplay_observation_treats_missing_bus_name_as_inactive():
    with patch(
        "asyncio.create_subprocess_exec",
        new=_mock_subprocess(
            returncode=1,
            stderr=(
                b"Call failed: The name "
                b"org.mpris.MediaPlayer2.ShairportSync was not provided "
                b"by any .service files\n"
            ),
        ),
    ):
        assert await source_state.airplay_playing_observed() is False


async def test_airplay_metadata_transport_failure_is_unknown_to_mux():
    """A Metadata transport glitch must not synthesize an AirPlay stop."""
    async def router(*args, **kwargs):
        args_blob = b" ".join(
            a.encode() if isinstance(a, str) else a for a in args
        )
        if b"PlaybackStatus" in args_blob:
            proc = MagicMock()
            proc.communicate = AsyncMock(return_value=(b'v s "Playing"\n', b""))
            proc.returncode = 0
            return proc
        raise asyncio.TimeoutError()

    with patch("asyncio.create_subprocess_exec", side_effect=router):
        assert await source_state.airplay_playing_observed() is None
        assert await source_state.airplay_playing() is False


# Fan-in DIRECT is the sole live USB ingress owner.


@pytest.mark.parametrize("streaming", [True, False])
async def test_usbsink_streaming_ignores_the_audio_level(monkeypatch, streaming):
    """A quiet passage on a streaming host must not drop the source."""
    status = {"inputs": [{
        "label": "usbsink", "source": "direct", "rms_dbfs": -90.0,
        "direct": {"health": "capturing", "streaming": streaming},
    }]}
    monkeypatch.setattr(source_state, "read_fanin_status", lambda: status)

    assert await source_state.usbsink_streaming() is streaming


async def test_usbsink_streaming_fails_soft_when_fanin_is_unavailable(
    monkeypatch,
):
    monkeypatch.setattr(source_state, "read_fanin_status", lambda: None)

    assert await source_state.usbsink_streaming() is False


def test_usbsink_direct_streaming_reads_new_fanin_edge_state():
    status = {
        "inputs": [{
            "label": "usbsink",
            "source": "direct",
            "direct": {"streaming": True},
        }],
    }
    assert source_state.usbsink_direct_streaming(status) is True
    status["inputs"][0]["direct"]["streaming"] = False
    assert source_state.usbsink_direct_streaming(status) is False
    del status["inputs"][0]["direct"]["streaming"]
    assert source_state.usbsink_direct_streaming(status) is None


@pytest.mark.parametrize(
    ("observed", "expected"), [(True, True), (False, False), (None, False)],
)
async def test_bluetooth_playing_collapses_unknown_to_false(
    monkeypatch, observed, expected,
):
    async def fake_probe():
        return observed

    monkeypatch.setattr(source_state, "a2dp_sink_playing", fake_probe)
    assert await source_state.bluetooth_playing_observed() is observed
    assert await source_state.bluetooth_playing() is expected
