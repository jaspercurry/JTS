# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One owner for the CamillaDSP statefile's ``config_path`` (issue #2848).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from jasper.audio_control import audio_runtime_plan as audio_plan
from jasper.active_speaker import environment as env_mod
from jasper.cli.doctor import correction as doctor_correction
from jasper.multiroom import leader_config
from jasper.platform.paths import DEFAULT_CAMILLA_STATEFILE, camilla_statefile


def _pipe_wired_config(tmp_path: Path) -> Path:
    """A REAL emitted leader config whose playback sink is the snapserver pipe."""

    from jasper.multiroom.snapfifo import SNAPFIFO
    from jasper.sound.camilla_yaml import emit_sound_config
    from jasper.sound.profile import SoundProfile

    config = tmp_path / "grouping_leader.yml"
    config.write_text(
        emit_sound_config(
            SoundProfile(enabled=False),
            enable_rate_adjust=False,
            playback_pipe_path=SNAPFIFO,
        )
    )
    return config


def test_every_folded_reader_resolves_one_statefile_fixture_identically(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """One statefile on disk; four readers; one answer.
    """

    from jasper.multiroom.snapfifo import SNAPFIFO

    config = _pipe_wired_config(tmp_path)
    statefile = tmp_path / "outputd-statefile.yml"
    statefile.write_text(f"config_path: {config}\n")
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", str(statefile))

    # The runtime plan does not carry `correction_config_path`, but
    # `camilla_config_hash` is derived from it, so the fixture's own content hash
    # is proof the plan resolved this statefile and not another.
    plan = audio_plan.build_audio_runtime_plan_from_system(
        base_env_path=str(tmp_path / "base.env"),
        outputd_env_path=str(tmp_path / "outputd.env"),
        fanin_env_path=str(tmp_path / "fanin.env"),
        grouping_env_path=str(tmp_path / "grouping.env"),
        overrides_path=str(tmp_path / "overrides.json"),
        output_hardware_state_path=str(tmp_path / "output_hardware.json"),
    )
    config_hash = audio_plan.camilla_config_hash_for_path(str(config))
    assert config_hash not in ("", "missing", "unreadable")

    # One assertion over all four, so a broken parse names every reader it broke
    # instead of stopping at whichever happens to be checked first.
    assert {
        "environment (canonical)": env_mod.read_camilla_statefile_config_path(),
        "doctor": doctor_correction.active_camilla_config_path(),
        "runtime plan": plan.camilla_config_hash,
        "leader pipe": leader_config.active_leader_pipe_path(),
    } == {
        "environment (canonical)": str(config),
        "doctor": (statefile, str(config)),
        "runtime plan": config_hash,
        "leader pipe": SNAPFIFO,
    }


def test_doctor_delegates_to_the_canonical_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reintroduced private parser in the doctor would not observe this fake.
    """

    calls: list[str | Path | None] = []

    def fake_reader(path: str | Path | None = None) -> str | None:
        calls.append(path)
        return "/from/canonical/reader.yml"

    monkeypatch.setattr(
        doctor_correction, "camilla_statefile", lambda path=None: Path("/fake/sf.yml")
    )
    monkeypatch.setattr(
        doctor_correction, "read_camilla_statefile_config_path", fake_reader
    )

    assert doctor_correction.active_camilla_config_path() == (
        Path("/fake/sf.yml"),
        "/from/canonical/reader.yml",
    )
    # The statefile the doctor names in its detail is the one it reads, not a
    # second resolution of the same override.
    assert calls == [Path("/fake/sf.yml")]


def test_runtime_plan_delegates_to_the_canonical_reader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The plan imports the reader lazily, so the patch target is ``environment``.
    """

    config = tmp_path / "from-the-reader.yml"
    config.write_text("# only the canonical reader can name this file\n")
    monkeypatch.setattr(
        env_mod, "read_camilla_statefile_config_path", lambda path=None: str(config)
    )

    plan = audio_plan.build_audio_runtime_plan_from_system(
        base_env_path=str(tmp_path / "base.env"),
        outputd_env_path=str(tmp_path / "outputd.env"),
        fanin_env_path=str(tmp_path / "fanin.env"),
        grouping_env_path=str(tmp_path / "grouping.env"),
        overrides_path=str(tmp_path / "overrides.json"),
        output_hardware_state_path=str(tmp_path / "output_hardware.json"),
    )

    assert plan.camilla_config_hash == audio_plan.camilla_config_hash_for_path(
        str(config)
    )


def test_converge_passes_the_owner_resolved_statefile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """``--statefile`` and the check it guards must name ONE statefile.
    """

    from jasper.fanin import converge

    seen: list[list[str]] = []

    def fake_main(argv: list[str]) -> int:
        seen.append(list(argv))
        return 0

    monkeypatch.setattr("jasper.cli.active_speaker.main", fake_main)

    override = str(tmp_path / "override.yml")
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", override)
    converge._reemit_graph_at_ring()
    assert seen == [
        ["baseline-reemit", "--endpoint", "ring", "--statefile", override]
    ]

    seen.clear()
    monkeypatch.setenv("JASPER_CAMILLA_STATEFILE", "")
    converge._reemit_graph_at_ring()
    assert seen == [
        ["baseline-reemit", "--endpoint", "ring", "--statefile", str(DEFAULT_CAMILLA_STATEFILE)]
    ]
    assert camilla_statefile() == DEFAULT_CAMILLA_STATEFILE


def test_leader_pipe_path_delegates_to_the_canonical_reader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Same lazy-import patch target as the plan, and the ``None`` contract.
    """

    from jasper.multiroom.snapfifo import SNAPFIFO

    config = _pipe_wired_config(tmp_path)
    monkeypatch.setattr(
        env_mod, "read_camilla_statefile_config_path", lambda path=None: str(config)
    )
    assert leader_config.active_leader_pipe_path() == SNAPFIFO

    monkeypatch.setattr(
        env_mod, "read_camilla_statefile_config_path", lambda path=None: None
    )
    assert leader_config.active_leader_pipe_path() == ""
