# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jasper.camilla.config_contract import playback_is_pipe
from jasper.platform.paths import CANONICAL_CAMILLA_CONFIG_DIR
from jasper.multiroom.leader_config import (
    BONDED_CONFIG_PATH,
    SOLO_RESTORE_PATH,
    restore_action,
)
from tests._log_events import event_field_maps


def test_restore_action_none_on_the_common_solo_reconcile():
    """Every reconcile on a solo speaker takes this path: no CamillaDSP churn."""
    assert restore_action(
        stash=None, stash_usable=False, bonded_active=False,
    ) == "none"


def test_restore_action_prefers_a_usable_stash():
    assert restore_action(
        stash="/var/lib/camilladsp/configs/sound_current.yml",
        stash_usable=True,
        bonded_active=True,
    ) == "stash"
    # A half-finished prior unwind retries to the user's real config.
    assert restore_action(
        stash="/var/lib/camilladsp/configs/sound_current.yml",
        stash_usable=True,
        bonded_active=False,
    ) == "stash"


def test_restore_action_re_emits_when_stash_is_missing_gone_or_pipe_shaped():
    # The stash is lost.
    assert restore_action(
        stash=None, stash_usable=False, bonded_active=True,
    ) == "re_emit"
    # The stash file is gone, or it is PIPE-shaped: after disband a pipe config
    # would point camilla at a FIFO whose creator is stopped.
    assert restore_action(
        stash="/var/lib/camilladsp/configs/sound_current.yml",
        stash_usable=False,
        bonded_active=True,
    ) == "re_emit"


def test_is_pipe_config_distinguishes_pipe_from_solo(tmp_path):
    """The check that both stash guards share, against REAL emitted configs."""
    from jasper.multiroom.leader_config import _is_pipe_config
    from jasper.grouping.snapfifo import SNAPFIFO
    from jasper.active_speaker.graph.emit.flat import emit_sound_config
    from jasper.sound.profile import SoundProfile

    pipe = tmp_path / "pipe.yml"
    pipe.write_text(
        emit_sound_config(
            SoundProfile(enabled=False),
            enable_rate_adjust=False,
            playback_pipe_path=SNAPFIFO,
        )
    )
    solo = tmp_path / "solo.yml"
    solo.write_text(emit_sound_config(SoundProfile(enabled=False)))

    assert _is_pipe_config(str(pipe)) is True
    assert _is_pipe_config(str(solo)) is False
    assert _is_pipe_config(str(tmp_path / "missing.yml")) is False


@pytest.mark.parametrize("playback,expected", [
    # The emitted shape: quoted filename, 2-space block, 4-space fields.
    ('  playback:\n    type: File\n    filename: "%(fifo)s"\n', True),
    # Quoting and indent belong to the shared parser.
    ("  playback:\n    type: 'File'\n    filename: %(fifo)s\n", True),
    ('    playback:\n      type: File\n      filename: "%(fifo)s"\n', True),
    # The filename is matched EXACTLY.
    ('  playback:\n    type: File\n    filename: "%(fifo)s.old"\n', False),
    ('  playback:\n    type: File\n    filename: "/dev/null"\n', False),
    ('  playback:\n    type: Alsa\n    device: "jts_ring_playback"\n', False),
])
def test_playback_is_pipe_keys_on_type_and_exact_filename(playback, expected):
    from jasper.grouping.snapfifo import SNAPFIFO

    text = "devices:\n" + (playback % {"fifo": SNAPFIFO})
    assert playback_is_pipe(text, SNAPFIFO) is expected


def test_playback_is_pipe_fails_closed_on_a_duplicated_devices_key():
    """An ambiguous config yields no devices subset, so the answer is False."""
    from jasper.grouping.snapfifo import SNAPFIFO

    one = f'devices:\n  playback:\n    type: File\n    filename: "{SNAPFIFO}"\n'
    assert playback_is_pipe(one, SNAPFIFO) is True
    assert playback_is_pipe(one + one, SNAPFIFO) is False


