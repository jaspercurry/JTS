# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Driver and summed playback must prove the fader before any audio."""

from __future__ import annotations

from jasper.web import correction_crossover_v2_evidence as v2evidence
from jasper.web import correction_crossover_v2_volume as v2volume

import asyncio
import hashlib
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from jasper.active_speaker.capture.play_context import CaptureProvenance, volume_fields_agree
from jasper.active_speaker.plan.phases import PHASE_CHECK, PHASE_VERIFY
from jasper.active_speaker.refusals import REASON_MEASUREMENT_VOLUME_DRIFT, REASON_REGISTRY
from tests.conftest import owner_door
from jasper.active_speaker.capture.fader_hold import MeasurementFaderDrift, hold_fader_at
from jasper.camilla.volume_latch import READBACK_TOLERANCE_DB, fader_matches
from jasper.audio_measurement.stimulus.frequency_band import FrequencyBand
from jasper.audio_measurement.stimulus.program import RoleBand, build_check_program, build_verify_program
from jasper.active_speaker.capture.failures import classify_program_failure

from tests._log_events import event_field_maps, event_fields, event_records

LATCH_LOGGER = "jasper.active_speaker.capture.fader_hold"

#: From a real session: the plan declared one level and the fader sat 8.712 dB below it.
DECLARED_DB = -12.5
HOUSEHOLD_DB = -21.212124


@pytest.mark.parametrize(
    ("observed", "agrees"),
    [
        (DECLARED_DB, True),
        # Two live reads can differ at the microdB level.
        (DECLARED_DB + 1e-6, True),
        (DECLARED_DB - 0.8 * READBACK_TOLERANCE_DB, True),
        (DECLARED_DB - 2 * READBACK_TOLERANCE_DB, False),
        (HOUSEHOLD_DB, False),
        (None, False),
        (True, False),  # a bool is not a reading
        ("-12.5", False),
        (float("nan"), False),
        (float("-inf"), False),
    ],
)
def test_fader_matches_is_the_one_agreement_test(observed, agrees):
    """"Could not read" must never count as "matches"."""
    assert fader_matches(observed, DECLARED_DB) is agrees


def _fader(*, value: Any, sticks: bool = True) -> Any:
    state: dict[str, Any] = {"value": value, "writes": [], "reads": 0}

    async def get_db() -> Any:
        state["reads"] += 1
        return state["value"]

    async def set_db(db: float) -> bool:
        state["writes"].append(float(db))
        if sticks:
            state["value"] = float(db)
        return True

    return SimpleNamespace(get=get_db, set=set_db, state=state)


def test_an_undrifted_fader_costs_one_read_and_no_write():
    fader = _fader(value=DECLARED_DB)
    proven = asyncio.run(hold_fader_at(DECLARED_DB, fader.get, context="check"))
    assert proven == DECLARED_DB
    assert fader.state["writes"] == []
    assert fader.state["reads"] == 1


def test_a_drifted_fader_is_disclosed_and_then_refused_without_a_write(caplog):
    fader = _fader(value=HOUSEHOLD_DB)
    with caplog.at_level(logging.WARNING, logger=LATCH_LOGGER):
        with pytest.raises(MeasurementFaderDrift):
            asyncio.run(
                hold_fader_at(DECLARED_DB, fader.get, context="capture:check")
            )
    assert fader.state["writes"] == []
    assert fader.state["value"] == HOUSEHOLD_DB
    (fields,) = event_field_maps(
        caplog, "active_speaker.measurement_fader_drift", result="disagreed"
    )
    assert fields["observed_db"] == f"{HOUSEHOLD_DB:.6f}"
    assert fields["expected_db"] == f"{DECLARED_DB:.6f}"


@pytest.mark.parametrize(
    ("value", "why", "observed"),
    [
        # Something else holds the fader, and JTS does not fight for it.
        (HOUSEHOLD_DB, "held elsewhere", HOUSEHOLD_DB),
        # An unreadable level is not proven either.
        (None, "unreadable", None),
    ],
)
def test_an_unprovable_fader_refuses_rather_than_returning(value, why, observed):
    fader = _fader(value=value)
    with pytest.raises(MeasurementFaderDrift) as raised:
        asyncio.run(
            hold_fader_at(DECLARED_DB, fader.get, context="capture:check")
        )
    assert fader.state["writes"] == []
    assert raised.value.expected_db == DECLARED_DB
    assert raised.value.context == "capture:check"
    assert raised.value.observed_db == observed, why
    assert f"{DECLARED_DB:.6f}" in str(raised.value)
    if observed is None:
        assert "unreadable" in str(raised.value)
    else:
        assert f"{observed:.6f}" in str(raised.value)
        assert "unreadable" not in str(raised.value)


