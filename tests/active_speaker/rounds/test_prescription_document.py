# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A document is judged and proved as one candidate before the bank is written."""
from __future__ import annotations

from jasper.web import correction_crossover_v2_state as v2state

import argparse
import json
import shlex
from copy import deepcopy
from dataclasses import replace
from functools import partial
from itertools import product
from math import prod

import numpy as np
import pytest
from tests.active_speaker.rounds.test_prescription_contract import round_bank as round_bank
from tests.active_speaker.rounds.test_prescription_contract import bass_packet as bass_packet
from tests.active_speaker.rounds.test_prescription_contract import measure_take
from tests.crossover_v2_fixtures import _one_way_preset
from tests.active_speaker.rear.test_active_speaker_audition import _applied_profile
from jasper.active_speaker.tune.compile import MeasurementGraphProfile, compile_tuning_graph
from jasper.active_speaker.declaration.preset import ActiveSpeakerPreset, SIDES_BY_LAYOUT
from jasper.active_speaker.declaration.preset_binding import build_passive_mains_preset
from jasper.bass_extension.dynamic_graph import validated_base_graph
from tests.active_speaker.tune.test_crossover_v2_tuning_scope import BASS_EXTENSION
from tests.bass_extension.test_bass_extension_dynamic import _descriptor as _bass_descriptor
from tests.active_speaker.crossover.test_crossover_v2_blend_prescription import _document as blend_document
from jasper.active_speaker.crossover.topology_prescription import candidate_topology
from jasper.active_speaker.tune.candidate import compile_candidate_config, prove_candidate_config
from tests.crossover_v2_banked_round import store_banked_evidence
from jasper.audio_measurement.stimulus.frequency_band import FrequencyBand
from jasper.audio_measurement.geometry.piston import beaming_onset_hz
from jasper.audio_measurement.stimulus.program import RoleBand, build_measure_program
from jasper.active_speaker.tune import base as tune_base
from jasper.active_speaker.graph.emit.filters import ProgramHeadroomExhausted
from jasper.active_speaker.tune.candidate import (
    MeasuredCrossoverCandidate, MeasuredCrossoverCandidateError,
)
from jasper.active_speaker.crossover.blend_prescription import REGION_UNAVAILABLE, prescription_sha256
from jasper.active_speaker.room.views import room_median_sha256
from jasper.active_speaker.tune.protection_floor import GAIN_BELOW_PROTECTION_FLOOR
from jasper.active_speaker.room import prescription as room_prescription
import yaml

from jasper.active_speaker.rounds.facts import BASS_FIT_ASSUMES_SEALED

from jasper.active_speaker.tune.bank import banked_candidates, find_banked_candidate, publish_authored_candidate
from jasper.active_speaker.tune.base import candidate_from_applied_profile
from jasper.active_speaker.rounds.prescription.compose import compose_candidate
from jasper.active_speaker.rounds.prescription.contract import contract_digests, contract_json, contract_programs, prescription_contracts
from jasper.active_speaker.takes.round_inputs import prescription_sources, round_inputs
from jasper.active_speaker.rounds.prescription import judge as prescription_document_mod
from jasper.active_speaker.rounds.prescription.judge import (
    ROOM_MEDIAN_PLAYED_LAYER, PrescriptionDocumentRefused, PrescriptionEvidence,
    judge_prescription_document, parse_vary_axis, preview_prescription_document, vary_document,
)
from jasper.active_speaker.bass.prescription import BASS_VALUE_OUT_OF_RANGE
from jasper.active_speaker.takes.round_inputs import BASS_PACKET_ROUND_MISMATCH
from jasper.active_speaker.graph.branch_chain import chain_response
from jasper.bass_extension.dynamic import DYNAMIC_BASS_REFUSAL_REASONS, dynamic_bass_gain_reserve_db, expected_boost_db
from tests.run_manifest_fixture import IN_ROOM_CLEARED, write_manifest
from jasper.active_speaker.tune.candidate import MeasuredCrossoverAlignment, driver_corrections
from jasper.active_speaker.tuning_calls import tune_call
from jasper.cli import tune, tune_document
from jasper.active_speaker.rounds.status import read_round
from jasper.cli._refusal import EXIT_REFUSED, speaker_refused, tune_answers
from jasper.active_speaker.declaration.crossover import CrossoverBelowDeclaredFloor, assert_crossover_honours_declared_floor
from jasper.active_speaker.refusals import CrossoverV2Refused
from jasper.platform.driver_gain import DRIVER_TRIM_MIN_DB
from jasper.web.correction_runtime import refusal_envelope
from tests.active_speaker.declaration.test_crossover_declaration import _preset as _floor_preset, _region as _floor_region
from tests.active_speaker_fixtures import bank_applied_fixture, empty_protection, mono_output_topology
from tests.active_speaker.tune.test_active_speaker_measured_crossover_candidate import (
    _candidate, _rear_document, _room_correction,
)
from tests.active_speaker.graph.test_rear_output_foundation import _rear_pair
from tests.active_speaker.declaration.test_active_speaker_local_subwoofer import _stereo_topology
from tests.active_speaker.tune.test_crossover_v2_candidate_republish import _publish
from tests.active_speaker.drivers.test_crossover_v2_driver_prescription import (
    _draft, _document as driver_document,
)
from tests.active_speaker.room.test_crossover_v2_room_prescription import (
    ACCEPTED_FILTERS, DIP_HZ, MEDIAN_SHA256, NULL_HZ, _document as room_document, _room_median,
)

#: The fixture room's cuts; its one boost answers a dip a joint document's bass boost fills (ADR-0421).
ROOM_CUTS = [entry for entry in ACCEPTED_FILTERS if entry["gain"] < 0]


