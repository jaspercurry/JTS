# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

from jasper.control import audio_signal_path
from jasper.control.audio_health_sampler import AudioHealthSampler
from jasper.control.transport_eligibility import SAVED_DAC_NOT_ATTACHED_REMEDY
from jasper.output.classify import OutputHardwareState
from jasper.platform.status_socket import OUTPUTD_STALE_MS
from jasper.output.classify import write_state as write_output_hardware_state

from tests.audio_health_fixtures import (
    compose_audio_health,
    _CAMILLA_CLEAN_STOP,
    _ROUTE_DISCONNECTED,
    _FakeAirPlay,
    _airplay,
    _compose,
    _compose_camilla,
    _declared_topology,
    _live_parks,
    _mux,
    _output_hardware,
    _outputd,
    _route,
)


# The mute case: CamillaDSP plays into an snd-aloop lane that nothing drains, and
# outputd reads the other lane. The speaker is silent while every daemon is healthy.
def test_transport_coherence_error_is_not_disguised_as_audio_is_ready() -> None:
    health = _compose(transport={
        "coherence_errors": [_ROUTE_DISCONNECTED],
        "capability_gap": None,
    })

    assert health["signal_path"]["status"] == "issue"
    assert health["signal_path"]["code"] == "transport_parked"
    assert health["overall"]["status"] == "issue"
    assert health["overall"]["headline"] == health["signal_path"]["headline"]
    # The contradiction is for the operator, so it stays off the card (#2472).
    assert _ROUTE_DISCONNECTED not in health["signal_path"]["detail"]


def _sample_coherence_park(
    monkeypatch,
    *,
    outputd: dict | None = None,
    transport_park_state: dict | None = None,
) -> dict:
    from jasper.control import transport_eligibility

    monkeypatch.setattr(
        transport_eligibility,
        "snapshot",
        lambda: transport_park_state or {"status": "clear", "parks": []},
    )
    sampler = AudioHealthSampler(
        airplay_sampler=_FakeAirPlay([_airplay()]),
        outputd_probe=lambda: outputd if outputd is not None else _outputd(),
        mux_probe=lambda: {"sources": {}},
        route_probe=lambda: _route(transport={
            "coherence_errors": [_ROUTE_DISCONNECTED],
            "capability_gap": None,
        }),
        time_fn=lambda: 1000.0,
    )

    sampler._tick()
    return sampler.snapshot()


def test_transport_coherence_error_is_a_current_incident(monkeypatch) -> None:
    health = _sample_coherence_park(monkeypatch)

    assert health["current_incident"]["key"] == "path.transport_parked"
    assert health["current_incident"]["title"] == health["signal_path"]["headline"]
    assert health["current_incident"]["likely_area"] == "Shared processing path"


@pytest.mark.parametrize(
    ("outputd", "park_state", "current_key", "generic_present"),
    [
        (
            _outputd(progress_age_ms=30_000),
            None,
            "path.outputd_watchdog_stale",
            True,
        ),
        (
            None,
            {
                "status": "parked",
                "parks": [{"park_class": "mono_full_range"}],
            },
            "path.transport_park.mono_full_range",
            False,
        ),
        (
            _outputd(progress_age_ms=30_000),
            {
                "status": "parked",
                "parks": [{"park_class": "mono_full_range"}],
            },
            "path.outputd_watchdog_stale",
            False,
        ),
    ],
)
def test_specific_incident_outranks_or_replaces_the_coherence_park(
    monkeypatch,
    outputd,
    park_state,
    current_key,
    generic_present,
) -> None:
    health = _sample_coherence_park(
        monkeypatch,
        outputd=outputd,
        transport_park_state=park_state,
    )

    assert health["current_incident"]["key"] == current_key
    keys = {issue["key"] for issue in health["issues"]}
    assert ("path.transport_parked" in keys) is generic_present


def test_parked_status_is_the_value_the_dashboard_alerts_on() -> None:
    from pathlib import Path

    health = _compose(transport={
        "coherence_errors": [_ROUTE_DISCONNECTED],
        "capability_gap": None,
    })
    assert health["overall"]["status"] == "issue"

    module = (
        Path(__file__).resolve().parents[2]
        / "deploy" / "assets" / "system-status" / "js" / "audio-sections.js"
    ).read_text()
    assert 'const OUTPUT_ALERT_STATUS = "issue";' in module, (
        "the dashboard's audio alert no longer keys off the status "
        "compose_audio_health emits for a parked speaker"
    )