def _refusal_fields(caplog, fader) -> dict[str, str]:
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=LATCH_LOGGER):
        with pytest.raises(MeasurementFaderDrift):
            asyncio.run(hold_fader_at(DECLARED_DB, fader.get))
    return event_fields(caplog, "active_speaker.measurement_fader_drift")


def test_an_empty_observed_db_means_unreadable_and_nothing_else(caplog):
    wrong = _refusal_fields(caplog, _fader(value=HOUSEHOLD_DB))
    unreadable = _refusal_fields(caplog, _fader(value=None))

    assert unreadable["observed_db"] == ""
    assert wrong["observed_db"] == f"{HOUSEHOLD_DB:.6f}"


def test_a_transiently_unreadable_fader_is_proven_by_the_re_read_not_refused():
    answers: list[Any] = [None, DECLARED_DB]

    async def get_db() -> Any:
        return answers.pop(0)

    assert asyncio.run(hold_fader_at(DECLARED_DB, get_db)) == DECLARED_DB
    assert answers == [], "both reads must be taken, and only two"


def test_a_wedged_fader_read_refuses_instead_of_raising_its_own_error():
    """``camilla_fader_reader`` wraps ``CamillaUnavailable`` as ``RuntimeError``."""

    async def boom() -> float:
        raise RuntimeError("CamillaDSP is unavailable")

    with pytest.raises(MeasurementFaderDrift):
        asyncio.run(hold_fader_at(DECLARED_DB, boom))


def test_the_drift_refusal_is_classified_as_its_own_reason():
    """Not ``program_unplayable``: the program was fine, the speaker's level was not (#1820)."""
    from jasper.active_speaker.refusals import REASON_PROGRAM_UNPLAYABLE

    classified = classify_program_failure(
        MeasurementFaderDrift(
            expected_db=DECLARED_DB, observed_db=HOUSEHOLD_DB, context="capture:check"
        )
    )
    assert classified == (REASON_MEASUREMENT_VOLUME_DRIFT, ())
    assert REASON_MEASUREMENT_VOLUME_DRIFT != REASON_PROGRAM_UNPLAYABLE


def test_the_drift_reason_is_terminal_and_not_retried_around():
    """The level was already read twice; another try only reads the same fader again."""
    from jasper.active_speaker.refusals import TEMPLATE_HARD_STOP

    spec = REASON_REGISTRY[REASON_MEASUREMENT_VOLUME_DRIFT]
    assert spec.template == TEMPLATE_HARD_STOP
    assert spec.retry_budget == 0
    assert REASON_MEASUREMENT_VOLUME_DRIFT not in spec.message


def test_the_drift_copy_names_the_observation_and_never_a_cause():
    """An unreadable fader gets this copy too, so it must not say that the volume changed."""
    message = REASON_REGISTRY[REASON_MEASUREMENT_VOLUME_DRIFT].message
    assert "could not confirm" in message
    for cause in ("changed the volume", "moved while", "something else"):
        assert cause not in message, cause


def _provenance(main: Any, session: Any) -> CaptureProvenance:
    return CaptureProvenance(
        graph_kind="tuning_measurement", main_volume_db=main, session_volume_db=session,
    )


def test_the_campaign_s_own_two_fields_are_caught():
    assert volume_fields_agree(_provenance(HOUSEHOLD_DB, DECLARED_DB)) is False
    assert volume_fields_agree(_provenance(DECLARED_DB, DECLARED_DB)) is True


def test_a_record_that_declares_a_volume_it_could_not_read_disagrees():
    assert volume_fields_agree(_provenance(None, DECLARED_DB)) is False


def test_no_declared_volume_is_not_a_disagreement():
    assert volume_fields_agree(_provenance(HOUSEHOLD_DB, None)) is True


