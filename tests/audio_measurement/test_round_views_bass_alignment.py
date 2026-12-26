# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The sealed-box alignment fit (ADR-0398): each driver's near-field curve read as the corner and Q a Linkwitz
transform starts from."""

import json
import re
from dataclasses import asdict
from pathlib import Path

import numpy as np
import pytest

from jasper.active_speaker.bass.fit import bass_alignment, sealed_fit, take_alignment
from jasper.active_speaker.bass.evidence import qualified_bands
from jasper.audio_measurement.response.band_ladders import BASS_BANDS_HZ
from jasper.audio_measurement.response.quality_model import DRIVER
from jasper.audio_measurement.geometry.trusted_band import TrustedBand
from jasper.bass_extension.dynamic import LINKWITZ_Q_MAX
from jasper.cli._refusal import EXIT_OK
from jasper.cli import tune
from tests.run_manifest_fixture import write_manifest
from tests.active_speaker.drivers.test_crossover_v2_nearfield_view import FREQS, _graph, _take

#: A gated take at the mark with no room declared: its floor sits above the fit's band.
_GATE_FLOOR = TrustedBand(low_hz=357.0, low_source="gate_floor", undeclared=("room_undeclared",))


def _box_db(corner_hz: float, q: float) -> np.ndarray:
    """A sealed box's 2nd-order high-pass over the banked grid."""
    s = 1j * FREQS / corner_hz
    return 20.0 * np.log10(np.abs(s * s / (s * s + s / q + 1.0)))


def _sealed(take: dict, corner_hz: float, q: float, *, played: bool = True) -> dict:
    """``take`` as a sealed box of this corner and Q radiates it, played through a unity graph
    that its record names unless not ``played``."""
    curve, = take["curves"]
    for sweep in (curve, *curve["repeat_curves"]):
        sweep["magnitude_db"] = (np.asarray(sweep["magnitude_db"]) + _box_db(corner_hz, q)).tolist()
    return {**take, "provenance": {"graph": {"config": _graph(0.0)}}} if played else take


def _bundle(root: Path, program: str, takes: list[dict], basis: dict) -> Path:
    bundle = root / "sessions" / program.replace("/", "-")
    bundle.mkdir(parents=True)
    (bundle / "info.json").write_text(json.dumps({"session_id": bundle.name}))
    write_manifest(bundle, program=program, groups=[{"set_id": program.split("/")[0], "capture_basis": basis,
                                                     "takes": takes}])
    return bundle


def _tweeter() -> dict:
    return _sealed(_take("t15", "tweeter", 15, 80.0, seed=3, band_hz=(700.0, 2000.0)), 900.0, 0.7)


def nearfield_round(root: Path) -> Path:
    """jts3's woofers as the cabinet-model README fits them: the front one at 15
    and 30 mm, the rear one at 15 mm; and a tweeter that swept 700 Hz-2 kHz only."""
    return _bundle(root, "nearfield/each", [
        _sealed(_take("w15", "woofer", 15, 90.0), 84.1, 1.02),
        _sealed(_take("w30", "woofer", 30, 87.9, seed=1), 84.1, 1.02),
        _sealed(_take("r15", "woofer:rear", 15, 84.0, seed=2), 89.0, 1.09),
        _tweeter(),
    ], {})


def unplayed_woofer_round(root: Path) -> Path:
    """A woofer take whose record names no played graph, so it has no raw curve, beside the tweeter."""
    return _bundle(root, "nearfield/each", [_sealed(_take("w15", "woofer", 15, 90.0), 84.1, 1.02, played=False),
                                            _tweeter()], {})


def _bass_take(take_id: str, magnitude_db: list[float], noisy_below_hz: float = 0.0) -> dict:
    """An on-axis take that banked this summed curve, trusted everywhere, and its
    bass reading, whose bands under ``noisy_below_hz`` miss the SNR floor."""
    curve = {"role": "summed", "window": "ungated", "freqs_hz": FREQS.tolist(), "band_hz": [20.0, 20000.0],
             "magnitude_db": magnitude_db, "sample_db": magnitude_db, "trusted_band": asdict(TrustedBand())}
    bands = [{"band_hz": [lo, hi], "estimated_snr_db": DRIVER.snr_warn_db + (-10.0 if hi <= noisy_below_hz else 20.0)}
             for lo, hi in BASS_BANDS_HZ]
    return {"take_id": take_id, "selected": True, "curves": [curve], "diagnostic": {},
            "analysis": {"glitch_detected": False, "bass": {"bands": bands}},
            "pose": {"kind": "bearing", "azimuth_deg": 0, "elevation_deg": 0}}


