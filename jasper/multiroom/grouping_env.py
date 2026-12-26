# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The lane arming rule, the per-service env derived from a ``GroupingConfig``, and the
box-state probes that feed both.

The rule and the derivation are pure; the probes do I/O and are fail-soft.
``jasper.multiroom.reconcile`` is the single writer of these env files.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from jasper.fanin import tts_routing as _tts_routing
from jasper.platform.env_load import AIRPLAY_BONDED_EXTRA_DELAY_ENV
from jasper.fanin.coupling import DAC_CONTENT_LANE_ENV
from jasper.platform.log_event import log_event
from jasper.grouping import config
from jasper.grouping.config import GroupingConfig
from jasper.route.dac_content_ring import (
    OUTPUTD_DAC_CONTENT_CHANNEL_ENV,
    OUTPUTD_DAC_CONTENT_TRIM_ENV,
)
from .tts_route import VOICE_PARK_ENV, expected_grouping_tts_route
from jasper.output.topology import OutputTopologyError

logger = logging.getLogger(__name__)

OUTPUTD_TTS_SOCKET_ENV = _tts_routing.OUTPUTD_TTS_SOCKET_ENV
VOICE_TTS_SOCKET_ENV = _tts_routing.VOICE_TTS_SOCKET_ENV
TTS_MIX_STAGE_ENV = _tts_routing.TTS_MIX_STAGE_ENV
TTS_MIX_STAGE_POST_DSP = _tts_routing.TTS_MIX_STAGE_POST_DSP

#: Why a bonded member is not on the dac-content return ring. Stable tokens for the
#: doctor.
LANE_REFUSED_ACTIVE_ENDPOINT = "active_endpoint"
LANE_REFUSED_FLAT_OUTPUT_DENIED = "flat_output_not_allowed"


@dataclass(frozen=True)
class LaneDecision:
    """Whether this box arms the dac-content return lane, and why not."""

    armed: bool
    reason: str = ""


def member_lane_decision(
    cfg: GroupingConfig,
    *,
    active_endpoint: bool = False,
    flat_output_allowed: bool = False,
) -> LaneDecision:
    """THE arming rule for the dumb-member round-trip lane, shared with the doctor's
    channel-pick check. PURE.

    An ACTIVE endpoint is refused because its CamillaDSP owns the channel-pick and split
    (Layer A). Every other member needs a saved topology that permits a flat final-output
    graph. A disabled or invalid config is not a member at all, so it is unarmed with no
    reason token.
    """
    if not (cfg.enabled and cfg.error is None):
        return LaneDecision(armed=False)
    if active_endpoint:
        return LaneDecision(armed=False, reason=LANE_REFUSED_ACTIVE_ENDPOINT)
    if not flat_output_allowed:
        return LaneDecision(armed=False, reason=LANE_REFUSED_FLAT_OUTPUT_DENIED)
    return LaneDecision(armed=True)


def outputd_grouping_env(
    cfg: GroupingConfig,
    *,
    active_endpoint: bool = False,
    flat_output_allowed: bool = False,
) -> dict[str, str]:
    """The outputd round-trip lane env derived from a GroupingConfig. PURE.

    Only keys with a value: outputd reads each of these keys' blank as unset, and a solo
    box gets no file at all.

    Active-mode TTS stays upstream of the crossover in fan-in: the outputd TTS mixer is
    stereo-only and post-crossover, and on an active lane a 2-way speaker is also "2
    channels", so arming that socket would send full-range assistant audio to the tweeter.
    Active endpoints therefore clear the outputd TTS socket along with the lane, and so
    does every other box whose DAC outputs the graph owns, which is why the route reads
    ``flat_output_allowed`` too (#2380).
    """
    if not (cfg.enabled and cfg.error is None):
        return {}
    route = expected_grouping_tts_route(
        cfg,
        active_endpoint=active_endpoint,
        flat_output_allowed=flat_output_allowed,
    )
    env = {OUTPUTD_TTS_SOCKET_ENV: route.outputd_tts_socket}
    if member_lane_decision(
        cfg,
        active_endpoint=active_endpoint,
        flat_output_allowed=flat_output_allowed,
    ).armed:
        env.update({
            # A bare marker, never a path: outputd derives the ring file from its own
            # DEFAULT_DAC_CONTENT_RING_PATH.
            DAC_CONTENT_LANE_ENV: "1",
            OUTPUTD_DAC_CONTENT_CHANNEL_ENV: cfg.channel or "stereo",
            # Validated <= 0 by load_config; outputd re-validates fail-closed.
            OUTPUTD_DAC_CONTENT_TRIM_ENV: f"{cfg.trim_db:.1f}",
        })
    return {key: value for key, value in env.items() if value}


