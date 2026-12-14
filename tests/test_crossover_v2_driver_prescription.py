# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Driver prescription shape, physical headroom, and emitted cascade behavior."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from jasper.platform.driver_gain import DRIVER_TRIM_MIN_DB
from jasper.active_speaker import camilla_yaml
from jasper.active_speaker.camilla_yaml.filters import _validated_linearization
from jasper.active_speaker.camilla_yaml import LINEARIZATION_BIQUAD_TYPES
from jasper.active_speaker.design_draft import build_design_draft, design_draft_view
from tests.active_speaker_fixtures import _active_topology, mono_output_topology
from jasper.active_speaker.candidate_parts import program_charge_db
from jasper.active_speaker.baseline_profile import (
    BASELINE_PROFILE_KIND,
    SCHEMA_VERSION as BASELINE_SCHEMA_VERSION,
)
from jasper.active_speaker.branch_chain import (
    CHAIN_GRID_HZ,
    chain_response,
    crossover_response_db,
    _evaluation_grid,
    radiating_band_hz,
)
from jasper.active_speaker.crossover_v2 import driver_prescription as dp
from jasper.active_speaker.crossover_v2.driver_fit import door_judge
from jasper.active_speaker.crossover_v2._prescription_common import SECTION_PRESCRIPTION_MAX_BYTES
from jasper.active_speaker.branch_target import SIGNIFICANT_GAIN_DB, STOPBAND_GAIN_MARGIN_OCTAVES, branch_target
from jasper.active_speaker.linearization_envelope import compose_envelope
from jasper.active_speaker.linearization_fit import FitVocabulary, fit_driver_linearization
from jasper.audio_measurement.program_analysis import DriverResponse
from jasper.platform.biquad import EVALUABLE_HZ_MIN
from jasper.active_speaker.crossover_v2.blend_prescription import (
    PRESCRIPTION_KIND,
    PRESCRIPTION_SCHEMA_VERSION,
    BlendPrescriptionRefused,
)
from jasper.active_speaker.crossover_v2.driver_prescription import (
    DRIVER_MAX_BOOST_Q,
    DRIVER_MAX_FILTERS_PER_ROLE,
    DRIVER_PRESCRIPTION_KIND,
    DRIVER_PRESCRIPTION_REFUSAL_REASONS,
    DRIVER_PRESCRIPTION_SCHEMA_VERSION,
    LINEARIZATION_CANDIDATE_FIELD,
    DriverPrescription,
    driver_prescription_response_format,
    driver_prescription_to_candidate_fields,
    read_driver_prescription,
)
from jasper.active_speaker.crossover_v2.evidence_packet import (
    DERIVED_VIEWS,
    build_crossover_evidence_packet,
    packet_driver_passbands_hz,
    packet_feature_classifications,
)
from jasper.active_speaker.crossover_v2.feature_classification import (
    DEFECT_BOOSTABLE,
    DEFECT_CUTTABLE,
    LAB_ROW_FIELDS,
    LAB_ROW_NOT_AN_UNCERTAINTY,
    LAB_ROW_UNCERTAINTY,
    UNCERTAINTY_KINDS,
    read_feature_verdicts,
)
from jasper.active_speaker.driver_safety import driver_passbands_from_safety_profile
from jasper.active_speaker.measured_crossover_candidate import linearization_filters_by_role
from jasper.active_speaker.linearization_fit import (
    MAX_FILTERS_PER_DRIVER, LinearizationFilter,
)
from jasper.platform.biquad import RESPONSE_SAMPLE_RATE_HZ, SHELF_Q
from jasper.platform.json_fields import as_mapping

from tests.test_crossover_v2_blend_prescription import _bundle
from tests.test_active_speaker_measured_crossover_candidate import _candidate
from jasper.active_speaker.crossover_section import CrossoverSection
from jasper.active_speaker.crossover_v2.round_inputs import round_inputs, view_path

#: The CLI tests here build a packet from a live session bundle with no
#: --drivers/--applied-profile, so none may read this machine's own.
pytestmark = pytest.mark.usefixtures("no_real_pi_paths")

#: The synthetic speaker: a woofer declared 40 Hz-4 kHz with a protective
#: low-pass at 3 kHz, and a tweeter declared 1 kHz-20 kHz with a protective
#: high-pass at 1.6 kHz — the B&C DE250 figure the shipped JTS3 preset carries.
WOOFER_BAND = (40.0, 3000.0)
TWEETER_BAND = (1600.0, 20000.0)

WOOFER_FEATURE_HZ = 900.0
TWEETER_FEATURE_HZ = 5000.0


def _draft() -> dict[str, Any]:
    return design_draft_view(build_design_draft(mono_output_topology(), manual_settings={"drivers": [
        {"role": "woofer", "target_id": "mono:woofer", "measurement_band_hz": [40, 4000],
         "hard_excitation_band_hz": [30, 5000],
         "required_protection_filters": [{"kind": "lowpass", "cutoff_hz": 3000,
                                          "minimum_slope_db_per_octave": 24}]},
        {"role": "tweeter", "target_id": "mono:tweeter", "measurement_band_hz": [1000, 20000],
         "hard_excitation_band_hz": [900, 22000],
         "recommended_highpass_hz": 1600, "recommended_highpass_slope_db_per_octave": 24},
    ]}))


def _verdict(
    hz: float,
    classification: str = DEFECT_CUTTABLE,
    **over: Any,
) -> dict[str, Any]:
    row = {
        "hz": hz,
        "classification": classification,
        "egd_verdict": "MIN-PHASE",
        "gate_verdict": "STABLE",
        "confidence": "high",
        "measured_q": 5.1,
        # A lab row carries every column in ``LAB_ROW_FIELDS``; the typed reader
        # takes the seven it needs and the rest ride along, which is what this
        # pair proves.
        "z_local": 4.2,
        "frac_of_nmp": 0.11,
    }
    row.update(over)
    return row