@pytest.fixture
def bank(tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    monkeypatch.setattr("jasper.active_speaker.state_paths.sessions_dir", lambda: root)
    return root


def document(base, sections=None):
    """A document on ``base``, a fingerprint; ``None`` names none, so it is on the tuning base (ADR-0465)."""
    return {"kind": "jts_prescription", "schema": 1, **({"base": base} if base else {}),
            "sections": sections or {}, "rationale": "Compare the resolved layers."}


@pytest.mark.parametrize("text,paths,values", [
    ("room.filters[0].gain,room.filters[1].gain=3,4", ("room.filters[0].gain", "room.filters[1].gain"), (3, 4)),
    ('room.value=-3.8,true,false,null,"label",plain,a=b', ("room.value",), (-3.8, True, False, None, "label", "plain", "a=b")),
])
def test_vary_axis_parses_coupled_paths_and_scalar_values(text, paths, values):
    parsed_paths, parsed_values = parse_vary_axis(text)
    assert parsed_paths == paths and parsed_values == values
    assert [type(value) for value in parsed_values] == [type(value) for value in values]


@pytest.mark.parametrize("text", ["room.gain", "=1", "room.gain=", "room.gain,=1", "room.gain=[]", "room.gain={}",
                                 "room.gain=1,,2", "room.gain=,"])
def test_malformed_vary_axis_is_refused(text):
    with pytest.raises(PrescriptionDocumentRefused) as caught:
        parse_vary_axis(text)
    assert (caught.value.code, caught.value.section) == ("prescription_malformed", "sections")


def test_vary_document_copies_the_seed_and_expands_axes_in_product_order():
    seed = document(None, {"room": {"filters": [{"gain": 0}, {"gain": 0}], "enabled": False,
                                       "assumptions": ["Keep this text."]}})
    before = deepcopy(seed)
    axes = [parse_vary_axis(text) for text in (
        "room.filters[0].gain,room.filters[1].gain=1,2,3", "room.enabled=true,false")]
    variants = list(vary_document(seed, axes))
    assert len(variants) == prod(len(values) for _, values in axes)
    for (values, variant), (gain, enabled) in zip(variants, product((1, 2, 3), (True, False))):
        assert values == {"room.filters[0].gain": gain, "room.filters[1].gain": gain, "room.enabled": enabled}
        assert variant["sections"]["room"] == {**before["sections"]["room"], "filters": [{"gain": gain}] * 2, "enabled": enabled}
        assert variant["rationale"] == before["rationale"]
    variants[0][1]["sections"]["room"]["assumptions"].append("Changed")
    assert variants[1][1]["sections"]["room"]["assumptions"] == before["sections"]["room"]["assumptions"]
    assert seed == before


@pytest.mark.parametrize("path,section", [
    ("missing.gain", "sections"), ("room.missing", "room"), ("room.filters[1].gain", "room"),
    ("room.filters[-1].gain", "room"), ("room.filters[0].gain.value", "room"), ("room.filters.gain", "room"),
    ("room.filters[0].gain[0]", "room"), ("room..gain", "room"),
    ("room.filters[0].gain", "room"), ("room.filters,room.filters", "room"),
])
def test_vary_document_checks_all_paths_before_yielding(path, section):
    seed = document(None, {"room": {"filters": [{"gain": 0}]}})
    variants = vary_document(seed, [parse_vary_axis("room.filters[0].gain=1,2"), parse_vary_axis(f"{path}=3")])
    with pytest.raises(PrescriptionDocumentRefused) as caught:
        list(variants)
    assert (caught.value.code, caught.value.section) == ("prescription_malformed", section)
    assert seed["sections"]["room"]["filters"] == [{"gain": 0}]


def test_room_grid_preserves_the_full_preview(base, bank, evidence, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(tune_document, "_document_evidence", lambda *args: evidence)
    base = publish_authored_candidate(replace(base.candidate, bass_extension={}), root=bank)
    seed = tmp_path / "room.json"
    prescription = document(base.fingerprint, {"room": room_document(filters=[{"freq": 277, "q": 1, "gain": -3}])})
    seed.write_text(json.dumps(prescription))
    args = ["check", str(seed), "--preview", "--root", str(bank)]
    assert tune.main([*args, "--out", str(tmp_path / "single.json")]) == 0
    answer = json.loads(capsys.readouterr().out)
    single = json.loads((tmp_path / "single.json").read_text())
    assert answer["sections"] == single["sections"] == ["room"]
    assert answer["parameters"] == {"window_ms": None, "band_hz": single["preview"]["summary"]["band_hz"]}
    for row in answer["summary"]["sides"].values():
        del row["residual_rms_db_before"]
    assert answer["summary"] == single["preview"]["summary"]
    assert single["preview"] == {**room_prescription.preview_room_prescription(
        {"rationale": prescription["rationale"], **prescription["sections"]["room"]},
        room_median=room_prescription.read_room_median(evidence.sources["room_median"]),
        room_median_sha256=evidence.room_median_sha256, round_id=evidence.round_id,
        sides=SIDES_BY_LAYOUT[base.candidate.source_preset.channel_map.layout],
    ), "resolution": {"bass": "base", "room": "document"}, "bass_boost_db": None}
    out_dir = tmp_path / "variants"
    assert tune.main([*args, "--vary", "room.sides.mono[0].gain=-3,-6", "--out-dir", str(out_dir)]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert "section" not in answer and answer["sections"] == ["room"] and len(answer["variants"]) == 2
    assert answer["variants"][0]["summary"] == single["preview"]["summary"]
    assert all("positions" not in row for row in answer["variants"])
    assert json.loads((out_dir / "variant-01.preview.json").read_text()) == single


@pytest.fixture
def base(bank):
    return publish_authored_candidate(replace(
        _candidate(room_correction=_room_correction()), bass_extension=BASS_EXTENSION,
        analysis={"measurement_status": "unmeasured"},
        blend_correction=[{"biquad_type": "Peaking", "freq": 1000, "q": 1, "gain": -1}],
    ), root=bank)


@pytest.mark.parametrize("section", ["driver", "blend", "alignment", "room", "bass"])
@pytest.mark.parametrize("empty", [None, {}])
def test_empty_clears_and_omitted_layers_inherit(base, section, empty):
    child = judge_prescription_document(document(base.fingerprint, {section: empty}), base=base)
    cleared = "document" if section == "driver" else "cleared"  # an empty driver section reads as filters: []
    assert child.analysis["resolution"] == {
        name: cleared if name == section else "base"
        for name in ("driver", "blend", "alignment", "topology", "room", "bass")
    }
    fields = {"blend": "blend_correction", "alignment": "alignment", "room": "room_correction", "bass": "bass_extension"}
    for name, field in fields.items():
        value = getattr(child, field)
        if name != section:
            assert value == getattr(base.candidate, field)
        elif name == "alignment":
            assert value == MeasuredCrossoverAlignment()
        else:
            assert not value
    if section == "driver":
        assert child.linearization == {}
    assert child.role_attenuations_db == base.candidate.role_attenuations_db


def test_an_empty_driver_section_keeps_the_trims_and_makes_the_filters_off_tune(base):
    assert set(base.candidate.role_attenuations_db.values()) != {0.0}
    children = [judge_prescription_document(document(base.fingerprint, {"driver": empty}), base=base)
                for empty in (None, {}, {"filters": []})]
    assert {child.fingerprint for child in children} == {children[0].fingerprint}
    assert children[0].role_attenuations_db == base.candidate.role_attenuations_db
    assert children[0].analysis["evidence"]["prescriptions"]["driver"]["advisories"] == []


@pytest.mark.parametrize("move,shown", [(-6.0, (-9.5, -6.0)), (0.006, (-3.49, 0.01)), (0.004, None), (0.0, None)])
def test_a_trim_pin_that_moves_a_trim_is_advised_at_its_rounded_size(base, bank, tmp_path, capsys, move, shown):
    was = base.candidate.role_attenuations_db["tweeter"]
    assert was == -3.5
    path = tmp_path / "driver.json"
    path.write_text(json.dumps(document(base.fingerprint, {"driver": {"filters": [], "pinned_trim_db": {"tweeter": was + move}}})))
    assert tune.main(["check", str(path), "--root", str(bank)]) == 0
    advisories = json.loads(capsys.readouterr().out)["sections"]["driver"]["advisories"]
    expected = [{"code": "driver_trim_changed", "section": "driver", "at": {"role": "tweeter", "from_db": was, "to_db": shown[0]},
                 "value": shown[1], "limit": 0.0, "unit": "dB"}] if shown else []
    assert advisories == expected
    assert tune.main(["save", str(path), "--root", str(bank)]) == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved.get("advisories") == (expected or None) and ("advisories" in saved) is bool(shown)


@pytest.mark.parametrize("sections,judged,floor", [
    ({"alignment": {"delay_us": 100, "basis_delay_us": 0, "basis_artifacts": ["alignment.json"]}}, True, 420.0),
    ({"alignment": {}}, False, None),
    ({"room": {}}, True, 300.0),
    ({"bass": {}}, True, 300.0),
])
def test_a_speaker_document_banks_its_rounds_woofer_floor_and_others_keep_the_bases(bank, base, sections, judged, floor):
    """ADR-0424: the highest trusted floor of a kept, gated woofer MEASURE take of the round the
    speaker sections were judged on; a document naming no speaker section keeps its base's."""
    def take(phase, *, selected=True, purpose="speaker", **floors):
        return {"selected": selected, "phase": phase, "measurement_purpose": purpose,
                "curves": [{"role": role, "window": "gated", "trusted_floor_hz": hz} for role, hz in floors.items()]}
    takes = [take("measure", woofer=357.1, tweeter=600.0), take("measure", woofer=420.0),
             take("measure", selected=False, woofer=480.0), take("lateral", woofer=450.0),
             take("measure", purpose="rear", woofer=470.0)]
    evidence = PrescriptionEvidence({"bass_evidence": {}, "manifest": {"sets": [
        {"set_id": "speaker", "capture_basis": {}, "takes": takes}]}}, round_id="r1") if judged else None
    base = publish_authored_candidate(replace(base.candidate, exclusion_evidence={"trusted_floor_hz": 300.0}), root=bank)
    child = judge_prescription_document(document(base.fingerprint, sections), base=base, evidence=evidence)
    assert child.exclusion_evidence == ({} if floor is None else {"trusted_floor_hz": floor})


@pytest.fixture
def evidence(bass_packet):
    """A round banked on a speaker with no bass or room layer applied."""
    return PrescriptionEvidence(
        {"draft": _draft(), "room_median": {**_room_median(), "set_id": "base"}, "bass_evidence": bass_packet,
         "manifest": {"incumbent": {"speaker": None, "room": None, "bass": None},
                      "sets": [{"set_id": "base", "base": True, "capture_basis": {},
                                "takes": [{"selected": True, "level": {"level_db": -21.09}}]}]}},
        {"packet_fingerprint": "p" * 64}, MEDIAN_SHA256, bass_packet["round_id"],
    )


def timing_evidence(base, *, saved=None, verdict="measured", axis=0):
    return PrescriptionEvidence(sources={"applied_profile": {"timing": saved} if saved else None,
        "bass_evidence": {}, "manifest": {"run_id": "capture-run", "sets": [{
            "set_id": "base", "base": True, "capture_basis": {"candidate_id": base.fingerprint, "graph_fingerprint": "graph"},
            "takes": [{"take_id": "t2", "selected": True, "phase": "measure",
                "pose": {"kind": "bearing", "azimuth_deg": axis, "elevation_deg": 0}, "record_id": "read.json",
                "analysis": {"timing_verdict": verdict, "alignment_status": "ok", "delay_us": -37.5, "polarity": "inverted",
                    "predicted_ripple_db": .3, "margin_db": .6, "residual_rms_db": .2,
                    "repeat_spread_db": .1, "repeat_spread_us": 2, "repeat_count": 3},
                "program": build_measure_program({"woofer": -20.0, "tweeter": -24.0}, [
                    RoleBand("woofer", 0, FrequencyBand(150, 4000)), RoleBand("tweeter", 1, FrequencyBand(1600, 20000))]).to_dict(),
            }]}]}}, round_id="r1")


@pytest.mark.parametrize("source,saved,verdict,axis,has_round,base_name", [
    ("document", True, "measured", 0, True, "banked"), ("cleared", True, "measured", 0, True, "banked"),
    ("saved", True, "measured", 0, True, "banked"), ("saved", True, "measured", 0, False, "banked"),
    ("saved", True, "measured", 0, True, "saved"),
    ("measured", False, "measured", 0, True, "banked"), ("base", False, "needs_measurement", 0, True, "banked"),
    ("base", False, "measured", 30, True, "banked"), ("base", False, "measured", 0, False, "banked"),
])
def test_document_resolves_timing_once(base, monkeypatch, source, saved, verdict, axis, has_round, base_name):
    record = {"delay_us": 22, "polarity": "normal", "provenance": "set_by_user"} if saved else None
    evidence = timing_evidence(base, saved=record, verdict=verdict, axis=axis)
    if not has_round or base_name == "saved":
        monkeypatch.setattr("jasper.active_speaker.rounds.prescription.judge.load_applied_baseline_profile_state",
                            lambda: {"timing": record} if record else None)
    if base_name == "saved":
        evidence = replace(evidence, sources={**evidence.sources, "applied_profile": None})
    if not has_round:
        evidence = replace(evidence, round_id="")
    sections = {"alignment": {"delay_us": 100, "basis_delay_us": 0, "basis_artifacts": ["alignment.json"]}} if source == "document" else {"alignment": {}} if source == "cleared" else {}
    child = judge_prescription_document(document(None if base_name == "saved" else base.fingerprint, sections), base=base, evidence=evidence)
    assert child.analysis["resolution"]["alignment"] == source
    assert child.alignment == {"document": MeasuredCrossoverAlignment(100, "tweeter", "keep"),
        "cleared": MeasuredCrossoverAlignment(), "saved": MeasuredCrossoverAlignment(22, "tweeter", "keep"),
        "measured": MeasuredCrossoverAlignment(37.5, "woofer", "invert"), "base": base.candidate.alignment}[source]
    if source == "measured":
        read = child.analysis["evidence"]["commissioning"]["alignment"]
        assert {key: read[key] for key in ("round_id", "take_id", "graph_fingerprint", "margin_db", "residual_rms_db",
                                         "repeat_spread_db", "repeat_spread_us", "repeat_count")} == {
            "round_id": "r1", "take_id": "t2", "graph_fingerprint": "graph", "margin_db": .6, "residual_rms_db": .2,
            "repeat_spread_db": .1, "repeat_spread_us": 2, "repeat_count": 3}


@pytest.mark.parametrize("source,verdict,drift", [
    ("measured", "measured", {}), ("measured", None, {}), ("base", "measured", {}),
    ("base", None, {}), ("base", "needs_measurement", {}),
    ("measured", "measured", {"delay_us": 38.5}),
    ("measured", "measured", {"delay_role": "tweeter"}),
    ("measured", "measured", {"polarity": "keep"}),
])
def test_room_document_carries_only_unchanged_measured_timing(base, bank, evidence, source, verdict, drift):
    measured = judge_prescription_document(document(base.fingerprint), base=base, evidence=timing_evidence(base))
    analysis = deepcopy(measured.analysis)
    analysis["resolution"]["alignment"] = source
    read = analysis["evidence"]["commissioning"]["alignment"]
    if verdict is None:
        read.pop("timing_verdict")
        if source == "base":
            analysis["evidence"].pop("commissioning")
    else:
        read["timing_verdict"] = verdict
    parent = publish_authored_candidate(replace(measured, analysis=analysis,
        alignment=replace(measured.alignment, **drift)), root=bank)
    before = deepcopy(parent.candidate.to_dict())
    child = judge_prescription_document(document(parent.fingerprint, {"room": room_document()}),
                                       base=parent, evidence=evidence)
    carried = not drift and (source == "measured" or verdict == "measured")
    assert child.analysis["resolution"]["alignment"] == ("measured" if carried else "base")
    assert child.alignment == parent.candidate.alignment
    assert child.analysis["measurement_status"] == "unmeasured"
    assert child.analysis["evidence"]["packet_fingerprint"] == evidence.packet["packet_fingerprint"]
    assert child.analysis["resolution"]["room"] == "document"
    if carried:
        assert child.analysis["evidence"]["commissioning"]["alignment"] == {**read, "timing_verdict": "measured"}
        child_base = publish_authored_candidate(child, root=bank)
        grandchild = judge_prescription_document(document(child_base.fingerprint, {"room": room_document()}),
                                                base=child_base, evidence=evidence)
        assert grandchild.analysis["evidence"]["commissioning"]["alignment"]["timing_verdict"] == "measured"
        assert grandchild.analysis["resolution"]["alignment"] == "measured"
    else:
        assert "commissioning" not in child.analysis["evidence"]
    assert parent.candidate.to_dict() == before


def bass_document(packet):
    return {**_bass_descriptor().payload(), "round_id": packet["round_id"]}


@pytest.mark.parametrize("banded", [True, False])
@pytest.mark.parametrize("pin", [{}, {"tweeter": -9.52}])
def test_empty_driver_chain_clears_all_roles_and_keeps_trim_context(base, bank, evidence, pin, banded):
    base = publish_authored_candidate(replace(base.candidate, linearization={
        role: {"filters": [{"biquad_type": "Peaking", "freq": freq, "q": 1, "gain": -1}
                           for freq in freqs]}
        for role, freqs in (("woofer", (500, 700)), ("tweeter", (3000, 4000, 5000)))
    }), root=bank)
    evidence = replace(evidence, packet={**evidence.packet, "incumbent": {"linearization": {
        "from_applied_profile": {role: entry["filters"] for role, entry in base.candidate.linearization.items()},
    }}}, sources={**evidence.sources, **({} if banded else {"draft": {}})})
    raw = driver_document([], dict(evidence.packet), pinned_trim_db=pin)
    child = judge_prescription_document(document(base.fingerprint, {"driver": raw}), base=base, evidence=evidence)
    assert child.analysis["resolution"]["driver"] == "document"
    assert child.analysis["evidence"]["prescriptions"]["driver"]["displaced_filters"] == 5
    assert child.linearization == {}
    assert child.role_attenuations_db == {**base.candidate.role_attenuations_db, **pin}
    assert child.role_attenuations_db["woofer"] == 0.0


def test_a_driver_section_keeps_the_chain_of_a_role_it_does_not_name(base, bank, evidence):
    woofer = {"filters": [{"biquad_type": "Peaking", "freq": 500, "q": 1, "gain": -1}]}
    base = publish_authored_candidate(replace(base.candidate, linearization={"woofer": woofer}), root=bank)
    raw = driver_document([{"role": "tweeter", "biquad_type": "Peaking", "freq": 4000.0, "q": 2.0, "gain": -2.0}],
                          dict(evidence.packet))
    child = judge_prescription_document(document(base.fingerprint, {"driver": raw}), base=base, evidence=evidence)
    assert child.linearization["woofer"] == woofer
    assert child.linearization["tweeter"]["filters"][0]["gain"] == -2.0


@pytest.mark.parametrize(("gains", "refusal", "outside"), [
    ([-3.0], None, 1), ([3.0], "driver_passband_unavailable", None), ([], None, 0),
], ids=["cut", "boost", "clear"])
def test_a_one_way_speaker_with_no_declared_band_judges_its_full_range_role(bank, evidence, gains, refusal, outside):
    box = _stereo_topology(mode="full_range_passive", subwoofer=True)
    preset, _ = build_passive_mains_preset(box)
    base = publish_authored_candidate(MeasuredCrossoverCandidate(
        program_id="passive", analysis={"measurement_status": "unmeasured"},
        source_preset=preset, role_attenuations_db={"full_range": 0.0},
    ), root=bank)
    evidence = replace(evidence, sources={**evidence.sources, "draft": {"topology": box.to_dict()}})
    filters = [{"role": "full_range", "biquad_type": "Peaking", "freq": 2500.0, "q": 4.0, "gain": gain}
               for gain in gains]
    raw = document(base.fingerprint, {"driver": driver_document(filters, dict(evidence.packet))})
    if refusal is not None:
        with pytest.raises(PrescriptionDocumentRefused) as refused:
            judge_prescription_document(raw, base=base, evidence=evidence)
        assert (refused.value.section, refused.value.code) == ("driver", refusal)
        return
    child = judge_prescription_document(raw, base=base, evidence=evidence)
    assert child.analysis["evidence"]["prescriptions"]["driver"]["cuts_outside_passband"] == outside


@pytest.mark.parametrize("rear,gain,pin,refused", [
    (False, 30.0, None, False), (False, 45.0, None, True), (False, 45.0, -20.0, False),
    (True, 36.0, None, False), (True, 40.0, None, True),
])
def test_composition_judges_the_charge_the_emitted_graph_applies(bank, evidence, rear, gain, pin, refused):
    """#5909: the door judges no headroom. Composition refuses what the emitter would, with the
    charge it refused as data, and the charge it answers with is the emitted graph's own
    attenuation, rear stage included."""
    base = publish_authored_candidate(replace(_candidate(
        preset=_rear_pair("mono")[0] if rear else None, rear_calibration=_rear_document() if rear else None,
    ), analysis={"measurement_status": "unmeasured"}), root=bank)
    boost = {"role": "woofer", "biquad_type": "Peaking", "freq": 100.0, "q": 1.0, "gain": gain}
    section = driver_document([boost], dict(evidence.packet), **({"pinned_trim_db": {"woofer": pin}} if pin else {}))
    raw = document(base.fingerprint, {"driver": section})
    if refused:
        with pytest.raises(PrescriptionDocumentRefused) as caught:
            judge_prescription_document(raw, base=base, evidence=evidence)
        assert (caught.value.code, caught.value.section) == ("program_headroom_exhausted", None)
        assert caught.value.to_dict()["next_action"]["id"] == "reduce_boosts"
        chain = [{key: value for key, value in boost.items() if key != "role"}]
        with pytest.raises(ProgramHeadroomExhausted) as emitted:
            compile_candidate_config(replace(base.candidate, linearization={"woofer": {"filters": chain}}),
                                     playback_device="null")
        assert caught.value.failure_detail()["evidence"] == {
            "value": pytest.approx(emitted.value.charge_db), "limit": 40.0, "unit": "dB", "binding": "program_headroom"}
        return
    child = judge_prescription_document(raw, base=base, evidence=evidence)
    graph = yaml.safe_load(compile_candidate_config(child, playback_device="null"))
    charge = -graph["filters"]["active_baseline_headroom"]["parameters"]["gain"]
    assert tune_base.program_charge_db(child) == pytest.approx(charge)


@pytest.fixture
def bass_round(round_bank, bass_packet):
    directory, _ = round_bank
    bass_packet["round_id"] = directory.name
    (directory / "packet.json").write_text(json.dumps(bass_packet))
    return directory


@pytest.mark.parametrize("section, payload, code", [
    ("room", room_document(filters=[{"freq": NULL_HZ, "q": 0, "gain": 1}]), "filter_malformed"),
    ("room", room_document(filters=[{"freq": 100.0, "q": 1, "gain": -1}] * 1000), "room_prescription_too_large"),
    ("driver", driver_document([{"role": "tweeter", "biquad_type": "Peaking", "freq": 4000.0, "q": 2.0, "gain": -2.0}] * 1000,
                               {"packet_fingerprint": ""}), "driver_prescription_too_large"),
    ("topology", {}, "composition_topology_required"),
    ("blend", {"kind": "unknown"}, "prescription_kind_unknown"),
])
def test_one_invalid_section_refuses_whole_document(base, evidence, section, payload, code):
    with pytest.raises(PrescriptionDocumentRefused) as refused:
        judge_prescription_document(document(base.fingerprint, {"alignment": {}, section: payload}), base=base, evidence=evidence)
    answer = refused.value.to_dict()
    assert answer["ok"] is False
    assert (answer["code"], answer["section"]) == (code, section)
    assert {"ok", "code", "section", "next_action", "error"} <= answer.keys()


@pytest.mark.parametrize("change, code", [
    ("missing_field", "bass_descriptor_malformed"),
    ({"unknown": 1}, "bass_descriptor_malformed"),
    ({"compressor_threshold_dbfs": 0.5}, "bass_compressor_threshold_dbfs_invalid"),
    ({"delta_highpass_hz": 10000}, "bass_delta_highpass_hz_invalid"),
    ({"linkwitz_transform": True}, "bass_linkwitz_transform_invalid"),
])
@pytest.mark.parametrize("read", [judge_prescription_document, partial(preview_prescription_document, round_dir=None)])
def test_a_malformed_bass_descriptor_refuses_with_its_field_code(base, evidence, bass_packet, change, code, read):
    section = {**bass_document(bass_packet), "delta_highpass_hz": 25, "detector_lowpass_hz": 100}
    if isinstance(change, dict):
        section.update(change)
    elif change == "missing_field":
        del section["linkwitz_transform"]
    with pytest.raises(PrescriptionDocumentRefused) as refused:
        read(document(base.fingerprint, {"bass": section}), base=base, evidence=evidence)
    answer = refused.value.to_dict()
    assert (answer["section"], answer["code"]) == ("bass", code)
    assert code in DYNAMIC_BASS_REFUSAL_REASONS
    assert {"ok", "code", "section", "next_action", "error", "evidence"} <= answer.keys()


@pytest.mark.parametrize("change, field, limit, unit", [
    ({"detector_lowpass_hz": 15.0, "delta_highpass_hz": 12.0}, "detector_lowpass_hz", 20.0, "Hz"),
    ({"compressor_threshold_dbfs": -70.0}, "compressor_threshold_dbfs", -60.0, "dBFS"),
    ({"compressor_factor": 40.0}, "compressor_factor", 20.0, "ratio"),
    ({"compressor_attack_s": 0.0005}, "compressor_attack_s", 0.001, "s"),
    ({"compressor_release_s": 3.0}, "compressor_release_s", 2.0, "s"),
    ({"linkwitz_transform": {"source_hz": 18.0, "source_q": 0.6, "target_hz": 12.0, "target_q": 0.707}},
     "source_hz", 20.0, "Hz"),
    ({"linkwitz_transform": {"source_hz": 90.0, "source_q": 0.2, "target_hz": 30.0, "target_q": 0.707}},
     "source_q", 0.3, "Q"),
])
def test_a_bass_value_past_its_taste_range_is_accepted_with_an_advisory(base, evidence, bass_packet, change, field,
                                                                       limit, unit):
    """ADR-0461: the section is accepted; its receipt carries the advisory and the boost it asked for."""
    section = {**bass_document(bass_packet), "delta_highpass_hz": 25, "detector_lowpass_hz": 100, **change}
    child = judge_prescription_document(document(base.fingerprint, {"bass": section}), base=base, evidence=evidence)
    receipt = child.analysis["evidence"]["prescriptions"]["bass"]
    value = {**section, **section["linkwitz_transform"]}[field]
    assert receipt["advisories"] == [{"code": BASS_VALUE_OUT_OF_RANGE, "section": "bass", "at": {"field": field},
                                      "value": value, "limit": limit, "unit": unit}]
    assert receipt["bass_reserve_db"] == dynamic_bass_gain_reserve_db(child.bass_extension) > 0.0


@pytest.mark.parametrize("change, reason, code", [
    (None, None, None),
    ("no_round", "bass_evidence_unavailable", None),
    ("no_bass", "bass_evidence_unavailable", None),
    ("no_round_id", "bass_evidence_unavailable", None),
    ("packet_round_mismatch", "bass_evidence_unavailable", BASS_PACKET_ROUND_MISMATCH),
])
def test_a_bass_section_is_admitted_and_discloses_its_evidence(
    base, evidence, bass_packet, round_bank, change, reason, code,
):
    section = {**bass_document(bass_packet), "delta_highpass_hz": 25, "detector_lowpass_hz": 100}
    round_id = bass_packet["round_id"] if change in (None, "no_bass") else None
    if change == "no_round":
        evidence = None
    elif change == "no_bass":
        evidence = replace(evidence, sources={**evidence.sources, "bass_evidence": {"round_id": bass_packet["round_id"]}})
    elif change == "no_round_id":
        del bass_packet["round_id"]
    elif change == "packet_round_mismatch":
        (round_bank[0] / "packet.json").write_text(json.dumps({**bass_packet, "round_id": "wrong"}))
        evidence = replace(evidence, sources=prescription_sources(round_inputs(round_bank[0])))
    child = judge_prescription_document(document(base.fingerprint, {"bass": section}), base=base, evidence=evidence)
    receipt = child.analysis["evidence"]["prescriptions"]["bass"]
    assert child.analysis["resolution"]["bass"] == "document"
    assert (receipt["round_id"], receipt["status"], receipt.get("reason")) == (
        round_id, "unavailable" if reason else "available", reason)
    assert receipt["detail"] == ({"reason": code} if code else {})
    assert receipt["unqualified_boost_bands_hz"] == ([] if reason is None else [
        [20.0, 30.0], [30.0, 40.0], [40.0, 50.0], [50.0, 63.0], [63.0, 80.0], [80.0, 100.0]])


@pytest.mark.parametrize("echo, bound, answers", [
    ("absent", True, None), ("wrong", True, False), ("round-1", True, True),
    (None, False, None), ("round-1", False, False),
])
def test_bass_round_echo_is_optional_and_disclosed(base, evidence, bass_packet, echo, bound, answers):
    section = bass_document(bass_packet)
    section.pop("round_id")
    if echo != "absent":
        section["round_id"] = echo
    child = judge_prescription_document(document(base.fingerprint, {"bass": section}), base=base,
                                        evidence=evidence if bound else None)
    receipt = child.analysis["evidence"]["prescriptions"]["bass"]
    assert receipt["round_id"] == (bass_packet["round_id"] if bound else None)
    assert receipt["answers_round"] is answers


@pytest.mark.parametrize("names, narrow", [(("bass",), False), (("room",), False), (("bass", "room"), False),
                                           (("bass", "room"), True)])
def test_the_preview_answer_s_largest_change_is_the_document_s_own_change_and_its_residual_is_against_flat(
        base, bank, evidence, bass_packet, tmp_path, monkeypatch, capsys, names, narrow):
    monkeypatch.setattr(tune_document, "_document_evidence", lambda *args: evidence)
    base = publish_authored_candidate(replace(base.candidate, bass_extension={}, room_correction={}), root=bank)
    bins = room_prescription.read_room_median(evidence.sources["room_median"]).freqs_hz
    # A narrow cut halfway (in octaves) between two residual bins, where a coarse grid would read it low.
    cuts = [{"freq": float(np.sqrt(bins[10] * bins[11])), "q": 8.0, "gain": -9.0}] if narrow else ROOM_CUTS
    sections = {"bass": bass_document(bass_packet), "room": room_document(filters=cuts)}
    path = tmp_path / "document.json"
    path.write_text(json.dumps(document(base.fingerprint, {name: sections[name] for name in names})))
    assert tune.main(["check", str(path), "--preview", "--root", str(bank), "--out", str(tmp_path / "p.json")]) == 0
    answer = json.loads(capsys.readouterr().out)
    preview = json.loads((tmp_path / "p.json").read_text())["preview"]
    low, high = preview["summary"]["band_hz"]
    grid = np.asarray(preview["freqs_hz"])
    if "bass" in names:
        room_db = 20 * np.log10(np.abs(chain_response(cuts, grid))) if "room" in names else 0.0
        boost = np.interp(np.log(grid), np.log(preview["residual"]["freqs_hz"]), preview["bass_boost_db"])
        change = np.where((grid >= low) & (grid <= high), boost + room_db, 0.0)
    else:
        change = np.where((grid >= low) & (grid <= high), preview["sides"]["mono"]["composed_db"], 0.0)
    peak = int(np.argmax(np.abs(change)))
    largest = answer["extremes"]["mono"]["largest_change"]
    assert (largest["db"], largest["hz"]) == (pytest.approx(change[peak], abs=0.02), round(grid[peak], 1))
    assert "section" not in answer and answer["sections"] == list(names)
    assert answer["residual_from_flat_at_db"] == round(preview["residual"]["level_reference_db"], 2)


@pytest.mark.parametrize("joint", [False, True])
def test_a_bass_document_previews_the_seat_median_with_its_boost_and_the_composed_room_set(
    base, evidence, bass_packet, joint,
):
    """ADR-0421: a bass-only document keeps the base's room set, a joint one states its own."""
    sections = {"bass": bass_document(bass_packet), **({"room": room_document(filters=ROOM_CUTS)} if joint else {})}
    result = preview_prescription_document(document(base.fingerprint, sections), round_dir=None, base=base,
                                           evidence=evidence)
    median = room_prescription.read_room_median(evidence.sources["room_median"])
    boost = np.asarray(expected_boost_db(_bass_descriptor(), median.freqs_hz))
    room_db = 20 * np.log10(np.abs(chain_response(
        ROOM_CUTS if joint else base.candidate.room_correction["sides"]["mono"], median.freqs_hz)))
    preview = result["preview"]
    assert (result["section"], preview["resolution"]) == ("room", {"bass": "document", "room": "document" if joint else "base"})
    np.testing.assert_allclose(preview["bass_boost_db"], boost, atol=1e-9)
    np.testing.assert_allclose(preview["residual"]["sides"]["mono"], median.median_db + boost + room_db, atol=1e-9)


def test_a_joint_documents_room_admission_reads_the_seat_median_with_its_bass_boost(base, evidence, bass_packet):
    """ADR-0421: the dip a room boost was admitted into on the plain median is filled by the document's bass boost."""
    room_section = room_document(filters=[{"freq": DIP_HZ, "q": 3.0, "gain": 4.0}])
    plain = judge_prescription_document(document(base.fingerprint, {"room": room_section}), base=base, evidence=evidence)
    finding, = plain.analysis["evidence"]["prescriptions"]["room"]["admissions"]
    joint = judge_prescription_document(document(base.fingerprint, {"bass": bass_document(bass_packet), "room": room_section}),
                                        base=base, evidence=evidence)
    receipt = joint.analysis["evidence"]["prescriptions"]["room"]
    boosted, = receipt["admissions"]
    assert (finding["admitted"], boosted["admitted"]) == (True, False)
    assert [entry["code"] for entry in receipt["advisories"]] == ["boost_not_admitted"]
    boost, = expected_boost_db(_bass_descriptor(), [finding["evaluated_at_hz"]])
    assert boosted["db"] == pytest.approx(finding["db"] + boost)


def test_a_room_boost_past_every_taste_threshold_passes_the_door_and_compose_still_refuses_headroom(base, evidence):
    """ADR-0461: the room door advises; the program headroom (a shape bound) still refuses at compose."""
    room_section = room_document(filters=[{"freq": DIP_HZ, "q": 3.0, "gain": 45.0}])
    judged = room_prescription.read_room_prescription(
        room_section, room_median=room_prescription.read_room_median(_room_median()),
        room_median_sha256=MEDIAN_SHA256, round_id="round-7", sides=("mono",))
    assert {entry.code for entry in judged.advisories} >= {"filter_boost_too_high", "composed_boost_exceeded"}
    with pytest.raises(PrescriptionDocumentRefused) as refused:
        judge_prescription_document(document(base.fingerprint, {"room": room_section}), base=base, evidence=evidence)
    assert (refused.value.code, refused.value.section) == ("program_headroom_exhausted", None)


@pytest.mark.parametrize("gain", [30.0, 45.0])
def test_a_driver_boost_past_every_taste_threshold_passes_the_door_and_compose_still_refuses_headroom(
        bank, evidence, gain):
    """ADR-0461: the driver door advises on a Q-50 boost among ten filters; the program headroom
    (a shape bound) still refuses at compose once the boost passes it."""
    base = publish_authored_candidate(replace(_candidate(), analysis={"measurement_status": "unmeasured"}), root=bank)
    filters = [{"role": "woofer", "biquad_type": "Peaking", "freq": 100.0, "q": 50.0, "gain": gain},
               *({"role": "woofer", "biquad_type": "Peaking", "freq": 200.0 + 50.0 * i, "q": 1.0, "gain": -0.1}
                 for i in range(9))]
    raw = document(base.fingerprint, {"driver": driver_document(filters, dict(evidence.packet))})
    if gain > 40.0:
        with pytest.raises(PrescriptionDocumentRefused) as refused:
            judge_prescription_document(raw, base=base, evidence=evidence)
        assert (refused.value.code, refused.value.section) == ("program_headroom_exhausted", None)
        return
    receipt = judge_prescription_document(raw, base=base, evidence=evidence).analysis["evidence"]["prescriptions"]
    assert sorted(entry["code"] for entry in receipt["driver"]["advisories"]) == [
        "driver_filter_count_exceeded", "driver_filter_q_out_of_range"]


@pytest.mark.parametrize("judged", [False, True])
@pytest.mark.parametrize("applied, cleared, base_set, played", [
    ({"bass": "b" * 64}, [], True, ["bass"]),
    ({"bass": "b" * 64}, ["bass_extension"], True, []),
    ({"room": "r" * 64}, [], True, ["room"]),
    ({}, [], True, []),
    ({}, [], False, ["bass", "room"]),
    ({}, list(IN_ROOM_CLEARED), False, []),
])
def test_a_seat_median_whose_takes_played_a_layer_added_to_it_refuses(
    base, evidence, bass_packet, judged, applied, cleared, base_set, played,
):
    """ADR-0421: the preview adds bass and room to the median; a joint document's judge adds its bass."""
    manifest = evidence.sources["manifest"]
    group, = manifest["sets"]
    evidence = replace(evidence, sources={**evidence.sources, "manifest": {
        "incumbent": {**manifest["incumbent"], **applied},
        "sets": [{**group, "base": base_set, "takes": [{**take, "cleared_layers": cleared} for take in group["takes"]]}]}})
    raw = document(base.fingerprint, {"bass": bass_document(bass_packet),
                                      **({"room": room_document(filters=ROOM_CUTS)} if judged else {})})
    read = judge_prescription_document if judged else partial(preview_prescription_document, round_dir=None)
    adds = [name for name in played if name == "bass" or not judged]
    if not adds:
        read(raw, base=base, evidence=evidence)
        return
    with pytest.raises(PrescriptionDocumentRefused) as refused:
        read(raw, base=base, evidence=evidence)
    assert (refused.value.code, refused.value.section, refused.value.evidence) == (
        ROOM_MEDIAN_PLAYED_LAYER, "room", {"sections": adds, "set_id": "base"})


@pytest.mark.parametrize("verb", ["check", "save"])
def test_cli_proves_without_writes_until_composition(base, bank, tmp_path, capsys, bass_round, bass_packet, verb):
    raw = document(base.fingerprint, {"bass": bass_document(bass_packet)})
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps(raw))
    before = {p for p in tmp_path.rglob("*")}
    args = [verb, str(path), "--detail", "--root", str(bank), "--round", str(bass_round)]
    assert tune.main(args) == 0
    answer = json.loads(capsys.readouterr().out)
    assert not {"status", "ok", "code", "error"} & answer.keys()
    descriptor = _bass_descriptor().payload()
    receipt = {**descriptor, "round_id": bass_packet["round_id"], "answers_round": True, "status": "available",
               "detail": {}, "unqualified_boost_bands_hz": [],
               "bass_reserve_db": dynamic_bass_gain_reserve_db(descriptor), "advisories": []}
    sources = {**prescription_sources(round_inputs(bass_round)), "candidate": base.candidate.to_dict()}
    contracts = prescription_contracts(programs=contract_programs(sources), **sources)
    direct = compose_candidate(base, sections={"bass": descriptor}, rationale=raw["rationale"], evidence={
        "packet_fingerprint": None, "contracts": contract_digests(contracts), "prescriptions": {"bass": receipt},
    })
    assert answer["candidate_fingerprint"] == direct.fingerprint
    assert answer["resolution"]["bass"] == "document"
    assert answer["program_charge_db"] == tune_base.program_charge_db(direct)
    if verb == "check":
        assert {p for p in tmp_path.rglob("*")} == before
        assert answer["sections"]["bass"] == receipt
        assert tune.main([arg for arg in args if arg != "--detail"]) == 0
        # The round's draft declares no box: the short answer adds the advisory fit bass raises.
        assert json.loads(capsys.readouterr().out)["sections"]["bass"] == {
            "status": "accepted", "bass_reserve_db": receipt["bass_reserve_db"], "advisories": [
                {"code": BASS_FIT_ASSUMES_SEALED, "section": "bass", "at": {"targets": ["woofer"]}, "value": ["unknown"],
                 "limit": "sealed"}]}
    else:
        assert find_banked_candidate(direct.fingerprint, root=bank).candidate.to_dict() == direct.to_dict()
    assert len(banked_candidates(root=bank)) == (1 if verb == "check" else 2)


@pytest.mark.parametrize("sections, box, on_round, codes", [
    ("bass", None, True, {"bass": [BASS_FIT_ASSUMES_SEALED]}),
    ("bass", "sealed", True, {"bass": []}),
    ("room", None, True, {"room": []}),
    ("bass", None, False, {"bass": []}),
])
def test_check_carries_the_sealed_advisory_for_a_bass_section_on_a_box_not_declared_sealed(
        base, bank, tmp_path, capsys, bass_round, bass_packet, sections, box, on_round, codes):
    if box:
        path = bass_round / "design-draft.json"
        draft = json.loads(path.read_text())
        draft["manual_settings"]["drivers"][0]["cabinet"] = {"enclosure_kind": box}
        path.write_text(json.dumps(draft))
    section = bass_document(bass_packet) if sections == "bass" else room_document()
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps(document(base.fingerprint, {sections: section})))
    assert tune.main(["check", str(path), "--root", str(bank), *(("--round", str(bass_round)) if on_round else ())]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert {name: [one["code"] for one in row["advisories"]] for name, row in answer["sections"].items()} == codes


def test_a_section_authored_without_its_envelope_is_judged_and_carries_the_rationale_its_reader_names(
    base, evidence, bass_packet,
):
    authored = {
        "driver": driver_document([{"role": "woofer", "biquad_type": "Peaking", "freq": 900, "q": 1, "gain": 2}], dict(evidence.packet)),
        "blend": blend_document([{"biquad_type": "Peaking", "freq": 1500, "q": 1, "gain": -1}], dict(evidence.packet)),
        "alignment": {"delay_us": 100, "basis_delay_us": 0, "basis_artifacts": ["alignment.json"]},
        "topology": {"fc_hz": 2000, "order": 4, "basis_artifacts": ["fc.json"]},
        "room": room_document(filters=ROOM_CUTS), "bass": bass_document(bass_packet),
    }
    raw = document(base.fingerprint, {name: {key: value for key, value in section.items()
                                             if key not in ("kind", "artifact_schema_version", "rationale")}
                                      for name, section in authored.items()})

    judged = judge_prescription_document(raw, base=base, evidence=evidence).analysis["evidence"]["prescriptions"]

    assert {name: receipt.get("rationale") for name, receipt in judged.items()} == {
        "driver": raw["rationale"], "blend": raw["rationale"], "room": raw["rationale"],
        "alignment": None, "topology": None, "bass": None}


@pytest.mark.parametrize("clears_room, name", [(False, "bass"), (False, "rear_calibration"), (True, "bass")])
def test_a_refused_set_names_the_section_it_was_read_for(
    base, bank, tmp_path, capsys, bass_round, bass_packet, clears_room, name,
):
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps(document(base.fingerprint, {
        **({"room": None} if clears_room else {}),
        name: bass_document(bass_packet) if name == "bass" else _rear_document()})))
    argv = ["check", str(path), "--root", str(bank), "--round", str(bass_round), "--set", "missing"]
    assert tune.main(argv) == EXIT_REFUSED
    answer = json.loads(capsys.readouterr().out)
    assert (answer["code"], answer["evidence"]["section"]) == ("round_set_unknown", name)


def test_status_names_the_one_banked_base_that_loads_past_seventy_that_do_not(
    base, bank, bass_round, tmp_path, capsys, monkeypatch,
):
    """Status lists the base over the full scan ``check`` resolves it over, so no pile of old artifacts hides it."""
    from jasper.active_speaker.rounds import status as rounds_status  # lazy: only this pin reads status

    for index in range(70):
        broken = bank / f"zz-old-{index:02d}" / "evidence/v1/artifacts/crossover_v2/capture/candidate.json"
        broken.parent.mkdir(parents=True)
        broken.write_text("{}")
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_BASELINE_PROFILE_STATE", str(tmp_path / "unset-applied.json"))
    monkeypatch.setattr(rounds_status, "load_output_topology", mono_output_topology)

    named = rounds_status.speaker_status()["base"]

    assert (named["banked"], named["n_banked"]) == ([base.fingerprint], 1)
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps(document(named["banked"][0])))
    assert tune.main(["check", str(path), "--root", str(bank), "--round", str(bass_round)]) == 0
    capsys.readouterr()


