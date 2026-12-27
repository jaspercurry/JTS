# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import DEFAULT, AsyncMock, Mock
from pathlib import Path

import pytest
import yaml

from jasper.active_speaker.capture import admission as capture_admission, wiring
from jasper.active_speaker.tune import (
    applied as tune_applied, bank as tune_bank, base as tune_base,
)
from jasper.active_speaker.capture import door
from jasper.active_speaker.plan.spec import MeasureSpec
from jasper.active_speaker.plan.stimuli import SessionExcitation, program_for_spec
from jasper.active_speaker.declaration.driver_fields import MeasurementGraphRefused
from jasper.active_speaker.tune.compile import compile_tuning_graph
from jasper.active_speaker.graph.static_gain import scope_gains_db
from tests.active_speaker.capture.test_measurement_door import _profile
from jasper.active_speaker.capture.wiring import bind_program_composer, bind_program_playback_seams
from jasper.active_speaker.capture.session_graph import (
    MeasurementSessionGraph,
    SessionGraphError,
    temporary_graph_anchor,
)
from jasper.active_speaker.capture.standing_graph import COMPARABILITY_BOUNDARY
from jasper.camilla.client import CamillaConfigRejected, CamillaUnavailable
from jasper.sound.profile import build_sound_filters
from tests._log_events import event_fields, event_records, parse_event
from tests.active_speaker_fixtures import deny_reading, standard_design_draft
from tests.measurement_session_fixtures import FakeCam, _roles
from tests.active_speaker.tune.test_tuning_scope import FLAT, SAVED, household_graph
from tests.active_speaker.tune.test_tuning_scope import tuning_profile as tuning_profile

ENTRY_PATH_NAME = "entry.yml"
GRAPH = "program: graph\n"
LIMITED = "saved: graph\ndevices:\n  volume_limit: 0.0\n"
_LOGGER = "jasper.active_speaker.capture.session_graph"


def _graph(cam, *, tmp_path, emits=None, emit_scoped=None):
    emitted = emits if emits is not None else []

    def _emit(excited_channels=None, side="") -> str:
        # The real emitter gives each measurement variant its own bytes.
        text = GRAPH
        if excited_channels:
            text += f"excited: {sorted(excited_channels.items())}\n"
        emitted.append(text)
        return text

    async def _confirm(c, submitted):
        if c.live != submitted:
            raise RuntimeError("graph load was not confirmed")

    @contextlib.asynccontextmanager
    async def _lock():
        cam.ops.append("lock")
        try:
            yield
        finally:
            cam.ops.append("unlock")

    graph = MeasurementSessionGraph(
        emit=_emit, level_reference_yaml=GRAPH,
        cam_factory=lambda: cam,
        writer_lock=_lock,
        confirm_live=_confirm,
        emit_scoped=emit_scoped,
    )
    graph.emitted = emitted  # type: ignore[attr-defined]
    return graph


def _entry(tmp_path):
    path = tmp_path / ENTRY_PATH_NAME
    path.write_text("entry: graph\n", encoding="utf-8")
    return str(path)


def test_a_drivers_take_naming_one_target_is_its_own_graph_variant(tmp_path):
    """Two named targets are a branch take, which the drivers scope refuses."""
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)
    both = asyncio.run(graph.install())

    graph.select_scope("drivers", "", {"woofer:rear": 0})
    alone = asyncio.run(graph.install())

    assert alone != both
    assert graph.emitted == [GRAPH, GRAPH + "excited: [('woofer:rear', 0)]\n"]
    with pytest.raises(SessionGraphError):
        graph.select_scope("drivers", "", {"woofer": 0, "tweeter": 1})


def test_the_graph_is_emitted_once_no_matter_how_many_stimuli(tmp_path):
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)

    for _ in range(4):
        asyncio.run(graph.install())

    assert graph.emitted == [GRAPH]


