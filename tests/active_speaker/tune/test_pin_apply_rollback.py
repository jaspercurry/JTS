# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.web import correction_crossover_v2_state as v2state
from tests.web.test_correction_crossover_endpoints import (
    _seed_baseline_apply_environment, _bg_run_async, _apply, _FakeApplyAndVolumeCam,
    _boosting_candidate,
)

import json
from pathlib import Path

from jasper.active_speaker.tune import applied as tune_applied

import pytest
import yaml


@pytest.fixture(autouse=True)
def _isolated_v2_state(tmp_path):
    v2state.set_state_path_for_tests(tmp_path / "v2_state.json")
    yield
    v2state.set_state_path_for_tests(None)


_DISPLACED_GAIN = "    type: Gain\n    parameters: { gain: -2.5000, inverted: false, mute: false }\n"


@pytest.mark.parametrize(("displaced_text", "displaced_db"), [
    pytest.param(f"filters:\n  active_baseline_headroom:\n{_DISPLACED_GAIN}", 2.5, id="charged"),
    pytest.param(f"filters:\n  as_woofer_gain:\n{_DISPLACED_GAIN}", 0.0, id="no-filter"),
    pytest.param(f"filters:\n  active_baseline_headroom:\n{_DISPLACED_GAIN.replace('-2.5000', 'nan')}", 0.0,
                 id="malformed"),
    pytest.param(None, 0.0, id="no-file"),
])
def test_the_declared_offset_is_the_move_of_the_two_graphs_written_charges(
    monkeypatch, tmp_path, displaced_text, displaced_db,
):
    """#1811 and ADR-0385: the displaced graph's written charge less the new
    graph's. A displaced graph with no readable headroom filter, or no file,
    charged nothing, and the apply goes ahead."""
    _topology, preset = _seed_baseline_apply_environment(monkeypatch, tmp_path)
    displaced = tmp_path / "displaced.yml"
    if displaced_text is not None:
        displaced.write_text(displaced_text, encoding="utf-8")
    (tmp_path / "baseline_profile.json").write_text(json.dumps({
        "artifact_schema_version": tune_applied.SCHEMA_VERSION, "kind": tune_applied.BASELINE_PROFILE_KIND,
        "status": "applied", "config": {"path": str(displaced)},
    }), encoding="utf-8")
    candidate = _boosting_candidate(preset, boost_db=6.0)

    payload = _apply({"expected_candidate_fingerprint": candidate.fingerprint, "candidate": candidate.to_dict()},
                     _bg_run_async, _FakeApplyAndVolumeCam)

    assert payload["status"] == "applied", payload.get("issues")
    new_path = tune_applied.load_applied_baseline_profile_state()["config"]["path"]
    new_db = -yaml.safe_load(Path(new_path).read_text())["filters"]["active_baseline_headroom"]["parameters"]["gain"]
    assert new_db > 0.0
    assert payload["expected_post_apply_offset_db"] == pytest.approx(displaced_db - new_db, abs=1e-3)
