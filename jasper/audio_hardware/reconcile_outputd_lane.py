# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""outputd's runtime lane, as the reconcile pass writes it into the
outputd.env stage: the DAC-edge format, the backend of a single or parked
DAC, and the active lane."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jasper.fanin.coupling import OUTPUTD_ACTIVE_LANE_ENV_VAR
from jasper.output import dac as dac_registry
from jasper.platform.atomic_io import EnvKeyAction as EnvAction

if TYPE_CHECKING:
    from jasper.audio_hardware.reconcile import Pass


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
    active_lane_cap = dac_registry.active_outputd_lane_channels_for(run.output_dac_id)
    if active_lane_cap is None:
        # The width gate never ran. Fixed only by a different layout at
        # /sound/speaker/, whose save refuses with this same reason.
        graph_status = "dac_no_active_lane"
    else:
        ok, answer = run.active_graph_status(active_lane_cap)
        if ok:
            active_channels = answer
        else:
            graph_status = answer
    dac_format = dac_registry.final_edge_format_for(run.output_dac_id) or ""
    run.outputd_active_mode = bool(active_channels)
    run.outputd_active_channels = active_channels
    changed = run.set_env_file_var(
        run.outputd_env_target,
        [
            ("JASPER_OUTPUTD_BACKEND", "alsa"),
            ("JASPER_OUTPUTD_DAC_FORMAT", dac_format),
            *active_lane_actions(active_channels),
        ],
    )
    if active_channels:
        run.log(
            "runtime_env",
            mode="single_alsa_active",
            active_channels=active_channels,
            active_lane_cap=active_lane_cap,
            dac_format=dac_format,
            outputd_env=run.outputd_env_file,
            changed=int(changed),
        )
        return changed
    run.log(
        "runtime_env",
        mode="single_alsa",
        dac_format=dac_format,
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
