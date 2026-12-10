# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Report applied layers, last banked rounds and the next program."""
from __future__ import annotations

import argparse
import shlex
from collections.abc import Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

from ._refusal import EXIT_OK, answer, help_from_rows
from .round import refuse_unreadable_state
from .round_views._common import _ROUND_DIR_HELP, context_artifacts, round_ref
from .tune_document import evidence_code
from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.applied_identity import applied_identity
from jasper.active_speaker.tuning_calls import tune_call
from jasper.active_speaker.round_view_artifacts import view_rows
from jasper.active_speaker.baseline_profile import applied_layer_names, load_applied_baseline_profile_state
from jasper.active_speaker.commissioning_coordinator import next_program_action, programs_for_topology
from jasper.active_speaker.candidate_bank import banked_candidates
from jasper.active_speaker.crossover_declaration import preset_crossover_geometry
from jasper.active_speaker.design_draft import ActiveSpeakerDesignDraftError, load_design_draft
from jasper.active_speaker.crossover_v2.conductor_context import published_driver_caps
from jasper.active_speaker.crossover_v2.evidence_packet import (
    DERIVED_VIEWS, CrossoverEvidencePacketError, build_round_evidence, contract_currency,
    packet_driver_passbands_hz, packet_feature_classifications, round_evidence,
)
from jasper.active_speaker.crossover_v2.round_inputs import (
    banked_round_of, latest_banked_rounds, recent_round_sessions, round_inputs, RoundInputs, subject,
)
from jasper.active_speaker.tuning_docs import reading_order
from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable, unavailable
from jasper.audio_routes.output_topology_store import load_output_topology
from jasper.identity.reader import CROSSOVER_PAGE_PATH, SPEAKER_SETUP_PAGE_PATH, read_identity, speaker_url

PROG = "jasper-crossover-prescriber"
AUTHORITY_TIER = "advisory (status reads)"


def _answer(args: argparse.Namespace, row: str, read: Mapping[str, Any], **fields: Any) -> int:
    """This verb's answer under the envelope every analysis answer shares (ADR-0387).

    ``read`` is the :func:`subject` of the round the verb resolved.
    """
    return answer(args.command, schema=ANSWER_SCHEMAS[f"{PROG} {row}"], subject=read, parameters={}, line="", **fields)


def _load_packet(args: argparse.Namespace, *, inputs: RoundInputs | None = None) -> dict[str, Any]:
    if args.session_dir is None:
        raise CrossoverEvidencePacketError("name a round directory")
    inputs = inputs or round_inputs(Path(args.session_dir))
    if not any((args.state, args.drivers, args.applied_profile, args.repeat_floor, args.declared_geometry)):
        return round_evidence(inputs)
    # A status what-if: built from the inputs named, fingerprinted as built.
    named = replace(
        inputs,
        design_draft_path=Path(args.drivers) if args.drivers else inputs.design_draft_path,
        applied_profile_path=Path(args.applied_profile) if args.applied_profile else inputs.applied_profile_path,
        repeat_floor_path=Path(args.repeat_floor) if args.repeat_floor else inputs.repeat_floor_path,
        declared_geometry_path=Path(args.declared_geometry) if args.declared_geometry else inputs.declared_geometry_path,
    )
    return build_round_evidence(named, state_path=Path(args.state) if args.state else None)



def _passband_phrase(role: str, lo: float, hi: float) -> str:
    """One role's declared band, to whole hertz.

    A manufacturer figure; a tenth would suggest precision it does not have.
    """
    return f"{role} {lo:.0f}-{hi:.0f} Hz"



def _block(packet: dict[str, Any] | None, name: str) -> dict[str, Any]:
    """One of the packet's own blocks, or an empty one when there is no packet."""
    block = (packet or {}).get(name)
    return block if isinstance(block, dict) else {}



def _gap(block: dict[str, Any], packet_gap: dict[str, Any] | None) -> dict[str, Any]:
    """Why a section has nothing to report, as the one gap shape (#5928 TB2), from whichever layer knows.

    The packet builder's failure wins when there is one, its code and its
    sentence; below that, the block's own ``absence`` code and detail, passed
    through untranslated. A block that names no code was never supplied.
    """
    if packet_gap:
        return dict(packet_gap)
    return unavailable(str(block.get("reason") or "source_absent"), block.get("detail"))



