# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Conductor inputs come from declared hardware and caps."""

from __future__ import annotations

from jasper.audio_routes import output_topology_store as output_topology_mod
from jasper.web import correction_crossover_v2_evidence as v2evidence
from jasper.web import correction_crossover_v2_state as v2state
from jasper.web import correction_crossover_v2_volume as v2volume

from dataclasses import replace
from types import SimpleNamespace

import logging
from typing import Any

import pytest

from jasper.active_speaker import commission_wiring, design_draft
from jasper.active_speaker.crossover_v2.refusal_copy import (
    REASON_MEASUREMENT_TARGETS_MISSING,
    REASON_SPEAKER_SHAPE_UNSUPPORTED,
    REASON_WALK_LAYOUT_UNSUPPORTED_FOR_PER_DRIVER_PROGRAMS,
    CrossoverV2Refused,
)
from jasper.active_speaker import excitation_safety_plan as excitation_safety_plan_mod
from jasper.active_speaker.tone_plan import load_active_speaker_preset
from jasper.active_speaker.profile import ActiveSpeakerPreset, DRIVER_ROLES_BY_WAY
from jasper.audio_hardware.dac import HIFIBERRY_DAC8X
from jasper.audio_measurement.admission.excitation_admission import FrequencyBand
from jasper.active_speaker.playback_route import ACTIVE_PLAYBACK_DEVICE_ENV
from jasper.audio_routes.output_topology import (
    OUTPUT_TOPOLOGY_KIND,
    OutputTopology,
)
from jasper.active_speaker.crossover_v2 import conductor_context as v2ctx
from jasper.web import correction_crossover_v2 as v2host
from tests._log_events import event_fields
from tests.crossover_v2_fixtures import fake_measurement_mic
from tests.active_speaker_fixtures import _active_topology, current_research
from tests.test_active_speaker_protection_floor import _driver_research
from jasper.active_speaker.measurement import active_driver_targets
from tests.test_active_speaker_crossover_preview import _research as preview_research
from tests.test_active_speaker_profile import _three_way_preset
from tests.test_rear_output_foundation import _rear_pair
from jasper.active_speaker.crossover_preview import build_crossover_preview
from jasper.active_speaker.branch_chain import confirmed_protection_sections
from jasper.active_speaker.candidate_parts import candidate_from_design_draft
from jasper.active_speaker.crossover_v2.programs import excitation_from_context
from jasper.active_speaker.measurement_emit import MeasurementGraphProfile, compile_tuning_graph, park_muted_outputs
from jasper.active_speaker.program_admission import readmit_summed_program_from_wav
from jasper.audio_measurement.program import write_program_wav

_TWO_WAY_GROUP = [{
    "id": "mono",
    "label": "Mono",
    "kind": "mono",
    "mode": "active_2_way",
    "channels": [
        {"role": "woofer", "physical_output_index": 0, "identity_verified": True},
        {
            "role": "tweeter",
            "physical_output_index": 1,
            "identity_verified": True,
            "startup_muted": True,
            "protection_required": True,
        },
    ],
}]

def _topology(device_id: str, count: int, *, card_id: str | None = None) -> OutputTopology:
    """Mirror the fixture builder in tests/test_active_speaker_playback_route.py."""

    hardware: dict[str, Any] = {
        "device_id": device_id,
        "device_label": "Test device",
        "physical_output_count": count,
    }
    if card_id:
        hardware["card_id"] = card_id
    return OutputTopology.from_mapping({
        "artifact_schema_version": 1,
        "kind": OUTPUT_TOPOLOGY_KIND,
        "topology_id": "t",
        "name": "n",
        "status": "draft",
        "hardware": hardware,
        "speaker_groups": _TWO_WAY_GROUP,
        "routing": {"mono_group_id": "mono"},
    })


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
    """A confirmed profile carrying each driver's protection, the same for every output of a role."""
    return {"driver_safety_profile": {"targets": [{
        "role": driver["role"], "target_fingerprint": driver["target_fingerprint"],
        "required_protection_filters": [{"kind": "lowpass" if driver["role"] == "woofer" else "highpass",
                                         "cutoff_hz": 6000.0 if driver["role"] == "woofer" else 300.0,
                                         "minimum_slope_db_per_octave": 24.0}],
    } for driver in drivers]}}