def _classification(rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if rows is None:
        rows = [_verdict(WOOFER_FEATURE_HZ), _verdict(TWEETER_FEATURE_HZ)]
    return {"schema": 1, "thresholds": {"frac_of_nmp": 0.35}, "rows": rows}


def applied_profile(
    linearization: dict[str, Any] | None = None,
    *,
    blend: list[dict[str, Any]] | None = None,
    baseline_id: str = "baseline-live",
    corrections: dict[str, Any] | None = None,
    preset: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One applied-profile SSOT file, in the shape its own loader accepts."""
    return {
        "artifact_schema_version": BASELINE_SCHEMA_VERSION,
        "kind": BASELINE_PROFILE_KIND,
        "status": "applied",
        "baseline_id": baseline_id,
        "applied_at": "2026-08-29T09:41:15Z",
        "source": {"fingerprint": f"source-{baseline_id}"},
        "config": {"path": "/var/lib/jasper/x.yml", "sha256": "0" * 64},
        "recomposition_snapshot": {
            "linearization": dict(linearization or {}),
            "blend_correction": list(blend or []),
            "corrections": dict(corrections or {}),
            **({"preset": preset} if preset else {}),
        },
    }


#: The tweeter linearization the 2026-08-22 round was already playing, banked
#: verbatim from ``captures/tuning-hw-validation-2026-08/e-boost-measure/
#: state.json``'s legacy pre-apply stash (#2863). The Lowshelf is the filter
#: that document deleted without saying so.
INCUMBENT_TWEETER = [
    {"biquad_type": "Lowshelf", "freq": 5844.665822142265,
     "gain": -6.074416704015194, "q": 0.7071067811865475},
    {"biquad_type": "Peaking", "freq": 3249.129612679807,
     "gain": -2.058708122071308, "q": 2.0},
    {"biquad_type": "Peaking", "freq": 7309.703164045622,
     "gain": -2.8630187931748154, "q": 2.0},
    {"biquad_type": "Peaking", "freq": 5683.517187477042,
     "gain": -1.4499782258759095, "q": 2.0},
]


def _speaker(
    tmp_path: Path,
    *,
    draft: dict[str, Any] | None = _draft(),
    classification: dict[str, Any] | None = None,
    incumbent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A bundle plus the two per-driver evidence sources, as a packet."""
    # Nested under bank/bundle/ (like a real bank) so a classification write
    # resolves beside the round instead of falling back to the cwd.
    session = _bundle(tmp_path / "bank" / "bundle")
    if classification is None:
        classification = _classification()
    if classification is not False:
        view_path(round_inputs(session), "feature_classification.json").write_text(
            json.dumps(classification)
        )
    draft_path = None
    if draft is not None:
        draft_path = tmp_path / "draft.json"
        draft_path.write_text(json.dumps(draft))
    applied_path = None
    if incumbent is not None:
        applied_path = tmp_path / "applied-profile.json"
        applied_path.write_text(json.dumps(applied_profile(incumbent)))
    return build_crossover_evidence_packet(
        session,
        driver_draft_path=draft_path,
        applied_profile_path=applied_path,
    )


@pytest.fixture
def packet(tmp_path: Path) -> dict[str, Any]:
    return _speaker(tmp_path)


def packet_incumbent_linearization(
    packet: Any,
) -> dict[str, tuple[dict[str, Any], ...]] | None:
    """The per-driver correction the graph is already carrying, or ``None``."""

    if not isinstance(packet, dict):
        return None
    block = as_mapping(packet.get("incumbent")).get("linearization")
    if not isinstance(block, dict):
        return None
    roles = block.get("from_applied_profile")
    if not isinstance(roles, dict):
        return None
    # The builder writes an ``absence`` here when no profile reached it, and
    # that shape is checked by name rather than inferred from its contents —
    # ``_incumbent_record``'s rule, for the same reason: an absence and a role
    # map are both dicts, and telling them apart by duck-typing would make a
    # banked role called ``status`` change the answer.
    if roles.get("status") == "unavailable":
        return None
    out: dict[str, tuple[dict[str, Any], ...]] = {}
    for role, filters in roles.items():
        if not isinstance(role, str) or not role.strip():
            return None
        if isinstance(filters, (str, bytes)) or not isinstance(filters, list):
            return None
        entries: list[dict[str, Any]] = []
        for entry in filters:
            if not isinstance(entry, dict):
                return None
            if entry.get("biquad_type") not in LINEARIZATION_BIQUAD_TYPES:
                return None
            # Real numbers, NOT anything ``float()`` will coerce, and ``bool``
            # excluded because it is an ``int`` subclass: this system writes
            # floats, so a string here is by definition a record
            # something else wrote.
            numbers: list[float] = []
            for value in (entry.get("freq"), entry.get("q"), entry.get("gain")):
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    return None
                numbers.append(float(value))
            freq, q, gain = numbers
            if not all(map(math.isfinite, numbers)):
                return None
            if freq <= 0.0 or q <= 0.0:
                return None
            entries.append({
                "biquad_type": str(entry["biquad_type"]),
                "freq": freq,
                "q": q,
                "gain": gain,
            })
        out[role.strip()] = tuple(entries)
    return out


SPEAKER_ROLES = ("woofer", "tweeter")
#: The fixture's declared floors, read the way production reads them (ADR-0462).
_FIXTURE_FLOORS = dp.driver_protection_floors_from_safety_profile(_draft()["driver_safety_profile"])


def _gate(packet: dict[str, Any], document: Any, *, roles=SPEAKER_ROLES) -> Any:
    return read_driver_prescription(
        document,
        packet_fingerprint=packet.get("packet_fingerprint"),
        passbands_hz=packet_driver_passbands_hz(packet),
        incumbent_filters=packet_incumbent_linearization(packet),
        speaker_roles=roles,
        protection_floors_hz=_FIXTURE_FLOORS,
    )


def _cut(
    role: str = "tweeter",
    gain: float = -3.0,
    freq: float = TWEETER_FEATURE_HZ,
    q: float = 5.0,
) -> dict[str, Any]:
    return {
        "role": role, "biquad_type": "Peaking", "freq": freq, "q": q, "gain": gain,
    }


#: The boost fixture's own feature: a tweeter dip, banked with a depth the
#: default boost (+3.0 dB) exactly fits. Distinct from ``TWEETER_FEATURE_HZ``
#: so a document can carry a cut and a boost at once without either borrowing
#: the other's verdict.
TWEETER_DIP_HZ = 6245.0
TWEETER_DIP_DEPTH_DB = 3.0


def _boost(
    role: str = "tweeter",
    gain: float = 3.0,
    freq: float = TWEETER_DIP_HZ,
    q: float = 8.0,
) -> dict[str, Any]:
    return {
        "role": role, "biquad_type": "Peaking", "freq": freq, "q": q, "gain": gain,
    }


def _dip(
    hz: float = TWEETER_DIP_HZ,
    depth_db: float | None = TWEETER_DIP_DEPTH_DB,
    **over: Any,
) -> dict[str, Any]:
    """One banked ``defect-boostable`` row that clears every boost bar."""
    return _verdict(hz, DEFECT_BOOSTABLE, depth_db=depth_db, **over)


def _boostable(rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The default classification plus a boostable, depth-carrying dip."""
    return _classification(
        [_verdict(WOOFER_FEATURE_HZ), _verdict(TWEETER_FEATURE_HZ), *(rows or [_dip()])]
    )


def _document(filters: Any, packet: dict[str, Any], **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "artifact_schema_version": DRIVER_PRESCRIPTION_SCHEMA_VERSION,
        "kind": DRIVER_PRESCRIPTION_KIND,
        "packet_fingerprint": packet["packet_fingerprint"],
        "prescriber": {"model": "claude-opus-5", "operator": "jasper"},
        "filters": filters,
        "rationale": "the tweeter's 5 kHz breakup mode is classified cuttable",
    }
    base.update(over)
    return base


# --------------------------------------------------------------------------- #
# the band — the driver's OWN declaration, not the crossover's
# --------------------------------------------------------------------------- #


def test_the_band_is_the_published_range_narrowed_by_declared_protection():
    """Published range in, protective corners applied, one band per role."""
    bands = driver_passbands_from_safety_profile(
        _draft()["driver_safety_profile"]
    )

    assert bands == {"woofer": WOOFER_BAND, "tweeter": TWEETER_BAND}


def test_an_undeclared_protection_corner_leaves_the_published_edge_standing():
    """Never-nanny: no declaration means no substituted class default."""
    from jasper.active_speaker.design_draft import design_draft_view

    draft = _draft()
    for driver in draft["manual_settings"]["drivers"]:
        for key in ("required_protection_filters", "recommended_highpass_hz", "recommended_highpass_slope_db_per_octave"):
            driver.pop(key, None)
    profile = design_draft_view(draft)["driver_safety_profile"]
    assert driver_passbands_from_safety_profile(profile) == {
        "woofer": (40.0, 4000.0), "tweeter": (1000.0, 20000.0),
    }


@pytest.mark.parametrize("broken", [
    {"measurement_band_hz": None},
    {"measurement_band_hz": [100.0]},
    {"measurement_band_hz": ["a", "b"]},
    {"measurement_band_hz": [4000.0, 40.0]},
    {"measurement_band_hz": [0.0, 4000.0]},
    {"role": ""},
    # A declared protection pair narrower than the published range admits.
    {"required_protection_filters": [
        {"kind": "highpass", "cutoff_hz": 9000.0},
        {"kind": "lowpass", "cutoff_hz": 500.0},
    ]},
])
def test_an_unreadable_declaration_omits_the_role_rather_than_guessing(broken):
    """A role with no honest band is left out, and the gate refuses it by name."""
    profile = _draft()["driver_safety_profile"]
    profile["targets"][0].update(broken)

    assert "woofer" not in driver_passbands_from_safety_profile(profile)


def test_a_declared_band_past_nyquist_is_clamped_not_dropped():
    """The one edge that is not a declaration."""
    profile = _draft()["driver_safety_profile"]
    profile["targets"][1]["measurement_band_hz"] = [1000.0, 40000.0]
    profile["targets"][1]["required_protection_filters"] = []

    bands = driver_passbands_from_safety_profile(profile)

    assert bands["tweeter"] == (1000.0, RESPONSE_SAMPLE_RATE_HZ / 2.0)


# --------------------------------------------------------------------------- #
# the packet
# --------------------------------------------------------------------------- #


def test_the_packet_carries_the_bands_and_the_verdicts(packet):
    assert packet["drivers"]["status"] == "available"
    assert packet["drivers"]["passbands_hz"] == {
        "tweeter": [TWEETER_BAND[0], TWEETER_BAND[1]],
        "woofer": [WOOFER_BAND[0], WOOFER_BAND[1]],
    }
    assert packet[DERIVED_VIEWS]["feature_classification"]["status"] == "available"
    assert packet[DERIVED_VIEWS]["feature_classification"]["n_rows_readable"] == 2


def test_a_missing_draft_is_reported_not_papered_over(tmp_path):
    packet = _speaker(tmp_path, draft=None)

    assert (packet["drivers"]["status"], packet["drivers"]["reason"]) == ("unavailable", "source_absent")


def test_a_missing_classification_is_reported_not_papered_over(tmp_path):
    packet = _speaker(tmp_path, classification=False)

    block = packet[DERIVED_VIEWS]["feature_classification"]
    assert (block["status"], block["reason"]) == ("unavailable", "source_absent")


def test_an_unreadable_verdict_row_is_dropped_not_admitted_as_ambiguous(tmp_path):
    """Fail-closed: a row that cannot be typed is dropped, never read as a verdict."""
    packet = _speaker(tmp_path, classification=_classification([
        _verdict(TWEETER_FEATURE_HZ),
        {"hz": None, "classification": DEFECT_CUTTABLE},
        {"hz": 4000.0},
        "not even a row",
    ]))

    block = packet[DERIVED_VIEWS]["feature_classification"]
    assert block["n_rows_banked"] == 4
    assert block["n_rows_readable"] == 1


def _lab_row(hz: float, **over: Any) -> dict[str, Any]:
    """A banked row carrying EVERY column the register enumerates."""
    row: dict[str, Any] = dict.fromkeys(LAB_ROW_FIELDS, "<placeholder>")
    row["hz"] = hz
    row["classification"] = DEFECT_CUTTABLE
    row.update(over)
    return row


def test_the_packet_carries_the_whole_lab_row_beside_the_gate_view(tmp_path):
    """Both views, neither one standing in for the other."""
    row = _lab_row(WOOFER_FEATURE_HZ)
    packet = _speaker(tmp_path, classification=_classification([row]))
    block = packet[DERIVED_VIEWS]["feature_classification"]

    # Imported, not restated: the gate view is whatever the register types.
    assert block["verdicts"] == [read_feature_verdicts([row])[0].to_dict()]
    assert len(block["verdicts"][0]) == 7
    # …and every column of the artifact's own row, unchanged.
    assert block["lab_rows"] == [row]
    assert block["redacted_fields"] == []


def test_a_lab_column_outside_the_allowlist_is_withheld_and_named(tmp_path):
    """The packet's allowlist rule reaches the lab rows too."""
    row = _lab_row(WOOFER_FEATURE_HZ)
    path = "/var/lib/jasper/captures/verify-0001.wav"
    packet = _speaker(tmp_path, classification=_classification([
        {**row, "wav_path": path},
    ]))
    block = packet[DERIVED_VIEWS]["feature_classification"]

    assert block["lab_rows"] == [row]
    # The NAME is published — that is the point of an allowlist that reports
    # what it dropped — and the VALUE reaches nowhere in the document.
    assert block["redacted_fields"] == ["wav_path"]
    assert path not in json.dumps(packet)


def test_a_row_the_typed_reader_dropped_keeps_its_working_and_reaches_no_gate(
    tmp_path,
):
    """Why a row was dropped is readable; the dropped row never becomes a verdict."""
    packet = _speaker(tmp_path, classification=_classification([
        _lab_row(TWEETER_FEATURE_HZ),
        _lab_row(WOOFER_FEATURE_HZ, classification="   "),
        "not even a row",
    ]))
    block = packet[DERIVED_VIEWS]["feature_classification"]

    assert block["n_rows_banked"] == 3
    assert block["n_rows_readable"] == 1
    assert len(block["verdicts"]) == 1
    # Two row OBJECTS were banked; the string is not a row and carries none.
    assert [row["hz"] for row in block["lab_rows"]] == [
        TWEETER_FEATURE_HZ, WOOFER_FEATURE_HZ,
    ]
    assert block["lab_rows"][1]["classification"] == "   "

    classifications = packet_feature_classifications(packet)
    assert classifications is not None
    assert [verdict.freq_hz for verdict in classifications] == [TWEETER_FEATURE_HZ]


def test_every_published_uncertainty_labels_itself_random_or_systematic(packet):
    """The Wave-1 rule, on the block that publishes the numbers it governs."""
    uncertainty = packet[DERIVED_VIEWS]["feature_classification"]["uncertainty"]
    fields = uncertainty["fields"]
    not_uncertainties = uncertainty["not_uncertainties"]

    assert fields and not_uncertainties
    for name, entry in fields.items():
        assert name in LAB_ROW_FIELDS, name
        assert entry["kind"] in UNCERTAINTY_KINDS, name
        assert entry["of"].strip(), name
    # Both kinds are live. A vocabulary with one unused half is a vocabulary
    # whose distinction nothing has had to make yet.
    assert {entry["kind"] for entry in fields.values()} == set(UNCERTAINTY_KINDS)

    for name, why in not_uncertainties.items():
        assert name in LAB_ROW_FIELDS, name
        assert why.strip(), name
    assert not set(fields) & set(not_uncertainties)
    assert "gate_slack" in not_uncertainties

    # The packet publishes the register's answer, and cannot be a route to
    # editing it: a caller holding the packet holds a copy.
    fields["excursion_sd_us"]["kind"] = "mutated"
    not_uncertainties["gate_slack"] = "mutated"
    assert LAB_ROW_UNCERTAINTY["excursion_sd_us"]["kind"] != "mutated"
    assert LAB_ROW_NOT_AN_UNCERTAINTY["gate_slack"] != "mutated"


def test_a_non_finite_lab_column_becomes_null_and_is_named(tmp_path):
    """A NaN the instrument really writes must not cost the round its packet."""
    packet = _speaker(tmp_path, classification=_classification([
        _lab_row(
            WOOFER_FEATURE_HZ,
            z_local=float("nan"),
            frac_of_nmp=float("inf"),
            excess_loss_vs_null={"3": float("nan"), "7": 0.0},
            clean=True,
            is_dip=False,
        ),
    ]))
    block = packet[DERIVED_VIEWS]["feature_classification"]

    assert block["lab_rows"][0]["z_local"] is None
    assert block["lab_rows"][0]["frac_of_nmp"] is None
    assert block["lab_rows"][0]["excess_loss_vs_null"] == {"3": None, "7": 0.0}
    assert block["lab_rows"][0]["clean"] is True
    assert block["lab_rows"][0]["is_dip"] is False
    assert block["non_finite_fields"] == [
        "excess_loss_vs_null", "frac_of_nmp", "z_local",
    ]
    # …and the document is still exact JSON, which is the whole point.
    assert packet["packet_fingerprint"]


def test_the_response_format_states_every_bound_the_gate_applies():
    """A contract that omitted a bound would send a prescriber into a refusal."""
    fmt = driver_prescription_response_format()
    bounds = fmt["bounds"]

    assert fmt["advisory_thresholds"]["q_max_boost"] == DRIVER_MAX_BOOST_Q
    assert fmt["advisory_thresholds"]["max_filters_per_role"] == DRIVER_MAX_FILTERS_PER_ROLE
    assert set(fmt["advisory_codes"]) == dp.DRIVER_ADVISORY_CODES
    assert dp.DRIVER_ADVISORY_CODES.isdisjoint(DRIVER_PRESCRIPTION_REFUSAL_REASONS)
    # The retired cut bounds are gone from the contract entirely, and the
    # freedom is stated in their place (ADR-0207).
    for retired_key in ("max_filter_cut_db", "max_composed_cut_db", "q_min",
                        "q_max_cut"):
        assert retired_key not in bounds
    assert "ADR-0207" in bounds["cuts_are_free"]
    assert "boost_headroom" in bounds
    # The EMITTER's set, not a second literal: the contract a prescriber reads
    # and the graph its filters will be built into name the same filters.
    assert set(bounds["biquad_types"]) == set(
        camilla_yaml.LINEARIZATION_BIQUAD_TYPES
    )
    assert "leading" in bounds["where_a_shelf_may_sit"]
    assert set(fmt["refusal_reasons"]) == DRIVER_PRESCRIPTION_REFUSAL_REASONS
    # Every boost refusal the gate can raise is named in the block a prescriber
    # reads, so a bar it can walk into is a bar it was told about.
    assert set(fmt["boosts"]["refusals"]) <= DRIVER_PRESCRIPTION_REFUSAL_REASONS
    # The declared band is a boost-only bar (ADR-0367), so the block a boost's
    # author reads is where it has to be named.
    assert set(fmt["boosts"]["refusals"]) == {
        dp.FILTER_OUTSIDE_PASSBAND, dp.PASSBAND_UNAVAILABLE, dp.GAIN_BELOW_PROTECTION_FLOOR}
    # …and all ELEVEN retired slugs are gone from the module entirely, not
    # merely from this block: a prescriber that could still read
    # `driver_feature_not_boostable` in `refusal_reasons` would satisfy a bar
    # nothing applies. Six went on 2026-08-23; the knee bar went with the nanny
    # burn-down; the two audibility-floor slugs went on 2026-08-29; the two
    # cut-depth ceilings went with ADR-0207.
    for retired in (
        "driver_feature_not_classified", "driver_feature_not_cuttable",
        "driver_feature_not_boostable", "driver_feature_depth_unavailable",
        "driver_boost_exceeds_feature_depth", "driver_boost_unvouched",
        "driver_boost_in_crossover_overlap",
        "driver_filter_cut_too_shallow", "driver_filter_boost_too_shallow",
        "driver_filter_cut_too_deep", "driver_composed_cut_exceeded",
        "driver_composed_boost_exceeded",
    ):
        assert retired not in DRIVER_PRESCRIPTION_REFUSAL_REASONS
        assert not hasattr(dp, retired.upper().removeprefix("DRIVER_"))


def test_a_cut_only_document_names_no_role_as_having_spent(tmp_path):
    """`composed_boost_role` is None when nothing rose above unity."""
    packet = _speaker(tmp_path, classification=_boostable())
    prescription = _gate(packet, _document([_cut()], packet))

    assert prescription.composed_boost_db == 0.0
    assert prescription.composed_boost_role is None
    assert prescription.to_dict()["composed_boost_role"] is None


# --------------------------------------------------------------------------- #
# the gate — acceptance, then every bound, by name, both sides
# --------------------------------------------------------------------------- #


def test_a_well_formed_per_driver_cut_is_accepted(packet):
    prescription = _gate(packet, _document([_cut()], packet))

    assert prescription.prescription_class == "cut"
    assert prescription.roles == ("tweeter",)
    assert prescription.prescriber_model == "claude-opus-5"


def test_no_prescription_is_the_deterministic_path_untouched(packet):
    assert _gate(packet, None) is None
    assert driver_prescription_to_candidate_fields(None, fitted=None) == {}


@pytest.mark.parametrize(("freq", "ok"), [
    (TWEETER_BAND[0], True),
    (TWEETER_BAND[1], True),
    (TWEETER_BAND[0] - 0.1, False),
    (TWEETER_BAND[1] + 0.1, True),
])
def test_the_passband_edges_are_inclusive_and_refuse_by_name(packet, freq, ok):
    """A boost's band is inclusive; one step below the lower edge is `driver_filter_outside_passband`."""
    document = _document([_boost(freq=freq)], packet)
    if ok:
        assert _gate(packet, document).filters[0]["freq"] == freq
        return
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, document)
    assert excinfo.value.reason == dp.FILTER_OUTSIDE_PASSBAND


@pytest.mark.parametrize(("q", "ok", "reason"), [
    (0.5, True, None),
    # The retired floor's neighbourhood, admitted now (ADR-0207): a broad cut
    # is a legitimate reversible experiment, and broadband bookkeeping is not
    # a hazard.
    (0.49, True, None),
    (0.1, True, None),
    (1e-4, True, None),
    (14.0, True, None),
    (100.0, True, None),
    (1e6, True, None),
    # Below the evaluator's floor: silently clamped by biquad_coeffs and
    # spelled "q: 0.0000" by the emitter, whatever the gain's sign.
    (5e-5, False, "driver_filter_malformed"),
    (0.0, False, "driver_filter_malformed"),
    (-2.0, False, "driver_filter_malformed"),
    # Past the instrument-fidelity ceiling: the f64 cascade stops evaluating
    # the filter that was actually asked for.
    (2e6, False, "driver_filter_malformed"),
])
def test_a_cut_q_is_bounded_by_the_evaluable_range(packet, q, ok, reason):
    """A cut's Q is free within [1e-4, 1e6] (ADR-0207) — the range this
    system's evaluator and emitter realize faithfully, not a policy choice —
    and refused as malformed outside it: not a shape this system can realize
    or the f64 arithmetic can still evaluate.
    """
    document = _document([_cut(q=q)], packet)
    if ok:
        assert _gate(packet, document).filters[0]["q"] == q
        return
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, document)
    assert excinfo.value.reason == reason


_AT_DIP = {"role": "tweeter", "filter": 0, "freq_hz": TWEETER_DIP_HZ}
_ABOVE_BAND = TWEETER_BAND[1] + 0.1


@pytest.mark.parametrize(("filters", "advisory"), [
    pytest.param([_boost(q=DRIVER_MAX_BOOST_Q)], None, id="boost at the Q threshold"),
    pytest.param([_cut(q=14.0)], None, id="narrow cut"),
    pytest.param([_boost(q=14.0)], (dp.FILTER_Q_OUT_OF_RANGE, _AT_DIP, 14.0, DRIVER_MAX_BOOST_Q, "Q"),
                 id="narrow boost"),
    pytest.param([_boost(freq=_ABOVE_BAND)],
                 (dp.BOOST_ABOVE_PASSBAND, {**_AT_DIP, "freq_hz": _ABOVE_BAND}, _ABOVE_BAND, TWEETER_BAND[1], "Hz"),
                 id="boost above the band"),
    pytest.param([_cut(freq=2000.0 + 400.0 * i) for i in range(9)],
                 (dp.FILTER_COUNT_EXCEEDED, {"role": "tweeter"}, 9, DRIVER_MAX_FILTERS_PER_ROLE, "filters"),
                 id="nine filters on one role"),
])
def test_a_driver_taste_threshold_is_an_advisory_not_a_refusal(packet, filters, advisory):
    """ADR-0461: the choice is accepted, and the receipt carries the number."""
    receipt = _gate(packet, _document(filters, packet)).to_dict()

    assert receipt["advisories"] == ([] if advisory is None else [
        dict(zip(("code", "at", "value", "limit", "unit"), advisory), section="driver")])


@pytest.mark.parametrize("gain", [
    -0.2,
    0.0,
    # Depths past the retired 12 dB per-filter ceiling (ADR-0207): a cut
    # spends no headroom at any depth, and the measured verify is the net.
    -12.0,
    -12.01,
    -30.0,
])
def test_a_cut_is_admitted_at_any_depth(packet, gain):
    assert _gate(
        packet, _document([_cut(gain=gain)], packet)
    ).filters[0]["gain"] == gain


def test_a_gain_that_underflows_f64_is_refused_as_malformed(packet):
    """The evaluability floor, not a depth policy: 10**(-13000/40) is exactly
    0.0, and biquad_coeffs divides by it — an uncaught ZeroDivisionError the
    gate must fail closed on rather than let an unevaluable filter through to
    ``_check_composed``."""
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, _document([_cut(gain=-13000.0)], packet))
    assert excinfo.value.reason == "driver_filter_malformed"


