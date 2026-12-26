# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Which graph carrier a loaded config resolves to, and what it may re-emit."""
from __future__ import annotations

from tests.active_speaker_fixtures import declared_profile_fixture

import json
from pathlib import Path
from unittest import mock

import pytest

from tests.active_speaker_fixtures import isolated_candidate_bank as isolated_candidate_bank

pytestmark = pytest.mark.usefixtures("isolated_candidate_bank")
import yaml

from jasper.active_speaker.tune.apply import load as baseline_apply
from jasper.active_speaker.graph.proof.flat import FLAT_PROGRAM_GRAPH_PROTECTED_TWEETER
from jasper.active_speaker.graph.proof.verdict import (
    GRAPH_APPROVED_ACTIVE_RUNTIME,
    GRAPH_FLAT_FULL_RANGE,
)
from jasper.active_speaker.graph.proof.classify import classify_camilla_graph
from jasper.platform.biquad import PeqFilter
from jasper.fanin.coupling import RING_CAPTURE_DEVICE, RING_PLAYBACK_DEVICE
from jasper.active_speaker.graph.ring_wire import capture_kwargs_for_coupling
from jasper.active_speaker.graph.emit.flat import BASE_CONFIG_PATH, emit_sound_config
from jasper.route.coupling import SPEAKER_PARKED_REFUSAL
from jasper.active_speaker.tune.apply.carrier import (
    CarrierCannotHostEq,
    ReemitResult,
    carrier_for_loaded_config,
    eq_block_for_loaded_config,
)
from jasper.sound.profile import (
    SimpleEq,
    SoundProfile,
    save_profile,
)
from jasper.active_speaker.tune.apply.preference_eq import materialise_saved_dsp_on_carrier
from jasper.sound.settings import SoundSettings, save_sound_settings
from tests.test_active_speaker_runtime_contract import _active_baseline_yaml, _flat_yaml
from tests.active_speaker_fixtures import _active_topology, _full_range_stereo
from jasper.output.topology_store import save_output_topology
from jasper.output.topology_store import new_topology_draft

_STEREO_HOST_KINDS = {"base_flat", "sound_or_correction"}


@pytest.fixture(autouse=True)
def _saved_passive_layout(tmp_path, monkeypatch):
    """The carrier needs an explicit passive layout before it may play to the DAC."""

    path = tmp_path / "output_topology.json"
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(path))
    save_output_topology(_full_range_stereo(), path)


def _real_active_applied_baseline(tmp_path):
    from tests.test_active_speaker_baseline_profile import (
        _draft,
        _dac8x_topology,
    )

    topology = _dac8x_topology()
    draft = _draft(topology)
    applied = declared_profile_fixture(
        topology,
        design_draft=draft,
        write=False,
        config_path=tmp_path / "configs" / "active-speaker-baseline.yml",
    )
    applied["status"] = "applied"
    return topology, applied


def _program_bake_yaml() -> str:
    from jasper.active_speaker.graph.emit.program_bake import ACTIVE_PROGRAM_BAKE_SOURCE

    return f"""---
# Source: {ACTIVE_PROGRAM_BAKE_SOURCE}
devices:
  samplerate: 48000
  chunksize: 1024
  queuelimit: 4
  target_level: 2048
  volume_limit: 0.0
  enable_rate_adjust: false
  capture:
    type: Alsa
    channels: 2
    device: "plug:jasper_capture"
    format: S32_LE
  playback:
    type: File
    channels: 2
    filename: "/run/jasper-snapserver/snapfifo"
    format: S16_LE

filters:
  flat:
    type: Gain
    parameters: {{ gain: 0.0000, inverted: false, mute: false }}

mixers:
  master_gain:
    channels: {{ in: 2, out: 2 }}
    mapping: []

pipeline: []
"""


def test_base_config_resolves_to_base_flat(tmp_path):
    carrier = carrier_for_loaded_config(str(BASE_CONFIG_PATH), config_dir=tmp_path)
    assert carrier.kind == "base_flat"


def test_jts_generated_names_resolve_to_sound_or_correction(tmp_path):
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    for name in ("sound_current.yml", "sound_audition.yml"):
        path = config_dir / name
        path.write_text(_flat_yaml())
        carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
        assert carrier.kind == "sound_or_correction", name


def test_active_graph_resolves_by_structure_not_name_or_header(tmp_path):
    # The classifier reads the per-driver split mixer: a file name can lie, and a
    # CamillaDSP round-trip drops the '# Source:' header.
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    yaml = _active_baseline_yaml("mono", 2)
    stripped = "\n".join(ln for ln in yaml.splitlines() if "Source:" not in ln)
    assert "Source:" not in stripped
    path = config_dir / "sound_current.yml"  # misnamed like a sound config
    path.write_text(stripped)

    carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
    assert carrier.kind == "active"
    assert carrier.kind not in _STEREO_HOST_KINDS
    with pytest.raises(CarrierCannotHostEq) as err:
        carrier.reemit(mock.sentinel.profile, profile_id="x")
    assert err.value.reason_code == "eq_on_active_not_wired"


def test_parked_graph_is_never_reemitted_as_a_stereo_sound_config(tmp_path):
    # install.sh runs `jasper-sound reconcile-current-dsp --fail-open` right after
    # the statefile seed. A stereo carrier would re-emit a flat full-range graph
    # over the parked one (#2135).
    from jasper.active_speaker.graph.emit.parked import emit_active_speaker_parked_config

    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "active_speaker_parked.yml"
    path.write_text(emit_active_speaker_parked_config(output_count=2))

    carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
    assert carrier.kind not in _STEREO_HOST_KINDS
    with pytest.raises(CarrierCannotHostEq) as err:
        carrier.reemit(mock.sentinel.profile, profile_id="x")
    assert err.value.reason_code == SPEAKER_PARKED_REFUSAL


def test_non_baseline_active_graph_is_content_fenced(tmp_path):
    # Any split graph is roleful: its content fences it, not its file name.
    from tests.test_active_speaker_runtime_contract import _unproved_split_yaml

    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "sound_current.yml"  # deliberately a sound-like name
    path.write_text(_unproved_split_yaml())

    carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
    assert carrier.kind == "active"
    assert carrier.kind not in _STEREO_HOST_KINDS
    with pytest.raises(CarrierCannotHostEq) as err:
        carrier.reemit(mock.sentinel.profile, profile_id="x")
    assert err.value.reason_code == "eq_on_active_not_wired"


