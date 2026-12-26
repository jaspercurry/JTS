# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.output import topology_store as output_topology_mod
from jasper.web import correction_crossover_v2_evidence as v2evidence
from jasper.web import correction_crossover_v2_state as v2state
from jasper.web import correction_crossover_v2_volume as v2volume

from dataclasses import replace
from types import SimpleNamespace

import logging
from typing import Any

import pytest

from jasper.active_speaker.declaration import (
    commission_preset, draft as declaration_draft,
)
from jasper.active_speaker.refusals import (
    REASON_MEASUREMENT_TARGETS_MISSING,
    REASON_SPEAKER_SHAPE_UNSUPPORTED,
    REASON_WALK_LAYOUT_UNSUPPORTED_FOR_PER_DRIVER_PROGRAMS,
    CrossoverV2Refused,
)
from jasper.active_speaker.declaration import excitation_limits as excitation_safety_plan_mod
from jasper.active_speaker.declaration.preset import ActiveSpeakerPreset, DRIVER_ROLES_BY_WAY
from jasper.output.dac import HIFIBERRY_DAC8X
from jasper.audio_measurement.stimulus.frequency_band import FrequencyBand
from jasper.active_speaker.graph.output_route import ACTIVE_PLAYBACK_DEVICE_ENV
from jasper.output.topology import (
    OutputTopology,
    crossover_speaker_groups,
)
from jasper.active_speaker.plan import speaker_inputs as v2ctx
from jasper.web import correction_crossover_v2 as v2host
from tests._log_events import event_fields
from tests.crossover_v2_fixtures import fake_measurement_mic
from tests.active_speaker_fixtures import _active_topology, _full_range_stereo, current_research, epique_preset, mono_output_topology
from tests.output_topology_fixtures import saved_group, saved_hardware, saved_topology
from tests.test_active_speaker_protection_floor import _driver_research
from jasper.active_speaker.declaration.driver_targets import active_driver_targets
from tests.test_active_speaker_crossover_preview import _research as preview_research
from tests.test_active_speaker_profile import _three_way_preset
from tests.test_rear_output_foundation import _rear_pair
from jasper.active_speaker.declaration.crossover_preview import build_crossover_preview
from jasper.active_speaker.graph.branch_chain import confirmed_protection_sections
from jasper.active_speaker.tune.base import candidate_from_design_draft
from jasper.active_speaker.plan.stimuli import excitation_from_context
from jasper.active_speaker.tune.compile import MeasurementGraphProfile, compile_tuning_graph, park_muted_outputs
from jasper.active_speaker.capture.admission import readmit_summed_program_from_wav
from jasper.audio_measurement.stimulus.program import write_program_wav

def _topology(device_id: str, count: int, *, card_id: str | None = None) -> OutputTopology:
    return saved_topology(
        saved_group("mono", "active_2_way"),
        hardware=saved_hardware(device_id, physical_output_count=count, card_id=card_id),
    )


def _status() -> dict[str, Any]:
    return {
        "active": True,
        "setup": {"status": "ready"},
        "targets": {
            "drivers": [
                {"role": "woofer", "target_fingerprint": "fp-woofer"},
                {"role": "tweeter", "target_fingerprint": "fp-tweeter"},
            ],
        },
    }


def _stub_draft(drivers) -> dict[str, Any]:
    return {"driver_safety_profile": {"targets": [{
        "role": driver["role"], "target_fingerprint": driver["target_fingerprint"],
        "required_protection_filters": [{"kind": "lowpass" if driver["role"] == "woofer" else "highpass",
                                         "cutoff_hz": 6000.0 if driver["role"] == "woofer" else 300.0,
                                         "minimum_slope_db_per_octave": 24.0}],
    } for driver in drivers]}}


