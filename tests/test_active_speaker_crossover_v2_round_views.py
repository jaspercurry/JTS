# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from jasper.active_speaker.diagnosis.view_catalog import ARTIFACT_BY_VIEW
from jasper.audio_measurement.evidence_reasons import REASON_UNREADABLE, REASON_UNWRITABLE
from jasper.active_speaker.takes.round_inputs import round_inputs
from jasper.active_speaker.plan.vocabulary import POSITION_EVIDENCE_KIND

from jasper.active_speaker.takes import round_inputs as round_inputs_mod
from jasper.active_speaker.crossover.candidate_ladder import REFUSE_NO_LADDER
from jasper.active_speaker.plan.phases import PHASE_LATERAL
from jasper.active_speaker.takes.round_inputs import RoundViewsError
from jasper.active_speaker.diagnosis.gate_sweep import REFUSE_SINGLE_POSE
from jasper.active_speaker.takes.captures import REFUSE_CAPTURE_UNREADABLE, REFUSE_NO_CAPTURES
from jasper.active_speaker.plan.programs import PURPOSE_SPEAKER
from jasper.cli import tune

from tests.crossover_v2_banked_round import bank_measure_round, store_banked_evidence
from tests.crossover_v2_fixtures import CAPTURE_RECORDS, bank_capture_round
from tests.run_manifest_fixture import manifest_set, write_bundle_manifest, write_manifest
# The gate sweep's own pose IRs, so a deconvolved round has a known answer here too.
from tests.test_crossover_v2_gate_sweep import _pose_ir

#: A live session bundle resolves three inputs to on-speaker absolute paths; no test may read
#: them from the box that runs pytest.
pytestmark = pytest.mark.usefixtures("no_real_pi_paths")

GRID = np.geomspace(280.0, 16000.0, 90)


def _make_round_dir(tmp_path: Path, name: str, *, take: bool = False) -> Path:
    """The tree that ``rounds.bank.bank_round`` makes; ``take`` adds one design-axis take."""
    round_dir = tmp_path / name
    session_dir = round_dir / "bundle" / "sess1"
    capture_dir = session_dir / "evidence/v1/artifacts/crossover_v2" / "cap1"
    capture_dir.mkdir(parents=True)

    (session_dir / "info.json").write_text(json.dumps({
        "kind": "jts_active_speaker_commissioning_bundle",
        "session_id": "sess1", "state": "closed", "started_at": 1.0,
        "placement": {"policy_id": "driver_same_distance_v1", "acknowledged": True},
        "fingerprints": {
            "topology_id": "default", "topology_fingerprint": "abc123",
            "output_assignments": [],
            "graph_fingerprint": None,
            "mic": {"calibration_id": "", "calibration_sha256": None},
            "build_sha": "deadbeef",
        },
    }))
    if take:
        (capture_dir / "positions").mkdir()
        (capture_dir / "positions" / "take_0001.json").write_text(json.dumps({
            "kind": POSITION_EVIDENCE_KIND, "phase": "measure", "take_id": "take_0001",
            "measurement_purpose": PURPOSE_SPEAKER, "position_deg": 0, "vertical_deg": 0, "pose_kind": "bearing",
            "curves": [_summed_curve(GRID, np.full(GRID.shape, -20.0))],
        }))
    write_manifest(round_dir)
    store_banked_evidence(round_dir)
    return round_dir


@pytest.mark.parametrize("live", [False, True])
def test_a_round_loads_from_its_banked_tree_or_from_the_live_bundle(
    tmp_path, live
):
    """See #3498 and #2882."""
    round_dir = _make_round_dir(tmp_path, "r1")
    session_dir = round_dir / "bundle" / "sess1"

    loaded = round_inputs(session_dir if live else round_dir)

    assert loaded.banked is not live
    assert loaded.session_dir == session_dir
    assert loaded.session_dir == session_dir


def test_a_directory_of_neither_shape_refuses(tmp_path):
    """This module's own error type lets the CLI's load stage catch it."""
    neither = tmp_path / "neither"
    neither.mkdir()
    with pytest.raises(RoundViewsError):
        round_inputs(neither)


def test_round_inputs_refuses_multiple_bundle_sessions(tmp_path):
    round_dir = _make_round_dir(tmp_path, "r1")
    (round_dir / "bundle" / "second_session").mkdir()
    with pytest.raises(RoundViewsError, match="expected exactly one"):
        round_inputs(round_dir)


def test_cli_frequency_writes_the_shared_web_contract(tmp_path):

    round_dir = _make_round_dir(tmp_path, "r1", take=True)
    rc = tune.main(["view", "frequency", "--round", str(round_dir)])

    assert rc == 0
    payload = json.loads((round_dir / "frequency_view.json").read_text())
    assert payload["schema"] == "jts_frequency_view/5"
    assert payload["runs"][0]["series"][0]["kind"] == "measurement"


