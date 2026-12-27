# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from jasper.active_speaker.declaration.draft import (
    DESIGN_DRAFT_KIND,
    ActiveSpeakerDesignDraftError,
    build_design_draft,
    load_design_draft,
    save_design_draft,
)
from jasper.active_speaker.declaration.driver_safety import DRIVER_RESEARCH_KIND
from jasper.active_speaker.declaration.draft import (
    normalise_driver_research,
    normalise_manual_settings,
    _normalise_candidate,
    design_draft_view,
    declared_driver_spacing_m,
)
from jasper.active_speaker.declaration.vocabulary import (
    supported_declaration_filter_types,
    supported_declaration_slopes_db_per_octave,
)
from jasper.platform.json_fields import CodedFieldError
from jasper.active_speaker.declaration.driver_pad import DriverPadError
from jasper.output.topology import OutputTopology
from jasper.active_speaker.declaration.installation import normalise_installation
from jasper.active_speaker.declaration.layout import build_speaker_layout
from jasper.active_speaker.declaration.driver_fields import DRIVER_CLASSES
from jasper.active_speaker.declaration.driver_safety import build_driver_research_context
from tests.active_speaker_fixtures import current_research, mono_output_topology, research_design_draft
from tests.active_speaker.declaration.test_driver_safety import _manual_settings, _operator_inputs, _research_result


def _topology() -> OutputTopology:
    return mono_output_topology(card_id=None)


L_PAD = {"kind": "l_pad", "series_ohm": 6.8, "shunt_ohm": 2.0}
L_PAD_SAVED = {**L_PAD, "attenuation_db": -14.4, "effective_impedance_ohm": 8.4}


def _driver(role: str = "woofer", **fields) -> dict:
    return {"role": role, "target_id": f"mono:{role}", **fields}


def _manual(*drivers: dict, **fields) -> dict:
    """The draft a manual declaration builds."""
    return build_design_draft(_topology(), manual_settings={"drivers": list(drivers), **fields})


def _saved_driver(**fields) -> dict:
    return _manual(_driver(**fields))["manual_settings"]["drivers"][0]


def _researched_topology():
    """A topology with a complete current packet for it, and its operator inputs."""
    topology, inputs = _topology(), _operator_inputs()
    return topology, _research_result(build_driver_research_context(topology, inputs)), inputs


def test_installation_round_trips_without_changing_driver_authority(tmp_path):
    manual = {"drivers": [{"role": "woofer", "target_id": "mono:woofer", "model": "Test driver"}],
              "driver_spacing_mm": 150}
    before = save_design_draft(_topology(), manual_settings=manual, path=tmp_path / 'draft.json')
    facts = {"amplifier_model": "TPA3255", "amplifier_gain_control": "Fixed; volume in software", "supply_voltage_v": 36,
             "passive_radiator_model": "E180HE-PR", "passive_radiator_added_mass_g": 0}
    manual['drivers'][0]['installation'] = facts
    path = tmp_path / 'draft.json'
    saved = save_design_draft(_topology(), manual_settings=manual, path=path)
    loaded = load_design_draft(topology=_topology(), path=path)
    assert loaded['manual_settings']['drivers'][0]['installation'] == facts
    assert declared_driver_spacing_m(loaded) == pytest.approx(.15)
    assert saved['driver_safety_profile'] == before['driver_safety_profile']
    assert 'installation' not in json.loads(path.read_text())
    assert normalise_installation({"amplifier_model": "TPA3255"}) == {"amplifier_model": "TPA3255"}


@pytest.mark.parametrize("facts,code", [
    ({"supply_voltage_v": -1}, "field_not_positive"),
    ({"supply_voltage_v": True}, "field_not_numeric"),
    ({"net_volume_l": float("inf")}, "field_not_finite"),
    ({"passive_radiator_count": 1.5}, "field_not_integer"),
    ({"passive_radiator_added_mass_g": -1}, "field_negative"),
    ({"safe_boost_db": 15}, "unknown_installation_fields"),
    ([], "field_not_object"),
])
def test_installation_rejects_invalid_facts(facts, code):
    with pytest.raises(CodedFieldError) as caught:
        _saved_driver(installation=facts)
    assert caught.value.code == code