def stereo_declaration(*, floors=(3000.0, 3000.0), caps=(-30.0, -30.0), sweeps=(6.0, 6.0),
                       woofer_tops=(8000.0, 8000.0)) -> tuple[OutputTopology, dict[str, Any], dict[str, Any]]:
    """Each pair is (left, right)."""
    topology = _active_topology("stereo", "active_2_way")
    research, inputs = current_research(topology, _driver_research(fc_hz=3600.0, tweeter_floor_hz=floors[1]))
    for driver in research["drivers"]:
        side, tweeter = (0 if driver["target_id"].startswith("left") else 1), driver["role"] == "tweeter"
        driver.update(hard_excitation_band_hz=[1000.0, 20000.0] if tweeter else [40.0, woofer_tops[side]],
                      measurement_band_hz=[1000.0, 20000.0] if tweeter else [45.0, woofer_tops[side]],
                      level_duration_limits={"max_effective_peak_dbfs": caps[side] if tweeter else -12.0,
                                             "max_sweep_duration_s": sweeps[side] if tweeter else 6.0},
                      **({"recommended_highpass_hz": floors[side]} if tweeter else {}))
    draft = declaration_draft.build_design_draft(topology, driver_research=research, operator_inputs=inputs,
                                            created_at="2026-08-14T12:00:00Z")
    return (topology, declaration_draft.design_draft_view(draft, topology=topology),
            {"active": True, "setup": {"status": "ready"}, "targets": {"drivers": active_driver_targets(topology)}})


# Bound before the autouse stub below replaces them. Some tests put them back.
_REAL_RESOLVE_PRESET = commission_preset.resolve_commission_preset
_REAL_LOAD_DESIGN_DRAFT = declaration_draft.load_design_draft
_REAL_RESOLVE_CEILINGS = excitation_safety_plan_mod.resolve_driver_excitation_ceilings
_REAL_SWEEP_DURATION_LIMIT = excitation_safety_plan_mod.effective_sweep_duration_limit_s


@pytest.fixture(autouse=True)
def _stub_non_topology_inputs(monkeypatch):
    """Only the topology and the playback device stay real."""
    preset = epique_preset()
    monkeypatch.setattr(commission_preset, "resolve_commission_preset", lambda topo, preview: preset)
    monkeypatch.setattr(declaration_draft, "load_design_draft", lambda **kw: _stub_draft(_status()["targets"]["drivers"]))
    # The real step reads the saved topology and draft of this machine.
    monkeypatch.setattr(v2ctx, "ensure_crossover_preview_ready", lambda design_draft=None: None)
    monkeypatch.setattr(
        excitation_safety_plan_mod,
        "resolve_driver_excitation_ceilings",
        lambda safety_profile, fingerprint, **kw: (FrequencyBand(20.0, 20000.0), 90.0),
    )
    monkeypatch.setattr(
        excitation_safety_plan_mod,
        "effective_sweep_duration_limit_s",
        lambda safety_profile, fingerprint: 6.0,
    )
    monkeypatch.delenv(ACTIVE_PLAYBACK_DEVICE_ENV, raising=False)
    yield


def _patch_topology(monkeypatch, topology: OutputTopology) -> None:
    monkeypatch.setattr(output_topology_mod, "load_output_topology", lambda *a, **k: topology)


def _passive_status(topology: OutputTopology) -> dict[str, Any]:
    return {
        "active": bool(crossover_speaker_groups(topology)),
        "targets": {"drivers": active_driver_targets(topology)},
    }


@pytest.fixture
def _passive_topology(monkeypatch) -> OutputTopology:
    topology = mono_output_topology(mode="full_range_passive")
    _patch_topology(monkeypatch, topology)
    # Not the 2-way preset of the autouse stub.
    monkeypatch.setattr(commission_preset, "resolve_commission_preset", _REAL_RESOLVE_PRESET)
    monkeypatch.setenv(ACTIVE_PLAYBACK_DEVICE_ENV, "hw:Lab")
    return topology


def test_a_subless_passive_speaker_opens_a_session(monkeypatch, _passive_topology):
    # A passive box has no crossover preview, so asking for one would refuse it.
    monkeypatch.setattr(
        v2ctx, "ensure_crossover_preview_ready",
        lambda design_draft=None: pytest.fail("a passive topology must not need a crossover preview"),
    )

    context = v2ctx.resolve_conductor_context(_passive_status(_passive_topology))

    assert context.preset.way_count == 1
    assert context.preset.crossover_regions == ()
    assert context.fc_hz is None
    assert [rb.role for rb in context.roles_bands] == ["full_range"]
    assert context.role_channels == {"full_range": 0}
    assert set(context.driver_caps_dbfs) == {"full_range"}


