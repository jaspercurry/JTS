# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Layer-1a driver-linearization EMISSION (#1668 PR-D)."""

from __future__ import annotations

import subprocess
import sys

import pytest
import yaml

from jasper.active_speaker.graph import headroom as graph_headroom
from jasper.active_speaker.graph.branch_chain import branch_headroom_db
from jasper.active_speaker.graph.names import (
    blend_correction_name, driver_linearization_peak_name, driver_linearization_shelf_name,
    driver_linearization_taper_name, room_peq_name,
)
from jasper.active_speaker.graph.emit.baseline import emit_active_speaker_baseline_config
from jasper.active_speaker.declaration.crossover_section import CrossoverSection
from jasper.active_speaker.graph.proof.active import LINEARIZATION_HEADROOM_UNPROVEN_CODE
from jasper.active_speaker.graph.proof.verdict import GRAPH_APPROVED_ACTIVE_RUNTIME
from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError, ActiveSpeakerPreset
from jasper.active_speaker.graph.proof.classify import classify_camilla_graph
from jasper.bass_extension.dynamic_graph import PREFIX, validated_base_graph
from jasper.platform.biquad import PEAK_EPS_DB, SHELF_Q, PeqFilter
from tests._log_events import event_fields
from tests.active_speaker_fixtures import _active_topology, full_band_rear_document
from tests.active_speaker.declaration.test_active_speaker_profile import _two_way_preset
from tests.active_speaker.graph.test_active_speaker_runtime_contract import _dynamic_bass_descriptor
from tests.active_speaker.graph.test_rear_output_foundation import _cardioid_baseline, _classify as _classify_rear

ACTIVE_PCM = "hw:CARD=DAC8x,DEV=0"


def test_importing_camilla_yaml_does_not_load_numpy():
    subprocess.run(
        [sys.executable, "-c", "import sys; import jasper.active_speaker.graph.emit; assert 'numpy' not in sys.modules"],
        check=True,
        timeout=30,
    )


def _emit(layout: str = "mono", **kwargs) -> str:
    preset = ActiveSpeakerPreset.from_mapping(_two_way_preset(layout))
    return emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM, **kwargs)


def _biquad(kind: str, freq: float, gain: float, q: float) -> dict:
    return {"biquad_type": kind, "freq": freq, "q": q, "gain": gain}


def _shelf(freq: float = 8000.0, gain: float = -3.0) -> dict:
    return _biquad("Highshelf", freq, gain, SHELF_Q)


def _lowshelf(freq: float = 8400.0, gain: float = -11.0) -> dict:
    return _biquad("Lowshelf", freq, gain, SHELF_Q)


def _taper(freq: float = 20500.0, gain: float = -5.0) -> dict:
    return _biquad("Highshelf", freq, gain, SHELF_Q)


def _peak(freq: float = 1000.0, gain: float = -2.0, q: float = 3.0) -> dict:
    return _biquad("Peaking", freq, gain, q)


def _headroom_gain_db(text: str) -> float:
    return float(yaml.safe_load(text)["filters"]["active_baseline_headroom"]["parameters"]["gain"])


def _names(payload: dict, channel: int) -> list[str]:
    return next(step["names"] for step in payload["pipeline"] if step.get("channels") == [channel])


def _classify(text: str):
    return classify_camilla_graph(topology=_active_topology("mono", "active_2_way"), text=text)


_TWEETER_SHELF, _TAPER = driver_linearization_shelf_name("tweeter"), driver_linearization_taper_name("tweeter")
_TWEETER_1, _TWEETER_2 = (driver_linearization_peak_name("tweeter", number) for number in (1, 2))
_WOOFER_1 = driver_linearization_peak_name("woofer", 1)