def _research() -> dict:
    return {
        "kind": DRIVER_RESEARCH_KIND,
        "drivers": [
            {
                "role": "woofer",
                "model": "Epique E150HE-44",
                "manufacturer": "Dayton Audio",
                "nominal_impedance_ohm": 4,
                "usable_frequency_range_hz": [45, 5000],
                "recommended_lowpass_hz": 2500,
                "sources": ["https://example.test/woofer"],
            },
            {
                "role": "tweeter",
                "model": "F110M-8",
                "manufacturer": "Eminence",
                "nominal_impedance_ohm": 8,
                "recommended_highpass_hz": 2500,
                "gain_offset_db": -18.5,
                "sources": ["https://example.test/tweeter"],
            },
        ],
        "crossover_candidates": [
            {
                "between_roles": ["woofer", "tweeter"],
                "frequency_hz": 2500,
                "filter_type": "Linkwitz-Riley",
                "slope_db_per_octave": 24,
                "confidence": "medium",
                "rationale": "conservative starting point",
                "warnings": ["verify acoustic response before final use"],
            }
        ],
        "human_review": {
            "must_verify_wiring": True,
            "must_start_quiet": True,
            "needs_measurement_before_final": True,
        },
    }


def test_design_draft_persists_research_and_counts_its_revisions(tmp_path: Path):
    path = tmp_path / "active_speaker_design_draft.json"
    research, inputs = current_research(_topology(), _research())
    named = {**inputs, "woofer": "Dayton Epique E150HE-44", "tweeter": "Eminence F110M-8", "notes": "bench"}
    payload = save_design_draft(_topology(), driver_research=research, operator_inputs=named, path=path)
    loaded = load_design_draft(path)

    assert (payload["kind"], payload["status"], loaded["status"]) == (
        DESIGN_DRAFT_KIND, "ready_for_review", "ready_for_review")
    assert (payload["summary"]["driver_count"], payload["summary"]["crossover_candidate_count"]) == (2, 1)
    tweeter = payload["driver_research"]["drivers"][1]
    assert (tweeter["gain_offset_db"], tweeter["gain_offset_db_provenance"]) == (-18.5, "research_estimate")
    assert loaded["operator_inputs"]["tweeter"] == "Eminence F110M-8"

    again = save_design_draft(_topology(), operator_inputs={"notes": "second"}, path=path)
    assert (payload["revision"], again["revision"]) == (1, 2)
    assert load_design_draft(path)["operator_inputs"]["notes"] == "second"


def test_a_durable_save_fsyncs_and_every_save_is_group_readable(tmp_path: Path, monkeypatch) -> None:
    """#2292 scope 2: only ``durable=True`` fsyncs, the file and its directory.
    The accept seam runs as root while ``/sound/`` reads this store as
    ``jasper-web`` (group ``jasper``), so both saves stay 0640."""
    fsync_calls: list[int] = []
    monkeypatch.setattr(os, "fsync", lambda fd: fsync_calls.append(fd))
    path = tmp_path / "active_speaker_design_draft.json"
    for options, fsyncs in (({}, 0), ({"durable": True}, 2)):
        save_design_draft(_topology(), path=path, **options)
        assert len(fsync_calls) == fsyncs
        assert path.stat().st_mode & 0o777 == 0o640