def _incumbent_record(value: Any, packet_gap: dict[str, Any] | None) -> dict[str, Any]:
    """The packet's applied incumbent, classified.

    An empty list is ``available`` with zero filters: "the profile applied an
    empty correction" and "no profile was readable" are the two facts a
    prescription author most needs kept apart, because a prescription is a
    TOTAL.
    """
    if isinstance(value, list):
        return {"status": "available", "n_filters": len(value)}
    return _gap(value if isinstance(value, dict) else {}, packet_gap)



def _declared_section(
    packet: dict[str, Any] | None, packet_gap: dict[str, Any] | None
) -> dict[str, Any]:
    """What this speaker says its drivers are, through the per-driver gate's reader.

    :func:`~.evidence_packet.packet_driver_passbands_hz` is what bounds a
    per-driver prescription, so asking it here asks the question the door will.
    """
    passbands = packet_driver_passbands_hz(packet)
    roles = sorted(passbands)
    gap = {} if passbands else _gap(_block(packet, "drivers"), packet_gap)
    return {
        **(gap or {"status": "available"}),
        "roles": roles,
        "passbands_hz": {
            role: [lo, hi] for role, (lo, hi) in sorted(passbands.items())
        },
        "summary": (
            ", ".join(_passband_phrase(role, *passbands[role]) for role in roles)
            if passbands
            else f"no declared driver band ({gap['reason']})"
        ),
    }



def _live_driver_caps() -> dict[str, Any]:
    """Each driver's program-path cap and its source from today's declaration, whichever
    round is named, or the code refusing that declaration (ADR-0382)."""
    try:
        profile = load_design_draft().get("driver_safety_profile") or {}
    except ValueError as exc:  # /sound/speaker/ opens a refused declaration and names its fix
        return {"caps": {}, "reason": getattr(exc, "code", ActiveSpeakerDesignDraftError.code)}
    targets = {target["target_id"]: target["target_fingerprint"] for target in profile.get("targets", [])}
    return {"caps": published_driver_caps(profile, targets), "reason": None}


def _candidate_records() -> list[dict[str, Any]]:
    """The validated candidate artifacts available for a summed trial."""
    records: list[dict[str, Any]] = []
    for banked in banked_candidates():
        candidate = banked.candidate
        minted = preset_crossover_geometry(candidate.source_preset)
        corner: dict[str, Any] | None = None
        if minted is not None:
            roles, geometry = minted
            corner = {
                "between_roles": list(roles),
                "fc_hz": geometry.fc_hz,
                "filter_type": geometry.filter_type,
                "slope_db_per_octave": geometry.slope_db_per_octave,
            }
        alignment = candidate.alignment
        records.append({
            "fingerprint": banked.fingerprint,
            "measurement_status": candidate.analysis.get("measurement_status", "not_reported"),
            "bundle_session_id": banked.bundle_session_id,
            "capture_session_id": banked.capture_session_id,
            "corner": corner,
            "alignment": {
                "polarity": alignment.polarity,
                "delay_us": alignment.delay_us,
                "delay_role": alignment.delay_role,
            },
        })
    return records



def _degree_list(block: dict[str, Any], key: str) -> list[int]:
    """One of the packet's whole-degree lists, or empty when it published none."""

    value = block.get(key)
    return list(value) if isinstance(value, list) else []