def test_a_role_the_speaker_declares_no_band_for_is_refused_by_name(packet):
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, _document([_cut(role="midrange")], packet))

    assert excinfo.value.reason == dp.ROLE_UNKNOWN
    assert excinfo.value.evidence["declared_roles"] == ["tweeter", "woofer"]


_BANDS = {"woofer": WOOFER_BAND, "tweeter": TWEETER_BAND}
# A tweeter band reaching both extremes the emitter spells, so the rows that use
# it are IN-band filters.
_EDGE_BANDS = {**_BANDS, "tweeter": (1e-4, 24000.0)}


@pytest.mark.parametrize(("filters", "passbands", "pins", "reason", "outside"), [
    pytest.param([_cut()], _BANDS, {}, None, 0, id="cut in band"),
    pytest.param([_cut(freq=1200.0)], _BANDS, {}, None, 1, id="cut out of band"),
    pytest.param([_cut()], {}, {}, None, 1, id="cut with no declared band"),
    pytest.param([_cut()], {}, {"tweeter": -3.0}, None, 1, id="pinned cut with no declared band"),
    pytest.param([_boost()], _BANDS, {}, None, 0, id="boost in band"),
    pytest.param([_boost(freq=1200.0)], _BANDS, {}, dp.FILTER_OUTSIDE_PASSBAND, None,
                 id="boost out of band"),
    pytest.param([_boost()], {}, {}, dp.PASSBAND_UNAVAILABLE, None, id="boost with no declared band"),
    pytest.param([_cut(), _boost()], {}, {}, dp.PASSBAND_UNAVAILABLE, None,
                 id="mixed with no declared band"),
    pytest.param([_cut(role="midrange")], {}, {}, dp.ROLE_UNKNOWN, None, id="role the speaker lacks"),
    pytest.param([_cut(freq=0.5)], _BANDS, {}, dp.FILTER_MALFORMED, None, id="cut below the evaluable range"),
    pytest.param([_cut(freq=23999.0)], _BANDS, {}, dp.FILTER_MALFORMED, None,
                 id="cut past the evaluable range"),
    pytest.param([_cut(freq=1e-4, q=1e6)], _EDGE_BANDS, {}, dp.FILTER_MALFORMED, None,
                 id="cut in band below the evaluable range"),
    pytest.param([_cut(freq=23999.9999, q=1e6)], _EDGE_BANDS, {}, dp.FILTER_MALFORMED, None,
                 id="cut in band past the evaluable range"),
    pytest.param([_boost(freq=23999.9999)], _EDGE_BANDS, {}, dp.FILTER_MALFORMED, None,
                 id="boost in band past the evaluable range"),
    pytest.param([_cut(q=5e-5)], _EDGE_BANDS, {}, dp.FILTER_MALFORMED, None,
                 id="cut in band below the evaluable Q"),
    pytest.param([_cut(q=2e6)], _EDGE_BANDS, {}, dp.FILTER_MALFORMED, None,
                 id="cut in band past the evaluable Q"),
])
def test_the_declared_band_bounds_a_boost_and_discloses_a_cut(filters, passbands, pins, reason, outside):
    """ADR-0367: every boost refusal stands; a cut outside the band is admitted and counted.

    Every filter, in band or not, stays inside the evaluator's domain and Q range (ADR-0374).
    """
    document = _document(filters, {"packet_fingerprint": "fp"}, pinned_trim_db=pins)
    args = dict(packet_fingerprint="fp", passbands_hz=passbands,
                incumbent_filters={"tweeter": INCUMBENT_TWEETER}, speaker_roles=SPEAKER_ROLES,
                protection_floors_hz=_FIXTURE_FLOORS)
    if reason is not None:
        with pytest.raises(BlendPrescriptionRefused) as excinfo:
            read_driver_prescription(document, **args)
        assert excinfo.value.reason == reason
        return
    receipt = read_driver_prescription(document, **args).to_dict()
    assert receipt["cuts_outside_passband"] == outside
    assert receipt["pinned_trim_db"] == pins


_FLOOR_HZ = TWEETER_BAND[0]
_LIMIT_HZ = _FLOOR_HZ * 2.0 ** -STOPBAND_GAIN_MARGIN_OCTAVES


def _shelf(kind: str, freq: float, gain: float, role: str = "tweeter") -> dict[str, Any]:
    return {"role": role, "biquad_type": kind, "freq": freq, "gain": gain}


def _judge_floor(filters: list[dict[str, Any]]) -> Any:
    return read_driver_prescription(
        _document(filters, {"packet_fingerprint": "fp"}), packet_fingerprint="fp", passbands_hz=_BANDS,
        incumbent_filters=None, speaker_roles=SPEAKER_ROLES, protection_floors_hz=_FIXTURE_FLOORS)


def _gain_at_limit_db(filters: list[dict[str, Any]]) -> float:
    plain = [{k: v for k, v in f.items() if k != "role"} for f in filters]
    return 20.0 * math.log10(abs(complex(chain_response(plain, np.array([_LIMIT_HZ]))[0])))


#: The strict check's chain: a Q-1e6 cut on the limit frequency hid +1.15 dB from a sampling grid.
_GRID_HIDER = [
    _shelf("Lowshelf", 1775.9, -27.3), _boost(freq=2186.8, q=0.167, gain=32.3),
    _boost(freq=2747.5, q=14.9, gain=35.4), _cut(freq=1057.1, q=20.6, gain=-32.1),
    _cut(freq=990.1, q=213.6, gain=-27.8), _cut(freq=1131.37, q=1e6, gain=-35.0),
    _cut(freq=1126.5, q=319.0, gain=-1.63), _shelf("Highshelf", 2147.6, 19.9),
]


@pytest.mark.parametrize(("filters", "reason", "bound_db"), [
    pytest.param([_shelf("Lowshelf", _FLOOR_HZ, 30.0)], dp.GAIN_BELOW_PROTECTION_FLOOR, 30.0, id="lowshelf at floor"),
    pytest.param([_boost(freq=_FLOOR_HZ, q=0.1, gain=30.0)], dp.GAIN_BELOW_PROTECTION_FLOOR, 29.36,
                 id="wide bell at floor"),
    pytest.param([_boost(freq=_FLOOR_HZ, q=1e-4, gain=30.0)], dp.GAIN_BELOW_PROTECTION_FLOOR, 30.0,
                 id="widest bell at floor"),
    pytest.param([_shelf("Highshelf", _FLOOR_HZ, 30.0)], dp.GAIN_BELOW_PROTECTION_FLOOR, 9.43,
                 id="highshelf at floor"),
    pytest.param([_boost(freq=2 * _FLOOR_HZ, q=0.5, gain=6.0)], dp.GAIN_BELOW_PROTECTION_FLOOR, 2.35,
                 id="wide bell an octave up"),
    pytest.param([_boost(freq=2 * _FLOOR_HZ, q=0.5, gain=6.0), _cut(freq=1000.0, q=0.7, gain=-4.0)],
                 dp.GAIN_BELOW_PROTECTION_FLOOR, 2.35, id="cuts do not count"),
    pytest.param(_GRID_HIDER, dp.GAIN_BELOW_PROTECTION_FLOOR, None, id="the strict check's grid hider"),
    pytest.param([_boost(freq=2 * _FLOOR_HZ, q=1.0, gain=3.0)], None, 0.414, id="bell an octave up"),
    pytest.param([_boost(freq=_FLOOR_HZ, q=8.0, gain=3.0)], None, 0.092, id="narrow bell on the inclusive edge"),
    pytest.param([_shelf("Highshelf", 8000.0, 8.0)], None, 0.003, id="highshelf at 8 kHz"),
    pytest.param([_cut(freq=f, q=1.0, gain=-6.0) for f in (2000.0, 3000.0, 5000.0, 9000.0)], None, None,
                 id="cuts only"),
    pytest.param([_boost(freq=_FLOOR_HZ - 0.1, q=8.0, gain=3.0)], dp.FILTER_OUTSIDE_PASSBAND, None,
                 id="boost corner below floor: the corner test answers first"),
])
def test_the_protection_floor_is_judged_on_what_the_boosts_do(filters, reason, bound_db):
    """ADR-0462: below floor ÷ 2^margin a protected role's boosts may gain at most the fit engine's
    significant gain, bounded from the range's ends; cuts do not count; the corner test answers first."""
    assert set(_FIXTURE_FLOORS) == {"tweeter"}
    if reason is None:
        assert _judge_floor(filters).filters
        if bound_db is not None:
            assert _gain_at_limit_db([f for f in filters if f["gain"] > 0.0]) == pytest.approx(bound_db, abs=0.002)
        return
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _judge_floor(filters)
    assert excinfo.value.reason == reason
    if reason == dp.GAIN_BELOW_PROTECTION_FLOOR:
        evidence = excinfo.value.evidence
        assert evidence["role"] == "tweeter"
        assert (evidence["limit"], evidence["unit"]) == (SIGNIFICANT_GAIN_DB, "dB")
        assert evidence["value"] > SIGNIFICANT_GAIN_DB
        assert evidence["below_hz"] == pytest.approx(_LIMIT_HZ)
        if bound_db is not None:
            assert evidence["value"] == pytest.approx(bound_db, abs=0.01)