# --------------------------------------------------------------------------- #
# the chain that is emitted, and the one that is refused
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("linearization", "tweeter", "woofer"), [
    ({}, [], []),
    ({"tweeter": [_shelf(6500.0, -4.0), _peak(3400.0, -1.5)], "woofer": [_peak(900.0, -1.0)]},
     [_TWEETER_SHELF, _TWEETER_1], [_WOOFER_1]),
    # A horn: a low shelf leads, and only then can a taper follow the peaks. Two
    # shelves must not get one name.
    ({"tweeter": [_lowshelf(8200.0, -9.0)]}, [_TWEETER_SHELF], []),
    ({"tweeter": [_lowshelf(), _peak(6000.0, -5.0), _peak(11000.0, -1.0)]}, [_TWEETER_SHELF, _TWEETER_1, _TWEETER_2], []),
    ({"tweeter": [_lowshelf(), _peak(6000.0, -4.0), _taper()]}, [_TWEETER_SHELF, _TWEETER_1, _TAPER], []),
    # Peaks keep the order of the fit. A boost is written as asked.
    ({"tweeter": [_peak(5000.0, 3.0, q=4.25), _peak(2000.0, 1.5)]}, [_TWEETER_1, _TWEETER_2], []),
    # 1 Hz below Nyquist.
    ({"woofer": [_peak(23999.0)]}, [], [_WOOFER_1]),
    # The driver door advises on the count; nothing here caps it (ADR-0461).
    ({"woofer": [_peak(1000.0 + 100.0 * i, -0.5) for i in range(9)]}, [],
     [driver_linearization_peak_name("woofer", i + 1) for i in range(9)]),
    # A role that this speaker does not have.
    ({"midrange": [_peak()]}, [], []),
], ids=["none", "shelf-and-peaks", "low-shelf", "horn", "horn-taper", "peaks", "nyquist", "nine", "unknown-role"])
def test_linearization_is_emitted_after_the_crossover_and_proves(linearization, tweeter, woofer):
    text = _emit(linearization=linearization)
    payload = yaml.safe_load(text)
    assert _names(payload, 1) == [
        "as_tweeter_woofer_tweeter_hp", *tweeter,
        "as_tweeter_delay", "as_tweeter_baseline_gain", "as_tweeter_baseline_limiter"]
    assert _names(payload, 0) == [
        "as_woofer_woofer_tweeter_lp", *woofer,
        "as_woofer_delay", "as_woofer_baseline_gain", "as_woofer_baseline_limiter"]
    emitted = {name: payload["filters"][name] for name in (*tweeter, *woofer)}
    asked = [*linearization.get("tweeter", ()), *linearization.get("woofer", ())] if emitted else []
    # Each shelf has the Butterworth ``q`` of the fit, and no ``slope``.
    assert list(emitted.values()) == [{"type": "Biquad", "parameters": {
        "type": one["biquad_type"], "freq": pytest.approx(one["freq"]), "q": pytest.approx(one["q"], abs=5e-8),
        "gain": pytest.approx(one["gain"])}} for one in asked]
    if not emitted:
        assert text == _emit()
        assert "linearization" not in text
    graph = _classify(text)
    assert (graph.allowed, graph.classification) == (True, GRAPH_APPROVED_ACTIVE_RUNTIME), graph.issues


@pytest.mark.parametrize("filters", [
    *([{**_peak(), "biquad_type": kind}] for kind in ("Notch", "", None, 42)),
    *([_peak(freq)] for freq in (0.0, -100.0, float("nan"), float("inf"), 24000.0, 25000.0, 30000.0)),
    *([_peak(q=q)] for q in (0.0, -1.0, float("nan"))),
    "", {}, ["not-a-mapping"],
    # The fit has one leading shelf, and a taper last after a low one.
    [_lowshelf(), _shelf(6000.0, -2.0), _peak(3000.0, -1.0)],
    [_peak(3000.0, -1.0), _taper()], [_shelf(), _taper()],
    # A defect upstream, and not a correction.
    [_peak(6000.0, 22.0)] * 3,
], ids=str)
def test_a_chain_the_fit_cannot_make_is_refused(filters):
    with pytest.raises(ActiveSpeakerConfigError):
        _emit(linearization={"tweeter": filters})