def test_the_tripwire_and_the_refusal_share_one_tolerance():
    """The same constant that ``SessionVolumePlan.open`` confirms the volume under."""
    just_inside = DECLARED_DB + 0.8 * READBACK_TOLERANCE_DB
    just_outside = DECLARED_DB + 2 * READBACK_TOLERANCE_DB
    assert volume_fields_agree(_provenance(just_inside, DECLARED_DB)) is True
    assert volume_fields_agree(_provenance(just_outside, DECLARED_DB)) is False

    inside = _fader(value=just_inside)
    assert asyncio.run(hold_fader_at(DECLARED_DB, inside.get)) == just_inside
    assert inside.state["writes"] == []

    outside = _fader(value=just_outside)
    with pytest.raises(MeasurementFaderDrift):
        asyncio.run(hold_fader_at(DECLARED_DB, outside.get))


def _open_plan(tmp_path, *, at_db: float = DECLARED_DB):
    from jasper.active_speaker.capture.session_volume import (
        SessionVolumeOpenResult,
        SessionVolumePlan,
    )

    fader = _fader(value=HOUSEHOLD_DB)
    plan = SessionVolumePlan(state_path=tmp_path / "session_volume.json")
    opened = asyncio.run(plan.open(at_db, owner_door(fader.set, fader.get)))
    assert opened is SessionVolumeOpenResult.OPENED
    fader.state["writes"].clear()
    return plan, fader


def test_the_plan_holds_its_own_declared_volume(tmp_path):
    plan, fader = _open_plan(tmp_path)
    fader.state["value"] = DECLARED_DB + 0.8 * READBACK_TOLERANCE_DB
    assert asyncio.run(
        plan.hold_measurement_volume(fader.get, context="capture:check")
    ) == fader.state["value"]
    assert fader.state["writes"] == []


def test_a_drained_plan_still_reports_its_volume_and_must_not_hold_it(tmp_path):
    """Safety: the hold must not put a drained volume back on the fader."""
    plan, fader = _open_plan(tmp_path)
    # The setter reports success but nothing moves. The level is not the original and not the
    # emergency floor, so the plan latches unresolved.
    stuck = _fader(value=-5.0, sticks=False)
    asyncio.run(plan.close(owner_door(stuck.set, stuck.get)))
    assert plan.needs_recovery
    assert plan.measurement_volume_db == DECLARED_DB  # the field still says it

    after = _fader(value=HOUSEHOLD_DB)
    assert asyncio.run(
        plan.hold_measurement_volume(after.get)
    ) is None
    assert after.state["writes"] == []


def test_a_restored_plan_holds_nothing(tmp_path):
    plan, fader = _open_plan(tmp_path)
    asyncio.run(plan.close(owner_door(fader.set, fader.get)))
    fader.state["writes"].clear()
    assert asyncio.run(plan.hold_measurement_volume(fader.get)) is None
    assert fader.state["writes"] == []


def test_a_stale_session_past_its_ceiling_holds_nothing(tmp_path):
    """The ceiling is there so that an abandoned session cannot keep the speaker at measurement
    volume; the hold must not defeat it."""
    from jasper.active_speaker.capture.session_volume import (
        SessionVolumeOpenResult,
        SessionVolumePlan,
    )

    now = [1000.0]
    fader = _fader(value=HOUSEHOLD_DB)
    plan = SessionVolumePlan(
        state_path=tmp_path / "session_volume.json",
        wall_clock_ceiling_s=10.0,
        clock=lambda: now[0],
    )
    assert asyncio.run(
        plan.open(DECLARED_DB, owner_door(fader.set, fader.get))
    ) is SessionVolumeOpenResult.OPENED
    fader.state["value"] = HOUSEHOLD_DB
    fader.state["writes"].clear()

    now[0] = 1000.0 + 11.0  # past the ceiling
    assert plan.stale_active()
    assert asyncio.run(plan.hold_measurement_volume(fader.get)) is None
    assert fader.state["writes"] == []


