# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Where tuning stands on this speaker, read from its records, and the calls to make next (ADR-0460 §10).

Plain data: it prints nothing and parses nothing. ``jts-tune status`` prints it.
"""
from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable, evidence_code, unavailable
from jasper.audio_measurement.household_mic import (
    household_mic_path, household_sensitivity, read_household_mic, resolved_household_mic,
)
from jasper.audio_measurement.measurement_geometry import DECLARED_GEOMETRY_UNREADABLE, load_declared_geometry
from jasper.output.topology_store import load_output_topology
from jasper.identity.reader import CROSSOVER_PAGE_PATH, SPEAKER_SETUP_PAGE_PATH, read_identity, speaker_url

from .applied_identity import applied_identity
from .bundles import list_bundles, sessions_dir, started_at_s
from .baseline_profile import (
    applied_layer_names, applied_layers, applied_previous, load_applied_baseline_profile_state,
    load_baseline_profile_state,
)
from ._common import MeasurementGraphRefused
from .candidate_bank import BankedCandidate, banked_candidates
from .candidate_parts import declared_layer_fingerprints, tuning_base
from .commissioning_coordinator import next_program_action, programs_for_topology
from .crossover_declaration import preset_crossover_geometry
from .crossover_v2.conductor_context import published_driver_caps
from .crossover_v2.refusal_copy import (
    NEXT_CALLS, REASON_MEASURE_SPL_CALIBRATION_REQUIRED, REASON_SAVED_TUNE_UNAVAILABLE, SAVE_STARTING_TUNE, SETUP_CALLS,
)
from .crossover_v2.round_inputs import (
    CrossoverEvidencePacketError, RoundInputs, banked_round_of, latest_banked_rounds, recent_round_sessions,
    round_inputs,
)
from .design_draft import ActiveSpeakerDesignDraftError, load_design_draft
from .driver_safety import driver_passbands_from_safety_profile
from .measurement_programs import IN_ROOM_OPTIONS, PURPOSE_BASS, PURPOSE_REAR, PURPOSE_ROOM, first_plan
from .output_contract import classify_output_contract, topology_rear_cabinets
from .rear_recipe import REAR_BASIS_STALE, rear_basis_changes
from .round_bank import RoundBankError, list_rounds, resolve_round
from .session_volume_plan import MAX_WALL_CLOCK_CEILING_S
from .tuning_calls import FIT_REAR, program_call, tune_call
from .tuning_notes import read_notes

#: The most calls ``next`` names, most useful first, unless more rounds wait: three waiting rounds and a setup call.
MAX_NEXT = 4
#: The most banked tunes the short answer names; ``--detail`` lists every one.
MAX_BASES = 3
#: The last notes the short answer quotes, and ``--detail``'s.
NOTES_SHOWN, NOTES_SHOWN_DETAIL = 3, 20


def _call(*words: str, why: str) -> dict[str, str]:
    """A ``jts-tune`` call as the speaker runs it, and why to make it."""
    return {"call": tune_call(*words, installed=True), "why": why}


def read_round(round_dir: Path) -> tuple[RoundInputs | None, dict[str, Any] | None, dict[str, Any] | None]:
    """A round's inputs, its packet, and why the packet did not build, as a gap (#5928 TB2)."""
    from .crossover_v2.evidence_packet import round_evidence  # lazy: import cost

    inputs = None
    try:
        inputs = round_inputs(round_dir)
        return inputs, round_evidence(inputs), None
    except (CrossoverEvidencePacketError, OSError) as exc:
        return inputs, None, unavailable(evidence_code(exc), str(exc))
    except EvidenceUnavailable as exc:
        return inputs, None, unavailable(exc.reason, exc.detail)


def _recent(session_dir: Path | None) -> tuple[list[Path], dict[str, Any] | None]:
    """The recent round bundles beside ``session_dir`` (this box's by default), or why they cannot be read."""
    try:
        return recent_round_sessions(session_dir), None
    except (CrossoverEvidencePacketError, OSError) as exc:
        return [], unavailable(evidence_code(exc), str(exc))