def _banked_section(
    packet: dict[str, Any] | None, packet_gap: dict[str, Any] | None
) -> dict[str, Any]:
    """The round, its classified features (the classification view filed
    beside it) and its walk (the ACCEPTED lateral takes)."""
    verdicts = packet_feature_classifications(packet)
    candidates = _candidate_records()
    classification = {
        **({"status": "available"} if verdicts else _gap(
            _block(_block(packet, DERIVED_VIEWS), "feature_classification"), packet_gap)),
        "n_verdicts": len(verdicts) if verdicts else 0,
    }
    lateral = _block(packet, "lateral_poses")
    walked = lateral.get("status") == "available"
    walk: dict[str, Any] = {
        **({"status": "available"} if walked else _gap(lateral, packet_gap)),
        "n_takes": lateral.get("n_takes") or 0,
        "angles_deg": _degree_list(lateral, "angles_deg"),
        "elevations_deg": _degree_list(lateral, "elevations_deg"),
    }
    # "0 deg" is not a raise worth a clause.
    raised = [deg for deg in walk["elevations_deg"] if deg]
    session = _block(packet, "session")
    gap = {} if session else _gap(session, packet_gap)
    summary = (
        (
            f"round in session {session.get('bundle_session_id')}"
            + (
                f", {classification['n_verdicts']} classified feature(s)"
                if verdicts
                else f", no readable classification ({classification['reason']})"
            )
        )
        if session
        else f"no round ({gap['reason']})"
    ) + (
        f"; {walk['n_takes']} walk take(s) at "
        f"{', '.join(str(deg) for deg in walk['angles_deg'])} deg"
        + (
            f", elevations {', '.join(str(deg) for deg in walk['elevations_deg'])}"
            " deg"
            if raised
            else ""
        )
        if walked
        else f"; no walk takes ({walk['reason']})"
    ) + (
        f"; {len(candidates)} banked candidate artifact(s)"
        if candidates
        else "; no banked candidate"
    )
    return {
        **(gap or {"status": "available"}),
        "bundle_session_id": session.get("bundle_session_id"),
        "classification": classification,
        "walk": walk,
        "candidates": candidates,
        "summary": summary,
    }



def _applied_section(
    packet: dict[str, Any] | None, packet_gap: dict[str, Any] | None
) -> dict[str, Any]:
    block = _block(packet, "incumbent")
    return {"from_applied_profile": _incumbent_record(block.get("from_applied_profile"), packet_gap)}



def _status_sections(
    packet: dict[str, Any] | None, packet_gap: dict[str, Any] | None
) -> dict[str, Any]:
    return {
        "declared": _declared_section(packet, packet_gap),
        "banked": _banked_section(packet, packet_gap),
        "applied": _applied_section(packet, packet_gap),
    }



def _next_commands(
    sections: dict[str, Any],
    *,
    packet_gap: dict[str, Any] | None,
    session_dir: str | None,
) -> list[str]:
    """What to RUN next, with the paths already resolved.

    Artifact dependencies, not a workflow: each command is the consequence of
    one artifact being present or absent. Why it is offered is never restated
    here — the section that found the gap carries the reason, and a gap no
    command closes (no round banked, no declared driver band) is answered by
    ``speaker``'s two URLs.
    """
    commands: list[str] = []
    # Nothing that would fail for the reason already reported: these two read
    # the same evidence this verb just could not.
    if session_dir and not packet_gap:
        commands.append(tune_call("view", "--round", session_dir))
        commands.append(tune_call("schema", "--round", session_dir))
    # Status discovers candidates; the LLM chooses a compatible shortlist.
    # Staging every retained artifact would turn discovery into an experiment.
    if len(sections["banked"]["candidates"]) > 1:
        commands.append(tune_call("measure", "--help", installed=True))
    return commands



def status_document(
    packet: dict[str, Any] | None,
    packet_gap: dict[str, Any] | None,
    *,
    session_dir: str | None,
    inputs: RoundInputs | None = None,
    applied_profile_path: Path | None = None,
) -> dict[str, Any]:
    """Read retained evidence and candidate status; ``inputs`` is ``session_dir`` already read.

    ``packet_gap`` is why the packet did not build, as a gap: every section it
    feeds reads it.
    """
    sections = _status_sections(packet, packet_gap)
    context: dict[str, Any] = {
        "latest_agent_note": None, "context_error": None,
    }
    recent = []
    currency = None
    try:
        if session_dir:
            inputs = inputs or round_inputs(Path(session_dir))
            context.update(context_artifacts(inputs, Path(session_dir)))
            currency = contract_currency(inputs)
        else:
            for bundle in recent_round_sessions():
                path = str(banked_round_of(bundle) or bundle)
                recent.append({
                    "path": path,
                    "bundle_session_dir": str(bundle),
                    "next": [
                        shlex.join([PROG, "status", path]),
                        tune_call("view", "--round", path),
                    ],
                })
    except (CrossoverEvidencePacketError, OSError) as exc:
        context["context_error"] = unavailable(evidence_code(exc), str(exc))
    profile = load_applied_baseline_profile_state(applied_profile_path)
    identity = applied_identity(profile) or {}
    programs = programs_for_topology(load_output_topology())
    banked = latest_banked_rounds(identity, programs=programs, include_stale=True)
    action = next_program_action(profile, banked, programs=programs)
    layers = applied_layer_names(profile)
    sections["applied"].update(
        layers=layers, candidate_fingerprint=identity.get("candidate"),
        summary="applied layers: " + (", ".join(name for name, applied in layers.items() if applied) or "none"),
    )
    return {
        "speaker": {
            "hostname": read_identity().hostname,
            "crossover_url": speaker_url(CROSSOVER_PAGE_PATH),
            "declaration_url": speaker_url(SPEAKER_SETUP_PAGE_PATH),
        },
        "packet_fingerprint": (packet or {}).get("packet_fingerprint"),
        "contracts": (packet or {}).get("contracts"),
        "packet_contracts": currency,
        "selected_round": session_dir,
        "recent_rounds": recent,
        **sections,
        **context,
        "driver_caps_live": _live_driver_caps(),
        "reading_order": [{key: value for key, value in entry.items() if key != "name"}
                          for entry in reading_order()],
        "last_banked": {name: {key: banked[name][key]
                               for key in ("round_id", "set_id", "round_dir", "banked_at", "status", "stale", "stale_by")}
                        if name in banked else None for name in programs},
        "next": {"program": None if action["reason_code"] == "complete" else action["program"],
                 "reason_code": action["reason_code"]},
        "next_commands": _next_commands(sections, packet_gap=packet_gap, session_dir=session_dir),
    }