def test_four_stimuli_cost_one_load_not_four(tmp_path):
    """Install is idempotent while the graph is still live."""
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)

    for _ in range(4):
        asyncio.run(graph.install())

    assert len(cam.loaded) == 1


def test_a_graph_another_writer_replaced_is_put_back_not_measured_through(tmp_path):
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)
    asyncio.run(graph.install())

    cam.live = "somebody: else\n"  # a /sound/ apply landed mid-session
    asyncio.run(graph.install())

    assert len(cam.loaded) == 2
    assert cam.live == GRAPH


def test_the_reinstall_is_disclosed_loudly(tmp_path, caplog):
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)
    asyncio.run(graph.install())
    cam.live = "somebody: else\n"

    with caplog.at_level(logging.WARNING, logger="jasper.active_speaker.capture.session_graph"):
        asyncio.run(graph.install())

    assert event_fields(caplog, "active_speaker.session_graph")["result"] == "reinstall"


def test_the_entry_graph_is_snapshotted_once_not_per_install(tmp_path):
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)
    asyncio.run(graph.install())
    cam.live = "somebody: else\n"
    asyncio.run(graph.install())

    assert cam.ops.count("get_path") == 1


def test_an_unreadable_liveness_answer_is_never_treated_as_live(tmp_path):
    """Fail closed on the probe, not just on the load."""
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)
    asyncio.run(graph.install())

    async def _unavailable(_c, _submitted):
        raise CamillaUnavailable("websocket closed")

    graph._confirm_live = _unavailable  # type: ignore[assignment]
    with pytest.raises(CamillaUnavailable):
        asyncio.run(graph.install())
    # It tried to put the graph back.
    assert len(cam.loaded) == 2


def test_no_entry_config_refuses_before_loading_anything(tmp_path):
    cam = FakeCam(entry_path=None)
    graph = _graph(cam, tmp_path=tmp_path)

    with pytest.raises(SessionGraphError, match="no current DSP config"):
        asyncio.run(graph.install())

    assert not [op for op in cam.ops if isinstance(op, tuple) and op[0] == "set_raw"]


def test_neither_swap_ducks_the_fader(tmp_path):
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)

    asyncio.run(graph.install())
    asyncio.run(graph.restore())

    assert cam.ducked == [False, False]


def test_both_swaps_ride_setconfig_and_never_repoint_the_statefile(tmp_path):
    """Crash-recovery-MUTED: the statefile never names a measurement graph."""
    calls: list[str] = []

    class _RecordingCam(FakeCam):
        async def set_config_file_path(self, path, *, best_effort=False):
            calls.append("set_config_file_path")
            return True

        async def set_active_config_raw(
            self, text, *, best_effort=False, duck=True,
        ):
            calls.append("set_active_config_raw")
            return await super().set_active_config_raw(
                text, best_effort=best_effort, duck=duck,
            )

    cam = _RecordingCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)
    asyncio.run(graph.install())
    asyncio.run(graph.restore())

    assert calls == ["set_active_config_raw", "set_active_config_raw"]
    assert "set_config_file_path" not in calls


def test_restore_puts_the_entry_graph_back_and_is_a_noop_twice(tmp_path):
    entry = _entry(tmp_path)
    cam = FakeCam(entry_path=entry)
    graph = _graph(cam, tmp_path=tmp_path)
    asyncio.run(graph.install())

    before = len(cam.ops)
    asyncio.run(graph.restore())
    assert cam.live == "entry: graph\n"
    assert cam.ops[before:] == ["lock", "get_path", ("set_raw", "entry: graph\n"), "unlock"]

    before = len(cam.ops)
    asyncio.run(graph.restore())
    assert cam.ops[before:] == []


