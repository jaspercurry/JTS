# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The saved answer to a completed measurement run."""

from __future__ import annotations

import json
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Mapping

from jasper.active_speaker.crossover.alignment_evidence import commissioning_alignment, round_alignment
from jasper.active_speaker.diagnosis.view_catalog import ARTIFACT_BY_VIEW, PACKET_FAMILIES
from jasper.active_speaker.drivers.branch_fit import CloudFitTerms
from jasper.active_speaker.drivers.fit import unavailable_fit
from jasper.active_speaker.drivers.round_fit import design_clouds, speaker_fit
from jasper.active_speaker.plan.programs import PURPOSE_REAR, PURPOSE_SPEAKER, run_purpose
from jasper.active_speaker.refusals import exception_detail
from jasper.active_speaker.rounds.evidence.document import EVIDENCE_KEY, build_round_evidence
from jasper.active_speaker.rounds.evidence.readers import fingerprinted
from jasper.active_speaker.rounds.verdicts import round_verdicts
from jasper.active_speaker.takes.curves import OWN_WINDOW, gate_fields, take_curve
from jasper.active_speaker.takes.manifest import view_sets
from jasper.active_speaker.takes.round_inputs import (
    PACKET_FILENAME, PICTURE_FILENAME, ROUND_INPUT_ERRORS, ROUND_PACKET_SCHEMA, RoundInputs, SetTakes,
    prescription_sources, round_inputs, with_records,
)
from jasper.active_speaker.tune.applied import applied_layer_names
from jasper.active_speaker.tune.applied_identity import applied_identity, layer_fingerprints
from jasper.active_speaker.tune.applied_record import candidate_layer_fingerprints
from jasper.active_speaker.tune.bank import CandidateBankRefusal, find_banked_candidate
from jasper.active_speaker.tune.base import declared_layer_fingerprints
from jasper.audio_measurement.charts.frequency_view import FREQUENCY_VIEW_FILENAME
from jasper.audio_measurement.charts.plot import prepare_plot_curve
from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable
from jasper.audio_measurement.program_analysis.model import TIMING_MEASURED, TIMING_NEEDS_MEASUREMENT
from jasper.audio_measurement.program_analysis.timing_verification import timing_next_action
from jasper.audio_measurement.response.series_stats import series_stats
from jasper.platform.atomic_io import atomic_write_json

if TYPE_CHECKING:
    from jasper.active_speaker.rounds.bank import BankedRound


def banked_evidence(inputs: RoundInputs) -> dict[str, Any]:
    """The evidence a bank stores in ``packet.json``, built once from the round's
    inputs (ADR-0371). A failed build stores ``evidence: None``, which readers
    refuse (ADR-0383)."""
    try:
        evidence = build_round_evidence(inputs)
    except (*ROUND_INPUT_ERRORS, EvidenceUnavailable):
        return {"packet_fingerprint": None, EVIDENCE_KEY: None}
    return {"packet_fingerprint": evidence.get("packet_fingerprint"), EVIDENCE_KEY: fingerprinted(evidence)}


def _refusal_code(exc: Exception, fallback: str) -> str:
    return getattr(exc, "reason", None) or getattr(exc, "code", None) or fallback