def test_unknown_or_missing_config_fails_closed_to_unknown(tmp_path):
    foreign = tmp_path / "custom.yml"
    foreign.write_text("# handmade\nfilters: {}\n")
    assert carrier_for_loaded_config(str(foreign), config_dir=tmp_path).kind == "unknown"
    # An unreadable path, or none, must not fall through to a stereo host.
    assert carrier_for_loaded_config(str(tmp_path / "gone.yml"), config_dir=tmp_path).kind == "unknown"
    assert carrier_for_loaded_config(None, config_dir=tmp_path).kind == "unknown"
    assert carrier_for_loaded_config("", config_dir=tmp_path).kind == "unknown"


def test_active_baseline_is_roleful_and_never_a_stereo_host(tmp_path):
    topology = _active_topology("mono", "active_2_way")
    yaml = _active_baseline_yaml("mono", 2)
    path = tmp_path / "active_speaker_baseline.yml"
    path.write_text(yaml)

    graph = classify_camilla_graph(topology=topology, text=yaml)
    assert graph.classification == GRAPH_APPROVED_ACTIVE_RUNTIME
    assert graph.allowed is True

    carrier = carrier_for_loaded_config(str(path), config_dir=tmp_path)
    assert carrier.kind == "active"
    assert carrier.kind not in _STEREO_HOST_KINDS


def test_flat_graph_is_flat_and_hosted_by_a_stereo_carrier(tmp_path):
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "sound_current.yml"
    path.write_text(_flat_yaml())

    graph = classify_camilla_graph(topology=_full_range_stereo(), text=_flat_yaml())
    assert graph.classification == GRAPH_FLAT_FULL_RANGE

    carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
    assert carrier.kind in _STEREO_HOST_KINDS


def test_emit_sound_config_never_called_for_active_or_unknown(tmp_path):
    # A solo active baseline hosts EQ through the ACTIVE emitter, never the stereo one.
    active = tmp_path / "baseline.yml"
    active.write_text(_active_baseline_yaml("mono", 2))

    with mock.patch(
        "jasper.active_speaker.tune.apply.carrier.emit_sound_config"
    ) as emit, mock.patch(
        "jasper.active_speaker.tune.apply.carrier._compile_active_baseline_with_eq",
        return_value=ReemitResult("active-yaml", 0),
    ) as recompose, mock.patch(
        "jasper.active_speaker.tune.apply.carrier._bonded_active_member", return_value=False
    ):
        active_carrier = carrier_for_loaded_config(str(active), config_dir=tmp_path)
        result = active_carrier.reemit(mock.sentinel.profile, profile_id="x", tune=mock.sentinel.tune)
        assert isinstance(result, ReemitResult)
        assert result.yaml == "active-yaml"
        recompose.assert_called_once()

        unknown_carrier = carrier_for_loaded_config(str(tmp_path / "gone.yml"), config_dir=tmp_path)
        with pytest.raises(CarrierCannotHostEq) as unknown_err:
            unknown_carrier.reemit(mock.sentinel.profile, profile_id="x")
        assert unknown_err.value.reason_code == "unknown_config"

        emit.assert_not_called()


def test_base_flat_reemits_with_no_room_peqs(tmp_path):
    with mock.patch(
        "jasper.active_speaker.tune.apply.carrier.emit_sound_config", return_value="yaml-text"
    ) as emit:
        carrier = carrier_for_loaded_config(str(BASE_CONFIG_PATH), config_dir=tmp_path)
        result = carrier.reemit(mock.sentinel.profile, profile_id="id", output_trim_db=1.0)

    assert isinstance(result, ReemitResult)
    assert result.yaml == "yaml-text"
    assert result.room_peq_count == 0
    emit.assert_called_once()
    assert emit.call_args.kwargs["room_peqs"] == []
    assert emit.call_args.kwargs["output_trim_db"] == 1.0


def test_reemit_forwards_explicit_member_kwargs(tmp_path):
    # The bonded-leader bake injects the pipe sink that it already resolved.
    with mock.patch(
        "jasper.active_speaker.tune.apply.carrier.emit_sound_config", return_value="yaml"
    ) as emit:
        carrier = carrier_for_loaded_config(str(BASE_CONFIG_PATH), config_dir=tmp_path)
        carrier.reemit(
            mock.sentinel.profile,
            profile_id="id",
            member_kwargs={"playback_pipe_path": "/run/snapfifo"},
        )
    assert emit.call_args.kwargs["playback_pipe_path"] == "/run/snapfifo"
    assert "enable_rate_adjust" not in emit.call_args.kwargs


def _persist_topology(topology, tmp_path, monkeypatch):
    path = tmp_path / "output_topology.json"
    path.write_text(json.dumps(topology.to_dict()), encoding="utf-8")
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(path))


def test_stereo_host_refuses_eq_under_protected_tweeter_topology(tmp_path, monkeypatch):
    # A flat 2-channel graph has no per-driver protection, so the refusal must come
    # BEFORE the emit: the live-draft SetConfig path has no out_path and skips the
    # durable pre-check.
    from jasper.sound.profile import SoundProfile

    _persist_topology(
        _active_topology("stereo", "active_2_way"),
        tmp_path,
        monkeypatch,
    )
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "sound_current.yml"
    path.write_text(_flat_yaml())

    carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
    assert carrier.kind in _STEREO_HOST_KINDS
    # The durable pre-check reads this and refuses early.
    assert carrier.can_host_eq is False
    with pytest.raises(CarrierCannotHostEq) as exc:
        carrier.reemit(SoundProfile(enabled=False), member_kwargs={})  # live-draft shape
    assert exc.value.reason_code == "flat_graph_protected_tweeter"


def test_stereo_host_dispatches_refusal_by_contract_code_not_prose(tmp_path):
    from jasper.sound.profile import SoundProfile

    with mock.patch(
        "jasper.active_speaker.graph.proof.flat.flat_program_graph_block",
        return_value=(FLAT_PROGRAM_GRAPH_PROTECTED_TWEETER, "opaque detail"),
    ):
        carrier = carrier_for_loaded_config(str(BASE_CONFIG_PATH), config_dir=tmp_path)

    with pytest.raises(CarrierCannotHostEq) as exc:
        carrier.reemit(SoundProfile(enabled=False), member_kwargs={})

    assert exc.value.reason_code == FLAT_PROGRAM_GRAPH_PROTECTED_TWEETER
    assert "opaque detail" in exc.value.message