def test_cli_frequency_accepts_a_standalone_analysis_document(tmp_path):

    source = tmp_path / "analysis.json"
    source.write_text(json.dumps({
        "analysis": {
            "summed_response": {
                "freqs_hz": [100.0, 1000.0],
                "magnitude_db": [-24.0, -23.0],
            },
        },
    }))

    assert tune.main(["view", "frequency", "--round", str(source)]) == 0
    payload = json.loads((tmp_path / "frequency_view.json").read_text())
    assert payload["runs"][0]["id"] == "analysis"
    assert payload["runs"][0]["series"][0]["kind"] == "analysis"


def test_cli_frequency_rejects_a_json_document_without_curves(tmp_path, capsys):
    from jasper.cli import round_views as cli

    source = tmp_path / "notes.json"
    source.write_text(json.dumps({"notes": "not a measurement"}))

    assert tune.main(["view", "frequency", "--round", str(source)]) == cli.EXIT_UNREADABLE
    assert json.loads(capsys.readouterr().out)["status"] == "unreadable"


def test_cli_reports_the_unreadable_exit_on_an_unreadable_round(tmp_path, capsys):
    from jasper.cli import round_views as cli

    rc = tune.main(["view", "--round", str(tmp_path / "nope")])
    assert rc == cli.EXIT_UNREADABLE
    assert json.loads(capsys.readouterr().out)["status"] == "unreadable"


def test_cli_reports_the_write_exit_when_the_view_cannot_be_written(tmp_path, capsys):
    """Its own exit code: this fault and an unreadable round send an operator to different places."""
    from jasper.cli import round_views as cli

    round_dir = _make_round_dir(tmp_path, "r1", take=True)

    rc = tune.main(["view", 
        "frequency", "--round", str(round_dir), "--out", str(tmp_path / "no-such-dir" / "o.json"),
    ])

    assert rc == cli.EXIT_WRITE_FAILED
    assert json.loads(capsys.readouterr().out)["status"] == "unwritable"


def test_a_payload_the_strict_writer_rejects_is_not_a_filesystem_problem(
    tmp_path, capsys, monkeypatch
):
    """The write stage claims ``OSError`` and nothing else."""
    from jasper.cli import round_views as cli

    round_dir = _make_round_dir(tmp_path, "r1", take=True)

    def _strict(*_args, **_kwargs):
        raise ValueError("Out of range float values are not JSON compliant")

    monkeypatch.setattr(cli._common, "write_report", _strict)

    rc = tune.main(["view", "frequency", "--round", str(round_dir)])

    assert rc == cli.EXIT_REFUSED
    assert json.loads(capsys.readouterr().out)["status"] == "refused"


def test_where_a_view_pointed_at_a_session_bundle_files_its_artifact(
    tmp_path, monkeypatch
):
    """Never inside the bundle itself."""
    round_dir = _make_round_dir(tmp_path, "r1")
    banked_bundle = round_dir / "bundle" / "sess1"
    # The on-speaker shape: /var/lib/jasper/active_speaker/sessions/<id>.
    sessions = tmp_path / "daemon" / "sessions"
    sessions.mkdir(parents=True)
    live = sessions / "live-1"
    (_make_round_dir(tmp_path / "other", "r2")
     / "bundle" / "sess1").rename(live)
    here = tmp_path / "cwd"
    here.mkdir()
    monkeypatch.chdir(here)

    for bundle, home in ((banked_bundle, round_dir / "view.json"), (live, here / "live-1-view.json")):
        assert round_inputs_mod.default_out(round_inputs_mod.round_inputs(bundle), bundle, "view.json") == home


def _longest_numeric_list(node: Any) -> int:
    if isinstance(node, list):
        numbers = all(
            isinstance(item, (int, float)) and not isinstance(item, bool)
            for item in node
        )
        return max([
            len(node) if node and numbers else 0,
            *(_longest_numeric_list(item) for item in node),
        ])
    if isinstance(node, dict):
        return max([0, *(_longest_numeric_list(value) for value in node.values())])
    return 0


def test_a_view_answers_on_stdout_and_leaves_the_curves_in_its_artifact(tmp_path, capsys):
    from jasper.cli import round_views as cli

    round_dir = _make_round_dir(tmp_path, "r1", take=True)

    assert tune.main(["view", "frequency", "--round", str(round_dir)]) == cli.EXIT_OK

    answer = json.loads(capsys.readouterr().out)
    assert answer["view"] == "frequency"
    # Only a failure carries ``status``.
    assert "status" not in answer
    written = Path(answer["out"])
    assert written.is_file()
    assert written.stat().st_size == answer["bytes"]
    assert _longest_numeric_list(answer) <= 16