def _setup(*, detail: bool) -> tuple[dict[str, Any], list[dict[str, str]], list[dict[str, str]]]:
    """The microphone's calibration and the declared geometry a run needs, read through the owners ``jts-tune
    setup`` writes through; and the setup calls for a microphone and for a geometry that is missing, each with what
    the person must give first. A geometry with no height or no distance bounds no gate, so it is ``none``: the
    cabinet's sizes alone do not place the microphone."""
    found = resolved_household_mic()
    household = found[0] if found else read_household_mic(path=household_mic_path())
    # The run's preflight refuses without it (measure_spl_calibration_required): the same owner reads it here.
    sensitivity = found is not None and household_sensitivity() is not None
    missing = (["mic_calibration_unresolvable" if household else "mic_calibration_none_registered"] if not found
               else [] if sensitivity else [REASON_MEASURE_SPL_CALIBRATION_REQUIRED])
    try:
        geometry = load_declared_geometry()
        declared = "none" if geometry is None or geometry.first_bounce_s() is None else "declared"
    except (OSError, ValueError, KeyError, TypeError):
        geometry, declared = None, "unreadable"
    unplaced = [code for state, code in (("unreadable", DECLARED_GEOMETRY_UNREADABLE),
                                         ("none", "declared_geometry_absent")) if state == declared]
    setup: dict[str, Any] = {
        "mic": None if household is None else {"model": household.model_key, "calibrated": found is not None,
                                               "sensitivity": sensitivity},
        "geometry": declared,
    }
    if detail:
        setup.update(mic_record=household.to_dict() if household else None,
                     calibration=found[1].public_metadata() if found else None,
                     geometry_facts=geometry.facts() if geometry else None)
    mic_calls, geometry_calls = ([{
        "call": program_call(*SETUP_CALLS[code].words, installed=True), "why": SETUP_CALLS[code].why,
        **({"person": person} if (person := SETUP_CALLS[code].person) else {})} for code in codes]
        for codes in (missing, unplaced))
    return setup, mic_calls, geometry_calls


def _block(packet: dict[str, Any] | None, name: str) -> dict[str, Any]:
    """One of the packet's own blocks, or an empty one when there is no packet."""
    block = (packet or {}).get(name)
    return block if isinstance(block, dict) else {}


def _gap(block: dict[str, Any], packet_gap: dict[str, Any] | None) -> dict[str, Any]:
    """Why a section has nothing to report, as the one gap shape (#5928 TB2), from whichever layer knows.

    The packet builder's failure wins when there is one; below that, the block's own ``absence`` code and
    detail, passed through untranslated. A block that names no code was never supplied.
    """
    if packet_gap:
        return dict(packet_gap)
    return unavailable(str(block.get("reason") or "source_absent"), block.get("detail"))


def _declared_section(passbands: dict[str, tuple[float, float]], packet: dict[str, Any] | None,
                      packet_gap: dict[str, Any] | None) -> dict[str, Any]:
    """What this speaker says its drivers are, through the per-driver gate's reader (``passbands``), which bounds
    a per-driver prescription: asking it here asks the question the door will."""
    roles = sorted(passbands)
    gap = {} if passbands else _gap(_block(packet, "drivers"), packet_gap)
    return {
        **(gap or {"status": "available"}),
        "roles": roles,
        "passbands_hz": {role: [lo, hi] for role, (lo, hi) in sorted(passbands.items())},
    }


def _candidate_records(tunes: list[BankedCandidate]) -> list[dict[str, Any]]:
    """The verified banked tunes, each with its corner and alignment."""
    records: list[dict[str, Any]] = []
    for banked in tunes:
        candidate = banked.candidate
        minted = preset_crossover_geometry(candidate.source_preset)
        corner: dict[str, Any] | None = None
        if minted is not None:
            roles, geometry = minted
            corner = {"between_roles": list(roles), "fc_hz": geometry.fc_hz, "filter_type": geometry.filter_type,
                      "slope_db_per_octave": geometry.slope_db_per_octave}
        alignment = candidate.alignment
        records.append({
            "fingerprint": banked.fingerprint,
            "measurement_status": candidate.analysis.get("measurement_status", "not_reported"),
            "bundle_session_id": banked.bundle_session_id,
            "capture_session_id": banked.capture_session_id,
            "corner": corner,
            "alignment": {"polarity": alignment.polarity, "delay_us": alignment.delay_us,
                          "delay_role": alignment.delay_role},
        })
    return records