def test_stereo_host_hosts_eq_under_full_range_topology(tmp_path, monkeypatch):
    from jasper.sound.profile import SoundProfile

    _persist_topology(_full_range_stereo(), tmp_path, monkeypatch)
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "sound_current.yml"
    path.write_text(_flat_yaml())

    carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
    assert carrier.can_host_eq is True
    result = carrier.reemit(SoundProfile(enabled=False), member_kwargs={})
    assert isinstance(result, ReemitResult)


@pytest.mark.parametrize("carrier_kind", sorted(_STEREO_HOST_KINDS))
@pytest.mark.parametrize("assigned", [0, 1])
def test_stereo_host_reemit_folds_mono_program_onto_the_declared_output(
    carrier_kind, assigned, tmp_path, monkeypatch
):
    """Saving preference EQ must not un-fold a mono box's graph."""
    from jasper.active_speaker.graph.names import output_commission_mute_name
    from jasper.camilla.emit import MONO_SUM_GAIN_DB
    from tests.test_active_speaker_runtime_contract import _full_range_mono_on

    _persist_topology(_full_range_mono_on(assigned), tmp_path, monkeypatch)
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    if carrier_kind == "base_flat":
        path = BASE_CONFIG_PATH
    else:
        path = config_dir / "sound_current.yml"
        path.write_text(_flat_yaml())

    carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
    assert carrier.kind == carrier_kind
    assert carrier.can_host_eq is True
    result = carrier.reemit(SoundProfile(enabled=False), member_kwargs={})

    doc = yaml.safe_load(result.yaml)
    mapping = {
        entry["dest"]: entry["sources"]
        for entry in doc["mixers"]["master_gain"]["mapping"]
    }
    assert [source["channel"] for source in mapping[assigned]] == [0, 1]
    assert [source["gain"] for source in mapping[assigned]] == [
        pytest.approx(MONO_SUM_GAIN_DB, abs=1e-4)
    ] * 2
    complement = 1 - assigned
    assert mapping[complement] == [
        {"channel": complement, "gain": 0, "inverted": False}
    ]
    mute = output_commission_mute_name(complement)
    assert doc["filters"][mute]["parameters"]["mute"] is True
    assert doc["devices"]["volume_limit"] == 0.0


def test_program_bake_carrier_hosts_eq_via_pipe_under_active_topology(
    tmp_path,
    monkeypatch,
):
    # camilla#1 on an active leader bakes into Snapcast's FIFO: flat, but not
    # DAC-bound. That is safe only with the File -> pipe sink and rate_adjust off.
    from jasper.sound.profile import SoundProfile

    _persist_topology(
        _active_topology("stereo", "active_2_way"),
        tmp_path,
        monkeypatch,
    )
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "grouping_active_leader_bake.yml"
    path.write_text(_program_bake_yaml(), encoding="utf-8")
    out_path = config_dir / "sound_current.yml"

    with mock.patch(
        "jasper.grouping.member_config.member_camilla_kwargs",
        return_value={"playback_pipe_path": "/run/jasper-snapserver/snapfifo"},
    ):
        carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
        assert carrier.kind == "active_leader_program_bake"
        assert carrier.can_host_eq is True
        result = carrier.reemit(
            SoundProfile(enabled=False),
            room_peqs=[],
            out_path=out_path,
        )

    assert isinstance(result, ReemitResult)
    assert result.room_peq_count == 0
    assert (
        "# Source: jasper.active_speaker.camilla_yaml."
        "emit_active_speaker_program_bake_config"
    ) in result.yaml
    assert "# Source: jasper.sound.camilla_yaml.emit_sound_config" not in result.yaml
    assert "/run/jasper-snapserver/snapfifo" in result.yaml
    assert "enable_rate_adjust: false" in result.yaml
    assert out_path.read_text(encoding="utf-8") == result.yaml


def test_grouping_leader_pipe_config_does_not_resolve_to_program_bake(
    tmp_path,
    monkeypatch,
):
    # A passive multiroom leader also writes stereo YAML to SnapFIFO.
    from jasper.grouping.snapfifo import SNAPFIFO
    from jasper.sound.profile import SoundProfile

    _persist_topology(
        _active_topology("stereo", "active_2_way"),
        tmp_path,
        monkeypatch,
    )
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "grouping_leader.yml"
    path.write_text(
        emit_sound_config(
            SoundProfile(enabled=False),
            playback_pipe_path=SNAPFIFO,
        ),
        encoding="utf-8",
    )

    carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
    assert carrier.kind == "sound_or_correction"


def test_program_bake_carrier_requires_pipe_sink(tmp_path):
    from jasper.sound.profile import SoundProfile

    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "grouping_active_leader_bake.yml"
    path.write_text(_program_bake_yaml(), encoding="utf-8")

    with mock.patch(
        "jasper.active_speaker.tune.apply.carrier.emit_sound_config"
    ) as emit, mock.patch(
        "jasper.grouping.member_config.member_camilla_kwargs",
        return_value={"playback_pipe_path": None},
    ):
        carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
        with pytest.raises(CarrierCannotHostEq) as exc:
            carrier.reemit(SoundProfile(enabled=False), room_peqs=[])

    assert exc.value.reason_code == "program_bake_pipe_unavailable"
    emit.assert_not_called()


def test_eq_block_probe_sees_what_can_host_eq_alone_misses(tmp_path):
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "grouping_active_leader_bake.yml"
    path.write_text(_program_bake_yaml(), encoding="utf-8")

    with mock.patch(
        "jasper.grouping.member_config.member_camilla_kwargs",
        return_value={"playback_pipe_path": None},
    ):
        assert carrier_for_loaded_config(
            str(path), config_dir=config_dir,
        ).can_host_eq is True
        block = eq_block_for_loaded_config(
            current_path=str(path),
            config_dir=config_dir,
        )

    assert block is not None
    assert block.reason_code == "program_bake_pipe_unavailable"