def stereo_declaration(*, floors=(3000.0, 3000.0), caps=(-30.0, -30.0), sweeps=(6.0, 6.0),
                       woofer_tops=(8000.0, 8000.0)) -> tuple[OutputTopology, dict[str, Any], dict[str, Any]]:
    """A two-sided two-way speaker: its topology, today's declaration and its status. Each pair is (left, right)."""
    topology = _active_topology("stereo", "active_2_way")
    research, inputs = current_research(topology, _driver_research(fc_hz=3600.0, tweeter_floor_hz=floors[1]))
    for driver in research["drivers"]:
        side, tweeter = (0 if driver["target_id"].startswith("left") else 1), driver["role"] == "tweeter"
        driver.update(hard_excitation_band_hz=[1000.0, 20000.0] if tweeter else [40.0, woofer_tops[side]],
                      measurement_band_hz=[1000.0, 20000.0] if tweeter else [45.0, woofer_tops[side]],
                      level_duration_limits={"max_effective_peak_dbfs": caps[side] if tweeter else -12.0,
                                             "max_sweep_duration_s": sweeps[side] if tweeter else 6.0},
                      **({"recommended_highpass_hz": floors[side]} if tweeter else {}))
    draft = design_draft.build_design_draft(topology, driver_research=research, operator_inputs=inputs,
                                            created_at="2026-08-14T12:00:00Z")
    return (topology, design_draft.design_draft_view(draft, topology=topology),
            {"active": True, "setup": {"status": "ready"}, "targets": {"drivers": active_driver_targets(topology)}})


# The REAL derivation functions, stashed at import time BEFORE the autouse
# stub below replaces the module attributes — the W6.5 context-caps test
# restores them so the true resolver runs against a real profile.
_REAL_RESOLVE_PRESET = commission_wiring.resolve_capture_preset
_REAL_LOAD_DESIGN_DRAFT = design_draft.load_design_draft
_REAL_RESOLVE_CEILINGS = excitation_safety_plan_mod.resolve_driver_excitation_ceilings
_REAL_SWEEP_DURATION_LIMIT = excitation_safety_plan_mod.effective_sweep_duration_limit_s


@pytest.fixture(autouse=True)
def _stub_non_topology_inputs(monkeypatch):
    """Stub every conductor-context input EXCEPT topology/playback-device
    resolution — the bug under test.
    """
    preset = load_active_speaker_preset()  # bundled 2-way default, real object
    monkeypatch.setattr(commission_wiring, "resolve_capture_preset", lambda topo: preset)
    # Same rule as every stub here: this module tests the topology/playback-
    # device seam, not the driver-safety contract. The profile does have to
    # carry the confirmed per-role protection, because R15's session open
    # resolves it (``confirmed_protection_sections``) before any capture — a
    # bare ``{}`` refuses the session for a reason unrelated to this test. The
    # resolver itself is covered in tests/test_active_speaker_branch_chain.py.
    monkeypatch.setattr(design_draft, "load_design_draft", lambda **kw: _stub_draft(_status()["targets"]["drivers"]))
    # W6.11 landed a real crossover-preview ensure step at the top of
    # resolve_conductor_context (before resolve_capture_preset runs). It reads
    # real global state (load_output_topology, the on-disk design draft) that
    # this module deliberately does not stub — stubbing it here (like
    # resolve_capture_preset above) keeps this file focused on the ONE seam
    # under test; the ensure step itself is covered in
    # tests/test_correction_crossover_v2_endpoints.py.
    monkeypatch.setattr(v2ctx, "ensure_crossover_preview_ready", lambda design_draft=None: None)
    # Same rule as the other stubs: this module tests the topology/playback-
    # device seam, not the driver-safety contract. The session-open confirmation
    # gate (issue #1821) is covered against the REAL evaluator in
    # tests/test_crossover_v2_profile_not_confirmed.py; here the stub profile is
    # a bare ``{}``, so without this the gate would refuse every case.
    monkeypatch.setattr(
        excitation_safety_plan_mod,
        "resolve_driver_excitation_ceilings",
        lambda safety_profile, fingerprint, **kw: (FrequencyBand(20.0, 20000.0), 90.0),
    )
    # Same rule, duration half: this module tests the topology/playback-device
    # seam, and the stub profile above carries no ``level_duration_limits`` for
    # the real reader to answer from. The REAL reader runs in the two probes
    # below that restore it, both of which supply a real confirmed profile.
    monkeypatch.setattr(
        excitation_safety_plan_mod,
        "effective_sweep_duration_limit_s",
        lambda safety_profile, fingerprint: 6.0,
    )
    monkeypatch.delenv(ACTIVE_PLAYBACK_DEVICE_ENV, raising=False)
    yield


