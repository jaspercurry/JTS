# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Active wireless follower CamillaDSP apply and solo restore (Layer A on the follower).

The graph is always the driver-domain baseline fed from the grouping ring, so
no capture content reaches a driver full-range. Solo restore re-applies the
active baseline, never a passive config: a flat graph on an active sink sends
full range to the tweeter. Entry points raise; the reconciler logs and keeps
managing units. See ADR-0122.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from jasper.active_speaker.graph_types import (
    GRAPH_APPROVED_ACTIVE_RUNTIME,
    GRAPH_DRIVER_DOMAIN_BASELINE,
)
from ..active_speaker.state_paths import baseline_config_path
from jasper.platform.paths import CANONICAL_CAMILLA_CONFIG_DIR, camilla_statefile
from jasper.platform.log_event import log_event
from jasper.grouping.config import GroupingConfig
from . import role_stash
from jasper.output.topology import OutputTopologyError

logger = logging.getLogger(__name__)

# Registered in jasper.sound.camilla_yaml._JTS_GENERATED_RE so a /sound read while
# bonded recognises the config as JTS-generated. The state path is follower-specific so
# the driver-domain compile never clobbers the solo baseline profile state at
# state_paths.DEFAULT_BASELINE_PROFILE_STATE_PATH, which the unbond restore re-applies.
FOLLOWER_CONFIG_PATH = str(CANONICAL_CAMILLA_CONFIG_DIR / "grouping_follower.yml")
FOLLOWER_STATE_PATH = "/var/lib/jasper/active_speaker_follower_profile.json"

# Persistent prior-config stash. NOT /run: the unwind may happen many boots after the
# bond formed. A config PATH, never a secret.
FOLLOWER_PRIOR_STASH = "/var/lib/jasper/grouping-follower-prior-camilla.txt"

REGEN_SOURCE = "grouping-follower"
RESTORE_SOURCE = "grouping-follower-restore"

# A single active follower has ONE set of drivers, so it plays one inter-speaker
# channel: a side or a clip-safe mono sum. "stereo" is NOT a single-box pick.
_CHANNEL_TO_PROGRAM = {"left": "left", "right": "right", "mono": "mono"}