def test_whenever_the_door_accepts_the_chain_stays_under_the_limit():
    """The bound really bounds: seeded random chains on the protected role, read on a dense grid."""
    rng = np.random.default_rng(6462)
    grid = np.geomspace(EVALUABLE_HZ_MIN, _LIMIT_HZ, 20000)

    def corner() -> float:
        return float(np.exp(rng.uniform(np.log(_FLOOR_HZ), np.log(20000.0))))

    accepted = 0
    for _ in range(300):
        filters = [_shelf("Lowshelf", corner(), float(rng.uniform(-12.0, 1.0)))]
        filters += [_boost(freq=corner(), q=float(np.exp(rng.uniform(np.log(0.1), np.log(50.0)))),
                           gain=float(rng.uniform(-30.0, 8.0))) for _ in range(int(rng.integers(0, 5)))]
        filters += [_shelf("Highshelf", corner(), float(rng.uniform(-6.0, 8.0)))]
        try:
            _judge_floor(filters)
        except BlendPrescriptionRefused as exc:
            assert exc.reason == dp.GAIN_BELOW_PROTECTION_FLOOR
            continue
        accepted += 1
        plain = [{k: v for k, v in f.items() if k != "role"} for f in filters]
        gain_db = 20.0 * np.log10(np.maximum(np.abs(np.asarray(chain_response(plain, grid))), 1e-300))
        assert float(np.max(gain_db)) <= SIGNIFICANT_GAIN_DB + 1e-6
    assert 50 < accepted < 300


@pytest.mark.parametrize(("filters", "passbands", "floors", "reason"), [
    # A band edge below the declared floor: the bell is below the floor, so the corner test answers first.
    pytest.param([_boost(freq=1800.0, q=30.0, gain=20.0)], _BANDS, {"tweeter": 3000.0},
                 dp.FILTER_OUTSIDE_PASSBAND, id="bell below the limit, band edge below the floor"),
    pytest.param([_shelf("Lowshelf", _FLOOR_HZ, SIGNIFICANT_GAIN_DB)], _BANDS, _FIXTURE_FLOORS, None,
                 id="bound exactly at the limit"),
    pytest.param([_shelf("Lowshelf", _FLOOR_HZ, SIGNIFICANT_GAIN_DB + 1e-7)], _BANDS, _FIXTURE_FLOORS,
                 dp.GAIN_BELOW_PROTECTION_FLOOR, id="bound just past the limit"),
])
def test_the_floor_bound_holds_for_any_band_and_at_its_edge(filters, passbands, floors, reason):
    def judge() -> Any:
        return read_driver_prescription(
            _document(filters, {"packet_fingerprint": "fp"}), packet_fingerprint="fp", passbands_hz=passbands,
            incumbent_filters=None, speaker_roles=SPEAKER_ROLES, protection_floors_hz=floors)
    if reason is None:
        assert judge().prescription_class == "boost"
        return
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        judge()
    assert excinfo.value.reason == reason


def _stereo_profile(left: dict[str, Any], right: dict[str, Any], *, reverse: bool) -> dict[str, Any]:
    """Two cabinets; each tweeter's declaration is the default band with ``left``/``right`` laid over it."""
    def driver(side: str, role: str, **declared: Any) -> dict[str, Any]:
        return {"role": role, "target_id": f"{side}:{role}", **declared}
    drivers = [
        driver(side, "woofer", measurement_band_hz=[40, 4000], hard_excitation_band_hz=[30, 5000],
               required_protection_filters=[{"kind": "lowpass", "cutoff_hz": 3000,
                                             "minimum_slope_db_per_octave": 24}])
        for side in ("left", "right")
    ] + [
        driver(side, "tweeter", **{"measurement_band_hz": [1000, 20000], "hard_excitation_band_hz": [900, 22000],
                                   "recommended_highpass_slope_db_per_octave": 24, **declared})
        for side, declared in (("left", left), ("right", right))
    ]
    profile = design_draft_view(build_design_draft(
        _active_topology("stereo", "active_2_way"), manual_settings={"drivers": drivers}))["driver_safety_profile"]
    if reverse:
        profile["targets"] = profile["targets"][::-1]
    return profile


def _floor(hz: float) -> dict[str, Any]:
    return {"recommended_highpass_hz": hz}


#: The right tweeter declares a floor and no band at all.
_UNREADABLE_RIGHT = {"recommended_highpass_hz": 3000.0, "measurement_band_hz": None}


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("left", "right", "bell_hz", "band", "reason"), [
    (_floor(3000.0), _floor(1600.0), 2900.0, (3000.0, 20000.0), dp.FILTER_OUTSIDE_PASSBAND),
    (_floor(3000.0), _floor(1600.0), 2500.0, (3000.0, 20000.0), dp.FILTER_OUTSIDE_PASSBAND),
    (_floor(3000.0), _floor(1600.0), 8000.0, (3000.0, 20000.0), None),
    # A target with no readable band leaves its role with none: the no-band path answers.
    (_floor(1600.0), _UNREADABLE_RIGHT, 2900.0, None, dp.PASSBAND_UNAVAILABLE),
])
def test_a_roles_band_is_the_band_all_its_targets_share(reverse, left, right, bell_hz, band, reason):
    """ADR-0462: one chain drives every target of a role, so the band is their shared band."""
    profile = _stereo_profile(left, right, reverse=reverse)
    passbands = driver_passbands_from_safety_profile(profile)
    assert passbands.get("tweeter") == band
    agreeing = _stereo_profile(_floor(1600.0), _floor(1600.0), reverse=reverse)
    assert driver_passbands_from_safety_profile(agreeing) == {"woofer": WOOFER_BAND, "tweeter": TWEETER_BAND}
    narrower_top = _stereo_profile(_floor(1600.0), {**_floor(1600.0), "measurement_band_hz": [1000, 16000]},
                                   reverse=reverse)
    assert driver_passbands_from_safety_profile(narrower_top)["tweeter"] == (1600.0, 16000.0)
    document = _document([_boost(freq=bell_hz, q=30.0, gain=20.0)], {"packet_fingerprint": "fp"})
    args = dict(packet_fingerprint="fp", passbands_hz=passbands, incumbent_filters=None,
                speaker_roles=SPEAKER_ROLES,
                protection_floors_hz=dp.driver_protection_floors_from_safety_profile(profile))
    if reason is None:
        assert read_driver_prescription(document, **args).prescription_class == "boost"
        return
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        read_driver_prescription(document, **args)
    assert excinfo.value.reason == reason


def test_a_role_with_no_declared_floor_keeps_the_corner_test_alone():
    """A woofer's baffle-step low shelf lifts 20 Hz and is accepted: it declares no protective high-pass."""
    assert "woofer" not in _FIXTURE_FLOORS
    assert _judge_floor([_shelf("Lowshelf", 300.0, 3.0, role="woofer")]).prescription_class == "boost"


def test_the_floor_bound_reads_the_floor_when_the_band_edge_is_below_it():
    """ADR-0462: a bell between the band edge and the floor counts with its full gain, whatever the corner test does."""
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        dp._check_gain_below_floor((_boost(freq=1800.0, q=30.0, gain=20.0),), {"tweeter": 3000.0})
    assert excinfo.value.reason == dp.GAIN_BELOW_PROTECTION_FLOOR


@pytest.mark.parametrize("edge_hz", [2000.0, 2500.0, 3200.0, 5000.0])
@pytest.mark.parametrize(("boost", "floors", "reason"), [
    pytest.param((5000.0, 1.4, 6.0), {"tweeter": 2500.0}, None, id="gains only above floor/sqrt2: admitted"),
    pytest.param((3000.0, 4.0, 6.0), {"tweeter": 2500.0}, None, id="centred below the edge: admitted, advised"),
    pytest.param((5000.0, 0.7, 6.0), {"tweeter": 2500.0}, dp.GAIN_BELOW_PROTECTION_FLOOR,
                 id="gains below floor/sqrt2: refused"),
    pytest.param((5000.0, 0.7, 6.0), {}, None, id="no declared floor: no second test"),
])
def test_the_floor_bound_reads_the_declared_floor_whatever_the_band(edge_hz, boost, floors, reason):
    """ADR-0473: the door, and the driver fit's judge for a boost centred in the band, measure from
    floor ÷ 2^margin whatever the band's low edge (the fit's judge refuses a boost below the band)."""
    freq, q, gain = boost
    passbands = {**_BANDS, "tweeter": (edge_hz, 20000.0)}
    if freq >= edge_hz:
        verdicts: dict[str, list[dict[str, Any]]] = {}
        door_judge("tweeter", passbands, floors, SPEAKER_ROLES, verdicts, {"band_hz": None, "leave_hz": []})(
            (LinearizationFilter("Peaking", freq, q, gain),))
        assert [one["code"] for one in verdicts["tweeter"]] == ([] if reason is None else [reason])

    def judge() -> Any:
        return read_driver_prescription(
            _document([_boost(freq=freq, q=q, gain=gain)], {"packet_fingerprint": "fp"}), packet_fingerprint="fp",
            passbands_hz=passbands, incumbent_filters=None, speaker_roles=SPEAKER_ROLES, protection_floors_hz=floors)
    if reason is None:
        codes = [one["code"] for one in judge().to_dict()["advisories"]]
        assert codes == ([dp.BOOST_BELOW_PASSBAND] if freq < edge_hz else [])
        return
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        judge()
    assert excinfo.value.reason == reason
    assert excinfo.value.evidence["below_hz"] == pytest.approx(2500.0 * 2.0 ** -STOPBAND_GAIN_MARGIN_OCTAVES)


_BELOW_EDGE = {"recommended_highpass_hz": 1200.0, "measurement_band_hz": [1600, 20000]}
_TWO_FLOORS = ({"recommended_highpass_hz": 1200.0, "measurement_band_hz": [2000, 20000]},
               {"recommended_highpass_hz": 1400.0, "measurement_band_hz": [2000, 20000]})


@pytest.mark.parametrize(("tweeters", "role", "freq", "verdict", "limit"), [
    # A declared floor below the band's edge: refused below the floor, advised between floor and edge.
    pytest.param((_BELOW_EDGE,), "tweeter", 1000.0, dp.FILTER_OUTSIDE_PASSBAND, 1200.0, id="below edge: under floor"),
    pytest.param((_BELOW_EDGE,), "tweeter", 1199.9, dp.FILTER_OUTSIDE_PASSBAND, 1200.0,
                 id="below edge: hair under floor"),
    pytest.param((_BELOW_EDGE,), "tweeter", 1200.0, dp.BOOST_BELOW_PASSBAND, 1600.0, id="below edge: on the floor"),
    pytest.param((_BELOW_EDGE,), "tweeter", 1599.9, dp.BOOST_BELOW_PASSBAND, 1600.0, id="below edge: hair under edge"),
    pytest.param((_BELOW_EDGE,), "tweeter", 1600.0, None, None, id="below edge: on the edge"),
    # The floor equal to the band's edge: no advisory zone.
    pytest.param((_floor(1600.0),), "tweeter", 1599.9, dp.FILTER_OUTSIDE_PASSBAND, 1600.0, id="at edge: hair under"),
    pytest.param((_floor(1600.0),), "tweeter", 1600.0, None, None, id="at edge: on it"),
    # Two targets, two floors: the highest refuses.
    pytest.param(_TWO_FLOORS, "tweeter", 1300.0, dp.FILTER_OUTSIDE_PASSBAND, 1400.0, id="two floors: between them"),
    pytest.param(_TWO_FLOORS, "tweeter", 1400.0, dp.BOOST_BELOW_PASSBAND, 2000.0, id="two floors: on the higher"),
    # No declared floor (the woofer): every boost below the edge is advised.
    pytest.param((_floor(1600.0),), "woofer", 20.0, dp.BOOST_BELOW_PASSBAND, 40.0, id="no floor: far under edge"),
    pytest.param((_floor(1600.0),), "woofer", 39.9, dp.BOOST_BELOW_PASSBAND, 40.0, id="no floor: hair under edge"),
    pytest.param((_floor(1600.0),), "woofer", 40.0, None, None, id="no floor: on the edge"),
    # No readable band: refused, floor or not.
    pytest.param((_floor(1600.0), _UNREADABLE_RIGHT), "tweeter", 5000.0, dp.PASSBAND_UNAVAILABLE, None, id="no band"),
])
def test_a_boost_is_refused_below_the_floor_and_advised_below_the_band(tweeters, role, freq, verdict, limit):
    """ADR-0472: below a declared protection floor a boost is refused; below the band's low edge, advised."""
    profile = _stereo_profile(tweeters[0], tweeters[-1], reverse=False)
    document = _document([_boost(role=role, freq=freq, q=8.0, gain=0.4)], {"packet_fingerprint": "fp"})

    def judge() -> Any:
        return read_driver_prescription(
            document, packet_fingerprint="fp", passbands_hz=driver_passbands_from_safety_profile(profile),
            incumbent_filters=None, speaker_roles=SPEAKER_ROLES,
            protection_floors_hz=dp.driver_protection_floors_from_safety_profile(profile))
    if verdict in (dp.FILTER_OUTSIDE_PASSBAND, dp.PASSBAND_UNAVAILABLE):
        with pytest.raises(BlendPrescriptionRefused) as excinfo:
            judge()
        assert excinfo.value.reason == verdict
        if limit is not None:
            evidence = excinfo.value.evidence
            assert (evidence["value"], evidence["limit"], evidence["unit"]) == (freq, limit, "Hz")
        return
    assert judge().to_dict()["advisories"] == ([] if verdict is None else [{
        "code": verdict, "section": "driver", "at": {"role": role, "filter": 0, "freq_hz": freq},
        "value": freq, "limit": limit, "unit": "Hz"}])


