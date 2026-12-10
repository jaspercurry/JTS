# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune fit alignment``, the timing block of ``facts`` and the alignment door's fit advisories (ADR-0464)."""

from __future__ import annotations

import json
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from jasper.active_speaker.baseline_record import _candidate_timing
from jasper.active_speaker.bundles import mark_state
from jasper.active_speaker.candidate_bank import find_banked_candidate, publish_authored_candidate
from jasper.active_speaker.crossover_v2.round_inputs import take_artifact_path
from jasper.active_speaker.crossover_v2.prescription_document import (
    PrescriptionDocumentRefused, PrescriptionEvidence, judge_prescription_document,
)
from jasper.active_speaker.crossover_v2.record_index import measurement_documents
from jasper.active_speaker.measured_crossover_candidate import MeasuredCrossoverAlignment
from jasper.active_speaker.crossover_v2.round_inputs import PACKET_FILENAME, prescription_sources, round_inputs
from jasper.active_speaker.round_bank import bank_round
from jasper.active_speaker.round_bookkeeping import run_bookkeeping
from jasper.active_speaker.round_facts import round_facts
from jasper.audio_measurement.program_analysis.model import (
    FIT_LEFT_SEED_LOBE, FIT_MARGIN_NOT_ABOVE_SPREAD, FIT_ONE_REPEAT, fit_held_back,
)
from jasper.audio_measurement.timing_verification import timing_next_action
from jasper.cli import tune

from tests.run_manifest_fixture import manifest_set, write_manifest
from tests.test_active_speaker_measured_crossover_candidate import _candidate
from tests.test_speaker_fit import speaker_round as speaker_round

#: A fit the commit rule passes: margin above the repeat spread, in the seed's lobe.
FIT = {"fit_delay_us": 120.0, "fit_polarity": "inverted", "margin_db": 0.8, "repeat_spread_db": 0.1,
       "repeat_spread_us": 12.0, "residual_rms_db": 0.4, "fit_band_hz": [1500.0, 3200.0], "repeat_count": 4,
       "left_anchor_lobe": False, "timing_needs": None, "timing_verdict": "measured", "delay_us": 120.0,
       "polarity": "inverted"}
HELD = {**FIT, "margin_db": 0.05, "timing_verdict": "needs_measurement", "delay_us": None}
BAND = {**{key: None for key in FIT}, "timing_verdict": "needs_measurement", "timing_needs": {
    "reason": "band_not_covered", "fc_hz": 2000.0, "overlap_band_hz": [1600.0, 4000.0], "trusted_from_hz": 2400.0}}


@pytest.fixture
def timing_round(speaker_round, tmp_path):
    """A banked speaker round whose MEASURE take's timing analysis is the given fields; the bank root; the base."""
    root, record, *_ = speaker_round
    inputs = round_inputs(root)
    row = next(row for row, _ in measurement_documents(inputs.session_dir) if row.phase == "measure")
    bank = tmp_path / "candidates"
    base = publish_authored_candidate(replace(_candidate(), analysis={"measurement_status": "unmeasured"}), root=bank)

    def make(analysis: dict[str, Any]) -> tuple[Path, Path, str]:
        taken = {**record, "analysis": {**record["analysis"], **analysis}}
        take_artifact_path(inputs.session_dir, row.path).write_text(json.dumps(taken))
        group = {**manifest_set([(row.path, taken)], set_id="speaker-set"), "base": True}
        group["capture_basis"].update(role="woofer")
        write_manifest(root, groups=[group])
        mark_state(inputs.session_dir, "applied")
        banked = bank_round(inputs.session_dir, campaign_root=tmp_path / "bank", state_path=inputs.state_path,
                            design_draft_path=root / "design-draft.json", view_runner=run_bookkeeping).path
        return banked, bank, base.fingerprint
    return make


def _run(capsys, *argv: str) -> tuple[int, dict[str, Any]]:
    code = tune.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def _fit(capsys, made, *argv: str) -> tuple[int, dict[str, Any]]:
    round_dir, bank, base = made
    return _run(capsys, "fit", "alignment", "--round", str(round_dir), "--root", str(bank), "--base", base, *argv)


def _check(capsys, made, document: Path) -> tuple[int, dict[str, Any]]:
    round_dir, bank, _ = made
    return _run(capsys, "check", str(document), "--round", str(round_dir), "--root", str(bank))


@pytest.mark.parametrize("margin, spread, lobe, held", [
    (0.8, 0.1, False, None), (0.1, 0.1, False, FIT_MARGIN_NOT_ABOVE_SPREAD), (0.8, None, False, FIT_ONE_REPEAT),
    (0.8, 0.1, True, FIT_LEFT_SEED_LOBE)])
def test_the_commit_rule_names_the_number_that_holds_a_fit_back(margin, spread, lobe, held):
    assert fit_held_back(margin, spread, lobe) == held


