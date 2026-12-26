# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The runtime CHOKEPOINT wiring: ``reconcile_current_dsp`` (and, by the same
seam, ``load_profile_config``) must thread the SHARED fan-in→Camilla coupling
kwargs into ``carrier.reemit``.
See ADR-0100.
"""
from __future__ import annotations

import asyncio

import pytest

from jasper.active_speaker.tune.apply import preference_eq
from jasper.active_speaker.tune.apply.carrier import ReemitResult

from tests.sound_camilla_fixtures import FakeCamilla

from .fanin_env_fixtures import declare_fanin_env
from jasper.output.topology_store import save_output_topology


@pytest.fixture(autouse=True)
def _saved_passive_layout(tmp_path, monkeypatch):
    """Runtime coupling tests exercise a flat DAC graph intentionally."""
    from tests.active_speaker_fixtures import _full_range_stereo

    path = tmp_path / "output_topology.json"
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(path))
    save_output_topology(_full_range_stereo(), path)


def _capture_reemit_coupling(monkeypatch, tmp_path):
    declare_fanin_env(monkeypatch, tmp_path, "")

    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    current = config_dir / "sound_current.yml"
    current.write_text("# loaded\n")

    seen: dict[str, object] = {}

    class _FakeCarrier:
        kind = "base_flat"

        def destination(self, result, config_dir, **kwargs):
            return current

        def reemit(self, profile, **kwargs):
            seen["fanin_coupling_capture_kwargs"] = kwargs.get(
                "fanin_coupling_capture_kwargs"
            )
            # room_peq_count=0 + a flat profile + 0 trim: nothing to EQ.
            return ReemitResult(yaml="# dry\n", room_peq_count=0)

    monkeypatch.setattr(
        "jasper.active_speaker.tune.apply.carrier.carrier_for_loaded_config",
        lambda *a, **k: _FakeCarrier(),
    )
    # A flat profile + no settings => sound_filter_count 0, trim 0.0 => noop.
    monkeypatch.setattr(preference_eq, "load_profile", lambda *a, **k: runtime_flat_profile())
    monkeypatch.setattr(preference_eq, "build_sound_filters", lambda profile: ())
    monkeypatch.setattr(preference_eq, "output_trim_db", lambda profile, settings: 0.0)
    monkeypatch.setattr(preference_eq, "load_sound_settings", lambda *a, **k: object())

    # The ring kwargs SKIP the flat-profile noop so the apply actually writes
    # the shared topology. Spy load_profile_config (the apply reconcile
    # delegates to) to prove it is reached.
    class _ApplyState:
        active_config_path = "applied.yml"
        room_peq_count = 0

        def to_dict(self):
            return {}

    async def _spy_apply(*a, **k):
        seen["apply_called"] = True
        return _ApplyState(), "applied.yml", None

    monkeypatch.setattr(preference_eq, "load_profile_config", _spy_apply)

    result = asyncio.run(
        preference_eq.reconcile_current_dsp(
            config_dir=config_dir,
            camilla_factory=lambda: FakeCamilla(str(current)),
        )
    )
    return result, seen


def runtime_flat_profile():
    from jasper.sound.profile import SoundProfile

    return SoundProfile(enabled=False)


def test_reconcile_with_no_coupling_env_still_passes_the_ring_kwargs(
    monkeypatch, tmp_path
):
    """THE CHOKEPOINT half of ADR-0100's unconditional capture seam."""
    result, seen = _capture_reemit_coupling(monkeypatch, tmp_path)
    kwargs = seen["fanin_coupling_capture_kwargs"]
    assert kwargs["capture_device"] == "jts_ring_capture"
    assert kwargs["playback_device"] == "jts_ring_playback"
    assert result["status"] == "reconciled"
    assert seen["apply_called"] is True