def _banked_section(verdicts: tuple[Any, ...] | None, views: dict[str, Any], packet: dict[str, Any] | None,
                    packet_gap: dict[str, Any] | None) -> dict[str, Any]:
    """The round, its classified features (``verdicts``, from the classification view filed beside it among the
    derived ``views``) and its walk (the ACCEPTED lateral takes)."""
    classification = {
        **({"status": "available"} if verdicts else _gap(_block(views, "feature_classification"), packet_gap)),
        "n_verdicts": len(verdicts) if verdicts else 0,
    }
    lateral = _block(packet, "lateral_poses")
    walk: dict[str, Any] = {
        **({"status": "available"} if lateral.get("status") == "available" else _gap(lateral, packet_gap)),
        "n_takes": lateral.get("n_takes") or 0,
        "angles_deg": list(lateral.get("angles_deg") or []),
        "elevations_deg": list(lateral.get("elevations_deg") or []),
    }
    session = _block(packet, "session")
    return {
        **({"status": "available"} if session else _gap(session, packet_gap)),
        "bundle_session_id": session.get("bundle_session_id"),
        "classification": classification,
        "walk": walk,
    }


def _incumbent_record(value: Any, packet_gap: dict[str, Any] | None) -> dict[str, Any]:
    """The packet's applied incumbent, classified.

    An empty list is ``available`` with zero filters: "the profile applied an empty correction" and "no
    profile was readable" are the two facts a prescription author most needs kept apart, because a
    prescription is a TOTAL.
    """
    if isinstance(value, list):
        return {"status": "available", "n_filters": len(value)}
    return _gap(value if isinstance(value, dict) else {}, packet_gap)


def round_sections(packet: dict[str, Any] | None, packet_gap: dict[str, Any] | None) -> dict[str, Any]:
    """A round's packet as the three sections a prescription author reads: declared, banked and applied."""
    from .crossover_v2.evidence_packet import (  # lazy: import cost
        DERIVED_VIEWS, packet_driver_passbands_hz, packet_feature_classifications,
    )

    incumbent = _block(packet, "incumbent").get("from_applied_profile")
    return {"declared": _declared_section(packet_driver_passbands_hz(packet), packet, packet_gap),
            "banked": _banked_section(packet_feature_classifications(packet), _block(packet, DERIVED_VIEWS), packet,
                                      packet_gap),
            "applied": {"from_applied_profile": _incumbent_record(incumbent, packet_gap)}}


def _declared_drivers(*, detail: bool) -> dict[str, Any]:
    """Each declared driver output's role, its role's band and its program-path cap from today's
    declaration, with ``detail`` the cap's source (ADR-0382); or the code refusing that declaration."""
    try:
        profile = load_design_draft().get("driver_safety_profile") or {}
    except ValueError as exc:  # /sound/speaker/ opens a refused declaration and names its fix
        return {"drivers": {}, "error": getattr(exc, "code", ActiveSpeakerDesignDraftError.code)}
    targets = profile.get("targets") or []
    caps = published_driver_caps(profile, {target["target_id"]: target["target_fingerprint"] for target in targets})
    bands = driver_passbands_from_safety_profile(profile)
    drivers = {}
    for target in targets:
        cap = caps.get(target["target_id"]) or {}
        cap_dbfs = cap.get("cap_dbfs")
        drivers[target["target_id"]] = {
            "role": target["role"], "band_hz": list(bands[target["role"]]) if target["role"] in bands else None,
            "cap_dbfs": round(cap_dbfs, 1) if isinstance(cap_dbfs, float) and not detail else cap_dbfs,
            **({"cap_source": cap.get("cap_source")} if detail else {}),
        }
    return {"drivers": drivers}