@pytest.mark.parametrize("layout", ["stereo", "mono"])
def test_a_normal_speaker_with_no_saved_draft_opens_a_session(monkeypatch, tmp_path, layout):
    """See ADR-0485 and ADR-0486."""
    topology = _full_range_stereo() if layout == "stereo" else mono_output_topology(mode="full_range_passive")
    monkeypatch.setattr(commission_preset, "resolve_commission_preset", _REAL_RESOLVE_PRESET)
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE", str(tmp_path / "draft.json"))
    context = _open_with_real_readers(monkeypatch, topology, None, _passive_status(topology))

    assert context.driver_caps_dbfs == {"full_range": 0.0}
    assert context.driver_sweep_duration_limits_s == {"full_range": 6.0}
    assert {key: (band.lower_hz, band.upper_hz) for key, band in context.driver_bands.items()} == {
        "full_range": (20.0, 20000.0)}
    assert confirmed_protection_sections(context.safety_profile, context.role_targets) == {"full_range": ()}


@pytest.mark.parametrize(
    ("mutate", "expected_code"),
    [
        pytest.param("preset", REASON_WALK_LAYOUT_UNSUPPORTED_FOR_PER_DRIVER_PROGRAMS, id="no_walk"),
        pytest.param("unsupported", REASON_SPEAKER_SHAPE_UNSUPPORTED, id="unsupported_way_count"),
        pytest.param(
            "targets", REASON_MEASUREMENT_TARGETS_MISSING, id="nothing_to_measure",
        ),
    ],
)
def test_the_session_refuses_by_a_registered_code(
    monkeypatch, _passive_topology, mutate, expected_code,
):
    status = _passive_status(_passive_topology)
    if mutate in {"preset", "unsupported"}:
        preset = (ActiveSpeakerPreset.from_mapping(_three_way_preset("mono")) if mutate == "preset"
                  else replace(epique_preset(), way_count=4))
        monkeypatch.setattr(commission_preset, "resolve_commission_preset", lambda topo, preview: preset)
    else:
        status["targets"] = {"drivers": []}

    with pytest.raises(CrossoverV2Refused) as excinfo:
        v2ctx.resolve_conductor_context(status)

    assert excinfo.value.code == expected_code


@pytest.mark.parametrize("layout", ["mono", "stereo"])
def test_cardioid_opens_a_session(monkeypatch, layout):
    preset, topology = _rear_pair(layout)
    status = _passive_status(topology)
    monkeypatch.setattr(commission_preset, "resolve_commission_preset", lambda topo, preview: preset)
    monkeypatch.setattr(declaration_draft, "load_design_draft", lambda **kw: _stub_draft(status["targets"]["drivers"]))
    monkeypatch.setenv(ACTIVE_PLAYBACK_DEVICE_ENV, "hw:Lab")

    context = v2ctx.resolve_conductor_context(status, topology=topology)

    assert tuple(rb.role for rb in context.roles_bands) == DRIVER_ROLES_BY_WAY[2]
    assert set(context.role_targets) == {"woofer", "woofer:rear", "tweeter"}


def test_resolves_real_playback_device_from_a_verified_topology(monkeypatch):
    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)
    draft = {"status": "ready_for_review", "topology": topo.to_dict(),
             "driver_research": current_research(topo, preview_research())[0]}
    draft["driver_research"]["crossover_candidates"][0]["frequency_hz"] = 3200
    preview = build_crossover_preview(draft)
    monkeypatch.setattr(v2ctx, "ensure_crossover_preview_ready", lambda design_draft=None: preview)
    monkeypatch.setattr(commission_preset, "resolve_commission_preset", _REAL_RESOLVE_PRESET)

    context = v2ctx.resolve_conductor_context(_status())

    assert context.preset.crossover_regions[0].fc_hz == 3200
    assert context.playback_device
    assert isinstance(context.playback_device, str)
    assert context.topology is topo


def test_a_stale_baseline_topology_opens_the_session_and_says_so(
    monkeypatch, caplog,
):
    from jasper.active_speaker.declaration.driver_fields import BASELINE_TOPOLOGY_CHANGED

    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)
    status = _status()
    status["setup"] = {
        "status": "ready",
        "issues": [{
            "severity": "warning",
            "code": BASELINE_TOPOLOGY_CHANGED,
            "message": "topology changed since the applied baseline",
        }],
    }

    with caplog.at_level(logging.WARNING):
        context = v2ctx.resolve_conductor_context(status)

    assert context.topology is topo
    fields = event_fields(caplog, "correction.crossover_v2_baseline_topology_stale")
    assert fields["code"] == BASELINE_TOPOLOGY_CHANGED