def _cmd_status(args: argparse.Namespace) -> int:
    """Where this speaker stands, and what to run next. Writes nothing.

    Exit 0 whatever it found: this verb accepts nothing and refuses nothing, so
    an unreadable bundle is a FACT it reports — ``packet_fingerprint: null``
    beside a gap in each section the packet feeds, its code in ``reason`` and
    its evidence in ``detail`` — rather than a failure that would have to
    publish a refusal record instead of the orientation the caller ran it for.
    """
    inputs: RoundInputs | None = None
    packet: dict[str, Any] | None = None
    packet_gap: dict[str, Any] | None = None
    if args.session_dir is not None:
        try:
            inputs = round_inputs(Path(args.session_dir))
            packet = _load_packet(args, inputs=inputs)
        except (CrossoverEvidencePacketError, OSError) as exc:
            packet_gap = unavailable(evidence_code(exc), str(exc))
        except EvidenceUnavailable as exc:
            packet_gap = unavailable(exc.reason, exc.detail)

    return _answer(args, "status", subject(inputs), **status_document(
        packet, packet_gap,
        session_dir=args.session_dir, inputs=inputs,
        applied_profile_path=Path(args.applied_profile) if args.applied_profile else None,
    ))


#: What the shared exit words leave out: status refuses nothing (see _cmd_status).
_EXITS: dict[str, dict[str, Any]] = {
    "status": {"codes": (EXIT_OK,), "note": "It refuses nothing. A round it cannot read shows as an unavailable gap, "
                                            "with a reason code and its detail, in each section it feeds."},
}


def build_parser(*, resolve_rounds: bool = True) -> argparse.ArgumentParser:
    round_type = partial(round_ref, str) if resolve_rounds else str
    parser = argparse.ArgumentParser(prog=PROG, description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="read applied layers, last banked rounds and the next program; optionally inspect a round")
    status.add_argument("session_dir", nargs="?", metavar="DIR", type=round_type,
                        help=f"read this round's evidence packet: {_ROUND_DIR_HELP}; without one, list the recent rounds")
    for name, help_text in (
        ("state", "with a round, read this flow state file in place of the round's own"),
        ("drivers", "with a round, read this driver declaration (design draft) in place of the round's own"),
        ("applied-profile", "read this applied baseline profile in place of the round's or the speaker's own"),
        ("repeat-floor", "with a round, read this repeat floor in place of the round's own"),
        ("declared-geometry", "with a round, read this declared rig geometry in place of the round's own"),
    ):
        status.add_argument(f"--{name}", metavar="FILE", help=help_text)
    status.set_defaults(func=_cmd_status)
    help_from_rows(status, view_rows("status", PROG), **_EXITS["status"])
    return parser


def main(argv: list[str] | None = None) -> int:
    # Resolving a round reads the round store, which faults for a user the
    # speaker's state is closed to: the guard runs before that parse.
    args = build_parser(resolve_rounds=False).parse_args(argv)
    if (refused := refuse_unreadable_state(args.command)) is not None:
        return refused
    args = build_parser().parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
