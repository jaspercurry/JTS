# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Measurement refusals reach the wizard before capture starts."""

from __future__ import annotations

from jasper.output import topology_store as output_topology_mod
from jasper.active_speaker import refusals as active_speaker_refusals
from jasper.active_speaker.capture.failures import classify_program_failure
from jasper.web import correction_crossover_v2_evidence as v2evidence
from jasper.web import correction_crossover_v2_state as v2state

from tests.crossover_v2_fixtures import _inline_body

import re
from types import SimpleNamespace
from typing import Any

import pytest

from jasper.active_speaker.refusals import (
    REASON_PROGRAM_PLAN_SHAPE_INVALID,
    REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID,
    REASON_PROGRAM_UNPLAYABLE,
    REASON_PROTECTION_NOT_SEPARABLE,
    REASON_PROTECTION_SWEEP_TOO_LOW,
    REASON_REGISTRY,
    REASON_SPL_CEILING_EXCEEDED,
)
from jasper.active_speaker.plan.vocabulary import CrossoverV2FlowError
from jasper.active_speaker.capture.program_transaction import StimulusCaptureStopped
from jasper.active_speaker.declaration.driver_safety import compute_driver_safety_profile
from jasper.active_speaker.capture.admission import (
    ProgramAdmission,
    ProgramAdmissionError,
    ProgramAdmissionRefusal,
)
from jasper.active_speaker.capture.playback import ProgramPlaybackError, ProgramPlaybackRefused
from jasper.audio_measurement.stimulus.playback import PlaybackObservation
from jasper.active_speaker.plan import speaker_inputs as v2ctx
from jasper.web import correction_crossover_v2 as v2host
from jasper.web.correction_runtime import refusal_envelope

def _admission(*refusals: ProgramAdmissionRefusal) -> ProgramAdmission:
    return ProgramAdmission(
        stimulus_id="prog-1",
        phase="check",
        session_volume_db=-20.0,
        segments=(),
        channels=(),
        refusals=refusals,
    )


def _refused(*refusals: ProgramAdmissionRefusal) -> ProgramPlaybackRefused:
    return ProgramPlaybackRefused(_admission(*refusals))


