# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pure-function tests for jasper.control.state_aggregate."""
from __future__ import annotations

import pytest

from jasper.control import state_aggregate
from jasper.control.state_aggregate import active_speaker_output_safety_snapshot


def test_active_speaker_output_safety_snapshot_uses_setup_status(
    monkeypatch,
) -> None:
    import jasper.control.state_aggregate as state_agg_mod

    def fake_setup(*, active_config_path=None, **_kwargs):
        assert active_config_path.endswith("active_speaker_staged_startup.yml")
        assert _kwargs == {"include_diagnostics": False}
        return {
            "active": True,
            "configured": False,
            "volume_allowed": False,
            "grouping_allowed": False,
            "reason": "active_speaker_commissioning_config_loaded",
            "active_config_path": active_config_path,
            "issues": [],
        }

    monkeypatch.setattr(
        state_agg_mod, "read_active_speaker_setup_status", fake_setup,
    )

    payload = active_speaker_output_safety_snapshot({
        "current": {
            "camilla": {
                "config_path": (
                    "/var/lib/camilladsp/configs/"
                    "active_speaker_staged_startup.yml"
                ),
            },
        },
    })

    assert payload["safety_muted"] is True
    assert payload["reason"] == "active_speaker_commissioning_config_loaded"
    assert payload["active_config_path"].endswith(
        "active_speaker_staged_startup.yml"
    )


def test_active_speaker_output_safety_snapshot_allows_setup_ready(
    monkeypatch,
) -> None:
    import jasper.control.state_aggregate as state_agg_mod

    def fake_setup(*, active_config_path=None, **_kwargs):
        return {
            "active": True,
            "configured": True,
            "volume_allowed": True,
            "grouping_allowed": True,
            "reason": None,
            "active_config_path": active_config_path,
            "issues": [],
        }

    monkeypatch.setattr(
        state_agg_mod, "read_active_speaker_setup_status", fake_setup,
    )

    payload = active_speaker_output_safety_snapshot({
        "current": {
            "camilla": {
                "config_path": (
                    "/var/lib/camilladsp/configs/"
                    "active_speaker_baseline.yml"
                ),
            },
        },
    })

    assert payload["safety_muted"] is False
    assert payload["reason"] is None


async def test_state_publishes_wake_storage_and_turn_identity(monkeypatch, tmp_path):
    from jasper.control import state_aggregate as sa
    from tests._wake_loop import wake_loop_for_tests
    from jasper.service_state.wake_events import WakeEventStore

    store = WakeEventStore(tmp_path / "wake-events")
    store.open()
    wl = wake_loop_for_tests(wake_event_store=store)
    wl._turn_timeline.anchor_at()
    status = wl.session_status()
    async def no_status(*_args, **_kwargs):
        return None
    async def voice_status(*_args, **_kwargs):
        return status
    async def camilla_status(**_kwargs):
        return {key: None for key in (
            "main_volume_db", "playback_rms_dbfs", "playback_peak_dbfs",
            "clipped_samples", "active_config_path",
        )}
    monkeypatch.setattr(sa, "_camilla_status", camilla_status)
    monkeypatch.setenv("JASPER_VOLUME_STATE_PATH", str(tmp_path / "vol.json"))
    monkeypatch.setenv("JASPER_LIBRESPOT_STATE", str(tmp_path / "spot.env"))
    try:
        state = await sa.get_state(
            camilla_host="127.0.0.1", camilla_port=1234, voice_socket_path="/unused",
            voice_socket_command=voice_status, mux_socket_command=no_status,
            local_status_json=no_status,
            airplay_playing_snapshot=lambda: None,
        )
        assert state["voice"]["wake_event_store"] == status["wake_event_store"]
        assert state["voice"]["turn_event_id"] == status["turn_event_id"]
    finally:
        await store.aclose()


async def test_state_discloses_speaker_audition(monkeypatch, tmp_path):
    from jasper.control import state_aggregate
    from tests.test_wire_contracts import _state_payload

    state = {"layer": "rear_compare", "state": "off", "expires_in_s": 42}
    monkeypatch.setattr(state_aggregate, "audition_summary", lambda: state)
    payload = await _state_payload(monkeypatch, tmp_path)
    assert payload["audio"]["speaker_audition"] == state


def _fanin(**usb):
    return {
        "inputs": [
            {"label": "spotify", "source": "lane", "rms_dbfs": -5.0},
            {"label": "usbsink", "source": "direct", **usb},
        ]
    }


@pytest.mark.parametrize(
    ("fanin_status", "expected"),
    [
        (_fanin(rms_dbfs=-8.5), True),
        (_fanin(rms_dbfs=-65.0), False),
        (_fanin(), False),
        (None, False),
        ({"inputs": [{"label": "usbsink", "source": "lane"}]}, False),
        ({"inputs": [{"label": "other", "source": "direct"}]}, False),
    ],
)
def test_usbsink_renderer_playing(fanin_status, expected):
    assert state_aggregate._usbsink_renderer_playing(fanin_status) is expected