def test_reemit_defaults_to_disk_read_member_kwargs(tmp_path):
    with mock.patch(
        "jasper.active_speaker.tune.apply.carrier.emit_sound_config", return_value="yaml"
    ) as emit, mock.patch(
        "jasper.grouping.member_config.member_camilla_kwargs",
        return_value={"playback_pipe_path": None},
    ) as disk_read:
        carrier = carrier_for_loaded_config(str(BASE_CONFIG_PATH), config_dir=tmp_path)
        carrier.reemit(mock.sentinel.profile, profile_id="id")
    disk_read.assert_called_once_with()
    assert emit.call_args.kwargs["playback_pipe_path"] is None


def test_sound_carrier_extracts_and_forwards_room_peqs(tmp_path):
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "sound_current.yml"
    path.write_text("# jts sound config\n")
    preserved = [object(), object()]

    with mock.patch(
        "jasper.active_speaker.tune.apply.carrier.emit_sound_config", return_value="yaml-text"
    ) as emit, mock.patch(
        "jasper.active_speaker.tune.apply.carrier.extract_room_peqs_from_config",
        return_value=preserved,
    ) as extract:
        carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
        result = carrier.reemit(mock.sentinel.profile, profile_id="id")

    extract.assert_called_once_with(str(path))
    assert emit.call_args.kwargs["room_peqs"] is preserved
    assert result.room_peq_count == 2


def test_sound_carrier_replaces_room_peqs_when_explicit(tmp_path):
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "sound_current.yml"
    path.write_text("# jts sound config\n")
    replacement = [object()]

    with mock.patch(
        "jasper.active_speaker.tune.apply.carrier.emit_sound_config", return_value="yaml-text"
    ) as emit, mock.patch(
        "jasper.active_speaker.tune.apply.carrier.extract_room_peqs_from_config"
    ) as extract:
        carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
        result = carrier.reemit(
            mock.sentinel.profile,
            profile_id="id",
            room_peqs=replacement,
        )

    extract.assert_not_called()
    assert emit.call_args.kwargs["room_peqs"] == replacement
    assert result.room_peq_count == 1


def test_solo_active_baseline_can_host_eq(tmp_path):
    path = tmp_path / "active_speaker_baseline.yml"
    path.write_text(_active_baseline_yaml("mono", 2))
    with mock.patch(
        "jasper.active_speaker.tune.apply.carrier._bonded_active_member", return_value=False
    ):
        carrier = carrier_for_loaded_config(str(path), config_dir=tmp_path)
    assert carrier.kind == "active"
    assert carrier.can_host_eq is True


def test_solo_active_baseline_reemits_via_active_recompose(tmp_path):
    out = tmp_path / "sound_current.yml"
    path = tmp_path / "active_speaker_baseline.yml"
    path.write_text(_active_baseline_yaml("mono", 2))
    with mock.patch(
        "jasper.active_speaker.tune.apply.carrier._bonded_active_member", return_value=False
    ), mock.patch(
        "jasper.active_speaker.tune.apply.carrier._compile_active_baseline_with_eq",
        return_value=ReemitResult("eqd-active-yaml", 0, {"source": {"measured_candidate_fingerprint": "banked-candidate"}}),
    ) as recompose:
        carrier = carrier_for_loaded_config(str(path), config_dir=tmp_path)
        result = carrier.reemit(
            mock.sentinel.profile, out_path=out, profile_id="id", output_trim_db=3.0, tune=mock.sentinel.tune
        )
    assert isinstance(result, ReemitResult)
    assert result.yaml == "eqd-active-yaml"
    assert result.room_peq_count == 0
    assert not out.exists()
    assert carrier.destination(result, tmp_path).read_text() == result.yaml
    # The household's manual trim must reach the active emitter.
    assert recompose.call_args.kwargs["output_trim_db"] == 3.0



def test_bonded_active_baseline_refuses_with_stable_reason(tmp_path):
    # The backstop: /sound's follower block usually fires first.
    path = tmp_path / "active_speaker_baseline.yml"
    path.write_text(_active_baseline_yaml("mono", 2))
    with mock.patch(
        "jasper.active_speaker.tune.apply.carrier._bonded_active_member", return_value=True
    ):
        carrier = carrier_for_loaded_config(str(path), config_dir=tmp_path)
        assert carrier.can_host_eq is False
        with pytest.raises(CarrierCannotHostEq) as err:
            carrier.reemit(mock.sentinel.profile, profile_id="id")
    assert err.value.reason_code == "eq_on_active_bonded_member"


def test_active_baseline_refuses_bonded_leader_bake_via_member_kwargs(tmp_path):
    # The bonded-leader bake passes member_kwargs before grouping.env is active.
    path = tmp_path / "active_speaker_baseline.yml"
    path.write_text(_active_baseline_yaml("mono", 2))
    with mock.patch(
        "jasper.active_speaker.tune.apply.carrier._bonded_active_member", return_value=False
    ), mock.patch(
        "jasper.active_speaker.tune.apply.carrier._compile_active_baseline_with_eq"
    ) as recompose:
        carrier = carrier_for_loaded_config(str(path), config_dir=tmp_path)
        with pytest.raises(CarrierCannotHostEq) as err:
            carrier.reemit(
                mock.sentinel.profile,
                member_kwargs={"playback_pipe_path": "/run/snapfifo"},
            )
    assert err.value.reason_code == "eq_on_active_bonded_member"
    recompose.assert_not_called()


@pytest.mark.parametrize(
    "reason_code",
    ["eq_on_active_not_wired", "unknown_config"],
)
def test_refusal_payload_is_typed_and_stable(reason_code):
    err = CarrierCannotHostEq(reason_code, "household-readable message")
    assert isinstance(err, RuntimeError)  # propagates like any other error
    assert err.to_payload() == {
        "status": "blocked",
        "reason_code": reason_code,
        "message": "household-readable message",
    }


_SHM_RING_KWARGS = capture_kwargs_for_coupling()


def test_base_flat_no_coupling_kwargs_is_byte_identical(tmp_path):
    carrier = carrier_for_loaded_config(str(BASE_CONFIG_PATH), config_dir=tmp_path)
    baseline = carrier.reemit(
        SoundProfile(enabled=False), profile_id="x", member_kwargs={}
    ).yaml
    none_coupled = carrier.reemit(
        SoundProfile(enabled=False),
        profile_id="x",
        member_kwargs={},
        fanin_coupling_capture_kwargs=None,
    ).yaml
    empty_coupled = carrier.reemit(
        SoundProfile(enabled=False),
        profile_id="x",
        member_kwargs={},
        fanin_coupling_capture_kwargs={},
    ).yaml
    assert none_coupled == baseline
    assert empty_coupled == baseline
    # The emitter's own default is Ring A.
    assert f'device: "{RING_CAPTURE_DEVICE}"' in baseline
    assert "type: File" not in baseline


