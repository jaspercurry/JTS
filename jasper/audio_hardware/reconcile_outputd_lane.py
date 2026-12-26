# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""outputd's runtime lane, as the reconcile pass writes it into the
outputd.env stage: the DAC-edge format, the backend of a single or parked
DAC, and the active lane."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jasper.fanin.coupling import OUTPUTD_ACTIVE_LANE_ENV_VAR
from jasper.platform.atomic_io import EnvKeyAction as EnvAction
from jasper.platform.env_file import read_env_file

if TYPE_CHECKING:
    from jasper.audio_hardware.reconcile import Pass


def active_lane_channels_for_dac(run: Pass, dac_id: str) -> tuple[int | None, bool]:
    """A recognized single DAC's active-lane channel CAP, and whether the
    registry ITSELF answered "this DAC declares no active lane".

    ``(n, False)`` the cap, ``(None, True)`` the registry's own "no active
    lane", ``(None, False)`` no answer: the probe failed. The last two need
    different remedies."""
    if not dac_id:
        return None, False
    try:
        # lazy: patch target — the tests replace it on the source
        # module, which only a per-call import sees.
        from jasper.output.dac import (
            active_outputd_lane_channels_for,
            is_known_profile_id,
        )

        width = active_outputd_lane_channels_for(dac_id)
        known = is_known_profile_id(dac_id)
    # noqa reason: three-valued by design — a probe that failed for any reason
    # answers "no answer", which the caller reports as the transient it is.
    except Exception:  # noqa: BLE001
        run.mark_degraded()
        return None, False
    if width:
        return int(width), False
    return None, bool(known)


def final_edge_format_for_dac(run: Pass, dac_id: str) -> str:
    """A recognized DAC's declared final-edge ALSA format (ADR-0235 R1). Empty
    when the registry cannot answer."""
    if not dac_id:
        return ""
    try:
        # lazy: patch target — the tests replace it on the source
        # module, which only a per-call import sees.
        from jasper.output.dac import final_edge_format_for

        fmt = final_edge_format_for(dac_id)
    # noqa reason: any failure preserves the previous edge format; writing a
    # guess would silently narrow a wide DAC edge.
    except Exception:  # noqa: BLE001
        run.mark_degraded()
        return ""
    return fmt or ""


def dac_format_actions_for_recognized(
    run: Pass, dac_id: str
) -> tuple[list[EnvAction], str]:
    """A recognized DAC's declared edge format as env actions, plus the format
    the file will state. NO actions when the registry probe is unavailable.

    Empty is a MEANINGFUL value on the format key (outputd reads it as
    S16_LE), so writing it on a lost probe would silently NARROW a wide
    edge. Preserving the previous value is the loud option: on a same-pass id
    change the stale value parks outputd at exit 78.
    """
    dac_format = final_edge_format_for_dac(run, dac_id)
    if not dac_format:
        preserved = read_env_file(run.outputd_env_target).get(
            "JASPER_OUTPUTD_DAC_FORMAT", ""
        )
        run.log(
            "dac_format_skip",
            reason="registry_probe_unavailable",
            dac_id=dac_id,
            preserved=preserved or "absent",
            outputd_env=run.outputd_env_file,
        )
        return [], preserved
    return [("JASPER_OUTPUTD_DAC_FORMAT", dac_format)], dac_format


def active_lane_actions(channels: str) -> list[EnvAction]:
    """outputd's active lane: on, at the width ``channels``, or off when that is
    empty. Both keys go into ONE write: outputd exits 78 on a width above 2
    without the lane.

    The lane is its own key because an active 2-way speaker is ALSO 2-channel:
    the width alone would permit outputd's post-crossover TTS mixer there and
    send full-range speech to the tweeter. See ADR-0529.
    """
    return [
        ("JASPER_OUTPUTD_ACTIVE_CHANNELS", channels),
        (OUTPUTD_ACTIVE_LANE_ENV_VAR, "1" if channels else ""),
    ]


def apply_audio_runtime_env(run: Pass) -> bool:
    if run.output_dac_recognized:
        return _apply_single_runtime_env(run)
    return _apply_parked_runtime_env(run)


def _apply_single_runtime_env(run: Pass) -> bool:
    """A single DAC runs the active lane ONLY when it declares one AND the live
    CamillaDSP config is a legal active-speaker graph, of a layout saved for
    this DAC, whose width fits that cap. JASPER_OUTPUTD_ACTIVE_CHANNELS is the
    config's ACTUAL width W: outputd opens the DAC at the first width the
    driver accepts at or above W and pads the rest with silence (`/state`
    `dac.channels` reports it). Otherwise fail closed to ordinary stereo."""
    active_channels = ""
    graph_status = ""
    active_lane_cap, declares_no_lane = active_lane_channels_for_dac(
        run, run.output_dac_id
    )
    # Three outcomes, all passive; each needs a different remedy.
    if declares_no_lane:
        # The width gate never ran. Fixed only by a different layout at
        # /sound/speaker/, whose save refuses with this same reason.
        graph_status = "dac_no_active_lane"
    elif active_lane_cap is not None:
        ok, payload = run.active_graph_status(active_lane_cap)
        if ok:
            active_channels, _endpoint_device = payload
        else:
            graph_status = payload
    else:
        # The lane-cap probe itself failed: transient, the next pass converges,
        # so NOT the permanent dac_no_active_lane.
        graph_status = "lane_probe_failed"
    format_actions, dac_format = dac_format_actions_for_recognized(
        run, run.output_dac_id
    )
    run.outputd_active_mode = bool(active_channels)
    run.outputd_active_channels = active_channels
    changed = run.set_env_file_var(
        run.outputd_env_target,
        [
            ("JASPER_OUTPUTD_BACKEND", "alsa"),
            *format_actions,
            *active_lane_actions(active_channels),
        ],
    )
    if active_channels:
        run.log(
            "runtime_env",
            mode="single_alsa_active",
            active_channels=active_channels,
            active_lane_cap=active_lane_cap,
            dac_format=dac_format or "unset",
            outputd_env=run.outputd_env_file,
            changed=int(changed),
        )
        return changed
    run.log(
        "runtime_env",
        mode="single_alsa",
        dac_format=dac_format or "unset",
        outputd_env=run.outputd_env_file,
        changed=int(changed),
        active_graph=graph_status or "none",
    )
    return changed


def _apply_parked_runtime_env(run: Pass) -> bool:
    run.outputd_active_mode = False
    run.outputd_active_channels = ""
    changed = run.set_env_file_var(
        run.outputd_env_target,
        [
            ("JASPER_OUTPUTD_BACKEND", "fake"),
            # Explicit empty, not omitted: a hot-swap to an unrecognized card
            # must not leave a stale format.
            ("JASPER_OUTPUTD_DAC_FORMAT", ""),
            *active_lane_actions(""),
        ],
    )
    run.log(
        "runtime_env",
        mode="parked",
        dac_format="unset",
        outputd_env=run.outputd_env_file,
        changed=int(changed),
    )
    return changed