def test_a_set_the_fit_engine_admits_passes_the_floor():
    """The door judges boosts alone, as the engine does, on a lower edge (the declared floor) at or
    below the engine's (the crossover's radiating edge), so an engine-admitted set is not refused."""
    freqs = np.linspace(100.0, 22_000.0, 4096)
    sections = (CrossoverSection(fc_hz=_FLOOR_HZ, order=4, highpass=True),)
    db = crossover_response_db(freqs, sections) - 6.0 * np.exp(-0.5 * (np.log2(freqs / 2200.0) / 0.2) ** 2)

    def response(repeats: tuple[DriverResponse, ...] = ()) -> DriverResponse:
        return DriverResponse(role="tweeter", freqs_hz=freqs, magnitude_db=db,
                              complex_tf=(10.0 ** (db / 20.0)).astype(complex), gating={}, snr=None,
                              validity_floor_hz=140.0, repeat_responses=repeats)

    resp = response((response(), response()))
    envelope = compose_envelope("tweeter", resp, excited_band_hz=(900.0, 20000.0), mic_tier="reference",
                                driver_class="unknown")
    fit = fit_driver_linearization(resp, envelope, vocabulary=FitVocabulary(allow_boost=True),
                                   radiating_band_hz=radiating_band_hz(sections),
                                   target=branch_target(sections, envelope.freqs_hz))
    filters = [{"role": "tweeter", **f.to_dict()} for f in fit.filters]
    assert [f for f in filters if f["gain"] > 0.0], "the fixture must boost near the floor"
    assert radiating_band_hz(sections)[0] >= _FLOOR_HZ
    assert _gain_at_limit_db([f for f in filters if f["gain"] > 0.0]) == pytest.approx(0.200, abs=0.01)
    assert _judge_floor(filters).prescription_class == "boost"


def test_a_composed_cut_past_the_retired_ceiling_is_admitted(packet, tmp_path):
    """Two stacked deep cuts compose past the retired 18 dB ceiling and are
    admitted (ADR-0207): a composed cut spends no headroom, and no downstream
    check re-imposes one."""
    packet = _speaker(tmp_path / "deep", classification=_classification([
        _verdict(TWEETER_FEATURE_HZ),
    ]))
    stacked = [_cut(gain=-10.0, q=1.0), _cut(gain=-10.0, q=1.0)]

    accepted = _gate(packet, _document(stacked, packet))
    assert [f["gain"] for f in accepted.filters] == [-10.0, -10.0]


def test_one_roles_composed_spend_is_not_charged_to_the_other(packet, tmp_path):
    """Per role, because the quantity is one branch's own ledger."""
    packet = _speaker(tmp_path / "split", classification=_classification([
        _verdict(TWEETER_FEATURE_HZ), _verdict(WOOFER_FEATURE_HZ),
    ]))
    both = [
        _cut(gain=-11.0, q=1.0),
        _cut(role="woofer", freq=WOOFER_FEATURE_HZ, gain=-11.0, q=1.0),
    ]

    assert len(_gate(packet, _document(both, packet)).filters) == 2


@pytest.mark.parametrize(("over", "reason"), [
    ({"kind": PRESCRIPTION_KIND}, dp.DRIVER_PRESCRIPTION_MALFORMED),
    ({"kind": None}, dp.DRIVER_PRESCRIPTION_MALFORMED),
    ({"artifact_schema_version": 2}, dp.DRIVER_PRESCRIPTION_SCHEMA_UNSUPPORTED),
    ({"typo": 1}, dp.DRIVER_PRESCRIPTION_MALFORMED),
    # A rationale that is not TEXT still refuses: the document was built by
    # something that does not speak this contract. Its LENGTH no longer does —
    # see the truncation pin below.
    ({"rationale": 7}, dp.DRIVER_PRESCRIPTION_MALFORMED),
])
def test_the_gate_refuses_a_malformed_identity_or_provenance(packet, over, reason):
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, _document([_cut()], packet, **over))

    assert excinfo.value.reason == reason


@pytest.mark.parametrize("filters,pin,echo,author", [
    ([], None, None, None), ([], {"tweeter": -9.52}, None, None),
    ([_cut()], None, None, None),
    ([_cut()], None, "not-this-round", {"model": "m"}),
    ([_cut()], None, "", {"model": "m", "operator": " "}),
])
def test_optional_evidence_echo_and_author_are_disclosed(packet, filters, pin, echo, author):
    document = _document(filters, packet, **({"pinned_trim_db": pin} if pin else {}))
    document.pop("packet_fingerprint")
    document.pop("prescriber")
    if echo is not None:
        document.update(packet_fingerprint=echo, prescriber=author)
    accepted = _gate(packet, document)
    assert list(accepted.filters) == filters
    assert dict(accepted.pinned_trim_db) == (pin or {})
    receipt = accepted.to_dict()
    assert receipt["packet_fingerprint"] == packet["packet_fingerprint"]
    assert receipt["answers_packet"] is (None if echo is None else False)
    assert receipt["prescriber"] == {"model": "m" if author else "", "operator": ""}
    assert {"driver_prescription_packet_mismatch", "driver_prescription_provenance_missing"}.isdisjoint(dp.DRIVER_PRESCRIPTION_REFUSAL_REASONS)


@pytest.mark.parametrize("filters", [[], [_cut(role="aux")]])
def test_a_speaker_role_with_no_declared_band_may_be_cut_and_pinned(packet, filters):
    """A cut is free of the band (ADR-0367); only a boost needs one."""
    document = _document(filters, packet, pinned_trim_db={"aux": -3.0})
    roles = (*SPEAKER_ROLES, "aux")
    assert dict(_gate(packet, document, roles=roles).pinned_trim_db) == {"aux": -3.0}
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, _document([_boost(role="aux")], packet), roles=roles)
    assert excinfo.value.reason == dp.PASSBAND_UNAVAILABLE


@pytest.mark.parametrize("over_by", [1, 800])
def test_a_long_rationale_is_truncated_and_disclosed_never_refused(packet, over_by):
    """THE prose demotion: the words are banked to the ceiling, and the receipt
    says how many were dropped.
    """
    text = "z" * (dp.RATIONALE_MAX_CHARS + over_by)

    prescription = _gate(packet, _document([_cut()], packet, rationale=text))

    assert prescription.rationale == "z" * dp.RATIONALE_MAX_CHARS
    assert prescription.rationale_dropped_chars == over_by
    assert prescription.to_dict()["rationale_dropped_chars"] == over_by
    short = _gate(packet, _document([_cut()], packet, rationale="the 5 kHz mode"))
    assert short.rationale == "the 5 kHz mode"
    assert short.rationale_dropped_chars == 0


@pytest.mark.parametrize("filters", [
    None, {}, "filters", [None], [[]],
    # The emitter's set is the whole set: a type outside it is what the graph
    # cannot be built out of. `Notch` is a real CamillaDSP biquad and still
    # refused, so this pins the emitter's vocabulary rather than merely
    # "unknown strings are refused".
    [{"role": "tweeter", "biquad_type": "Notch", "freq": 5000.0, "q": 2.0,
      "gain": -3.0}],
    [{"role": "tweeter", "biquad_type": None, "freq": 5000.0, "q": 2.0,
      "gain": -3.0}],
    # A Peaking still owes its own Q; only a shelf is excused, because only a
    # shelf's Q is a number the emitter drops.
    [{"role": "tweeter", "biquad_type": "Peaking", "freq": 5000.0,
      "gain": -3.0}],
    [{"biquad_type": "Peaking", "freq": 5000.0, "q": 2.0, "gain": -3.0}],
    [{"role": " ", "biquad_type": "Peaking", "freq": 5000.0, "q": 2.0, "gain": -3.0}],
    [{"role": "tweeter", "biquad_type": "Peaking", "freq": 0.0, "q": 2.0,
      "gain": -3.0}],
    [{"role": "tweeter", "biquad_type": "Peaking", "freq": "5000", "q": 2.0,
      "gain": -3.0}],
    [{"role": "tweeter", "biquad_type": "Peaking", "freq": 5000.0, "q": True,
      "gain": -3.0}],
    [{"role": "tweeter", "biquad_type": "Peaking", "freq": 10**400, "q": 2.0,
      "gain": -3.0}],
    [{"role": "tweeter", "biquad_type": "Peaking", "freq": float("nan"), "q": 2.0,
      "gain": -3.0}],
    [dict(_cut(), extra=1)],
])
def test_the_gate_refuses_every_malformed_filter(packet, filters):
    """The emitter's own filter set, role required, no coercion, no unknown field."""
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, _document(filters, packet))

    assert excinfo.value.reason == dp.FILTER_MALFORMED


@pytest.mark.parametrize("biquad_type", [
    # Every one is a real CamillaDSP biquad the emitter's linearization stage
    # does not accept, plus the two shapes a hand-written document produces:
    # wrong case, and no type at all.
    "Notch", "Highpass", "Lowpass", "Bandpass", "peaking", "LowShelf", None, 3,
])
def test_a_type_outside_the_emitters_set_is_refused_by_the_vocabulary_bound(
    packet, biquad_type,
):
    """The vocabulary bound, pinned by the sentence only IT writes."""
    document = _document(
        [{"role": "tweeter", "biquad_type": biquad_type, "freq": 5000.0,
          "q": 2.0, "gain": -3.0}],
        packet,
    )

    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, document)

    assert excinfo.value.reason == dp.FILTER_MALFORMED
    assert "must be one of" in excinfo.value.detail
    for allowed in camilla_yaml.LINEARIZATION_BIQUAD_TYPES:
        assert allowed in excinfo.value.detail


@pytest.mark.parametrize("payload", [
    {"volume_db": -3},
    {"camilladsp_config": {}},
    {"delay_us": 120},
    {"role_attenuations_db": {"tweeter": -2.0}},
    {"prescriber": {"model": "m", "operator": "o", "shell": "rm -rf /"}},
])
def test_a_prescription_may_not_reach_past_numbers_into_a_fixed_shape(packet, payload):
    """The blocklist is the family's one set, walked by the family's one walk."""
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, _document([_cut()], packet, **payload))

    assert excinfo.value.reason == dp.DRIVER_PRESCRIPTION_PROHIBITED_FIELD


# --------------------------------------------------------------------------- #
# the trim pin — a trim you name is not re-solved
# --------------------------------------------------------------------------- #


def test_a_named_trim_is_carried_onto_the_prescription(packet):
    document = _document([_cut()], packet, pinned_trim_db={"tweeter": -6.5})

    prescription = _gate(packet, document)

    assert prescription.pinned_trim_db == (("tweeter", -6.5),)
    assert prescription.to_dict()["pinned_trim_db"] == {"tweeter": -6.5}


def test_an_absent_pin_is_the_ordinary_round_and_names_nothing(packet):
    assert _gate(packet, _document([_cut()], packet)).pinned_trim_db == ()
    assert _gate(packet, _document([_cut()], packet)).to_dict()["pinned_trim_db"] == {}


@pytest.mark.parametrize("pin, filters", [(pin, [_cut()]) for pin in [
    [("tweeter", -6.5)],
    "tweeter",
    {"tweeter": "-6.5"},
    {"tweeter": None},
    {"tweeter": True},
    {"tweeter": float("nan")},
    {"tweeter": float("inf")},
    # A legal JSON number, a legal Python int, and `float()` RAISES on it — so
    # it escapes an isinstance-then-float check as an OverflowError rather than
    # a refusal, which is the shape `finite_number`'s own docstring records
    # having already escaped this family once.
    {"tweeter": 10 ** 400},
    # Positive is the hearing-relevant one: the emitted graph refuses a positive
    # per-driver Gain, and a pin is not a way past it.
    {"tweeter": 0.5},
    {"tweeter": 0.01},
    {"tweeter": DRIVER_TRIM_MIN_DB - 0.001},
    # A role this document prescribes nothing for. A pin travels with the chain
    # it protects; on its own it is the bare level command the blocklist refuses.
    {"woofer": -3.0},
    {"": -3.0},
    {"   ": -3.0},
    # Two keys that strip to one role: a silent last-wins would let a document
    # name two trims for a driver and ship whichever iterated last.
    {"tweeter": -3.0, " tweeter": -6.5},
]])
def test_the_pin_is_judged_once_and_refuses_under_one_name(packet, pin, filters):
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, _document(filters, packet, pinned_trim_db=pin))

    assert excinfo.value.reason == dp.TRIM_PIN_MALFORMED
    assert dp.TRIM_PIN_MALFORMED in dp.DRIVER_PRESCRIPTION_REFUSAL_REASONS