def _base(profile: Mapping[str, Any] | None) -> tuple[dict[str, Any], list[BankedCandidate], dict[str, Any] | None]:
    """The base a call with no ``--base`` uses, its ``id`` and ``source`` (ADR-0465), or why it cannot be made
    and the page where the person makes it; the banked tunes that load, newest first; and why the bank could not
    be read."""
    try:
        banked, _, source = tuning_base(bank=False)
        # An applied base is ``tune``.
        base: dict[str, Any] = {"source": source, **({"id": banked.fingerprint} if source == "declared" else {})}
    except MeasurementGraphRefused as exc:
        # An applied tune that does not load is left by ``apply --reset all`` when the declared tune can be made,
        # else on the page.
        stranded = exc.code == REASON_SAVED_TUNE_UNAVAILABLE
        base = {"source": "declared" if profile is None else "applied",
                "reason": exc.code if stranded else getattr(exc.__cause__, "code", None) or exc.code,
                **({} if stranded and declared_layer_fingerprints()
                   else {"person_saves_tune_at": speaker_url(SPEAKER_SETUP_PAGE_PATH)})}
    try:
        tunes = banked_candidates()
    except OSError as exc:
        error = unavailable(evidence_code(exc), str(exc))
        return {**base, "banked": [], "n_banked": None, "error": error["reason"]}, [], error
    base.update(banked=[tune.fingerprint for tune in tunes[:MAX_BASES]], n_banked=len(tunes))
    return base, tunes, None