def test_baseline_write_logs_the_shelf_realization(tmp_path, caplog):
    out = tmp_path / "baseline.yml"
    with caplog.at_level("INFO", logger="jasper.active_speaker.graph.emit.document"):
        text = _emit(out_path=out, linearization={
            "tweeter": [_lowshelf(), _peak(6000.0, -4.0), _taper()], "woofer": [_peak(300.0, -2.0)]})
    assert out.read_text() == text
    fields = event_fields(caplog, "active_speaker_baseline_config_written")
    assert (fields["linearization_shelves"], fields["shelf_q"]) == ("2", f"{SHELF_Q:.7f}")


def test_linearization_coexists_with_bass_extension_in_ruled_order():
    descriptor = _dynamic_bass_descriptor()
    linearization = {"woofer": [_peak(900.0, -1.0)]}
    graph = yaml.safe_load(_emit(bass_extension=descriptor, linearization=linearization))
    assert validated_base_graph(graph, descriptor, (0,)) == yaml.safe_load(_emit(linearization=linearization))
    before = next(step for step in graph["pipeline"] if _WOOFER_1 in step.get("names", []))
    assert before["names"] == ["as_woofer_woofer_tweeter_lp", _WOOFER_1, "as_woofer_delay", "as_woofer_baseline_gain"]
    after = graph["pipeline"][graph["pipeline"].index(before) + 1:]
    assert after[0] == {"type": "Mixer", "name": f"{PREFIX}_expand"}
    assert _names({"pipeline": after}, 0) == ["as_woofer_baseline_limiter"]


# --------------------------------------------------------------------------- #
# what a boost costs: maximum level, taken before the split (#1808)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("linearization", "trim_db", "charge"), [
    ({}, 0.0, 0.0),
    ({"woofer": [_peak(gain=-4.0)]}, 0.0, 0.0),
    # The peak of the whole chain, and not the sum of its boosts.
    ({"woofer": [_peak(gain=3.0), _peak(2200.0, 1.5)]}, 0.0, 2.8693),
    ({"tweeter": [_peak(6000.0, 9.0), _peak(9000.0, 6.0)]}, 0.0, 10.606),
    # The branches play in parallel, so the worst one is the charge: the woofer
    # bell is 1.2 dB down its own low-pass.
    ({"tweeter": [_peak(6000.0, 2.0)]}, 0.0, 2.9641),
    ({"tweeter": [_peak(6000.0, 2.0)], "woofer": [_peak(gain=3.0)]}, 0.0, 2.9641),
    # A step, because a chain over unity pays the whole margin.
    ({"tweeter": [_peak(6245.0, 0.5, q=8.0)]}, 0.0, 1.4699),
    ({"tweeter": [_peak(6245.0, 1.5, q=8.0)]}, 0.0, 2.4699),
    ({"tweeter": [_peak(6245.0, 3.0, q=8.0)]}, 0.0, 3.9699),
    ({"tweeter": [_peak(6245.0, 12.0, q=8.0)]}, 0.0, 12.9699),
    ({"tweeter": [_peak(6245.0, 20.0, q=8.0)]}, 0.0, 20.9699),
    # A boost that its own crossover removes is free.
    ({"tweeter": [_peak(300.0, 3.0, q=8.0)]}, 0.0, 0.0),
    ({"woofer": [_peak(6000.0, 6.0)]}, 0.0, 0.0),
    # The trim of the branch pays for a part of it.
    ({"tweeter": [_peak(6000.0, 4.0)]}, 0.0, 4.9641),
    ({"tweeter": [_peak(6000.0, 4.0)]}, -1.5, 3.4641),
])
def test_the_headroom_is_the_peak_of_the_worst_emitted_chain_plus_the_margin(linearization, trim_db, charge):
    text = _emit(linearization=linearization, corrections={"tweeter": {"gain_db": trim_db}})
    assert -_headroom_gain_db(text) == pytest.approx(charge, abs=1e-3)
    # The runtime contract derives the same peak from the text.
    graph = _classify(text)
    assert (graph.allowed, graph.classification) == (True, GRAPH_APPROVED_ACTIVE_RUNTIME), graph.issues


