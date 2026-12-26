# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from jasper.audio_measurement.gating import FLOOR_SEARCH_BOUND
from jasper.active_speaker.crossover_v2 import pose_curve, spatial
from jasper.active_speaker.crossover_v2 import contracts as spatial_contracts
from jasper.active_speaker.crossover_v2 import measure_spec as spatial_measure_spec
from jasper.active_speaker import measurement_programs as spatial_measurement_programs
from jasper.active_speaker.crossover_v2.spatial import records as spatial_records
from jasper.active_speaker.crossover_v2.contracts import (
    MEASURE_KINDS,
)
from jasper.active_speaker.crossover_v2.journey import PHASE_VERIFY
from jasper.active_speaker.crossover_v2.contracts import POSITION_EVIDENCE_KIND
from jasper.active_speaker.crossover_v2.position_cycle import (
    parse_curve_complex, parse_curve_magnitude,
)
from jasper.active_speaker.measurement_programs import POSE_KIND_BEARING, POSE_KIND_SEAT, gate_exemption
from jasper.audio_measurement import program
from jasper.audio_measurement.admission.excitation_admission import FrequencyBand
from jasper.audio_measurement.program_analysis.model import MeasurementGeometry, MeasurementPriors
from jasper.audio_measurement.program_analysis.dispatch import analyze_program_capture
from tests.test_audio_measurement_program_analysis import FC_HZ, SR, _band_impulse, _synthesize
from tests.crossover_v2_fixtures import smooth_pose_curve
from tests.crossover_v2_banked_round import (
    LateralPose,
    TakeClaim,
    cloud_position_record,
    timing_take_record,
    lateral_pose_record,
    phase_capture_record,
    pose_kind_fields,
    take_id_for,
)


def _cloud_record(**overrides):
    fields = {
        "position_id": "cloud_measure_03", "phase": PHASE_VERIFY,
        "index": 3, "attempt": 7, "prompt": "stand here", "wide": False,
        "role": "onax",
        "geometry": spatial_measure_spec.PositionGeometry(
            axis=spatial_contracts.POSITION_AXIS_HORIZONTAL, degrees=-7,
            mark_distance_m=1.0,
        ),
        "captured_at": 1.0, "session_id": "sess", "gate_window_ms": 12.0,
        "gate_floor_source": "reflection",
        "validity_floor_hz": 100.0, "gating_applied": True,
        "summed_ripple_db": 1.0, "glitch_detected": False, "wav_sha256": "abc",
    }
    return cloud_position_record(**{**fields, **overrides})


def test_a_position_take_id_is_qualified_by_the_attempt():
    record = _cloud_record()

    assert record["take_id"] == "cloud_measure_03_a07"
    assert record["position_id"] == "cloud_measure_03"


def test_every_take_builder_states_one_identity_under_one_vocabulary():
    core = {"phase", "index", "attempt", "take_id", "run_id", "wav_sha256"}
    cloud = _cloud_record()
    pose = _pose_record()
    entry = _entry_record(index=3, attempt=7, run_id="sess", wav_sha256="abc")
    unprompted = _phase_record(
        index=3, attempt=7, run_id="sess", wav_sha256="abc",
    )

    for record in (cloud, pose, entry, unprompted):
        assert core <= set(record)
        assert record["attempt"] == 7
        assert record["run_id"] == "sess"
        assert record["wav_sha256"] == "abc"
        assert record["wav_sha256"] not in record["take_id"]
    assert cloud["position_id"] == "cloud_measure_03"
    assert pose["pose_id"] == "lateral_03"
    assert "pose_id" not in cloud and "position_id" not in pose


def _pose_record(**overrides):
    fields = {
        "lateral_consumer": "fc_selector",
        "run_id": "sess", "graph_fingerprint": "fp-applied",
        "captured_at": "2026-08-26T00:00:00Z", "wav_sha256": "abc",
    }
    geometry = spatial_measure_spec.PositionGeometry(
        spatial_contracts.POSITION_AXIS_HORIZONTAL, -22, spatial_measurement_programs.MARK_DISTANCE_M,
        overrides.pop("vertical_deg", 0),
    )
    return lateral_pose_record(
        LateralPose(
            pose_id="lateral_03", index=3, attempt=7, prompt="step left",
            role="offax", offset_cm=25.0, at_mark=False, curves=(),
        ),
        geometry=geometry,
        **{**fields, **overrides},
    )