def _bank_lateral_pose(
    session_dir: Path, *, take_id: str, position_deg: int,
    curves: list[dict[str, Any]], vertical_deg: int = 0,
    capture: str = "wired-TEST", candidate_id: str = "",
) -> None:
    """The shape of a real take file, without the retention engine."""
    positions_dir = (
        session_dir / "evidence/v1/artifacts/crossover_v2" / capture / "positions"
    )
    positions_dir.mkdir(parents=True, exist_ok=True)
    (positions_dir / f"{take_id}.json").write_text(json.dumps({
        "kind": POSITION_EVIDENCE_KIND,
        "phase": PHASE_LATERAL,
        "measurement_purpose": PURPOSE_SPEAKER,
        "position_deg": position_deg,
        "vertical_deg": vertical_deg,
        "pose_kind": "bearing",
        "candidate_id": candidate_id,
        "curves": curves,
    }))
    write_bundle_manifest(session_dir)


def _summed_curve(freqs_hz: np.ndarray, magnitude_db: np.ndarray) -> dict[str, Any]:
    return {
        "role": "summed",
        "band_hz": [20.0, 20000.0],
        "freqs_hz": [float(v) for v in freqs_hz],
        "magnitude_db": [float(v) for v in magnitude_db],
        "sample_db": [float(v) for v in magnitude_db],
        "phase_deg": [0.0] * len(freqs_hz),
        "window": "ungated",
    }


@pytest.fixture
def gate_sweep_round(tmp_path):
    root = bank_capture_round(tmp_path, [_pose_ir(i, late_copy_ms=8.0) for i in range(3)])
    bundle = root / "bundle/b0"
    records = []
    for i, path in enumerate(sorted((bundle / CAPTURE_RECORDS).glob("*.json"))):
        record = json.loads(path.read_text())
        record["level_db"] = -30.0 if i < 2 else -20.0
        path.write_text(json.dumps(record))
        records.append((str(path.relative_to(bundle)), record))
    write_manifest(root, groups=[manifest_set(records[:2], set_id="first"), manifest_set(records[2:], set_id="second")])
    return root


@pytest.mark.parametrize("set_id,ids", [(None, None), ("first", ("cloud_verify_00", "cloud_verify_01"))])
def test_cli_gate_sweep_writes_its_report_beside_the_round(gate_sweep_round, set_id, ids):
    from jasper.cli import round_views as cli
    from jasper.cli._report import render_report
    from jasper.active_speaker.diagnosis.gate_sweep import sweep_round

    expected = {**sweep_round(gate_sweep_round, rungs_ms=[5, 20], take_ids=ids),
                "schema": ARTIFACT_BY_VIEW["sweep --scope round"].schema}
    flags = ["--set", set_id] if set_id else []
    rc = tune.main(["view", "sweep", "--scope", "round", "--round", str(gate_sweep_round), "--rungs-ms", "5", "20", *flags])
    assert rc == cli.EXIT_OK
    path = gate_sweep_round / (f"gate_sweep-{set_id}.json" if set_id else "gate_sweep.json")
    assert path.read_bytes() == (render_report(expected) + "\n").encode()
    assert {pose["capture_id"] for pose in expected["poses"]} == set(ids or ("cloud_verify_00", "cloud_verify_01", "cloud_verify_02"))


def test_cli_gate_sweep_out_puts_the_report_where_it_is_told(
    gate_sweep_round, tmp_path
):
    from jasper.cli import round_views as cli

    elsewhere = tmp_path / "sweep.json"
    rc = tune.main(
        ["view", "sweep", "--scope", "round", "--round", str(gate_sweep_round), "--rungs-ms", "5", "20",
         "--out", str(elsewhere)]
    )

    assert rc == cli.EXIT_OK
    assert elsewhere.is_file()
    assert not (
        gate_sweep_round / ARTIFACT_BY_VIEW["sweep --scope round"].artifact
    ).exists()


def test_cli_gate_sweep_at_hz_reports_the_named_bin(gate_sweep_round):
    from jasper.cli import round_views as cli

    rc = tune.main(
        ["view", "sweep", "--scope", "round", "--round", str(gate_sweep_round), "--rungs-ms", "5", "20",
         "--at-hz", "800"]
    )

    assert rc == cli.EXIT_OK
    report = json.loads(
        (gate_sweep_round / ARTIFACT_BY_VIEW["sweep --scope round"].artifact).read_text()
    )
    (feature,) = report["features"]
    assert feature["requested_hz"] == 800.0