def test_bonded_and_restore_names_are_jts_generated():
    """Else a /sound save while bonded would refuse these configs as custom,
    hand-rolled ones."""
    from jasper.active_speaker.graph.emit.flat import is_jts_generated_config

    assert is_jts_generated_config(
        BONDED_CONFIG_PATH, config_dir=CANONICAL_CAMILLA_CONFIG_DIR,
    )
    assert is_jts_generated_config(
        SOLO_RESTORE_PATH, config_dir=CANONICAL_CAMILLA_CONFIG_DIR,
    )


class _LoadedCam:
    def __init__(self, path: Path) -> None:
        self.path = str(path)

    async def get_config_file_path(self, *, best_effort=True):
        return self.path

    async def set_config_file_path(self, path, *, best_effort=False):
        self.path = str(path)
        return True


@pytest.fixture
def bond(tmp_path, monkeypatch):
    """Bond this leader on a loaded graph, through the real apply engine."""
    from jasper.multiroom import leader_config
    from jasper.grouping.config import GroupingConfig

    configs = tmp_path / "configs"
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    monkeypatch.setattr(leader_config, "CANONICAL_CAMILLA_CONFIG_DIR", configs)
    monkeypatch.setattr(leader_config, "BONDED_CONFIG_PATH", str(configs / "grouping_leader.yml"))
    monkeypatch.setattr(leader_config, "PRIOR_STASH", str(tmp_path / "stash.txt"))
    cfg = GroupingConfig(
        enabled=True, role="leader", channel="left", bond_id="b",
        leader_addr="", buffer_ms=400, codec="flac", error=None,
    )
    return lambda cam: leader_config.apply_bonded_leader_config(cfg, camilla_factory=lambda: cam)


async def test_apply_bonded_leader_writes_the_loaded_eq_to_a_pipe_graph(tmp_path, bond, monkeypatch):
    from jasper.active_speaker.graph.emit.flat import emit_sound_config, extract_room_peqs_from_config
    from jasper.grouping.snapfifo import SNAPFIFO
    from jasper.platform.biquad import PeqFilter
    from jasper.sound.profile import SoundProfile
    from tests.active_speaker_fixtures import _full_range_stereo

    _save_topology(tmp_path, monkeypatch, _full_range_stereo())
    peqs = [PeqFilter(freq=81.0, q=4.0, gain=-3.5)]
    solo = tmp_path / "configs" / "sound_current.yml"
    solo.parent.mkdir()
    solo.write_text(emit_sound_config(SoundProfile(enabled=False), room_peqs=peqs))
    cam = _LoadedCam(solo)

    written = Path(await bond(cam))

    assert cam.path == str(written) != str(solo)
    assert playback_is_pipe(written.read_text(), SNAPFIFO)
    assert extract_room_peqs_from_config(written) == peqs
    assert written.stat().st_mode & 0o777 == 0o640


async def test_apply_bonded_leader_refuses_active_config(tmp_path, bond):
    """Driver protection: a rewrite into the stereo pipe would drop the
    crossover, the limiter and the high-pass."""
    from jasper.active_speaker.tune.apply.carrier import CarrierCannotHostEq
    from tests.active_speaker.graph.test_runtime_contract import _active_baseline_yaml

    active = tmp_path / "active_speaker_baseline.yml"
    active.write_text(_active_baseline_yaml("mono", 2))
    cam = _LoadedCam(active)

    with pytest.raises(RuntimeError) as excinfo:
        await bond(cam)

    # Surfaced raw, or wrapped as DspApplyError by the shared apply engine.
    err = excinfo.value
    refusal = err if isinstance(err, CarrierCannotHostEq) else err.__cause__
    assert isinstance(refusal, CarrierCannotHostEq)
    assert refusal.reason_code == "eq_on_active_bonded_member"
    assert cam.path == str(active)


def test_solo_restore_emit_is_lenient_under_protected_tweeter(tmp_path, monkeypatch):
    # Un-bonding must ALWAYS succeed: a refusal here would strand the speaker on the
    # bonded pipe config. So this emit does not go through the graph carrier, and the
    # program-graph guard stays out of the shared emit_sound_config leaf.
    import json

    from jasper.active_speaker.graph.emit.flat import emit_sound_config
    from jasper.sound.profile import SoundProfile
    from tests.active_speaker_fixtures import _active_topology

    topo = tmp_path / "output_topology.json"
    topo.write_text(json.dumps(_active_topology("stereo", "active_2_way").to_dict()))
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topo))

    assert emit_sound_config(SoundProfile(enabled=False), profile_id="grouping-solo-restore")