def test_bass_below_qualified_floor_is_disclosed_by_judge_and_check(base, bank, evidence, bass_packet, bass_round, tmp_path, capsys):
    for band in bass_packet["bass"][0]["takes"][0]["bands"]:
        band["fundamental_qualified"] = band["band_hz"][0] >= 63
    section = {**bass_document(bass_packet), "delta_highpass_hz": 25, "detector_lowpass_hz": 100}
    raw = document(base.fingerprint, {"bass": section})
    child = judge_prescription_document(raw, base=base, evidence=evidence)
    receipt = child.analysis["evidence"]["prescriptions"]["bass"]
    assert receipt["unqualified_boost_bands_hz"] == [[20, 30], [30, 40], [40, 50], [50, 63]]
    assert receipt["status"] == "available"
    (bass_round / "packet.json").write_text(json.dumps(bass_packet))
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps(raw))
    assert tune.main(["check", str(path), "--detail", "--root", str(bank), "--round", str(bass_round)]) == 0
    assert json.loads(capsys.readouterr().out)["sections"]["bass"] == receipt


@pytest.mark.parametrize("corner, highpass, unqualified", [(20, 10, [[20, 30]]), (80, 10, [[20, 30]]), (120, 40, [])])
def test_bass_qualification_uses_boost_bands_and_any_qualified_take(base, evidence, bass_packet, corner, highpass, unqualified):
    takes = bass_packet["bass"][0]["takes"]
    takes.append(deepcopy(takes[0]))
    for band in takes[0]["bands"]:
        band["fundamental_qualified"] = False
    for band in takes[1]["bands"]:
        if band["band_hz"][0] == 20 or band["band_hz"][0] >= max(30, corner) or band["band_hz"][1] <= (highpass or 0):
            band["fundamental_qualified"] = False
    section = {**bass_document(bass_packet), "detector_lowpass_hz": corner, "delta_highpass_hz": highpass}
    child = judge_prescription_document(document(base.fingerprint, {"bass": section}), base=base, evidence=evidence)
    assert child.analysis["evidence"]["prescriptions"]["bass"]["unqualified_boost_bands_hz"] == unqualified


