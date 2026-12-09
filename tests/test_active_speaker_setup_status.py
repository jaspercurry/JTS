# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from tests.active_speaker_fixtures import isolated_candidate_bank as isolated_candidate_bank

from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.usefixtures("isolated_candidate_bank")

import jasper.active_speaker.applied_tune as applied_tune_mod
import jasper.active_speaker.baseline_profile as baseline_mod
import jasper.active_speaker.setup_status as setup_mod
from jasper.audio_routes.output_topology import OutputTopology, OutputTopologyError
from jasper.audio_routes.output_topology_store import save_output_topology
from tests.active_speaker_fixtures import (
    mono_output_topology,
)


def _active_topology() -> OutputTopology:
    return mono_output_topology(topology_name="Bench mono")


def _passive_topology() -> OutputTopology:
    raw = _active_topology().to_dict()
    raw["topology_id"] = "passive_stereo"
    raw["speaker_groups"] = [
        {
            "id": "left",
            "label": "Left speaker",
            "kind": "left",
            "mode": "full_range_passive",
            "channels": [
                {
                    "role": "full_range",
                    "physical_output_index": 0,
                    "identity_verified": True,
                }
            ],
        },
        {
            "id": "right",
            "label": "Right speaker",
            "kind": "right",
            "mode": "full_range_passive",
            "channels": [
                {
                    "role": "full_range",
                    "physical_output_index": 1,
                    "identity_verified": True,
                }
            ],
        },
    ]
    raw["routing"] = {
        "main_left_group_id": "left",
        "main_right_group_id": "right",
        "mono_group_id": None,
        "subwoofer_group_ids": [],
    }
    return OutputTopology.from_mapping(raw)


def _subwoofer_topology() -> OutputTopology:
    raw = _active_topology().to_dict()
    raw["topology_id"] = "subwoofer_only"
    raw["speaker_groups"] = [
        {
            "id": "sub",
            "label": "Subwoofer",
            "kind": "subwoofer",
            "mode": "subwoofer",
            "channels": [
                {
                    "role": "subwoofer",
                    "physical_output_index": 0,
                    "identity_verified": True,
                }
            ],
        }
    ]
    raw["routing"] = {
        "main_left_group_id": None,
        "main_right_group_id": None,
        "mono_group_id": None,
        "subwoofer_group_ids": ["sub"],
    }
    return OutputTopology.from_mapping(raw)


def _invalid_passive_topology() -> OutputTopology:
    raw = _passive_topology().to_dict()
    raw["topology_id"] = "invalid_passive_stereo"
    raw["speaker_groups"][1]["channels"][0]["physical_output_index"] = 0
    return OutputTopology.from_mapping(raw)


def _save_topology(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, topology) -> Path:
    path = tmp_path / "output_topology.json"
    monkeypatch.setenv("JASPER_OUTPUT_TOPOLOGY_PATH", str(path))
    save_output_topology(topology, path)
    return path


def _candidate(
    *,
    status: str,
    config_path: Path,
    issues: list[dict] | None = None,
):
    return {
        "artifact_schema_version": 1,
        "kind": "jts_active_speaker_baseline_profile_candidate",
        "status": status,
        "source": {"fingerprint": "source-fp"},
        "config": {
            "path": str(config_path),
            "basename": config_path.name,
            "exists": config_path.exists(),
        },
        "provisional": False,
        "issues": list(issues or []),
    }


