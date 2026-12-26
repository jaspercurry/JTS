# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Packet blocks over the shared synthetic commissioning bundle."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pytest

from jasper.active_speaker.crossover_v2.contracts import (
    MEASURE_KIND_CANDIDATE,
    MEASURE_KIND_KEY,
    POSITION_EVIDENCE_KIND,
)
from jasper.active_speaker.crossover_v2.evidence_packet.document import (
    NO_CANDIDATE_TAKES,
    build_crossover_evidence_packet,
)
from jasper.active_speaker.crossover_v2.round_inputs import round_artifact_dir
from jasper.active_speaker.crossover_v2.journey import PHASE_LATERAL
from jasper.audio_measurement.measurement_geometry import DECLARED_GEOMETRY_UNREADABLE

from tests.test_crossover_v2_blend_prescription import _bundle


def test_packet_json_bytes(tmp_path):
    # A plain-box packet carries no rear contract (report H R3).
    session = _bundle(tmp_path)
    packet = build_crossover_evidence_packet(session)
    assert sha256(json.dumps(packet, allow_nan=False).encode()).hexdigest() == (
        "448c80dc55dc4703acd69e9f6c61bfa5464a9c8fe9fe4aa951792cb980d8e22d")
    assert packet["packet_fingerprint"] == "bb8121184829245e050c03ec2c03d8609da75edf54bbead2057fe56c91d8666c"


def _bank_candidate_take(
    round_dir: Path, *, take_id: str, candidate_id: str, position_deg: int,
    phase: str | None = None,
) -> None:
    """One banked take carrying the candidate it measured."""
    positions = round_dir / "positions"
    positions.mkdir(parents=True, exist_ok=True)
    (positions / f"{take_id}.json").write_text(json.dumps({
        "kind": POSITION_EVIDENCE_KIND,
        MEASURE_KIND_KEY: MEASURE_KIND_CANDIDATE,
        "take_id": take_id,
        "candidate_id": candidate_id,
        "position_deg": position_deg,
        "vertical_deg": 0,
        "pose_kind": "bearing",
        **({"phase": phase} if phase is not None else {}),
    }))


def test_candidates_reads_absent_when_no_take_names_one(tmp_path):
    session = _bundle(tmp_path)
    packet = build_crossover_evidence_packet(session)
    assert (packet["candidates"]["status"], packet["candidates"]["reason"]) == ("unavailable", NO_CANDIDATE_TAKES)


def test_candidates_groups_the_takes_by_the_candidate_they_measured(tmp_path):
    session = _bundle(tmp_path)
    round_dir, _ = round_artifact_dir(session)
    assert round_dir is not None
    # Both producers: the engine's phase-less candidate record, and a walk
    # take that carries the lateral phase beside its candidate id.
    for take_id, candidate_id, deg, phase in (
        ("t1", "cand_b", 0, None),
        ("t2", "cand_a", 0, None),
        ("t3", "cand_a", -20, PHASE_LATERAL),
    ):
        _bank_candidate_take(
            round_dir, take_id=take_id, candidate_id=candidate_id,
            position_deg=deg, phase=phase,
        )
    packet = build_crossover_evidence_packet(session)
    block = packet["candidates"]
    assert block["status"] == "available"
    assert [row["candidate_id"] for row in block["candidates"]] == [
        "cand_a", "cand_b",
    ]
    assert block["candidates"][0]["n_takes"] == 2
    assert block["candidates"][0]["poses"] == [
        {"position_deg": -20, "vertical_deg": 0},
        {"position_deg": 0, "vertical_deg": 0},
    ]
    assert packet["packet_fingerprint"]


