# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations


import asyncio
from tests._async_wait import wait_signalled
from jasper.active_speaker.plan.stimuli import probe_fader_db
from tests.measurement_session_fixtures import (
    SESSION_VOLUME_DB,
    _MINTED_CAPTURE_SESSION_ID,
    _inline_body,
    _open_prepared,
    _session_from_real_open,
    _stage_1,
    _status,
    _topology,
    with_rear_target,
)

from jasper.active_speaker.run import state as run_state


import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from jasper.active_speaker.capture.play_context import CaptureProvenance
from jasper.active_speaker.capture.session_volume import SessionVolumeRestoreResult as Restore
from jasper.active_speaker.declaration import excitation_limits
from jasper.active_speaker.graph import branch_chain
from jasper.active_speaker.tune import bank as tune_bank
from jasper.active_speaker.rounds import setup_steps
from jasper.active_speaker.run import plan_choices
from jasper.active_speaker.plan import speaker_inputs
from jasper.active_speaker.plan.programs import RUNNABLE_PROGRAMS
from tests.active_speaker_fixtures import isolated_candidate_bank as isolated_candidate_bank
from jasper.active_speaker.run import host
from jasper.audio_measurement.stimulus.frequency_band import FrequencyBand

from tests.engine_twin import FakeSeams
from tests.measurement_session_fixtures import (
    _isolated_v2_state as _isolated_v2_state,
    _production_host_seams as _production_host_seams,
)


pytestmark = pytest.mark.usefixtures("a_process_with_a_volume_owner")


def _recorded_write_calls(monkeypatch) -> list[str]:
    calls: list[str] = []
    real_chmod = os.chmod
    real_replace = os.replace

    def recording_chmod(target, mode):
        calls.append("chmod")
        real_chmod(target, mode)

    def recording_replace(source, target):
        calls.append("replace")
        real_replace(source, target)

    monkeypatch.setattr(os, "chmod", recording_chmod)
    monkeypatch.setattr(os, "replace", recording_replace)
    monkeypatch.setattr(os, "fsync", lambda _fd: calls.append("fsync"))
    return calls


def test_a_run_state_write_is_not_fsynced(monkeypatch):
    conductor, _state = _stage_1(monkeypatch)
    calls = _recorded_write_calls(monkeypatch)

    run_state.end(conductor.session_id, None)

    assert calls == ["chmod", "replace"]


@pytest.mark.parametrize(
    "restore, failure, write_failed, expected_state",
    [
        (Restore.EXACT_RESTORED, None, False, "closed"),
        (Restore.EXACT_RESTORED, asyncio.CancelledError, False, "closed"),
        (Restore.EXACT_RESTORED, RuntimeError, False, "closed"),
        (Restore.EMERGENCY_ATTENUATED, None, False, "closed"),
        (Restore.ALREADY_RESOLVED, None, False, "closed"),
        (Restore.FAILED, RuntimeError, False, "open"),
        (Restore.DEFERRED, None, False, "open"),
        (Restore.EXACT_RESTORED, None, True, "open"),
    ],
)
async def test_prepared_run_closes_its_bundle_after_confirmed_cleanup(
    monkeypatch, tmp_path, restore, failure, write_failed, expected_state,
):
    from jasper.active_speaker.takes.bundle import open_bundle
    from jasper.active_speaker.takes.evidence_store import CommissioningEvidenceStore

    info = open_bundle(_topology(), sessions_dir=tmp_path / "sessions")
    bundle = Path(info["bundle_dir"])
    store = CommissioningEvidenceStore.open(bundle, expected_session_id=info["session_id"])
    monkeypatch.setattr(host, "create_evidence_store", lambda topology: store)
    prepared = host.prepare(
        _inline_body(), status=_status(), camilla_factory=None,
    )
    cleanup_started, cleanup_finished = asyncio.Event(), asyncio.Event()
    error = failure() if failure else None
    artifacts = []

    async def worker():
        artifacts.append(store.publish_json_artifact("completed_take.json", {"accepted": True}))
        cleanup_started.set()
        await cleanup_finished.wait()
        opened["door"].isolation = SimpleNamespace(restore_result=restore)
        if error is not None:
            raise error

    opened, _state = _open_prepared(monkeypatch, prepared, run=worker)
    task = asyncio.create_task(opened["walk"]())
    await wait_signalled(cleanup_started, "measurement cleanup started", producer=task)
    assert json.loads((bundle / "info.json").read_text())["state"] == "open"
    if write_failed:
        monkeypatch.setattr(host, "mark_state", lambda *args: None)
    cleanup_finished.set()
    if error is not None or write_failed:
        with pytest.raises(type(error) if error is not None else OSError) as caught:
            await task
        if error is not None:
            assert caught.value is error
    else:
        await task
    assert json.loads((bundle / "info.json").read_text())["state"] == expected_state
    assert store.reopen_json_artifact(artifacts[0])["accepted"] is True