def test_the_short_bass_schema_says_the_boost_is_not_charged_against_program_headroom(bass_round, capsys):
    assert tune.main(["schema", "bass", "--round", str(bass_round)]) == 0
    short = json.loads(capsys.readouterr().out)
    assert (short["status"], short["program_headroom"]) == ("available", {"charged": False, "receipt_field": "bass_reserve_db"})


def test_the_short_driver_schema_keeps_the_protection_floor_it_refuses_below(round_bank, capsys):
    assert tune.main(["schema", "driver", "--detail", "--round", str(round_bank[0])]) == 0
    whole = json.loads(capsys.readouterr().out)["contract"]["bounds"]["boost_gain_below_protection_floor"]
    assert tune.main(["schema", "driver", "--round", str(round_bank[0])]) == 0
    floor = json.loads(capsys.readouterr().out)["bounds"]["boost_gain_below_protection_floor"]
    assert floor == {"refuses": GAIN_BELOW_PROTECTION_FLOOR, "floors_hz": whole["floors_hz"],
                     "max_gain_db": whole["max_gain_db"], "margin_octaves": whole["margin_octaves"], "cuts_count": False}
    assert floor["floors_hz"]


@pytest.mark.parametrize("round_bank", [False, True], indirect=True, ids=["two_way", "rear_pair"])
@pytest.mark.parametrize("bass", [False, True], ids=["crossover", "bass"])
def test_each_printed_example_passes_its_own_sections_door(base, bank, tmp_path, capsys, monkeypatch, round_bank,
                                                          bass_packet, bass):
    """``schema <section>`` prints an example only when its own door accepts it, on every round kind here."""
    round_dir = round_bank[0]
    if bass:
        bass_packet["round_id"] = round_dir.name
        (round_dir / "packet.json").write_text(json.dumps(bass_packet))
    monkeypatch.setattr(tune_document, "load_output_topology", lambda: _rear_pair("mono")[1])
    assert tune.main(["schema", "--round", str(round_dir)]) == 0
    printed = 0
    for section in json.loads(capsys.readouterr().out)["sections"]:
        assert tune.main(["schema", section, "--round", str(round_dir)]) == 0
        example = json.loads(capsys.readouterr().out).get("example")
        if example is None:
            continue
        printed += 1
        path = tmp_path / f"{section}.json"
        path.write_text(json.dumps(document(base.fingerprint, {section: example})))
        code = tune.main(["check", str(path), "--root", str(bank), "--round", str(round_dir)])
        answer = json.loads(capsys.readouterr().out)
        assert code == 0 or answer.get("evidence", {}).get("section") != section, (section, answer["code"])
    assert printed