def test_a_drain_that_confirmed_but_could_not_persist_still_holds_nothing(
    tmp_path, caplog
):
    from jasper.active_speaker.capture import session_volume as plan_mod

    plan, fader = _open_plan(tmp_path)

    # This fader takes only the emergency floor, never the original level.
    floor = plan_mod.EMERGENCY_MEASUREMENT_VOLUME_DB
    drain = _fader(value=-5.0)

    async def set_only_the_floor(db: float) -> bool:
        drain.state["writes"].append(float(db))
        if float(db) == float(floor):
            drain.state["value"] = float(db)
        return True

    def boom(payload):
        raise OSError("read-only file system")

    with caplog.at_level(logging.CRITICAL, logger="jasper.active_speaker"
                         ".session_volume_plan"):
        monkey = plan._persist
        plan._persist = boom  # the marker write fails after the fader is set
        try:
            result = asyncio.run(plan.close(owner_door(set_only_the_floor, drain.get)))
        finally:
            plan._persist = monkey

    assert result is plan_mod.SessionVolumeRestoreResult.EMERGENCY_ATTENUATED
    assert drain.state["value"] == float(floor)
    assert event_records(caplog, "correction.session_volume_persist_failed")

    # The plan owns nothing now, so no hold can put the declared volume back.
    after = _fader(value=float(floor))
    assert asyncio.run(plan.hold_measurement_volume(after.get)) is None
    assert after.state["writes"] == []
    assert after.state["value"] == float(floor)
    with pytest.raises(plan_mod.SessionVolumePlanError):
        plan.assert_ready()


def test_the_hold_serializes_against_a_concurrent_drain(tmp_path):
    plan, fader = _open_plan(tmp_path)
    fader.state["value"] = HOUSEHOLD_DB

    async def scenario() -> None:
        async with plan._restore_lock:  # stands for a live drain
            held = asyncio.ensure_future(
                plan.hold_measurement_volume(fader.get)
            )
            await asyncio.sleep(0)
            assert not held.done(), "the hold must wait on the drain's lock"
            # What the drain does, without a second acquisition of the lock.
            plan._clear_resolved()
        assert await held is None

    asyncio.run(scenario())
    assert fader.state["writes"] == []
    assert fader.state["value"] == HOUSEHOLD_DB


class _StubCam:
    def __init__(self, *, volume_db: float) -> None:
        self.volume_db = volume_db
        self.volume_writes: list[float] = []
        self.locked = False

    async def get_volume_db(self, *, best_effort: bool = False) -> float:
        assert self.locked
        return self.volume_db

    async def set_volume_db(self, db: float, *, best_effort: bool = False) -> bool:
        self.volume_writes.append(float(db))
        self.volume_db = float(db)
        return True

    async def get_config_file_path(self, *, best_effort: bool = False) -> str:
        return "/var/lib/camilladsp/configs/active_speaker_applied.yml"

    async def get_active_config_raw(self, *, best_effort: bool = False) -> str:
        return "devices: {samplerate: 48000}\n"

    async def normalize_config_raw(self, text, *, best_effort=False):
        return text


class _Window:
    def __init__(self, cam):
        self.cam = cam

    async def __aenter__(self) -> "_Window":
        self.cam.locked = True
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        self.cam.locked = False
        return False


class _Plan:
    def __init__(
        self,
        measurement_volume_db: float | None = DECLARED_DB,
        *,
        ready: bool = True,
    ) -> None:
        self.measurement_volume_db = measurement_volume_db
        self._ready = ready

    def assert_ready(self, now: Any = None) -> None:
        if not self._ready:
            from jasper.active_speaker.capture.session_volume import SessionVolumePlanError

            raise SessionVolumePlanError(
                "a measurement volume is durably active but was not opened in "
                "this process (crash/restart); recover it and open a fresh "
                "session first"
            )

    async def hold_measurement_volume(
        self, get_main_volume_db, *, context: str = "",
    ) -> float | None:
        if not self._ready or self.measurement_volume_db is None:
            return None
        return await hold_fader_at(
            self.measurement_volume_db, get_main_volume_db, context=context,
        )


def _program(phase: str) -> Any:
    if phase == PHASE_VERIFY:
        return build_verify_program(2000.0, sweep_s=0.3)
    return build_check_program(
        [
            RoleBand("woofer", 0, FrequencyBand(150.0, 6000.0)),
            RoleBand("tweeter", 1, FrequencyBand(300.0, 20000.0)),
        ],
        ambient_s=0.5,
        pilot_duration_s=0.3,
    )


