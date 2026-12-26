# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The deploy reconcile converges when CamillaDSP is already down (#2664)."""

from __future__ import annotations

from tests.active_speaker_fixtures import declared_profile_fixture

import json
import logging
from pathlib import Path

import pytest

from tests.active_speaker_fixtures import isolated_candidate_bank as isolated_candidate_bank

pytestmark = pytest.mark.usefixtures("isolated_candidate_bank")

from jasper.active_speaker.state_paths import (
    BASELINE_PROFILE_STATE_ENV as STATE_PATH_ENV,
)
from jasper.active_speaker.graph.proof.loaded_graph import read_camilla_statefile_config_path
from jasper.camilla.client import CamillaConfigRejected, CamillaUnavailable
from jasper.fanin.coupling import DEFAULT_PLAYBACK_FORMAT
from jasper.sound.profile import SoundProfile, save_profile
from jasper.active_speaker.tune.apply.preference_eq import reconcile_current_dsp
from tests.active_speaker.tune.test_active_speaker_baseline_profile import (
    _draft,
    _dac8x_topology,
)
from tests.active_speaker_fixtures import declare_applied_fixture
from tests.sound_camilla_fixtures import FakeCamilla
from tests._log_events import event_fields
from jasper.output.topology_store import save_output_topology


# The width jts4's statefile was stuck at: the pre-#2601 narrow wire. The
# emitter now writes DEFAULT_PLAYBACK_FORMAT, so "did the reconcile converge?"
# is answerable by reading the format out of the config the statefile names.
STALE_PLAYBACK_FORMAT = "S16_LE"


class _DownCamilla:
    """CamillaDSP with nobody listening: every call refuses the connection."""

    def __init__(self) -> None:
        self.calls = 0

    async def get_config_file_path(self, *, best_effort: bool = False) -> str:
        self.calls += 1
        raise CamillaUnavailable("[Errno 111] Connection refused")

    async def set_config_file_path(
        self, path: str, *, best_effort: bool = False
    ) -> bool:
        raise AssertionError(
            "a stopped CamillaDSP was asked to load a config over the websocket"
        )


def _stale_sound_current(config_dir: Path) -> Path:
    """A JTS-generated graph at the PRE-flip wire width."""

    path = config_dir / "sound_current.yml"
    path.write_text(
        f"""---
# Auto-generated JTS DSP config (id=stale).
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
    format: {STALE_PLAYBACK_FORMAT}
  playback:
    type: Alsa
    channels: 2
    device: "hw:Loopback,0,0"
    format: {STALE_PLAYBACK_FORMAT}

filters:
  flat:
    type: Gain
    parameters: {{ gain: 0.0000, inverted: false, mute: false }}

mixers:
  master_gain:
    channels: {{ in: 2, out: 2 }}
    mapping: []

pipeline: []
""",
        encoding="utf-8",
    )
    return path


def _statefile_at(tmp_path: Path, monkeypatch, config_path: Path) -> Path:
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {config_path}\n", encoding="utf-8")
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(statefile))
    return statefile


def _sandbox_state(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JASPER_DSP_APPLY_STATE_PATH", str(tmp_path / "dsp.json"))
    monkeypatch.setenv("JASPER_SOUND_SETTINGS_PATH", str(tmp_path / "settings.json"))


def _flat_streambox(tmp_path: Path, monkeypatch):
    """jts4's passive shape: a stale generated graph with CamillaDSP down.

    Returns ``(stale_config, config_dir, statefile)``.
    """

    config_dir = tmp_path / "configs"
    config_dir.mkdir(parents=True, exist_ok=True)
    stale = _stale_sound_current(config_dir)
    statefile = _statefile_at(tmp_path, monkeypatch, stale)
    from tests.active_speaker_fixtures import _full_range_stereo

    topology_path = tmp_path / "output_topology.json"
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))
    save_output_topology(_full_range_stereo(), topology_path)
    _sandbox_state(tmp_path, monkeypatch)
    return stale, config_dir, statefile


def _roleful_box(tmp_path: Path, monkeypatch):
    topology = _dac8x_topology()
    draft = _draft(topology)
    config_dir = tmp_path / "configs"
    config_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_DIR", str(tmp_path / "sessions"))

    applied = declared_profile_fixture(
        topology,
        design_draft=draft,
        write=True,
        config_path=config_dir / "active_speaker_baseline.yml",
    )
    applied["status"] = "applied"
    candidate = Path(applied["config"]["path"])
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_BASELINE_CONFIG_PATH", str(config_dir / "active_speaker_baseline.yml"))
    declare_applied_fixture(monkeypatch, topology, applied)

    topology_path = tmp_path / "output_topology.json"
    topology_path.write_text(json.dumps(topology.to_dict()), encoding="utf-8")
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(topology_path))

    state_path = tmp_path / "active_speaker_baseline_profile.json"
    state_path.write_text(json.dumps(applied), encoding="utf-8")
    monkeypatch.setenv(STATE_PATH_ENV, str(state_path))

    statefile = _statefile_at(tmp_path, monkeypatch, candidate)
    _sandbox_state(tmp_path, monkeypatch)
    return candidate, config_dir, statefile