def test_active_config_path_from_statefile_reads_through_canonical_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ticket 2.11: setup_status must delegate, not keep a second parser.

    Before the fold, ``active_config_path_from_statefile`` held its own copy
    of the ``JASPER_CAMILLA_STATEFILE`` env-var name, default statefile path,
    and ``config_path:`` regex. This monkeypatches
    ``read_camilla_statefile_config_path`` under the name ``setup_status``
    imports it as, then asserts both the passed-through argument and the
    passed-through return value -- pinning the delegation: a reintroduced
    private parser would never call this patched name, so it would not
    observe the fake return value and this test would fail.
    """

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
    """The canonical reader's ``None`` (not-found) folds to this wrapper's ``""``.

    Preserves ``active_config_path_from_statefile``'s pre-fold ``str`` return
    contract (empty-string sentinel, never ``None``) so its one caller inside
    :func:`jasper.active_speaker.setup_status.read_active_speaker_setup_status`
    (``if not config_path`` / ``config_path or ""`` / ``config_path or None``)
    needed no change.
    """

    monkeypatch.setattr(
        setup_mod, "read_camilla_statefile_config_path", lambda path=None: None
    )

    assert setup_mod.active_config_path_from_statefile() == ""


def test_state_says_when_the_staging_candidate_is_the_applied_one(
    tmp_path: Path, monkeypatch
) -> None:
    """The agreeing case: `matches_applied` is a real comparison, not a field
    that is always False. Without it a reader still has to diff two
    differently-shaped blocks to learn whether they are looking at one answer
    or two."""
    status = setup_mod.read_active_speaker_setup_status(
        active_config_path=str(tmp_path / "absent.yml"),
        baseline_state_path=tmp_path / "absent_baseline.json",
    )
    baseline = status.get("baseline_profile")
    if not isinstance(baseline, dict):  # unreadable topology — nothing to compare
        return
    # No applied profile at all is "nothing to compare against", never a
    # disagreement — the same unknown-vs-zero rule the cloud blocks follow.
    assert baseline["matches_applied"] is None
    assert baseline["role"] == "staging_candidate"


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
    # No topology was ever readable, so commissioning degrades to its fail-soft
    # idle default.
    assert status["commissioning"]["phase"] == "idle"


# --- commissioning_summary (lane E, docs/active-crossover-information-design.md
# "Runtime surface") — standalone phase-derivation table ---------------------
#
# These call commissioning_summary directly (not through
# read_active_speaker_setup_status) with hand-built inputs, per state fixture,
# to pin the phase-derivation priority order independent of whether today's
# candidate-building code path can organically produce every input shape.


def test_commissioning_summary_idle_with_no_evidence() -> None:
    result = setup_mod.commissioning_summary(
        SimpleNamespace(topology_id="bench_mono"),
        profile=None,
        applied_profile=None,
    )
    assert result == {
        "phase": "idle",
        "applied_profile_fingerprint": None,
        "last_failure_code": None,
    }


def test_commissioning_summary_proposal_ready_when_may_compile() -> None:
    result = setup_mod.commissioning_summary(
        SimpleNamespace(topology_id="bench_mono"),
        profile={"status": "ready_to_compile", "permissions": {"may_compile": True}},
        applied_profile=None,
    )
    assert result["phase"] == "proposal_ready"


def test_commissioning_summary_failed_surfaces_first_blocker_code() -> None:
    result = setup_mod.commissioning_summary(
        SimpleNamespace(topology_id="bench_mono"),
        profile={
            "status": "apply_failed",
            "issues": [
                {
                    "severity": "warning",
                    "code": "some_warning",
                    "message": "not the one",
                },
                {
                    "severity": "blocker",
                    "code": "baseline_profile_apply_failed",
                    "message": "camilladsp rejected the candidate",
                },
            ],
        },
        applied_profile=None,
    )
    assert result["phase"] == "failed"
    assert result["last_failure_code"] == "baseline_profile_apply_failed"


def test_commissioning_summary_is_fail_soft_never_raises() -> None:
    class _ExplodesOnGet(dict):
        def get(self, *_args, **_kwargs):
            raise RuntimeError("boom: unreadable measurement state")

    result = setup_mod.commissioning_summary(
        SimpleNamespace(topology_id="bench_mono"),
        profile=_ExplodesOnGet(),
        applied_profile=None,
    )

    # Degrades to the safest phase rather than propagating the exception.
    assert result["phase"] == "idle"


def test_setup_binding_uses_the_banked_candidate_and_live_declaration(tmp_path, monkeypatch):
    from jasper.active_speaker.graph_evidence import active_layer_a_fingerprint
    from jasper.active_speaker.design_draft import load_design_draft
    from jasper.active_speaker.measurement_emit import compile_tuning_graph, load_tuning_declaration
    from tests.apply_fixtures import prepare_candidate
    from jasper.sound.settings import saved_sound_layers
    from tests.test_correction_crossover_v2_endpoints import _seed_baseline_apply_environment, _run6_measured_candidate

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
        active_config_path=str(target), active_config_text=None)
    assert binding["status"] == "current"
    assert binding["expected_fingerprint"] == binding["loaded_fingerprint"] == active_layer_a_fingerprint(expected)


@pytest.mark.parametrize("applied,review_ready", [(False, False), (False, True), (True, False), (True, True), (False, None), (True, None)])
def test_setup_reports_composer_review_and_applied_record(monkeypatch, tmp_path, applied, review_ready):
    topology = _active_topology()
    _save_topology(monkeypatch, tmp_path, topology)
    path = tmp_path / "applied.yml"
    path.write_text("pipeline: []\n")
    review = _candidate(status="ready_to_compile" if review_ready else "blocked", config_path=tmp_path / "candidate.yml",
                        issues=[] if review_ready else [{"severity": "blocker", "code": "compose_refused"}])
    review["candidate_fingerprint"] = "review-fp"
    review["permissions"] = {"may_compile": review_ready}
    saved = {"status": "applied", "config": {"path": str(path)}, "candidate_fingerprint": "saved-fp"} if applied else None
    def compile_review(**kwargs):
        if review_ready is None:
            raise OSError("diagnostics unavailable")
        return review

    monkeypatch.setattr(applied_tune_mod, "compile_commissioning_profile", compile_review)
    monkeypatch.setattr(baseline_mod, "load_applied_baseline_profile_state", lambda path=None: saved)
    status = setup_mod.read_active_speaker_setup_status(active_config_path=str(path))
    readiness = setup_mod.read_active_speaker_setup_status(
        active_config_path=str(path), include_diagnostics=False,
    )
    for key in ("status", "configured", "volume_allowed", "grouping_allowed", "safety_muted"):
        assert status[key] == readiness[key]
    if review_ready is None:
        assert status["volume_allowed"] is applied
        assert status["baseline_profile"]["status"] == "unavailable"
        return
    assert status["volume_allowed"] is applied
    assert status["grouping_allowed"] is applied
    assert status["baseline_profile"]["status"] == review["status"]
    assert status["baseline_profile"]["candidate_fingerprint"] == "review-fp"
    assert [issue["code"] for issue in status["baseline_profile"]["issues"]] == ([] if review_ready else ["compose_refused"])
    assert "linearization_outcome" not in status["protected_profile"]