@pytest.mark.parametrize("text, file, lost, kept", [
    (LIMITED, "applied.yml", None, True), (LIMITED, ENTRY_PATH_NAME, None, True),
    ("saved: graph\n", ENTRY_PATH_NAME, None, False), (LIMITED.replace("0.0", "6.0"), ENTRY_PATH_NAME, None, False),
    (LIMITED, "applied.yml", FileNotFoundError, False), (LIMITED, "applied.yml", PermissionError, False),
    (LIMITED, "applied.yml", CamillaUnavailable, False), (LIMITED, "applied.yml", CamillaConfigRejected, False),
], ids=["applied", "saved to the same file", "no limit", "positive limit", "gone", "unreadable", "no answer", "refused"])
def test_a_graph_saved_during_the_hold_stays_when_its_file_can_be_loaded(monkeypatch, tmp_path, text, file, lost, kept):
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)
    asyncio.run(graph.install())
    saved = tmp_path / file
    saved.write_text(text)
    cam.entry_path = str(saved)
    if lost is FileNotFoundError:
        saved.unlink()
    elif lost is PermissionError:
        deny_reading(monkeypatch, saved)
    elif lost is CamillaConfigRejected:
        monkeypatch.setattr(cam, "set_active_config_raw", AsyncMock(
            wraps=cam.set_active_config_raw, side_effect=[lost("broken filter"), DEFAULT]))
    elif lost:
        monkeypatch.setattr(cam, "get_config_file_path", AsyncMock(side_effect=lost("websocket closed")))

    asyncio.run(graph.restore())

    assert cam.live == (text if kept else "entry: graph\n")


def test_an_install_that_raised_still_leaves_restore_able_to_put_it_back(tmp_path):
    """The seam's contract for a half-run install."""
    cam = FakeCam(entry_path=_entry(tmp_path), load_ok=False)
    graph = _graph(cam, tmp_path=tmp_path)

    with pytest.raises(SessionGraphError, match="was not confirmed"):
        asyncio.run(graph.install())

    assert graph.installed is True
    cam.load_ok = True
    asyncio.run(graph.restore())
    assert cam.live == "entry: graph\n"


def test_restore_without_an_install_is_a_noop(tmp_path):
    """Every drain path calls restore without asking whether anything is held."""
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)
    asyncio.run(graph.restore())
    assert cam.ops == []


def test_an_unavailable_dsp_during_restore_raises_a_named_error_and_says_so(
    tmp_path, caplog
):
    entry = _entry(tmp_path)
    cam = FakeCam(entry_path=entry)
    graph = _graph(cam, tmp_path=tmp_path)
    asyncio.run(graph.install())
    cam.load_raises = CamillaUnavailable("websocket closed")

    with caplog.at_level(logging.CRITICAL, logger="jasper.active_speaker.capture.session_graph"):
        with pytest.raises(SessionGraphError, match="websocket closed"):
            asyncio.run(graph.restore())

    fields = event_fields(caplog, "active_speaker.session_graph")
    assert fields["action"] == "restore"
    assert fields["result"] == "failed"


def test_a_rejected_restore_is_a_different_line_from_a_raised_one(tmp_path, caplog):
    entry = _entry(tmp_path)
    cam = FakeCam(entry_path=entry)
    graph = _graph(cam, tmp_path=tmp_path)
    asyncio.run(graph.install())
    cam.load_ok = False

    with caplog.at_level(logging.CRITICAL, logger="jasper.active_speaker.capture.session_graph"):
        with pytest.raises(SessionGraphError, match="could not be restored"):
            asyncio.run(graph.restore())

    assert event_fields(caplog, "active_speaker.session_graph")["result"] == "rejected"


@pytest.mark.parametrize("failure", ["unavailable", "not_live"])
def test_a_failed_restore_retains_the_entry_graph_for_retry(tmp_path, failure):
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)
    asyncio.run(graph.install())
    original_confirm = graph._confirm_live
    if failure == "unavailable":
        cam.load_raises = CamillaUnavailable("websocket closed")
    else:
        async def not_live(_cam, _text):
            raise RuntimeError("entry graph is not live")
        graph._confirm_live = not_live

    with pytest.raises(SessionGraphError):
        asyncio.run(graph.restore())

    assert graph.installed is True
    Path(cam.entry_path).unlink()
    cam.load_raises = None
    graph._confirm_live = original_confirm
    asyncio.run(graph.restore())
    assert graph.installed is False
    assert cam.live == "entry: graph\n"