def test_save_design_draft_refuses_a_non_finite_number_and_writes_nothing(
    tmp_path: Path, monkeypatch,
) -> None:
    """Non-finite stored values fail before the atomic write."""
    from jasper.active_speaker.declaration import draft as design_draft_mod

    path = tmp_path / "active_speaker_design_draft.json"
    save_design_draft(_topology(), path=path)
    good = path.read_text(encoding="utf-8")

    real_build = design_draft_mod.build_design_draft

    def _build_with_a_nan(*args, **kwargs):
        draft = real_build(*args, **kwargs)
        draft["manual_settings"] = {"drivers": [{"recommended_highpass_hz": float("nan")}]}
        return draft

    monkeypatch.setattr(design_draft_mod, "build_design_draft", _build_with_a_nan)
    with pytest.raises(ValueError):
        save_design_draft(_topology(), path=path)

    assert path.read_text(encoding="utf-8") == good


def test_driver_notes_share_one_bound():
    def researched(notes):
        raw = _research()
        raw["drivers"][0]["notes"] = notes
        return research_design_draft(_topology(), raw)["driver_research"]["drivers"][0]

    for author in (researched, lambda notes: _saved_driver(notes=notes)):
        assert len(author("x" * 2048)["notes"]) == 2048
        with pytest.raises(ActiveSpeakerDesignDraftError) as caught:
            author("x" * 2049)
        assert caught.value.code == "field_too_long"


def test_research_and_manual_drivers_share_field_normalisation() -> None:
    common = {
        "role": "woofer",
        "model": "Shared Model",
        "manufacturer": "Example Audio",
        "nominal_impedance_ohm": 4,
        "sensitivity_db_2v83_1m": 88.5,
        "usable_frequency_range_hz": [40, 4500],
        "recommended_highpass_hz": 35,
        "recommended_lowpass_hz": 2600,
        "gain_offset_db": -2.5,
        "driver_class": "soft_dome",
        "radiating_diameter_mm": 25,
        "notes": "same normalized fields",
    }
    sources = ["https://example.test/woofer"]
    research = {"artifact_schema_version": 2, "kind": DRIVER_RESEARCH_KIND,
                "drivers": [{**common, "sources": sources, "target_id": "mono:woofer"}]}
    (researched,) = normalise_driver_research(research)["drivers"]
    (manual,) = normalise_manual_settings({"drivers": [{**common, "sources": sources}]})["drivers"]

    assert (researched["gain_offset_db_provenance"], manual["gain_offset_db_provenance"]) == (
        "research_estimate", "operator_pinned")
    assert researched["sources"] == sources and "sources" not in manual
    assert researched.items() >= common.items() <= manual.items()


def test_research_requires_model_while_manual_driver_does_not() -> None:
    research, _ = current_research(_topology(), _research())
    research["drivers"][0].pop("model")
    with pytest.raises(ActiveSpeakerDesignDraftError) as caught:
        normalise_driver_research(research)
    assert caught.value.code == "field_required"
    assert "model" not in _saved_driver(notes="operator knows the installed driver")


def test_manual_crossover_settings_can_replace_ai_research():
    candidate = {"frequency_hz": 2200, "filter_type": "Linkwitz-Riley", "slope_db_per_octave": 24,
                 "confidence": "medium", "lower_polarity": "non-inverted", "upper_polarity": "inverted",
                 "delay_ms": 0.4, "delay_target_role": "tweeter"}
    payload = _manual(
        _driver(model="Epique E150HE-44", sensitivity_db_2v83_1m=83.3),
        _driver("tweeter", model="Eminence F110M-8", sensitivity_db_2v83_1m=108.0, gain_offset_db=-24.7),
        crossover_candidates=[_candidate(**candidate)])

    assert (payload["status"], payload["driver_research"]) == ("ready_for_review", None)
    assert payload["summary"].items() >= {
        "manual_driver_count": 2, "manual_crossover_candidate_count": 1,
        "missing_driver_info_target_ids": [], "missing_crossover_candidate_pairs": []}.items()
    assert "driver_research_missing" in {issue["code"] for issue in payload["issues"]}
    assert payload["manual_settings"]["drivers"][1]["gain_offset_db_provenance"] == "operator_pinned"
    assert payload["manual_settings"]["crossover_candidates"][0].items() >= candidate.items()
    # A crossover needs no driver beside it.
    alone = _manual(crossover_candidates=[_candidate(**candidate)])["manual_settings"]
    assert (alone["drivers"], len(alone["crossover_candidates"])) == ([], 1)