@pytest.mark.parametrize("db", [0.0, -0.0, DRIVER_TRIM_MIN_DB, -12.25])
def test_the_pin_s_range_is_the_solver_s_own_and_its_edges_are_inclusive(packet, db):
    """One bound, consumed rather than restated."""
    prescription = _gate(
        packet, _document([_cut()], packet, pinned_trim_db={"tweeter": db})
    )

    assert prescription.pinned_trim_db == (("tweeter", db),)


def test_the_pin_is_accepted_by_exactly_one_prescription_door():
    """The scoping mechanism is that ONE door's allowlist names it."""
    import importlib
    import pkgutil

    import jasper.active_speaker.crossover_v2 as pkg

    doors = {}
    for info in pkgutil.iter_modules(pkg.__path__):
        if not info.name.endswith("_prescription"):
            continue
        module = importlib.import_module(f"{pkg.__name__}.{info.name}")
        fields = getattr(module, "_PRESCRIPTION_FIELDS", None)
        if fields is not None:
            doors[info.name] = set(fields)

    assert "driver_prescription" in doors
    assert len(doors) >= 4, doors
    accepting = {name for name, fields in doors.items() if "pinned_trim_db" in fields}
    assert accepting == {"driver_prescription"}


def test_the_contract_advertises_the_pin_as_an_optional_top_level_field():
    fmt = dp.driver_prescription_response_format()

    assert "pinned_trim_db" in fmt["optional_top_level"]
    assert "pinned_trim_db" not in fmt["required_top_level"]
    assert "pinned_trim_db" not in fmt["prohibited_keys"]
    assert dp.TRIM_PIN_MALFORMED in fmt["refusal_reasons"]


# --------------------------------------------------------------------------- #
# the declared tilt, and the fields the receipt no longer carries
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("edge", [None, 0.0, -0.8])
def test_a_declared_tilt_is_carried_onto_the_receipt(packet, edge):
    over = {} if edge is None else {"declared_tilt_db_per_octave": edge}

    prescription = _gate(packet, _document([_cut()], packet, **over))

    assert prescription.declared_tilt_db_per_octave == edge
    assert prescription.to_dict()["declared_tilt_db_per_octave"] == edge


@pytest.mark.parametrize("value", [
    {"per_octave": -0.8},
    dp.DECLARED_TILT_BOUND_DB_PER_OCTAVE + 0.01,
    -dp.DECLARED_TILT_BOUND_DB_PER_OCTAVE - 0.01,
])
def test_a_malformed_declared_tilt_is_refused_by_name(packet, value):
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, _document([_cut()], packet, declared_tilt_db_per_octave=value))

    assert excinfo.value.reason == dp.DRIVER_EXPECTATION_MALFORMED
    assert dp.DRIVER_EXPECTATION_MALFORMED in DRIVER_PRESCRIPTION_REFUSAL_REASONS


@pytest.mark.parametrize("field", ["expected_delta_db", "unvouched_filters", "subaudible_filters"])
def test_a_retired_field_is_refused_as_unknown(packet, field):
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, _document([_cut()], packet, **{field: 0}))

    assert excinfo.value.reason == dp.DRIVER_PRESCRIPTION_MALFORMED
    assert field not in dp.driver_prescription_response_format()["optional_top_level"]


def test_an_empty_document_clears_every_chain(tmp_path):
    packet = _speaker(tmp_path, classification=False)

    accepted = _gate(packet, _document([], packet))

    assert accepted.filters == ()
    assert driver_prescription_to_candidate_fields(accepted, fitted=None) == {
        LINEARIZATION_CANDIDATE_FIELD: {}
    }


# --------------------------------------------------------------------------- #
# the boost class
# --------------------------------------------------------------------------- #


def test_a_boost_is_admitted_and_its_composed_boost_is_on_the_receipt(tmp_path):
    packet = _speaker(tmp_path, classification=_boostable())

    prescription = _gate(packet, _document([_boost()], packet))

    assert prescription.prescription_class == "boost"
    assert prescription.filters[0]["gain"] == 3.0
    # The gate's own evaluation of the cascade, banked rather than recomputed.
    assert prescription.composed_boost_db == pytest.approx(3.0, abs=0.01)
    record = prescription.to_dict()
    assert record["composed_boost_db"] == prescription.composed_boost_db


# --- the shape bounds, boost half ------------------------------------------- #


def test_the_composed_grid_sees_a_narrow_boost_at_a_wide_bands_edge(tmp_path):
    wide = _draft()
    wide["manual_settings"]["drivers"][1]["measurement_band_hz"] = [
        1000.0, 24000.0,
    ]
    wide["manual_settings"]["drivers"][1]["hard_excitation_band_hz"] = [
        900.0, 26000.0,
    ]
    for key in ("recommended_highpass_hz", "recommended_highpass_slope_db_per_octave"):
        wide["manual_settings"]["drivers"][1].pop(key)
    packet = _speaker(
        tmp_path, draft=wide,
        classification=_boostable([_dip(hz=23800.0, depth_db=20.0)]),
    )
    assert packet_driver_passbands_hz(packet)["tweeter"] == (1000.0, 24000.0)

    prescription = _gate(packet, _document(
        [_boost(gain=26.0, freq=23800.0), _boost(gain=26.0, freq=23800.0)], packet,
    ))

    assert prescription.composed_boost_db == pytest.approx(52.0, abs=0.01)


def test_the_terms_the_composed_cap_ignores_are_non_positive(tmp_path):
    """The premise the spend bound rests on, MEASURED rather than assumed."""
    import numpy as np

    from jasper.active_speaker.profile import SUPPORTED_LR_ORDERS

    grid = np.unique(np.concatenate([
        _evaluation_grid([], None), np.geomspace(1.0, 23995.0, 20000),
    ]))
    for order in SUPPORTED_LR_ORDERS:
        for highpass in (True, False):
            for fc in (20.0, 40.0, 80.0, 400.0, 1600.0, 3000.0, 8000.0):
                worst = float(np.max(crossover_response_db(
                    grid, (CrossoverSection(fc, order, highpass),)
                )))
                assert worst <= 1e-8, f"LR{order} hp={highpass} fc={fc} -> {worst}"


def test_the_composed_grid_change_moved_no_pinned_number(tmp_path):
    """The control for the grid fix: it sharpens a blind spot, it does not
    re-tune the class. Every figure this PR publishes is read off the new grid
    and is the same figure the old grid read."""
    apart = TWEETER_DIP_HZ * 2 ** 0.2
    packet = _speaker(tmp_path, classification=_boostable(
        [_dip(depth_db=20.0), _dip(hz=apart, depth_db=20.0)]
    ))

    single = _gate(packet, _document([_boost()], packet))
    assert single.composed_boost_db == pytest.approx(3.0, abs=0.001)

    pair = _gate(packet, _document([_boost(), _boost(freq=apart)], packet))
    assert pair.composed_boost_db == pytest.approx(3.414, abs=0.001)


def test_the_worst_role_is_the_documents_composed_boost_not_the_last_role(tmp_path):
    """SF-UNPINNED-GUARDS (b). `_check_composed` folds by MAX across roles."""
    # 1200 Hz: inside the woofer's band, below the 1600 Hz overlap floor, and
    # far enough from the fixture's 900 Hz cuttable peak that the nearest-decides
    # rule gives the dip its own frequency.
    packet = _speaker(tmp_path, classification=_boostable([
        _dip(depth_db=20.0), _dip(hz=1200.0, depth_db=20.0),
    ]))

    prescription = _gate(packet, _document(
        [_boost(), _boost(role="woofer", freq=1200.0, gain=0.5)], packet,
    ))

    assert sorted(prescription.roles) == ["tweeter", "woofer"]
    assert prescription.composed_boost_db == pytest.approx(3.0, abs=0.01)
    assert prescription.composed_boost_role == "tweeter"
    assert prescription.to_dict()["composed_boost_role"] == "tweeter"


# --- the route: one field, and no condition on reaching it ------------------ #


def test_the_route_carries_a_boost_however_the_value_object_was_built(tmp_path):
    """A prescription built directly routes anyway: what bounds a boost built
    this way is the emitter, which re-validates every entry."""
    packet = _speaker(tmp_path, classification=_boostable())
    accepted = _gate(packet, _document([_cut()], packet))
    boost = DriverPrescription(
        filters=({**dict(accepted.filters[0]), "gain": 2.0},),
        prescription_class="cut",  # laundered
        packet_fingerprint=accepted.packet_fingerprint,
        prescriber_model="m",
        prescriber_operator="o",
        passbands_hz=accepted.passbands_hz,
    )

    fields = driver_prescription_to_candidate_fields(boost, fitted=None)
    assert set(fields) == {LINEARIZATION_CANDIDATE_FIELD}
    assert fields[LINEARIZATION_CANDIDATE_FIELD]["tweeter"]["filters"][0][
        "gain"
    ] == 2.0


def test_an_all_cuts_document_routes_exactly_as_it_did_before_the_boost_class(
    tmp_path,
):
    """The regression that matters most: the cut path is byte-identical."""
    packet = _speaker(tmp_path, classification=_boostable())
    prescription = _gate(packet, _document([_cut()], packet))

    assert prescription.prescription_class == "cut"
    assert prescription.composed_boost_db == 0.0
    assert driver_prescription_to_candidate_fields(prescription, fitted=None) == {
        LINEARIZATION_CANDIDATE_FIELD: {
            "tweeter": {
                "filters": [{
                    "biquad_type": "Peaking", "freq": TWEETER_FEATURE_HZ,
                    "q": 5.0, "gain": -3.0,
                }],
            },
        },
    }


# --- the numbers, pinned against the constants they were restored from ------- #


def test_no_bar_reads_a_vertical_blindness_flag_off_a_row(tmp_path):
    """#2783, closed by deletion rather than by a stricter reader."""
    sighted, blind = (
        _speaker(
            tmp_path / str(flag),
            classification=_classification([_dip(vertical_blind=flag)]),
        )
        for flag in (False, True)
    )

    for packet in (sighted, blind):
        gated = _gate(packet, _document([_boost()], packet))
        # The submitted gain, unchanged by the flag — which is the whole claim.
        assert gated.filters[0]["gain"] == TWEETER_DIP_DEPTH_DB
    assert not any(
        "vertical" in key
        for key in read_feature_verdicts([_dip()])[0].to_dict()
    )


def test_an_older_reader_tolerates_the_new_field_and_a_row_without_it(tmp_path):
    """Unknown-field tolerance, both directions: the reader takes what it needs."""
    rows = read_feature_verdicts([
        {"hz": 900.0, "classification": DEFECT_CUTTABLE, "z_local": 4.2},
        _verdict(1200.0, DEFECT_BOOSTABLE, depth_db=2.0, some_future_column="x"),
    ])

    assert [v.depth_db for v in rows] == [None, 2.0]


# --------------------------------------------------------------------------- #
# emission — the SAME per-branch seam, and the emitter's own re-validation
# --------------------------------------------------------------------------- #


def test_the_candidate_field_is_the_per_branch_one_not_the_shared_stage(packet):
    """Stage P3 rule 3: a per-driver defect gets a per-driver filter."""
    prescription = _gate(packet, _document([_cut()], packet))

    fields = driver_prescription_to_candidate_fields(prescription, fitted=None)

    assert list(fields) == [LINEARIZATION_CANDIDATE_FIELD]
    assert list(fields[LINEARIZATION_CANDIDATE_FIELD]) == ["tweeter"]


def test_the_candidate_field_reduces_to_exactly_the_prescribed_filters(packet):
    """Through the shipped reducer, so the shape cannot be right only here."""
    prescription = _gate(
        packet,
        _document([_cut(), _cut(freq=TWEETER_FEATURE_HZ * 1.05, gain=-2.0)], packet),
    )
    fields = driver_prescription_to_candidate_fields(prescription, fitted=None)

    reduced = linearization_filters_by_role(fields[LINEARIZATION_CANDIDATE_FIELD])

    assert reduced == {"tweeter": [
        {"biquad_type": "Peaking", "freq": TWEETER_FEATURE_HZ, "q": 5.0,
         "gain": -3.0},
        {"biquad_type": "Peaking", "freq": TWEETER_FEATURE_HZ * 1.05, "q": 5.0,
         "gain": -2.0},
    ]}


def test_the_emitters_own_gate_re_validates_and_accepts_the_prescribed_filters(
    packet,
):
    """The emitter never trusts a caller, and this proves it does not have to."""
    from jasper.active_speaker.profile import ActiveSpeakerPreset

    from tests.test_active_speaker_profile import _two_way_preset

    preset = ActiveSpeakerPreset.from_mapping(_two_way_preset())
    # At the cut's deepest and NARROWER than the boost arm's ceiling, which is
    # the case the 2026-08-29 widening created: the emitter asks a biquad's `q`
    # only to be positive and finite, so an unbounded cut Q is emittable rather
    # than accepted here and refused downstream.
    prescription = _gate(
        packet, _document([_cut(gain=-12.0, q=14.0)], packet),
    )
    reduced = linearization_filters_by_role(
        driver_prescription_to_candidate_fields(prescription, fitted=None)[
            LINEARIZATION_CANDIDATE_FIELD
        ]
    )

    safe = _validated_linearization(preset, reduced)

    assert safe["tweeter"] == [{
        "biquad_type": "Peaking", "freq": TWEETER_FEATURE_HZ,
        "q": 14.0, "gain": -12.0,
    }]


