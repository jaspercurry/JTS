# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Re-emit the protected startup graph's all-muted anchor."""

from __future__ import annotations

import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, NamedTuple

from jasper.active_speaker.graph_types import GRAPH_ALL_MUTED_ACTIVE_STARTUP
from jasper.active_speaker.crossover_preview import current_crossover_preview

from .environment import read_camilla_statefile_config_path
from .graph_selector import (
    safe_graph_for_current_topology,
    write_camilla_statefile,
)
from .state_paths import baseline_profile_state_path


def startup_anchor_from_decision(decision: Any) -> Any | None:
    """The decision's operative graph, when it IS the all-muted startup anchor.

    Two safe-graph statuses can put a box on that anchor, and they differ only in
    where the graph came from: ``preserve_current`` (the loaded graph already is
    it) and ``select_active_startup`` (the persisted staged candidate is it). The
    classification is checked rather than the status alone, because
    ``preserve_current`` is also how an APPROVED runtime graph and a
    driver-domain baseline are preserved — keying on the status would let this
    command re-stage over a box that is on neither.
    """
    graph = {
        "preserve_current": decision.current_graph,
        "select_active_startup": decision.fallback_graph,
    }.get(decision.status)
    if (
        graph is not None
        and graph.allowed
        and graph.classification == GRAPH_ALL_MUTED_ACTIVE_STARTUP
    ):
        return graph
    return None


def describe_safe_graph_for_refusal(decision: Any) -> str:
    """What this box was actually found on, in one line an operator can act on."""
    seen = [
        f"{label}={graph.classification}"
        for label, graph in (
            ("current", decision.current_graph),
            ("preferred", decision.preferred_graph),
            ("fallback", decision.fallback_graph),
        )
        if graph is not None
    ]
    detail = f"safe-graph status={decision.status}"
    if seen:
        detail += " (" + ", ".join(seen) + ")"
    return detail


def _relocate_validation_evidence(
    validation: Any, proof_path: Path, target: Path
) -> Any:
    """Re-point a validation result's own path fields from the proof dir to the target.

    ``validate_camilla_config`` records the file it was handed — ``path`` on
    every return branch, and the same string inside ``argv`` when the camilladsp
    binary exists. The anchor is proved in a temporary directory that is deleted
    before the metadata lands, so publishing the result verbatim would record a
    path that cannot exist. The VERDICT is about bytes that are now at ``target``,
    so the verdict travels and its locations are corrected with it.

    Substring replacement over ``argv`` rather than a rebuilt command line: the
    argv belongs to the validator, and guessing its shape here would be a second
    place that knows how it invokes camilladsp.
    """
    if not isinstance(validation, Mapping):
        return validation
    proof, dest = str(proof_path), str(target)
    relocated = dict(validation)
    if relocated.get("path") == proof:
        relocated["path"] = dest
    argv = relocated.get("argv")
    if isinstance(argv, list):
        relocated["argv"] = [
            dest if arg == proof else arg for arg in argv
        ]
    return relocated


#: Every way the re-emit can decline. Closed so the renderer stays exhaustive.
ReemitAnchorRefusal = Literal[
    "stage_failed", "reproof_failed", "out_parent_missing", "lock_contended",
]


class ReemitAnchorReport(NamedTuple):
    """What one startup-anchor re-emit did. The CLI owns how these facts print."""

    device: str
    source: str
    reason: ReemitAnchorRefusal | None = None  # None: the anchor was re-emitted
    classification: str | None = None
    written_path: Path | None = None
    preview: bool = False
    statefile_written: bool = False
    byte_count: int = 0
    detail: str | None = None  # the refusing branch's one extra fact
    issues: tuple[Mapping[str, Any], ...] = ()