def test_refuses_when_the_layout_has_no_resolvable_playback_route(monkeypatch):
    """An unknown DAC id has no playback route."""
    topo = _topology("generic_single_dac", 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)

    with pytest.raises(CrossoverV2Refused) as excinfo:
        v2ctx.resolve_conductor_context(_status())

    assert excinfo.value.code == "measure_box_not_ready"


def test_explicit_env_playback_device_is_honored(monkeypatch):
    topo = _topology("generic_single_dac", 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)
    monkeypatch.setenv(ACTIVE_PLAYBACK_DEVICE_ENV, "hw:Lab")

    context = v2ctx.resolve_conductor_context(_status())

    assert context.playback_device == "hw:Lab"


def test_driver_spacing_m_resolver_default_pins_todays_unknown_behavior(monkeypatch):
    """Unknown spacing must be None, never 0.0."""
    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)

    context = v2ctx.resolve_conductor_context(_status())

    assert context.driver_spacing_m is None
    assert context.driver_spacing_source == "unknown"


def test_declared_driver_spacing_reaches_the_conductor_context(monkeypatch):
    from jasper.audio_measurement.program_analysis.model import MeasurementGeometry

    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)
    draft = {
        "driver_safety_profile": {
            "targets": [
                {
                    "role": role,
                    "target_fingerprint": f"fp-{role}",
                    "required_protection_filters": [{
                        "kind": kind,
                        "cutoff_hz": cutoff,
                        "minimum_slope_db_per_octave": 24.0,
                    }],
                }
                for role, kind, cutoff in (
                    ("woofer", "lowpass", 6000.0), ("tweeter", "highpass", 300.0),
                )
            ],
        },
        "manual_settings": {"driver_spacing_mm": 150},
    }
    monkeypatch.setattr(declaration_draft, "load_design_draft", lambda **kw: draft)

    context = v2ctx.resolve_conductor_context(_status())

    assert context.driver_spacing_m == pytest.approx(0.15)
    assert context.driver_spacing_source == "declared"
    unknown = MeasurementGeometry(driver_spacing_m=0.0, mic_distance_m=1.0)
    declared = MeasurementGeometry(
        driver_spacing_m=context.driver_spacing_m, mic_distance_m=1.0,
    )
    assert unknown.parallax_us() == 0.0
    assert declared.parallax_us() > unknown.parallax_us()