def test_the_fit_forecasts_the_charge_that_the_emitter_makes():
    filters = [_peak(6000.0, 4.0), _peak(9000.0, 2.0)]
    text = _emit(linearization={"tweeter": filters}, corrections={"tweeter": {"gain_db": -1.0}})
    crossover = yaml.safe_load(text)["filters"]["as_tweeter_woofer_tweeter_hp"]["parameters"]
    section = CrossoverSection(fc_hz=float(crossover["freq"]), order=int(crossover["order"]), highpass=True)
    assert -_headroom_gain_db(text) == pytest.approx(
        branch_headroom_db(filters, sections=(section,), trim_db=-1.0), abs=1e-3)


@pytest.mark.parametrize(("trim_db", "charged"), [(-3.999, False), (-3.995, True)])
def test_one_epsilon_decides_what_is_uncharged_and_what_proves(trim_db, charged):
    """ADR-0385: a netted peak at or under ``PEAK_EPS_DB`` rides uncharged, and one over it pays
    the whole margin, so no graph the emitter writes lands between the charge and the verifier."""
    text = _emit(corrections={"woofer": {"gain_db": trim_db}}, linearization={"woofer": [_peak(100.0, 4.0, q=1.0)]})
    peak = graph_headroom.program_peak(yaml.safe_load(text)).db
    assert 0.0 < peak <= 0.01, "premise: a peak over unity by less than 0.01 dB"
    assert (peak > PEAK_EPS_DB) is charged
    assert -_headroom_gain_db(text) == pytest.approx(peak + 1.0 if charged else 0.0, abs=1e-4)
    graph = _classify(text)
    assert graph.allowed is True, graph.issues


# --------------------------------------------------------------------------- #
# runtime_contract re-proof — the emit<->re-proof keystone safety net
# --------------------------------------------------------------------------- #


def _dumped(text: str, payload: dict) -> str:
    source = next(line for line in text.splitlines() if line.startswith("# Source:"))
    return f"{source}\n{yaml.safe_dump(payload, sort_keys=False)}"


def _edited(text: str, *edits: tuple[str, str, float]) -> str:
    """``text`` with each ``(filter, parameter, value)`` written into its YAML."""
    payload = yaml.safe_load(text)
    for name, field, value in edits:
        payload["filters"][name]["parameters"][field] = value
    return _dumped(text, payload)


_TWEETER_BOOSTS = {"linearization": {"tweeter": [_peak(6000.0, 3.0), _peak(9000.0, 1.5)]}}
_TRIMMED_BOOST = {
    "linearization": {"tweeter": [_peak(6000.0, 4.0)]},
    "corrections": {"tweeter": {"gain_db": -3.0}},
}
_ROOM_BOOST = (PeqFilter(freq=120.0, q=1.0, gain=8.0),)