def test_base_flat_shm_ring_coupling_emits_ring_devices(tmp_path):
    # No member kwargs is the SOLO shape, so this rate-adjust answer is the one that
    # a solo box emits.
    from jasper.camilla.config_contract import parse_camilla_devices_config

    carrier = carrier_for_loaded_config(str(BASE_CONFIG_PATH), config_dir=tmp_path)
    cfg = carrier.reemit(
        SoundProfile(enabled=False),
        profile_id="x",
        member_kwargs={},
        fanin_coupling_capture_kwargs=_SHM_RING_KWARGS,
    ).yaml
    devices = parse_camilla_devices_config(cfg)
    assert devices["capture_device"] == RING_CAPTURE_DEVICE
    assert devices["playback_device"] == RING_PLAYBACK_DEVICE
    assert devices["enable_rate_adjust"] is False
    assert "type: AsyncSinc" not in cfg


@pytest.mark.parametrize("wire", ["S32_LE", "S16_LE"])
def test_solo_reemit_carries_the_ring_geometry(tmp_path, wire):
    from jasper.camilla.config_contract import parse_camilla_devices_config
    from jasper.fanin.coupling import (
        RING_CAMILLA_CHUNKSIZE,
        RING_CAMILLA_QUEUELIMIT,
        RING_CAMILLA_TARGET_LEVEL,
    )
    from jasper.grouping.member_config import member_camilla_kwargs

    carrier = carrier_for_loaded_config(str(BASE_CONFIG_PATH), config_dir=tmp_path)
    cfg = carrier.reemit(
        SoundProfile(enabled=False),
        profile_id="x",
        member_kwargs=member_camilla_kwargs(path=str(tmp_path / "grouping.env")),
        fanin_coupling_capture_kwargs={
            **_SHM_RING_KWARGS, "capture_format": wire, "playback_format": wire,
        },
    ).yaml

    expected = {
        "chunksize": RING_CAMILLA_CHUNKSIZE,
        "target_level": RING_CAMILLA_TARGET_LEVEL,
        "queuelimit": RING_CAMILLA_QUEUELIMIT,
        "enable_rate_adjust": False,
        "capture_device": RING_CAPTURE_DEVICE,
        "playback_device": RING_PLAYBACK_DEVICE,
        "capture_format": wire,
        "playback_format": wire,
    }
    devices = parse_camilla_devices_config(cfg)
    assert {key: devices.get(key) for key in expected} == expected


def test_shm_ring_coupling_keeps_the_capture_half_for_a_grouped_pipe_sink(tmp_path):
    """The path that a bonded leader's /sound save takes."""
    carrier = carrier_for_loaded_config(str(BASE_CONFIG_PATH), config_dir=tmp_path)
    cfg = carrier.reemit(
        SoundProfile(enabled=False),
        profile_id="x",
        member_kwargs={"playback_pipe_path": "/run/snapfifo"},
        fanin_coupling_capture_kwargs=_SHM_RING_KWARGS,
    ).yaml
    assert f'device: "{RING_CAPTURE_DEVICE}"' in cfg
    # Ring B never crosses into a pipe sink.
    assert f'device: "{RING_PLAYBACK_DEVICE}"' not in cfg
    assert "/run/snapfifo" in cfg


def test_program_bake_carrier_follows_the_coupling_on_capture_only(tmp_path):
    # The sink is the snapfifo, so only the capture half may follow the coupling.
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "sound_current.yml"
    path.write_text(_program_bake_yaml())
    carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
    assert carrier.kind == "active_leader_program_bake"
    cfg = carrier.reemit(
        SoundProfile(enabled=False),
        out_path=config_dir / "out.yml",
        member_kwargs={"playback_pipe_path": "/run/snapfifo"},
        fanin_coupling_capture_kwargs=_SHM_RING_KWARGS,
    ).yaml
    assert f'device: "{RING_CAPTURE_DEVICE}"' in cfg
    assert f'device: "{RING_PLAYBACK_DEVICE}"' not in cfg


def test_active_baseline_ignores_stereo_only_shm_ring_coupling(tmp_path):
    # The STEREO ring's kwargs would stomp a per-driver box, which derives its
    # capture from its own recorded sink.
    path = tmp_path / "active_speaker_baseline.yml"
    path.write_text(_active_baseline_yaml("mono", 2))
    with mock.patch(
        "jasper.active_speaker.tune.apply.carrier._bonded_active_member", return_value=False
    ), mock.patch(
        "jasper.active_speaker.tune.apply.carrier._compile_active_baseline_with_eq",
        return_value=ReemitResult("active-yaml", 0),
    ) as recompose:
        carrier = carrier_for_loaded_config(str(path), config_dir=tmp_path)
        result = carrier.reemit(
            SoundProfile(enabled=False),
            fanin_coupling_capture_kwargs=_SHM_RING_KWARGS, tune=mock.sentinel.tune,
        )

    assert result.yaml == "active-yaml"
    assert "coupling_capture_kwargs" not in recompose.call_args.kwargs


# The deploy's reconcile re-emits through this carrier after the statefile guard
# approves a width-matched graph. Without the mute it would load a graph that the
# guard refuses (#2179).


def _full_range_mono_topology():
    from tests.active_speaker_fixtures import _full_range_mono

    return _full_range_mono()


def _classify_flat(text: str, topology):
    return classify_camilla_graph(topology=topology, text=text)