def test_context_caps_equal_admission_caps_with_jts3_declaration(monkeypatch):
    """The driver caps that the session uses must equal the caps at admission."""
    from jasper.active_speaker.declaration.driver_safety import compute_driver_safety_profile
    from jasper.active_speaker.declaration.driver_targets import active_driver_targets

    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)

    def _driver(role, peak, filters, sensitivity, **extra):
        return {
            "target_id": f"mono:{role}",
            "role": role,
            "model": f"model-{role}",
            "sensitivity_db_2v83_1m": sensitivity,
            "hard_excitation_band_hz": [500, 20_000],
            "measurement_band_hz": [500, 10_000],
            # The tweeter's hard floor comes from this one declared limit.
            **({"recommended_highpass_hz": 1500} if role == "tweeter" else {}),
            "level_duration_limits": {
                "max_effective_peak_dbfs": peak,
                "max_sweep_duration_s": 6,
            },
            "required_protection_filters": filters,
            "cabinet": {"enclosure_kind": "sealed", "radiator_count": 1, **extra},
        }

    # The JTS3 shape. The tweeter declares no level limit.
    settings = {
        "drivers": [
            _driver(
                "woofer", -8,
                [{"kind": "lowpass", "cutoff_hz": 3000, "minimum_slope_db_per_octave": 24}],
                83.3, baffle_width_mm=210,
            ),
            _driver(
                "tweeter", None,
                [{"kind": "highpass", "cutoff_hz": 5000, "minimum_slope_db_per_octave": 24}],
                108.5,
            ),
        ],
        "crossover_candidates": [],
    }
    profile = compute_driver_safety_profile(
        topo,
        manual_settings=settings,
        driver_research=None,
    )
    targets = {t["role"]: t["target_fingerprint"] for t in active_driver_targets(topo)}
    status = {
        "active": True,
        "setup": {"status": "ready"},
        "targets": {
            "drivers": [
                {"role": role, "target_fingerprint": fingerprint}
                for role, fingerprint in targets.items()
            ],
        },
    }
    draft = {"topology": topo.to_dict(), "driver_safety_profile": profile, "manual_settings": settings}
    monkeypatch.setattr(declaration_draft, "load_design_draft", lambda **kw: draft)
    monkeypatch.setattr(
        excitation_safety_plan_mod,
        "resolve_driver_excitation_ceilings",
        _REAL_RESOLVE_CEILINGS,
    )
    monkeypatch.setattr(
        excitation_safety_plan_mod,
        "effective_sweep_duration_limit_s",
        _REAL_SWEEP_DURATION_LIMIT,
    )

    context = v2ctx.resolve_conductor_context(status)

    # -8 dBFS less the 25.2 dB difference in sensitivity.
    assert context.driver_caps_dbfs == {
        "woofer": -8.0,
        "tweeter": pytest.approx(-33.2),
    }
    for role, fingerprint in targets.items():
        _band, admission_cap = _REAL_RESOLVE_CEILINGS(
            profile,
            fingerprint,
        )
        assert context.driver_caps_dbfs[role] == pytest.approx(admission_cap)
    # Declared as 500 Hz, but the window may not go below the lowest frequency at
    # which the driver may be driven.
    assert context.measurement_band_hz_by_role["tweeter"] == (1500.0, 10_000.0)
    # The composer must get the number that admission compares against. Both
    # drivers declare 6 s; the code allows 12 s and 4 s, so each side of the min
    # decides one role.
    from jasper.active_speaker.declaration.excitation_limits import effective_sweep_duration_limit_s

    assert context.driver_sweep_duration_limits_s == {
        "woofer": 6.0,
        "tweeter": 4.0,
    }
    for role, fingerprint in targets.items():
        assert context.driver_sweep_duration_limits_s[role] == (
            effective_sweep_duration_limit_s(profile, fingerprint)
        )


def test_a_role_with_no_resolvable_measurement_band_is_simply_absent(monkeypatch):
    """A missing band is a gap in the declared data, not a reason to refuse the session."""
    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)

    context = v2ctx.resolve_conductor_context(_status())

    assert "tweeter" not in context.measurement_band_hz_by_role


def test_a_declared_pad_and_diameter_reach_the_conductor_context(monkeypatch):
    """The tweeter's cap comes from its sensitivity with the pad included. Each
    diameter is keyed by its measurement target (ADR-0384)."""
    from jasper.active_speaker.declaration.driver_safety import compute_driver_safety_profile
    from jasper.active_speaker.declaration.driver_targets import active_driver_targets

    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)

    def _driver(role, peak, filters, diameter, **extra):
        return {
            "target_id": f"mono:{role}",
            "role": role,
            "model": f"model-{role}",
            "radiating_diameter_mm": diameter,
            "hard_excitation_band_hz": [500, 20_000],
            "measurement_band_hz": [500, 10_000],
            **({"recommended_highpass_hz": 1500} if role == "tweeter" else {}),
            "level_duration_limits": {
                "max_effective_peak_dbfs": peak,
                "max_sweep_duration_s": 6,
            },
            "required_protection_filters": filters,
            "cabinet": {"enclosure_kind": "sealed", "radiator_count": 1, **extra},
        }

    settings = {
        "drivers": [
            {**_driver(
                "woofer", -8,
                [{"kind": "lowpass", "cutoff_hz": 3000, "minimum_slope_db_per_octave": 24}],
                132, baffle_width_mm=210,
            ), "sensitivity_db_2v83_1m": 83.3},
            {**_driver(
                "tweeter", None,
                [{"kind": "highpass", "cutoff_hz": 5000, "minimum_slope_db_per_octave": 24}],
                25,
            ), "sensitivity_db_2v83_1m": 108.5, "pad": {"kind": "direct_db", "attenuation_db": -14.4}},
        ],
        "crossover_candidates": [],
    }
    profile = compute_driver_safety_profile(
        topo,
        manual_settings=settings,
        driver_research=None,
    )
    targets = {t["role"]: t["target_fingerprint"] for t in active_driver_targets(topo)}
    status = {
        "active": True,
        "setup": {"status": "ready"},
        "targets": {
            "drivers": [
                {"role": role, "target_fingerprint": fingerprint}
                for role, fingerprint in targets.items()
            ],
        },
    }
    draft = {"topology": topo.to_dict(), "driver_safety_profile": profile, "manual_settings": settings}
    monkeypatch.setattr(declaration_draft, "load_design_draft", lambda **kw: draft)
    monkeypatch.setattr(
        excitation_safety_plan_mod,
        "resolve_driver_excitation_ceilings",
        _REAL_RESOLVE_CEILINGS,
    )
    monkeypatch.setattr(
        excitation_safety_plan_mod,
        "effective_sweep_duration_limit_s",
        _REAL_SWEEP_DURATION_LIMIT,
    )

    context = v2ctx.resolve_conductor_context(status)

    assert context.radiating_diameter_mm_by_target == {"woofer": 132, "tweeter": 25}
    # 108.5 less the 14.4 dB pad is 94.1, which is 10.8 dB over the woofer. So -8 - 10.8.
    assert context.driver_caps_dbfs["tweeter"] == pytest.approx(-18.8)