def test_ui_suggested_gain_provenance_survives_normalisation():
    saved = _saved_driver(gain_offset_db=-24.7, gain_offset_db_provenance="sensitivity_estimate")
    assert saved["gain_offset_db_provenance"] == "sensitivity_estimate"


def test_design_draft_without_research_is_honest_needs_research():
    payload = build_design_draft(_topology(), operator_inputs={"woofer": "Epique", "tweeter": "F110M-8"})
    assert (payload["status"], payload["driver_research"]) == ("needs_research", None)
    assert payload["summary"]["missing_driver_info_target_ids"] == ["mono:woofer", "mono:tweeter"]
    assert "driver_research_missing" in {issue["code"] for issue in payload["issues"]}


@pytest.mark.parametrize(("change", "code"), [
    (lambda raw: raw.update(kind="not_jts"), None),
    # The preview may choose a RESEARCH candidate over the operator's, so its
    # vocabulary is refused at the same door.
    (lambda raw: raw["crossover_candidates"][0].update(slope_db_per_octave=18), "unsupported_slope"),
], ids=["kind", "slope"])
def test_design_draft_rejects_unsupported_research(change, code):
    raw = _research()
    change(raw)
    with pytest.raises(ActiveSpeakerDesignDraftError) as caught:
        research_design_draft(_topology(), raw)
    assert code is None or caught.value.code == code


@pytest.mark.parametrize(("stored", "status", "code"), [
    ({"artifact_schema_version": 99}, "unreadable", "design_draft_unsupported_schema"),
    # A draft from before revisions reads as revision zero.
    ({}, "ready_for_review", None),
    ({"revision": True}, "unreadable", "design_draft_revision_invalid"),
    ({"revision": "3"}, "unreadable", "design_draft_revision_invalid"),
], ids=["schema", "no-revision", "boolean-revision", "text-revision"])
def test_a_stored_draft_that_cannot_be_read_fails_soft(tmp_path: Path, stored, status, code):
    path = tmp_path / "active_speaker_design_draft.json"
    path.write_text(json.dumps({
        "artifact_schema_version": 1, "kind": DESIGN_DRAFT_KIND, "status": "ready_for_review",
        **({"topology": _topology().to_dict(), "manual_settings": {"drivers": "nope"}} if code else {}), **stored,
    }), encoding="utf-8")

    loaded = load_design_draft(path, topology=_topology() if code else None)

    assert (loaded["status"], loaded["revision"]) == (status, 0)
    assert [issue["code"] for issue in loaded.get("issues", ())][:1] == ([code] if code else [])
    assert "driver_safety_profile" not in loaded


def test_a_stale_draft_loads_and_a_resave_writes_none_of_its_old_keys(tmp_path: Path) -> None:
    """A draft saved before ADR-0323 still carries the request artefact, its digests and a
    per-channel ``protection_status``. It loads, and one save from the loaded draft writes
    none of them, so a stale declaration fingerprint is cleared by a plain save."""
    path = tmp_path / "draft.json"
    topology, research, inputs = _researched_topology()
    draft = save_design_draft(
        topology, driver_research=research, manual_settings=_manual_settings(),
        operator_inputs=inputs, path=path,
    )
    stale = json.loads(path.read_text())
    stale["driver_research_request"] = {"targets": []}
    stale["driver_research"].update(request_fingerprint="old", result_fingerprint="old")
    for group in stale["topology"]["speaker_groups"]:
        for channel in group["channels"]:
            channel["protection_status"] = "absent"
    path.write_text(json.dumps(stale))

    loaded = load_design_draft(path, topology=topology)
    assert loaded["status"] == draft["status"]
    saved = save_design_draft(
        topology, driver_research=loaded["driver_research"],
        manual_settings=loaded["manual_settings"], operator_inputs=loaded["operator_inputs"], path=path,
    )

    written = json.loads(path.read_text())
    assert "driver_research_request" not in written
    assert not {"request_fingerprint", "result_fingerprint"} & written["driver_research"].keys()
    assert all("protection_status" not in channel
               for group in written["topology"]["speaker_groups"] for channel in group["channels"])
    assert saved["driver_research"] == draft["driver_research"]
    assert saved["manual_settings"] == draft["manual_settings"]