def test_persisted_payload_top_level_keys_are_the_whole_bridge(monkeypatch):
    _conductor, stage_1_state = _stage_1(monkeypatch)

    assert set(stage_1_state) == {"kind", "schema_version", "session_id", "failure", "updated_at"}


def test_the_real_preparer_builds_a_session_over_the_five_seams(monkeypatch):
    caps = {"woofer": -6.0, "tweeter": -20.0}
    monkeypatch.setattr(
        excitation_limits, "resolve_driver_excitation_ceilings",
        lambda _profile, fingerprint: (FrequencyBand(20.0, 20000.0), caps[fingerprint.removeprefix("fp-")]))
    fakes = FakeSeams()
    captured = _session_from_real_open(monkeypatch, fakes)
    session = captured["tuning"]

    assert session.session_id == _MINTED_CAPTURE_SESSION_ID
    # The conductor hydrates at the fader a run opens at, and every take composes at the
    # fader its level window opened (ADR-0403 §4).
    context = host.resolve_conductor_context(_status())
    conductor = captured["conductor"]
    assert conductor._session_volume_db == probe_fader_db(caps) == -6.0
    assert conductor.excitation.session_volume_db == session.measurement_level_db == SESSION_VOLUME_DB < 0.0
    # Each driver keeps its declared cap, sweep limit, band and protection.
    protection = branch_chain.confirmed_protection_sections(context.safety_profile, context.role_targets)
    assert conductor.caps_dbfs == caps
    assert set(context.driver_sweep_duration_limits_s) == set(context.driver_bands) == set(protection) == set(caps)
    assert conductor.excitation.sweep_duration_limits_s == context.driver_sweep_duration_limits_s
    assert conductor.excitation.target_bands == context.driver_bands
    assert conductor._measurement_protection_sections_by_role == {
        role: tuple(sections) for role, sections in protection.items()}
    assert session.seams.graph is fakes.graph
    assert session.seams.records is fakes.records
    assert fakes.volume.acquired == [] and fakes.graph.installs == 0, "opening is the run's, not the preparer's"
    # A take without this reference stays uncalibrated.
    assert captured["records"].capture.setup_reference is host.household_setup_reference


async def test_a_session_from_the_real_preparer_drives_the_measure_verb(monkeypatch):
    from jasper.active_speaker.plan.vocabulary import MEASURE_KIND_BASELINE
    from jasper.active_speaker.plan.spec import MeasureSpec

    fakes = FakeSeams()
    session = _session_from_real_open(monkeypatch, fakes)["tuning"]

    fakes.volume.proven_db = session.measurement_level_db
    measured = await session.measure(MeasureSpec(kind=MEASURE_KIND_BASELINE))

    assert measured.record_id == "rec-1"
    assert fakes.graph.installs == 1


def test_a_take_record_holds_the_graph_that_its_play_recorded(monkeypatch):
    recorders, bind_play = [], host.bind_production_play
    monkeypatch.setattr(host, "bind_production_play",
                        lambda context, **kwargs: recorders.append(kwargs["provenance"]) or bind_play(context, **kwargs))
    records = _session_from_real_open(monkeypatch, FakeSeams())["records"]
    records.inner.begin({"index": 1, "purpose": "speaker", "purposes": ["speaker"],
                         "pose": {"kind": "bearing", "azimuth_deg": 0}}, attempt=1, pose_index=0)
    recorders[0].record(CaptureProvenance(graph_kind="tuning_measurement", graph_fingerprint="played"))

    assert records.enrich(None, {"take_id": "take"})["provenance"]["graph"]["fingerprint"] == "played"


def test_the_pages_rear_pair_choice_starts_a_session_on_the_applied_base(monkeypatch, isolated_candidate_bank):
    """A rear pair plays its parent with the rear stage cleared, so the page's
    choice names no candidate and nothing is banked for it (ADR-0386)."""
    monkeypatch.setattr(setup_steps, "load_commissioning_view", lambda **_: {
        "programs": RUNNABLE_PROGRAMS, "near_field_drivers": (), "next_action": {"program": "rear"}})
    resolve = host.resolve_conductor_context
    for owner in (speaker_inputs, host):
        monkeypatch.setattr(owner, "resolve_conductor_context",
                            lambda status, **kwargs: with_rear_target(resolve(status, **kwargs)))
    choice = next(c for c in plan_choices.round_choices(_status(), "rear/pair") if c["id"] == "rear/pair")
    admitted: list = []
    preflight = host.preflight
    monkeypatch.setattr(host, "preflight", lambda *args: admitted.append(preflight(*args)) or admitted[-1])

    host.prepare(choice["action"]["body"], status=_status(), camilla_factory=None)

    plan = admitted[0].plan.to_dict()
    assert (plan["candidates"], {(stop["regime"], stop["candidate_id"]) for stop in plan["stops"]}) == (
        [], {("branches", "base")})
    assert tune_bank.banked_candidates() == []