@pytest.mark.parametrize("kind", ["base_flat", "sound_or_correction"])
def test_stereo_host_reemit_is_width_matched_on_a_mono_topology(
    tmp_path, monkeypatch, kind
):
    from jasper.sound.profile import SimpleEq, SoundProfile

    topology = _full_range_mono_topology()
    _persist_topology(topology, tmp_path, monkeypatch)
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    if kind == "base_flat":
        loaded = str(BASE_CONFIG_PATH)
    else:
        path = config_dir / "sound_current.yml"
        path.write_text(
            emit_sound_config(SoundProfile(enabled=False)), encoding="utf-8"
        )
        loaded = str(path)

    carrier = carrier_for_loaded_config(loaded, config_dir=config_dir)
    assert carrier.kind == kind
    # The reconcile leaves the graph alone on a default profile.
    result = carrier.reemit(
        SoundProfile(enabled=True, simple_eq=SimpleEq(bass_db=4.0))
    )

    graph = _classify_flat(result.yaml, topology)
    assert graph.allowed is True
    assert graph.details["hard_muted_outputs"] == [1]


def test_stereo_host_reemit_requires_explicit_passive_layout(
    tmp_path, monkeypatch
):
    from jasper.sound.profile import SimpleEq, SoundProfile

    profile = SoundProfile(enabled=True, simple_eq=SimpleEq(bass_db=4.0))
    golden = emit_sound_config(profile, room_peqs=[])

    _persist_topology(_full_range_stereo(), tmp_path, monkeypatch)
    config_dir = tmp_path / "configured"
    config_dir.mkdir()
    carrier = carrier_for_loaded_config(str(BASE_CONFIG_PATH), config_dir=config_dir)
    assert carrier.kind == "base_flat"
    assert carrier.reemit(profile).yaml == golden

    _persist_topology(new_topology_draft(), tmp_path, monkeypatch)
    parked_dir = tmp_path / "unconfigured"
    parked_dir.mkdir()
    parked = carrier_for_loaded_config(str(BASE_CONFIG_PATH), config_dir=parked_dir)
    with pytest.raises(CarrierCannotHostEq) as exc_info:
        parked.reemit(profile)
    assert exc_info.value.reason_code == "flat_graph_unconfigured"
    assert "Save an explicit passive mono or stereo layout" in exc_info.value.message


def test_materialise_saved_dsp_preserves_preferences_trim_and_room_peqs(
    tmp_path, monkeypatch
):
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    base = config_dir / "sound_current.yml"
    base.write_text(
        emit_sound_config(
            SoundProfile(enabled=False),
            room_peqs=[PeqFilter(freq=81.0, q=4.0, gain=-3.5)],
        ),
        encoding="utf-8",
    )
    profile_path = tmp_path / "sound_profile.json"
    save_profile(
        SoundProfile(enabled=True, simple_eq=SimpleEq(bass_db=4.0)),
        profile_path,
    )
    settings_path = tmp_path / "sound_settings.json"
    save_sound_settings(SoundSettings(headroom_trim_db=6.0), settings_path)
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(settings_path))

    out_path = materialise_saved_dsp_on_carrier(
        base,
        profile_path=profile_path,
        config_dir=config_dir,
    )

    assert out_path == config_dir / "sound_current.yml"
    generated = out_path.read_text(encoding="utf-8")
    assert "sound_simple_bass:" in generated
    assert "# output_trim_db=6.000" in generated
    assert "room_peq_1:" in generated
    assert "freq: 81" in generated


def test_materialise_saved_dsp_fails_closed_for_unknown_carrier(
    tmp_path, monkeypatch
):
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    unknown = tmp_path / "operator-custom.yml"
    unknown.write_text("# not generated by JTS\n", encoding="utf-8")

    with pytest.raises(CarrierCannotHostEq) as exc_info:
        materialise_saved_dsp_on_carrier(
            unknown,
            profile_path=tmp_path / "sound_profile.json",
            config_dir=config_dir,
        )

    assert exc_info.value.reason_code == "unknown_config"
    assert not (config_dir / "sound_current.yml").exists()


def test_materialise_saved_dsp_fails_closed_for_invalid_topology(
    tmp_path, monkeypatch
):
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    topology_path = tmp_path / "output_topology.json"
    topology_path.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))

    with pytest.raises(CarrierCannotHostEq) as exc_info:
        materialise_saved_dsp_on_carrier(
            BASE_CONFIG_PATH,
            profile_path=tmp_path / "sound_profile.json",
            config_dir=config_dir,
        )

    assert exc_info.value.reason_code == "flat_graph_not_authorized"
    assert "unavailable or invalid" in exc_info.value.message
    assert not (config_dir / "sound_current.yml").exists()


def test_pipe_sink_reemit_is_never_width_matched(tmp_path, monkeypatch):
    """A bonded leader writes the SHARED stereo program to Snapcast's FIFO."""
    from jasper.grouping.snapfifo import SNAPFIFO
    from jasper.sound.profile import SoundProfile

    _persist_topology(_full_range_mono_topology(), tmp_path, monkeypatch)
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    path = config_dir / "grouping_leader.yml"
    path.write_text(emit_sound_config(SoundProfile(enabled=False)), encoding="utf-8")

    carrier = carrier_for_loaded_config(str(path), config_dir=config_dir)
    result = carrier.reemit(
        SoundProfile(enabled=False),
        member_kwargs={"playback_pipe_path": SNAPFIFO},
    )

    assert "commission_mute" not in result.yaml


def test_below_floor_in_service_box_refuses_eq_save_by_type_not_by_500(tmp_path, monkeypatch):
    from dataclasses import replace
    from jasper.active_speaker.tune.bank import load_applied_candidate, publish_authored_candidate
    from jasper.active_speaker.tune.apply.carrier import _compile_active_baseline_with_eq
    from tests.active_speaker_fixtures import declare_applied_fixture

    topology, applied = _real_active_applied_baseline(tmp_path)
    declare_applied_fixture(monkeypatch, topology, applied)
    candidate = load_applied_candidate(applied["source"]["measured_candidate_fingerprint"], applied_profile=applied).candidate
    preset = candidate.source_preset
    banked = publish_authored_candidate(replace(candidate, source_preset=replace(preset,
        crossover_regions=(replace(preset.crossover_regions[0], fc_hz=1500.0),))))
    applied["candidate_artifact_path"] = str(banked.path)
    applied["source"]["measured_candidate_fingerprint"] = banked.fingerprint
    monkeypatch.setattr("jasper.active_speaker.tune.applied.load_applied_baseline_profile_state", lambda: applied)
    from jasper.active_speaker.tune.apply.carrier import _load_active_tune_for_eq
    with pytest.raises(CarrierCannotHostEq) as err:
        _load_active_tune_for_eq()
    with pytest.raises(CarrierCannotHostEq) as err:
        _compile_active_baseline_with_eq(SoundProfile(enabled=False))
    assert err.value.reason_code == "active_baseline_compile_unavailable"
    assert isinstance(err.value.__cause__, ValueError)