@pytest.mark.parametrize("verb,budget", [("check", 1000), ("save", 500)])
def test_a_plain_answer_fits_its_token_budget_and_names_the_next_call(base, bank, tmp_path, capsys, bass_round,
                                                                       bass_packet, verb, budget):
    """A token is 4 bytes (ADR-0460); ``--detail`` is the whole answer, and has no budget."""
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps(document(base.fingerprint, {"bass": bass_document(bass_packet)})))
    assert tune.main([verb, str(path), "--root", str(bank), "--round", str(bass_round)]) == 0
    printed = capsys.readouterr().out
    answer = json.loads(printed)
    assert len(printed.encode()) / 4 < budget
    fingerprint = answer["candidate_fingerprint"]
    assert [entry["call"] for entry in answer["next"]] == (
        [tune_call("save", str(path), "--round", bass_round.name, installed=True)] if verb == "check" else
        [tune_call("apply", fingerprint, installed=True), tune_call("measure", "--tune", fingerprint, installed=True)])
    if verb == "save":  # the trial is a call jts-tune's own parser takes, naming the whole new tune id
        _sudo, _path, *argv = shlex.split(answer["next"][1]["call"])
        assert tune.build_parser(resolve_rounds=False).parse_args(argv).tune == fingerprint


@pytest.mark.parametrize("named, code", [(None, "measurement_baseline_unavailable"), ("f" * 64, "not_found")])
def test_a_refused_base_names_status_not_schema(bank, tmp_path, capsys, named, code):
    """``schema`` cannot resolve a base; status lists the banked tunes a document may name."""
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps(document(named)))
    assert tune.main(["check", str(path), "--root", str(bank)]) == EXIT_REFUSED
    answer = json.loads(capsys.readouterr().out)
    assert (answer["code"], answer["next"][0]["call"]) == (code, tune_call("status", installed=True))


