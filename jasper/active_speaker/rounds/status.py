# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Where tuning stands on this speaker, read from its records, and the calls to make next (ADR-0460 §10)."""
from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from jasper.active_speaker.capture.session_volume import MAX_WALL_CLOCK_CEILING_S
from jasper.active_speaker.declaration.crossover import preset_crossover_geometry
from jasper.active_speaker.declaration.draft import ActiveSpeakerDesignDraftError, load_design_draft
from jasper.active_speaker.declaration.driver_fields import MeasurementGraphRefused
from jasper.active_speaker.declaration.driver_safety import driver_passbands_from_safety_profile
from jasper.active_speaker.graph.output_contract import (
    CONTRACT_UNCONFIGURED, classify_output_contract, topology_rear_cabinets,
)
from jasper.active_speaker.plan.programs import (
    IN_ROOM_OPTIONS, PURPOSE_BASS, PURPOSE_REAR, PURPOSE_ROOM, PURPOSE_SPEAKER, first_plan, plays_untuned, programs_for_topology,
)
from jasper.active_speaker.plan.speaker_inputs import published_driver_caps
from jasper.active_speaker.refusals import (
    CABINET_WHY, GATE_WHY, NEXT_CALLS, REASON_MEASURE_SPL_CALIBRATION_REQUIRED, REASON_SAVED_TUNE_UNAVAILABLE,
    SAVE_STARTING_TUNE, SETUP_CALLS, geometry_set,
)
from jasper.active_speaker.rounds.bank import RoundBankError, list_rounds, resolve_round
from jasper.active_speaker.rounds.evidence.readers import (
    DERIVED_VIEWS, packet_driver_passbands_hz, packet_feature_classifications,
)
from jasper.active_speaker.rounds.setup_steps import next_program_action
from jasper.active_speaker.state_paths import sessions_dir
from jasper.active_speaker.takes.bundle import list_bundles, started_at_s
from jasper.active_speaker.takes.round_inputs import (
    PACKET_FILENAME, CrossoverEvidencePacketError, RoundInputs, banked_packet, banked_round_of, banked_rounds,
    latest_banked_rounds, recent_round_sessions, round_inputs,
)
from jasper.active_speaker.tune.applied import (
    applied_layer_names, applied_layers, applied_previous, load_applied_baseline_profile_state,
    load_baseline_profile_state, playing_profile,
)
from jasper.active_speaker.tune.applied_identity import applied_identity
from jasper.active_speaker.tune.bank import BankedCandidate, banked_candidates
from jasper.active_speaker.tune.base import (
    declared_layer_fingerprints, declared_tune_is_ready, is_for_this_speaker, tuning_base,
)
from jasper.active_speaker.tune.notes import read_notes
from jasper.active_speaker.tune.rear_recipe import DECLARED_INPUTS, REAR_BASIS_STALE, rear_basis_changes
from jasper.active_speaker.tuning_calls import FIT_REAR, program_call, tune_call
from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable, evidence_code, unavailable
from jasper.audio_measurement.geometry.rig import GATE_FIELDS, load_declared_geometry
from jasper.audio_measurement.mic.household import (
    household_mic_path, household_sensitivity, read_household_mic, resolved_household_mic,
)
from jasper.identity.reader import CROSSOVER_PAGE_PATH, SPEAKER_SETUP_PAGE_PATH, read_identity, speaker_url
from jasper.output.topology_store import load_output_topology
from jasper.platform.atomic_io import read_json_mapping
from jasper.platform.json_fields import parse_utc_iso

#: The most calls ``next`` names, most useful first, unless more rounds wait: three waiting rounds and a setup call.
MAX_NEXT = 4
#: The most banked tunes the short answer names; ``--detail`` lists every one.
MAX_BASES = 3
#: The last notes the short answer quotes, and ``--detail``'s.
NOTES_SHOWN, NOTES_SHOWN_DETAIL = 3, 20


def _call(*words: str, why: str) -> dict[str, str]:
    return {"call": tune_call(*words, installed=True), "why": why}


def apply_call(fingerprint: str, *, why: str) -> dict[str, str]:
    """The call that plays a banked tune, which the person hears."""
    return {**_call("apply", fingerprint, why=why),
            "person": "hears the speaker change: tell them what will change and get a yes first"}