def test_scoped_graphs_have_distinct_cached_identities_and_one_entry_snapshot(tmp_path):
    """The variant identity holds the branch pair and cleared layers (ADR-0370)."""
    from tests.active_speaker.capture.test_program_admission import CARDIOID_TAKE, CROSSOVER_TAKE

    emitted = []

    def emit_scoped(scope, candidate_id, branch_channels, cleared_layers, side):
        emitted.append((scope, candidate_id, dict(branch_channels), cleared_layers))
        return (f"scope: {scope}\ncandidate: {candidate_id}\nbranches: {sorted(branch_channels)}\n"
                f"cleared: {list(cleared_layers)}\n")

    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path, emit_scoped=emit_scoped)
    with pytest.raises(SessionGraphError):
        graph.installed_graph_yaml()
    for named in ("candidate", "candidate_branches", "timing"):
        with pytest.raises(SessionGraphError):
            graph.select_scope(named, "")
    with pytest.raises(SessionGraphError):
        graph.select_scope("candidate_branches", "a")
    with pytest.raises(SessionGraphError):
        graph.select_scope("candidate", "a", CROSSOVER_TAKE)
    scopes = [
        ("drivers", "", {}, ()), ("candidate", "base-speaker", {}, ()), ("candidate", "base-room", {}, ()),
        ("candidate", "a", {}, ()), ("candidate", "a", {}, ("room_correction",)),
        ("candidate", "a", {}, ("room_correction", "bass_extension")), ("candidate", "b", {}, ()),
        ("candidate_branches", "a", CROSSOVER_TAKE, ()), ("candidate_branches", "a", CARDIOID_TAKE, ()),
        ("timing", "a", {}, ()),
    ]
    fingerprints = {}
    for scope, candidate_id, branches, cleared in scopes * 2:
        graph.select_scope(scope, candidate_id, branches, cleared)
        fingerprint = asyncio.run(graph.install())
        key = (scope, candidate_id, tuple(sorted(branches)), cleared)
        assert fingerprint == fingerprints.setdefault(key, fingerprint)
        assert graph.installed_graph_yaml() == cam.live
        emitted_graph = yaml.safe_load(graph.graph_yaml())
        submitted_graph = yaml.safe_load(cam.live)
        if scope != "drivers":
            submitted_graph.pop("description")
        assert emitted_graph == submitted_graph
    assert len(set(fingerprints.values())) == len(scopes)
    assert emitted == scopes[1:]
    assert cam.ops.count("get_path") == 1
    cam.live = "other: graph\n"
    asyncio.run(graph.restore())
    assert cam.live == "entry: graph\n"
    with pytest.raises(SessionGraphError):
        graph.installed_graph_yaml()