@pytest.mark.parametrize("verb", ["check", "save"])
def test_cli_refusal_banks_nothing(base, bank, tmp_path, capsys, verb):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(document(base.fingerprint, {"room": {}, "bass": {**BASS_EXTENSION, "low_boost_db": 99}})))
    args = [verb, str(path), "--root", str(bank)]
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert tune.main(args) == 1
    answer = json.loads(capsys.readouterr().out)
    assert (answer["status"], answer["evidence"]["section"], answer["code"]) == ("refused", "bass", "bass_descriptor_malformed")
    assert answer["next"][0]["call"] == tune_call("schema", "bass", "--base", base.fingerprint, "--root", str(bank),
                                                  installed=True)
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
@pytest.fixture
def saved_tune(bank):

    topology = mono_output_topology()
    applied = deepcopy(_applied_profile(topology))
    snapshot = applied["recomposition_snapshot"]
    snapshot["corrections"] = {
        "woofer": {"gain_db": 0.0, "delay_ms": 0.11, "inverted": False},
        "tweeter": {"gain_db": -10.8, "delay_ms": 0.0, "inverted": True},
    }
    snapshot["room_correction"] = _room_correction()
    snapshot["measured_candidate_fingerprint"] = None
    bank_applied_fixture(applied)
    return topology, applied


@pytest.mark.parametrize("base_kind", ["saved", "banked"])
def test_bass_compose_uses_saved_layers_without_reviving_old_candidate(bank, saved_tune, tmp_path, monkeypatch, capsys, bass_round, bass_packet, base_kind):

    v2state.set_state_path_for_tests(tmp_path / "v2_state.json")
    topology, applied = saved_tune
    original = deepcopy(applied)
    monkeypatch.setattr(tune_base, "load_output_topology_strict", lambda: topology)
    monkeypatch.setattr(tune_base, "load_applied_baseline_profile_state", lambda: applied)
    # The applied tune is the base, not the round's own candidate.
    monkeypatch.setattr(tune_document, "unnamed_base", prescription_document_mod.unnamed_base)
    bass = tmp_path / "bass.json"
    base = None if base_kind == "saved" else publish_authored_candidate(
        candidate_from_applied_profile(topology, applied), root=bank,
    ).fingerprint
    bass.write_text(json.dumps(document(base, {"bass": bass_document(bass_packet)})))
    assert tune.main([
        "save", str(bass), "--root", str(bank), "--round", str(bass_round),
    ]) == 0
    answer = json.loads(capsys.readouterr().out)
    child = find_banked_candidate(answer["candidate_fingerprint"], root=bank).candidate
    snapshot = applied["recomposition_snapshot"]
    assert driver_corrections(child) == snapshot["corrections"]
    assert child.alignment == MeasuredCrossoverAlignment(110, "woofer", "invert")
    assert child.room_correction == snapshot["room_correction"]
    assert child.analysis["measurement_status"] == "unmeasured"
    assert child.bass_extension == _bass_descriptor().payload()
    preset = ActiveSpeakerPreset.from_mapping(snapshot["preset"])
    profile = MeasurementGraphProfile(preset, topology, {"woofer": 0, "tweeter": 1}, "null", empty_protection(preset))
    baseline = yaml.safe_load(compile_tuning_graph(profile, candidate=candidate_from_applied_profile(topology, applied)))
    proposed = yaml.safe_load(compile_tuning_graph(profile, scope="candidate", candidate=child))
    assert validated_base_graph(proposed, child.bass_extension, (0,)) == baseline
    assert applied == original
    assert v2state.load_v2_state() is None
    v2state.set_state_path_for_tests(None)


@pytest.mark.parametrize("change", [None, "bass_off", "speaker", "room"])
def test_composition_inherits_downstream_layers_until_explicitly_cleared(bank, change):

    base = replace(_candidate(room_correction=_room_correction()), bass_extension=BASS_EXTENSION)
    row = publish_authored_candidate(replace(base, analysis={"measurement_status": "unmeasured"}), root=bank)
    child = compose_candidate(
        row, sections=({"driver": {"role_attenuations_db": base.role_attenuations_db,
                                  "linearization": base.linearization}} if change == "speaker" else
                       {"room": base.room_correction} if change == "room" else
                       {"bass": None} if change == "bass_off" else {}),
    )
    assert bool(child.bass_extension) is (change != "bass_off")
    assert child.room_correction == base.room_correction
    assert child.linearization == base.linearization


@pytest.mark.parametrize("descriptor, code", [([], "prescription_malformed"), ({"low_boost_db": 4}, "bass_descriptor_malformed")])
def test_bass_compose_refuses_malformed_descriptor(bank, tmp_path, capsys, descriptor, code):
    base = _candidate()
    _publish(bank, base)
    path = tmp_path / "bass.json"
    path.write_text(json.dumps(document(base.fingerprint, {"bass": descriptor})))
    assert tune.main([
        "save", str(path), "--root", str(bank),
    ]) == 1
    answer = json.loads(capsys.readouterr().out)
    assert answer["code"] == code
    assert len(banked_candidates(root=bank)) == 1


@pytest.mark.parametrize("delay", [-100, 100])
def test_all_sections_form_one_proved_candidate(base, evidence, bass_packet, delay):
    sections = {
        "driver": driver_document([{"role": "woofer", "biquad_type": "Peaking", "freq": 900, "q": 1, "gain": 2}], dict(evidence.packet)),
        "blend": blend_document([{"biquad_type": "Peaking", "freq": 1500, "q": 1, "gain": -1}], dict(evidence.packet)),
        "alignment": {"delay_us": delay, "basis_delay_us": 0, "basis_artifacts": ["alignment.json"]},
        "topology": {"fc_hz": 2000, "order": 4, "basis_artifacts": ["fc.json"]},
        "room": room_document(filters=ROOM_CUTS), "bass": bass_document(bass_packet),
    }
    child = judge_prescription_document(document(base.fingerprint, sections), base=base, evidence=evidence)
    assert set(child.analysis["resolution"].values()) == {"document"}
    assert child.alignment == MeasuredCrossoverAlignment(abs(delay), "woofer" if delay < 0 else "tweeter", "keep")
    assert candidate_topology(child)["fc_hz"] == 2000
    assert child.room_correction and child.bass_extension
    emitted = compile_candidate_config(child, playback_device="null")
    prove_candidate_config(child, emitted)
    assert yaml.safe_load(emitted)["devices"]["volume_limit"] == 0.0


@pytest.mark.parametrize("one_way", [False, True])
def test_a_blend_document_judges_over_the_overlap_band_its_round_trusts(bank, base, evidence, one_way):
    """ADR-0402: the base crosses at 1600 Hz and the round's far take trusts 1000 Hz up."""
    if one_way:
        base = publish_authored_candidate(replace(_candidate(preset=_one_way_preset(), trims={"full_range": 0.0}),
                                                  analysis={"measurement_status": "unmeasured"}), root=bank)
    evidence = replace(evidence, sources={**evidence.sources, "manifest": {"sets": [
        {"set_id": "base", "capture_basis": {}, "takes": [measure_take(1000.0, None)]}]}})
    raw = document(base.fingerprint, {"blend": blend_document(
        [{"biquad_type": "Peaking", "freq": 1500, "q": 1, "gain": -1}], dict(evidence.packet))})
    if one_way:
        with pytest.raises(PrescriptionDocumentRefused) as refused:
            judge_prescription_document(raw, base=base, evidence=evidence)
        assert (refused.value.section, refused.value.code) == ("blend", REGION_UNAVAILABLE)
        return
    judged = judge_prescription_document(raw, base=base, evidence=evidence).analysis["evidence"]["prescriptions"]
    assert judged["blend"]["band_hz"] == [1000.0, 3200.0]