def _patch_topology(monkeypatch, topology: OutputTopology) -> None:
    monkeypatch.setattr(output_topology_mod, "load_output_topology", lambda *a, **k: topology)


# --------------------------------------------------------------------------- #
# resolve_conductor_context — unit tests
# --------------------------------------------------------------------------- #


def _passive_status(topology: OutputTopology) -> dict[str, Any]:
    """A subless passive box's status, from the PRODUCTION derivation."""
    from jasper.active_speaker import measurement

    summed = measurement.active_summed_targets(topology)
    return {
        "active": bool(summed),
        "targets": {
            "drivers": measurement.active_driver_targets(topology), "summed": summed,
        },
    }


@pytest.fixture
def _passive_topology(monkeypatch) -> OutputTopology:
    """The autouse stubs, re-pointed at a ``full_range_passive`` box."""
    from tests.active_speaker_fixtures import mono_output_topology

    topology = mono_output_topology(mode="full_range_passive")
    _patch_topology(monkeypatch, topology)
    # The REAL resolver over the real topology: never the bundled 2-way preset
    # the autouse stub hands every other case here.
    monkeypatch.setattr(commission_wiring, "resolve_capture_preset", _REAL_RESOLVE_PRESET)
    monkeypatch.setenv(ACTIVE_PLAYBACK_DEVICE_ENV, "hw:Lab")
    return topology


def test_a_subless_passive_speaker_opens_a_session(monkeypatch, _passive_topology):
    """The gates that refused a passive box are answered by its shape."""
    # A passive box compiles no crossover preview; asking for one would refuse a
    # session it can serve.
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
    """ADR-0485: nothing declared opens the session with the role's band, the protocol's sweep,
    no protective filter and the class figure, full scale (ADR-0486)."""
    from tests.active_speaker_fixtures import _full_range_stereo, mono_output_topology

    topology = _full_range_stereo() if layout == "stereo" else mono_output_topology(mode="full_range_passive")
    monkeypatch.setattr(commission_wiring, "resolve_capture_preset", _REAL_RESOLVE_PRESET)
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
                  else replace(load_active_speaker_preset(), way_count=4))
        monkeypatch.setattr(commission_wiring, "resolve_capture_preset", lambda topo: preset)
    else:
        status["targets"] = {"drivers": [], "summed": []}

    with pytest.raises(CrossoverV2Refused) as excinfo:
        v2ctx.resolve_conductor_context(status)

    assert excinfo.value.code == expected_code


@pytest.mark.parametrize("layout", ["mono", "stereo"])
def test_cardioid_opens_a_session(monkeypatch, layout):
    preset, topology = _rear_pair(layout)
    status = _passive_status(topology)
    monkeypatch.setattr(commission_wiring, "resolve_capture_preset", lambda topo: preset)
    monkeypatch.setattr(design_draft, "load_design_draft", lambda **kw: _stub_draft(status["targets"]["drivers"]))
    monkeypatch.setenv(ACTIVE_PLAYBACK_DEVICE_ENV, "hw:Lab")

    context = v2ctx.resolve_conductor_context(status, topology=topology)

    assert tuple(rb.role for rb in context.roles_bands) == DRIVER_ROLES_BY_WAY[2]
    assert set(context.role_targets) == {"woofer", "woofer:rear", "tweeter"}


def test_resolves_real_playback_device_from_a_verified_topology(monkeypatch):
    """A real, resolvable topology (DAC8x with an active outputd lane) must
    produce a non-empty playback_device — the exact case that was refusing
    unconditionally on hardware."""
    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)
    draft = {"status": "ready_for_review", "topology": topo.to_dict(),
             "driver_research": current_research(topo, preview_research())[0]}
    draft["driver_research"]["crossover_candidates"][0]["frequency_hz"] = 3200
    preview = build_crossover_preview(draft)
    monkeypatch.setattr(v2ctx, "ensure_crossover_preview_ready", lambda design_draft=None: preview)

    context = v2ctx.resolve_conductor_context(_status())

    assert context.preset.crossover_regions[0].fc_hz == 3200
    assert context.playback_device
    assert isinstance(context.playback_device, str)
    assert context.topology is topo