def _assert_household_copy(code: str, field: str, text: str) -> None:
    """One rendered string must be prose a household can read, never a slug."""

    where = f"{code}.{field}"
    assert text != code, f"{where} is the bare code"
    assert code not in text, f"{where} leaks its own code into its copy"
    # A bare snake_case token is an internal identifier.
    leaked = re.findall(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", text)
    assert not leaked, f"{where} carries internal identifiers: {leaked}"
    assert text[0].isupper(), f"{where} does not start a sentence"


def test_every_reason_renders_household_copy_never_a_bare_code():
    assert REASON_REGISTRY, "the registry must not be empty"
    for code, spec in REASON_REGISTRY.items():
        assert spec.message, f"{code} renders no household copy"
        _assert_household_copy(code, "message", spec.message)
        if spec.next_action is None:
            continue
        action = spec.next_action
        # The label is household copy; the href must stay on the speaker's own pages.
        assert set(action) >= {"id", "label", "href"}, f"{code} action is incomplete"
        _assert_household_copy(code, "next_action.label", str(action["label"]))
        assert str(action["id"]), f"{code} action has no id"
        href = str(action["href"])
        assert href.startswith("/"), f"{code} action href is not a local path: {href}"
        assert "//" not in href, f"{code} action href is not same-origin: {href}"


@pytest.mark.parametrize("code", [REASON_PROGRAM_PLAN_SHAPE_INVALID])
def test_reasons_that_name_a_page_action_carry_one(code):
    assert REASON_REGISTRY[code].next_action is not None


def test_program_refusal_reaches_the_wizard_as_copy_not_a_slug():
    """``str(exc)`` holds raw enum values, and the wizard shows what this mapper returns."""

    exc = _refused(ProgramAdmissionRefusal.MEASUREMENT_INPUTS_INVALID)
    assert str(exc) == "program re-admission refused: program_measurement_inputs_invalid"

    message = refusal_envelope(exc)["error"]
    assert message == REASON_REGISTRY[REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID].message
    assert "program_measurement_inputs_invalid" not in message
    assert "re-admission" not in message


@pytest.mark.parametrize(
    "exc, expected_code",
    [
        (
            _refused(ProgramAdmissionRefusal.MEASUREMENT_INPUTS_INVALID),
            REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID,
        ),
        (
            _refused(ProgramAdmissionRefusal.CHANNEL_PEAK_OVER_CAP),
            "program_admission_refused",
        ),
        (ProgramPlaybackError("no current DSP config to restore"), REASON_PROGRAM_UNPLAYABLE),
        (ProgramAdmissionError("program must be an ExcitationProgram"), REASON_PROGRAM_UNPLAYABLE),
        (CrossoverV2FlowError("cloud_measure_positions must be 6..12, got 14"), REASON_PROGRAM_UNPLAYABLE),
    ],
)
def test_whole_program_family_is_mapped_at_the_wizard_boundary(exc, expected_code):
    """The session runner classifies this whole family. A member that is not mapped here leaks
    its programmer string."""

    assert refusal_envelope(exc)["code"] == expected_code
    assert expected_code in REASON_REGISTRY


def test_non_program_exceptions_still_fall_through_unchanged():
    assert refusal_envelope(ValueError("device mismatch"))["error"] == "device mismatch"


def test_classifier_preserves_refusal_identity_and_slugs():
    profile = classify_program_failure(
        _refused(ProgramAdmissionRefusal.MEASUREMENT_INPUTS_INVALID)
    )
    assert profile == (
        REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID, ("program_measurement_inputs_invalid",)
    )

    over_cap = classify_program_failure(
        _refused(ProgramAdmissionRefusal.CHANNEL_PEAK_OVER_CAP)
    )
    assert over_cap == (
        "program_admission_refused", ("program_channel_peak_over_cap",)
    )

    # A mixed refusal keeps the screen that the household can act on; every slug still goes out.
    mixed = classify_program_failure(_refused(
        ProgramAdmissionRefusal.CHANNEL_PEAK_OVER_CAP,
        ProgramAdmissionRefusal.MEASUREMENT_INPUTS_INVALID,
    ))
    assert mixed[0] == REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID
    assert set(mixed[1]) == {
        "program_channel_peak_over_cap", "program_measurement_inputs_invalid",
    }


def test_classifier_returns_none_outside_the_program_family():
    """The capture mapper's fall-through depends on "not mine" being distinct from
    program_unplayable."""

    assert classify_program_failure(ValueError("device mismatch")) is None
    assert classify_program_failure(TimeoutError("read timed out")) is None


def test_classifier_gives_a_wired_spl_ceiling_trip_its_own_code():
    """An SPL ceiling trip stops a take, not an admission, so it is outside the program family.
    The household can act on it (wait for quiet), so it must not become internal_error."""
    ceiling_trip = StimulusCaptureStopped(
        "spl_ceiling_exceeded", "measured above ceiling", PlaybackObservation(),
    )
    assert classify_program_failure(ceiling_trip) == (
        REASON_SPL_CEILING_EXCEEDED, (),
    )

    other_stop = StimulusCaptureStopped(
        "wired_capture_failed", "mic vanished", PlaybackObservation(),
    )
    assert classify_program_failure(other_stop) is None


def test_classifier_preserves_typed_conditioning_slug():
    from jasper.audio_measurement.program_analysis.model import ConfiguredPathConditioningError
    from jasper.audio_measurement.program_analysis.model import (
        ILL_CONDITIONED_PROTECTION_DEEMBEDDING,
    )

    exc = ConfiguredPathConditioningError("P below -12 dB for tweeter")
    # Not program_unplayable: the program played, and the offline math refused the evidence.
    assert classify_program_failure(exc) == (
        REASON_PROTECTION_NOT_SEPARABLE, (ILL_CONDITIONED_PROTECTION_DEEMBEDDING,),
    )
    assert REASON_PROTECTION_NOT_SEPARABLE != REASON_PROGRAM_UNPLAYABLE


def test_the_two_conditioning_branches_name_two_different_levers():
    """A refusal must not send the household to a dead control (#1820)."""
    from jasper.audio_measurement.program_analysis.model import ConfiguredPathConditioningError
    from jasper.audio_measurement.program_analysis.model import (
        ILL_CONDITIONED_PROTECTION_DEEMBEDDING,
    )

    ratio = ConfiguredPathConditioningError("C/P above +12 dB for tweeter")
    floor = ConfiguredPathConditioningError(
        "P below -12 dB for tweeter", protection_floor=True,
    )
    ratio_code, ratio_slugs = classify_program_failure(ratio)
    floor_code, floor_slugs = classify_program_failure(floor)
    assert ratio_code == REASON_PROTECTION_NOT_SEPARABLE
    assert floor_code == REASON_PROTECTION_SWEEP_TOO_LOW
    assert ratio_slugs == floor_slugs == (ILL_CONDITIONED_PROTECTION_DEEMBEDDING,)

    ratio_copy = REASON_REGISTRY[ratio_code].message
    floor_copy = REASON_REGISTRY[floor_code].message
    # The lever that cannot move the floor must not appear on its screen.
    assert "crossover frequency" in ratio_copy and "protection" in floor_copy
    assert "crossover frequency" not in floor_copy


def test_the_flow_reason_code_is_the_admission_slug():
    """Equal codes let ``state["failure"]`` match the journal."""

    assert REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID == (
        ProgramAdmissionRefusal.MEASUREMENT_INPUTS_INVALID.value
    )


def _profile(topology, *, saved_at: str = "2026-07-28T12:00:00Z"):
    from tests.active_speaker.declaration.test_active_speaker_driver_safety import _manual_settings

    return compute_driver_safety_profile(
        topology,
        manual_settings=_manual_settings(),
        driver_research=None,
    )


@pytest.fixture()
def session_open(monkeypatch, tmp_path):
    """Drive the REAL session-open path with real driver-safety evaluation."""
    from jasper.active_speaker.run import preflight_facts
    from tests.active_speaker.run.test_preflight import ready_facts
    monkeypatch.setattr(v2state, "_state_path", lambda: tmp_path / "v2_state.json")
    monkeypatch.setattr(preflight_facts, "read_preflight_facts", lambda plan, **kw: ready_facts(plan))
    from jasper.active_speaker.declaration import (
        commission_preset, draft as design_draft,
    )
    from tests.active_speaker_fixtures import epique_preset, mono_output_topology

    topology = mono_output_topology(card_id="DAC8")
    monkeypatch.setattr(
        output_topology_mod, "load_output_topology", lambda *a, **k: topology
    )
    preset = epique_preset()
    monkeypatch.setattr(
        commission_preset, "resolve_commission_preset", lambda topo, preview: preset
    )
    monkeypatch.setattr(v2ctx, "ensure_crossover_preview_ready", lambda design_draft=None: None)

    calls: dict[str, list[Any]] = {"evidence_store": [], "open_capture": []}

    def _evidence_store(topo):
        calls["evidence_store"].append(topo)
        return SimpleNamespace(publish_json_artifact=lambda *a: None), "sess-fake"

    def _open_capture(*args, **kwargs):
        calls["open_capture"].append(args)
        raise AssertionError(
            "a refused pre-flight must never reach the wired session mint"
        )

    monkeypatch.setattr(v2evidence, "open_v2_evidence_store", _evidence_store)
    monkeypatch.setattr(v2host, "_mint_wired_session", _open_capture)

    def _install(profile) -> None:
        monkeypatch.setattr(
            design_draft,
            "load_design_draft",
            lambda **kw: {"driver_safety_profile": profile},
        )

    from jasper.active_speaker.declaration.driver_targets import active_driver_targets

    # The same target fingerprints that ``compute_driver_safety_profile`` stores, so the confirmed
    # case does not refuse on an invented one.
    status = {
        "active": True,
        "setup": {"status": "ready"},
        "targets": {"drivers": [
            {
                "role": str(target["role"]),
                "target_fingerprint": str(target["target_fingerprint"]),
            }
            for target in active_driver_targets(topology)
        ]},
    }
    return SimpleNamespace(
        topology=topology, status=status, install=_install, calls=calls,
    )


@pytest.mark.parametrize("setup_status", ["ready", "blocked"])
def test_a_freshly_edited_and_saved_profile_still_mints_a_session(session_open, setup_status):
    from tests.active_speaker.declaration.test_active_speaker_driver_safety import _manual_settings

    env = session_open
    env.status["setup"]["status"] = setup_status
    before = _profile(env.topology)

    edited = _manual_settings()
    edited["drivers"][1]["measurement_band_hz"] = [5000.0, 19000.0]
    profile = compute_driver_safety_profile(
        env.topology,
        manual_settings=edited,
        driver_research=None,
    )
    assert profile["targets"] != before["targets"]
    assert profile["issues"] == []
    env.install(profile)

    prepared = v2host.prepare_v2_session(
        _inline_body(), status=env.status, camilla_factory=None
    )
    assert prepared.label == v2host.V2_CAPTURE_KIND_SESSION
    assert env.calls["evidence_store"] != []


def test_graph_refusal_retains_its_classifier_code():
    from jasper.active_speaker.declaration.driver_fields import MeasurementGraphRefused

    exc = MeasurementGraphRefused("measurement_candidate_speaker_mismatch", "candidate-1")
    assert classify_program_failure(exc) == (exc.reason, ())


@pytest.mark.parametrize("missing", ["level_duration_limits", "measurement_band_hz", "hard_excitation_band_hz", "recommended_highpass_hz"])
def test_missing_measurement_inputs_refuse_before_capture(session_open, missing):
    from tests.active_speaker.declaration.test_active_speaker_driver_safety import _manual_settings

    env = session_open
    manual = _manual_settings()
    manual["drivers"][1].pop(missing)
    if missing == "recommended_highpass_hz":
        manual["drivers"][1].pop("recommended_highpass_slope_db_per_octave")
    profile = compute_driver_safety_profile(env.topology, manual, None)
    env.install(profile)
    with pytest.raises(active_speaker_refusals.CrossoverV2Refused) as refused:
        v2host.prepare_v2_session(_inline_body(), status=env.status, camilla_factory=None)
    assert refused.value.code == REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID
    assert env.calls["evidence_store"] == []
    assert env.calls["open_capture"] == []