def _entry_record(**overrides):
    fields = {
        "index": 9, "attempt": 1, "run_id": "sess", "stimulus_id": "prog",
        "graph_fingerprint": "fp", "captured_at": "2026-08-11T00:00:00Z",
        "validity_floor_hz": 100.0, "gate_window_ms": 12.0,
        "summed_ripple_db": 1.0, "glitch_detected": False, "wav_sha256": "abc",
    }
    return timing_take_record(**{**fields, **overrides})


def _phase_record(**overrides):
    fields = {
        "phase": PHASE_VERIFY, "index": 3, "attempt": 1, "run_id": "sess",
        "graph_fingerprint": "fp", "captured_at": "2026-08-11T00:00:00Z",
        "wav_sha256": "abc",
    }
    return phase_capture_record(**{**fields, **overrides})


def test_every_retained_take_kind_states_when_it_was_captured():
    for record in (
        _cloud_record(), _pose_record(), _entry_record(), _phase_record(),
    ):
        assert record["captured_at"]


def test_two_walks_at_one_pose_are_told_apart_by_the_applied_candidate():
    """The pose is the same; only the graph fingerprint tells them apart."""
    before = _pose_record(graph_fingerprint="fp-entry")
    after = _pose_record(graph_fingerprint="fp-candidate")

    assert before["take_id"] == after["take_id"]
    assert before["graph_fingerprint"] != after["graph_fingerprint"]


# The fields of the engine's own record (``session.TuningSession._bank``), so that a
# take has one shape whoever banked it. The engine's ``kind`` is ``measure_kind``
# here, because ``kind`` in a published take is the document type.
_ENGINE_RECORD_FIELDS = (
    "run_id", "measure_kind", "baseline_record_id", "position_deg",
    "position_axis", "vertical_deg", "prompt", "candidate_id",
    "graph_fingerprint", "level_db", "stimulus_dbfs", "incident", "wav_path",
)


@pytest.mark.parametrize(
    "builder", [_cloud_record, _pose_record, _entry_record, _phase_record],
)
def test_every_take_builder_carries_the_whole_engine_record(builder):
    record = builder()

    assert set(_ENGINE_RECORD_FIELDS) <= set(record)


# Each value is unlike any other on a record, so a constant empty cannot pass.
_STATED_CLAIM = TakeClaim(
    baseline_record_id="rec-before-7",
    candidate_id="cand-fp-42",
    level_db=-18.5,
    stimulus_dbfs=-9.0,
    incident="unproven_level",
)


@pytest.mark.parametrize(
    "builder", [_cloud_record, _pose_record, _entry_record, _phase_record],
)
@pytest.mark.parametrize(
    "engine_field, stated",
    [
        ("baseline_record_id", "rec-before-7"),
        ("candidate_id", "cand-fp-42"),
        ("level_db", -18.5),
        ("stimulus_dbfs", -9.0),
        ("incident", "unproven_level"),
    ],
)
def test_a_stated_claim_reaches_the_record_it_was_stated_for(
    builder, engine_field, stated,
):
    record = builder(claim=_STATED_CLAIM)

    assert record[engine_field] == stated


@pytest.mark.parametrize(
    "builder", [_cloud_record, _pose_record, _entry_record, _phase_record],
)
def test_a_take_record_does_not_overwrite_the_envelopes_document_type(builder):
    """The record goes into its envelope last, so a key of the same name would win."""
    record = builder()

    # Look at the key too: the right word under the wrong key would pass below.
    assert "kind" not in record
    assert {"schema_version": 1, "kind": POSITION_EVIDENCE_KIND, **record}[
        "kind"
    ] == POSITION_EVIDENCE_KIND


@pytest.mark.parametrize("builder", [_cloud_record, _pose_record, _entry_record, _phase_record])
@pytest.mark.parametrize("kind", ["", *MEASURE_KINDS])
def test_take_kind_is_the_declared_capture_kind(builder, kind):
    record = builder(graph_fingerprint="fp-entry", claim=TakeClaim(measure_kind=kind))
    assert record["measure_kind"] == kind