def test_an_admitted_boost_is_still_charged_and_re_proved_at_the_graph(tmp_path):
    """The open door does not reach past the level bound. It cannot."""
    from jasper.active_speaker.camilla_yaml.emit_baseline import emit_active_speaker_baseline_config
    from jasper.active_speaker.profile import ActiveSpeakerPreset

    from jasper.active_speaker.graph_types import GRAPH_APPROVED_ACTIVE_RUNTIME
    from tests.test_active_speaker_linearization_emission import (
        ACTIVE_PCM,
        _active_topology,
        _headroom_gain_db,
        _two_way_preset,
        classify_camilla_graph,
    )

    packet = _speaker(tmp_path, classification=_boostable())
    prescription = _gate(packet, _document([_boost()], packet))
    # Bounded here by the VOUCHED DEPTH, not by the per-filter ceiling: the
    # default banked dip measures 3.0 dB and a boost may not exceed the dip it
    # is aimed at. Those two bounds were the same number until R8 widened the
    # ceiling to 12.0, so this asserts the one that actually binds.
    assert prescription.filters[0]["gain"] == TWEETER_DIP_DEPTH_DB
    assert TWEETER_DIP_DEPTH_DB < 12.0

    preset = ActiveSpeakerPreset.from_mapping(_two_way_preset())
    emitted = emit_active_speaker_baseline_config(
        preset, playback_device=ACTIVE_PCM,
        linearization=linearization_filters_by_role(
            driver_prescription_to_candidate_fields(prescription, fitted=None)[
                LINEARIZATION_CANDIDATE_FIELD
            ]
        ),
    )
    flat = emit_active_speaker_baseline_config(preset, playback_device=ACTIVE_PCM)

    # The boost is PAID for, in maximum SPL, before the split.
    assert _headroom_gain_db(flat) == 0.0
    assert _headroom_gain_db(emitted) == pytest.approx(-3.9699, abs=1e-3)
    # And what it may cost is still the published bound, not the open door.
    assert -_headroom_gain_db(emitted) < 40.0

    # The re-proof reads the emitted graph and nothing else.
    graph = classify_camilla_graph(
        topology=_active_topology("mono", "active_2_way"), text=emitted,
    )
    assert graph.allowed is True, graph.issues
    assert graph.classification == GRAPH_APPROVED_ACTIVE_RUNTIME


@pytest.mark.parametrize("empty", [False, True])
def test_driver_document_replaces_named_roles_or_clears_all_fitted_chains(packet, empty):
    fitted = {
        "woofer": {
            "filters": [{"biquad_type": "Peaking", "freq": 95.0, "q": 3.0,
                         "gain": -4.0}],
            "fit_band_hz": [40.0, 3000.0],
            "residual_rms_db": 0.8,
        },
        "tweeter": {
            "filters": [{"biquad_type": "Peaking", "freq": 7000.0, "q": 2.0,
                         "gain": -1.0}],
            "fit_band_hz": [1600.0, 20000.0],
            "residual_rms_db": 1.1,
        },
    }
    prescription = _gate(packet, _document([] if empty else [_cut()], packet))

    merged = driver_prescription_to_candidate_fields(prescription, fitted=fitted)[
        LINEARIZATION_CANDIDATE_FIELD
    ]

    if empty:
        assert merged == {}
        return
    assert merged["woofer"] == fitted["woofer"]
    assert set(merged["tweeter"]) == {"filters"}
    assert merged["tweeter"]["filters"][0]["freq"] == TWEETER_FEATURE_HZ
    assert set(linearization_filters_by_role(merged)) == {"woofer", "tweeter"}
    assert linearization_filters_by_role(merged)["woofer"][0]["freq"] == 95.0


def test_a_prescription_never_invents_a_role_the_fit_did_not_produce(packet):
    """Merge, not union-with-defaults: a named role the fit skipped still lands."""
    prescription = _gate(packet, _document([_cut()], packet))

    merged = driver_prescription_to_candidate_fields(prescription, fitted={})[
        LINEARIZATION_CANDIDATE_FIELD
    ]

    assert list(merged) == ["tweeter"]


def test_the_prescribed_field_enters_at_candidate_build_and_is_tamper_protected(
    packet,
):
    """The reason the seam returns FIELDS rather than stamping a candidate."""
    from jasper.active_speaker.measured_crossover_candidate import (
        MeasuredCrossoverCandidateError,
    )

    from tests.test_crossover_v2_blend_prescription import _candidate

    prescription = _gate(packet, _document([_cut()], packet))
    fields = driver_prescription_to_candidate_fields(prescription, fitted=None)

    candidate = _candidate(**fields)
    assert candidate.linearization["tweeter"]["filters"][0]["gain"] == -3.0

    deeper = _candidate(
        linearization={"tweeter": {"filters": [
            {k: v for k, v in _cut(gain=-9.0).items() if k != "role"}
        ]}}
    )
    assert deeper.fingerprint != candidate.fingerprint

    with pytest.raises(MeasuredCrossoverCandidateError):
        _candidate(linearization={"tweeter": object()})


# --------------------------------------------------------------------------- #
# the bounds are the fit engine's own — a pinned lockstep, not a coincidence
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("freq_hz", [40.0, 60.0, 100.0, 1000.0, 5000.0, 20000.0])
@pytest.mark.parametrize(("q", "gain_db"), [
    (DRIVER_MAX_BOOST_Q, -12.0),
    (DRIVER_MAX_BOOST_Q, -0.5),
    (0.5, -12.0),
    # Above the boost arm's ceiling, which a cut may now sit at. A SAMPLE and
    # not a corner: since 2026-08-29 the cut arm has no upper Q bound, so
    # nothing here is the widest admissible filter and this row must not be read
    # as claiming otherwise. What holds at every Q is the direction — a cut's
    # |H| never exceeds unity — and the margin's scaling is the test below.
    (14.0, -12.0),
])
def test_a_cut_at_every_corner_of_the_envelope_is_a_stable_biquad_at_48_khz(
    freq_hz, q, gain_db
):
    """The low-frequency extreme is NEW here, so the stability claim is too."""

    import numpy as np

    fs = 48_000.0
    amplitude = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * freq_hz / fs
    alpha = math.sin(w0) / (2.0 * q)
    a2 = (1.0 - alpha / amplitude) / (1.0 + alpha / amplitude)
    pole_radius = math.sqrt(abs(a2))

    assert pole_radius < 1.0
    assert 1.0 - pole_radius > 1e-6

    realized = 20.0 * np.log10(np.abs(np.asarray(chain_response(
        [{"biquad_type": "Peaking", "freq": freq_hz, "q": q, "gain": gain_db}],
        np.array([freq_hz]),
    ))))[0]
    assert realized == pytest.approx(gain_db, abs=1e-6)


def test_the_pole_radius_margin_scales_with_the_centre_frequency():
    """The SCALING, because the sweep's 40 Hz floor is not a bound anything enforces."""

    def margin(freq_hz: float) -> float:
        amplitude = 10.0 ** (-12.0 / 40.0)
        w0 = 2.0 * math.pi * freq_hz / 48_000.0
        alpha = math.sin(w0) / (2.0 * DRIVER_MAX_BOOST_Q)
        radius = math.sqrt(abs((1.0 - alpha / amplitude) / (1.0 + alpha / amplitude)))
        return 1.0 - radius

    assert margin(10.0) < margin(20.0) < margin(40.0) < margin(1000.0)
    # Proportional to within a few percent across the decade that matters.
    for lower in (10.0, 20.0, 40.0, 80.0):
        assert margin(2 * lower) / margin(lower) == pytest.approx(2.0, rel=0.02)
    # And even an implausible 10 Hz declaration keeps a workable margin.
    assert margin(10.0) > 1e-4


def test_the_class_size_cap_is_reachable_and_clears_the_largest_honest_document():
    """The two caps do two jobs, and this one has to be able to fire."""
    largest = json.dumps({
        "artifact_schema_version": DRIVER_PRESCRIPTION_SCHEMA_VERSION,
        "kind": DRIVER_PRESCRIPTION_KIND,
        "packet_fingerprint": "f" * 64,
        "prescriber": {"model": "m" * 64, "operator": "o" * 64},
        "rationale": "r" * dp.RATIONALE_MAX_CHARS,
        "filters": [
            {"role": f"role{r}", "biquad_type": "Peaking",
             "freq": 12345.678, "q": 7.654321, "gain": -11.987654}
            for r in range(4) for _ in range(DRIVER_MAX_FILTERS_PER_ROLE)
        ],
    }, indent=2).encode()

    # The measured figure the constant's own comment quotes, and the margin it
    # claims. Derived here from the schema's constants rather than copied, so a
    # future ceiling that made documents larger fails here rather than silently
    # eating the headroom.
    assert 6_000 <= len(largest) <= 6_100, f"largest honest document: {len(largest)}"
    assert len(largest) * 5 <= SECTION_PRESCRIPTION_MAX_BYTES, (
        f"the cap must keep a wide margin over the largest honest document "
        f"({len(largest)} bytes)"
    )
    dp.check_driver_document_size(largest)

    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        dp.check_driver_document_size(b"x" * (SECTION_PRESCRIPTION_MAX_BYTES + 1))
    assert excinfo.value.reason == dp.DRIVER_PRESCRIPTION_TOO_LARGE
    assert excinfo.value.reason in DRIVER_PRESCRIPTION_REFUSAL_REASONS
    # Exactly at the cap is legal, on the family's inclusive-bounds rule.
    dp.check_driver_document_size(b"x" * SECTION_PRESCRIPTION_MAX_BYTES)


def test_every_bound_is_the_constant_the_fit_engine_already_emits_up_to():
    """Restated rather than imported, so drift is PINNED rather than inherited."""
    from jasper.active_speaker.linearization_fit import _PEAKING_Q_MAX

    assert DRIVER_MAX_BOOST_Q == _PEAKING_Q_MAX
    assert DRIVER_MAX_FILTERS_PER_ROLE == MAX_FILTERS_PER_DRIVER


# --------------------------------------------------------------------------- #
# the schema-version decision, pinned against the rules that decide it
# --------------------------------------------------------------------------- #


def test_a_new_class_does_not_bump_the_blend_classs_schema_version(tmp_path):
    """The rule: bump when an OLDER PRESCRIBER's output would no longer satisfy."""
    from tests.test_crossover_v2_blend_prescription import (
        _cut as _blend_cut,
        _document as _blend_document,
        _gate as _blend_gate,
    )

    session = _bundle(tmp_path)
    packet = build_crossover_evidence_packet(session)

    assert PRESCRIPTION_SCHEMA_VERSION == 1
    assert DRIVER_PRESCRIPTION_SCHEMA_VERSION == 1
    accepted = _blend_gate(packet, _blend_document([_blend_cut()], packet))
    assert accepted.prescription_class == "cut"


# --------------------------------------------------------------------------- #
# the lifecycle — stage, take, refuse, undo, digest, ordinal
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# what a document DISPLACES (#2863)
# --------------------------------------------------------------------------- #


def test_the_packet_enumerates_the_incumbent_linearization_a_document_replaces(
    tmp_path,
):
    """The evidence the 2026-08-22 round did not have."""
    packet = _speaker(tmp_path, incumbent={"tweeter": INCUMBENT_TWEETER})

    block = packet["incumbent"]["linearization"]
    assert block["from_applied_profile"]["tweeter"] == INCUMBENT_TWEETER
    assert "DELETED" in block["note"]
    assert "applied_baseline_profile" in block["source"]
    # The reader the door is handed, over the block the packet published.
    assert packet_incumbent_linearization(packet) == {
        "tweeter": tuple(INCUMBENT_TWEETER),
    }


@pytest.mark.parametrize("live_profile", (True, False))
def test_the_incumbent_is_the_applied_profile(tmp_path, live_profile):
    """The packet describes the GRAPH the applied profile records."""
    packet = _speaker(
        tmp_path,
        incumbent={"tweeter": INCUMBENT_TWEETER} if live_profile else None,
    )

    block = packet["incumbent"]
    if live_profile:
        assert packet_incumbent_linearization(packet) == {
            "tweeter": tuple(INCUMBENT_TWEETER),
        }
        assert block["identity"]["config_sha256"] == "0" * 64
        assert isinstance(block["identity"]["candidate_fingerprint"], str)
        assert block["identity"]["candidate_fingerprint"]
    else:
        assert packet_incumbent_linearization(packet) is None
        assert block["identity"]["status"] == "unavailable"
        assert block["linearization"]["from_applied_profile"]["status"] == "unavailable"


def test_a_document_displaces_the_filters_the_graph_is_actually_carrying(tmp_path):
    """The door's number, over the same divergence — the #2863 consequence."""
    packet = _speaker(
        tmp_path,
        incumbent={"tweeter": INCUMBENT_TWEETER},
    )

    prescription = _gate(packet, _document([_cut()], packet))

    assert prescription.displaced_filters == len(INCUMBENT_TWEETER)
    assert prescription.displaced_boost_role == "tweeter"