@pytest.mark.parametrize("boost", [False, True])
def test_blend_cuts_past_the_count_and_the_region_pass_and_a_boost_still_refuses(base, evidence, boost):
    """ADR-0461: six cuts, one far outside the region, are advised and compose; a boost stays
    refused, since the blend door has no band to check it against the tweeter's floor."""
    filters = [{"biquad_type": "Peaking", "freq": 1000.0 + 100.0 * i, "q": 2, "gain": -1} for i in range(5)]
    filters.append({"biquad_type": "Peaking", "freq": 100.0, "q": 2, "gain": 3.0 if boost else -1})
    raw = document(base.fingerprint, {"blend": blend_document(filters, dict(evidence.packet))})
    if boost:
        with pytest.raises(PrescriptionDocumentRefused) as refused:
            judge_prescription_document(raw, base=base, evidence=evidence)
        assert (refused.value.section, refused.value.code) == ("blend", "boost_route_unavailable")
        return
    child = judge_prescription_document(raw, base=base, evidence=evidence)
    receipt = child.analysis["evidence"]["prescriptions"]["blend"]
    assert [entry["code"] for entry in receipt["advisories"]] == ["filter_count_exceeded", "filter_outside_region"]
    assert len(child.blend_correction) == 6
    prove_candidate_config(child, compile_candidate_config(child, playback_device="null"))


@pytest.mark.parametrize("section, payload, code", [
    ("alignment", {"delay_us": 300, "basis_delay_us": 0, "basis_artifacts": ["alignment.json"]}, None),
    ("topology", {"fc_hz": 2000, "order": 2, "basis_artifacts": ["fc.json"]}, "topology_slope_below_declared_requirement"),
])
def test_structural_bounds_use_proposed_topology(base, evidence, section, payload, code):
    sources = deepcopy(dict(evidence.sources))
    tweeter = sources["draft"]["manual_settings"]["drivers"][1]
    tweeter["recommended_highpass_hz"] = 1600
    tweeter["recommended_highpass_slope_db_per_octave"] = 24
    sections = {"topology": {"fc_hz": 2000, "order": 4, "basis_artifacts": ["fc.json"]}, section: payload}
    if code is None:
        child = judge_prescription_document(document(base.fingerprint, sections), base=base, evidence=replace(evidence, sources=sources))
        receipt = child.analysis["evidence"]["prescriptions"]["alignment"]
        assert (receipt["residual_us"], receipt["lobe_us"], receipt["out_of_lobe"]) == (300, 250, True)
        return
    with pytest.raises(PrescriptionDocumentRefused) as refused:
        judge_prescription_document(document(base.fingerprint, sections), base=base, evidence=replace(evidence, sources=sources))
    assert (refused.value.section, refused.value.code) == (section, code)


@pytest.mark.parametrize("fc_hz, code", [(9000.0, None), (900.0, "below_declared_floor")])
def test_a_corner_and_a_delay_past_their_taste_thresholds_pass_and_the_tweeter_floor_still_refuses(
        base, evidence, fc_hz, code):
    """ADR-0461: a corner far above the woofer's band and a delay far outside the preset's window
    are advised; the same document with the corner below the tweeter's declared floor refuses."""
    sections = {"topology": {"fc_hz": fc_hz, "order": 4, "basis_artifacts": ["fc.json"]},
                "alignment": {"delay_us": 15_000, "basis_artifacts": ["alignment.json"]}}
    raw = document(base.fingerprint, sections)
    if code is not None:
        with pytest.raises(PrescriptionDocumentRefused) as refused:
            judge_prescription_document(raw, base=base, evidence=evidence)
        assert (refused.value.section, refused.value.code) == ("topology", code)
        return
    child = judge_prescription_document(raw, base=base, evidence=evidence)
    receipt = child.analysis["evidence"]["prescriptions"]
    assert {name: [entry["code"] for entry in receipt[name]["advisories"]] for name in sections} == {
        "topology": ["above_lower_driver_band"], "alignment": ["prescription_outside_declared_window"]}
    assert candidate_topology(child)["fc_hz"] == fc_hz


def test_whole_graph_proof_refusal_banks_nothing(base, bank, tmp_path, monkeypatch, capsys):

    def refuse(candidate, config):
        raise MeasuredCrossoverCandidateError("composed_graph_invalid", "test proof refusal")

    monkeypatch.setattr("jasper.active_speaker.rounds.prescription.compose.prove_candidate_config", refuse)
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps(document(base.fingerprint)))
    assert tune.main(["save", str(path), "--root", str(bank)]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "composed_graph_invalid"
    assert len(banked_candidates(root=bank)) == 1


@pytest.mark.parametrize("diameter", [None, 200.0])
def test_cli_round_evidence_judges_and_banks_one_combined_document(base, bank, tmp_path, capsys, round_bank, bass_round, bass_packet, diameter):

    round_dir, _ = round_bank
    draft_path = round_dir / "design-draft.json"
    draft = json.loads(draft_path.read_text())
    draft["manual_settings"]["drivers"][0]["radiating_diameter_mm"] = diameter
    draft_path.write_text(json.dumps(draft))
    view = json.loads((round_dir / "room.json").read_text())
    view["median"]["set_id"] = write_manifest(round_dir, cleared_layers=IN_ROOM_CLEARED)["sets"][0]["set_id"]
    (round_dir / "room.json").write_text(json.dumps(view))
    store_banked_evidence(round_dir)
    _, packet, _ = read_round(round_dir)
    raw = document(base.fingerprint[:12], {
        "bass": bass_document(bass_packet),
        "driver": driver_document([{"role": "woofer", "biquad_type": "Peaking", "freq": 900, "q": 1, "gain": -2}], packet),
        "room": room_document(filters=ROOM_CUTS, sha256=room_median_sha256(view["median"])),
        "alignment": {"delay_us": 100, "basis_delay_us": 0, "basis_artifacts": ["alignment.json"]},
        "topology": {"fc_hz": 2000, "order": 4, "basis_artifacts": ["fc.json"]},
    })
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps(raw))
    assert tune.main(["check", str(path), "--detail", "--round", str(round_dir), "--root", str(bank)]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert set(preview["sections"]) == set(raw["sections"])
    assert "displaced_filters" in preview["sections"]["driver"]
    ceiling = preview["sections"]["topology"]["beaming_ceiling_hz"]
    assert ceiling == (None if diameter is None else pytest.approx(beaming_onset_hz(diameter)))
    assert len(banked_candidates(root=bank)) == 1
    assert tune.main(["save", str(path), "--round", str(round_dir), "--root", str(bank)]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["candidate_fingerprint"] == preview["candidate_fingerprint"]
    child = find_banked_candidate(answer["candidate_fingerprint"], root=bank).candidate
    # A document names its base by a start of the fingerprint; the banked child keeps the whole one.
    assert child.analysis["base"]["fingerprint"] == base.fingerprint
    assert child.analysis["evidence"]["packet_fingerprint"] == packet["packet_fingerprint"]
    assert preview["sections"]["room"]["round_id"] == round_dir.name
    assert preview["sections"]["bass"]["round_id"] == bass_round.name
    assert child.bass_extension == _bass_descriptor().payload()
    assert child.analysis["evidence"]["prescriptions"] == preview["sections"]
    assert child.analysis["room_source"]["prescription_sha256"] == prescription_sha256(contract_json(preview["sections"]["room"]).encode())
    assert len(banked_candidates(root=bank)) == 2


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), 10 ** 400])
def test_driver_numeric_refusals_keep_the_judges_code(base, evidence, value):
    raw = driver_document([{"role": "woofer", "biquad_type": "Peaking", "freq": 900, "q": 1, "gain": value}], dict(evidence.packet))
    with pytest.raises(PrescriptionDocumentRefused) as refused:
        judge_prescription_document(document(base.fingerprint, {"driver": raw}), base=base, evidence=evidence)
    assert (refused.value.section, refused.value.code) == ("driver", "driver_filter_malformed")


@pytest.mark.parametrize("base_choice", ["saved", "banked"])
def test_saved_base_preview_and_invalid_composition_banks_no_child(bank, saved_tune, tmp_path, monkeypatch, capsys, base_choice):
    topology, applied = saved_tune
    monkeypatch.setattr(tune_base, "load_output_topology_strict", lambda: topology)
    monkeypatch.setattr(tune_base, "load_applied_baseline_profile_state", lambda: applied)
    base_name = None if base_choice == "saved" else publish_authored_candidate(candidate_from_applied_profile(topology, applied), root=bank).fingerprint
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps(document(base_name)))
    assert tune.main(["check", str(path), "--root", str(bank)]) == 0
    assert not {"status", "ok", "code", "error"} & json.loads(capsys.readouterr().out).keys()
    path.write_text(json.dumps(document(base_name, {"bass": {"low_boost_db": 99}})))
    assert tune.main(["save", str(path), "--root", str(bank)]) == 1
    assert json.loads(capsys.readouterr().out)["evidence"]["section"] == "bass"
    assert len(banked_candidates(root=bank)) == 1


def test_a_saved_base_judge_reads_the_applied_profile_state_once(saved_tune, monkeypatch):
    """The base candidate and the composition both need that state; one read
    serves both, so a judge cannot see two different files."""
    topology, applied = saved_tune
    reads = []
    monkeypatch.setattr(tune_base, "load_output_topology_strict", lambda: topology)
    for owner in (tune_base, prescription_document_mod):
        monkeypatch.setattr(owner, "load_applied_baseline_profile_state", lambda: (reads.append(1), applied)[1])

    base, state = prescription_document_mod.unnamed_base()
    prescription_document_mod.judge_prescription_document(
        prescription_document_mod.saved_document({"driver": {}}, "Read the state once."), base=base, base_profile=state)

    assert len(reads) == 1