@pytest.mark.parametrize(("node", "update", "code"), [
    (lambda draft: draft["driver_research"]["drivers"][0], {"horn_coverage_deg": 1}, "unknown_driver_fields"),
    (lambda draft: draft["driver_research"]["drivers"][0], {"crossover_search_band_hz": 1}, "unknown_driver_fields"),
    (lambda draft: draft["driver_research"]["drivers"][0], {"target_fingerprint": 1}, "unknown_driver_fields"),
    (lambda draft: draft["driver_research"], {"artifact_schema_version": 1, "retired_key": 1},
     "research_version_unsupported"),
    # A driver's size is its own radiating_diameter_mm (ADR-0384, #2902).
    (lambda draft: draft["driver_research"]["drivers"][0]["cabinet"], {"radiator_diameter_mm": 132},
     "unknown_driver_fields"),
    (lambda draft: draft["manual_settings"]["drivers"][0]["cabinet"], {"radiator_diameter_mm": 132},
     "unknown_driver_fields"),
    # A level limit under another name would let a run play louder than the declared limit.
    (lambda draft: draft["driver_research"]["drivers"][0]["level_duration_limits"], {"max_peak_dbfs": -30},
     "unknown_driver_fields"),
    (lambda draft: draft["manual_settings"]["drivers"][0]["level_duration_limits"], {"max_peak_dbfs": -30},
     "unknown_driver_fields"),
], ids=["horn", "search-band", "fingerprint", "version", "research-cabinet", "manual-cabinet", "research-level", "manual-level"])
def test_a_stored_key_the_reader_does_not_know_refuses_on_load(tmp_path: Path, node, update, code) -> None:
    """Refused by its name, never dropped unseen."""
    path = tmp_path / "draft.json"
    topology, research, inputs = _researched_topology()
    save_design_draft(topology, driver_research=research, manual_settings=_manual_settings(),
                      operator_inputs=inputs, path=path)
    stored = json.loads(path.read_text())
    node(stored).update(update)
    path.write_text(json.dumps(stored))

    with pytest.raises(CodedFieldError) as caught:
        load_design_draft(path, topology=topology)
    assert caught.value.code == code


def test_manual_driver_fields_are_saved_as_numbers():
    saved = _saved_driver(nominal_impedance_ohm=8, radiating_diameter_mm=114, pad=L_PAD)
    assert (saved["nominal_impedance_ohm"], saved["radiating_diameter_mm"]) == (8, 114.0)
    assert saved["pad"] == L_PAD_SAVED
    assert "driver_class" not in saved
    for value in DRIVER_CLASSES:
        assert _saved_driver(driver_class=value)["driver_class"] == value


@pytest.mark.parametrize(("drivers", "error", "code"), [
    ([{"model": "A"}, {"model": "B"}], ActiveSpeakerDesignDraftError, "duplicate_target_id"),
    ([{"nominal_impedance_ohm": True}], ActiveSpeakerDesignDraftError, "field_not_numeric"),
    ([{"driver_class": "ceramic"}], ActiveSpeakerDesignDraftError, "unsupported_driver_class"),
    ([{"radiating_diameter_mm": 0}], ActiveSpeakerDesignDraftError, "field_not_positive"),
    # An L-pad needs the impedance it loads.
    ([{"pad": L_PAD}], DriverPadError, "field_required"),
], ids=["duplicate", "boolean", "driver-class", "diameter", "pad"])
def test_a_manual_driver_the_draft_cannot_use_is_refused(drivers, error, code) -> None:
    with pytest.raises(error) as caught:
        _manual(*(_driver(**fields) for fields in drivers))
    assert caught.value.code == code