def test_the_default_writes_no_section_and_carries_the_committed_fit_forward(capsys, tmp_path, timing_round):
    made = timing_round(FIT)
    out = tmp_path / "doc.json"
    code, answer = _fit(capsys, made, "--out", str(out))
    assert code == 0, answer
    assert len(json.dumps(answer)) < 2_400
    assert (answer["alignment"], answer["source"], answer["held"], answer["brief"]) == (
        None, "measured", None, {"use": "rule"})
    assert answer["fit"] == {"delay_us": 120.0, "spread_us": 12.0, "polarity": "inverted", "margin_db": 0.8,
                             "spread_db": 0.1, "residual_rms_db": 0.4, "band_hz": [1500.0, 3200.0], "repeats": 4}
    assert json.loads(out.read_text())["sections"] == {}
    assert shlex.split(answer["next"][0]["call"])[2] == "status"
    code, answer = _fit(capsys, made, "--brief", '{"use": "fit"}', "--out", str(out))
    section = json.loads(out.read_text())["sections"]["alignment"]
    assert (section["delay_us"], section["polarity"], section["basis_delay_us"]) == (120.0, "invert", 120.0)
    code, checked = _check(capsys, made, out)
    assert code == 0 and checked["sections"]["alignment"]["advisories"] == [], checked


def test_the_fit_sets_only_the_alignment_section_of_a_document(capsys, tmp_path, timing_round):
    """``use: fit`` sets the section; the rule, which writes none, clears it; the rest of the document stays."""
    made = timing_round(FIT)
    out = tmp_path / "doc.json"
    kept = {"kind": "jts_prescription", "schema": 1, "rationale": "mine", "base": made[2],
            "sections": {"topology": {"fc_hz": 2000, "order": 4}}}
    out.write_text(json.dumps(kept))
    _, pinned = _fit(capsys, made, "--brief", '{"use": "fit"}', "--out", str(out))
    assert pinned["sections"] == ["alignment", "topology"]
    assert json.loads(out.read_text()) == {**kept, "sections": {**kept["sections"], "alignment": pinned["alignment"]}}
    _, ruled = _fit(capsys, made, "--out", str(out))
    assert (ruled["sections"], json.loads(out.read_text())) == (["topology"], kept)


def test_a_held_fit_leaves_the_base_and_use_fit_pins_it_with_the_advisory(capsys, tmp_path, timing_round):
    made = timing_round(HELD)
    held = {"reason": FIT_MARGIN_NOT_ABOVE_SPREAD, "margin_db": 0.05, "spread_db": 0.1}
    code, answer = _fit(capsys, made)
    assert code == 0, answer
    assert (answer["alignment"], answer["source"], answer["held"]) == (None, "base", held)
    measure, words = (shlex.split(one["call"]) for one in answer["next"])
    assert measure[2:4] == ["plan", "--program"]
    assert words[2:4] == ["fit", "alignment"] and json.loads(words[words.index("--brief") + 1]) == {"use": "fit"}
    out = tmp_path / "doc.json"
    code, answer = _fit(capsys, made, "--brief", '{"use": "fit"}', "--out", str(out))
    assert (code, answer["source"], answer["held"]) == (0, "base", held), answer
    code, checked = _check(capsys, made, out)
    advisory, = checked["sections"]["alignment"]["advisories"]
    assert code == 0
    assert {key: advisory[key] for key in ("code", "value", "limit", "unit")} == {
        "code": "prescription_fit_held_back", "value": 0.05, "limit": 0.1, "unit": "dB"}


def test_a_pin_on_what_the_rule_resolves_is_no_held_back_advisory(capsys, tmp_path, timing_round):
    round_dir, bank, _ = timing_round(HELD)
    timed = MeasuredCrossoverAlignment(delay_us=120.0, delay_role="tweeter", polarity="invert")
    base = publish_authored_candidate(replace(_candidate(alignment=timed), analysis={"measurement_status": "unmeasured"}),
                                      root=bank)
    made = round_dir, bank, base.fingerprint
    code, checked = _check(capsys, made, _pinned(tmp_path / "rule.json", made, 120.0, "invert"))
    assert code == 0 and checked["sections"]["alignment"]["advisories"] == [], checked


@pytest.mark.parametrize("analysis, advised", [(FIT, [1.0, -1.0]), (HELD, None)])
def test_a_pinned_polarity_against_a_committed_fit_is_an_advisory(capsys, tmp_path, timing_round, analysis, advised):
    made = timing_round(analysis)
    code, checked = _check(capsys, made, _pinned(tmp_path / "keep.json", made, 120.0, "keep"))
    found = [[one["value"], one["limit"]] for one in checked["sections"]["alignment"]["advisories"]
             if one["code"] == "prescription_polarity_off_fit"]
    assert code == 0 and found == ([advised] if advised else []), checked