@pytest.mark.parametrize("view, argv", [("sweep", []), ("sweep", ["--scope", "round"]), ("sweep", ["--scope", "take"]),
                                        ("sweep", ["--scope", "take", "--take", "t"]), ("impulse", []),
                                        ("group-delay", []), ("decay", []), ("compare", []),
                                        ("compare", ["--b-round", "<captured>"]),
                                        ("compare", ["--b-round", "<captured>", "--a-take", "x"])])
def test_a_view_of_a_round_with_no_capture_refuses_that_first_and_leads_to_its_facts(tmp_path, capsys, view, argv):
    """This refusal comes before any about scope, set or take."""
    from jasper.cli import round_views as cli

    root = bank_measure_round(tmp_path)
    captured = bank_capture_round(tmp_path / "b", [_pose_ir(0, late_copy_ms=8.0)]) if "<captured>" in argv else None
    argv = [str(captured) if one == "<captured>" else one for one in argv]
    assert tune.main(["view", view, "--round", str(root), *argv]) == cli.EXIT_REFUSED

    payload = json.loads(capsys.readouterr().out)
    assert (payload["status"], payload["code"]) == ("refused", REFUSE_NO_CAPTURES)
    # With two rounds, the refusal cannot say whose facts to read, so it keeps its own next call.
    if captured is None:
        assert [shlex.split(one["call"])[2:] for one in payload["next"]] == [["facts", "--round", root.name]]


@pytest.mark.parametrize("bad", [1, 2])
def test_cli_gate_sweep_names_the_captures_it_left_out(gate_sweep_round, capsys, bad):
    """The sweep still answers while two poses remain."""
    from jasper.cli import round_views as cli

    records = sorted((gate_sweep_round / "bundle/b0" / CAPTURE_RECORDS).glob("*.json"))[:bad]
    for record in records:
        (gate_sweep_round / "bundle/b0" / json.loads(record.read_text())["impulses"]["path"]).unlink()
    omitted = [
        {"capture_id": record.stem, "sidecar": record.name, "reason": REFUSE_CAPTURE_UNREADABLE}
        for record in records
    ]
    rc = tune.main(["view", "sweep", "--scope", "round", "--round", str(gate_sweep_round), "--rungs-ms", "5", "20"])

    payload = json.loads(capsys.readouterr().out)
    if bad == 1:
        assert rc == cli.EXIT_OK
        assert (payload["poses"], payload["omitted"]) == (2, omitted)
        artifact = gate_sweep_round / ARTIFACT_BY_VIEW["sweep --scope round"].artifact
        assert json.loads(artifact.read_text())["omitted"] == omitted
    else:
        assert rc == cli.EXIT_REFUSED
        assert payload["code"] == REFUSE_SINGLE_POSE
        assert [shlex.split(one["call"])[2:] for one in payload["next"]] == [["facts", "--round", gate_sweep_round.name]]
        assert payload["evidence"]["omitted"] == omitted


@pytest.mark.parametrize(
    "argv", [["--rungs-ms", "7"], ["--at-hz", "100"]],
    ids=["one-rung-ladder", "bin-off-the-analysis-grid"],
)
def test_cli_gate_sweep_an_unusable_request_is_the_unreadable_exit(
    gate_sweep_round, capsys, argv
):
    from jasper.cli import round_views as cli
    rc = tune.main(["view", "sweep", "--scope", "round", "--round", str(gate_sweep_round), *argv])

    assert rc == cli.EXIT_UNREADABLE
    assert not (
        gate_sweep_round / ARTIFACT_BY_VIEW["sweep --scope round"].artifact
    ).exists()
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "unreadable"
    assert payload["code"] == REASON_UNREADABLE


def test_cli_gate_sweep_an_unwritable_out_is_the_write_exit(gate_sweep_round, capsys):
    from jasper.cli import round_views as cli

    blocker = gate_sweep_round / "not-a-dir"
    blocker.write_text("")

    rc = tune.main(
        ["view", "sweep", "--scope", "round", "--round", str(gate_sweep_round), "--rungs-ms", "5", "20",
         "--out", str(blocker / "x.json")]
    )

    assert rc == cli.EXIT_WRITE_FAILED
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "unwritable"
    assert payload["code"] == REASON_UNWRITABLE


def test_cli_candidates_publishes_the_ladders_named_refusal(tmp_path, capsys):
    """The verb publishes the engine's own refusal name, not that of a caught ``Exception``."""
    from jasper.cli import round_views as cli

    assert tune.main(
        ["view", "candidates", "--round", str(bank_measure_round(tmp_path))]
    ) == cli.EXIT_REFUSED

    record = json.loads(capsys.readouterr().out)
    assert record["status"] == "refused"
    assert record["code"] == REFUSE_NO_LADDER