@pytest.mark.parametrize(("emit_kwargs", "edits", "refused"), [
    pytest.param(_TWEETER_BOOSTS, (), False, id="boosts-paid-for"),
    pytest.param(_TWEETER_BOOSTS, ((_TWEETER_1, "gain", 8.0),), True, id="boost-past-its-charge"),
    pytest.param(
        _TWEETER_BOOSTS,
        ((_TWEETER_1, "gain", 4.0), (_TWEETER_2, "gain", 4.0)),
        True, id="boosts-stacked-past-their-charge",
    ),
    pytest.param(
        {"linearization": {"tweeter": [_peak(3400.0, -1.5)]}}, ((_TWEETER_1, "gain", 0.5),),
        True, id="boost-on-a-graph-charged-nothing",
    ),
    pytest.param(
        {"linearization": {"woofer": [_peak(6000.0, 6.0)]}}, (), False,
        id="boost-its-own-crossover-removes",
    ),
    pytest.param(
        {"linearization": {"woofer": [_peak(6000.0, 6.0)]}}, ((_WOOFER_1, "freq", 400.0),),
        True, id="that-boost-moved-into-the-passband",
    ),
    pytest.param(_TRIMMED_BOOST, (), False, id="boost-paid-by-its-branch-trim"),
    pytest.param(
        _TRIMMED_BOOST, (("as_tweeter_baseline_gain", "gain", 0.0),), True,
        id="that-branch-trim-removed",
    ),
    pytest.param(
        {"room_peqs": _ROOM_BOOST, "linearization": {"tweeter": [_peak(6000.0, 3.0)]}}, (),
        False, id="room-and-linearization-boosts-paid-for",
    ),
    pytest.param(
        {"room_peqs": _ROOM_BOOST}, ((room_peq_name(1), "gain", 10.0),), True,
        id="room-boost-past-its-charge",
    ),
    pytest.param(
        {"room_peqs": _ROOM_BOOST, "linearization": {"woofer": [_peak(120.0, -1.0)]}},
        ((_WOOFER_1, "gain", 5.0),), True, id="boost-on-top-of-the-room-boost",
    ),
    pytest.param(
        {"room_peqs": _ROOM_BOOST, "linearization": {"tweeter": [_peak(3400.0, -1.5)]}},
        ((_TWEETER_1, "gain", 5.0),), False, id="boost-where-the-room-boost-never-plays",
    ),
    pytest.param(
        {"blend_correction": [_peak(2000.0, -2.0, q=1.0)]},
        ((blend_correction_name(1), "gain", 2.0),), True, id="blend-cut-turned-into-a-boost",
    ),
    pytest.param(
        {"room_peqs": _ROOM_BOOST}, ((room_peq_name(1), "type", "LinkwitzTransform"),), True,
        id="a-filter-the-evaluator-cannot-model",
    ),
])
def test_reproof_refuses_exactly_a_program_above_unity(emit_kwargs, edits, refused):
    """With its own headroom gain applied, the graph as emitted must not lift
    any output above unity on the grid (#5909). Boosts and cuts net wherever
    they meet in series, and the refusal is the numeric code alone."""
    graph = _classify(_edited(_emit(**emit_kwargs), *edits))
    assert graph.allowed is not refused
    assert [issue["code"] for issue in graph.issues] == (
        [LINEARIZATION_HEADROOM_UNPROVEN_CODE] if refused else []
    )


def test_a_room_boost_behind_the_headroom_gain_is_refused():
    """The steps between the headroom gain and the split ride uncharged as
    preference EQ (ADR-0121), so the room layer must run ahead of the gain."""
    text = _emit(room_peqs=_ROOM_BOOST)
    payload = yaml.safe_load(text)
    pipeline = payload["pipeline"]
    room = next(step for step in pipeline if room_peq_name(1) in step.get("names", ()))
    pipeline.remove(room)
    pipeline.insert(1 + next(
        index for index, step in enumerate(pipeline)
        if "active_baseline_headroom" in step.get("names", ())
    ), room)
    assert [issue["code"] for issue in _classify(_dumped(text, payload)).issues] == [
        "active_baseline_program_layer_behind_headroom"]


@pytest.mark.parametrize(("lift_db", "refused"), [(0.0, False), (0.99, False), (1.01, True)])
def test_a_cardioid_graph_proves_its_rear_stage_by_number(lift_db, refused):
    """The whole graph's peak, rear stage included, is charged with one 1.0 dB
    margin (ADR-0385), so a headroom gain lifted past the margin refuses with no
    boost anywhere else."""
    document = full_band_rear_document({}, {"gain_db": -0.84, "inverted": True, "delay_ms": 1.14})
    _, topology, text = _cardioid_baseline(document)
    headroom = yaml.safe_load(text)["filters"]["active_baseline_headroom"]["parameters"]["gain"]
    graph = _classify_rear(
        topology, _edited(text, ("active_baseline_headroom", "gain", headroom + lift_db)), document=document,
    )
    assert [issue["code"] for issue in graph.issues] == (
        [LINEARIZATION_HEADROOM_UNPROVEN_CODE] if refused else []
    )


