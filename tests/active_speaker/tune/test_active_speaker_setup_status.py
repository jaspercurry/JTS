# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from tests.active_speaker_fixtures import isolated_candidate_bank as isolated_candidate_bank

from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("isolated_candidate_bank")

import jasper.active_speaker.tune.applied as baseline_mod
import jasper.active_speaker.tune.apply.status as setup_mod
from jasper.cli.doctor import active_speaker as doctor
from jasper.output.topology import OutputTopology, OutputTopologyError
from jasper.output.topology_store import save_output_topology
from tests.active_speaker_fixtures import (
    mono_output_topology,
)


def _active_topology() -> OutputTopology:
    return mono_output_topology(topology_name="Bench mono")


def _save_topology(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, topology) -> Path:
    path = tmp_path / "output_topology.json"
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(path))
    save_output_topology(topology, path)
    return path


def test_active_config_path_from_statefile_reads_through_canonical_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ticket 2.11: setup_status must delegate, not keep a second parser."""

    calls: list[str | Path | None] = []

    def fake_reader(path: str | Path | None = None) -> str | None:
        calls.append(path)
        return "/from/canonical/reader.yml"

    monkeypatch.setattr(setup_mod, "read_camilla_statefile_config_path", fake_reader)

    result = setup_mod.active_config_path_from_statefile("/some/statefile.yml")

    assert result == "/from/canonical/reader.yml"
    assert calls == ["/some/statefile.yml"]


def test_active_config_path_from_statefile_none_becomes_empty_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The canonical reader's ``None`` (not-found) folds to this wrapper's ``""``."""

    monkeypatch.setattr(
        setup_mod, "read_camilla_statefile_config_path", lambda path=None: None
    )

    assert setup_mod.active_config_path_from_statefile() == ""


# --- C3b-2: the two documented fail-closed branches ---
#
# The module docstring promises "an unreadable topology OR unreadable baseline
# profile returns a blocked snapshot instead of silently treating the speaker as
# ready." Both branches were asserted by no test, so a refactor that turned
# either catch fail-OPEN (e.g. returning volume_allowed=True) would silently
# unblock volume/mute/grouping on a misconfigured active speaker. These pin them.


def test_unreadable_topology_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise() -> OutputTopology:
        raise OutputTopologyError("topology JSON is corrupt")

    monkeypatch.setattr(setup_mod, "load_output_topology_strict", _raise)

    status = setup_mod.read_active_speaker_setup_status(
        active_config_path="/var/lib/camilladsp/configs/sound_current.yml",
    )

    assert status["active"] is None
    assert status["volume_allowed"] is False
    assert status["grouping_allowed"] is False
    assert status["safety_muted"] is True
    assert status["reason"] == "output_topology_unreadable"
    assert "output_topology_unreadable" in {
        issue["code"] for issue in status["issues"]
    }


@pytest.mark.parametrize("record", [b"\xff\xfe\x80", b"{cut off"])
def test_an_unreadable_applied_record_fails_closed_and_is_named(monkeypatch, tmp_path, record):
    _save_topology(monkeypatch, tmp_path, _active_topology())
    (tmp_path / "applied.json").write_bytes(record)
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE", str(tmp_path / "applied.json"))

    status = setup_mod.read_active_speaker_setup_status(active_config_path="/applied.yml")

    assert (status["reason"], status["volume_allowed"], status["grouping_allowed"]) == (
        "active_baseline_profile_unreadable", False, False)
    assert doctor.check_active_speaker_applied_graph().reason == doctor.REASON_SPEAKER_SETUP_UNREADABLE


def test_setup_binding_uses_the_banked_candidate_and_live_declaration(tmp_path, monkeypatch):
    from jasper.active_speaker.graph.layer_identity import active_layer_a_fingerprint
    from jasper.active_speaker.declaration.draft import load_design_draft
    from jasper.active_speaker.tune.compile import compile_tuning_graph, load_tuning_declaration
    from tests.apply_fixtures import prepare_candidate
    from jasper.sound.settings import saved_sound_layers
    from tests.web.test_correction_crossover_v2_endpoints import _seed_baseline_apply_environment, _run6_measured_candidate

    topology, preset = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    candidate = _run6_measured_candidate(preset)
    target = tmp_path / "applied.yml"
    applied = prepare_candidate(candidate, topology, target, design_draft=load_design_draft(topology=topology))
    applied["status"] = "applied"
    applied["recomposition_snapshot"]["corrections"] = {}
    preference_filters, trim_db = saved_sound_layers()
    expected = compile_tuning_graph(load_tuning_declaration(topology), candidate,
                                    preference_filters=preference_filters, output_trim_db=trim_db)
    assert target.read_text() == expected
    binding = setup_mod._applied_layer_a_binding(topology, applied_profile=applied,
        active_config_path=str(target))
    assert binding["status"] == "current"
    assert binding["expected_fingerprint"] == binding["loaded_fingerprint"] == active_layer_a_fingerprint(expected)


@pytest.mark.parametrize("applied", [False, True])
def test_the_graph_binding_cannot_change_the_output_permission(monkeypatch, tmp_path, applied):
    _save_topology(monkeypatch, tmp_path, _active_topology())
    path = tmp_path / "applied.yml"
    path.write_text("pipeline: []\n")
    saved = {"status": "applied", "config": {"path": str(path)}, "candidate_fingerprint": "saved-fp"} if applied else None
    monkeypatch.setattr(baseline_mod, "load_applied_baseline_profile_state", lambda path=None: saved)
    status = setup_mod.read_active_speaker_setup_status(active_config_path=str(path))
    readiness = setup_mod.read_active_speaker_setup_status(
        active_config_path=str(path), include_diagnostics=False,
    )
    assert status["protected_profile"].pop("layer_a_binding")["status"] == "unverifiable"
    assert status == readiness
    assert (status["volume_allowed"], status["grouping_allowed"]) == (applied, applied)
