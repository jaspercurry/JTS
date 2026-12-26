# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from pathlib import Path

import pytest

from jasper.active_speaker.declaration.reset import clear_active_speaker_setup_state
from jasper.audio_measurement.geometry import rig as measurement_geometry


@pytest.fixture(autouse=True)
def _declared_rig(monkeypatch, tmp_path: Path) -> Path:
    path = tmp_path / "geometry.json"
    monkeypatch.setattr(measurement_geometry, "DEFAULT_PATH", str(path))
    return path


_STATE_ENVS = {
    "JASPER_ACTIVE_SPEAKER_DESIGN_DRAFT_STATE": "design.json",
    "JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE": "baseline.json",
}


def _seed_state_paths(monkeypatch, tmp_path: Path) -> list[Path]:
    paths: list[Path] = []
    for env_name, filename in _STATE_ENVS.items():
        path = tmp_path / filename
        path.write_text('{"stale": true}\n', encoding="utf-8")
        monkeypatch.setenv(env_name, str(path))
        paths.append(path)
    rig = measurement_geometry.DeclaredGeometry(speaker_height_m=1.0, mic_height_m=1.2, distance_m=1.0)
    rig.save(measurement_geometry.DEFAULT_PATH)
    return [*paths, Path(measurement_geometry.DEFAULT_PATH)]


def test_clear_active_speaker_setup_state_removes_reset_owned_artifacts(
    monkeypatch,
    tmp_path: Path,
) -> None:
    """A new speaker is placed again: no take after the reset is gated by the
    old placement, which every take reads (#3665 item 10)."""
    paths = _seed_state_paths(monkeypatch, tmp_path)
    assert measurement_geometry.load_declared_geometry() is not None

    payload = clear_active_speaker_setup_state()

    assert payload["kind"] == "jts_active_speaker_setup_reset"
    assert payload["status"] == "cleared"
    assert len(payload["cleared"]) == len(paths)
    assert payload["errors"] == []
    assert all(not path.exists() for path in paths)
    assert measurement_geometry.load_declared_geometry() is None

    second = clear_active_speaker_setup_state()

    assert second["status"] == "cleared"
    assert second["cleared"] == []
    assert len(second["missing"]) == len(paths)
    assert second["errors"] == []


def test_a_file_the_reset_cannot_remove_blocks_only_its_own_entry(
    monkeypatch,
    tmp_path: Path,
) -> None:
    paths = _seed_state_paths(monkeypatch, tmp_path)
    paths[0].unlink()
    paths[0].mkdir()

    payload = clear_active_speaker_setup_state()

    assert payload["status"] == "partial"
    assert [entry["id"] for entry in payload["errors"]] == ["design_draft"]
    assert {entry["id"] for entry in payload["cleared"]} == {
        "baseline_profile",
        "measurement_geometry",
    }
