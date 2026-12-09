# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Banked take records: where they live, and the pose a reader pairs."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from jasper.active_speaker.crossover_v2.evidence_packet.positions import banked_takes
from jasper.active_speaker.crossover_v2.journey import PHASE_LATERAL
from jasper.active_speaker.crossover_v2.position_cycle import (
    POSITION_EVIDENCE_KIND,
    read_lateral_take,
    select_pose_curve_pair,
)
from jasper.active_speaker.measurement_programs import PURPOSE_SPEAKER
from jasper.active_speaker.crossover_v2.spatial import (
    MARK_DISTANCE_M,
    POSITION_AXIS_HORIZONTAL,
    PositionGeometry,
)
from tests.crossover_v2_banked_round import (
    LateralPose,
    TakeClaim,
    lateral_pose_record,
)
from tests.run_manifest_fixture import write_manifest


def _record(
    index: int, position_deg: int, *, attempt: int = 1, vertical_deg: int = 0,
    candidate_id: str = "",
) -> dict:
    """One take, built by the shared take-record builder."""
    pose = LateralPose(
        pose_id=f"lateral_{index:02d}",
        index=index,
        attempt=attempt,
        prompt=f"{position_deg:+d} deg",
        role="onax" if position_deg == 0 else "offax",
        offset_cm=float(position_deg),
        at_mark=position_deg == 0,
        curves=(),
    )
    return lateral_pose_record(
        pose,
        geometry=PositionGeometry(
            POSITION_AXIS_HORIZONTAL, position_deg, MARK_DISTANCE_M, vertical_deg,
        ),
        lateral_consumer="forward_model",
        run_id="sess-1", graph_fingerprint="fp-applied",
        captured_at="2026-08-26T00:00:00Z",
        wav_sha256=f"sha-{index}-{attempt}",
        claim=TakeClaim(candidate_id=candidate_id),
    )


#: The banked layout, spelled out as a LITERAL on purpose: a fixture that
#: derived it from the reader's own path would agree with a wrong path.
#: ``test_the_fixture_tree_and_the_real_store_agree_on_the_layout`` binds it
#: to the actual writer.
_BANKED_ARTIFACTS = "evidence/v1/artifacts/crossover_v2"


def _bank(root: Path, records, *, capture: str = "capture-1") -> Path:
    """A banked round: ``<round>/bundle/<session>/evidence/v1/artifacts/crossover_v2/<capture>/positions/``."""
    positions = root / "bundle" / "sess-1" / _BANKED_ARTIFACTS / capture / "positions"
    positions.mkdir(parents=True, exist_ok=True)
    for record in records:
        payload = {
            "schema_version": 1,
            "kind": POSITION_EVIDENCE_KIND,
            "capture_session_id": capture,
            **record,
        }
        (positions / f"{record['take_id']}.json").write_text(json.dumps(payload))
    return root


@pytest.mark.parametrize("extra, expected", [
    ({"notes.json": json.dumps({"phase": PHASE_LATERAL})}, [("lateral_01_a01", "cand-a", 20)]),
    ({"lateral_03_a01.json": "{ truncated"}, [("lateral_01_a01", "cand-a", 20)]),
    ({"cloud_02_a01.json": json.dumps({"kind": POSITION_EVIDENCE_KIND, "phase": "cloud_measure",
                                       "take_id": "cloud_02_a01"})}, [("lateral_01_a01", "cand-a", 20)]),
    ({}, [("lateral_01_a01", "cand-a", 20)]),
], ids=["foreign_json", "corrupt_sidecar", "cloud_position", "carried_fields"])
def test_the_lateral_accept_rule_keeps_only_real_takes_and_their_fields(tmp_path, extra, expected):
    """``read_lateral_take`` refuses what is not a lateral take; ``banked_takes``
    drops those and keeps every good take beside them."""
    _bank(tmp_path, [_record(1, 7, vertical_deg=20, candidate_id="cand-a")])
    positions = tmp_path / "bundle" / "sess-1" / _BANKED_ARTIFACTS / "capture-1" / "positions"
    for name, text in extra.items():
        (positions / name).write_text(text)
    rows = [SimpleNamespace(path=path.relative_to(positions.parents[2]).as_posix(), phase=PHASE_LATERAL)
            for path in sorted(positions.iterdir())]

    takes = banked_takes(tmp_path / "bundle" / "sess-1", rows, PHASE_LATERAL, read_lateral_take)

    assert [(t["take_id"], t["candidate_id"], t["vertical_deg"]) for t in takes] == expected
    assert all(isinstance(t["position_deg"], int) for t in takes)