def _fits(inputs: RoundInputs, manifest: Mapping[str, Any], sources: Mapping[str, Any],
          clouds: Mapping[str, CloudFitTerms],
          refused: Mapping[str, EvidenceUnavailable] = MappingProxyType({})) -> list[dict[str, Any]]:
    """Each selected driver take's fit; a take in a set whose design cloud
    ``refused`` names fits nothing, in any of its sets, and carries that code."""
    unclouded = {take["take_id"]: refused[group["set_id"]] for group in manifest.get("sets", ())
                 if group["set_id"] in refused for take in group["takes"]}
    computed: dict[str, Any] = {}
    fits = []
    for group in manifest.get("sets", ()):
        set_role = group["capture_basis"].get("role")
        if set_role in (None, "summed"):
            continue
        for take in group["takes"]:
            if not take["selected"] or take.get("gating_applied") is False:
                continue
            take_id = take["take_id"]
            if take_id in unclouded:
                computed[take_id] = {set_role: {"fit": unavailable_fit(set_role, unclouded[take_id].reason)}}
            elif take_id not in computed or set_role not in computed[take_id]:
                try:
                    result = speaker_fit(inputs, manifest, group["set_id"], take_id,
                                         clouds_by_set=clouds, sources=sources)
                    computed[take_id] = {role: {**proposal, "trim_decision": result["trim_decision"]}
                                         for role, proposal in result["linearization"].items()}
                except ROUND_INPUT_ERRORS + (EvidenceUnavailable,) as exc:
                    computed[take_id] = {set_role: {"fit": unavailable_fit(
                        set_role, _refusal_code(exc, exception_detail(exc)))}}
            for role, proposal in computed[take_id].items():
                if role != set_role:
                    continue
                fit = proposal["fit"]
                trims = (proposal.get("trim_decision") or {}).get("committed_db", {})
                fits.append({"set_id": group["set_id"], "take_id": take_id, "pose": take["pose"], "role": role,
                             "resolved_trim_db": trims,
                             **{key: proposal.get(key) for key in ("boost_evidence", "per_filter_boost_cap_db", "composed_boost_cap_db", "handover_level_shift_db")},
                             **{key: fit.get(key) for key in ("mic_tier", "budget", "filters", "residual_rms_db",
                                                            "residual_max_db", "fit_band_hz", "reason_summary", "position_spread_db", "class_prior_hz")}})
    return fits