@pytest.mark.parametrize("explicit_envelope", [False, True])
@pytest.mark.parametrize("passive", [False, True])
def test_room_digest_names_judged_envelope_and_inheritance_drops_stale_match(base, bank, evidence, explicit_envelope, passive):
    if passive:
        box = mono_output_topology(mode="full_range_passive")
        preset, _ = build_passive_mains_preset(box)
        base = publish_authored_candidate(MeasuredCrossoverCandidate(
            program_id="passive", analysis={"measurement_status": "unmeasured"},
            source_preset=preset, role_attenuations_db={"full_range": 0.0},
        ), root=bank)
        evidence = replace(evidence, sources={**evidence.sources, "draft": {"topology": box.to_dict()}})
    section = room_document()
    section.pop("rationale", None)
    if not explicit_envelope:
        for key in ("kind", "artifact_schema_version"):
            section.pop(key)
    raw = document(base.fingerprint, {"room": section})
    child = judge_prescription_document(raw, base=base, evidence=evidence)
    assert ("speaker" in child.analysis["evidence"]["contracts"]) is not passive
    judged = child.analysis["evidence"]["prescriptions"]["room"]
    source = child.analysis["room_source"]
    assert source["prescription_sha256"] == prescription_sha256(contract_json(judged).encode())
    assert judged["rationale"] == raw["rationale"]
    assert "base_match" not in source
    changed = judge_prescription_document({**raw, "rationale": "A different reason."}, base=base, evidence=evidence)
    assert changed.analysis["room_source"]["prescription_sha256"] != source["prescription_sha256"]
    legacy = replace(child, analysis={**child.analysis, "room_source": {**source, "base_match": "match"}})
    row = publish_authored_candidate(legacy, root=bank)
    inherited = judge_prescription_document(document(row.fingerprint, {"driver": None}), base=row)
    assert inherited.analysis["resolution"]["room"] == "base"
    assert inherited.room_correction == child.room_correction
    assert inherited.analysis["room_source"] == source


@pytest.mark.parametrize("gain,trim,expected_spend", [(6.0, -9.52, 0.0), (39.0, 0.0, 40.0)])
def test_driver_door_prices_the_resolved_program(base, bank, evidence, gain, trim, expected_spend):
    from tests.active_speaker.tune.test_active_speaker_measured_crossover_candidate import _room_basis

    boosted_room = _room_correction(
        sides={"mono": [{"freq": 100.0, "q": 2.0, "gain": 2.0}]},
        basis=_room_basis(admitted_boosts_hz=[100.0]), boost_db_total=2.0, level_cost_db=2.0,
    )
    base = publish_authored_candidate(replace(base.candidate, room_correction=boosted_room), root=bank)
    section = driver_document([
        {"role": "tweeter", "biquad_type": "Peaking", "freq": 12000.0, "q": 4.0, "gain": gain},
    ], dict(evidence.packet), pinned_trim_db={"tweeter": trim})
    child = judge_prescription_document(document(base.fingerprint, {"driver": section, "room": {}}),
                                        base=base, evidence=evidence)
    text = compile_candidate_config(child, playback_device="null")
    prove_candidate_config(child, text)
    assert child.linearization["tweeter"]["filters"][0]["gain"] == gain
    spent = -yaml.safe_load(text)["filters"]["active_baseline_headroom"]["parameters"]["gain"]
    assert spent == pytest.approx(expected_spend, abs=0.01)


@pytest.fixture
def rear_base(bank):
    return publish_authored_candidate(replace(
        _candidate(preset=_rear_pair("mono")[0], trims={"woofer": 0.0, "tweeter": -3.5}),
        analysis={"measurement_status": "unmeasured"},
    ), root=bank)


@pytest.mark.parametrize("base_fixture,code", [
    ("base", "prescription_section_unavailable"), ("rear_base", None),
])
def test_a_rear_calibration_section_composes_into_the_banked_candidate(request, base_fixture, code):
    base = request.getfixturevalue(base_fixture)
    section = _rear_document()
    raw = document(base.fingerprint, {"rear_calibration": section})
    if code is not None:
        with pytest.raises(PrescriptionDocumentRefused) as caught:
            judge_prescription_document(raw, base=base)
        assert (caught.value.code, caught.value.section) == (code, "rear_calibration")
        return

    fitted = judge_prescription_document(raw, base=base)
    inherited = judge_prescription_document(document(base.fingerprint), base=base)

    assert fitted.rear_calibration == section
    assert fitted.analysis["resolution"]["rear_calibration"] == "document"
    assert fitted.analysis["evidence"]["prescriptions"]["rear_calibration"] == section
    assert fitted.fingerprint != inherited.fingerprint
    assert not inherited.rear_calibration
    assert "rear_calibration" not in inherited.analysis["resolution"]


@pytest.mark.parametrize("empty", [None, {}])
def test_clearing_the_rear_calibration_restores_the_base_absence(bank, rear_base, empty):
    fitted = publish_authored_candidate(judge_prescription_document(
        document(rear_base.fingerprint, {"rear_calibration": _rear_document()}), base=rear_base), root=bank)

    cleared = judge_prescription_document(
        document(fitted.fingerprint, {"rear_calibration": empty}), base=fitted)
    kept = judge_prescription_document(document(fitted.fingerprint), base=fitted)

    assert not cleared.rear_calibration
    assert cleared.analysis["resolution"]["rear_calibration"] == "cleared"
    assert kept.rear_calibration == fitted.candidate.rear_calibration
    assert cleared.fingerprint != kept.fingerprint
    # The cleared core is the pre-field shape, so the absence hashes as it did
    # before the section existed.
    assert "rear_calibration" not in cleared._core()
    assert MeasuredCrossoverCandidate.from_mapping(cleared.to_dict()).fingerprint == cleared.fingerprint


def test_a_refused_rear_calibration_names_its_section(rear_base):
    section = {**_rear_document(), "sample_rate_hz": 44100}
    with pytest.raises(PrescriptionDocumentRefused) as caught:
        judge_prescription_document(document(rear_base.fingerprint, {"rear_calibration": section}), base=rear_base)
    assert (caught.value.code, caught.value.section) == ("rear_calibration_invalid", "rear_calibration")


@pytest.mark.parametrize("verb", ["check", "save", "schema"])
@pytest.mark.parametrize("round_kind,expected,exit_code", [
    ("missing", "round_not_found", 2), ("empty", "round_not_found", 2),
    ("malformed", "evidence_unreadable", 2), ("io", "evidence_unreadable", 2),
])
def test_cli_names_missing_round_separately_from_read_faults(base, bank, tmp_path, capsys, monkeypatch,
                                                           verb, round_kind, expected, exit_code):
    path = tmp_path / "prescription.json"
    path.write_text(json.dumps(document(base.fingerprint)))
    round_path = tmp_path / "round"
    if round_kind == "empty":
        round_path.mkdir()
    elif round_kind == "malformed":
        (round_path / "bundle").mkdir(parents=True)
    elif round_kind == "io":
        def unreadable(_path):
            raise PermissionError()
        monkeypatch.setattr(tune_document, "round_inputs", unreadable)
    args = [verb, "--round", str(round_path)]
    if verb != "schema":
        args += [str(path), "--root", str(bank)]
    assert tune.main(args) == exit_code
    answer = json.loads(capsys.readouterr().out)
    assert answer["code"] == expected
    assert len(banked_candidates(root=bank)) == 1


def _below_the_apply_floor(**_):
    """The apply door's floor refusal, as the speaker answers it and ``jts-tune apply`` prints it."""
    with pytest.raises(CrossoverBelowDeclaredFloor) as refused:
        assert_crossover_honours_declared_floor(_floor_preset(_floor_region(fc_hz=2250.0), floor_hz=2500.0))
    answer = refusal_envelope(CrossoverV2Refused(str(refused.value), code=refused.value.reason,
                                                 issues=refused.value.issues))
    return lambda: speaker_refused(EXIT_REFUSED, refused.value.reason, answer, next_call=None), 2250.0, 2500.0


def _sections(base, evidence, sections, value, limit, **over):
    """A document whose ``sections`` one door refuses, as ``jts-tune`` prints a document refusal."""
    with pytest.raises(PrescriptionDocumentRefused) as refused:
        judge_prescription_document(document(base.fingerprint, sections), base=base, evidence=replace(evidence, **over))
    return (lambda: tune_document._document_failure(argparse.Namespace(round=None, root=None, set=None), refused.value),
            value, limit)


def _slope(base, evidence, **_):
    sources = deepcopy(dict(evidence.sources))
    sources["draft"]["manual_settings"]["drivers"][1]["recommended_highpass_slope_db_per_octave"] = 24
    return _sections(base, evidence, {"topology": {"fc_hz": 2000, "order": 2, "basis_artifacts": ["fc.json"]}},
                     12.0, 24.0, sources=sources)


def _headroom(evidence, bank, **_):
    base = publish_authored_candidate(replace(_candidate(), analysis={"measurement_status": "unmeasured"}), root=bank)
    boost = {"biquad_type": "Peaking", "freq": 100.0, "q": 1.0, "gain": 45.0}
    with pytest.raises(ProgramHeadroomExhausted) as emitted:
        compile_candidate_config(replace(base.candidate, linearization={"woofer": {"filters": [boost]}}),
                                 playback_device="null")
    return _sections(base, evidence, {"driver": driver_document([{"role": "woofer", **boost}], dict(evidence.packet))},
                     emitted.value.charge_db, 40.0)


def _driver(filters, value, limit, **pins):
    return lambda base, evidence, **_: _sections(
        base, evidence, {"driver": driver_document(filters, dict(evidence.packet), **pins)}, value, limit)


def _bass(change, value, limit):
    return lambda base, evidence, bass_packet, **_: _sections(
        base, evidence, {"bass": {**bass_document(bass_packet), **change}}, value, limit)


@pytest.mark.parametrize("case", [
    _bass({"detector_lowpass_hz": 250.0}, 250.0, 200.0),
    _bass({"linkwitz_transform": {"source_hz": 60.0, "source_q": 2.0, "target_hz": 30.0, "target_q": 0.7}}, 2.0, 1.5),
    _slope,
    _driver([{"role": "tweeter", "biquad_type": "Peaking", "freq": 1000.0, "q": 1.0, "gain": 2.0}], 1000.0, 1600.0),
    _driver([], 1.0, 0.0, pinned_trim_db={"tweeter": 1.0}),
    _driver([], -100.0, DRIVER_TRIM_MIN_DB, pinned_trim_db={"tweeter": -100.0}),
    _headroom,
    _below_the_apply_floor,
], ids=["bass_detector", "bass_linkwitz", "slope", "passband", "trim_above", "trim_below", "headroom", "apply_floor"])
def test_a_refusal_that_compares_a_number_prints_the_number_and_its_limit(base, bank, evidence, bass_packet, case, capsys):
    """#6400: a refusal gives the number that failed beside the limit it failed."""
    render, value, limit = case(base=base, bank=bank, evidence=evidence, bass_packet=bass_packet)
    with tune_answers():
        assert render() == EXIT_REFUSED
    printed = json.loads(capsys.readouterr().out)
    assert (printed["failed"]["value"], printed["failed"]["limit"]) == (pytest.approx(value), pytest.approx(limit))
    if case is _below_the_apply_floor:
        assert [shlex.split(entry["call"])[-2:] for entry in printed["next"]] == [["schema", "topology"]]