def read_round(round_dir: Path) -> tuple[RoundInputs | None, dict[str, Any] | None, dict[str, Any] | None]:
    """A round's inputs, its packet, and why the packet did not build, as a gap (#5928 TB2)."""
    from jasper.active_speaker.rounds.evidence.document import round_evidence  # lazy: import cost

    inputs = None
    try:
        inputs = round_inputs(round_dir)
        return inputs, round_evidence(inputs), None
    except (CrossoverEvidencePacketError, OSError) as exc:
        return inputs, None, unavailable(evidence_code(exc), str(exc))
    except EvidenceUnavailable as exc:
        return inputs, None, unavailable(exc.reason, exc.detail)


def _recent(session_dir: Path | None) -> tuple[list[Path], dict[str, Any] | None]:
    """The recent round bundles beside ``session_dir`` (this box's by default)."""
    try:
        return recent_round_sessions(session_dir), None
    except (CrossoverEvidencePacketError, OSError) as exc:
        return [], unavailable(evidence_code(exc), str(exc))


def _setup(*, detail: bool, gated: bool, rear: bool) -> tuple[dict[str, Any], list[dict[str, str]], list[dict[str, str]]]:
    """The microphone's calibration and the declared geometry a run needs, then the setup calls for what is missing,
    each with what the person must give first. A geometry with no height or no distance bounds no gate, so it is
    ``none``: the cabinet's sizes alone do not place the microphone. No call asks for it when no run is ``gated``
    (ADR-0400). With a ``rear`` stage, that one call asks for the cabinet too, so the person measures one time.
    """
    found = resolved_household_mic()
    household = found[0] if found else read_household_mic(path=household_mic_path())
    sensitivity = found is not None and household_sensitivity() is not None
    missing = (["mic_calibration_unresolvable" if household else "mic_calibration_none_registered"] if not found
               else [] if sensitivity else [REASON_MEASURE_SPL_CALIBRATION_REQUIRED])
    try:
        geometry = load_declared_geometry()
        declared = "none" if geometry is None or geometry.first_bounce_s() is None else "declared"
    except (OSError, ValueError, KeyError, TypeError):
        geometry, declared = None, "unreadable"
    setup: dict[str, Any] = {
        "mic": None if household is None else {"model": household.model_key, "calibrated": found is not None,
                                               "sensitivity": sensitivity},
        "geometry": declared,
    }
    if detail:
        setup.update(mic_record=household.to_dict() if household else None,
                     calibration=found[1].public_metadata() if found else None,
                     geometry_facts=geometry.facts() if geometry else None)
    unmeasured = [name for name in (*GATE_FIELDS, *(DECLARED_INPUTS if rear else ())) if getattr(geometry, name, None) is None]
    why = [*([CABINET_WHY] if rear and {*DECLARED_INPUTS} & {*unmeasured} else []),
           *([GATE_WHY] if declared == "unreadable" or declared == "none" and gated else [])]
    asks = [geometry_set(unmeasured, "; ".join(why))] if why else []
    mic_calls, geometry_calls = ([{
        "call": program_call(*ask.words, installed=True), "why": ask.why, **({"person": ask.person} if ask.person else {})}
        for ask in one] for one in ([SETUP_CALLS[code] for code in missing], asks))
    return setup, mic_calls, geometry_calls


def _block(packet: dict[str, Any] | None, name: str) -> dict[str, Any]:
    block = (packet or {}).get(name)
    return block if isinstance(block, dict) else {}


def _gap(block: dict[str, Any], packet_gap: dict[str, Any] | None) -> dict[str, Any]:
    """Why a section has nothing to report, as the one gap shape (#5928 TB2): the packet builder's failure first, else
    the block's own code and detail.
    """
    if packet_gap:
        return dict(packet_gap)
    return unavailable(str(block.get("reason") or "source_absent"), block.get("detail"))


def _declared_section(passbands: dict[str, tuple[float, float]], packet: dict[str, Any] | None,
                      packet_gap: dict[str, Any] | None) -> dict[str, Any]:
    """What this speaker says its drivers are, through the per-driver gate's own reader (``passbands``)."""
    roles = sorted(passbands)
    gap = {} if passbands else _gap(_block(packet, "drivers"), packet_gap)
    return {
        **(gap or {"status": "available"}),
        "roles": roles,
        "passbands_hz": {role: [lo, hi] for role, (lo, hi) in sorted(passbands.items())},
    }


