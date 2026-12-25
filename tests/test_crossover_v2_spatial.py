# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What a banked take records: its identity, its pose, and its curves."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from jasper.audio_measurement.gating import FLOOR_SEARCH_BOUND
from jasper.active_speaker.crossover_v2 import pose_curve, spatial
from jasper.active_speaker.crossover_v2.contracts import (
    MEASURE_KINDS,
    REFERENCE_MARK_DESIGN_AXIS,
)
from jasper.active_speaker.crossover_v2.journey import PHASE_VERIFY
from jasper.active_speaker.crossover_v2.contracts import POSITION_EVIDENCE_KIND
from jasper.active_speaker.crossover_v2.position_cycle import (
    parse_curve_complex, parse_curve_magnitude,
)
from jasper.active_speaker.measurement_programs import POSE_KIND_BEARING, POSE_KIND_SEAT, gate_exemption
from jasper.audio_measurement import program
from jasper.audio_measurement.admission.excitation_admission import FrequencyBand
from jasper.audio_measurement.program_analysis import (
    MeasurementGeometry, MeasurementPriors, analyze_program_capture,
)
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


# the records — the two fields a replay is joined on


def _cloud_record(**overrides):
    """One retained cloud position, with only the field under test named."""
    fields = {
        "position_id": "cloud_measure_03", "phase": PHASE_VERIFY,
        "index": 3, "attempt": 7, "prompt": "stand here", "wide": False,
        "role": "onax",
        "geometry": spatial.PositionGeometry(
            axis=spatial.POSITION_AXIS_HORIZONTAL, degrees=-7,
            mark_distance_m=1.0,
        ),
        "captured_at": 1.0, "session_id": "sess", "gate_window_ms": 12.0,
        "gate_floor_source": "reflection",
        "validity_floor_hz": 100.0, "gating_applied": True,
        "summed_ripple_db": 1.0, "glitch_detected": False, "wav_sha256": "abc",
    }
    return cloud_position_record(**{**fields, **overrides})


def test_a_position_take_id_is_qualified_by_the_attempt():
    """A geometry retake reuses its position id, so the id alone is not a take."""
    record = _cloud_record()

    assert record["take_id"] == "cloud_measure_03_a07"
    assert record["position_id"] == "cloud_measure_03"


def test_every_take_builder_states_one_identity_under_one_vocabulary():
    """The common core, asserted as a SET rather than key by key."""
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
        # The verifier is not the index: a take id is derivable from the id and
        # the attempt, and never from the digest.
        assert record["wav_sha256"] not in record["take_id"]
    # Each kind keeps its OWN word for the place it names, which is the
    # role-tagged extension the common core sits under.
    assert cloud["position_id"] == "cloud_measure_03"
    assert pose["pose_id"] == "lateral_03"
    assert "pose_id" not in cloud and "position_id" not in pose