class ActiveFollowerError(RuntimeError):
    """An active follower could not be wired safely: do not bond. ``reason`` is a short
    stable token for the endpoint status."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def program_channel_for(channel: str) -> str:
    """Map a bond ``channel`` to a driver-domain program-channel. PURE.

    Raises :class:`ActiveFollowerError` for ``stereo`` and anything else."""
    program = _CHANNEL_TO_PROGRAM.get(channel)
    if program is None:
        raise ActiveFollowerError(
            "channel_not_single_box_pick",
            f"active follower channel must be one of {sorted(_CHANNEL_TO_PROGRAM)}, "
            f"not {channel!r} (a single active speaker plays one inter-speaker "
            "channel; pick a side or mono in the pair wizard)",
        )
    return program


async def precheck_active_follower(
    cfg: GroupingConfig, *, validate=None,
) -> str:
    """Emit + RE-PROVE the active follower's driver-domain config: the fail-closed GATE,
    with no CamillaDSP I/O.

    Returns the written config path; raises :class:`ActiveFollowerError` on any
    fail-closed condition. The reconciler runs this BEFORE it tears down the solo path,
    so a follower that cannot be made safe falls back to solo active.
    """
    from jasper.active_speaker.profile import ActiveSpeakerConfigError
    from .active_profile import build_grouped_profile  # lazy: optional tuning dependencies
    from jasper.active_speaker.graph.bass_extension import classify_bass_extension_graph
    from jasper.output.topology_store import load_output_topology_strict  # lazy: test_multiroom_follower_config pins the store lookup

    program_channel = program_channel_for(cfg.channel)

    # STRICT topology load: on a corrupt topology a fail-SOFT loader would hand the
    # re-proof an empty draft (requires_roleful_graph=False), and a flat full-range graph
    # would then RE-PROVE as allowed.
    try:
        topology = load_output_topology_strict()
    except OutputTopologyError as exc:
        raise ActiveFollowerError(
            "topology_unreadable",
            "active follower cannot re-prove its graph — output topology is "
            f"missing/corrupt ({exc}); refusing to bond (no full-range emit)",
        ) from exc
    try:
        candidate = build_grouped_profile(
            topology,
            state_path=FOLLOWER_STATE_PATH,
            config_path=FOLLOWER_CONFIG_PATH,
            program_channel=program_channel,
            trim_db=cfg.trim_db,
            validate=validate,
        )
    except ActiveSpeakerConfigError as exc:
        raise ActiveFollowerError(
            "driver_domain_emit_refused",
            "active follower driver-domain graph refused at the emit gate "
            f"(no full-range emit to a tweeter): {exc}",
        ) from exc
    if not candidate.get("permissions", {}).get("may_apply"):
        codes = [
            i.get("code") for i in candidate.get("issues", [])
            if isinstance(i, dict)
        ]
        raise ActiveFollowerError(
            "baseline_not_ready",
            "active follower has no ready driver-domain baseline to relocate "
            f"(status={candidate.get('status')}, issues={codes}); commission "
            "this speaker as an active speaker before bonding it",
        )

    graph = classify_bass_extension_graph(
        topology,
        evidence_source="desired",
        graph_text=Path(FOLLOWER_CONFIG_PATH).read_text(encoding="utf-8"),
        applied_baseline_state=candidate,
    )
    if (
        not graph.allowed
        or graph.classification != GRAPH_DRIVER_DOMAIN_BASELINE
    ):
        codes = [
            issue.get("code")
            for issue in graph.issues
            if isinstance(issue, dict)
        ]
        raise ActiveFollowerError(
            "graph_unprovable",
            "active follower driver-domain graph failed whole-graph re-proof "
            f"(classification={graph.classification}, issues={codes}); refusing "
            "to bond (no full-range emit)",
        )
    return FOLLOWER_CONFIG_PATH


async def apply_prebuilt_follower_config(*, camilla_factory=role_stash.camilla) -> str:
    """Swap CamillaDSP to the pre-checked driver-domain config + stash the prior
    solo-active config for the unwind.

    Call ONLY after :func:`precheck_active_follower`, and after snapclient is feeding the
    grouping ring, so CamillaDSP locks at once.
    """
    from jasper.camilla.apply import apply_dsp_config, dsp_writer_lock

    from jasper.route.grouping_ring import GROUPING_RING_PCM

    cam = camilla_factory()
    async with dsp_writer_lock(
        Path(FOLLOWER_CONFIG_PATH).parent,
        source=REGEN_SOURCE,
    ):
        current = await cam.get_config_file_path(best_effort=True)
        await apply_dsp_config(
            source=REGEN_SOURCE,
            candidate_path=FOLLOWER_CONFIG_PATH,
            load_config=lambda p: cam.set_config_file_path(p, best_effort=False),
            get_current_config_path=lambda: cam.get_config_file_path(
                best_effort=True,
            ),
        )
        try:
            await prove_live_bass_extension_graph(
                cam,
                expected_config_path=FOLLOWER_CONFIG_PATH,
                expected_classification=GRAPH_DRIVER_DOMAIN_BASELINE,
            )
        except RuntimeError as exc:
            if current and current != FOLLOWER_CONFIG_PATH:
                await apply_dsp_config(
                    source=f"{REGEN_SOURCE}-proof-rollback",
                    candidate_path=current,
                    load_config=lambda p: cam.set_config_file_path(
                        p, best_effort=False
                    ),
                    get_current_config_path=lambda: cam.get_config_file_path(
                        best_effort=True
                    ),
                )
            raise ActiveFollowerError(
                "graph_unprovable",
                # Interpolated, not just chained: reconcile logs `error=<exception>`,
                # which renders str(e) and never walks __cause__.
                "active follower driver-domain graph failed canonical live "
                f"re-proof: {exc}",
            ) from exc
        # Never the follower config itself.
        if current and current != FOLLOWER_CONFIG_PATH:
            role_stash.write_stash(current, FOLLOWER_PRIOR_STASH)
    log_event(
        logger,
        "multiroom.camilla_apply",
        result="active_follower",
        path=FOLLOWER_CONFIG_PATH,
        capture=GROUPING_RING_PCM,
        prior=current or "(none)",
    )
    return FOLLOWER_CONFIG_PATH


async def restore_active_camilla_solo(
    *,
    camilla_factory=role_stash.camilla,
    stash_path: str = FOLLOWER_PRIOR_STASH,
    own_config_path: str = FOLLOWER_CONFIG_PATH,
    apply_source: str = RESTORE_SOURCE,
    log_kind: str = "active_follower",
) -> str | None:
    """Restore the always-on CamillaDSP (camilla#1) to a RE-PROVEN solo-active baseline:
    the shared unwind ladder of the active follower and active leader arms.

    Returns the applied path, or None when there is nothing to restore. Order: the
    stashed prior config, else the durable solo active baseline YAML. Each candidate is
    RE-PROVEN against the saved topology before it is loaded. **Never a passive graph**:
    a flat config on an active sink is the full-range-to-tweeter hazard, and the file on
    disk could be corrupted or replaced, so this is enforced AT LOAD. If no candidate is
    provable, CamillaDSP is left on its current (safe) graph. Raises on a failed apply
    (stash kept; the next reconcile retries).

    ``own_config_path`` is the arm's own graph, never a restore candidate. ``log_kind``
    and ``apply_source`` keep the two arms distinguishable in the journal.
    """
    from jasper.active_speaker.graph_selector import safe_graph_for_current_topology
    from jasper.camilla.apply import apply_dsp_config, dsp_writer_lock
    from jasper.output.topology_store import load_output_topology_strict  # lazy: test_multiroom_follower_config pins the store lookup

    cam = camilla_factory()
    async with dsp_writer_lock(
        Path(own_config_path).parent,
        source=apply_source,
    ):
        current = await cam.get_config_file_path(best_effort=True)
        stash = role_stash.read_stash(stash_path)

        if not stash and current != own_config_path:
            # Never a bonded active endpoint: no churn.
            return None

        # STRICT topology load, as in precheck_active_follower. On an unreadable
        # topology, load nothing.
        try:
            topology = load_output_topology_strict()
        except OutputTopologyError as exc:
            log_event(
                logger,
                "multiroom.camilla_apply",
                result=f"{log_kind}_restore_topology_unreadable",
                error=str(exc),
                current=current or "(none)",
                level=logging.WARNING,
            )
            return None

        # The stash first, then the durable baseline; neither may be our endpoint graph.
        options: list[tuple[str, str]] = []
        if stash and stash != own_config_path and Path(stash).exists():
            options.append((stash, "stash"))
        durable = baseline_config_path()
        if durable.exists() and str(durable) != own_config_path:
            options.append((str(durable), "durable_baseline"))

        candidate: str | None = None
        via = ""
        for cand, cand_via in options:
            decision = safe_graph_for_current_topology(
                topology,
                current_config_path=cand,
                consider_applied_baseline=False,
            )
            graph = decision.current_graph
            if (
                graph is not None
                and graph.allowed
                and decision.selected_config_path == cand
            ):
                candidate, via = cand, cand_via
                break
            if graph is None:
                codes = [
                    issue.get("code")
                    for issue in decision.issues
                    if isinstance(issue, dict)
                ]
                classification = "unavailable"
            else:
                codes = [
                    issue.get("code")
                    for issue in graph.issues
                    if isinstance(issue, dict)
                ]
                classification = graph.classification
            log_event(
                logger,
                "multiroom.camilla_apply",
                result=f"{log_kind}_restore_skip_unsafe",
                candidate=cand,
                via=cand_via,
                classification=classification,
                issues=codes,
                level=logging.WARNING,
            )

        if candidate is None:
            # Clear the dead stash while ownership still excludes writers.
            log_event(
                logger,
                "multiroom.camilla_apply",
                result=f"{log_kind}_restore_unavailable",
                current=current or "(none)",
                level=logging.WARNING,
            )
            role_stash.clear_stash(stash_path)
            return None

        await apply_dsp_config(
            source=apply_source,
            candidate_path=candidate,
            load_config=lambda p: cam.set_config_file_path(p, best_effort=False),
            get_current_config_path=lambda: cam.get_config_file_path(
                best_effort=True,
            ),
        )
        try:
            await prove_live_bass_extension_graph(
                cam,
                expected_config_path=candidate,
                expected_classification=GRAPH_APPROVED_ACTIVE_RUNTIME,
            )
        except RuntimeError as exc:
            if current and current != candidate:
                await apply_dsp_config(
                    source=f"{apply_source}-proof-rollback",
                    candidate_path=current,
                    load_config=lambda p: cam.set_config_file_path(
                        p, best_effort=False
                    ),
                    get_current_config_path=lambda: cam.get_config_file_path(
                        best_effort=True
                    ),
                )
            raise ActiveFollowerError(
                "restore_graph_unprovable",
                # In the message, not only chained: see `graph_unprovable` above.
                f"restored solo graph failed canonical live re-proof: {exc}",
            ) from exc
        role_stash.clear_stash(stash_path)
    log_event(
        logger,
        "multiroom.camilla_apply",
        result=f"{log_kind}_solo_restored",
        path=candidate,
        via=via,
    )
    return candidate


async def prove_live_bass_extension_graph(
    cam,
    *,
    expected_config_path: str | Path,
    expected_classification: str,
    settle_timeout_s: float = 2.0,
):
    """Canonical live graph/profile proof shared by both active bond roles."""

    from jasper.active_speaker.state_paths import baseline_profile_state_path
    from jasper.active_speaker.graph.bass_extension import (
        classify_active_bass_extension_graph,
    )
    from jasper.output.topology_store import load_output_topology_strict  # lazy: test_multiroom_follower_config pins the store lookup

    deadline = asyncio.get_running_loop().time() + settle_timeout_s
    while True:
        proof = await classify_active_bass_extension_graph(
            load_output_topology_strict(),
            statefile_path=camilla_statefile(),
            read_active_graph_text=lambda: cam.get_active_config_raw(best_effort=False),
            canonicalize_graph_text=lambda raw: cam.normalize_config_raw(
                raw, best_effort=False
            ),
            applied_baseline_path=baseline_profile_state_path(),
        )
        if (
            proof.allowed
            and proof.config_path == str(expected_config_path)
            and proof.classification == expected_classification
        ):
            return proof
        unsettled = (
            proof.allowed and proof.config_path != str(expected_config_path)
        ) or any(
            issue.get("code") == "bass_extension_active_snapshot_unstable"
            for issue in proof.issues
        )
        # Reload acknowledges the requested path before the running graph and the
        # persisted statefile switch.
        if unsettled and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
            continue
        issue = proof.issues[0] if proof.issues else {}
        code = issue.get("code") or proof.classification
        # The issue codes are coarse; the message names which one actually happened.
        detail = issue.get("message") or ""
        raise RuntimeError(
            "live bass-extension graph proof failed: "
            f"{code} (path={proof.config_path!r}, "
            f"classification={proof.classification!r})"
            + (f": {detail}" if detail else "")
        )


async def restore_active_follower_solo(*, camilla_factory=role_stash.camilla) -> str | None:
    """Unwind an active follower's CamillaDSP back to its solo-active baseline. The paths
    are read from the module globals at call time, so a test redirect is honoured."""
    return await restore_active_camilla_solo(
        camilla_factory=camilla_factory,
        stash_path=FOLLOWER_PRIOR_STASH,
        own_config_path=FOLLOWER_CONFIG_PATH,
    )


def precheck_active_follower_sync(cfg: GroupingConfig) -> str:
    return asyncio.run(precheck_active_follower(cfg))


def apply_prebuilt_follower_config_sync() -> str:
    return asyncio.run(apply_prebuilt_follower_config())


def restore_active_follower_solo_sync() -> str | None:
    return asyncio.run(restore_active_follower_solo())