@pytest.mark.parametrize(
    "device_label", ["InnoMaker HiFi AMP Pro", "Some Other Active DAC"],
)
def test_parked_detail_names_the_dac_that_cannot_drive_an_active_layout(
    device_label: str,
) -> None:
    health = _compose(transport={
        "coherence_errors": [_ROUTE_DISCONNECTED],
        "capability_gap": {
            "device_id": "some_device",
            "device_label": device_label,
        },
    })

    assert health["signal_path"]["code"] == "transport_parked"
    assert device_label in health["signal_path"]["detail"]
    assert "/sound/speaker/" in health["signal_path"]["detail"]


def test_live_output_failure_keeps_priority_over_the_parked_reason() -> None:
    health = _compose(
        outputd=_outputd(progress_age_ms=30_000),
        transport={
            "coherence_errors": [_ROUTE_DISCONNECTED],
            "capability_gap": None,
        },
    )

    assert health["signal_path"]["code"] == "output_stalled"


@pytest.mark.parametrize(
    "outputd",
    [None, _outputd(backend="fake")],
    ids=["outputd_absent", "non_alsa_backend"],
)
def test_setup_hint_fires_for_absent_or_non_alsa_output(outputd: dict | None) -> None:
    """A parked outputd keeps its socket open on the ``fake`` backend."""
    health = compose_audio_health(
        airplay=_airplay(),
        outputd=outputd,
        route=_route(),
        issues=[],
        sampled_at=1000.0,
        mux_status=_mux(),
        output_hardware=_output_hardware(),
        output_topology_snapshot=_declared_topology(),
    )

    assert (
        health["overall"]["headline"]
        == audio_signal_path.SIGNAL_PATH_CODES["undeclared_hardware"].headline
    )
    detail = health["overall"]["detail"]
    assert "HiFiBerry DAC8x" in detail
    assert SAVED_DAC_NOT_ATTACHED_REMEDY in detail