@pytest.mark.parametrize(
    "builder", [_cloud_record, _pose_record, _entry_record, _phase_record],
)
def test_a_take_carries_the_path_of_the_capture_it_was_reduced_from(builder):
    minted = "captures/summed/cloud_measure_03_a07-9f2c.wav"

    record = builder(claim=TakeClaim(wav_path=minted))

    assert record["wav_path"] == minted
    assert record["wav_sha256"] != record["wav_path"]


def test_a_banked_pose_curve_reconstructs_the_complex_transfer_function():
    freqs = np.array([100.0, 1000.0, 5000.0, 12000.0])
    tf = np.array([0.5, 2.0, 0.25, 1.0]) * np.exp(
        1j * np.array([0.3, 3.0, -2.9, 4.2])
    )
    record = pose_curve.pose_curve_record(
        smooth_pose_curve(
            role="woofer", freqs_hz=freqs, complex_tf=tf, band_hz=(80.0, 14000.0),
        )
    )

    assert record["role"] == "woofer"
    assert record["band_hz"] == [80.0, 14000.0]
    assert record["freqs_hz"] == [100.0, 1000.0, 5000.0, 12000.0]

    rebuilt = 10.0 ** (np.asarray(record["sample_db"]) / 20.0) * np.exp(
        1j * np.radians(np.asarray(record["phase_deg"]))
    )
    assert np.allclose(rebuilt, tf)


def test_a_banked_curve_states_a_level_beside_its_complex_sample():
    """See ADR-0507. A reflection 6 ms late puts a dip every 167 Hz, so one bin is not the level."""
    freqs = np.fft.rfftfreq(65_536, 1 / 48_000)
    band = (500.0, 4000.0)
    driven = (freqs >= band[0]) & (freqs <= band[1])
    tf = (1.0 + 0.8 * np.exp(-2j * np.pi * freqs * 6e-3)) * np.where(driven, 1.0, 1e-3)
    response = SimpleNamespace(role="summed", freqs_hz=freqs, complex_tf=tf, ungated_tf=2.0 * tf, gating=None,
                               validity_floor_hz=None, late_energy=None, repeat_responses=())
    for ungated, spectrum in ((False, tf), (True, 2.0 * tf)):
        record = pose_curve.pose_curve_record(
            pose_curve.lateral_pose_curve(response, band, ungated=ungated))
        assert record["smoothing_fractional_octave"] == 12
        grid, level_db, _ = parse_curve_magnitude(record)
        inside = (grid >= band[0]) & (grid <= band[1])
        power = [np.mean(np.abs(spectrum[driven & (np.abs(np.log2(np.maximum(freqs, 1) / hz)) <= 1 / 24)]) ** 2)
                 for hz in grid[inside]]
        assert level_db[inside] == pytest.approx(10 * np.log10(power), abs=1e-6)
        assert np.allclose(parse_curve_complex(record)[1], spectrum[np.searchsorted(freqs, grid)])
        point_sample = {key: value for key, value in record.items() if key != "sample_db"}
        assert parse_curve_magnitude(point_sample) is parse_curve_complex(point_sample) is None


def test_a_banked_pose_curve_floors_a_deep_null_instead_of_banking_minus_infinity():
    """JSON has no ``-inf``."""
    record = pose_curve.pose_curve_record(
        smooth_pose_curve(
            role="tweeter",
            freqs_hz=np.array([1000.0]),
            complex_tf=np.array([0.0 + 0.0j]),
            band_hz=(1500.0, 20000.0),
        )
    )

    assert np.isfinite(record["sample_db"]).all()


def test_the_pose_record_banks_one_curve_per_driver_it_measured():
    def _curve(role: str):
        return smooth_pose_curve(
            role=role, freqs_hz=np.array([1000.0]),
            complex_tf=np.array([1.0 + 0.0j]), band_hz=(80.0, 20000.0),
        )

    record = lateral_pose_record(
        LateralPose(
            pose_id="lateral_03", index=3, attempt=7, prompt="step left",
            role="offax", offset_cm=25.0, at_mark=False,
            curves=(_curve("woofer"), _curve("tweeter")),
        ),
        geometry=spatial_measure_spec.PositionGeometry(
            spatial_contracts.POSITION_AXIS_HORIZONTAL, -22, spatial_measurement_programs.MARK_DISTANCE_M,
        ),
        lateral_consumer="fc_selector", run_id="sess",
        graph_fingerprint="fp-applied", captured_at="2026-08-26T00:00:00Z",
        wav_sha256="abc",
    )

    assert [c["role"] for c in record["curves"]] == ["woofer", "tweeter"]
    assert all("phase_deg" in c for c in record["curves"])