@pytest.fixture
async def active_sound_box(tmp_path, monkeypatch):
    import asyncio
    from jasper.web import correction_crossover_v2_state as v2state
    from tests.test_correction_crossover_v2_endpoints import (
        _seed_baseline_apply_environment, _run6_measured_candidate, _FakeApplyCam, _apply, _bg_run_async,
    )
    from tests.sound_camilla_fixtures import FakeCamilla

    monkeypatch.setattr(v2state, "_state_path_override", tmp_path / "v2.json")
    topology, preset = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setenv("JASPER_SOUND_PROFILE_PATH", str(tmp_path / "sound.json"))
    candidate = _run6_measured_candidate(preset)
    initial = _FakeApplyCam()
    await asyncio.to_thread(_apply, {"expected_candidate_fingerprint": candidate.fingerprint,
                                    "candidate": candidate.to_dict()}, _bg_run_async, lambda: initial)
    return topology, candidate, FakeCamilla(initial.path), Path(initial.path).parent


@pytest.mark.parametrize("artifact", ["valid", "missing", "corrupt", "wrong_fingerprint"])
async def test_eq_state_reads_only_the_selected_tune_without_writes(tmp_path, monkeypatch, active_sound_box, artifact):
    import asyncio
    import urllib.request
    from jasper.active_speaker.tune import applied as baseline_profile, bank as candidate_bank
    from tests.test_sound_setup import sound_server

    _, _, cam, _ = active_sound_box
    applied = baseline_profile.load_applied_baseline_profile_state()
    selected = Path(applied["candidate_artifact_path"])
    if artifact == "missing":
        selected.unlink()
    elif artifact == "corrupt":
        selected.write_text("{")
    elif artifact == "wrong_fingerprint":
        raw = json.loads(selected.read_text())
        raw["fingerprint"] = "0" * 64
        selected.write_text(json.dumps(raw))
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    monkeypatch.setattr("jasper.camilla.client.primary_controller", lambda: cam)
    with mock.patch.object(candidate_bank, "_iter_candidate_paths", side_effect=AssertionError("bank scan")), \
         mock.patch.object(candidate_bank, "publish_authored_candidate", side_effect=AssertionError("bank write")), \
         mock.patch.object(candidate_bank, "load_candidate_artifact", wraps=candidate_bank.load_candidate_artifact) as read, \
         mock.patch("jasper.active_speaker.tune.review.compile_applied_tune", side_effect=AssertionError("page compiled DSP")):
        with sound_server(tmp_path) as base:
            def request():
                with urllib.request.urlopen(f"{base}/state") as response:
                    return json.load(response)
            payload = await asyncio.to_thread(request)
        read.assert_called_once_with(selected)
    assert payload["eq_carrier"]["status"] == ("ok" if artifact == "valid" else "blocked")
    if artifact != "valid":
        assert payload["eq_carrier"]["reason_code"] == "active_baseline_compile_unavailable"
    assert not cam.set_calls
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("sound", [SoundProfile(), SoundProfile(enabled=False, simple_eq=SimpleEq(bass_db=2)), SoundProfile(simple_eq=SimpleEq(bass_db=2))])
async def test_active_sound_save_and_reconcile_match_the_candidate_compiler(tmp_path, monkeypatch, active_sound_box, sound):
    from jasper.active_speaker.tune import applied as baseline_profile
    from jasper.active_speaker.tune.base import candidate_from_applied_profile
    from jasper.active_speaker.tune.compile import compile_tuning_graph, load_tuning_declaration
    from jasper.sound.profile import build_sound_filter_slots
    from jasper.active_speaker.tune.apply.preference_eq import (
        load_profile_config, reconcile_current_dsp,
    )

    topology, candidate, cam, config_dir = active_sound_box
    before = baseline_profile.load_baseline_profile_state()
    bookkeeping = mock.Mock(side_effect=AssertionError("sound save ran apply bookkeeping"))
    monkeypatch.setattr(baseline_apply, "persist_applied_baseline_profile", bookkeeping)
    declaration = load_tuning_declaration(topology)
    save_sound_settings(SoundSettings(headroom_trim_db=3.0))
    profile_path = tmp_path / "sound.json"
    from jasper.active_speaker.tune import bank as candidate_bank
    with mock.patch.object(candidate_bank, "_iter_candidate_paths", side_effect=AssertionError("bank scan")), \
         mock.patch.object(candidate_bank, "load_candidate_artifact", wraps=candidate_bank.load_candidate_artifact) as read:
        state, target, _ = await load_profile_config(sound, profile_path=profile_path, config_dir=config_dir,
            camilla_factory=lambda: cam, source="sound", persist_profile=True, output_trim_db=3.0)
        read.assert_called_once_with(Path(before["candidate_artifact_path"]))
    assert state.result == "success"
    expected = compile_tuning_graph(declaration, candidate=candidate, preference_filters=build_sound_filter_slots(sound), output_trim_db=3.0)
    assert target.read_text() == expected
    assert not (config_dir / "sound_current.yml").exists()
    applied = baseline_profile.load_applied_baseline_profile_state()
    assert applied["config"]["path"] == str(target)
    assert candidate_from_applied_profile(topology, applied).fingerprint == candidate.fingerprint
    assert len([name for name in yaml.safe_load(expected)["filters"] if name.startswith("sound_")]) == 15
    result = await reconcile_current_dsp(profile_path=profile_path, config_dir=config_dir, camilla_factory=lambda: cam, force=True)
    assert result["status"] == "reconciled"
    assert Path(result["active_config_path"]).read_text() == expected
    after = baseline_profile.load_baseline_profile_state()
    assert {key: after[key] for key in before if key not in {"config", "source", "recomposition_snapshot"}} == {
        key: before[key] for key in before if key not in {"config", "source", "recomposition_snapshot"}}
    assert after["config"]["sound_layer"] == {"profile": sound.to_dict(), "output_trim_db": 3.0}
    bookkeeping.assert_not_called()