def _candidate_records(tunes: list[BankedCandidate]) -> list[dict[str, Any]]:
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
    """The round, its classified features and its walk (the ACCEPTED lateral takes)."""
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
    """The packet's applied incumbent. An empty list is ``available`` with zero filters: a prescription is a TOTAL, so
    its author must tell "the profile applied an empty correction" from "no profile was readable".
    """
    if isinstance(value, list):
        return {"status": "available", "n_filters": len(value)}
    return _gap(value if isinstance(value, dict) else {}, packet_gap)


def round_sections(packet: dict[str, Any] | None, packet_gap: dict[str, Any] | None) -> dict[str, Any]:
    """A round's packet as the three sections a prescription author reads: declared, banked and applied."""
    incumbent = _block(packet, "incumbent").get("from_applied_profile")
    return {"declared": _declared_section(packet_driver_passbands_hz(packet), packet, packet_gap),
            "banked": _banked_section(packet_feature_classifications(packet), _block(packet, DERIVED_VIEWS), packet,
                                      packet_gap),
            "applied": {"from_applied_profile": _incumbent_record(incumbent, packet_gap)}}


def _declared_drivers(*, detail: bool) -> dict[str, Any]:
    """Each declared driver output's role, its role's band and its program-path cap from today's declaration
    (ADR-0382); or the code refusing that declaration.
    """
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
    """The base a call with no ``--base`` uses (ADR-0465), or why it cannot be made and the page where the person
    makes it; the banked tunes that load, newest first; and why the bank could not be read.
    """
    try:
        banked, _, source = tuning_base(bank=False)
        base: dict[str, Any] = {"source": source, **({"id": banked.fingerprint} if source == "declared" else {})}
    except MeasurementGraphRefused as exc:
        # An applied tune that is no base is left by ``apply --reset all`` when the declared tune is ready, else on the
        # page.
        stranded = exc.code == REASON_SAVED_TUNE_UNAVAILABLE
        base = {"source": "applied" if stranded or profile is not None else "declared",
                "reason": exc.code if stranded else getattr(exc.__cause__, "code", None) or exc.code,
                **({} if stranded and declared_tune_is_ready()
                   else {"person_saves_tune_at": speaker_url(SPEAKER_SETUP_PAGE_PATH)})}
    try:
        tunes = banked_candidates()
    except OSError as exc:
        error = unavailable(evidence_code(exc), str(exc))
        return {**base, "banked": [], "n_banked": None, "error": error["reason"]}, [], error
    base.update(banked=[tune.fingerprint for tune in tunes[:MAX_BASES]], n_banked=len(tunes))
    return base, tunes, None