def test_the_evidence_packet_finds_a_record_the_REAL_store_wrote(tmp_path):
    """The packet's ``lateral_poses`` block reaches the sidecars from the
    session bundle; published through the REAL store, so a wrong subdirectory
    name cannot pass as a round with no bearings."""
    from jasper.active_speaker.bundles import open_bundle
    from jasper.active_speaker.commissioning_evidence_store import (
        CommissioningEvidenceStore,
    )
    from jasper.active_speaker.crossover_v2.evidence_packet import (
        build_crossover_evidence_packet,
    )
    from tests.active_speaker_fixtures import mono_output_topology

    info = open_bundle(
        mono_output_topology(mode="active_3_way"),
        calibration_id="calibration-test",
        sessions_dir=tmp_path / "sessions",
    )
    assert info is not None
    store = CommissioningEvidenceStore.open(
        info["bundle_dir"], expected_session_id=info["session_id"],
    )
    capture, record = "cap1", _record(1, -22)
    store.publish_json_artifact(
        f"crossover_v2/{capture}/positions/{record['take_id']}.json",
        {
            "schema_version": 1,
            "kind": POSITION_EVIDENCE_KIND,
            "capture_session_id": capture,
            **record,
        },
    )

    block = build_crossover_evidence_packet(
        Path(info["bundle_dir"])
    )["lateral_poses"]

    assert block["status"] == "available"
    assert [take["take_id"] for take in block["takes"]] == [record["take_id"]]
    assert block["angles_deg"] == [-22]


def test_the_fixture_tree_and_the_real_store_agree_on_the_layout(tmp_path):
    """The fixture literal above is the same path the store actually writes."""
    from jasper.active_speaker.commissioning_evidence_store import _artifact_path

    written = _artifact_path("crossover_v2/capture-1/positions/lateral_01_a01.json")

    assert written == f"{_BANKED_ARTIFACTS}/capture-1/positions/lateral_01_a01.json"


# --------------------------------------------------------------------------- #
# the pose key: a bearing AND a height
# --------------------------------------------------------------------------- #


_BOTH_ROLES = [{"role": "woofer", "window": "gated"}, {"role": "tweeter", "window": "gated"}]


def _pose_bank(tmp_path: Path) -> Path:
    """One walk at 0 deg: a mark-height take, then a NEWER raised one."""
    speaker = {"measurement_purpose": PURPOSE_SPEAKER, "curves": _BOTH_ROLES}
    _bank(tmp_path, [{**_record(1, 0), **speaker}, {**_record(2, 0), "vertical_deg": 10, **speaker}])
    write_manifest(tmp_path)
    return tmp_path / "bundle" / "sess-1"


def test_the_design_axis_pair_is_the_mark_height_take_not_a_newer_raised_one(tmp_path):
    """A raised seat and a mark-height one share a bearing and are NOT the
    same pose.

    "Latest attempt wins" walks the takes at a pose newest-first, so a bearing-
    only key hands the newer raised take to the forward model and the delay
    landscape as their design-axis basis — the wrong measurement, silently.
    """
    found = select_pose_curve_pair(
        _pose_bank(tmp_path), phases=(PHASE_LATERAL,), position_deg=0, roles=("woofer", "tweeter"),
    )

    assert found is not None and Path(found.take.path).stem == "lateral_01_a01"
