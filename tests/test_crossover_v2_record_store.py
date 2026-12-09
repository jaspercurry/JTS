# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The production ``RecordStore``: what it writes, and where.
See ADR-0198.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from jasper.active_speaker.bundles import open_bundle
from jasper.active_speaker.candidate_bank import CANDIDATE_ARTIFACT_GLOB
from jasper.active_speaker.commissioning_evidence_store import (
    CommissioningEvidenceStore,
    CommissioningEvidenceStoreError,
    CommissioningEvidenceStoreErrorCode,
)
from jasper.active_speaker.crossover_v2 import position_cycle, spatial
from jasper.active_speaker.crossover_v2.contracts import (
    MEASURE_KIND_BASELINE,
    MEASURE_KIND_CANDIDATE,
)
from jasper.active_speaker.crossover_v2.round_inputs import round_artifact_dir
from jasper.active_speaker.crossover_v2.record_store import (
    CHECK_EVIDENCE_KIND,
    BankedRecordStore,
)
from jasper.active_speaker.measured_crossover_candidate import (
    MeasuredCrossoverCandidate,
    MeasuredCrossoverCandidateError,
)
from jasper.active_speaker.profile import ActiveSpeakerPreset
from jasper.active_speaker.run_manifest import RUN_MANIFEST_KIND
from tests._log_events import event_fields
from tests.active_speaker_fixtures import mono_output_topology
from tests.test_active_speaker_profile import _two_way_preset

CAPTURE = "cap-capture-1"


def _bundle(tmp_path: Path) -> Mapping[str, Any]:
    info = open_bundle(
        mono_output_topology(mode="active_3_way"),
        calibration_id="calibration-test",
        sessions_dir=tmp_path / "sessions",
    )
    assert info is not None
    return info


@pytest.fixture
def real_store(tmp_path):
    """The production store over a real bundle."""
    info = _bundle(tmp_path)
    return BankedRecordStore(
        evidence=CommissioningEvidenceStore.open(
            info["bundle_dir"], expected_session_id=info["session_id"],
        ),
        capture_session_id=CAPTURE,
    )


def _take(
    *,
    kind: str = MEASURE_KIND_BASELINE,
    position_deg: int | None = 0,
    attempt: int = 1,
) -> dict[str, Any]:
    """One capture record, as the engine banks one.
    """
    return {
        "run_id": "engine-session",
        "kind": kind,
        "take_id": f"pose_{0 if position_deg is None else position_deg:02d}"
                   f"_a{attempt:02d}",
        "baseline_record_id": "",
        "position_deg": position_deg,
        "position_axis": "lateral",
        "vertical_deg": 0,
        "pose_kind": "bearing",
        "prompt": "stand at the mark",
        "candidate_id": "",
        "regime": "reference_axis",
        "polarity": "normal",
        "graph_fingerprint": "graph-abc",
        "level_db": -18.0,
        "stimulus_dbfs": -12.0,
        "incident": "",
    }


def _banked_path(store: BankedRecordStore, record_id: str) -> Path:
    return Path(store.evidence.bundle_dir) / "evidence/v1/artifacts" / record_id


def _banked_file(store: BankedRecordStore, record_id: str) -> dict[str, Any]:
    """The bytes on disk, read without going through the store's own reader."""
    return json.loads(_banked_path(store, record_id).read_text())


#: The analysis blocks a banked take may carry, with a real value each: three
#: nested mappings the store has to carry whole, where every other field on a
#: take record is a scalar.
_EVIDENCE_BLOCKS = {
    "diagnostic": {
        "phase": "measure", "epsilon_ppm": 1.5, "frames_received": 48000,
    },
    "capture_integrity": {
        "frames": 48000, "encoded_frames": 48000, "capture_gaps": 0,
    },
    "frame_ledger": {
        "received_frames": 48000, "declared_frames": 48000,
        "encoded_frames": 48000, "capture_gaps": 0, "capture_gap_frames": 0,
        "lost_at": [],
    },
}


async def test_a_take_with_no_evidence_blocks_stays_exactly_as_bankable(real_store):
    """Additive, not required: a record from before the carry still banks.
    """
    record_id = await real_store.bank(_take())

    assert not set(_banked_file(real_store, record_id)) & set(_EVIDENCE_BLOCKS)


async def test_a_banked_block_is_in_the_file_and_still_indexes(real_store):
    """The two things only the REAL store can be asked about the blocks.
    """
    from jasper.active_speaker.crossover_v2.record_index import (
        bundle_measurements,
    )

    record_id = await real_store.bank({**_take(), **_EVIDENCE_BLOCKS})

    banked = _banked_file(real_store, record_id)
    for name, block in _EVIDENCE_BLOCKS.items():
        assert banked[name] == block
    found = bundle_measurements(real_store.evidence.bundle_dir)
    assert [row.path for row in found] == [record_id]