def test_a_stale_baseline_topology_opens_the_session_and_says_so(
    monkeypatch, caplog,
):
    """Wave 7j: the topology-staleness block becomes a disclosure."""
    from jasper.active_speaker._common import BASELINE_TOPOLOGY_CHANGED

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
    """An unrecognized DAC id resolves to MISSING_SOURCE (no playback route) —
    the ONE case that should still raise the typed refusal."""
    topo = _topology("generic_single_dac", 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)

    with pytest.raises(CrossoverV2Refused) as excinfo:
        v2ctx.resolve_conductor_context(_status())

    assert excinfo.value.code == "measure_box_not_ready"


def test_explicit_env_playback_device_is_honored(monkeypatch):
    """The explicit-device escape hatch (JASPER_ACTIVE_SPEAKER_PLAYBACK_DEVICE,
    e.g. lab/CI hardware) must still resolve through the same seam."""
    topo = _topology("generic_single_dac", 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)
    monkeypatch.setenv(ACTIVE_PLAYBACK_DEVICE_ENV, "hw:Lab")

    context = v2ctx.resolve_conductor_context(_status())

    assert context.playback_device == "hw:Lab"


def test_driver_spacing_m_resolver_default_pins_todays_unknown_behavior(monkeypatch):
    """#1864: with no declared spacing, the real resolver must return
    ``None`` -- UNKNOWN, never the forced ``0.0`` this context field used to
    hardcode regardless of any declaration."""
    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)

    context = v2ctx.resolve_conductor_context(_status())

    assert context.driver_spacing_m is None
    assert context.driver_spacing_source == "unknown"


def test_declared_driver_spacing_reaches_the_conductor_context(monkeypatch):
    """#1864: a real design draft's declared ``manual_settings.driver_spacing_mm``
    reaches ``context.driver_spacing_m`` in metres, and that value is exactly
    what moves ``MeasurementGeometry.parallax_us()`` off zero in the expected
    (positive) direction -- the parallax-correction plumbing was already live
    (test_conductor_threads_geometry_and_result_to_analyze in
    test_crossover_v2_conductor_baseline.py); this closes the other half,
    that a REAL declaration is what feeds it, not a forced 0.0."""
    from jasper.audio_measurement.program_analysis import MeasurementGeometry

    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)
    # Same confirmed-safety-profile shape the autouse stub hands every other
    # case here (session-open confirmation gate, #1821) -- only manual_settings
    # is new.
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
    monkeypatch.setattr(design_draft, "load_design_draft", lambda **kw: draft)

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
    """The W6.5 gate blocker probe: ``resolve_conductor_context`` must resolve
    caps on the proven-HP path with the declaration's sensitivities — the
    reviewer proved the derived ceiling was inert here (context caps
    {tweeter: -65} vs admission caps {tweeter: -35} as the derivation stood
    then, before the absolute hedge was retired 2026-08-20; composed CHECK
    pilot -65.01).
    """
    from jasper.active_speaker.driver_safety import compute_driver_safety_profile
    from jasper.active_speaker.measurement import active_driver_targets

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
            # #2603: the tweeter declares its low limit once, and its hard
            # floor derives from it rather than sharing the woofer's 500 Hz.
            **({"recommended_highpass_hz": 1500} if role == "tweeter" else {}),
            "level_duration_limits": {
                "max_effective_peak_dbfs": peak,
                "max_sweep_duration_s": 6,
            },
            "required_protection_filters": filters,
            "cabinet": {"enclosure_kind": "sealed", "radiator_count": 1, **extra},
        }

    # JTS3 shape: woofer cap -8; the tweeter declares no level limit.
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
    monkeypatch.setattr(design_draft, "load_design_draft", lambda **kw: draft)
    # Restore the REAL derivation functions over the autouse stubs.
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

    # The derived {-8, -33.2}, not the pre-fix {-8, -65}. -33.2 is the
    # sensitivity arithmetic outright (-8 less the 25.2 dB delta); the
    # provisional -35 dBFS absolute hedge over it was retired 2026-08-20.
    assert context.driver_caps_dbfs == {
        "woofer": -8.0,
        "tweeter": pytest.approx(-33.2),
    }
    # Probe: context caps == admission caps, per role, from the same inputs.
    for role, fingerprint in targets.items():
        _band, admission_cap = _REAL_RESOLVE_CEILINGS(
            profile,
            fingerprint,
            program_admission=True,
        )
        assert context.driver_caps_dbfs[role] == pytest.approx(admission_cap)
    # Flat-linearization plan PR-4: the tweeter's confirmed measurement_band_hz
    # resolves onto the context — the field resolve_driver_excitation_ceilings
    # reads and validates internally but does not return.
    #
    # Its LOWER edge is 1500, not the 500 this fixture types, because #2603
    # clamps the analysis window up into the allowed band: a window cannot
    # honestly extend below the frequency the driver may not be excited under.
    # The upper edge is untouched — that half is still a declared fact.
    assert context.measurement_band_hz_by_role["tweeter"] == (1500.0, 10_000.0)
    # The DURATION half of the same one-derivation-two-consumers probe
    # (#2921): the MEASURE composer must be HANDED the very number the
    # admission gate will compare its sweeps against, never re-derive one.
    # This fixture declares 6 s for both drivers while the code-side table
    # gives the woofer 12 s and the tweeter 4 s, so the two roles resolve from
    # OPPOSITE halves of the min -- a restatement that dropped either half
    # would show up on one of them.
    from jasper.active_speaker.excitation_safety_plan import (
        effective_sweep_duration_limit_s,
    )

    assert context.driver_sweep_duration_limits_s == {
        "woofer": 6.0,
        "tweeter": 4.0,
    }
    for role, fingerprint in targets.items():
        assert context.driver_sweep_duration_limits_s[role] == (
            effective_sweep_duration_limit_s(profile, fingerprint)
        )