async def test_active_audition_has_its_own_path_and_keeps_the_apply_record(tmp_path, active_sound_box):
    from jasper.active_speaker.tune.applied import load_applied_baseline_profile_state
    from jasper.active_speaker.graph.emit.flat import sound_audition_config_path
    from jasper.active_speaker.tune.apply.preference_eq import (
        load_profile_config, reconcile_current_dsp,
    )

    _, _, cam, config_dir = active_sound_box
    before = load_applied_baseline_profile_state()
    state, target, _ = await load_profile_config(SoundProfile(simple_eq=SimpleEq(bass_db=2)),
        profile_path=tmp_path / "sound.json", config_dir=config_dir, camilla_factory=lambda: cam,
        source="sound_audition", persist_profile=False, audition=True)
    assert state.result == "success"
    assert target == sound_audition_config_path(config_dir)
    assert await cam.get_config_file_path() == str(target)
    assert load_applied_baseline_profile_state() == before
    result = await reconcile_current_dsp(profile_path=tmp_path / "sound.json", config_dir=config_dir, camilla_factory=lambda: cam)
    assert result["reason"] == "active_audition"


async def test_active_neutral_to_touched_edit_updates_in_place(tmp_path, monkeypatch, active_sound_box):
    from jasper.active_speaker.tune import compile as measurement_emit
    import hashlib
    from jasper.active_speaker.tune.apply.live_edit import plan_live_edit
    from jasper.active_speaker.tune.apply.preference_eq import load_profile_config

    _, _, cam, config_dir = active_sound_box
    initial = Path(cam.current_path)
    cam.running = initial.read_text()
    compiler = mock.Mock(wraps=measurement_emit.compile_tuning_graph)
    monkeypatch.setattr(measurement_emit, "compile_tuning_graph", compiler)
    kwargs = dict(profile_path=tmp_path / "sound.json", config_dir=config_dir, camilla_factory=lambda: cam,
                  source="sound", persist_profile=True)
    _, target, _ = await load_profile_config(SoundProfile(), **kwargs)
    assert target == initial
    assert compiler.call_count == 1
    assert cam.ducks == [False]
    cam.running = target.read_text()
    carrier = carrier_for_loaded_config(target, config_dir=config_dir)
    touched = SoundProfile(simple_eq=SimpleEq(bass_db=2))
    assert plan_live_edit(cam.running, carrier.reemit(touched).yaml).method == "parameters"
    cam.set_calls.clear()
    cam.ducks.clear()
    compiler.reset_mock()
    _, updated, _ = await load_profile_config(touched, **kwargs)
    assert compiler.call_count == 1
    assert updated.stem.endswith(hashlib.sha256(updated.read_bytes()).hexdigest()[:12])
    assert cam.ducks == [False]
    assert cam.set_calls == [str(updated)]


@pytest.mark.parametrize("failure", ["compile", "carrier_changed"])
async def test_active_prepare_failure_in_the_lock_is_recorded(tmp_path, monkeypatch, active_sound_box, failure):
    from jasper.camilla.apply import DspApplyError, last_dsp_apply_state
    from jasper.active_speaker.tune.apply import carrier as graph_carrier
    from jasper.active_speaker.tune.apply.preference_eq import load_profile_config

    _, _, cam, config_dir = active_sound_box
    boundary = "_compile_active_baseline_with_eq" if failure == "compile" else "carrier_for_loaded_config"
    original = getattr(graph_carrier, boundary)
    calls = 0
    def disappear(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == (1 if failure == "compile" else 2):
            if failure == "compile":
                raise CarrierCannotHostEq("active_baseline_compile_unavailable", "candidate missing")
            from types import SimpleNamespace
            return SimpleNamespace(kind="base_flat", reemit=lambda *a, **k: ReemitResult("", 0))
        return original(*args, **kwargs)
    monkeypatch.setattr(graph_carrier, boundary, disappear)
    with pytest.raises(DspApplyError) as error:
        await load_profile_config(SoundProfile(), profile_path=tmp_path / "sound.json", config_dir=config_dir,
                                  camilla_factory=lambda: cam, source="sound", persist_profile=True)
    assert error.value.state.result == "prepare_failed"
    assert isinstance(error.value.__cause__, CarrierCannotHostEq if failure == "compile" else RuntimeError)
    assert last_dsp_apply_state()["result"] == "prepare_failed"
    assert cam.set_calls == []


async def test_active_sound_save_records_the_live_protection(tmp_path, active_sound_box):
    from jasper.active_speaker.tune.applied import load_baseline_profile_state
    from jasper.active_speaker.graph.branch_chain import confirmed_protection_sections
    from jasper.active_speaker.tune.compile import load_tuning_declaration
    from jasper.active_speaker.state_paths import baseline_profile_state_path
    from jasper.active_speaker.tune.apply.preference_eq import load_profile_config

    topology, _, cam, config_dir = active_sound_box
    before = load_baseline_profile_state()
    before["recomposition_snapshot"]["driver_protection"] = {"targets": []}
    baseline_profile_state_path().write_text(json.dumps(before))
    await load_profile_config(SoundProfile(), profile_path=tmp_path / "sound.json", config_dir=config_dir,
                              camilla_factory=lambda: cam, source="sound", persist_profile=True)
    recorded = load_baseline_profile_state()["recomposition_snapshot"]["driver_protection"]
    assert confirmed_protection_sections(recorded) == load_tuning_declaration(topology).protection_sections_by_role


@pytest.mark.parametrize("missing", ["source", "recomposition_snapshot"])
async def test_partial_applied_record_refuses_sound_save(tmp_path, monkeypatch, active_sound_box, missing):
    from jasper.active_speaker.tune import applied as baseline_profile
    from jasper.camilla.apply import DspApplyError

    _, _, cam, config_dir = active_sound_box
    applied = baseline_profile.load_applied_baseline_profile_state()
    partial = {key: value for key, value in applied.items() if key != missing}
    monkeypatch.setattr(baseline_apply, "load_baseline_profile_state", lambda: partial)
    with pytest.raises(DspApplyError) as error:
        async with baseline_apply.load_composed_graph(Path(cam.current_path).read_text(),
                source="sound", profile=applied, config_dir=config_dir, record="sound",
                load_config=cam.set_config_file_path, get_current_config_path=cam.get_config_file_path):
            pytest.fail("Partial applied record was loaded")
    assert error.value.state.result == "prepare_failed"
    assert isinstance(error.value.__cause__, ValueError)
    assert cam.set_calls == []
