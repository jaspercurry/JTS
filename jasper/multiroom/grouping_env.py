# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The lane arming rule, the per-service env derived from a resolved
``GroupingConfig``, and the read-side box-state probes that feed both.

The arming rule and env derivation are PURE. The box-state probes below do
real I/O (the saved output topology, outputd's loaded env) and are fail-soft.

Split out of ``jasper.multiroom.reconcile`` (the single writer of these env
files, and the root oneshot); this module holds the derivation and the
reads, never the write.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from jasper.service_state import tts_routing as _tts_routing
from jasper.platform.env_load import AIRPLAY_BONDED_EXTRA_DELAY_ENV
from jasper.dsp_control.fanin_coupling import DAC_CONTENT_LANE_ENV
from jasper.platform.log_event import log_event
from . import config
from .config import GroupingConfig
from .dac_content_ring import (
    OUTPUTD_DAC_CONTENT_CHANNEL_ENV,
    OUTPUTD_DAC_CONTENT_TRIM_ENV,
)
from .tts_route import VOICE_PARK_ENV, expected_grouping_tts_route
from jasper.audio_routes.output_topology import OutputTopologyError

logger = logging.getLogger(__name__)

OUTPUTD_TTS_SOCKET_ENV = _tts_routing.OUTPUTD_TTS_SOCKET_ENV
VOICE_TTS_SOCKET_ENV = _tts_routing.VOICE_TTS_SOCKET_ENV
TTS_MIX_STAGE_ENV = _tts_routing.TTS_MIX_STAGE_ENV
TTS_MIX_STAGE_POST_DSP = _tts_routing.TTS_MIX_STAGE_POST_DSP

#: Why a bonded member is not on the dac-content return ring. Stable tokens:
#: they reach ``/state`` and the doctor through the follower STATUS file.
LANE_REFUSED_ACTIVE_ENDPOINT = "active_endpoint"
LANE_REFUSED_FLAT_OUTPUT_DENIED = "flat_output_not_allowed"


@dataclass(frozen=True)
class LaneDecision:
    """Whether this box arms the dac-content return lane, and why not."""

    armed: bool
    #: One of the ``LANE_REFUSED_*`` tokens, or ``""`` when armed.
    reason: str = ""


def member_lane_decision(
    cfg: GroupingConfig,
    *,
    active_endpoint: bool = False,
    flat_output_allowed: bool = False,
) -> LaneDecision:
    """THE arming rule for the dumb-member round-trip lane. PURE.

    Three conditions, spelled once and consumed by everything that needs the
    answer — the env writer below, the reconciler, and the doctor's
    channel-pick check:

    - an ``is_active_member``-shaped config (enabled, no error);
    - not an ACTIVE endpoint: CamillaDSP owns that box's channel-pick and split
      (Layer A), so outputd runs its normal active sink and no lane;
    - a saved topology that permits a flat final-output graph, from the
      canonical output runtime contract.

    A disabled or invalid config is not refused — it is not a member at all —
    so it returns the same unarmed decision with no reason token.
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

    Whether the lane arms is :func:`member_lane_decision`'s answer, never a
    second rule; what the lane IS is
    :mod:`jasper.multiroom.dac_content_ring`'s module docstring.

    Only keys with a value: outputd reads each of these keys' blank as unset,
    so a key this layer has nothing to say about is omitted, and a solo box
    gets no file at all.

    ``active_endpoint`` (the ACTIVE follower, plus the active leader's own
    drivers) DISABLES the ``dac_content`` ChannelPick on this box: CamillaDSP
    owns both the channel-pick and the ``2->N`` split (Layer A), so outputd just
    runs its normal active sink fed by camilla.

    Active-mode TTS stays upstream of the crossover in fan-in: the outputd TTS
    mixer is stereo-only and post-crossover, and on an active lane a 2-way
    speaker is also "2 channels", so arming that socket would send full-range
    assistant audio to the tweeter. Active endpoints therefore clear the outputd
    TTS socket along with the lane — and so does every other box whose DAC
    outputs the graph owns, which is why the route reads ``flat_output_allowed``
    from the same decision the lane does (#2380).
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
            # The BARE marker outputd's env_switch reads (never a path — outputd
            # derives the ring file from its own DEFAULT_DAC_CONTENT_RING_PATH,
            # so the two ends have no second spelling to disagree on).
            DAC_CONTENT_LANE_ENV: "1",
            OUTPUTD_DAC_CONTENT_CHANNEL_ENV: cfg.channel or "stereo",
            # Pair-balance trim (validated <= 0 by load_config; outputd
            # re-validates fail-closed).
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

    The route matrix owns the policy. Passive members point voice's TTS
    playout socket at outputd so each member's OWN replies mix at its OWN final
    output; inv-3 keeps the leader's TTS out of the SHARED stream. Active
    endpoints fail closed to fan-in or park, with outputd TTS unarmed. Solo also
    returns an EMPTY dict — the key is omitted, never present-but-empty (a
    set-empty value would be read as a real, invalid socket path).

    Takes the SAME two route facts as :func:`outputd_grouping_env`: the two
    files are one route, and a caller that answered them differently would aim
    voice at a socket outputd does not serve.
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
            # Parked routes stop voice (and the AEC stack) through the flag
            # jasper-aec-reconcile gates on; the route matrix owns any socket
            # override separately.
            env[VOICE_PARK_ENV] = "1"
        return env
    return {}


def airplay_grouping_env(cfg: GroupingConfig) -> dict[str, str]:
    """shairport's bonded-leader AirPlay latency-offset delta. PURE.

    Only an ACTIVE bonded LEADER both receives AirPlay AND plays its own channel
    through the Snapcast round-trip, so only a leader's shairport must fold the
    Snapcast playout buffer into its backend latency offset to keep the leader's
    OWN output landing on the AirPlay anchor (lip-sync). Everyone else — solo,
    follower (shairport parked), invalid — gets an EMPTY dict, which clears the
    file to the byte-identical solo offset.

    The value is the Snapcast buffer in SECONDS — the dominant new delay the
    bonded leader's own output gains over solo, and deliberately a first-order
    estimate: the solo offset's Ring A / CamillaDSP / Ring B / outputd terms
    still apply in the bonded path, and the residual (CamillaDSP pipe-sink fill,
    the member content FIFO) is second-order and acoustically calibrated
    alongside snapclient --latency. jasper-apply-airplay-mode ADDS this to the
    solo-derived offset.
    """
    if config.is_active_leader(cfg):
        return {AIRPLAY_BONDED_EXTRA_DELAY_ENV: f"{cfg.buffer_ms / 1000:.6f}"}
    return {}


# ---------- box-state read probes (I/O, fail-soft — NOT pure) ----------


def output_topology_state() -> tuple[bool | None, bool]:
    """Return ACTIVE classification and permission for direct flat output.

    ``None`` preserves load/parse uncertainty for hardware-sensitive callers;
    they must not guess passive because that could bypass crossover protection.
    Both answers come from the same topology read.
    """
    try:
        from jasper.active_speaker.playback_route import (
            active_playback_route_capability,
        )  # lazy: import cost — jasper.active_speaker is a named-heavy import under ADR-0226
        from jasper.active_speaker.output_contract import (
            classify_output_contract,
            topology_allows_flat_dac_graph,
        )  # lazy: import cost — same active_speaker tree
        from jasper.audio_routes.output_topology_store import load_output_topology_strict  # lazy: test_multiroom_reconcile pins the store lookup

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
    """True when this speaker's saved output topology declares active 2-/3-way
    main groups. Splits the ACTIVE-follower path (CamillaDSP runs Layer A in the
    bonded path) from the DUMB-follower path (outputd ChannelPick).

    TOTAL + fail-soft: any load/parse failure resolves to ``False`` (treat as
    passive → the safe dumb-follower path). Commissioning READINESS is NOT
    checked here — a box that declares active groups but is not yet commissioned
    still takes the active path, where the follower apply fail-closes rather than
    silently degrading to a full-range dumb follower. Boolean consumers fail-soft
    unknown to ``False``; the reconciler reads :func:`output_topology_state`
    directly and blocks graph transitions on unknown."""
    return output_topology_state()[0] is True