async def test_the_jts4_deploy_converges_instead_of_aborting(
    tmp_path: Path, monkeypatch, caplog,
):
    """THE REGRESSION PIN (#2664): camilla down + stale-width statefile."""

    stale, config_dir, statefile = _flat_streambox(tmp_path, monkeypatch)
    assert STALE_PLAYBACK_FORMAT in stale.read_text(encoding="utf-8")
    assert DEFAULT_PLAYBACK_FORMAT != STALE_PLAYBACK_FORMAT

    profile_path = tmp_path / "sound_profile.json"
    save_profile(SoundProfile(), profile_path)
    caplog.set_level(logging.INFO, logger="jasper.active_speaker.tune.apply.preference_eq")

    camilla = _DownCamilla()
    payload = await reconcile_current_dsp(
        profile_path=profile_path,
        config_dir=config_dir,
        camilla_factory=lambda: camilla,
    )

    assert payload["status"] == "reconciled", payload
    assert payload["transport"] == "statefile"
    assert camilla.calls == 1, "the websocket was retried instead of falling back"

    # THE HEAL: the config the box will boot now carries the current wire width.
    booted = read_camilla_statefile_config_path(statefile)
    assert booted is not None
    booted_text = Path(booted).read_text(encoding="utf-8")
    assert f"format: {DEFAULT_PLAYBACK_FORMAT}" in booted_text
    assert f"format: {STALE_PLAYBACK_FORMAT}" not in booted_text

    # Observable: one line, naming the transport that carried the pass.
    fields = event_fields(caplog, "sound.reconcile_current_dsp")
    assert fields["result"] == "reconciled"
    assert fields["transport"] == "statefile"


async def test_a_roleful_box_never_falls_back_to_the_flat_cutover(
    tmp_path: Path, monkeypatch,
):
    """THE HEARING-SAFETY PIN: the fallback moves transport, never selection."""

    candidate, config_dir, statefile = _roleful_box(tmp_path, monkeypatch)

    profile_path = tmp_path / "sound_profile.json"
    save_profile(SoundProfile(), profile_path)

    payload = await reconcile_current_dsp(
        profile_path=profile_path,
        config_dir=config_dir,
        camilla_factory=lambda: _DownCamilla(),
    )
    assert payload["transport"] == "statefile", payload

    booted = read_camilla_statefile_config_path(statefile)
    assert booted is not None
    # NOT the flat cutover. There is one now — the ring sibling collapsed into
    # it (ADR-0100) — and install removes the orphan, so naming the retired file
    # here would pin a shape no box can reach.
    assert Path(booted).name != "outputd-cutover.yml"
    # And what it DOES name is the roleful graph: the per-driver split mixer is
    # the structural signal the safety classifier itself keys on, so asserting
    # it here is asserting "still band-limited per driver", not "still a file".
    booted_text = Path(booted).read_text(encoding="utf-8")
    assert "split" in booted_text, booted_text[:400]
    assert payload["carrier_kind"] == "active", payload


async def test_a_live_camilla_that_rejects_a_config_is_not_treated_as_down(
    tmp_path: Path, monkeypatch,
):
    """``CamillaConfigRejected`` subclasses ``CamillaUnavailable`` — on purpose."""

    stale, config_dir, statefile = _flat_streambox(tmp_path, monkeypatch)
    before = statefile.read_bytes()

    class _RejectingCamilla:
        async def get_config_file_path(self, *, best_effort: bool = False) -> str:
            raise CamillaConfigRejected("invalid config: filter 'x' is unknown")

        async def set_config_file_path(
            self, path: str, *, best_effort: bool = False
        ) -> bool:  # pragma: no cover - never reached
            raise AssertionError("unreachable")

    profile_path = tmp_path / "sound_profile.json"
    save_profile(SoundProfile(), profile_path)

    with pytest.raises(CamillaConfigRejected):
        await reconcile_current_dsp(
            profile_path=profile_path,
            config_dir=config_dir,
            camilla_factory=lambda: _RejectingCamilla(),
        )

    # Nothing was converged behind the refusal.
    assert statefile.read_bytes() == before


async def test_a_live_camilla_still_reconciles_over_the_websocket(
    tmp_path: Path, monkeypatch,
):
    """The control: an ordinary deploy is unchanged by any of this."""

    stale, config_dir, statefile = _flat_streambox(tmp_path, monkeypatch)

    profile_path = tmp_path / "sound_profile.json"
    save_profile(SoundProfile(), profile_path)

    camilla = FakeCamilla(str(stale))
    payload = await reconcile_current_dsp(
        profile_path=profile_path,
        config_dir=config_dir,
        camilla_factory=lambda: camilla,
    )

    assert payload["status"] == "reconciled", payload
    assert payload["transport"] == "websocket"
    # The LIVE daemon was told to load it; the statefile is CamillaDSP's to
    # write in this direction, so the reconcile leaves it alone.
    assert camilla.loaded_path == str(config_dir / "sound_current.yml")
    assert read_camilla_statefile_config_path(statefile) == str(stale)
