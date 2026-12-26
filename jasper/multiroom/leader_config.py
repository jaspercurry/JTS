# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Bonded-leader CamillaDSP apply and solo restore for the grouping reconciler.

The solo config path is stashed persistently at bond time, because a bond
survives reboots. Restore with nothing to restore is a no-op, so a solo
reconcile never churns CamillaDSP; the stash is cleared only after a restore
succeeds. A hand-rolled CamillaDSP config is never rewritten. Entry points
raise; the reconciler logs ``camilla_failed`` and keeps managing units.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from jasper.camilla.config_contract import (
    devices_playback_is_pipe,
    read_camilla_devices_config,
)
from jasper.platform.paths import CANONICAL_CAMILLA_CONFIG_DIR
from jasper.platform.log_event import log_event
from jasper.grouping.config import GroupingConfig
from jasper.grouping.member_config import member_camilla_kwargs
from . import role_stash
from jasper.grouping.snapfifo import SNAPFIFO
from jasper.output.topology_store import load_output_topology_strict

logger = logging.getLogger(__name__)

# Both names are registered in the sound module's _JTS_GENERATED_RE, so a /sound apply
# while bonded recognises them as JTS-generated, preserves their room PEQs, and
# regenerates THROUGH the member policy instead of refusing.
BONDED_CONFIG_PATH = str(CANONICAL_CAMILLA_CONFIG_DIR / "grouping_leader.yml")
SOLO_RESTORE_PATH = str(CANONICAL_CAMILLA_CONFIG_DIR / "grouping_solo_restore.yml")

# Persistent prior-config stash. NOT /run: the unwind may happen many boots after the
# bond formed. A config PATH, never a secret.
PRIOR_STASH = "/var/lib/jasper/grouping-prior-camilla.txt"

REGEN_SOURCE = "grouping-reconcile"


def _is_pipe_config(path: str) -> bool:
    """True when the config AT ``path`` writes the snapserver FIFO: such a path is never
    stashed and never restored. Unreadable resolves to False."""
    return devices_playback_is_pipe(read_camilla_devices_config(path) or {}, SNAPFIFO)


def restore_action(
    *, stash: str | None, stash_usable: bool, bonded_active: bool,
) -> str:
    """The unwind-ladder decision. PURE.

    ``stash_usable`` means the stashed path exists AND is a genuinely SOLO config. The
    content check is load-bearing: a /sound save WHILE BONDED regenerates that wizard's own
    config file (sound_current.yml) PIPE-shaped, so a path that was solo when stashed can be
    pipe-shaped by unwind time. Restoring it would point camilla at a FIFO whose creator
    (snapserver) is stopped: a restart-flapping core audio unit.

    Returns one of:
      - ``"none"``     — nothing to restore; MUST be a no-op upstream.
      - ``"stash"``    — apply the stashed prior config (verified solo).
      - ``"re_emit"``  — stash missing/gone/pipe-shaped: re-emit a solo config from the
                         saved profile and apply that.
    """
    if not stash and not bonded_active:
        return "none"
    if stash and stash_usable:
        return "stash"
    return "re_emit"


async def apply_bonded_leader_config(
    cfg: GroupingConfig, *, camilla_factory=role_stash.camilla,
) -> str:
    """Regenerate + apply the bonded-leader pipe config. Returns the applied path; raises on
    failure.

    Room PEQs are preserved from the active config, custom configs are refused (same as
    /sound), and the member policy supplies the pipe sink.
    """
    from jasper.camilla.apply import apply_dsp_config
    from jasper.active_speaker.graph.emit.flat import BASE_CONFIG_PATH
    from jasper.active_speaker.tune.apply.carrier import carrier_for_loaded_config
    from jasper.sound.profile import load_profile
    from jasper.sound.settings import load_sound_settings, output_trim_db

    cam = camilla_factory()
    current = await cam.get_config_file_path(best_effort=True)

    def _prepare() -> dict[str, int]:
        profile = load_profile()
        settings = load_sound_settings()
        # Same graph-carrier dispatch as /sound: preserve a JTS-generated config's room
        # PEQs, refuse a roleful/custom config rather than silently rewrite it into the
        # pipe, and treat a missing/flat current as the base.
        carrier = carrier_for_loaded_config(
            current or str(BASE_CONFIG_PATH), config_dir=CANONICAL_CAMILLA_CONFIG_DIR
        )
        result = carrier.reemit(
            profile,
            out_path=BONDED_CONFIG_PATH,
            profile_id=f"grouping-{cfg.bond_id or 'bond'}",
            output_trim_db=output_trim_db(profile, settings),
            member_kwargs=member_camilla_kwargs(cfg),
        )
        return {"room_peq_count": result.room_peq_count}

    await apply_dsp_config(
        source=REGEN_SOURCE,
        candidate_path=BONDED_CONFIG_PATH,
        prepare=_prepare,
        load_config=lambda p: cam.set_config_file_path(p, best_effort=False),
        get_current_config_path=lambda: cam.get_config_file_path(
            best_effort=True,
        ),
    )
    # Stash ONLY a genuinely SOLO config, see restore_action. A pipe-shaped current leaves
    # any existing stash alone: it may still name the true pre-bond solo config.
    if (
        current
        and current != BONDED_CONFIG_PATH
        and not _is_pipe_config(current)
    ):
        role_stash.write_stash(current, PRIOR_STASH)
    log_event(
        logger,
        "multiroom.camilla_apply",
        result="bonded",
        path=BONDED_CONFIG_PATH,
        prior=current or "(none)",
    )
    return BONDED_CONFIG_PATH