def test_setup_hint_fires_when_no_topology_was_ever_saved(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(
        "JASPER_OUTPUT_TOPOLOGY_PATH", str(tmp_path / "never-saved.json")
    )
    monkeypatch.setenv(
        "JASPER_OUTPUT_HARDWARE_STATE_PATH", str(tmp_path / "output_hardware.json")
    )
    write_output_hardware_state(
        OutputHardwareState(
            profile_id="hifiberry_dac8x",
            profile_label="HiFiBerry DAC8x",
            status="ready",
            physical_output_count=8,
            apple_dac_count=0,
        ),
        path=tmp_path / "output_hardware.json",
    )
    sampler = AudioHealthSampler(
        airplay_sampler=_FakeAirPlay([_airplay()]),
        outputd_probe=lambda: None,
        mux_probe=lambda: {"sources": {}},
        route_probe=_route,
        # output_hardware_probe and output_topology_probe stay real.
        time_fn=lambda: 1000.0,
    )

    sampler._tick()
    health = sampler.snapshot()

    assert health is not None
    assert (
        health["overall"]["headline"]
        == audio_signal_path.SIGNAL_PATH_CODES["undeclared_hardware"].headline
    )
    assert "HiFiBerry DAC8x" in health["overall"]["detail"]
    assert SAVED_DAC_NOT_ATTACHED_REMEDY not in health["overall"]["detail"]


@pytest.mark.parametrize(
    ("output_hardware", "output_topology_snapshot"),
    [
        # The attached hardware is already declared.
        (
            OutputHardwareState(
                profile_id="apple_usb_c_dongle",
                profile_label="Apple USB-C audio adapter",
                status="ready",
                physical_output_count=2,
                apple_dac_count=1,
            ),
            _declared_topology(
                device_id="apple_usb_c_dongle",
                device_label="Apple USB-C audio adapter",
                physical_output_count=2,
            ),
        ),
        # No record: the reconciler never ran, or the file cannot be read.
        (None, _declared_topology()),
        # Before the sampler's first slow tick.
        (_output_hardware(), None),
        # Detected, but not allowed to be adopted.
        (
            _output_hardware(
                status="partial",
                issues=(
                    {
                        "severity": "blocker",
                        "code": "multiple_registered_output_dacs",
                        "message": "two registered output DACs are attached",
                    },
                ),
            ),
            _declared_topology(),
        ),
    ],
)
def test_setup_hint_does_not_fire_without_a_genuine_undeclared_match(
    output_hardware, output_topology_snapshot,
) -> None:
    health = compose_audio_health(
        airplay=_airplay(),
        outputd=None,
        route=_route(),
        issues=[],
        sampled_at=1000.0,
        mux_status=_mux(),
        output_hardware=output_hardware,
        output_topology_snapshot=output_topology_snapshot,
    )

    assert health["signal_path"]["code"] == "output_absent"
    assert (
        health["overall"]["headline"]
        != audio_signal_path.SIGNAL_PATH_CODES["undeclared_hardware"].headline
    )


@pytest.mark.parametrize(
    ("outputd", "expected_code"),
    [
        (_outputd(), "clean"),
        # A concrete failure keeps its own words.
        (_outputd(progress_age_ms=30_000), "output_stalled"),
    ],
)
def test_setup_hint_yields_to_signal_paths_own_verdict(outputd, expected_code) -> None:
    health = compose_audio_health(
        airplay=_airplay(),
        outputd=outputd,
        route=_route(),
        issues=[],
        sampled_at=1000.0,
        mux_status=_mux(),
        output_hardware=_output_hardware(),
        output_topology_snapshot=_declared_topology(),
    )

    assert health["signal_path"]["code"] == expected_code
    assert (
        health["overall"]["headline"]
        != audio_signal_path.SIGNAL_PATH_CODES["undeclared_hardware"].headline
    )


@pytest.mark.parametrize(
    ("camilla_state", "warmup", "expected_code", "expected_status"),
    [
        (_CAMILLA_CLEAN_STOP, False, "camilla_stopped", "issue"),
        (
            {"load_state": "not-found", "active_state": "inactive", "sub_state": "dead"},
            False, "camilla_not_installed", "issue",
        ),
        (
            {
                "load_state": "loaded", "active_state": "active",
                "sub_state": "running", "result": "success",
            },
            False, "clean", "ok",
        ),
        (None, False, "clean", "ok"),  # no systemctl
        ({}, False, "clean", "ok"),  # before the first probe
        # During a boot or a deploy the bounce must not show on the card.
        (_CAMILLA_CLEAN_STOP, True, "clean", "ok"),
    ],
)
def test_camilla_state_shapes_the_signal_path(
    camilla_state: dict | None,
    warmup: bool,
    expected_code: str,
    expected_status: str,
) -> None:
    """Neither fan-in nor outputd notices when CamillaDSP leaves (#2163)."""
    health = _compose_camilla(camilla_state, warmup=warmup)

    assert health["signal_path"]["code"] == expected_code
    assert health["signal_path"]["status"] == expected_status
    if expected_status == "issue":
        assert health["overall"]["status"] == "issue"
        assert health["overall"]["headline"] == health["signal_path"]["headline"]
    else:
        # No source is selected here, so a clean path reads as idle.
        assert health["overall"]["status"] == "idle"

    # A restart cannot help a unit that is not installed, so the advice must differ.
    if expected_code == "camilla_not_installed":
        stopped = _compose_camilla(_CAMILLA_CLEAN_STOP)["signal_path"]
        assert health["signal_path"]["detail"] != stopped["detail"]


def test_stopped_camilla_outranks_the_deafness_it_causes() -> None:
    """CamillaDSP writes the ring, so `output_deaf` is only the symptom."""
    health = _compose_camilla(
        _CAMILLA_CLEAN_STOP, outputd=_outputd(content_deaf=True)
    )

    assert health["signal_path"]["code"] == "camilla_stopped"


def test_a_park_outranks_the_deafness_it_causes() -> None:
    """A parked lane has no producer, so it always reads as deaf."""
    for park in _live_parks():
        health = compose_audio_health(
            airplay=_airplay(),
            outputd=_outputd(content_deaf=True),
            route=_route(),
            issues=[],
            sampled_at=1000.0,
            mux_status=_mux(),
            transport_park=park,
        )
        assert health["signal_path"]["code"] == "transport_unservable"

    coherence = compose_audio_health(
        airplay=_airplay(),
        outputd=_outputd(content_deaf=True),
        route=_route(
            transport={"coherence_errors": [_ROUTE_DISCONNECTED], "capability_gap": None}
        ),
        issues=[],
        sampled_at=1000.0,
        mux_status=_mux(),
    )
    assert coherence["signal_path"]["code"] == "transport_parked"


def test_stopped_camilla_outranks_a_source_that_looks_like_it_is_playing() -> None:
    health = _compose_camilla(_CAMILLA_CLEAN_STOP, selected="airplay")

    assert health["overall"]["status"] == "issue"
    assert health["signal_path"]["code"] == "camilla_stopped"
    airplay_card = next(c for c in health["sources"] if c["id"] == "airplay")
    assert airplay_card["status"] == "issue"
    assert airplay_card["headline"] == health["signal_path"]["headline"]


def test_a_live_path_failure_still_outranks_a_stopped_camilla() -> None:
    health = _compose_camilla(
        _CAMILLA_CLEAN_STOP,
        outputd=_outputd(progress_age_ms=OUTPUTD_STALE_MS + 1),
    )

    assert health["signal_path"]["status"] == "issue"
    assert health["signal_path"]["code"] == "output_stalled"
