# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Operator tools for active-speaker commissioning artifacts."""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, assert_never

from jasper.active_speaker.graph_types import (
    GRAPH_ALL_MUTED_ACTIVE_STARTUP,
    GRAPH_APPROVED_ACTIVE_RUNTIME,
)
from jasper.active_speaker import baseline_profile
from jasper.active_speaker.baseline_reemit import reemit_applied_baseline
from jasper.active_speaker.candidate_bank import CandidateBankRefusal
from jasper.active_speaker.playback_route import resolve_active_playback_device
from jasper.dsp_control.fanin_coupling import RING_ACTIVE_PLAYBACK_DEVICE
from jasper.active_speaker.profile import ActiveSpeakerConfigError
from jasper.active_speaker.state_paths import baseline_profile_state_path
from jasper.active_speaker.environment import (
    probe_active_speaker_environment,
    read_camilla_statefile_config_path,
)
from jasper.active_speaker.graph_selector import (
    DEFAULT_FLAT_OUTPUTD_CONFIG,
    PARKED_MUTED_STATUS,
    parked_muted_exits,
    safe_graph_for_current_topology,
    write_camilla_statefile,
)
from jasper.active_speaker.runtime_convergence import (
    converge_boot_statefile,
)
from jasper.active_speaker.startup_load import (
    ReemitAnchorReport,
    describe_safe_graph_for_refusal,
    reemit_staged_startup_anchor,
    startup_anchor_from_decision,
)
from jasper.audio_routes.output_topology import OutputTopology, OutputTopologyError
from jasper.audio_routes.output_topology_store import load_output_topology_strict
from jasper.platform.paths import camilla_statefile


def _print_issues(issues: Iterable[Mapping[str, Any]]) -> None:
    for issue in issues:
        print(
            f"  [{issue.get('severity')}] {issue.get('code')}: "
            f"{issue.get('message') or issue.get('detail')}"
        )


def _print_environment_summary(payload: dict[str, Any]) -> None:
    config = payload["camilla_config"]
    alsa = payload["alsa"]
    validation = payload["camilla_validation"]
    print(f"Active speaker environment: {payload['status']}")
    print(
        f"Camilla config: {config['classification']} ({config.get('path') or 'none'})"
    )
    print(f"  {config['label']}")
    print(
        "  playback: "
        f"{config.get('playback_device') or 'unknown'} "
        f"channels={config.get('playback_channels') or 'unknown'} "
        f"volume_limit={config.get('volume_limit_db')!r}"
    )
    print(f"Camilla validation: {validation.get('status', 'unknown')}")
    print(
        "ALSA playback devices: "
        f"{len(alsa.get('devices', []))} "
        f"({alsa['status']})"
    )
    if payload["issues"]:
        print("Issues:")
        _print_issues(payload["issues"])


def _cmd_environment_probe(args: argparse.Namespace) -> int:
    payload = probe_active_speaker_environment(
        config_path=args.config,
        statefile_path=args.statefile,
        run_config_check=args.check_config,
    )
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        _print_environment_summary(payload)
    return 0 if payload["status"] == "pass" else 1