async def _run_solo_restore(tmp_path, monkeypatch) -> Path:
    """Drive ``restore_solo_config``'s re_emit arm; return the written config."""
    from jasper.multiroom import leader_config

    monkeypatch.setenv("JASPER_SOUND_PROFILE_PATH", str(tmp_path / "profile.json"))
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(tmp_path / "settings.json"))
    config_dir = tmp_path / "configs"
    solo_restore_path = tmp_path / "grouping_solo_restore.yml"
    monkeypatch.setattr(leader_config, "CANONICAL_CAMILLA_CONFIG_DIR", config_dir)
    monkeypatch.setattr(
        leader_config, "BONDED_CONFIG_PATH", str(config_dir / "grouping_leader.yml")
    )
    monkeypatch.setattr(leader_config, "SOLO_RESTORE_PATH", str(solo_restore_path))
    # No stash forces the re_emit arm.
    monkeypatch.setattr(leader_config, "PRIOR_STASH", str(tmp_path / "no-stash.txt"))

    async def fake_apply_dsp_config(*, prepare=None, **kwargs):
        if prepare is not None:
            prepare()

    monkeypatch.setattr("jasper.camilla.apply.apply_dsp_config", fake_apply_dsp_config)

    class _Cam:
        async def get_config_file_path(self, *, best_effort=True):
            return leader_config.BONDED_CONFIG_PATH  # bonded_active -> re_emit

        async def set_config_file_path(self, path, *, best_effort=False):
            pass

    result = await leader_config.restore_solo_config(camilla_factory=lambda: _Cam())

    assert result == str(solo_restore_path)
    return solo_restore_path


def _save_topology(tmp_path, monkeypatch, topology) -> Path:
    """``topology`` is an OutputTopology, or raw text for the corrupt case."""
    path = tmp_path / "output_topology.json"
    path.write_text(
        topology if isinstance(topology, str) else json.dumps(topology.to_dict())
    )
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(path))
    return path


def _unplanned_events(caplog) -> list[dict[str, str]]:
    """The degraded-emit disclosures, as structured fields."""
    return event_field_maps(
        caplog, "multiroom.camilla_apply", result="solo_restore_unplanned",
    )


def _solo_restore_yaml(muted=frozenset(), fold=None) -> str:
    """The bytes that the un-bond re-emit owes for a given channel plan."""
    from jasper.active_speaker.graph.emit.flat import emit_sound_config
    from jasper.sound.profile import load_profile
    from jasper.sound.settings import load_sound_settings, output_trim_db

    profile = load_profile()
    settings = load_sound_settings()
    return emit_sound_config(
        profile,
        room_peqs=[],
        profile_id="grouping-solo-restore",
        output_trim_db=output_trim_db(profile, settings),
        enable_rate_adjust=False,
        muted_outputs=muted,
        mono_fold_output=fold,
    )


async def test_solo_restore_re_emit_requests_no_rate_adjust(tmp_path, monkeypatch):
    """The local playback sink is Ring B (ADR-0100), an ioplug on which
    CamillaDSP cannot actuate rate_adjust."""
    written = await _run_solo_restore(tmp_path, monkeypatch)

    assert "enable_rate_adjust: false" in written.read_text()


# Un-bonding hands the box its own DAC back, so it owes the same mutes and mono
# fold as every other flat writer (#2179), and it must never refuse, however the
# plan fails.


async def test_un_bonding_a_mono_box_emits_the_folded_muted_graph(
    tmp_path, monkeypatch
):
    from jasper.active_speaker.graph.proof.classify import classify_camilla_graph
    from tests.active_speaker.graph.test_runtime_contract import _full_range_mono_on

    topology = _full_range_mono_on(0)
    _save_topology(tmp_path, monkeypatch, topology)

    text = (await _run_solo_restore(tmp_path, monkeypatch)).read_text()

    # Output 1 is not declared, and the program folds onto the one declared output.
    assert text == _solo_restore_yaml(muted=frozenset({1}), fold=0)
    graph = classify_camilla_graph(topology=topology, text=text)
    assert graph.allowed is True, graph.issues
    assert graph.details["hard_muted_outputs"] == [1]