def rear_basis_stale(document: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The advisory that the applied rear ``document`` no longer fits today's declared cabinet, or ``None``.

    Disclosure only (ADR-0101, ADR-0461): ``fit rear`` computes the document again with no microphone. A
    declaration that cannot be read is reported by its own owner, not here."""
    if not document:
        return None
    try:
        geometry, topology = load_declared_geometry(), load_output_topology()
    except (OSError, ValueError, KeyError, TypeError):
        return None
    changed = rear_basis_changes(document, geometry, len(topology_rear_cabinets(topology)) or None)
    return {"code": REAR_BASIS_STALE, "changed": changed,
            "call": tune_call(*FIT_REAR[0], installed=True)} if changed else None


def _needs_round(program: str, why: str) -> dict[str, str]:
    """The call that starts a program's next round."""
    return _call("plan", "--program", program, why=why)


class _Speaker:
    """The speaker's records, read once per answer."""

    def __init__(self) -> None:
        self.profile = load_applied_baseline_profile_state()
        self.previous = applied_previous(load_baseline_profile_state())
        identity = applied_identity(self.profile) or {"layer_fingerprints": declared_layer_fingerprints()}
        topology = load_output_topology()
        self.programs = programs_for_topology(topology)
        self.topology = classify_output_contract(topology).classification
        self.rounds = latest_banked_rounds(identity, programs=self.programs, include_stale=True)
        self.action = next_program_action(self.profile, self.rounds, programs=self.programs)
        self.layers = applied_layers(self.profile)
        self.base, self.tunes, self.bank_error = _base(self.profile)

    def stages(self, now: float) -> dict[str, Any]:
        stages: dict[str, Any] = {}
        for name in self.programs:
            row = self.rounds.get(name)
            stage: dict[str, Any] = {"applied": self.layers.get(name, False)}
            if row is not None:
                stage.update(round=row["round_id"], age_h=round((now - row["banked_at"]) / 3600),
                             result=row["status"], stale=row["stale"],
                             **({"stale_by": row["stale_by"]} if row["stale_by"] else {}),
                             **({"set": row["set_id"]} if row.get("set_id") else {}))
            stages[name] = stage
        return stages

    def _waiting(self) -> dict[str, str]:
        """Each stage whose current round waits for its document, in tuning order, by its round id: a round the
        stage can design on (an in-room round names its set) under a layer not yet applied, and the round
        :func:`next_program_action` names."""
        waiting = {name: row["round_id"] for name in self.programs if name not in IN_ROOM_OPTIONS
                   and (row := self.rounds.get(name)) and not self.layers.get(name)
                   and (row.get("set_id") if name == PURPOSE_ROOM else not row["stale"])}
        if round_dir := self.action.get("round_dir"):
            waiting.setdefault(str(self.action.get("program") or PURPOSE_BASS), Path(round_dir).name)
        return waiting

    def next(self, mic: list[dict[str, str]], geometry: list[dict[str, str]]) -> list[dict[str, str]]:
        """The one producer of status's ``next`` calls: a ``facts`` call for each round that waits for its
        document, then the ``mic`` and ``geometry`` setup calls a run needs, then the call
        :func:`next_program_action` leads to, each spelled as the speaker runs it. For an empty rear stage that call
        is ``fit rear``, which needs the geometry and no microphone. With no base, the first call says how one comes
        to exist. Bass is designed on the room's round, so the room row names it too while that round is bass's and
        bass is not applied."""
        bass = (self.rounds.get(PURPOSE_BASS) or {}).get("round_id") if not self.layers.get(PURPOSE_BASS) else None
        calls = [_call("facts", "--round", round_id, *(("--stage", name) if name in IN_ROOM_OPTIONS else ()),
                       why=f"design the {name} layer{' and the bass stage' if name == PURPOSE_ROOM and round_id == bass else ''}"
                           " on this current round: its measured facts")
                 for name, round_id in self._waiting().items()]
        action = self.action
        program = str(action.get("program"))
        setup = [*mic, *geometry]
        if action["reason_code"] == "complete":
            tail = [_call("status", "--rounds", why="every program is applied: the banked rounds")]
        elif action.get("round_dir"):
            tail = []
        elif program == PURPOSE_REAR:
            setup, tail = geometry, [_call(*FIT_REAR[0], why=FIT_REAR[1]), *mic]
        else:
            plan = first_plan(program)
            tail = [_needs_round(program, f"{program} needs a new round ({action['reason_code']}); its first "
                                          f"run is {plan.preset} at {plan.layout}")]
        if self.base.get("person_saves_tune_at") and (first := calls or tail):
            first[0] = {**first[0], "person": SAVE_STARTING_TUNE}
        if self.base.get("reason") == REASON_SAVED_TUNE_UNAVAILABLE and not self.base.get("person_saves_tune_at"):
            words, why = NEXT_CALLS[REASON_SAVED_TUNE_UNAVAILABLE]
            calls.insert(0, {"call": program_call(*words, installed=True), "why": why})
        # A waiting round is the work at hand and is never cut; setup calls are for the next run.
        return [*calls, *setup, *tail][:MAX_NEXT]


def speaker_status(*, detail: bool = False) -> dict[str, Any]:
    """Where tuning stands with no round named: the short answer, or with ``detail`` the long one."""
    speaker = _Speaker()
    identity = read_identity()
    bundles, context_error = _recent(None)
    context_error = context_error or speaker.bank_error
    setup, mic, geometry = _setup(detail=detail)
    now = time.time()
    # A run lives in the daemon; a bundle still open on disk is a live run or one a restart cut, until no run could
    # still be held open.
    newest = next(iter(list_bundles(sessions_dir(), limit=1)), {})
    run = ({"open": newest.get("session_id"), "started_at": newest.get("started_at")}
           if newest.get("state") == "open"
           and now - started_at_s(newest) <= MAX_WALL_CLOCK_CEILING_S else None)
    wait = [_call("wait", "--timeout", "0", why="a run is open: tells a live run from one a restart cut")] if run else []
    rear = rear_basis_stale(((speaker.profile or {}).get("recomposition_snapshot") or {}).get("rear_calibration"))
    refit = [{"call": rear["call"], "why": "the declared cabinet changed since the rear was fitted; no microphone"}] \
        if rear else []
    answer: dict[str, Any] = {
        "speaker": {"name": identity.name, "hostname": identity.hostname, "topology": speaker.topology,
                    "programs": list(speaker.programs)},
        "stages": speaker.stages(now),
        "tune": None if speaker.profile is None else {
            "id": (applied_identity(speaker.profile) or {}).get("candidate"),
            "applied_at": (applied_identity(speaker.profile) or {}).get("applied_at"),
            "layers": [name for name, on in applied_layer_names(speaker.profile).items() if on],
            **({"rear_basis_stale": rear} if rear else {}),
            **({"previous": {"tune": str(speaker.previous["tune"])[:12], "at": speaker.previous.get("at")}}
               if speaker.previous else {})},
        "base": speaker.base,
        "declared": _declared_drivers(detail=detail),
        "setup": setup,
        **({"context_error": context_error} if context_error else {}),
        **({"run": run} if run else {}),
        "notes": read_notes(NOTES_SHOWN_DETAIL if detail else NOTES_SHOWN),
        "next": [*wait, *refit, *speaker.next(mic, geometry)][:MAX_NEXT],
    }
    if not detail:
        return answer
    action = speaker.action
    return {
        **answer,
        "speaker": {**answer["speaker"], "crossover_url": speaker_url(CROSSOVER_PAGE_PATH),
                    "declaration_url": speaker_url(SPEAKER_SETUP_PAGE_PATH)},
        "base": {**speaker.base, "banked": [tune.fingerprint for tune in speaker.tunes]},
        "banked_tunes": _candidate_records(speaker.tunes),
        "recent_rounds": [{"path": str(banked_round_of(bundle) or bundle), "bundle_session_dir": str(bundle)}
                          for bundle in bundles],
        "context_error": context_error,
        "next_program": {"program": None if action["reason_code"] == "complete" else action["program"],
                         "reason_code": action["reason_code"]},
    }


def round_status(round_dir: Path, *, detail: bool = False) -> tuple[RoundInputs | None, dict[str, Any]]:
    """Where one round stands as evidence for a document: its packet as three sections, whether its contracts
    are current, and the calls that read it; with ``detail`` its contracts too."""
    from .crossover_v2.evidence_packet import contract_currency  # lazy: import cost

    inputs, packet, packet_gap = read_round(round_dir)
    round_id = round_dir.name
    try:
        # A call names the round by its id where the id finds it, else by its path.
        ref = round_id if resolve_round(round_id).resolve() == round_dir.resolve() else str(round_dir)
    except RoundBankError:
        ref = str(round_dir)
    context_error = None
    try:
        currency = contract_currency(inputs) if inputs is not None else None
    except (CrossoverEvidencePacketError, OSError) as exc:
        currency, context_error = None, unavailable(evidence_code(exc), str(exc))
    answer: dict[str, Any] = {
        "round": round_id,
        "packet_fingerprint": (packet or {}).get("packet_fingerprint"),
        "contract_current": (currency or {}).get("contract_current"),
        **round_sections(packet, packet_gap),
        "context_error": packet_gap or context_error,
        # Nothing that would fail for the reason already reported: both read the evidence this could not.
        "next": [] if packet_gap else [
            _call("view", "--round", ref, why="what you can ask about this round"),
            _call("schema", "--round", ref, why="what a document may write, its bounds on this round"),
        ],
    }
    if detail:
        answer.update(contracts=(packet or {}).get("contracts"), packet_contracts=currency,
                      selected_round=str(round_dir))
    return inputs, answer


def round_rows(*, program: str | None, limit: int) -> dict[str, Any]:
    """The banked rounds, newest first, one short row each; whether more exist than ``limit``; and the call
    that reads the newest."""
    applied = (applied_identity(load_applied_baseline_profile_state()) or {}).get("candidate")
    rows = list_rounds(program=program, limit=limit + 1)
    now = time.time()
    shown = [{
        "round": row["round_id"], "preset": row["preset"], "layout": row["layout"],
        "age_h": round((now - row["banked_at"]) / 3600) if row["banked_at"] is not None else None,
        "result": row["result"],
        "measured_applied_tune": applied is not None and (row["applied_identity"] or {}).get("candidate") == applied,
    } for row in rows[:limit]]
    return {"rounds": shown, "truncated": len(rows) > limit,
            "next": [_call("status", "--round", shown[0]["round"], why="the newest round's evidence")] if shown else []}