def _packet_takes(group: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A set's takes as the packet carries them, each read with its record; only a kept
    take's curve is read, for its gate. A fault is the verdict's, else the capture's incident (ADR-0395)."""
    role = SetTakes.from_row(group).role
    return [{**{key: take.get(key) for key in ("take_id", "pose", "selected", "cleared_layers")}, "role": role,
             "alignment": (take.get("level") or {}).get("alignment"), "screens": verdict.get("screens", []),
             "fault": verdict.get("fault") or take.get("incident") or None,
             **({"record": take["record"]} if "record" in take else {}),
             **gate_fields(take_curve(take, role, OWN_WINDOW) if take["selected"] else None)}
            for take in group["takes"] for verdict in [take.get("verdict") or {}]]


def _set_layers(group: Mapping[str, Any], profile: Mapping[str, Any], root: Path) -> dict[str, Any]:
    """A view set's ``layer_fingerprints``: for the run's base, the applied tune's, else the declared tune's
    (ADR-0465); else those an apply of its candidate would record. A candidate set the bank cannot read
    against an applied tune names none (ADR-0437)."""
    if group.get("base"):
        return {"layer_fingerprints": layer_fingerprints(profile) if profile else declared_layer_fingerprints()}
    try:
        candidate = find_banked_candidate(group["capture_basis"]["candidate_id"], root=root).candidate
        return {"layer_fingerprints": candidate_layer_fingerprints(candidate, profile["recomposition_snapshot"])}
    except (CandidateBankRefusal, *ROUND_INPUT_ERRORS):
        return {}


def write_round_packet(target: Path, manifest_path: str | None, views: list[dict[str, Any]]) -> dict[str, Any]:
    inputs = round_inputs(target)
    # A record that cannot be read is disclosed, never the reason a round is not banked.
    manifest = with_records(inputs.session_dir, json.loads(Path(manifest_path).read_text()),
                            disclose=True, every_take=True) if manifest_path else {}
    purpose = run_purpose(manifest.get("preset"))
    series: list[dict[str, Any]] = []
    artifacts: dict[str, Any] = {"frequency_png": None, "frequency_view": None,
                               **{f"{family}_views": [] for family in PACKET_FAMILIES}, "manifest": manifest_path}
    view_path = target / FREQUENCY_VIEW_FILENAME
    try:
        if view_path.is_file():
            view = json.loads(view_path.read_text())
            rows: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = [(g, t) for g in manifest.get("sets", ()) for t in g["takes"]]
            for run_doc in view["runs"]:
                for curve in run_doc["series"]:
                    plot = curve.get("plot") or prepare_plot_curve(curve, run_doc.get("metadata"))
                    curve["plot"] = plot
                    group, take = next(((g, t) for g, t in rows if t["take_id"] == curve.get("take_id")
                                        and (not curve.get("set_id") or g["set_id"] == curve["set_id"])), ({}, {}))
                    gates = gate_fields(curve)
                    series.append({"set_id": curve.get("set_id", group.get("set_id")), "take_id": curve.get("take_id"),
                                   "selected": bool(curve.get("selected")),
                                   "candidate_id": curve.get("candidate_id") or group.get("capture_basis", {}).get("candidate_id"),
                                   "pose": take.get("pose", curve.get("position")), "role": curve.get("role"),
                                   "window": curve["window"],
                                   **gates, "stats": series_stats(curve, plot, gates["trusted_floor_hz"])})
            atomic_write_json(view_path, view)
            artifacts["frequency_view"] = str(view_path)
    except ROUND_INPUT_ERRORS + (ImportError, EvidenceUnavailable):
        pass
    if (target / PICTURE_FILENAME).is_file():
        artifacts["frequency_png"] = str(target / PICTURE_FILENAME)
    analysis: dict[str, list[dict[str, Any]]] = {family: [] for family in PACKET_FAMILIES}
    for row in views:
        if (spec := ARTIFACT_BY_VIEW.get(row["view"])) is None or spec.packet is None:
            continue
        artifacts[f"{spec.packet}_views"].append({key: row[key] for key in ("view", "set_id", "out", "status", "reason") if key in row})
        if row["view"] == spec.packet and row["status"] == "written" and row.get("out"):
            try:
                document = json.loads(Path(row["out"]).read_text())
            except (OSError, ValueError):
                continue
            if row["view"] == "room":
                document.pop("limits", None)
            analysis[spec.packet].append({**document, "out": row["out"],
                                     "set_id": row.get("set_id") or view_sets(manifest)[0]["set_id"]})
    try:
        sources = prescription_sources(inputs)
    except ROUND_INPUT_ERRORS:
        sources = {}
    profile = sources.get("applied_profile") or {}
    sets = view_sets(manifest)
    stored = banked_evidence(inputs)
    refused: dict[str, EvidenceUnavailable] = {}
    clouds = design_clouds(manifest, refused=refused)
    alignments, alignment_verdict = round_alignment(
        {**manifest, "round_id": target.name}, sources,
    ) if purpose == PURPOSE_SPEAKER else ([], None)
    axis = commissioning_alignment(alignments) or {}
    packet = {"schema": ROUND_PACKET_SCHEMA, "round_id": target.name, "run_id": manifest.get("run_id"),
              "result": manifest.get("status"), "reason": manifest.get("reason"),
              "preset": manifest.get("preset"), "layout": manifest.get("layout"), "level": manifest.get("level"),
              "applied": {**(applied_identity(profile) or {}), "layers": applied_layer_names(profile)},
              "sets": [{"set_id": g["set_id"], "candidate_id": g["capture_basis"].get("candidate_id"), "base": g.get("base", False),
                        "takes": _packet_takes(g), **(_set_layers(g, profile, target.parent) if g in sets else {})}
                       for g in manifest.get("sets", ())], "series": series,
              # A fit is gated speaker evidence; a rear take is measured ungated
              # below the gate's trusted floor and proposes no driver filters.
              "fits": [] if purpose == PURPOSE_REAR else _fits(inputs, manifest, sources, clouds, refused),
              **analysis,
              "alignment": alignments, "alignment_verdict": alignment_verdict,
              "next_action": timing_next_action(alignment_verdict or {},
                  measured=axis.get("timing_verdict") == TIMING_MEASURED,
                  needs_measurement=axis.get("timing_verdict") == TIMING_NEEDS_MEASUREMENT, needs=axis.get("timing_needs")),
              **stored, "artifacts": artifacts}
    if packet["fits"] or purpose == PURPOSE_SPEAKER:
        packet["verdicts"] = round_verdicts(packet, manifest=manifest, clouds=clouds, sources=sources)
    atomic_write_json(target / PACKET_FILENAME, packet)
    return packet


def wait_answer(banked: BankedRound, result: Mapping[str, Any], *, verbose: bool) -> dict[str, Any]:
    packet_path = banked.path / PACKET_FILENAME
    packet = json.loads(packet_path.read_text()) if packet_path.is_file() else {}
    return {"result": result.get("result") or packet.get("result"),
            "reason": result.get("reason") or packet.get("reason") or result.get("code"),
            "preset": packet.get("preset"), "round_dir": str(banked.path),
            "packet": str(banked.path / PACKET_FILENAME),
            "picture": str(banked.path / PICTURE_FILENAME) if (banked.path / PICTURE_FILENAME).is_file() else None,
            **({"views": banked.provenance.get("views", [])} if verbose else {})}