def _measure_analysis(*, floors_hz: tuple[float, ...]):
    """One role's MEASURE analysis, and the program that declares its band.
    """
    import numpy as np

    from jasper.audio_measurement.program import KIND_SWEEP
    from jasper.audio_measurement.program_analysis import DriverResponse

    freqs = np.geomspace(20.0, 20_000.0, 256)

    def occurrence(level_db: float, floor_hz: float, repeats=()) -> DriverResponse:
        return DriverResponse(
            role="woofer", freqs_hz=freqs,
            magnitude_db=np.full(freqs.shape, level_db),
            complex_tf=np.full(freqs.shape, 10.0 ** (level_db / 20.0), dtype=complex),
            gating={}, snr=None, validity_floor_hz=floor_hz,
            repeat_responses=repeats,
        )

    primary = occurrence(0.0, floors_hz[0], tuple(
        occurrence(float(n + 1), floor)
        for n, floor in enumerate(floors_hz[1:])
    ))
    return (
        SimpleNamespace(driver_responses=(primary,), summed_response=None),
        SimpleNamespace(segments=[SimpleNamespace(
            kind=KIND_SWEEP, role="woofer", f1_hz=150.0, f2_hz=4000.0,
        )]),
    )


async def test_a_measure_takes_fit_inputs_reach_the_bytes_on_disk(real_store):
    """The two inputs a re-fit needs, banked with the curve they belong to.
    """
    analysis, program = _measure_analysis(floors_hz=(142.5, 160.0, 175.0))

    record_id = await real_store.bank({
        **_take(kind=MEASURE_KIND_CANDIDATE),
        "curves": spatial.analysis_curve_records(analysis, program),
    })

    (curve,) = _banked_file(real_store, record_id)["curves"]
    repeats = curve["repeat_curves"]
    assert curve["validity_floor_hz"] == 142.5
    assert curve["magnitude_db"][0] == pytest.approx(0.0)
    assert [r["validity_floor_hz"] for r in repeats] == [160.0, 175.0]
    assert [r["magnitude_db"][0] for r in repeats] == pytest.approx([1.0, 2.0])
    assert [r["repeat_curves"] for r in repeats] == [[], []]


async def test_a_banked_walk_returns_a_usable_id_for_every_take(real_store):
    """The acceptance pin: bank a walk, and every id resolves to its own file.
    """
    ids = [
        await real_store.bank(_take(position_deg=degrees))
        for degrees in (0, 30)
    ]
    ids.append(
        await real_store.bank(_take(kind=MEASURE_KIND_CANDIDATE, attempt=2))
    )

    assert all(ids)
    assert len(set(ids)) == len(ids)
    assert [
        _banked_file(real_store, identifier)["position_deg"]
        for identifier in ids[:2]
    ] == [0, 30]


# --------------------------------------------------------------------------- #
# P5-P7 — the rest of what the store owes
# --------------------------------------------------------------------------- #


async def test_the_banked_kind_is_the_readers_discriminator(real_store):
    """P5: the file names the artifact kind ``position_cycle`` accepts.
    """
    record_id = await real_store.bank(_take())

    banked = _banked_file(real_store, record_id)

    assert banked["kind"] == position_cycle.POSITION_EVIDENCE_KIND
    assert banked["measure_kind"] == MEASURE_KIND_BASELINE


async def test_an_identical_re_bank_is_idempotent(real_store):
    """P6: the same bytes at the same path is a re-publish, not a conflict."""
    record = _take()

    first = await real_store.bank(record)
    second = await real_store.bank(record)

    assert first == second


async def test_different_bytes_at_one_path_refuse(real_store):
    """The other half of write-once: the store stays strict, and propagates."""
    await real_store.bank(_take())

    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        await real_store.bank(_take(position_deg=None))

    assert raised.value.code == (
        CommissioningEvidenceStoreErrorCode.PATH_CONFLICT
    )


async def test_the_record_lands_under_the_capture_id(real_store):
    """P7: the directory keys on the CAPTURE session, not the record's own.
    """
    record_id = await real_store.bank(_take())

    assert record_id.startswith(f"crossover_v2/{CAPTURE}/positions/")
    found, why = round_artifact_dir(Path(real_store.evidence.bundle_dir))
    assert found is not None, why
    assert found.name == CAPTURE
    assert (found / "positions" / "pose_00_a01.json").is_file()


# --------------------------------------------------------------------------- #
# the fold — the publishers' artifact kinds, on one seam
# --------------------------------------------------------------------------- #