class _Evaluated(Exception):
    pass


_CD_CUTS = {"linearization": {"tweeter": [_lowshelf(), _peak(6000.0, -5.0), _taper()]}}


@pytest.mark.parametrize(("layout", "emit_kwargs", "edit", "evaluated"), [
    pytest.param("mono", _CD_CUTS, None, False, id="cuts-and-a-mono-sum"),
    pytest.param(
        "stereo",
        {**_CD_CUTS, "room_peqs": (PeqFilter(freq=120.0, q=1.0, gain=-4.0),),
         "blend_correction": [_peak(2000.0, -2.0, q=1.0)]},
        None, False, id="cuts-on-every-layer",
    ),
    pytest.param(
        "mono", _CD_CUTS, lambda graph: graph["filters"][_TWEETER_1]["parameters"].update(gain=0.5),
        True, id="a-boosting-biquad",
    ),
    pytest.param(
        "mono", _CD_CUTS,
        lambda graph: graph["filters"][_TWEETER_SHELF]["parameters"].update(q=1.0),
        True, id="a-resonant-cut-shelf",
    ),
    pytest.param(
        "mono", {},
        lambda graph: graph["mixers"]["split_active_2way"]["mapping"][0]["sources"][0].update(gain=0.0),
        True, id="a-mixer-summing-past-unity",
    ),
])
def test_only_a_graph_that_can_exceed_unity_is_evaluated(
    monkeypatch, layout, emit_kwargs, edit, evaluated,
):
    """Numpy-free on a cut-only graph (ADR-0226): with no boosting biquad, no
    resonant section and no mixer summing past unity, the peak is at most 0 dB
    and nothing is evaluated."""
    def evaluate(*_args, **_kwargs):
        raise _Evaluated

    monkeypatch.setattr(graph_headroom, "complex_channel_transfer", evaluate)
    payload = yaml.safe_load(_emit(layout, **emit_kwargs))
    if edit is not None:
        edit(payload)
    if evaluated:
        with pytest.raises(_Evaluated):
            graph_headroom.program_peak(payload, charged=True)
    else:
        assert graph_headroom.program_peak(payload, charged=True)[:2] == (0.0, None)


def _swap_shelf_and_peak(payload: dict) -> None:
    names = _names(payload, 1)
    names[1], names[2] = names[2], names[1]


def _add_a_stranger(payload: dict) -> None:
    payload["filters"]["as_tweeter_mystery"] = {
        "type": "Biquad", "parameters": {"type": "Peaking", "freq": 5000.0, "q": 1.0, "gain": -1.0}}
    _names(payload, 1).insert(1, "as_tweeter_mystery")


@pytest.mark.parametrize("tamper", [
    lambda payload: payload["filters"][_TWEETER_1]["parameters"].update(type="Highshelf"),
    _swap_shelf_and_peak, _add_a_stranger], ids=["a-peak-that-is-a-shelf", "peak-before-shelf", "a-stranger"])
def test_reproof_refuses_a_chain_that_does_not_match_its_names(tamper):
    text = _emit(linearization={"tweeter": [_shelf(), _peak(3400.0, -1.5)]})
    payload = yaml.safe_load(text)
    assert _classify(_dumped(text, payload)).allowed is True
    tamper(payload)
    assert _classify(_dumped(text, payload)).allowed is False


@pytest.mark.parametrize("headroom", [
    "{}", "{type: Gain, parameters: {gain: .nan}}", "{type: Biquad, parameters: {gain: -3.0}}", "[",
])
def test_an_active_graph_without_one_finite_headroom_gain_is_malformed(headroom):
    """#5909: every emitted active program graph carries one finite pre-split ``Gain``."""
    with pytest.raises(graph_headroom.ProgramHeadroomUnreadable) as refused:
        graph_headroom.graph_headroom_db(f"filters: {{{graph_headroom.PROGRAM_HEADROOM_FILTER}: {headroom}}}")
    assert refused.value.code == "program_headroom_unreadable"