def test_a_role_with_no_resolvable_measurement_band_is_simply_absent(monkeypatch):
    """The autouse stub's design draft has no ``targets`` list at all
    (``{"driver_safety_profile": {}}``), so the REAL
    ``resolve_driver_measurement_band_hz`` this context resolves through
    cannot find a target record — this is a declared-metadata GAP, never a
    reason to refuse the whole measurement session (see
    ``resolve_conductor_context``'s own comment at the call site)."""
    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)

    context = v2ctx.resolve_conductor_context(_status())

    assert "tweeter" not in context.measurement_band_hz_by_role


def test_a_declared_pad_and_diameter_reach_the_conductor_context(monkeypatch):
    """The real resolvers against a real confirmed safety profile and the JTS3
    declaration shape: the tweeter's cap derives from its PAD-FOLDED effective
    sensitivity, not the naked one, and each declared diameter arrives keyed
    by its measurement target (ADR-0384)."""
    from jasper.active_speaker.driver_safety import compute_driver_safety_profile
    from jasper.active_speaker.measurement import active_driver_targets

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
            # #2603: the tweeter declares its low limit once, and its hard
            # floor derives from it rather than sharing the woofer's 500 Hz.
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
    monkeypatch.setattr(design_draft, "load_design_draft", lambda **kw: draft)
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
    # 108.5 naked minus the declared -14.4 dB pad = 94.1 effective, not 108.5:
    # the woofer's -8 less a 10.8 dB delta.
    assert context.driver_caps_dbfs["tweeter"] == pytest.approx(-18.8)


# --------------------------------------------------------------------------- #
# endpoint-level: the real resolver actually runs behind prepare_v2_session
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _isolated_v2_state(tmp_path, monkeypatch):

    v2state.set_state_path_for_tests(tmp_path / "v2_state.json")
    yield
    v2state.set_state_path_for_tests(None)
    v2volume.set_volume_plan_for_tests(None)


