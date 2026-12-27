# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Active-leader CamillaDSP arm: camilla#1 bakes the program, camilla#2 runs the crossover.

camilla#2 (``:1235``) runs this box's follower endpoint config on the
round-tripped grouping ring; the seam is music-only (leader TTS stays on
fan-in). Either config failing its re-proof refuses the bond. The never
full-range-to-a-tweeter guarantee for an armed camilla#2 rests on the
arm-time statefile re-seed. See ADR-0123.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError
from jasper.active_speaker.graph.proof.verdict import (
    GRAPH_DRIVER_DOMAIN_BASELINE,
    GRAPH_PROGRAM_BAKE_PIPE,
)
from jasper.active_speaker.graph.ring_wire import capture_kwargs_for_coupling
from jasper.camilla import apply as dsp_apply
from jasper.fanin.coupling import capture_half
from jasper.platform.atomic_io import CONFIG_FILE_MODE, atomic_write_text
from jasper.platform.paths import CANONICAL_CAMILLA_CONFIG_DIR, crossover_statefile
from jasper.platform.log_event import log_event
from . import follower_config, role_stash
from jasper.grouping.config import GroupingConfig
from jasper.output import topology_store
from .follower_config import program_channel_for
from jasper.output.topology import OutputTopologyError
from jasper.sound import profile as sound_profile, settings as sound_settings

logger = logging.getLogger(__name__)

# Leader-specific paths, so nothing here clobbers the solo baseline profile state at
# state_paths.DEFAULT_BASELINE_PROFILE_STATE_PATH (the unbond restore re-applies that
# baseline) or the active-FOLLOWER arm's files.
LEADER_BAKE_CONFIG_PATH = str(CANONICAL_CAMILLA_CONFIG_DIR / "grouping_active_leader_bake.yml")
CROSSOVER_CONFIG_PATH = str(
    CANONICAL_CAMILLA_CONFIG_DIR / "grouping_active_leader_crossover.yml"
)
CROSSOVER_STATE_PATH = "/var/lib/jasper/active_leader_crossover_profile.json"

# Persistent prior-config stash for camilla#1's solo-active baseline. NOT /run: the
# unwind may happen many boots after the bond formed. A config PATH, never a secret.
LEADER_BAKE_PRIOR_STASH = "/var/lib/jasper/grouping-active-leader-prior-camilla.txt"

REGEN_SOURCE = "grouping-active-leader-bake"
RESTORE_SOURCE = "grouping-active-leader-restore"
RESTORE_LOG_KIND = "active_leader"