def rear_basis_stale(document: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The advisory that the applied rear ``document`` no longer fits today's declared cabinet. Disclosure only
    (ADR-0101, ADR-0461): ``fit rear`` computes the document again with no microphone. A declaration that cannot be
    read is reported by its own owner.
    """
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
    return _call("plan", "--program", program, why=why)


def _identity(profile: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """The tune a round is current on: the applied one, else the declared one's layers."""
    return applied_identity(profile) or {"layer_fingerprints": declared_layer_fingerprints()}


def current_round(program: str) -> str | None:
    """The id of ``program``'s latest round that is not stale, when the bank holds one."""
    rounds = latest_banked_rounds(_identity(load_applied_baseline_profile_state()), programs=(program,))
    return rounds[program]["round_id"] if program in rounds else None


class _Speaker:
    """The speaker's records, read once per answer."""

    def __init__(self) -> None:
        self.profile = load_applied_baseline_profile_state()
        self.previous = applied_previous(load_baseline_profile_state())
        topology = load_output_topology()
        self.programs = programs_for_topology(topology)
        self.topology = classify_output_contract(topology).classification
        self.untuned = plays_untuned(topology)
        self.rounds = latest_banked_rounds(_identity(self.profile), programs=self.programs, include_stale=True)
        self.playing = playing_profile(self.profile)
        self.action = next_program_action(self.playing, self.rounds, programs=self.programs)
        self.layers = applied_layers(self.playing)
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

    def _waiting(self) -> dict[str, Path]:
        """Each stage whose current round waits for its document, in tuning order, by its round: a round the stage
        can design on under a layer not yet applied, and the round :func:`next_program_action` names.
        """
        waiting = {name: Path(row["round_dir"]) for name in self.programs if name not in IN_ROOM_OPTIONS
                   and (row := self.rounds.get(name)) and not self.layers.get(name)
                   and (row.get("set_id") if name == PURPOSE_ROOM else not row["stale"])}
        if round_dir := self.action.get("round_dir"):
            waiting.setdefault(str(self.action.get("program") or PURPOSE_BASS), Path(round_dir))
        return waiting

    def _undecided(self) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        """What was made after the last apply and still waits for a choice: the ``apply`` of the tune ``save`` banked
        last, or, when a round was banked after it, the comparison of that round when it is a trial. A trial can rank
        below an older round of its program, so :meth:`_waiting` does not always hold it."""
        applied = applied_identity(self.playing) or {}
        since = parse_utc_iso(str(applied.get("applied_at"))) or 0.0
        tune = next((one for one in self.tunes if "prescriptions" in (one.candidate.analysis.get("evidence") or {})), None)
        saved_at = tune.path.stat().st_mtime if tune and tune.fingerprint != applied.get("candidate") else 0.0
        newest, packet, banked_at = max(banked_rounds(limit=32), key=lambda row: row[2], default=(Path(), {}, 0.0))
        if tune and saved_at > max(since, banked_at) and is_for_this_speaker(tune.candidate):
            return [apply_call(tune.fingerprint, why="plays the last saved tune")], []
        return [], _comparison(packet, newest.name) if banked_at > max(since, saved_at) else []

    def next(self, mic: list[dict[str, str]], geometry: list[dict[str, str]]) -> list[dict[str, str]]:
        """The first call on each round that waits for its document, then the ``mic`` and ``geometry`` setup calls, then
        a saved tune's ``apply``, then the call :func:`next_program_action` leads to, then a last trial that no other
        call names. With no base, the first call says how one comes to exist, and the setup calls come last: no run
        starts before the person has made one. Bass is designed on the room's round, so the room row names it too while
        that round is bass's and bass is not applied.
        """
        bass = (self.rounds.get(PURPOSE_BASS) or {}).get("round_id") if not self.layers.get(PURPOSE_BASS) else None
        calls = [one for name, waiting in ({} if self.untuned else self._waiting()).items()
                 for one in _comparison(read_json_mapping(waiting / PACKET_FILENAME) or {}, waiting.name) or [
                     _call("facts", "--round", waiting.name, *(("--stage", name) if name in IN_ROOM_OPTIONS else ()),
                           why=f"design the {name} layer{' and the bass stage' if name == PURPOSE_ROOM and waiting.name == bass else ''}"
                               " on this current round: its measured facts")]]
        action = self.action
        program = str(action.get("program"))
        setup = [*mic, *geometry]
        if self.untuned:
            setup, tail = [], [_call("status", "--rounds", why="tuning is not built yet for this speaker layout, so it plays "
                                                               "as declared: the banked rounds")]
        elif action["reason_code"] == "complete":
            done = "every program is applied" if self.layers.get(PURPOSE_BASS) else \
                "every program is applied but the bass boost, which is optional"
            tail = [_call("status", "--rounds", why=f"{done}: the banked rounds")]
        elif action.get("round_dir"):
            tail = []
        elif program == PURPOSE_REAR:
            setup, tail = geometry, [_call(*FIT_REAR[0], why=FIT_REAR[1]), *mic]
        else:
            plan = first_plan(program)
            tail = [_needs_round(program, f"{program} needs a new round ({action['reason_code']}); its first "
                                          f"run is {plan.preset} at {plan.layout}")]
        unsaved = "person_saves_tune_at" in self.base
        if unsaved and (first := calls or tail):
            first[0] = {**first[0], "person": SAVE_STARTING_TUNE}
        # A normal speaker that no program can tune plays flat: no tune is to be left.
        if self.base.get("reason") == REASON_SAVED_TUNE_UNAVAILABLE and not unsaved and (
                PURPOSE_SPEAKER in self.programs or not self.untuned):
            words, why = NEXT_CALLS[REASON_SAVED_TUNE_UNAVAILABLE]
            calls.insert(0, {"call": program_call(*words, installed=True), "why": why})
        # A waiting round is the work at hand and is never cut; setup calls are for the next run.
        saved, trial = ([], []) if self.untuned else self._undecided()
        return [*calls, *([*tail, *setup] if unsaved else [*setup, *saved, *tail]),
                *(one for one in trial if one["call"] not in {call["call"] for call in calls})][:MAX_NEXT]


def speaker_status(*, detail: bool = False) -> dict[str, Any]:
    """Where tuning stands with no round named: the short answer, or with ``detail`` the long one."""
    speaker = _Speaker()
    identity = read_identity()
    bundles, context_error = _recent(None)
    context_error = context_error or speaker.bank_error
    # Whether an unconfigured speaker takes gated runs is not known yet: a normal one never does.
    setup, mic, geometry = _setup(detail=detail, gated=PURPOSE_SPEAKER in speaker.programs
                                  and speaker.topology != CONTRACT_UNCONFIGURED, rear=PURPOSE_REAR in speaker.programs)
    now = time.time()
    # A run lives in the daemon; a bundle still open on disk is a live run or one a restart cut, until no run could
    # still be held open. A run that waits for its first placement has no bundle yet, so it is not shown here.
    newest = next(iter(list_bundles(sessions_dir(), limit=1)), {})
    run = ({"open": newest.get("session_id"), "started_at": newest.get("started_at")}
           if newest.get("state") == "open"
           and now - started_at_s(newest) <= MAX_WALL_CLOCK_CEILING_S else None)
    wait = [_call("wait", "--timeout", "0", why="a run is open: tells a live run from one a restart cut")] if run else []
    rear = rear_basis_stale(((speaker.playing or {}).get("recomposition_snapshot") or {}).get("rear_calibration"))
    refit = [{"call": rear["call"], "why": "the declared cabinet changed since the rear was fitted; no microphone"}] \
        if rear else []
    answer: dict[str, Any] = {
        "speaker": {"name": identity.name, "hostname": identity.hostname, "topology": speaker.topology,
                    "programs": list(speaker.programs)},
        "stages": speaker.stages(now),
        "tune": None if speaker.profile is None else {
            "id": (applied_identity(speaker.profile) or {}).get("candidate"),
            "applied_at": (applied_identity(speaker.profile) or {}).get("applied_at"),
            "layers": [name for name, on in applied_layer_names(speaker.playing).items() if on],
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


def _comparison(packet: Mapping[str, Any], ref: str) -> list[dict[str, str]]:
    """The call that compares the tunes of a trial, a round that kept takes of more than one tune: the facts of a
    speaker round are its base's alone."""
    # A check run can play the applied tune twice, its base without some layers: that is one tune.
    played = {group.get("candidate_id") for group in packet.get("sets") or ()
              if any(take.get("selected") for take in group["takes"])} - {None, ""}
    return [_call("view", "candidates", "--round", ref, why="compares the tunes this round played")] if len(played) > 1 else []


def first_calls(packet: Mapping[str, Any], ref: str) -> list[dict[str, str]]:
    """The calls that read a banked round first, from its ``packet.json``: a trial's comparison, then its facts, or its
    views when it holds no stage."""
    from jasper.active_speaker.rounds.facts import held_stages  # lazy: import cost

    return [*_comparison(packet, ref),
            _call("facts", "--round", ref, why="the round's measured facts and what to fit") if held_stages(packet) else
            _call("view", "--round", ref, why="lists the views that read this round")]


def round_status(round_dir: Path, *, detail: bool = False) -> tuple[RoundInputs | None, dict[str, Any]]:
    """Where one round stands as evidence for a document, and the calls that read it."""
    from jasper.active_speaker.rounds.evidence.document import contract_currency  # lazy: import cost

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
        # Each call reads the evidence this could not, so it would fail for the reason already reported.
        "next": [] if packet_gap or inputs is None else [
            *first_calls(banked_packet(inputs), ref),
            _call("schema", "--round", ref, why="what a document may write, its bounds on this round"),
        ],
    }
    if detail:
        answer.update(contracts=(packet or {}).get("contracts"), packet_contracts=currency,
                      selected_round=str(round_dir))
    return inputs, answer


def round_rows(*, program: str | None, limit: int) -> dict[str, Any]:
    """The banked rounds, newest first, one short row each; whether more exist; and the call that reads the newest."""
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