def _candidate() -> MeasuredCrossoverCandidate:
    """A candidate that survives its own ``from_mapping``, which the store runs."""
    return MeasuredCrossoverCandidate(
        program_id="prog-abc123",
        analysis={"drift_ppm": 12.5},
        source_preset=ActiveSpeakerPreset.from_mapping(_two_way_preset()),
        role_attenuations_db={"woofer": 0.0, "tweeter": -13.0},
    )


def _fold_records() -> list[tuple[str, dict[str, Any], str]]:
    """All three routes: the two publishers' kinds plus the position take.
    """
    return [
        ("position", _take(), f"positions/{_take()['take_id']}.json"),
        (
            "check",
            {"kind": CHECK_EVIDENCE_KIND, "gain_plan_db": {"woofer": -6.0}},
            "check.json",
        ),
        ("candidate", _candidate().to_dict(), "candidate.json"),
    ]


@pytest.mark.parametrize(
    "record, filename",
    [pytest.param(r, f, id=name) for name, r, f in _fold_records()],
)
async def test_a_folded_kind_lands_where_its_reader_looks(
    real_store, record, filename,
):
    """Every folded kind lands at the shipped publisher's path.
    """
    record_id = await real_store.bank(record)

    assert record_id == f"crossover_v2/{CAPTURE}/{filename}"

    found, why = round_artifact_dir(Path(real_store.evidence.bundle_dir))
    assert found is not None, why
    assert (found / filename).is_file()


async def test_a_banked_candidate_is_where_candidate_bank_globs(real_store):
    """The bank's own glob, run over the tree the store wrote."""
    record_id = await real_store.bank(_candidate().to_dict())

    sessions_root = Path(real_store.evidence.bundle_dir).parent

    assert [str(path) for path in sessions_root.glob(CANDIDATE_ARTIFACT_GLOB)] == [
        str(_banked_path(real_store, record_id))
    ]


async def test_a_builder_shaped_record_routes_on_its_measure_kind(real_store):
    """B1: the measurement kind arrives under either spelling.
    """
    record = {**_take(), "measure_kind": MEASURE_KIND_BASELINE}
    del record["kind"]

    record_id = await real_store.bank(record)

    assert record_id == f"crossover_v2/{CAPTURE}/positions/{record['take_id']}.json"
    banked = _banked_file(real_store, record_id)
    assert banked["kind"] == position_cycle.POSITION_EVIDENCE_KIND
    assert banked["measure_kind"] == MEASURE_KIND_BASELINE


async def test_a_take_whose_measure_kind_is_unresolved_still_banks(real_store):
    """An UNRESOLVED measurement kind is a value, not a missing key.
    """
    record = {**_take(), "measure_kind": ""}
    del record["kind"]

    record_id = await real_store.bank(record)

    assert record_id == f"crossover_v2/{CAPTURE}/positions/{record['take_id']}.json"
    banked = _banked_file(real_store, record_id)
    assert banked["kind"] == position_cycle.POSITION_EVIDENCE_KIND
    assert banked["measure_kind"] == ""


async def test_a_candidate_that_changed_on_readback_refuses(real_store):
    """F4: the apply path's tamper check, carried into the store.
    """
    with pytest.raises(MeasuredCrossoverCandidateError):
        await real_store.bank({**_candidate().to_dict(), "fingerprint": "not-mine"})


async def test_a_record_carrying_a_store_owned_key_refuses(real_store):
    """F2: the strip is only exact while the store is the sole author.
    """
    with pytest.raises(ValueError, match="must not carry"):
        await real_store.bank({**_take(), "capture_session_id": "someone-else"})


async def test_a_take_without_an_id_is_refused(real_store):
    """The bank-id ruling: every banked record carries its own ``take_id``.
    """
    record = _take()
    del record["take_id"]

    with pytest.raises(ValueError, match="take_id"):
        await real_store.bank(record)


async def test_an_unroutable_record_is_refused(real_store):
    """Strict, and loud: a kind with no place to land is a defect, not a drop."""
    with pytest.raises(ValueError):
        await real_store.bank({"kind": "jts_not_a_banked_artifact"})


@pytest.mark.parametrize("record, live", [
    ({"kind": CHECK_EVIDENCE_KIND, "gain_plan_db": {"woofer": -6.0}}, "false"),
    ({"kind": RUN_MANIFEST_KIND, "run_id": "r1"}, "true"),
])
async def test_a_banked_record_logs_its_kind_path_and_size(real_store, caplog, record, live):
    caplog.set_level(logging.INFO, logger=BankedRecordStore.__module__)

    record_id = await real_store.bank(record)

    assert event_fields(caplog, "active_speaker.record_banked") == {
        "kind": record["kind"], "path": record_id, "live": live,
        "bytes": str(_banked_path(real_store, record_id).stat().st_size),
    }