@pytest.mark.parametrize("inputs", [
    {"target_models": {"missing:woofer": "A"}},
    {"target_models": {"mono:woofer": "A", " mono:woofer ": "B"}},
])
def test_operator_target_bindings_are_checked(inputs) -> None:
    with pytest.raises(ActiveSpeakerDesignDraftError):
        build_design_draft(_topology(), operator_inputs=inputs)


def _candidate(**overrides) -> dict:
    base = {
        "between_roles": ["woofer", "tweeter"],
        "frequency_hz": 2000,
    }
    base.update(overrides)
    return base


# A crossover the compiler cannot build is refused at the entry, where whoever
# named it can still see the field. The accepted set is the compiler's own.


@pytest.mark.parametrize("declared", [
    {"lower_polarity": "inverted", "upper_polarity": "non-inverted", "delay_ms": 0.35,
     "delay_target_role": "woofer"},
    # Zero is a declared delay; an undeclared field stays absent, and the
    # preview fills its own default.
    {"delay_ms": 0.0, "delay_target_role": "tweeter"},
    {},
    # Acceptance is wider than the offer: a hand-written spelling reads too.
    {"filter_type": "LR", "slope_db_per_octave": 24},
    *({"filter_type": filter_type, "slope_db_per_octave": slope}
      for filter_type in supported_declaration_filter_types()
      for slope in supported_declaration_slopes_db_per_octave()),
])
def test_normalise_candidate_keeps_what_is_declared_and_adds_nothing(declared):
    out = _normalise_candidate(_candidate(**declared))
    optional = {"lower_polarity", "upper_polarity", "delay_ms", "delay_target_role", "filter_type",
                "slope_db_per_octave"}
    assert {key: value for key, value in out.items() if key in optional} == declared


@pytest.mark.parametrize("overrides,code", [
    ({"filter_type": "Butterworth"}, "unsupported_filter_type"),
    # 18 dB/octave is an ordinary number and a third-order filter; no supported
    # Linkwitz-Riley order compiles to it.
    ({"slope_db_per_octave": 18}, "unsupported_slope"),
    ({"lower_polarity": "reversed"}, "unsupported_polarity"),
    ({"delay_ms": 25.0, "delay_target_role": "woofer"}, "delay_out_of_range"),
    ({"delay_ms": -1.0, "delay_target_role": "woofer"}, "delay_out_of_range"),
    ({"delay_ms": 0.2, "delay_target_role": "mid"}, "delay_target_role_invalid"),
    ({"delay_ms": 0.2}, "delay_target_role_required"),
])
def test_normalise_candidate_refuses_values_outside_the_vocabulary(overrides, code):
    with pytest.raises(ActiveSpeakerDesignDraftError) as caught:
        _normalise_candidate(_candidate(**overrides))
    assert caught.value.code == code


def test_declared_driver_spacing_m_fails_soft_on_absent_or_malformed():
    """Absent means UNDECLARED, never a manufactured physical default (#1864)."""
    for draft in (None, {}, {"manual_settings": None}, {"manual_settings": {}},
                  *({"manual_settings": {"driver_spacing_mm": bad}} for bad in ("far", True, float("nan"), 0, -10))):
        assert declared_driver_spacing_m(draft) is None