@pytest.fixture(autouse=True)
def _isolated_v2_state(tmp_path, monkeypatch):

    v2state.set_state_path_for_tests(tmp_path / "v2_state.json")
    yield
    v2state.set_state_path_for_tests(None)
    v2volume.set_volume_plan_for_tests(None)


def test_prepare_v2_session_runs_the_real_conductor_context_resolver(monkeypatch):
    from jasper.active_speaker.run import preflight_facts
    from tests.test_preflight import ready_facts
    from tests.crossover_v2_fixtures import _inline_body

    monkeypatch.setattr(preflight_facts, "read_preflight_facts", lambda plan, **kw: ready_facts(plan))
    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)
    # No machine that runs this suite has a microphone.
    monkeypatch.setattr(
        v2host, "_resolve_prepare_wired_mic", fake_measurement_mic,
    )
    monkeypatch.setattr(
        v2evidence, "open_v2_evidence_store", lambda topology: (SimpleNamespace(publish_json_artifact=lambda *a: None), "sess-fake")
    )

    prepared = v2host.prepare_v2_session(
        _inline_body(), status=_status(), camilla_factory=None
    )

    assert prepared.label == v2host.V2_CAPTURE_KIND_SESSION


def test_a_run_needs_no_saved_level(monkeypatch):
    """See ADR-0403 §4-§5."""
    topology = _topology(HIFIBERRY_DAC8X.id, 8)
    monkeypatch.setenv(ACTIVE_PLAYBACK_DEVICE_ENV, "hw:Lab")

    context = v2ctx.resolve_conductor_context(_status(), topology=topology)

    assert set(context.driver_caps_dbfs) == {"woofer", "tweeter"}


def _open_with_real_readers(monkeypatch, topology, view, status):
    monkeypatch.setattr(excitation_safety_plan_mod, "resolve_driver_excitation_ceilings", _REAL_RESOLVE_CEILINGS)
    monkeypatch.setattr(excitation_safety_plan_mod, "effective_sweep_duration_limit_s", _REAL_SWEEP_DURATION_LIMIT)
    monkeypatch.setattr(declaration_draft, "load_design_draft",
                        _REAL_LOAD_DESIGN_DRAFT if view is None else lambda **kw: view)
    monkeypatch.setenv(ACTIVE_PLAYBACK_DEVICE_ENV, "hw:Lab")
    return v2ctx.resolve_conductor_context(status, topology=topology)


def _lr4(fc_hz: float) -> list[dict[str, Any]]:
    return [{"fc_hz": fc_hz, "order": 4, "highpass": True}]


