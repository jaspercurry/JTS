# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pin the wide assistant wire's stale-peer failure and safe orderings.
"""

from __future__ import annotations

import re
import socket
import threading
from pathlib import Path

import pytest

from jasper.fanin.tts_client import TtsStream

REPO = Path(__file__).resolve().parents[1]

VOICE_UNIT = REPO / "deploy" / "systemd" / "jasper-voice.service"
INSTALL_SYSTEMD_UNITS = REPO / "deploy" / "lib" / "install" / "systemd-units.sh"

_PARK_CALL = "park_audio_clients_for_core_graph_restart"
_FANIN_RESTART = "systemctl restart jasper-fanin.service"


# ---------------------------------------------------------------------------
# 1. The failure mode itself, reproduced against a peer that rejects AUDIO32.
# ---------------------------------------------------------------------------


class _PreAudio32Peer:
    """A fan-in that speaks the pre-PR-2 protocol: ``AUDIO`` yes, ``AUDIO32`` no.
    """

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self.accepted_audio_bytes = 0
        self.rejected_line: bytes | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        stream = self._sock.makefile("rb")
        try:
            while True:
                line = stream.readline()
                if not line:
                    return
                if line.startswith(b"AUDIO32 "):
                    # The pre-PR-2 tree has no AUDIO32 arm: unknown command ->
                    # protocol_error -> return -> socket dropped.
                    self.rejected_line = line
                    return
                if line.startswith(b"AUDIO "):
                    stream.read(int(line.split()[1]))
                    self.accepted_audio_bytes += int(line.split()[1])
        finally:
            try:
                stream.close()
            finally:
                self._sock.close()

    def join(self) -> None:
        self._thread.join(timeout=5.0)
        assert not self._thread.is_alive(), "peer thread did not finish"


def _write_until_error(adapter, payload: bytes, *, attempts: int = 64):
    """Write until the socket reports the peer is gone, or run out of attempts.
    """
    for _ in range(attempts):
        try:
            adapter.write(payload)
        except OSError as e:
            return e
    return None


@pytest.fixture
def peer_pair():
    ours, theirs = socket.socketpair()
    peer = _PreAudio32Peer(theirs)
    try:
        yield ours, peer
    finally:
        try:
            ours.close()
        except OSError:
            pass


def test_a_pre_audio32_peer_hangs_up_on_the_wide_wire(peer_pair):
    """The banked exposure, in-tree: rejection is a dead socket, not a bad sample.
    """
    ours, peer = peer_pair
    adapter = TtsStream(ours)
    payload = b"\x01\x02\x03\x04" * 512
    error = _write_until_error(adapter, payload)
    assert isinstance(error, OSError), (
        "a peer that rejects AUDIO32 must surface as a socket error, never as "
        "a write that appears to succeed"
    )
    peer.join()
    assert peer.rejected_line is not None
    assert peer.rejected_line.startswith(b"AUDIO32 ")
    assert peer.accepted_audio_bytes == 0


def test_the_rejected_connection_cannot_carry_a_failure_cue_either(peer_pair):
    """WHY the ordering below is load-bearing and a retry would not be enough.
    """
    ours, peer = peer_pair
    adapter = TtsStream(ours)
    payload = b"\x01\x02\x03\x04" * 512
    assert isinstance(_write_until_error(adapter, payload), OSError)
    peer.join()
    # The cue would take this same adapter. It cannot get through.
    assert isinstance(_write_until_error(adapter, payload), OSError), (
        "the failure cue shares the connection the rejected payload killed"
    )


# ---------------------------------------------------------------------------
# 2. The orderings that make a stale peer unreachable. Asserted, not inherited.
# ---------------------------------------------------------------------------


def test_voice_is_ordered_after_fanin_at_boot():
    """`After=jasper-fanin.service` on the voice unit.
    """
    text = VOICE_UNIT.read_text()
    after = [ln for ln in text.splitlines() if ln.startswith("After=")]
    assert after, "jasper-voice.service must declare an After= ordering"
    assert any("jasper-fanin.service" in ln for ln in after), (
        "jasper-voice.service must be ordered After=jasper-fanin.service: a "
        "voice daemon that starts first can speak AUDIO32 at a fan-in the "
        "deploy has not replaced, which is a silent assistant including the cue"
    )


def test_voice_is_parked_before_the_installer_restarts_fanin():
    """The deploy-time half: voice is stopped before the new fan-in comes up.
    """
    text = INSTALL_SYSTEMD_UNITS.read_text()
    bodies = re.split(r"^(?=[a-z_][a-z0-9_]*\(\) \{$)", text, flags=re.MULTILINE)
    restarting = [b for b in bodies if _FANIN_RESTART in b]
    assert restarting, "expected an install path that restarts fan-in"
    for body in restarting:
        name = body.splitlines()[0]
        assert _PARK_CALL in body, (
            f"{name} restarts jasper-fanin without parking audio clients first"
        )
        assert body.index(_PARK_CALL) < body.index(_FANIN_RESTART), (
            f"{name} must call {_PARK_CALL} BEFORE restarting jasper-fanin, so "
            "jasper-voice is stopped while the new fan-in binary comes up"
        )