def _print_runtime_safe_graph_summary(
    payload: dict[str, Any],
    *,
    wrote_statefile: bool,
    topology: OutputTopology | None = None,
) -> None:
    contract = payload["topology_contract"]
    current = payload.get("current_graph") or {}
    preferred = payload.get("preferred_graph") or {}
    fallback = payload.get("fallback_graph") or {}
    print(f"Runtime graph decision: {payload['status']}")
    print(f"  reason: {payload['reason']}")
    print(
        "  topology: "
        f"{contract['classification']} "
        f"requires_roleful_graph={contract['requires_roleful_graph']}"
    )
    if current:
        print(
            "  current: "
            f"{current.get('classification')} "
            f"allowed={current.get('allowed')} "
            f"path={current.get('config_path')}"
        )
    if preferred:
        print(
            "  preferred: "
            f"{preferred.get('classification')} "
            f"allowed={preferred.get('allowed')} "
            f"path={preferred.get('config_path')}"
        )
    if fallback:
        print(
            "  fallback: "
            f"{fallback.get('classification')} "
            f"allowed={fallback.get('allowed')} "
            f"path={fallback.get('config_path')}"
        )
    if payload.get("selected_config_path"):
        print(f"  selected: {payload['selected_config_path']}")
    # A deliberately-silenced PHYSICAL output deserves a trail. The graph the
    # box is about to boot may hard-mute a DAC output the saved topology does
    # not claim (a mono speaker on a stereo DAC); install's transcript is the
    # only place an operator would ever see that, so name the channels rather
    # than let a silent output look like a fault later.
    for label, graph in (("current", current), ("fallback", fallback)):
        muted = (graph.get("details") or {}).get("hard_muted_outputs")
        if muted:
            print(
                f"  {label} hard-muted outputs: "
                f"{', '.join(str(index) for index in muted)} "
                "(not assigned by the saved topology)"
            )
    print(f"  statefile written: {'yes' if wrote_statefile else 'no'}")
    if payload["status"] == PARKED_MUTED_STATUS:
        # The parked state is an ACTION for the household, not a stack of
        # blockers for an operator to decode. Name the exits and stop —
        # the blocker wall stays for a genuinely unsafe graph.
        #
        # Through the capability-aware helper, not the bare constant: on a DAC
        # with no active outputd lane "finish crossover preview" can never
        # succeed, and offering an impossible action is worse than offering
        # none. The doctor and `/state` already resolve it this way, so this is
        # the third of the three surfaces that name the same exits agreeing on
        # one owner rather than two of them agreeing and one drifting.
        print(f"  next: {parked_muted_exits(topology)}")
    _print_issues(payload.get("issues") or [])


def _cmd_runtime_safe_graph(args: argparse.Namespace) -> int:
    result = converge_boot_statefile(
        topology_path=args.topology,
        statefile_path=args.statefile,
        current_config_path=args.current_config,
        flat_config_path=args.flat_config,
        applied_baseline_path=args.applied_baseline_state,
        staged_metadata_path=args.staged_metadata,
        consider_applied_baseline=not args.no_applied_baseline,
        write_statefile=args.write_statefile,
    )
    if result.error is not None:
        print(f"Runtime graph decision: {result.decision.status}")
        print(f"  ERROR: {result.error}")
        return 1
    payload = result.decision.to_dict()
    payload["statefile_written"] = result.statefile_written
    payload["statefile_path"] = args.statefile
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        _print_runtime_safe_graph_summary(
            payload,
            wrote_statefile=result.statefile_written,
            # The same topology the decision was made from, so the exits named
            # here cannot come from a second, differently-read topology.
            topology=result.topology,
        )
    return 0 if result.decision.ok else 1


def _baseline_reemit_endpoint(
    topology: Any, endpoint: str | None
) -> tuple[str | None, str]:
    """Return the playback device and whether it was explicitly requested."""
    if endpoint == "ring":
        return RING_ACTIVE_PLAYBACK_DEVICE, "explicit_endpoint_ring"
    if endpoint:
        # An explicit endpoint this function does not recognise must NOT fall
        # through to the auto-resolver. Falling through would answer the ring
        # anyway and report the provenance as auto — so a caller asking for a
        # retired endpoint (`aloop`) would be told it got what it asked for.
        # argparse's `choices` is the only entry point today, but proving that
        # stays true is more expensive than refusing here.
        raise ValueError(
            f"unrecognised playback endpoint {endpoint!r}: "
            f"{RING_ACTIVE_PLAYBACK_DEVICE} is the one legal ACTIVE endpoint"
        )
    return resolve_active_playback_device(topology)


def _print_startup_anchor_reemit(
    report: ReemitAnchorReport, args: argparse.Namespace
) -> int:
    """Render one anchor re-emit report; operator text lives here, not in the engine."""
    if report.reason is None:
        if args.json:
            print(json.dumps({
                "playback_device": report.device,
                "playback_device_source": report.source,
                "classification": report.classification,
                "preview": report.preview,
                "written_path": str(report.written_path),
                "statefile_path": str(args.statefile),
                "statefile_written": report.statefile_written,
                "bytes": report.byte_count,
                "reemitted": "staged_startup_anchor",
            }, indent=2, sort_keys=True))
            return 0
        print(f"Re-staged all-muted startup anchor against playback_device={report.device}")
        print(f"  source:         {report.source}")
        print(f"  classification: {report.classification}")
        print(f"  bytes:          {report.byte_count}")
        if report.preview:
            print(f"  PREVIEW only:   {report.written_path}")
            print("  (live artifact, staged metadata and statefile untouched)")
        else:
            print(f"  wrote:          {report.written_path}")
            print("  statefile:      " + (
                f"repointed -> {report.written_path}"
                if report.statefile_written
                else "already correct"
            ))
        return 0

    if report.reason == "stage_failed":
        print(
            "ERROR: could not re-stage the all-muted startup anchor against "
            f"{report.device}; NOTHING was written"
        )
    elif report.reason == "reproof_failed":
        print(
            "ERROR: the re-staged startup anchor did not re-prove as "
            f"{GRAPH_ALL_MUTED_ACTIVE_STARTUP}; NOTHING was written"
        )
        print(f"  found:  {report.detail}")
    elif report.reason == "out_parent_missing":
        print(f"ERROR: parent directory does not exist: {report.detail}")
    elif report.reason == "lock_contended":
        print(
            "ERROR: another writer is publishing the startup anchor "
            f"({report.detail}); NOTHING was written"
        )
    else:
        assert_never(report.reason)
    _print_issues(report.issues)
    return 1