@pytest.mark.parametrize("vertical_deg", [0, 20, -20])
def test_a_pose_records_the_elevation_it_was_GIVEN_on_the_horizontal_axis(
    vertical_deg,
):
    record = _pose_record(vertical_deg=vertical_deg)

    assert record["vertical_deg"] == vertical_deg
    assert record["position_deg"] == -22
    assert record["position_axis"] == spatial_contracts.POSITION_AXIS_HORIZONTAL
    assert _pose_record()["vertical_deg"] == 0


@pytest.mark.parametrize(
    ("geometry", "fields"),
    [
        (
            spatial_measure_spec.PositionGeometry(spatial_contracts.POSITION_AXIS_HORIZONTAL, 7, spatial_measurement_programs.MARK_DISTANCE_M),
            {"pose_kind": "bearing", "mark_distance_m": 1.0, "gating_applied": False},
        ),
        (
            spatial_measure_spec.PositionGeometry(
                spatial_contracts.POSITION_AXIS_HORIZONTAL, 0, None, kind="seat",
                seat_offset_m=(0.3, 0.0, 0.0),
            ),
            {
                "pose_kind": "seat", "seat_offset_m": [0.3, 0.0, 0.0],
                "mark_distance_m": None, "gating_applied": False,
            },
        ),
        (
            spatial_measure_spec.PositionGeometry(spatial_contracts.POSITION_AXIS_HORIZONTAL, 0, 0.3, kind="close"),
            {
                "pose_kind": "close", "seat_offset_m": None,
                "mark_distance_m": 0.3, "gating_applied": False,
            },
        ),
    ],
    ids=["bearing", "seat", "close"],
)
def test_pose_records_keep_distance_and_gating_for_each_coordinate_kind(geometry, fields):
    assert pose_kind_fields(geometry, gating_applied=False) == fields


def _sweep_program(*segments):
    return SimpleNamespace(segments=list(segments))


def _sweep_segment(kind: str, role: str | None, f1_hz: float, f2_hz: float):
    return SimpleNamespace(kind=kind, role=role, f1_hz=f1_hz, f2_hz=f2_hz)


def _response(role: str, freqs, tf):
    from jasper.audio_measurement.program_analysis.model import DriverResponse

    return DriverResponse(
        role=role, freqs_hz=np.asarray(freqs, dtype=float),
        magnitude_db=np.zeros(len(freqs)),
        complex_tf=np.asarray(tf, dtype=complex),
        gating={}, snr=None, validity_floor_hz=None,
    )


def _analysis_of_shape(shape: str):
    freqs = np.geomspace(20.0, 20000.0, 512)
    tf = (0.3 + np.linspace(0.0, 2.0, 512)) * np.exp(
        1j * np.linspace(-9.0, 9.0, 512)
    )
    if shape == "per_driver":
        bands = {"woofer": (100.0, 6000.0), "tweeter": (2000.0, 20000.0)}
        sources = {
            role: _response(role, freqs, tf * (n + 1))
            for n, role in enumerate(bands)
        }
        analysis = SimpleNamespace(
            driver_responses=tuple(sources.values()), summed_response=None,
        )
        segments = [
            _sweep_segment(program.KIND_SWEEP, role, lo, hi)
            for role, (lo, hi) in bands.items()
        ]
    else:
        bands = {"summed": (30.0, 20000.0)}
        sources = {"summed": replace(_response("summed", freqs, tf), late_energy={
            "t0_ms": 5.0, "early_late_db": 2.2, "energy_db": -21.8, "centroid_ms": 6.6,
        })}
        analysis = SimpleNamespace(
            driver_responses=(), summed_response=sources["summed"],
        )
        segments = [
            _sweep_segment(program.KIND_SUMMED_SWEEP, None, 30.0, 20000.0),
        ]
    return analysis, _sweep_program(*segments), sources, bands