@pytest.mark.parametrize(
    "stored, room",
    [
        (
            json.dumps({
                "speaker_height_m": 0.9, "mic_height_m": 1.0,
                "distance_m": 1.05, "ceiling_height_m": 2.4,
            }),
            {
                "speaker_height_m": 0.9, "mic_height_m": 1.0,
                "distance_m": 1.05, "ceiling_height_m": 2.4,
            },
        ),
        (None, None),
        ("{ not a document", None),
    ],
    ids=["declared", "absent", "unreadable"],
)
def test_the_session_block_reads_the_declaration_the_caller_resolved(
    tmp_path, stored, room,
):
    """The room comes from the path the CALLER hands in, never an on-box read."""
    session = _bundle(tmp_path)
    declared = tmp_path / "declared-geometry.json"
    if stored is not None:
        declared.write_text(stored, encoding="utf-8")

    block = build_crossover_evidence_packet(
        session, declared_geometry_path=declared
    )["session"]["declared_geometry"]
    if room is not None:
        assert block == room
        return
    assert block["status"] == "unavailable"
    assert block["field"] == "declared_geometry"
    assert block["reason"] == ("source_absent" if stored is None else DECLARED_GEOMETRY_UNREADABLE)


def test_a_declaration_the_packet_cannot_read_names_its_refused_field(tmp_path):
    """A banked copy that carries ``front_wall_m`` stays unreadable, by name (ADR-0388)."""
    session = _bundle(tmp_path)
    declared = tmp_path / "declared-geometry.json"
    declared.write_text(json.dumps({"speaker_height_m": 0.9, "mic_height_m": 1.0, "distance_m": 1.05,
                                    "front_wall_m": 0.85}), encoding="utf-8")

    block = build_crossover_evidence_packet(session, declared_geometry_path=declared)["session"]["declared_geometry"]

    assert (block["status"], block["reason"], block["refused_field"]) == (
        "unavailable", DECLARED_GEOMETRY_UNREADABLE, "front_wall_m")


def test_an_unbanked_declaration_never_reads_the_machine_building_the_packet(
    tmp_path,
):
    """No path handed in means NO ROOM — not whatever this machine declares."""
    session = _bundle(tmp_path)

    block = build_crossover_evidence_packet(session)["session"]["declared_geometry"]

    assert block["status"] == "unavailable"
    assert block["reason"] == "source_absent"


def test_a_nan_incumbent_gain_serializes_to_null_not_a_bare_nan_token(tmp_path):
    """A non-finite applied gain must not leak an invalid ``NaN`` JSON token."""
    from jasper.active_speaker.baseline_profile import (
        BASELINE_PROFILE_KIND,
        SCHEMA_VERSION as PROFILE_SCHEMA_VERSION,
    )

    session = _bundle(tmp_path)
    applied = tmp_path / "applied-profile.json"
    applied.write_text(json.dumps({
        "artifact_schema_version": PROFILE_SCHEMA_VERSION,
        "kind": BASELINE_PROFILE_KIND,
        "status": "applied",
        "recomposition_snapshot": {
            "corrections": {
                "woofer": {
                    "gain_db": float("nan"), "delay_ms": 0.0, "inverted": False,
                },
            },
        },
    }))

    packet = build_crossover_evidence_packet(session, applied_profile_path=applied)

    assert packet["incumbent"]["trim"]["woofer"]["applied_db"] is None
    # allow_nan=False raises ValueError on any non-finite float anywhere in
    # the tree, so this is the round-trip proof, not just the one field.
    document = json.dumps(packet, allow_nan=False)
    reloaded = json.loads(document)
    assert reloaded["incumbent"]["trim"]["woofer"]["applied_db"] is None


def test_a_banked_draft_with_garbage_topology_keeps_the_packet_readable(tmp_path):
    session = _bundle(tmp_path)
    draft = tmp_path / "design-draft.json"
    draft.write_text(json.dumps({"topology": {"artifact_schema_version": -1},
                                "driver_safety_profile": {"targets": ["obsolete"]}}))
    packet = build_crossover_evidence_packet(session, driver_draft_path=draft)
    assert packet["drivers"] == {"status": "unavailable",
                                 "reason": "field_null", "field": "driver_safety_profile.targets"}