def _cmd_baseline_reemit(args: argparse.Namespace) -> int:
    """Re-emit the applied baseline, or re-stage the saved startup anchor."""
    topology = load_output_topology_strict(args.topology)
    applied = baseline_profile.load_applied_baseline_profile_state(args.applied_baseline_state)
    device, source = _baseline_reemit_endpoint(topology, args.endpoint)
    if not device:
        print(
            "ERROR: this topology resolves no active playback endpoint, so there "
            "is no device to re-emit against"
        )
        return 1

    if not applied:
        # No applied baseline is the fleet-typical MID-COMMISSION state, not a
        # broken one — so ask what this box is actually booting from before
        # refusing. An all-muted startup anchor is a legal roleful boot graph and
        # gets step 1; anything else is named and refused.
        decision = safe_graph_for_current_topology(
            topology,
            statefile_path=args.statefile,
            applied_baseline_path=baseline_profile_state_path(
                args.applied_baseline_state
            ),
        )
        if startup_anchor_from_decision(decision) is not None:
            report = reemit_staged_startup_anchor(
                topology, device=device, source=source, out=args.out,
                statefile=args.statefile,
                applied_baseline_state=args.applied_baseline_state,
            )
            return _print_startup_anchor_reemit(report, args)
        print(
            "ERROR: no APPLIED active-speaker baseline profile is saved, and this "
            "box is not on the all-muted active startup graph either, so there is "
            "nothing to re-emit"
        )
        print(f"  found:  {describe_safe_graph_for_refusal(decision)}")
        print(
            f"  accepts: an applied baseline ({GRAPH_APPROVED_ACTIVE_RUNTIME}) or "
            f"the all-muted startup anchor ({GRAPH_ALL_MUTED_ACTIVE_STARTUP})"
        )
        print(
            "  next:   commission the speaker at http://jts.local/sound/speaker/ "
            "(stage a protected startup config), then re-run this command"
        )
        return 1

    try:
        baseline_report = reemit_applied_baseline(topology, applied, playback_device=device, out=args.out)
    except (CandidateBankRefusal, OSError, ValueError) as exc:
        print(f"ERROR: could not re-emit the applied baseline: {exc}")
        return 1
    written_path = baseline_report.path
    preview_path = Path(args.out) if args.out else None
    statefile_written = False
    if preview_path is None and read_camilla_statefile_config_path(args.statefile) != str(written_path):
        write_camilla_statefile(args.statefile, written_path)
        statefile_written = True

    payload = {
        "playback_device": device,
        "playback_device_source": source,
        "classification": baseline_report.classification,
        "preview": preview_path is not None,
        "written_path": str(written_path) if written_path else None,
        "statefile_path": str(args.statefile),
        "statefile_written": statefile_written,
        "bytes": baseline_report.byte_count,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"Re-emitted applied baseline against playback_device={device}")
        print(f"  source:         {source}")
        print(f"  classification: {baseline_report.classification}")
        print(f"  bytes:          {baseline_report.byte_count}")
        if preview_path is not None:
            print(f"  PREVIEW only:   {preview_path}")
            print("  (live artifact, canonical copy and statefile untouched)")
        else:
            print(f"  wrote:          {written_path}")
            print(
                "  statefile:      "
                + (
                    f"repointed -> {written_path}"
                    if statefile_written
                    else "already correct"
                )
            )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jasper-active-speaker",
        description="Generate and inspect active-speaker commissioning artifacts",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    environment = sub.add_parser(
        "environment-probe",
        help="read active-speaker environment evidence without playback or reloads",
    )
    environment.add_argument(
        "--config",
        help=(
            "CamillaDSP config to inspect; when omitted, read config_path from "
            "the CamillaDSP statefile"
        ),
    )
    environment.add_argument(
        "--statefile",
        help=(
            "CamillaDSP statefile to read when --config is omitted "
            "(default: JASPER_CAMILLA_STATEFILE or outputd-statefile.yml)"
        ),
    )
    environment.add_argument(
        "--check-config",
        dest="check_config",
        action="store_true",
        default=True,
        help="run camilladsp --check on the inspected config when available (default)",
    )
    environment.add_argument(
        "--no-check-config",
        dest="check_config",
        action="store_false",
        help="skip CamillaDSP config validation; the report stays blocked",
    )
    environment.add_argument("--json", action="store_true")
    environment.set_defaults(func=_cmd_environment_probe)

    runtime = sub.add_parser(
        "runtime-safe-graph",
        help=(
            "select the safe persisted CamillaDSP graph for the saved output "
            "topology; optionally repair the outputd statefile"
        ),
    )
    runtime.add_argument(
        "--topology",
        help="optional output-topology JSON path (default: JTS output topology state)",
    )
    runtime.add_argument(
        "--statefile",
        default=str(camilla_statefile()),
        help="outputd CamillaDSP statefile to inspect/write",
    )
    runtime.add_argument(
        "--current-config",
        help="current CamillaDSP config path; when omitted, read --statefile",
    )
    runtime.add_argument(
        "--flat-config",
        default=str(DEFAULT_FLAT_OUTPUTD_CONFIG),
        help="normal full-range outputd config path",
    )
    runtime.add_argument(
        "--applied-baseline-state",
        help=(
            "saved active-speaker baseline profile state to prefer when it "
            "has status=applied (default: active_speaker_baseline_profile.json)"
        ),
    )
    runtime.add_argument(
        "--no-applied-baseline",
        action="store_true",
        help="ignore any saved applied active-speaker baseline profile",
    )
    runtime.add_argument(
        "--staged-metadata",
        help=(
            "active-speaker staged metadata path "
            "(default: JASPER_ACTIVE_SPEAKER_STAGED_METADATA_PATH or /var/lib/jasper)"
        ),
    )
    runtime.add_argument(
        "--write-statefile",
        action="store_true",
        help="write --statefile to the selected safe config path",
    )
    runtime.add_argument("--json", action="store_true")
    runtime.set_defaults(func=_cmd_runtime_safe_graph)

    reemit = sub.add_parser(
        "baseline-reemit",
        help="re-emit the active baseline or all-muted startup anchor (--endpoint ring)",
        description=(
            f"Re-emit '{GRAPH_APPROVED_ACTIVE_RUNTIME}' from its applied snapshot, "
            f"or re-stage '{GRAPH_ALL_MUTED_ACTIVE_STARTUP}' from the saved design "
            "draft and crossover preview. An applied baseline takes precedence; "
            "other graph classes are refused. Use --endpoint ring before hardware "
            "and fan-in coupling reconciliation: the endpoint marker follows the "
            "loaded graph. No rollback endpoint is supported."
        ),
    )
    reemit.add_argument(
        "--topology",
        help="optional output-topology JSON path (default: JTS output topology state)",
    )
    reemit.add_argument(
        "--applied-baseline-state",
        help=(
            "saved active-speaker baseline profile state "
            "(default: active_speaker_baseline_profile.json)"
        ),
    )
    reemit.add_argument(
        "--endpoint",
        choices=("ring",),
        help=(
            "emit against the ACTIVE ring; omit to use the resolved playback endpoint"
        ),
    )
    reemit.add_argument(
        "--statefile",
        default=str(camilla_statefile()),
        help="CamillaDSP statefile to point at the re-emitted artifact",
    )
    reemit.add_argument(
        "--out",
        help=(
            "PREVIEW: write the re-emitted YAML here and touch nothing else — "
            "no live artifact, no canonical copy, no statefile"
        ),
    )
    reemit.add_argument("--json", action="store_true")
    reemit.set_defaults(func=_cmd_baseline_reemit)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ActiveSpeakerConfigError, OutputTopologyError, OSError) as e:
        parser.exit(2, f"{parser.prog}: error: {e}\n")


if __name__ == "__main__":
    raise SystemExit(main())