@pytest.mark.parametrize(
    "shape,expected_roles",
    [("per_driver", ["woofer", "tweeter"]), ("summed", ["summed"])],
)
def test_every_shape_of_analysis_banks_its_complex_response(
    shape, expected_roles,
):
    analysis, prog, sources, bands = _analysis_of_shape(shape)
    for source in sources.values():
        source.gating.update(window_ms=7.0, floor_source=FLOOR_SEARCH_BOUND)

    records = spatial_records.analysis_curve_records(analysis, prog)

    assert [record["role"] for record in records] == expected_roles
    for record in records:
        source = sources[record["role"]]
        assert record["gate_window_ms"] == 7.0
        assert record["floor_source"] == FLOOR_SEARCH_BOUND
        assert record["late_energy"] == source.late_energy
        rebuilt = 10.0 ** (np.asarray(record["sample_db"]) / 20.0) * np.exp(
            1j * np.radians(np.asarray(record["phase_deg"]))
        )
        at = {float(hz): i for i, hz in enumerate(source.freqs_hz)}
        sampled = [at[hz] for hz in record["freqs_hz"]]
        assert np.allclose(rebuilt, np.asarray(source.complex_tf)[sampled])
        assert np.any(np.abs(np.asarray(record["phase_deg"])) > 1.0)
        assert record["band_hz"] == list(bands[record["role"]])