async def test_un_bonding_a_stereo_box_is_byte_identical_to_today(
    tmp_path, monkeypatch
):
    """A stereo topology declares both outputs: nothing to mute, nothing to fold."""
    from tests.active_speaker_fixtures import _full_range_stereo

    _save_topology(tmp_path, monkeypatch, _full_range_stereo())

    written = await _run_solo_restore(tmp_path, monkeypatch)

    assert written.read_text() == _solo_restore_yaml()
    assert written.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("topology", ["{ not json", json.dumps({"kind": "bogus"})])
async def test_un_bonding_never_refuses_on_a_corrupt_topology(
    tmp_path, monkeypatch, caplog, topology
):
    """A refusal would strand the speaker on the bonded pipe config."""
    from jasper.multiroom import leader_config

    _save_topology(tmp_path, monkeypatch, topology)

    with caplog.at_level("INFO", logger=leader_config.logger.name):
        text = (await _run_solo_restore(tmp_path, monkeypatch)).read_text()

    assert text == _solo_restore_yaml()
    # An unmuted graph on a box that may be mono must be disclosed.
    assert [fields["error"] for fields in _unplanned_events(caplog)] == [
        "OutputTopologyError"
    ]


async def test_un_bonding_never_refuses_on_a_valid_topology_with_a_bad_field(
    tmp_path, monkeypatch, caplog
):
    """Valid JSON with one bad field, which the corrupt cases above do not reach."""
    import json as _json

    from jasper.multiroom import leader_config
    from tests.active_speaker.graph.test_runtime_contract import _full_range_mono_on

    payload = _full_range_mono_on(0).to_dict()
    payload["hardware"]["device_id"] = 5
    _save_topology(tmp_path, monkeypatch, _json.dumps(payload))

    with caplog.at_level("INFO", logger=leader_config.logger.name):
        text = (await _run_solo_restore(tmp_path, monkeypatch)).read_text()

    assert text == _solo_restore_yaml()
    assert [fields["error"] for fields in _unplanned_events(caplog)] == [
        "OutputTopologyError"
    ]


async def test_un_bonding_with_no_saved_topology_stays_quiet(
    tmp_path, monkeypatch, caplog
):
    """A MISSING topology is not a failure: nothing is declared, so nothing is degraded."""
    from jasper.multiroom import leader_config

    monkeypatch.setenv(
        "JASPER_OUTPUT_TOPOLOGY_PATH", str(tmp_path / "absent_topology.json")
    )

    with caplog.at_level("INFO", logger=leader_config.logger.name):
        text = (await _run_solo_restore(tmp_path, monkeypatch)).read_text()

    assert text == _solo_restore_yaml()
    assert not _unplanned_events(caplog)


async def test_un_bonding_never_refuses_when_the_emit_rejects_the_plan(
    tmp_path, monkeypatch, caplog
):
    """The plan is derived, but the emitter refuses it at its own API boundary."""
    from jasper.multiroom import leader_config
    from jasper.active_speaker.graph.emit.flat import FlatChannelPlan
    from tests.active_speaker.graph.test_runtime_contract import _full_range_mono_on

    _save_topology(tmp_path, monkeypatch, _full_range_mono_on(0))
    # A fold whose complement is not muted would put raw program on an output that
    # the topology never assigned.
    monkeypatch.setattr(
        leader_config,
        "flat_graph_channel_plan",
        lambda *a, **kw: FlatChannelPlan(mono_fold_output=0),
    )

    with caplog.at_level("INFO", logger=leader_config.logger.name):
        text = (await _run_solo_restore(tmp_path, monkeypatch)).read_text()

    assert text == _solo_restore_yaml()
    assert [fields["error"] for fields in _unplanned_events(caplog)] == ["ValueError"]