class ActiveLeaderError(RuntimeError):
    def __init__(self, reason: str, message: str, *, issues: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.reason = reason
        self.issues = issues


async def precheck_active_leader(
    cfg: GroupingConfig, *, validate=None,
) -> tuple[str, str]:
    """Emit + RE-PROVE camilla#1's program bake AND camilla#2's driver-domain config:
    the fail-closed GATE, with no CamillaDSP I/O and no systemctl.

    Returns ``(bake_path, crossover_path)``; raises :class:`ActiveLeaderError` on any
    fail-closed condition. The reconciler runs this BEFORE it tears down the solo
    path, so a leader that cannot be made safe falls back to solo active and keeps
    playing its own content.
    """
    from .active_profile import build_grouped_profile  # lazy: import cost
    from jasper.active_speaker.graph.emit.program_bake import emit_active_speaker_program_bake_config  # lazy: import cost
    from jasper.active_speaker.graph.proof.dynamic_bass import classify_bass_extension_graph  # lazy: import cost

    # Re-raise the shared channel pick's follower-flavoured error as this arm's type;
    # the ``reason`` token is role-neutral.
    try:
        program_channel = program_channel_for(cfg.channel)
    except follower_config.ActiveFollowerError as exc:
        raise ActiveLeaderError(exc.reason, str(exc)) from exc

    # Without snapserver there is no FIFO reader for camilla#1's bake, so the bake
    # cannot release the active-content ring, and an armed camilla#2 would fight
    # camilla#1 for it. Refuse up front; the reconciler's step-5 gates are the
    # runtime backstop.
    for binary in ("snapserver", "snapclient"):
        if shutil.which(binary) is None:
            raise ActiveLeaderError(
                "snapcast_unavailable",
                f"{binary} is not installed — an active leader cannot host the "
                "wireless pair; refusing to bond (no camilla#1/#2 DAC conflict)",
            )

    # STRICT topology load: on a corrupt topology a fail-SOFT loader would hand both
    # re-proofs an empty draft (requires_roleful_graph=False), and a flat full-range
    # graph would then RE-PROVE as allowed.
    try:
        topology = topology_store.load_output_topology_strict()
    except OutputTopologyError as exc:
        raise ActiveLeaderError(
            "topology_unreadable",
            "active leader cannot re-prove its graphs — output topology is "
            f"missing/corrupt ({exc}); refusing to bond (no full-range emit)",
        ) from exc

    try:
        candidate = build_grouped_profile(
            topology,
            state_path=CROSSOVER_STATE_PATH,
            config_path=CROSSOVER_CONFIG_PATH,
            program_channel=program_channel,
            trim_db=cfg.trim_db,
            validate=validate,
        )
    except ActiveSpeakerConfigError as exc:
        raise ActiveLeaderError(
            "driver_domain_emit_refused",
            "active leader camilla#2 driver-domain graph refused at the emit "
            f"gate (no full-range emit to a tweeter): {exc}",
        ) from exc
    if not candidate.get("permissions", {}).get("may_apply"):
        refusal_codes = [
            code for issue in candidate.get("issues", [])
            if isinstance(issue, dict) and isinstance(code := issue.get("code"), str)
        ]
        raise ActiveLeaderError(
            "baseline_not_ready",
            "active leader has no ready driver-domain baseline for camilla#2 "
            f"(status={candidate.get('status')}, issues={refusal_codes}); commission "
            "this speaker as an active speaker before leading a bond",
            issues=tuple(refusal_codes),
        )
    crossover_graph = classify_bass_extension_graph(
        topology,
        evidence_source="desired",
        graph_text=Path(CROSSOVER_CONFIG_PATH).read_text(encoding="utf-8"),
        applied_baseline_state=candidate,
    )
    if (
        not crossover_graph.allowed
        or crossover_graph.classification != GRAPH_DRIVER_DOMAIN_BASELINE
    ):
        codes = [
            issue.get("code")
            for issue in crossover_graph.issues
            if isinstance(issue, dict)
        ]
        raise ActiveLeaderError(
            "crossover_graph_unprovable",
            "active leader camilla#2 driver-domain graph failed whole-graph "
            f"re-proof (classification={crossover_graph.classification}, "
            f"issues={codes}); refusing to bond (no full-range emit)",
        )

    # 2. camilla#1 program bake (Layer C + headroom, File -> SNAPFIFO,
    #    enable_rate_adjust=False). Once this graph is loaded, /sound may re-emit its
    #    program domain through the graph carrier, but only while grouping state still
    #    resolves to the same pipe sink. room_peqs is empty because a tune with room
    #    filters never gets here: build_grouped_profile refuses every filter before
    #    the split but the headroom.
    profile = sound_profile.load_profile()
    settings = sound_settings.load_sound_settings()
    # CAPTURE HALF ONLY: this sink is a `File` at SNAPFIFO and the emitter takes no
    # playback parameter.
    bake_capture_kwargs = capture_half(capture_kwargs_for_coupling())
    bake_text = emit_active_speaker_program_bake_config(
        profile,
        room_peqs=[],
        output_trim_db=sound_settings.output_trim_db(profile, settings),
        profile_id=f"grouping-{cfg.bond_id or 'bond'}",
        # mypy cannot narrow a ``**`` splat to the two keys it carries.
        **bake_capture_kwargs,  # type: ignore[arg-type]
    )
    atomic_write_text(LEADER_BAKE_CONFIG_PATH, bake_text, mode=CONFIG_FILE_MODE)
    bake_graph = classify_bass_extension_graph(
        topology,
        evidence_source="desired",
        graph_text=bake_text,
        applied_baseline_state={},
    )
    if not bake_graph.allowed:
        raise ActiveLeaderError(
            "bake_graph_unprovable",
            "active leader program-bake graph failed pre-publication re-proof",
        )
    return LEADER_BAKE_CONFIG_PATH, CROSSOVER_CONFIG_PATH


async def apply_active_leader_bake(*, camilla_factory=role_stash.camilla) -> str:
    """Swap camilla#1 to the pre-checked program bake (the wire feed) + stash the prior
    solo-active config for the unwind.

    Call ONLY after :func:`precheck_active_leader`, and after snapserver is up: a FIFO
    write-open blocks until a reader exists.
    """
    cam = camilla_factory()
    async with dsp_apply.dsp_writer_lock(source=REGEN_SOURCE):
        current = await cam.get_config_file_path(best_effort=True)
        await dsp_apply.apply_dsp_config(
            source=REGEN_SOURCE,
            candidate_path=LEADER_BAKE_CONFIG_PATH,
            load_config=lambda p: cam.set_config_file_path(p, best_effort=False),
            get_current_config_path=lambda: cam.get_config_file_path(
                best_effort=True,
            ),
        )
        try:
            await follower_config.prove_live_bass_extension_graph(
                cam,
                expected_config_path=LEADER_BAKE_CONFIG_PATH,
                expected_classification=GRAPH_PROGRAM_BAKE_PIPE,
            )
        except RuntimeError as exc:
            if current and current != LEADER_BAKE_CONFIG_PATH:
                await dsp_apply.apply_dsp_config(
                    source=f"{REGEN_SOURCE}-proof-rollback",
                    candidate_path=current,
                    load_config=lambda p: cam.set_config_file_path(
                        p, best_effort=False
                    ),
                    get_current_config_path=lambda: cam.get_config_file_path(
                        best_effort=True
                    ),
                )
            raise ActiveLeaderError(
                "bake_graph_unprovable",
                # Interpolated, not just chained: reconcile logs `error=<exception>`,
                # which renders str(e) and never walks __cause__.
                "active leader program-bake graph failed canonical live "
                f"re-proof: {exc}",
            ) from exc
        # Never the bake itself.
        if current and current != LEADER_BAKE_CONFIG_PATH:
            role_stash.write_stash(current, LEADER_BAKE_PRIOR_STASH)
    log_event(
        logger,
        "multiroom.camilla_apply",
        result="active_leader_bake",
        path=LEADER_BAKE_CONFIG_PATH,
        prior=current or "(none)",
    )
    return LEADER_BAKE_CONFIG_PATH


def seed_crossover_statefile(
    *, config_path: str | None = None, statefile: str | None = None,
) -> str:
    """RE-SEED camilla#2's statefile to load the re-proven driver-domain config, before
    the reconciler ``systemctl enable --now``-s the crossover unit.

    The install seed can be flat, so the never-full-range-to-a-tweeter guarantee for
    an ARMED camilla#2 rests on THIS re-seed. Returns the statefile path written.
    """
    from jasper.active_speaker.tune.apply.select import write_camilla_statefile  # lazy: import cost

    target_config = config_path or CROSSOVER_CONFIG_PATH
    target_statefile = str(crossover_statefile(statefile))
    write_camilla_statefile(target_statefile, target_config)
    log_event(
        logger,
        "multiroom.camilla_apply",
        result="active_leader_crossover_seeded",
        statefile=target_statefile,
        config=target_config,
    )
    return target_statefile


async def restore_active_leader_solo(*, camilla_factory=role_stash.camilla) -> str | None:
    """Unwind an active leader's camilla#1 back to its solo-active baseline, through
    :func:`jasper.multiroom.follower_config.restore_active_camilla_solo` with the
    leader's paths, read from the module globals at call time so a test redirect is
    honoured. The reconciler owns disabling the camilla#2 UNIT.
    """
    return await follower_config.restore_active_camilla_solo(
        camilla_factory=camilla_factory,
        stash_path=LEADER_BAKE_PRIOR_STASH,
        own_config_path=LEADER_BAKE_CONFIG_PATH,
        apply_source=RESTORE_SOURCE,
        log_kind=RESTORE_LOG_KIND,
    )


def precheck_active_leader_sync(cfg: GroupingConfig) -> tuple[str, str]:
    return asyncio.run(precheck_active_leader(cfg))


def apply_active_leader_bake_sync() -> str:
    return asyncio.run(apply_active_leader_bake())


def restore_active_leader_solo_sync() -> str | None:
    return asyncio.run(restore_active_leader_solo())