def _pinned(path: Path, made, delay_us: float, polarity: str | None = None) -> Path:
    section = {"kind": "jts_crossover_alignment_prescription", "artifact_schema_version": 1, "delay_us": delay_us,
               **({"polarity": polarity} if polarity else {})}
    document = {"kind": "jts_prescription", "schema": 1, "base": made[2], "rationale": "pin",
                "sections": {"alignment": section}}
    path.write_text(json.dumps(document))
    return path


def test_a_pin_off_the_fit_is_an_advisory_and_past_the_dsp_reach_a_refusal(capsys, tmp_path, timing_round):
    made = timing_round(FIT)
    code, checked = _check(capsys, made, _pinned(tmp_path / "off.json", made, 420.0))
    advisory, = (one for one in checked["sections"]["alignment"]["advisories"]
                 if one["code"] != "prescription_outside_declared_window")
    assert code == 0
    assert {key: advisory[key] for key in ("code", "value", "limit", "unit")} == {
        "code": "prescription_delay_off_fit", "value": 300.0, "limit": 12.0, "unit": "us"}
    code, refused = _check(capsys, made, _pinned(tmp_path / "far.json", made, 25_000.0))
    assert (code, refused["code"]) == (1, "prescription_delay_invalid")


@pytest.mark.parametrize("analysis, code", [(BAND, "band_not_covered"),
                                            ({**BAND, "timing_needs": {"reason": "no_summed_capture"}},
                                             "no_summed_capture")])
def test_no_fit_refuses_with_its_numbers_and_the_measurement_to_make(capsys, timing_round, analysis, code):
    made = timing_round(analysis)
    exit_code, refused = _fit(capsys, made)
    assert (exit_code, refused["code"]) == (1, code)
    assert {key: refused["evidence"][key] for key in analysis["timing_needs"]} == analysis["timing_needs"]
    words = shlex.split(refused["next"][0]["call"])
    assert words[2:4] == ["plan", "--program"]
    tune.build_parser(resolve_rounds=False).parse_args(words[2:])


def test_facts_shows_the_timing_numbers_once(timing_round):
    round_dir, _, _ = timing_round(HELD)
    packet = json.loads((round_dir / PACKET_FILENAME).read_text())
    timing = round_facts(packet, banked_at=None)["facts"]["timing"]
    assert timing["fit"]["delay_us"] == packet["alignment"][0]["fit_delay_us"]
    assert (timing["verdict"], timing["reason"], timing["saved"]) == (
        "needs_measurement", FIT_MARGIN_NOT_ABOVE_SPREAD, None)


def test_the_band_hint_names_the_corner_and_the_floor():
    hint = timing_next_action({}, needs_measurement=True, needs=BAND["timing_needs"])
    assert hint["id"] == "measure_timing"
    assert hint != timing_next_action({}, needs_measurement=True)


@pytest.mark.parametrize("analysis", [FIT, HELD])
def test_the_default_document_records_what_no_section_records(capsys, tmp_path, timing_round, analysis):
    made = round_dir, bank, base_id = timing_round(analysis)
    out = tmp_path / "doc.json"
    assert _fit(capsys, made, "--out", str(out))[0] == 0
    base = find_banked_candidate(base_id, root=bank)
    evidence = PrescriptionEvidence(prescription_sources(round_inputs(round_dir)), {}, "", round_dir.name)
    fitted = json.loads(out.read_text())
    unpinned = {"kind": "jts_prescription", "schema": 1, "base": base_id, "rationale": "", "sections": {}}
    recorded = [_candidate_timing(judge_prescription_document(document, base=base, evidence=evidence), "now", None, None)
                for document in (fitted, unpinned)]
    assert recorded[0] == recorded[1]
    assert (recorded[0] or {}).get("provenance") == ("measured" if analysis is FIT else None)


@pytest.mark.parametrize("broken", [
    lambda group: {key: value for key, value in group.items() if key != "capture_basis"},
    lambda group: {**group, "takes": [{key: value for key, value in take.items() if key != "selected"}
                                      for take in group["takes"]]},
    lambda group: 42], ids=["no_capture_basis", "no_selected", "wrong_type"])
def test_a_manifest_the_timing_read_cannot_walk_refuses_as_composition_invalid(timing_round, broken):
    round_dir, bank, base_id = timing_round(FIT)
    sources = prescription_sources(round_inputs(round_dir))
    manifest = {**sources["manifest"], "sets": [broken(group) for group in sources["manifest"]["sets"]]}
    evidence = PrescriptionEvidence({**sources, "manifest": manifest}, {}, "", round_dir.name)
    document = {"kind": "jts_prescription", "schema": 1, "base": base_id, "rationale": "", "sections": {}}
    with pytest.raises(PrescriptionDocumentRefused) as refused:
        judge_prescription_document(document, base=find_banked_candidate(base_id, root=bank), evidence=evidence)
    assert refused.value.code == "composition_invalid"