def _pose_record(**overrides):
    """One retained lateral pose, with only the field under test named."""
    fields = {
        "lateral_consumer": "fc_selector",
        "run_id": "sess", "graph_fingerprint": "fp-applied",
        "captured_at": "2026-08-26T00:00:00Z", "wav_sha256": "abc",
    }
    geometry = spatial.PositionGeometry(
        spatial.POSITION_AXIS_HORIZONTAL, -22, spatial.MARK_DISTANCE_M,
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
    """One retained timing take, with only the field under test named."""
    fields = {
        "index": 9, "attempt": 1, "run_id": "sess", "stimulus_id": "prog",
        "reference_mark": REFERENCE_MARK_DESIGN_AXIS,
        "graph_fingerprint": "fp", "captured_at": "2026-08-11T00:00:00Z",
        "validity_floor_hz": 100.0, "gate_window_ms": 12.0,
        "summed_ripple_db": 1.0, "glitch_detected": False, "wav_sha256": "abc",
    }
    return timing_take_record(**{**fields, **overrides})


def _phase_record(**overrides):
    """One retained unprompted-phase take (CHECK / MEASURE / VERIFY)."""
    fields = {
        "phase": PHASE_VERIFY, "index": 3, "attempt": 1, "run_id": "sess",
        "graph_fingerprint": "fp", "captured_at": "2026-08-11T00:00:00Z",
        "wav_sha256": "abc",
    }
    return phase_capture_record(**{**fields, **overrides})


def test_every_retained_take_kind_states_when_it_was_captured():
    """``captured_at`` on every builder, not on some of them."""
    for record in (
        _cloud_record(), _pose_record(), _entry_record(), _phase_record(),
    ):
        assert record["captured_at"]


def test_two_walks_at_one_pose_are_told_apart_by_the_applied_candidate():
    """The pose identity cannot separate them; the graph fingerprint can."""
    before = _pose_record(graph_fingerprint="fp-entry")
    after = _pose_record(graph_fingerprint="fp-candidate")

    assert before["take_id"] == after["take_id"]
    assert before["graph_fingerprint"] != after["graph_fingerprint"]


#: Every fact the engine's own record carries
#: (``session.TuningSession._bank``), under the name a retained take spells
#: it. A take banked by the flow and a take banked by the engine must be ONE
#: shape: offline re-analysis (ruling S3) reads the bank, and a reader that had
#: to ask which of two shapes it was holding could not run the same analysis
#: over both.
#:
#: One name differs, and only while the flow still publishes through an
#: envelope: the engine's ``kind`` is ``measure_kind`` here, because ``kind`` in
#: a published take is this package's document-type discriminator. See
#: ``crossover_v2_banked_round._take_identity``.
_ENGINE_RECORD_FIELDS = (
    "run_id", "measure_kind", "baseline_record_id", "position_deg",
    "position_axis", "vertical_deg", "prompt", "candidate_id",
    "graph_fingerprint", "level_db", "stimulus_dbfs", "incident", "wav_path",
)


@pytest.mark.parametrize(
    "builder", [_cloud_record, _pose_record, _entry_record, _phase_record],
)
def test_every_take_builder_carries_the_whole_engine_record(builder):
    """All of them, on all four — parametrized, because it is one question."""
    record = builder()

    assert set(_ENGINE_RECORD_FIELDS) <= set(record)


#: The five that no builder banked, each with a value nothing else on a record
#: could be mistaken for. Presence alone would go green against carriers that
#: emitted a constant empty, which is what these are until the retention lift
#: states them.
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
    """Each of the five CARRIES, rather than merely appearing."""
    record = builder(claim=_STATED_CLAIM)

    assert record[engine_field] == stated


@pytest.mark.parametrize(
    "builder", [_cloud_record, _pose_record, _entry_record, _phase_record],
)
def test_a_take_record_does_not_overwrite_the_envelopes_document_type(builder):
    """A retained take is published INSIDE an envelope, and it splats in last."""
    record = builder()

    # The key itself, not just the surviving value: an emission that wrote the
    # RIGHT word under the WRONG key would leave the envelope below intact and
    # still be the collision this pin exists for.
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
    """The pointer, round-tripped — what makes offline analysis reachable."""
    minted = "captures/summed/cloud_measure_03_a07-9f2c.wav"

    record = builder(claim=TakeClaim(wav_path=minted))

    assert record["wav_path"] == minted
    # The verifier and the pointer are two facts, not one: the digest says
    # whether the bytes are the right ones, the path says where they are.
    assert record["wav_sha256"] != record["wav_path"]


def test_a_banked_pose_curve_reconstructs_the_complex_transfer_function():
    """Ruling S3's whole point, as arithmetic: PHASE survives the bank."""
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
    """A bin that cancelled to exactly zero is not JSON as ``-inf``."""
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
    """The pose's OWN curves ride its record — not a re-derivation, and not a
    count the walk bookkeeping supplied separately."""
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
        geometry=spatial.PositionGeometry(
            spatial.POSITION_AXIS_HORIZONTAL, -22, spatial.MARK_DISTANCE_M,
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
    """A COMPOUND pose states both numbers, and the axis word does not move."""
    record = _pose_record(vertical_deg=vertical_deg)

    assert record["vertical_deg"] == vertical_deg
    assert record["position_deg"] == -22
    assert record["position_axis"] == spatial.POSITION_AXIS_HORIZONTAL
    assert _pose_record()["vertical_deg"] == 0


@pytest.mark.parametrize(
    ("geometry", "fields"),
    [
        (
            spatial.PositionGeometry(spatial.POSITION_AXIS_HORIZONTAL, 7, spatial.MARK_DISTANCE_M),
            {"pose_kind": "bearing", "mark_distance_m": 1.0, "gating_applied": False},
        ),
        (
            spatial.PositionGeometry(
                spatial.POSITION_AXIS_HORIZONTAL, 0, None, kind="seat",
                seat_offset_m=(0.3, 0.0, 0.0),
            ),
            {
                "pose_kind": "seat", "seat_offset_m": [0.3, 0.0, 0.0],
                "mark_distance_m": None, "gating_applied": False,
            },
        ),
        (
            spatial.PositionGeometry(spatial.POSITION_AXIS_HORIZONTAL, 0, 0.3, kind="close"),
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
    """A program that declares only the sweep bands under test."""
    return SimpleNamespace(segments=list(segments))


def _sweep_segment(kind: str, role: str | None, f1_hz: float, f2_hz: float):
    return SimpleNamespace(kind=kind, role=role, f1_hz=f1_hz, f2_hz=f2_hz)


def _response(role: str, freqs, tf):
    from jasper.audio_measurement.program_analysis import DriverResponse

    return DriverResponse(
        role=role, freqs_hz=np.asarray(freqs, dtype=float),
        magnitude_db=np.zeros(len(freqs)),
        complex_tf=np.asarray(tf, dtype=complex),
        gating={}, snr=None, validity_floor_hz=None,
    )


def _analysis_of_shape(shape: str):
    """One analysis of each shape ``program_analysis`` produces, plus its program."""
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
    """Bank the response and gate metadata without interpolating samples."""
    analysis, prog, sources, bands = _analysis_of_shape(shape)
    for source in sources.values():
        source.gating.update(window_ms=7.0, floor_source=FLOOR_SEARCH_BOUND)

    records = spatial.analysis_curve_records(analysis, prog)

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
        # The band the PROGRAM declared for that role, not a guessed one.
        assert record["band_hz"] == list(bands[record["role"]])


@pytest.mark.parametrize("kind,windows", [(POSE_KIND_BEARING, ["gated", "ungated"]), (POSE_KIND_SEAT, ["ungated"])])
def test_a_summed_speaker_take_banks_both_windows(kind, windows):
    """A summed take at a bearing, which the gate windows, banks its gated
    curve, then that arrival read ungated: exactly the curve a seat take of
    the same capture banks, which banks that one alone (ADR-0383 §2, ADR-0400)."""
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
        return spatial.analysis_curve_records(analysis, prog)

    records = banked(gate_exemption(kind))

    assert [(record["role"], record["window"]) for record in records] == [("summed", window) for window in windows]
    assert (records[0]["gate_window_ms"] is not None) is (kind == POSE_KIND_BEARING)
    assert records[-1] == banked(gate_exemption(POSE_KIND_SEAT))[0]


def test_a_measure_take_whose_repeat_dropped_out_banks_the_windows_it_read():
    """A woofer repeat lost to a dropout gives its gate no window. The take
    still banks each response's own curve, then each response's ungated
    reading, every occurrence it read included (ADR-0383 §2)."""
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

    records = spatial.analysis_curve_records(analysis, prog)

    assert [response.gating["applied"] for response in (woofer, *woofer.repeat_responses)] == [True, True, False]
    assert [(record["role"], record["window"], len(record["repeat_curves"])) for record in records] == [
        ("woofer", "gated", 2), ("tweeter", "gated", 2), ("woofer", "ungated", 2), ("tweeter", "ungated", 2)]


def test_an_analysis_that_measured_no_response_banks_an_empty_list():
    """CHECK, honestly. It solves gains off pilots and computes no transfer
    function at all, so there is nothing to bank and the record says so rather
    than claiming a clean curve.
    """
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

    assert spatial.analysis_curve_records(check, program_with_bands) == []
    assert spatial.analysis_curve_records(unbanded, program_with_bands) == []


_A_BANKED_CURVE = {
    "role": "summed", "band_hz": [30.0, 20000.0], "freqs_hz": [100.0, 200.0],
    "magnitude_db": [-1.0, 0.5], "phase_deg": [12.5, -170.25],
}


@pytest.mark.parametrize("builder", ["cloud", "entry", "phase"])
def test_the_carry_adds_curves_and_changes_nothing_else(builder):
    """Additive at the builder: one key, and every other field untouched."""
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
        # Nothing was emitted for the curve to retain.
        (program.PROGRAM_PHASE_MEASURE, False, False, None),
        # The analyzer that composes never ran, so the flag is a default.
        (program.PROGRAM_PHASE_VERIFY, False, True, None),
    ],
)
def test_a_take_states_which_phase_composition_its_curves_carry(
    analysis_phase, composed, protection_emitted, stamped,
):
    """ADR-0319's phase-composition question, answered by the record."""
    record = _phase_record(
        phase=analysis_phase,
        claim=TakeClaim(
            phase_composition=spatial.phase_composition(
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
    """One index convention, minted ONCE — by the builder, read by the seam."""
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
    """The same rule on the phase that is NOT a group member."""
    record = _entry_record(index=9, attempt=2)

    assert record["take_id"] == "timing_09_a02"
    assert record["position_id"] == record["take_id"]


# the module's own boundary


def _spatial_tree():
    import ast
    from pathlib import Path

    return ast.parse("\n".join(
        path.read_text() for path in sorted(Path(spatial.__file__).parent.glob("*.py"))
    ))


def _spatial_imports() -> set[str]:
    """Every module spatial imports, including inside functions."""
    import ast

    names: set[str] = set()
    for node in ast.walk(_spatial_tree()):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_the_module_reaches_neither_the_flow_nor_the_web_layer():
    """The dependency direction every module in this package states."""
    imported = _spatial_imports()

    assert not [n for n in imported if "crossover_v2_flow" in n], imported
    assert not [n for n in imported if n.startswith("jasper.web")], imported


def test_the_module_writes_no_journal_lines():
    """The package is side-effect free: it journals nothing."""
    import ast

    assert "jasper.platform.log_event" not in _spatial_imports()
    assert not hasattr(spatial, "logger")

    called = {
        node.func.id for node in ast.walk(_spatial_tree())
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "log_event" not in called