def test_the_incumbent_reader_keeps_unanswered_apart_from_empty(tmp_path):
    """``None`` is "nobody knows"; ``{}`` is "the branches carry nothing"."""
    assert packet_incumbent_linearization(_speaker(tmp_path / "none")) is None
    assert packet_incumbent_linearization(
        _speaker(tmp_path / "empty", incumbent={})
    ) == {}
    assert packet_incumbent_linearization(
        _speaker(tmp_path / "role", incumbent={"tweeter": []})
    ) == {"tweeter": ()}


def test_the_incumbent_reader_refuses_a_record_this_system_did_not_write(tmp_path):
    """Strict, and it fails the WHOLE map — a partial read would under-report."""
    for index, bad in enumerate((
        {"biquad_type": "Bandpass", "freq": 5000.0, "gain": -3.0, "q": 2.0},
        {"biquad_type": "Peaking", "freq": "5000", "gain": -3.0, "q": 2.0},
        {"biquad_type": "Peaking", "freq": 5000.0, "gain": -3.0, "q": 0.0},
    )):
        packet = _speaker(tmp_path / str(index), incumbent={"tweeter": [bad]})
        assert packet_incumbent_linearization(packet) is None


def test_dropping_an_incumbent_lowshelf_is_charged_as_the_boost_it_is(tmp_path):
    """The 2026-08-22 shape: cuts that silently delete a −6 dB shelf."""
    packet = _speaker(tmp_path, incumbent={"tweeter": INCUMBENT_TWEETER})
    document = _document([_cut(freq=TWEETER_FEATURE_HZ, gain=-1.0, q=8.0)], packet)

    prescription = _gate(packet, document)

    assert prescription.composed_boost_db == 0.0
    assert prescription.displaced_filters == 4
    assert prescription.displaced_boost_role == "tweeter"
    # The incumbent cascade bottoms out at −8.015 dB near 3217 Hz — its
    # Lowshelf's −6.074 dB floor plus the −2.059 dB bell at 3249 Hz — and the
    # document's Q-8 bell at 5 kHz is ~0 dB that far away. Deleting the one and
    # keeping the other is +8.0 dB of output the composed cap never sees.
    assert prescription.displaced_boost_db == pytest.approx(7.998, abs=0.01)
    assert prescription.to_dict()["displaced_boost_db"] == (
        prescription.displaced_boost_db
    )


def test_repeating_the_incumbent_leaves_the_true_small_delta(tmp_path):
    """The same document, authored as the total it is, reads as what it is."""
    peaking = [
        entry for entry in INCUMBENT_TWEETER if entry["biquad_type"] == "Peaking"
    ]
    packet = _speaker(tmp_path, incumbent={"tweeter": peaking})
    kept = [
        {"role": "tweeter", **entry} for entry in peaking
    ] + [_cut(freq=TWEETER_FEATURE_HZ, gain=-1.0, q=8.0)]

    prescription = _gate(packet, _document(kept, packet))

    assert prescription.displaced_filters == 3
    # Only the document's own added bell separates the two cascades, and a
    # −1.0 dB cut can only make the prescribed side QUIETER — so nothing rises
    # above the incumbent anywhere.
    assert prescription.displaced_boost_db == 0.0
    assert prescription.displaced_boost_role is None


def test_the_real_incumbent_shelf_can_be_repeated_and_the_role_keeps_it(tmp_path):
    """The whole four-filter tweeter chain the round was playing, repeated as
    the TOTAL it is, with one bell moved, keeps its leading Lowshelf (#2863).
    """
    packet = _speaker(tmp_path, incumbent={"tweeter": INCUMBENT_TWEETER})
    kept = [{"role": "tweeter", **entry} for entry in INCUMBENT_TWEETER]
    kept[2] = dict(kept[2], gain=-1.0)

    prescription = _gate(packet, _document(kept, packet))

    assert [f["biquad_type"] for f in prescription.filters] == [
        "Lowshelf", "Peaking", "Peaking", "Peaking",
    ]
    assert prescription.displaced_filters == 4
    assert prescription.displaced_boost_db == pytest.approx(1.863, abs=0.01)
    assert prescription.displaced_boost_role == "tweeter"
    # …and the packet says the shelf may be repeated, where the shelf is
    # listed, so a prescriber meets the rule beside the filter it applies to.
    # The claim and the gate that makes it true are pinned together — the note
    # promises only what the door guarantees (a placement rule and a named
    # refusal), never that any particular listed record already satisfies it.
    note = packet["incumbent"]["linearization"]["note"]
    assert "shelves included" in note
    assert "must LEAD its role's chain" in note
    assert "refuses any other placement by name" in note


def test_a_prescribed_shelf_carries_the_emitters_own_steepness(tmp_path):
    """A shelf's ``q`` is not the prescriber's to choose, and is not ignored."""
    packet = _speaker(tmp_path, incumbent={"tweeter": INCUMBENT_TWEETER})
    stated = {"role": "tweeter", **INCUMBENT_TWEETER[0], "q": 8.0}
    silent = {key: value for key, value in stated.items() if key != "q"}

    for document in (stated, silent):
        prescription = _gate(packet, _document([document], packet))
        assert prescription.filters[0]["q"] == SHELF_Q
        # …and it survives the emitter's own independent re-validation.
        assert linearization_filters_by_role(
            driver_prescription_to_candidate_fields(prescription, fitted=None)[
                LINEARIZATION_CANDIDATE_FIELD
            ]
        )["tweeter"][0]["q"] == SHELF_Q


@pytest.mark.parametrize(("filters", "legal"), [
    # Leading shelf, with and without bells behind it — the fit engine's own
    # two shapes.
    ((("Lowshelf", 5844.0), ("Peaking", 3249.0)), True),
    ((("Highshelf", 5844.0),), True),
    # A Highshelf TAPER, last, after a Lowshelf lead (#1668).
    ((("Lowshelf", 5000.0), ("Peaking", 3249.0), ("Highshelf", 9000.0)), True),
    # …and every placement the emitter raises on.
    ((("Peaking", 3249.0), ("Lowshelf", 5844.0)), False),
    ((("Lowshelf", 5000.0), ("Highshelf", 9000.0), ("Peaking", 3249.0)), False),
    ((("Highshelf", 5000.0), ("Highshelf", 9000.0)), False),
    ((("Lowshelf", 5000.0), ("Lowshelf", 9000.0)), False),
])
def test_a_shelf_may_only_sit_where_the_emitter_can_name_it(tmp_path, filters, legal):
    """The emitter's structural rule, applied at intake instead of at emission."""
    packet = _speaker(tmp_path)
    document = _document(
        [{"role": "tweeter", "biquad_type": kind, "freq": hz, "q": 2.0,
          "gain": -2.0} for kind, hz in filters],
        packet,
    )

    if legal:
        prescription = _gate(packet, document)
        assert len(prescription.filters) == len(filters)
        # The emitter agrees, which is the claim this test is really making.
        assert linearization_filters_by_role(
            driver_prescription_to_candidate_fields(prescription, fitted=None)[
                LINEARIZATION_CANDIDATE_FIELD
            ]
        )["tweeter"]
        return
    with pytest.raises(BlendPrescriptionRefused) as excinfo:
        _gate(packet, document)
    assert excinfo.value.reason == dp.FILTER_MALFORMED
    assert "shelf may only lead" in excinfo.value.detail


def _shelf_pair(lead_hz: float, taper_hz: float, gain: float) -> list[dict[str, Any]]:
    """The one shelf shape the emitter can name: Lowshelf lead, Highshelf taper."""
    return [
        {"role": "tweeter", "biquad_type": "Lowshelf", "freq": lead_hz,
         "gain": gain},
        {"role": "tweeter", "biquad_type": "Highshelf", "freq": taper_hz,
         "gain": gain},
    ]


def test_a_negative_gain_shelf_never_puts_the_branch_above_unity(tmp_path):
    """``branch_chain_peak_db``'s cut-only short-circuit, re-proved for shelves."""
    worst = 0.0
    for kind in ("Lowshelf", "Highshelf"):
        for corner in (100.0, 500.0, 1600.0, 5844.67, 12000.0):
            for gain in (-0.5, -3.0, -6.074, -12.0):
                response = chain_response(
                    [{"biquad_type": kind, "freq": corner, "q": SHELF_Q,
                      "gain": gain}],
                    np.asarray(CHAIN_GRID_HZ, dtype=float),
                )
                worst = max(worst, float(
                    np.max(20.0 * np.log10(np.abs(response)))
                ))

    assert worst < 1e-12


def test_a_total_cascade_can_offset_a_filter_above_headroom(packet):
    document = _document([_boost(gain=20.0), _boost(gain=-10.0)], packet)
    assert _gate(packet, document).composed_boost_db == pytest.approx(10.0)


@pytest.mark.parametrize("filters,pins,reason", [
    ([_boost(role="midrange")], {"midrange": -3.0}, dp.ROLE_UNKNOWN),
    ([], {"midrange": -3.0}, dp.ROLE_UNKNOWN),
    ([_boost(gain=12331.0)], {}, dp.FILTER_MALFORMED),
])
def test_request_refuses_unknown_roles_and_nonfinite_arithmetic(packet, filters, pins, reason):
    document = _document(filters, packet)
    document["pinned_trim_db"] = pins
    with pytest.raises(BlendPrescriptionRefused) as exc:
        _gate(packet, document)
    assert exc.value.reason == reason


def test_jts3_hf_compensation_spends_no_program_headroom(packet):
    prescription = _gate(packet, _document([_boost(gain=6.0, freq=12000.0)], packet))
    assert prescription.composed_boost_db == pytest.approx(6.0)
    fields = driver_prescription_to_candidate_fields(prescription, fitted=None)
    candidate = _candidate(trims={"woofer": 0.0, "tweeter": -9.52}, linearization=fields[LINEARIZATION_CANDIDATE_FIELD])
    assert program_charge_db(candidate) == 0.0


def test_a_displaced_incumbent_is_disclosed_and_never_refused(tmp_path):
    """A displaced incumbent is a disclosure, not a refusal (the Skill's "What code refuses")."""
    deep = [{"biquad_type": "Peaking", "freq": 5000.0, "gain": -11.0, "q": 2.0}]
    packet = _speaker(tmp_path, incumbent={"tweeter": deep})

    prescription = _gate(packet, _document([_cut(gain=-0.5)], packet))

    assert prescription.displaced_boost_db > 12.0 - 2.0
    assert prescription.prescription_class == "cut"


def test_without_an_incumbent_record_the_displacement_is_unknown_not_zero(tmp_path):
    """A packet with no flow state says nothing, and the receipt says so too."""
    packet = _speaker(tmp_path)

    prescription = _gate(packet, _document([_cut()], packet))

    assert prescription.displaced_filters is None
    assert prescription.displaced_boost_db is None
    assert prescription.displaced_boost_role is None


_PEAK = {"role": "tweeter", "biquad_type": "Peaking", "freq": 5000.0, "q": 5.0, "gain": -3.0}
_SHELF = {"role": "woofer", "biquad_type": "Lowshelf", "freq": 100.0, "q": "ignored", "gain": -2.0}


@pytest.mark.parametrize("filters,expected", [
    ([], []),
    ([{**_PEAK, "role": " tweeter ", "freq": 5000, "q": 5, "gain": 3}, _SHELF],
     [{**_PEAK, "gain": 3.0}, {**_SHELF, "q": SHELF_Q}]),
    ([{k: v for k, v in _SHELF.items() if k != "q"}], [{**_SHELF, "q": SHELF_Q}]),
    (None, "driver_filter_malformed"),
    ({"0": _PEAK}, "driver_filter_malformed"),
    (["junk"], "driver_filter_malformed"),
    ([{k: v for k, v in _PEAK.items() if k != "role"}], "driver_filter_malformed"),
    ([{**_PEAK, "role": " "}], "driver_filter_malformed"),
    ([{k: v for k, v in _PEAK.items() if k != "q"}], "driver_filter_malformed"),
    ([{**_PEAK, "biquad_type": "Notch"}], "driver_filter_malformed"),
    ([{**_PEAK, "biquad_type": ["Peaking"]}], "driver_filter_malformed"),
    ([{**_PEAK, "extra": 1}], "driver_filter_malformed"),
    ([{**_PEAK, "gain": False}], "driver_filter_malformed"),
    ([{**_PEAK, "freq": "5000"}], "driver_filter_malformed"),
    ([{**_PEAK, "freq": -1.0}], "driver_filter_malformed"),
    ([{**_SHELF, "gain": math.inf}], "driver_filter_malformed"),
    ([{**_PEAK, "role": "woofer", "freq": 900.0}, _SHELF], "driver_filter_malformed"),
    ([{**_PEAK, "role": "mid"}], "driver_role_unknown"),
])
def test_the_driver_filter_list_parses_to_this_or_refuses_with_this_code(filters, expected):
    def read() -> Any:
        return read_driver_prescription(
            _document(filters, {"packet_fingerprint": "fp"}), packet_fingerprint="fp",
            passbands_hz=_BANDS, incumbent_filters=None, speaker_roles=SPEAKER_ROLES,
            protection_floors_hz=_FIXTURE_FLOORS,
        )
    if isinstance(expected, str):
        with pytest.raises(BlendPrescriptionRefused) as excinfo:
            read()
        assert excinfo.value.reason == expected
    else:
        assert [list(f.items()) for f in read().filters] == [list(f.items()) for f in expected]