@pytest.mark.parametrize("scope", ["candidate", "candidate_branches", "timing"])
@pytest.mark.parametrize("change", ["none", "path", "anchor", "live", "unmarked"])
async def test_scoped_startup_recovery_matches_real_graph_and_retained_anchor(
    tmp_path, tuning_profile, scope, change, monkeypatch,
):
    from jasper.active_speaker.tune.compile import compile_tuning_graph
    from jasper.web import measurement_setup
    from jasper.camilla import apply as dsp_apply
    from tests.active_speaker.tune.test_tuning_scope import _trial_candidate

    branches = tuning_profile.role_channels if scope == "candidate_branches" else None
    text = compile_tuning_graph(
        tuning_profile, scope=scope, candidate=_trial_candidate(tuning_profile),
        branch_channels=branches,
    )
    cam = FakeCam(entry_path=_entry(tmp_path))

    async def live(**_kwargs):
        return await normalize(cam.live)

    async def normalize(text, **_kwargs):
        normalized = yaml.safe_load(text)
        normalized.setdefault("title", None)
        return yaml.safe_dump(normalized)

    cam.get_active_config_raw = live
    cam.normalize_config_raw = normalize
    graph = _graph(cam, tmp_path=tmp_path, emit_scoped=lambda *_: text)
    graph.select_scope(scope, "candidate", branches)
    fingerprint = await graph.install()
    assert graph.graph_yaml() == text
    played = object()

    async def play_wav(*_args, **_kwargs):
        return played

    monkeypatch.setattr(wiring, "play_wav_bytes", play_wav)
    monkeypatch.setattr(capture_admission, "readmit_program_from_wav", lambda *a, **kw: SimpleNamespace(allowed=True))
    (tmp_path / "program.wav").write_bytes(b"RIFF")
    playback = bind_program_playback_seams(
        cam, artifact=SimpleNamespace(sha256=hashlib.sha256(b"RIFF").hexdigest()),
        program=object(), wav_path=str(tmp_path / "program.wav"), topology=object(),
        safety_profile={}, role_targets={}, session_volume_db=-30.0,
        graph_yaml=graph.installed_graph_yaml(),
    )
    await playback["readmit"]()
    assert await playback["play_wav"]() is played
    assert await temporary_graph_anchor(cam, await live()) == Path(cam.entry_path)
    if change == "path":
        Path(cam.entry_path).unlink()
        cam.entry_path = str(tmp_path / "later.yml")
    elif change == "anchor":
        Path(cam.entry_path).write_text("entry: changed\n")
    elif change == "live":
        changed = yaml.safe_load(cam.live)
        changed["filters"]["as_tweeter_baseline_gain"]["parameters"]["gain"] = -30.0
        cam.live = yaml.safe_dump(changed)
    elif change == "unmarked":
        cam.live = text
    before = cam.live

    @contextlib.asynccontextmanager
    async def lock(*_args, **_kwargs):
        yield

    monkeypatch.setattr(dsp_apply, "dsp_writer_lock", lock)
    monkeypatch.setattr(measurement_setup, "primary_controller", lambda: cam)
    await measurement_setup._restore_protected_neutral_program_graph()
    assert cam.live == ("entry: graph\n" if change == "none" else before)
    assert fingerprint == hashlib.sha256(text.encode()).hexdigest()[:16]


def test_scope_refusal_cannot_load_an_unrequested_graph(tmp_path):
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)
    with pytest.raises(SessionGraphError):
        graph.select_scope("base")
    assert cam.ops == []


def _alone(graph, target="woofer:rear"):
    graph.select_scope("drivers", "", {target: 0})


def test_each_variant_is_emitted_at_most_once_however_many_stimuli(tmp_path):
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)

    for _ in range(3):
        graph.select_scope("drivers")
        asyncio.run(graph.install())
        _alone(graph)
        asyncio.run(graph.install())

    assert len(graph.emitted) == 2


def test_a_variant_swap_restores_the_ORIGINAL_entry_graph(tmp_path):
    entry = _entry(tmp_path)
    cam = FakeCam(entry_path=entry)
    graph = _graph(cam, tmp_path=tmp_path)

    asyncio.run(graph.install())
    _alone(graph)
    asyncio.run(graph.install())
    graph.select_scope("drivers")
    asyncio.run(graph.install())
    asyncio.run(graph.restore())

    assert cam.live == "entry: graph\n"


def test_a_variant_swap_is_not_logged_as_a_concurrent_writer(tmp_path, caplog):
    """A stomp is a WARNING; our own swap is not."""
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)

    asyncio.run(graph.install())
    _alone(graph)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        asyncio.run(graph.install())

    swap = event_records(caplog, "active_speaker.session_graph")
    assert len(swap) == 1, "the swap must be journalled exactly once"
    assert swap[0].levelno == logging.INFO
    assert parse_event(swap[0].getMessage())[1]["result"] == "variant"