@pytest.fixture(autouse=True)
def _reset_volume_plan():
    yield
    v2volume.set_volume_plan_for_tests(None)


def _drive(
    monkeypatch, tmp_path, *, phase: str, cam: _StubCam, plan: Any,
    played: list[str] | None = None,
    on_emit: Any = None,
) -> list[str]:
    from jasper.camilla import apply as dsp_apply
    from jasper.active_speaker.tune import compile as measurement_emit
    from jasper.active_speaker.capture import (
        admission as program_admission, playback as program_playback,
    )
    from jasper.active_speaker.capture import door
    from jasper.active_speaker.plan.spec import MeasureSpec
    from jasper.audio_measurement.stimulus import program as program_mod

    if played is None:
        played = []

    async def emit(wav, wav_path, *, timeout_s):
        assert cam.locked
        played.append(phase)
        if on_emit is not None:
            on_emit()
        return SimpleNamespace(ok=True)

    monkeypatch.setattr(program_playback, "verified_program_aplay", emit)
    monkeypatch.setattr(measurement_emit, "measurement_graph_evidence", lambda **kw: {})
    monkeypatch.setattr(dsp_apply, "dsp_writer_lock", lambda *a, **kw: _Window(cam))
    monkeypatch.setattr(program_mod, "write_program_wav", lambda path, program: open(path, "wb").close())
    for name in ("readmit_program_from_wav", "readmit_summed_program_from_wav"):
        monkeypatch.setattr(
            program_admission, name,
            lambda *a, **kw: SimpleNamespace(allowed=True, refusals=()),
        )
    monkeypatch.setattr(
        door, "bind_measurement_graph",
        lambda *a, **kw: SimpleNamespace(
            installed_graph_yaml=lambda: "devices: {samplerate: 48000}\n",
            level_reference_yaml="devices: {samplerate: 48000}\n",
        ),
    )
    v2volume.set_volume_plan_for_tests(plan)
    playback = v2evidence.bind_production_play(
        camilla_factory=lambda: cam,
        evidence_store=SimpleNamespace(
            bundle_dir=tmp_path,
            identify_artifact=lambda rel: SimpleNamespace(fingerprint="f", sha256=hashlib.sha256(b"").hexdigest()),
        ),
        capture_session_id="drift_probe",
        topology=object(), preset=object(),
        role_channels={"woofer": 0, "tweeter": 1},
        playback_device="hw:Test", safety_profile={}, role_targets={}, roles=(),
        protection_sections_by_role={},
        program_for_spec=lambda spec, level: _program(spec.program_phase),
    )

    async def run():
        prepared = await playback.compose(spec=MeasureSpec(
            kind="verify" if phase == PHASE_VERIFY else "candidate",
            graph_scope="candidate" if phase == PHASE_VERIFY else "drivers",
            candidate_id="baseline" if phase == PHASE_VERIFY else "",
            program_phase=phase,
        ), level_db=DECLARED_DB)
        await program_playback.play_program(
            prepared.program, session_volume_plan=plan, **prepared.seams,
        )

    asyncio.run(run())
    return played


@pytest.mark.parametrize("phase", [PHASE_CHECK, PHASE_VERIFY])
def test_the_two_capture_paths_share_one_fader_hold(
    monkeypatch, tmp_path, phase, caplog
):
    """The stubs assert that the writer lock is held."""
    cam = _StubCam(volume_db=DECLARED_DB)
    with caplog.at_level(logging.INFO, logger=LATCH_LOGGER):
        played = _drive(monkeypatch, tmp_path, phase=phase, cam=cam, plan=_Plan())

    assert played, "the capture must still play once the fader is proven"
    assert cam.volume_writes == []
    (fields,) = event_field_maps(
        caplog, "active_speaker.measurement_fader_drift", result="held"
    )
    assert fields["context"] == f"capture:{phase}"


@pytest.mark.parametrize("phase", [PHASE_CHECK, PHASE_VERIFY])
def test_a_drifted_fader_refuses_the_capture_before_any_audio(
    monkeypatch, tmp_path, phase
):
    played: list[str] = []
    cam = _StubCam(volume_db=HOUSEHOLD_DB)
    with pytest.raises(MeasurementFaderDrift):
        _drive(
            monkeypatch, tmp_path, phase=phase, cam=cam, plan=_Plan(),
            played=played,
        )
    assert played == [], "the refusal must land BEFORE any audio, not after it"
    assert cam.volume_writes == []
    assert cam.volume_db == HOUSEHOLD_DB