@pytest.mark.parametrize("kind,windows", [(POSE_KIND_BEARING, ["gated", "ungated"]), (POSE_KIND_SEAT, ["ungated"])])
def test_a_summed_speaker_take_banks_both_windows(kind, windows):
    """The ungated curve must equal the one that a seat take of the same capture
    banks (ADR-0383 §2, ADR-0400)."""
    from scipy.signal import fftconvolve

    prog = program.build_verify_program(1600.0, sweep_band_hz=(20, 20000), sweep_s=1.5)
    rate = prog.sample_rate_hz
    ir = np.zeros(rate // 4)
    ir[200], ir[200 + round(0.120 * rate)] = 0.5, 0.2
    capture = np.concatenate([np.zeros(800), fftconvolve(program.render_program_pcm(prog)[:, 0], ir), np.zeros(5000)])
    capture += np.random.default_rng(5).normal(0.0, 1e-8, capture.size)

    def banked(reason):
        analysis = analyze_program_capture(prog, capture, rate, priors=MeasurementPriors(),
                                           geometry=MeasurementGeometry(gate_exempt_reason=reason))
        return spatial_records.analysis_curve_records(analysis, prog)

    records = banked(gate_exemption(kind))

    assert [(record["role"], record["window"]) for record in records] == [("summed", window) for window in windows]
    assert (records[0]["gate_window_ms"] is not None) is (kind == POSE_KIND_BEARING)
    assert records[-1] == banked(gate_exemption(POSE_KIND_SEAT))[0]


def test_a_measure_take_whose_repeat_dropped_out_banks_the_windows_it_read():
    """The dropout leaves the gate of one woofer repeat no window. The take still
    banks every ungated reading (ADR-0383 §2)."""
    roles = [program.RoleBand("woofer", 0, FrequencyBand(150.0, 6000.0)),
             program.RoleBand("tweeter", 1, FrequencyBand(1300.0, 20000.0))]
    prog = program.build_measure_program({"woofer": -11.0, "tweeter": -13.0}, roles,
                                         sweep_durations={"woofer": 0.6, "tweeter": 0.5})
    capture = np.array(_synthesize(prog, woofer_ir=_band_impulse(180, 150, 6000, 0.8),
                                   tweeter_ir=_band_impulse(205, 1300, 20000, -0.6), noise=0.0))
    dropped = prog.segment("sweep_w_rep2")
    capture[dropped.start_sample - int(0.3 * SR):dropped.start_sample + dropped.n_samples + int(0.6 * SR)] = 0.0
    analysis = analyze_program_capture(prog, capture, SR, priors=MeasurementPriors(crossover_fc_hz=FC_HZ))
    woofer = analysis.driver_responses[0]

    records = spatial_records.analysis_curve_records(analysis, prog)

    assert [response.gating["applied"] for response in (woofer, *woofer.repeat_responses)] == [True, True, False]
    assert [(record["role"], record["window"], len(record["repeat_curves"])) for record in records] == [
        ("woofer", "gated", 2), ("tweeter", "gated", 2), ("woofer", "ungated", 2), ("tweeter", "ungated", 2)]


def test_an_analysis_that_measured_no_response_banks_an_empty_list():
    """The CHECK phase solves gains from pilots and computes no transfer function."""
    check = SimpleNamespace(driver_responses=(), summed_response=None)
    unbanded = SimpleNamespace(
        driver_responses=(
            _response("woofer", np.array([1000.0]), np.array([1.0 + 0.0j])),
        ),
        summed_response=None,
    )
    program_with_bands = _sweep_program(
        _sweep_segment(program.KIND_SWEEP, "tweeter", 300.0, 20000.0),
    )

    assert spatial_records.analysis_curve_records(check, program_with_bands) == []
    assert spatial_records.analysis_curve_records(unbanded, program_with_bands) == []


_A_BANKED_CURVE = {
    "role": "summed", "band_hz": [30.0, 20000.0], "freqs_hz": [100.0, 200.0],
    "magnitude_db": [-1.0, 0.5], "phase_deg": [12.5, -170.25],
}


@pytest.mark.parametrize("builder", ["cloud", "entry", "phase"])
def test_the_carry_adds_curves_and_changes_nothing_else(builder):
    build = {
        "cloud": _cloud_record, "entry": _entry_record, "phase": _phase_record,
    }[builder]
    without, carrying = build(), build(curves=[_A_BANKED_CURVE])

    assert carrying["curves"] == [_A_BANKED_CURVE]
    assert without["curves"] == []
    assert {k: v for k, v in without.items() if k != "curves"} == {
        k: v for k, v in carrying.items() if k != "curves"
    }


@pytest.mark.parametrize(
    "analysis_phase, composed, protection_emitted, stamped",
    [
        (program.PROGRAM_PHASE_MEASURE, True, True, "crossover_composed"),
        (program.PROGRAM_PHASE_MEASURE, False, True, "protection_retained"),
        (program.PROGRAM_PHASE_MEASURE, False, False, None),
        # The analyzer that composes never ran, so the flag is only a default.
        (program.PROGRAM_PHASE_VERIFY, False, True, None),
    ],
)
def test_a_take_states_which_phase_composition_its_curves_carry(
    analysis_phase, composed, protection_emitted, stamped,
):
    """See ADR-0319."""
    record = _phase_record(
        phase=analysis_phase,
        claim=TakeClaim(
            phase_composition=spatial_records.phase_composition(
                SimpleNamespace(
                    phase=analysis_phase, configured_path_composed=composed,
                ),
                protection_emitted=protection_emitted,
            ),
        ),
    )

    assert record.get("phase_composition") == stamped
    assert ("phase_composition" in record) is (stamped is not None)


def test_the_storage_seam_names_the_take_the_record_names():
    import asyncio

    from tests.engine_twin import retained_take_writer

    minted: list[str] = []

    class _Store:
        bundle_dir = "/no-such-bundle"
        session_id = "sess"

        def publish_json_artifact(self, path, payload):
            minted.append(path)
            return SimpleNamespace(fingerprint="fp", byte_size=0)

        def identify_artifact(self, path):
            return SimpleNamespace(fingerprint="fp")

    seam = retained_take_writer(_Store(), "capture", asyncio.run)
    take_id = take_id_for("cloud_measure_03", 7)
    seam(
        SimpleNamespace(wav=None),
        {"attempt": 7, "take_id": take_id, "measure_kind": ""},
    )

    assert minted == [f"crossover_v2/capture/positions/{take_id}.json"]
    assert take_id == "cloud_measure_03_a07"


def test_a_timing_take_id_carries_index_and_attempt():
    record = _entry_record(index=9, attempt=2)

    assert record["take_id"] == "timing_09_a02"
    assert record["position_id"] == record["take_id"]


def _spatial_tree():
    import ast
    from pathlib import Path

    return ast.parse("\n".join(
        path.read_text() for path in sorted(Path(spatial.__file__).parent.glob("*.py"))
    ))


def _spatial_imports() -> set[str]:
    import ast

    names: set[str] = set()
    for node in ast.walk(_spatial_tree()):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_the_module_reaches_neither_the_flow_nor_the_web_layer():
    imported = _spatial_imports()

    assert not [n for n in imported if "crossover_v2_flow" in n], imported
    assert not [n for n in imported if n.startswith("jasper.web")], imported


def test_the_module_writes_no_journal_lines():
    import ast

    assert "jasper.platform.log_event" not in _spatial_imports()
    assert not hasattr(spatial, "logger")

    called = {
        node.func.id for node in ast.walk(_spatial_tree())
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "log_event" not in called