def test_a_variant_swap_over_a_STOMPED_graph_still_discloses_the_stomp(tmp_path, caplog):
    """An alternating walk would otherwise lose the stomp."""
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)

    asyncio.run(graph.install())
    cam.live = "somebody else's graph\n"
    _alone(graph)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        asyncio.run(graph.install())

    swap = event_records(caplog, "active_speaker.session_graph")
    assert len(swap) == 1
    assert swap[0].levelno == logging.WARNING
    assert parse_event(swap[0].getMessage())[1]["result"] == "reinstall"


def test_a_stomped_graph_is_still_reported_as_a_reinstall(tmp_path, caplog):
    """The WARNING arm must stay reachable, also for a stomped variant."""
    cam = FakeCam(entry_path=_entry(tmp_path))
    graph = _graph(cam, tmp_path=tmp_path)
    _alone(graph)

    asyncio.run(graph.install())
    cam.live = "somebody else's graph\n"
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        asyncio.run(graph.install())

    stomp = event_records(caplog, "active_speaker.session_graph")
    assert len(stomp) == 1
    assert stomp[0].levelno == logging.WARNING
    assert parse_event(stomp[0].getMessage())[1]["result"] == "reinstall"
    assert len(cam.loaded) == 2, "the stomp is repaired"


# The comparability boundary a round banks at entry (#3489). A summed sweep restores the
# household graph; only when the next routed stimulus re-enters can a session see that
# the bytes under its captures moved.


def _reenter(tmp_path, caplog, first: str, second: str) -> list[tuple[int, dict]]:
    """Enter on ``first``, step aside for a summed sweep, re-enter on ``second``;
    return each entry-graph event."""
    entry = tmp_path / ENTRY_PATH_NAME
    entry.write_text(first, encoding="utf-8")
    cam = FakeCam(entry_path=str(entry))
    graph = _graph(cam, tmp_path=tmp_path)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        asyncio.run(graph.install())
        asyncio.run(graph.restore())
        entry.write_text(second, encoding="utf-8")
        asyncio.run(graph.install())
    events = [(record.levelno, parse_event(record.getMessage())[1])
              for record in event_records(caplog, "active_speaker.session_graph")]
    return [(level, fields) for level, fields in events if fields["action"] == "entry_graph"]


def test_a_preference_eq_save_between_two_captures_is_not_a_boundary(tmp_path, caplog):
    """#3489: only a change of the tuning layer is a boundary."""
    [(_, banked)] = _reenter(
        tmp_path, caplog,
        household_graph(build_sound_filters(FLAT)),
        household_graph(build_sound_filters(SAVED)),
    )

    assert banked["result"] == "banked" and banked["entry_scope_fingerprint"]


def test_a_tuning_layer_change_between_two_captures_latches_the_boundary(
    tmp_path, caplog,
):
    """The anchor must NOT move with the boundary."""
    saved = build_sound_filters(SAVED)
    (_, banked), (level, moved) = _reenter(
        tmp_path, caplog, household_graph(saved), household_graph(saved, woofer_gain_db=-4.0),
    )

    assert (moved["result"], level) == (COMPARABILITY_BOUNDARY, logging.WARNING)
    assert moved["entry_scope_fingerprint"] == banked["entry_scope_fingerprint"] != moved["current_scope_fingerprint"]


def test_an_unnameable_entry_graph_makes_no_comparison_at_all(tmp_path, caplog):
    """An absent measurement is not evidence of a defect."""
    entered = _reenter(tmp_path, caplog, "- not: a mapping\n", "- still: not one\n")

    assert [fields["result"] for _, fields in entered] == ["unnameable"] * 2