def reemit_staged_startup_anchor(
    topology: Any,
    *,
    device: str,
    source: str,
    statefile: str | Path,
    applied_baseline_state: str | Path | None = None,
    out: str | Path | None = None,
) -> ReemitAnchorReport:
    """Re-stage the all-muted startup ANCHOR against ``device``. Step 1, no baseline.

    The fleet-typical composite box is mid-commission by design: it has no
    APPLIED baseline, and its boot graph is the all-muted staged startup graph.
    Its ring arm needs the same first step every roleful box needs — the GRAPH
    moves first, so ``jasper-audio-hardware-reconcile`` has a loaded graph to
    derive the endpoint marker FROM.

    NOTHING LIVE IS TOUCHED UNTIL THE GRAPH PROVES. The staged artifact sits at a
    FIXED path, so writing it IS moving the boot graph — there is no separate
    pointer to gate on. So the re-stage runs against a temporary directory
    first, with the real CamillaDSP validation, and only the exact bytes that
    proved are published over the live artifact. A refusal leaves the box's
    existing anchor untouched, which mirrors the applied path's "a refusal
    writes nothing at all".
    """
    import tempfile

    from jasper.active_speaker.staging import (  # lazy: test_ring_active_endpoint patches staging
        StagedAnchorLockContended,
        stage_protected_startup_config,
        staged_anchor_lock,
        staged_config_path,
        staged_metadata_path,
    )
    from jasper.platform.atomic_io import atomic_write_json, atomic_write_text  # lazy: test_ring_active_endpoint patches atomic_io

    crossover_preview = current_crossover_preview()

    with tempfile.TemporaryDirectory(prefix="jts-reemit-anchor-") as tmp:
        proof_dir = Path(tmp)
        payload = stage_protected_startup_config(
            topology,
            crossover_preview=crossover_preview,
            playback_device=device,
            config_dir=proof_dir,
            metadata_path=proof_dir / "staged_metadata.json",
        )
        blockers = [
            issue
            for issue in payload.get("issues") or []
            if isinstance(issue, Mapping) and issue.get("severity") == "blocker"
        ]
        if payload.get("status") != "staged" or blockers:
            return ReemitAnchorReport(
                device, source, "stage_failed", issues=tuple(blockers)
            )

        proof_path = Path(payload["config"]["path"])
        yaml = proof_path.read_text(encoding="utf-8")

        # RE-PROOF before any byte lands, exactly as the applied path re-proves —
        # and through the SAME host that will select this graph at the next
        # deploy or CamillaDSP restart. Asking the selector rather than the
        # classifier directly is what makes the answer mean "this box will boot
        # from it", not merely "these bytes classify". It also keeps
        # `persisted_candidate` classification owned by one function
        # (`tests/test_active_speaker_cli.py` pins that), instead of teaching a
        # second caller the evidence-pairing rules.
        #
        # The proof graph goes in as `current_config_path` so the selector judges
        # THESE bytes. Left to its default it would read the statefile — the box's
        # existing anchor — and happily preserve the very graph being replaced.
        # The staged metadata is the proof run's own, so the graph is judged
        # against the evidence that describes it rather than the outgoing set.
        proof_decision = safe_graph_for_current_topology(
            topology,
            current_config_path=proof_path,
            applied_baseline_path=baseline_profile_state_path(applied_baseline_state),
            staged_metadata_path=Path(payload["metadata_path"]),
            # There is no applied baseline on this path by definition; saying so
            # keeps a missing-baseline read out of the decision entirely.
            consider_applied_baseline=False,
        )
        graph = startup_anchor_from_decision(proof_decision)
        selected = proof_decision.selected_config_path
        if graph is None or selected != str(proof_path):
            return ReemitAnchorReport(
                device, source, "reproof_failed",
                detail=describe_safe_graph_for_refusal(proof_decision),
                issues=tuple(proof_decision.issues),
            )

        if out:
            preview_path = Path(out)
            if not preview_path.parent.exists():
                return ReemitAnchorReport(
                    device, source, "out_parent_missing",
                    detail=str(preview_path.parent),
                )
            atomic_write_text(preview_path, yaml, mode=0o640)
            return ReemitAnchorReport(
                device, source, classification=graph.classification,
                written_path=preview_path, preview=True, byte_count=len(yaml),
            )

        # Publish the PROVEN bytes. YAML first, then the metadata that locates
        # it. Both orders are recoverable — the anchor's path is FIXED, so
        # metadata written first would locate the previous, still-valid bytes
        # rather than nothing — but this order keeps the interleaved window
        # pointing at a graph whose evidence is at worst one revision stale,
        # instead of at bytes its evidence has never described.
        #
        # Second writer of this pair; the first is the /sound wizard's own
        # staging (`stage_protected_startup_config`). Both halves go out under
        # the pair's shared `staged_anchor_lock`, so an interleaved run can no
        # longer leave one graph's metadata over another's bytes (#2518). The
        # proof run above deliberately stays outside the hold: it writes only
        # into its temp directory, and holding the live lock across a full
        # re-stage plus CamillaDSP validation would make a /sound/ save wait on
        # work that publishes nothing. A /sound/ stage that lands between the
        # proof and this publish is therefore overwritten wholesale — last pair
        # wins, and each pair stays internally consistent, which is the property
        # #2518 asks for.
        target = staged_config_path()
        meta_target = staged_metadata_path()
        try:
            with staged_anchor_lock(target, source="baseline-reemit"):
                try:
                    target_mode = stat.S_IMODE(target.stat().st_mode)
                except OSError:
                    target_mode = 0o640
                atomic_write_text(
                    target,
                    yaml,
                    mode=target_mode,
                    durable=True,
                )
                # Every field that names a LOCATION is rewritten — the three
                # top-level ones and the validation result's own `path`/`argv`,
                # which `validate_camilla_config` builds from whatever file it
                # was handed and which would otherwise publish the deleted proof
                # directory. Every remaining field
                # describes the graph itself and is location-independent, so the
                # published evidence stays the evidence that proved.
                published = dict(payload)
                published["metadata_path"] = str(meta_target)
                published["config"] = {
                    **payload["config"],
                    "path": str(target),
                    "basename": target.name,
                    "validation": _relocate_validation_evidence(
                        payload["config"].get("validation"), proof_path, target
                    ),
                }
                # durable=True to match the graph write above: this file is what
                # LOCATES the graph, so losing it to a power cut while the
                # durable half survives leaves the box off its anchor until
                # someone re-stages. It parks silent and still takes deploys,
                # but the two halves should survive together.
                atomic_write_json(
                    meta_target,
                    published,
                    mode=0o640,
                    durable=True,
                )
        except StagedAnchorLockContended as exc:
            return ReemitAnchorReport(
                device, source, "lock_contended", detail=str(exc)
            )

        statefile_path = Path(statefile)
        statefile_written = False
        if read_camilla_statefile_config_path(statefile_path) != str(target):
            write_camilla_statefile(statefile_path, target)
            statefile_written = True

        return ReemitAnchorReport(
            device, source, classification=graph.classification,
            written_path=target, statefile_written=statefile_written,
            byte_count=len(yaml),
        )