def test_declared_driver_spacing_mm_must_be_positive():
    cardioid = build_speaker_layout(_topology(), {"layout": "mono", "crossover": "active", "channels": 3, "cardioid": True})
    payload = build_design_draft(cardioid, manual_settings={"driver_spacing_mm": 150})
    assert declared_driver_spacing_m(payload) == pytest.approx(0.15)

    with pytest.raises(ActiveSpeakerDesignDraftError) as caught:
        build_design_draft(cardioid, manual_settings={"driver_spacing_mm": 0})
    assert caught.value.code == "field_not_positive"


@pytest.mark.parametrize("shape", ["document", "driver", "candidate"])
def test_pasted_research_refuses_unknown_fields(shape):
    research, _ = current_research(_topology(), _research())
    node = {
        "document": research, "driver": research["drivers"][0],
        "candidate": research["crossover_candidates"][0],
    }[shape]
    node["typo"] = True
    with pytest.raises(CodedFieldError) as caught:
        normalise_driver_research(research)
    assert caught.value.code == "unknown_driver_fields"


def test_extra_manual_keys_are_ignored(tmp_path):
    manual = {
        "typo": True,
        "drivers": [{"role": "woofer", "target_id": "mono:woofer", "model": "A", "typo": True,
                     "cabinet": {"enclosure_kind": "sealed"}}],
        "crossover_candidates": [{"between_roles": ["woofer", "tweeter"],
                                  "frequency_hz": 2500, "typo": True}],
    }
    saved = save_design_draft(_topology(), manual_settings=manual,
                              operator_inputs={"woofer": "A", "typo": True},
                              path=tmp_path / "draft.json")
    assert "driver_fields" not in saved
    assert saved["operator_inputs"] == {"woofer": "A"}
    assert saved["manual_settings"]["drivers"][0]["cabinet"] == {"enclosure_kind": "sealed"}
    assert "typo" not in saved["manual_settings"]
    assert "typo" not in saved["manual_settings"]["drivers"][0]
    assert "typo" not in saved["manual_settings"]["crossover_candidates"][0]


def test_a_saved_draft_builds_again_from_its_own_normalised_fields():
    """A session start rebuilds the saved draft, so the derived pad fields come
    back in as input (#1665)."""
    draft = _manual(_driver(model="A"), _driver("tweeter", nominal_impedance_ohm=8, pad=L_PAD))
    for _ in range(2):
        assert draft["manual_settings"]["drivers"][1]["pad"] == L_PAD_SAVED
        draft = build_design_draft(_topology(), **{key: draft[key] for key in (
            "driver_research", "manual_settings", "operator_inputs", "created_at")})


@pytest.mark.parametrize("tweeter, effective", [
    ({"sensitivity_db_2v83_1m": 108.0, "pad": {"kind": "direct_db", "attenuation_db": -14.4}}, 93.6),
    ({"sensitivity_db_2v83_1m": 108.0, "nominal_impedance_ohm": 8,
      "pad": L_PAD}, 93.6),
    ({}, None),
], ids=["direct_db", "l_pad", "undeclared"])
def test_each_computed_target_carries_its_declared_sensitivity_with_its_pad_folded_in(tweeter, effective):
    draft = build_design_draft(_topology(), manual_settings={"drivers": [
        {"role": "woofer", "target_id": "mono:woofer", "sensitivity_db_2v83_1m": 83.3},
        {"role": "tweeter", "target_id": "mono:tweeter", **tweeter},
    ], "crossover_candidates": []})
    targets = {target["role"]: target for target in design_draft_view(draft)["driver_safety_profile"]["targets"]}
    assert targets["woofer"]["effective_sensitivity_db_2v83_1m"] == 83.3
    assert targets["tweeter"].get("effective_sensitivity_db_2v83_1m") == (
        None if effective is None else pytest.approx(effective))


def test_a_draft_without_topology_drops_derived_fields():
    view = design_draft_view({"topology": None, "driver_safety_profile": {"obsolete": True},
                              "driver_protection_policy_view": {"obsolete": True}})
    assert {"driver_safety_profile", "driver_protection_policy_view"}.isdisjoint(view)