def voice_grouping_env(
    cfg: GroupingConfig,
    *,
    active_endpoint: bool = False,
    flat_output_allowed: bool = False,
) -> dict[str, str]:
    """jasper-voice's grouping-derived env. PURE.

    Passive members point voice's TTS socket at outputd so each member's OWN replies mix at
    its OWN final output and the leader's TTS stays out of the SHARED stream. Solo returns
    an EMPTY dict: voice would read a set-empty value as a real, invalid socket path.

    Takes the SAME route facts as :func:`outputd_grouping_env`: answered differently, voice
    would aim at a socket outputd does not serve.
    """
    route = expected_grouping_tts_route(
        cfg,
        active_endpoint=active_endpoint,
        flat_output_allowed=flat_output_allowed,
    )
    if cfg.enabled and cfg.error is None:
        env = (
            {}
            if route.voice_env_socket is None
            else {
                VOICE_TTS_SOCKET_ENV: route.voice_env_socket,
                TTS_MIX_STAGE_ENV: TTS_MIX_STAGE_POST_DSP,
            }
        )
        if route.voice_parked:
            # jasper-aec-reconcile gates voice and the AEC stack on this flag.
            env[VOICE_PARK_ENV] = "1"
        return env
    return {}


def airplay_grouping_env(cfg: GroupingConfig) -> dict[str, str]:
    """shairport's bonded-leader AirPlay latency-offset delta. PURE.

    Only an ACTIVE bonded LEADER both receives AirPlay AND plays its own channel through the
    Snapcast round-trip, so only its shairport must fold the Snapcast playout buffer into
    the backend latency offset to keep lip-sync. Everyone else gets an EMPTY dict.

    The value is the Snapcast buffer in SECONDS, deliberately a first-order estimate: the
    residual (CamillaDSP pipe-sink fill, the member content ring) is second-order and is
    acoustically calibrated with snapclient --latency. jasper-apply-airplay-mode ADDS it to the
    solo-derived offset.
    """
    if config.is_active_leader(cfg):
        return {AIRPLAY_BONDED_EXTRA_DELAY_ENV: f"{cfg.buffer_ms / 1000:.6f}"}
    return {}


def output_topology_state() -> tuple[bool | None, bool]:
    """Return ACTIVE classification and permission for direct flat output, from one topology
    read.

    ``None`` preserves load/parse uncertainty for hardware-sensitive callers: guessing
    passive could bypass crossover protection.
    """
    try:
        from jasper.active_speaker.graph.output_route import (  # lazy: import cost — jasper.active_speaker is a named-heavy import under ADR-0226
            active_playback_route_capability,
        )
        from jasper.active_speaker.graph.output_contract import (  # lazy: import cost — same active_speaker tree
            classify_output_contract,
            topology_allows_flat_dac_graph,
        )
        from jasper.output.topology_store import load_output_topology_strict  # lazy: test_multiroom_reconcile pins the store lookup

        topology = load_output_topology_strict()
        active = active_playback_route_capability(topology).active_group_count > 0
        flat_allowed = topology_allows_flat_dac_graph(
            classify_output_contract(topology)
        )
        return active, flat_allowed
    except ImportError:
        return None, False  # ORDER IS LOAD-BEARING: binds OutputTopologyError.
    except OutputTopologyError as e:
        log_event(
            logger,
            "multiroom.grouping_env.active_speaker_probe_failed",
            error=e,
            level=logging.WARNING,
        )
        return None, False


def is_active_speaker_box() -> bool:
    """True when this speaker's saved output topology declares active 2-/3-way main groups:
    the ACTIVE-follower path rather than the DUMB one (outputd ChannelPick).

    Any load/parse failure resolves to ``False``; the reconciler reads
    :func:`output_topology_state` and blocks graph transitions on unknown. Commissioning
    READINESS is NOT checked here: an uncommissioned active box still takes the active path,
    where the follower apply fail-closes rather than degrading to a full-range dumb
    follower."""
    return output_topology_state()[0] is True
