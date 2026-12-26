# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Fixtures and payload builders shared by the audio-runtime test files."""

import json
from pathlib import Path

from jasper.cli.doctor import _evidence, audio_runtime_fanin
from jasper.cli.doctor._evidence import evidence

_OUTPUTD_SNAPSHOTS = Path(__file__).parent / "fixtures" / "outputd-snapshots.jsonl"

#: Every unit the audio-runtime checks ask about, so a seeded run never falls
#: through to a real ``systemctl show`` for one of them.
_AUDIO_UNITS = (
    "jasper-fanin.service",
    "jasper-camilla.service",
    "jasper-outputd.service",
)


def _seed_units(*, enabled="enabled", active="active"):
    """Seed the run's ONE ``systemctl show`` (ADR-0233 rule 4)."""
    evidence.seed(
        "units",
        {
            unit: (
                {
                    "unit": unit,
                    "load_state": "not-found",
                    "unit_file_state": None,
                    "active_state": "inactive",
                }
                if enabled == "not-found"
                else {
                    "unit": unit,
                    "load_state": "loaded",
                    "unit_file_state": enabled,
                    "active_state": active,
                }
            )
            for unit in _AUDIO_UNITS
        },
    )


_FANIN_RING_BLOCK = {
    "path": "/dev/shm/jts-ring/program.ring",
    "slots": 2,
    "channels": 2,
    "occupancy": 1,
    "published": 4242,
    "full_waits": 0,
    "stuck_reader_drops": 0,
    "drop_no_reader": 0,
    "stall_active": False,
    "last_stall_ms": 0,
}


def _fanin_status_payload(
    *,
    progress_age_ms: int = 2,
) -> bytes:
    """A fan-in STATUS payload of the shape a live daemon reports."""
    output = {
        "transport": "shm_ring",
        "frames_written": 1234,
        "ring": dict(_FANIN_RING_BLOCK),
    }
    return json.dumps(
        {
            "input_buffer_frames": 4096,
            "output": output,
            "inputs": [
                {"label": label, "pcm": pcm, "xrun_count": 0}
                for label, pcm in (
                    *(
                        (label, f"hw:Loopback,1,{pair}")
                        for label, _alias, pair in audio_runtime_fanin._ALOOP_LANES
                    ),
                    # The USB lane reads the gadget directly, or "" with direct off.
                    ("usbsink", ""),
                )
            ],
            "tts": {
                "enabled": True,
                "pending_frames": 0,
                "max_pending_frames": 96000,
                "budget_frames": 96000,
                "dropped_commands": 0,
                "dropped_audio_frames": 0,
                "flush_requests": 0,
                "flushed_frames": 0,
                "assistant_loudness": {
                    "content_short_lufs": -31.2,
                    "content_anchor_lufs": -30.8,
                    "decision_seen": False,
                    "calibrated": False,
                    "profile_confidence": 0.0,
                    "baseline_lufs": None,
                    "target_lufs": None,
                    "source_lufs": None,
                    "source_peak_dbfs": None,
                    "requested_gain_db": None,
                    "peak_cap_gain_db": None,
                    "final_gain_db": None,
                },
            },
            "watchdog": {"last_progress_age_ms": progress_age_ms},
        }
    ).encode()


def _outputd_status_payload(
    *, backend: str = "alsa", content_source: str = "shm_ring"
) -> bytes:
    """The STATUS reply that outputd's own test captured at startup on
    ``content_source``, with the period loop running."""
    status = next(
        snapshot
        for snapshot in map(json.loads, _OUTPUTD_SNAPSHOTS.read_text().splitlines())
        if snapshot["content"]["source"] == content_source
        and snapshot["shm_ring"]["enabled"] is (content_source == "shm_ring")
    )
    status["backend"] = backend
    status["watchdog"]["last_progress_age_ms"] = 2
    return json.dumps(status).encode()


def _patch_status_reader(monkeypatch, payload: bytes):
    """Answer this run's ONE read of each daemon STATUS socket with ``payload``.
    See ADR-0233.
    """

    def fake_read(path, *, timeout):
        parsed = json.loads(payload.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("STATUS response root is not an object")
        return parsed

    monkeypatch.setattr(_evidence, "read_status_socket", fake_read)