@pytest.mark.parametrize(("declared", "role", "number", "unit", "left", "right"), [
    ({"floors": (3500.0, 2500.0)}, "tweeter", "protective_filter", "Hz", _lr4(3500.0), _lr4(2500.0)),
    ({"floors": (2500.0, 3500.0)}, "tweeter", "protective_filter", "Hz", _lr4(2500.0), _lr4(3500.0)),
    ({"woofer_tops": (8000.0, 6000.0)}, "woofer", "band", "Hz", [20.0, 8000.0], [20.0, 6000.0]),
    ({"woofer_tops": (6000.0, 8000.0)}, "woofer", "band", "Hz", [20.0, 6000.0], [20.0, 8000.0]),
    ({"caps": (-40.0, -30.0)}, "tweeter", "cap", "dBFS", -40.0, -30.0),
    ({"caps": (-30.0, -40.0)}, "tweeter", "cap", "dBFS", -30.0, -40.0),
    # The session uses min(declared, the code's 4 s).
    ({"sweeps": (2.0, 6.0)}, "tweeter", "sweep_duration_limit", "s", 2.0, 4.0),
    ({"sweeps": (6.0, 2.0)}, "tweeter", "sweep_duration_limit", "s", 4.0, 2.0),
])
def test_a_role_whose_outputs_differ_in_a_protection_number_opens_no_session(
    monkeypatch, declared, role, number, unit, left, right,
):
    """See ADR-0477."""
    with pytest.raises(CrossoverV2Refused) as refused:
        _open_with_real_readers(monkeypatch, *stereo_declaration(**declared))

    assert refused.value.code == "driver_protection_invalid"
    assert refused.value.evidence == {"role": role, "number": number, "unit": unit,
                                      "outputs": {f"left:{role}": left, f"right:{role}": right}}


def test_outputs_whose_typed_limits_differ_but_read_the_same_open_as_equal_ones(monkeypatch):
    """The code reads 6 s and 8 s both as 4 s."""
    unequal = _open_with_real_readers(monkeypatch, *stereo_declaration(sweeps=(6.0, 8.0)))
    equal = _open_with_real_readers(monkeypatch, *stereo_declaration())

    assert unequal.driver_sweep_duration_limits_s == {"woofer": 6.0, "tweeter": 4.0}
    assert replace(unequal, safety_profile={}) == replace(equal, safety_profile={})


def test_every_output_of_a_role_is_judged_not_the_first_and_last_alone(monkeypatch):
    status = _status()
    status["targets"]["drivers"] += [{"role": "tweeter", "target_id": f"{side}:tweeter",
                                      "target_fingerprint": f"fp-{side}"} for side in ("a", "b")]
    monkeypatch.setattr(declaration_draft, "load_design_draft", lambda **kw: _stub_draft(status["targets"]["drivers"]))
    monkeypatch.setattr(excitation_safety_plan_mod, "resolve_driver_excitation_ceilings",
                        lambda safety_profile, fingerprint, **kw: (FrequencyBand(20.0, 20000.0),
                                                                    -40.0 if fingerprint == "fp-a" else -30.0))
    monkeypatch.setenv(ACTIVE_PLAYBACK_DEVICE_ENV, "hw:Lab")

    with pytest.raises(CrossoverV2Refused) as refused:
        v2ctx.resolve_conductor_context(status, topology=_topology(HIFIBERRY_DAC8X.id, 8))

    assert refused.value.evidence["outputs"] == {"fp-tweeter": -30.0, "a:tweeter": -40.0, "b:tweeter": -30.0}


def test_the_session_map_of_a_two_sided_speaker_admits_a_whole_speaker_take(monkeypatch, tmp_path):
    """See ADR-0478."""
    monkeypatch.setattr(commission_preset, "resolve_commission_preset", _REAL_RESOLVE_PRESET)
    topology, view, status = stereo_declaration()
    monkeypatch.setattr(v2ctx, "ensure_crossover_preview_ready", build_crossover_preview)
    context = _open_with_real_readers(monkeypatch, topology, view, status)
    profile = MeasurementGraphProfile(context.preset, topology, context.role_channels, "hw:Lab",
                                      confirmed_protection_sections(context.safety_profile, context.role_targets))
    graph = park_muted_outputs(compile_tuning_graph(profile, candidate_from_design_draft(topology, view)))
    program = replace(excitation_from_context(context), session_volume_db=-20.0).verify_program(courtesy_prelude=True)
    write_program_wav(tmp_path / "take.wav", program)
    admission = readmit_summed_program_from_wav(
        program, tmp_path / "take.wav", graph_yaml=graph, topology=topology, safety_profile=context.safety_profile,
        role_targets=context.role_targets, session_volume_db=-20.0,
    )
    assert len(context.role_targets) == 2
    assert admission.allowed, admission.to_dict()
    assert {segment.role for segment in admission.segments} == {
        target["target_id"] for target in active_driver_targets(topology)}