@pytest.mark.parametrize("state", ["explicit", "invalid_explicit", "absent", "missing_path", "stale_path", "bank_missing", "undeclared"])
async def test_level_reference_is_read_only_and_resolved_before_graph_install(tmp_path, monkeypatch, caplog, state):
    caplog.set_level(logging.INFO)
    profile = _profile()
    draft = standard_design_draft(profile.topology, tweeter_gain_db=-21.3)
    declared = tune_base.candidate_from_design_draft(profile.topology, draft)
    profile = replace(profile, preset=declared.source_preset)
    candidate = replace(declared, role_attenuations_db={"woofer": -2, "tweeter": -10})
    bank = tmp_path / "sessions"
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_DIR", str(bank))
    if state in {"missing_path", "stale_path"}:
        artifact = bank / "banked/evidence/v1/artifacts/crossover_v2/take/candidate.json"
        artifact.parent.mkdir(parents=True)
        artifact.write_text(json.dumps(candidate.to_dict()))
    applied = None if state == "absent" else {
        "status": "applied",
        "source": {"measured_candidate_fingerprint": candidate.fingerprint},
    }
    if state == "stale_path":
        applied["candidate_artifact_path"] = str(tmp_path / "stale.json")
    read = Mock(return_value=applied)
    read_draft = Mock(return_value={} if state == "undeclared" else draft)
    publish, cam = Mock(), Mock()
    monkeypatch.setattr(tune_applied, "load_applied_baseline_profile_state", read)
    monkeypatch.setattr(door, "load_design_draft", read_draft)
    monkeypatch.setattr(tune_bank, "publish_authored_candidate", publish)
    monkeypatch.setattr(tune_base, "publish_authored_candidate", publish)
    if state == "invalid_explicit":
        with pytest.raises(MeasurementGraphRefused) as refused:
            door.bind_measurement_graph(profile, camilla_factory=cam,
                                        candidate=replace(candidate, source_preset=_profile().preset))
        assert refused.value.code == "measurement_candidate_speaker_mismatch"
        assert not event_records(caplog, "active_speaker.level_reference")
        read.assert_not_called()
        read_draft.assert_not_called()
        cam.assert_not_called()
        return
    graph = door.bind_measurement_graph(profile, camilla_factory=cam,
                                        candidate=candidate if state == "explicit" else None)
    expected = declared if state in {"absent", "bank_missing"} else candidate
    reference = None if state == "undeclared" else compile_tuning_graph(profile, expected)
    assert graph.level_reference_yaml == reference
    cam.assert_not_called()
    graph.select_scope("drivers", "")
    roles = tuple(_roles())
    excitation = SessionExcitation(roles, {role.role: 0 for role in roles}, -16.7, 2500, {})
    gains = ({role.role: 12.0 for role in roles} if reference is None else
             scope_gains_db(graph.graph_yaml(), reference, roles, topology=profile.topology))
    compose = bind_program_composer(
        program_for_spec=lambda spec, stimulus: program_for_spec(
            spec, excitation, None, stimulus),
        store=SimpleNamespace(bundle_dir=tmp_path, identify_artifact=lambda _: None),
        capture_session_id="check", cam_factory=cam,
        topology=profile.topology, safety_profile={}, role_targets={}, roles=roles,
        graph_yaml=graph.graph_yaml, level_reference_yaml=graph.level_reference_yaml)
    read.return_value = read_draft.return_value = None
    composed = await compose(spec=MeasureSpec(kind="baseline", graph_scope="drivers", program_phase="check"),
                             level_db=-16.7)
    for before, after in zip(excitation.check_program(courtesy_prelude=False).stimulus_segments(),
                             composed.program.stimulus_segments(), strict=True):
        assert after.gain_db == pytest.approx(before.gain_db - max(0, gains[before.role]))
    assert graph.level_reference_yaml == reference
    events = event_records(caplog, "active_speaker.level_reference")
    assert len(events) == (1 if state == "undeclared" else 0)
    if events:
        assert event_fields(caplog, "active_speaker.level_reference")["result"] == "unavailable"
    assert read.call_count == (0 if state == "explicit" else 1)
    assert read_draft.call_count == (1 if state in {"absent", "bank_missing", "undeclared"} else 0)
    publish.assert_not_called()