def _states_its_quality(fit: dict, line: str) -> bool:
    """A fit's band and its rms miss are fields of its answer, and its one line carries both."""
    low, high = fit["band_hz"]
    return 0 < low < high and fit["residual_db"] >= 0 and {
        f"{low:g}", f"{high:g}", f"{fit['residual_db']:g}"} <= set(re.findall(r"[\d.]+", line))


def test_each_driver_fits_at_its_nearest_placement_and_a_curve_that_cannot_place_its_corner_is_a_gap(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    assert tune.main(["view", "bass-alignment", "--round", str(nearfield_round(tmp_path))]) == EXIT_OK

    heard = capsys.readouterr()
    answer = json.loads(heard.out)
    fits = {fit["role"]: fit for fit in answer["fits"]}
    assert all(_states_its_quality(fits[role], heard.err) for role in ("woofer", "woofer:rear"))
    assert {role: (fit["distance_mm"], fit["take_ids"], fit["source_hz"], fit["source_q"])
            for role, fit in fits.items() if fit["status"] == "available"} == {
        "woofer": (15.0, ["w15"], pytest.approx(84.1, abs=0.2), pytest.approx(1.02, abs=0.02)),
        "woofer:rear": (15.0, ["r15"], pytest.approx(89.0, abs=0.2), pytest.approx(1.09, abs=0.02))}
    assert (fits["tweeter"]["status"], fits["tweeter"]["reason"]) == ("unavailable", "coverage_short")
    filed = {fit["role"]: fit for fit in json.loads(Path(answer["out"]).read_text())["fits"]}
    assert len(filed["woofer"]["model_db"]) == len(filed["woofer"]["measured_db"]) > 3


def test_the_fit_alone_describes_a_peak_above_the_transforms_q():
    """The cabinet model prints it for a tune that no transform starts from."""
    fit = sealed_fit(FREQS, 90.0 + _box_db(101.0, 1.88), 30, 150)

    assert (fit.corner_hz, fit.q) == (pytest.approx(101.0, abs=0.5), pytest.approx(1.88, abs=0.01))


@pytest.mark.parametrize("corner_hz,q,band_hz,trusted,qualified_from_hz,why", [
    (60.0, 0.2, (25.0, 300.0), TrustedBand(), 0.0, {"at_bound": ["source_q"]}),
    (84.1, 1.8, (25.0, 300.0), TrustedBand(), 0.0, {"at_bound": ["source_q"], "source_q": LINKWITZ_Q_MAX}),
    (250.0, 0.7, (25.0, 300.0), TrustedBand(), 0.0, {"at_bound": ["source_hz"]}),
    (84.1, 1.02, (150.0, 300.0), TrustedBand(), 0.0, {"at_bound": []}),
    (84.1, 1.02, (25.0, 300.0), _GATE_FLOOR, 0.0, {"trusted_band": asdict(_GATE_FLOOR)}),
    (84.1, 1.02, (25.0, 300.0), TrustedBand(), 400.0, {"qualified_bins": 0}),
], ids=["q_on_its_lower_bound", "q_above_what_the_transform_takes", "corner_on_its_bound", "bins_above_the_corner", "gate_floor_above_the_band",
        "no_qualified_bin_in_the_band"])
def test_a_curve_that_cannot_place_its_corner_is_a_coverage_gap_that_says_why(
        corner_hz, q, band_hz, trusted, qualified_from_hz, why):
    gap = bass_alignment(FREQS, 90.0 + _box_db(corner_hz, q), band_hz, trusted, FREQS >= qualified_from_hz)

    assert (gap["status"], gap["reason"]) == ("unavailable", "coverage_short")
    assert {key: gap["detail"][key] for key in why} == why


def test_a_takes_fit_reads_only_the_bins_its_bass_reading_qualifies():
    """Under 50 Hz a seat take reads the room's noise, its bands there under the
    SNR floor (#6227 F2). The fit reads only the qualified bins, so it finds the
    box above them (ADR-0419)."""
    seat = 80.0 + np.where(FREQS < 50.0, np.random.default_rng(0).normal(-8.0, 4.0, FREQS.size), _box_db(84.0, 1.0))
    record = _bass_take("b0", seat.tolist(), noisy_below_hz=50.0)
    curve, = record["curves"]

    fit = take_alignment(record, curve, qualified_bands(record))

    assert (fit["source_hz"], fit["source_q"]) == (pytest.approx(84.0, abs=0.5), pytest.approx(1.0, abs=0.02))
    assert fit["band_hz"][0] >= 50.0


def test_a_band_that_does_not_rise_from_above_zero_is_a_usage_error(tmp_path):
    with pytest.raises(SystemExit) as exit_:
        tune.main(["view", "bass-alignment", "--round", str(nearfield_round(tmp_path)), "--band-hz", "300", "25"])
    assert exit_.value.code == 2