def test_prepare_v2_session_runs_the_real_conductor_context_resolver(monkeypatch):
    from jasper.active_speaker import preflight_live
    from tests.test_preflight import ready_facts
    from tests.crossover_v2_fixtures import _inline_body

    monkeypatch.setattr(preflight_live, "read_preflight_facts", lambda plan, **kw: ready_facts(plan))
    topo = _topology(HIFIBERRY_DAC8X.id, 8, card_id="DAC8")
    _patch_topology(monkeypatch, topo)
    # The subject is the CONTEXT resolver, so the mic is named rather than
    # probed: no machine running this suite has one plugged in.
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
    """With no saved level on the box, the context resolves every driver's cap
    from the declarations alone: a run finds its own fader (ADR-0403 §4-§5)."""
    topology = _topology(HIFIBERRY_DAC8X.id, 8)
    monkeypatch.setenv(ACTIVE_PLAYBACK_DEVICE_ENV, "hw:Lab")

    context = v2ctx.resolve_conductor_context(_status(), topology=topology)

    assert set(context.driver_caps_dbfs) == {"woofer", "tweeter"}


def _open_with_real_readers(monkeypatch, topology, view, status):
    monkeypatch.setattr(excitation_safety_plan_mod, "resolve_driver_excitation_ceilings", _REAL_RESOLVE_CEILINGS)
    monkeypatch.setattr(excitation_safety_plan_mod, "effective_sweep_duration_limit_s", _REAL_SWEEP_DURATION_LIMIT)
    monkeypatch.setattr(design_draft, "load_design_draft",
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
    # The session reads min(declared, the code's 4 s): 2 s and 6 s are read as 2 and 4.
    ({"sweeps": (2.0, 6.0)}, "tweeter", "sweep_duration_limit", "s", 2.0, 4.0),
    ({"sweeps": (6.0, 2.0)}, "tweeter", "sweep_duration_limit", "s", 4.0, 2.0),
])
def test_a_role_whose_outputs_differ_in_a_protection_number_opens_no_session(
    monkeypatch, declared, role, number, unit, left, right,
):
    """ADR-0477: either side the stricter, the session refuses with the number each output gives it."""
    with pytest.raises(CrossoverV2Refused) as refused:
        _open_with_real_readers(monkeypatch, *stereo_declaration(**declared))

    assert refused.value.code == "driver_protection_invalid"
    assert refused.value.evidence == {"role": role, "number": number, "unit": unit,
                                      "outputs": {f"left:{role}": left, f"right:{role}": right}}


def test_outputs_whose_typed_limits_differ_but_read_the_same_open_as_equal_ones(monkeypatch):
    """6 s and 8 s are both read as the code's 4 s: the context is the one equal outputs make."""
    unequal = _open_with_real_readers(monkeypatch, *stereo_declaration(sweeps=(6.0, 8.0)))
    equal = _open_with_real_readers(monkeypatch, *stereo_declaration())

    assert unequal.driver_sweep_duration_limits_s == {"woofer": 6.0, "tweeter": 4.0}
    assert replace(unequal, safety_profile={}) == replace(equal, safety_profile={})


def test_every_output_of_a_role_is_judged_not_the_first_and_last_alone(monkeypatch):
    status = _status()
    status["targets"]["drivers"] += [{"role": "tweeter", "target_id": f"{side}:tweeter",
                                      "target_fingerprint": f"fp-{side}"} for side in ("a", "b")]
    monkeypatch.setattr(design_draft, "load_design_draft", lambda **kw: _stub_draft(status["targets"]["drivers"]))
    monkeypatch.setattr(excitation_safety_plan_mod, "resolve_driver_excitation_ceilings",
                        lambda safety_profile, fingerprint, **kw: (FrequencyBand(20.0, 20000.0),
                                                                    -40.0 if fingerprint == "fp-a" else -30.0))
    monkeypatch.setenv(ACTIVE_PLAYBACK_DEVICE_ENV, "hw:Lab")

    with pytest.raises(CrossoverV2Refused) as refused:
        v2ctx.resolve_conductor_context(status, topology=_topology(HIFIBERRY_DAC8X.id, 8))

    assert refused.value.evidence["outputs"] == {"fp-tweeter": -30.0, "a:tweeter": -40.0, "b:tweeter": -30.0}


def test_the_session_map_of_a_two_sided_speaker_admits_a_whole_speaker_take(monkeypatch, tmp_path):
    """ADR-0478: the map this function makes (one entry per role) and the play-time
    admission of a take that plays the whole speaker meet; each output is judged."""
    monkeypatch.setattr(commission_wiring, "resolve_capture_preset", _REAL_RESOLVE_PRESET)
    topology, view, status = stereo_declaration()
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