@pytest.mark.parametrize("phase", [PHASE_CHECK, PHASE_VERIFY])
def test_an_undrifted_capture_still_plays(monkeypatch, tmp_path, phase):
    seen_at_emit: list[float] = []
    cam = _StubCam(volume_db=DECLARED_DB)
    played = _drive(
        monkeypatch, tmp_path, phase=phase, cam=cam, plan=_Plan(),
        on_emit=lambda: seen_at_emit.append(cam.volume_db),
    )
    assert played
    assert cam.volume_writes == []
    assert seen_at_emit == [DECLARED_DB]


@pytest.mark.parametrize("phase", [PHASE_CHECK, PHASE_VERIFY])
def test_no_declared_volume_refuses_before_audio(
    monkeypatch, tmp_path, phase,
):
    from jasper.active_speaker.capture.session_volume import (
        SessionVolumePlan, SessionVolumePlanError,
    )

    played: list[str] = []
    cam = _StubCam(volume_db=HOUSEHOLD_DB)
    with pytest.raises(SessionVolumePlanError):
        _drive(
            monkeypatch, tmp_path, phase=phase, cam=cam,
            plan=SessionVolumePlan(), played=played,
        )
    assert played == []
    assert cam.volume_writes == []


#: Louder than the measurement volume: the direction that matters for hearing safety.
LOUD_HOUSEHOLD_DB = -8.0


@pytest.mark.parametrize("phase", [PHASE_CHECK, PHASE_VERIFY])
def test_a_loud_fader_emits_no_audio_and_is_never_written_down(
    monkeypatch, tmp_path, phase
):
    """The direction that matters for hearing safety, at the capture seam."""
    seen_at_emit: list[float] = []
    played: list[str] = []
    cam = _StubCam(volume_db=LOUD_HOUSEHOLD_DB)

    with pytest.raises(MeasurementFaderDrift):
        _drive(
            monkeypatch, tmp_path, phase=phase, cam=cam, plan=_Plan(),
            played=played, on_emit=lambda: seen_at_emit.append(cam.volume_db),
        )

    assert played == [], "no stimulus may be emitted above the declared volume"
    assert seen_at_emit == []
    assert cam.volume_writes == []


@pytest.mark.parametrize("phase", [PHASE_CHECK, PHASE_VERIFY])
def test_a_loud_fader_that_will_not_come_down_emits_nothing(
    monkeypatch, tmp_path, phase
):
    played: list[str] = []
    cam = _StubCam(volume_db=LOUD_HOUSEHOLD_DB)

    with pytest.raises(MeasurementFaderDrift):
        _drive(
            monkeypatch, tmp_path, phase=phase, cam=cam, plan=_Plan(),
            played=played,
        )

    assert played == []
    assert cam.volume_db == LOUD_HOUSEHOLD_DB


@pytest.mark.parametrize("phase", [PHASE_CHECK, PHASE_VERIFY])
def test_an_unready_plan_never_gets_its_fader_raised(monkeypatch, tmp_path, phase):
    from jasper.active_speaker.capture.session_volume import SessionVolumePlanError

    cam = _StubCam(volume_db=HOUSEHOLD_DB)
    played: list[str] = []
    with pytest.raises(SessionVolumePlanError):
        _drive(
            monkeypatch, tmp_path, phase=phase, cam=cam, plan=_Plan(ready=False),
            played=played,
        )
    assert played == []
    assert cam.volume_writes == []
    assert cam.volume_db == HOUSEHOLD_DB


def test_the_in_tolerance_hold_leaves_a_positive_liveness_line(tmp_path, caplog):
    plan, fader = _open_plan(tmp_path)

    with caplog.at_level(logging.INFO, logger=LATCH_LOGGER):
        assert asyncio.run(
            plan.hold_measurement_volume(fader.get, context="capture:check")
        ) == DECLARED_DB

    assert fader.state["writes"] == []
    (fields,) = event_field_maps(
        caplog, "active_speaker.measurement_fader_drift", result="held"
    )
    assert fields["context"] == "capture:check"