async def restore_solo_config(*, camilla_factory=role_stash.camilla) -> str | None:
    """Unwind CamillaDSP to a solo config per the restore ladder.

    Returns the applied path, or None when there was nothing to do. Raises on a failed apply
    (stash kept; the next reconcile retries).
    """
    from jasper.camilla.apply import apply_dsp_config
    from jasper.active_speaker.graph.emit.flat import (
        FlatChannelPlan,
        emit_sound_config,
        extract_room_peqs_from_config,
        flat_graph_channel_plan,
        is_jts_generated_config,
    )
    from jasper.sound.profile import load_profile
    from jasper.sound.settings import load_sound_settings, output_trim_db

    stash = role_stash.read_stash(PRIOR_STASH)
    cam = camilla_factory()
    current = await cam.get_config_file_path(best_effort=True)
    action = restore_action(
        stash=stash,
        stash_usable=bool(
            stash and Path(stash).exists() and not _is_pipe_config(stash)
        ),
        bonded_active=(current == BONDED_CONFIG_PATH),
    )
    if action == "none":
        return None

    if action == "stash" and stash:
        candidate = stash
        prepare = None
    else:  # re_emit
        candidate = SOLO_RESTORE_PATH

        def prepare() -> dict[str, int]:
            profile = load_profile()
            settings = load_sound_settings()
            peqs = (
                extract_room_peqs_from_config(current)
                if current
                and is_jts_generated_config(current, config_dir=CANONICAL_CAMILLA_CONFIG_DIR)
                else []
            )
            # Deliberately NOT routed through the graph carrier: un-bonding must always
            # succeed, and a carrier refusal here would strand the speaker on the bonded
            # pipe config. Safe because the reconciler takes this path only on a box that
            # is not an active speaker, so `current` is never a roleful graph. No member
            # kwargs: this IS the un-bonding.
            #
            # Lenient is not blind (#2179): the box gets its own DAC back, so the outputs
            # the topology declines must be muted and a mono cabinet's one output must
            # carry the folded program.
            def emit(plan: FlatChannelPlan) -> None:
                emit_sound_config(
                    profile,
                    room_peqs=peqs,
                    out_path=SOLO_RESTORE_PATH,
                    profile_id="grouping-solo-restore",
                    output_trim_db=output_trim_db(profile, settings),
                    muted_outputs=plan.muted_outputs,
                    mono_fold_output=plan.mono_fold_output,
                )

            # The plan adds two ways to raise, both a ValueError: an unreadable topology
            # (OutputTopologyError) and an inconsistent plan. NEITHER may strand the speaker
            # on the pipe config, so the fallback is the empty plan. A write failure is
            # deliberately NOT caught: the fallback writes the same file.
            #
            # Loaded strictly HERE so a CORRUPT topology is disclosed instead of silently
            # degrading. A MISSING one yields the empty plan quietly.
            try:
                emit(flat_graph_channel_plan(load_output_topology_strict()))
            except ValueError as exc:
                log_event(
                    logger,
                    "multiroom.camilla_apply",
                    result="solo_restore_unplanned",
                    path=SOLO_RESTORE_PATH,
                    error=type(exc).__name__,
                )
                emit(FlatChannelPlan())
            return {"room_peq_count": len(peqs)}

    await apply_dsp_config(
        source=REGEN_SOURCE,
        candidate_path=candidate,
        prepare=prepare,
        load_config=lambda p: cam.set_config_file_path(p, best_effort=False),
        get_current_config_path=lambda: cam.get_config_file_path(
            best_effort=True,
        ),
    )
    role_stash.clear_stash(PRIOR_STASH)
    log_event(
        logger,
        "multiroom.camilla_apply",
        result="solo_restored",
        path=candidate,
        via=action,
    )
    return candidate


def active_leader_pipe_path() -> str:
    """``SNAPFIFO`` when the ACTIVE CamillaDSP config writes the snapserver pipe, else
    ``""``. The producer-liveness signal for runtime health, never a mirror of env intent:
    CamillaDSP's own statefile names the loaded config. Any read failure resolves to
    ``""`` (degraded, fail visible)."""
    from jasper.active_speaker.graph.proof.loaded_graph import read_camilla_statefile_config_path

    devices = read_camilla_devices_config(read_camilla_statefile_config_path()) or {}
    return SNAPFIFO if devices_playback_is_pipe(devices, SNAPFIFO) else ""


def apply_bonded_leader_config_sync(cfg: GroupingConfig) -> str:
    return asyncio.run(apply_bonded_leader_config(cfg))


def restore_solo_config_sync() -> str | None:
    return asyncio.run(restore_solo_config())
