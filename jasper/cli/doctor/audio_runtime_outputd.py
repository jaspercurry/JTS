# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks for jasper-outputd, the final output owner.

One-way audio-runtime import chain ``audio_runtime_camilla`` -> ``_fanin`` ->
``_outputd`` -> ``_ring``: this module may not import from
``audio_runtime_ring``. `CheckResult.reason` vocabulary and the skipped-vs-ok
rule: ADR-0233 rule 3.
"""
from __future__ import annotations

import os
import re

from ...audio_hardware.dac import DUAL_APPLE_USB_C_DAC_4CH_ID
from jasper.platform.json_fields import finite_float
from ...platform.status_socket import (
    OUTPUTD_STATUS_SOCKET,
    outputd_backend,
    work_loop_progress,
)
from ._evidence import evidence
from ._registry import doctor_check
from ._shared import (
    CheckResult,
    service_state_failure,
    systemctl_unavailable_result,
)
from .audio_runtime_fanin import (
    ASOUND_CONF_PATH,
    asound_pcm_block,
    assistant_gain_fault,
)
from jasper.platform.service_units import OUTPUTD_SERVICE

REASON_OUTPUTD_UNIT_MISSING = "outputd_unit_missing"
REASON_OUTPUTD_UNIT_NOT_ENABLED = "outputd_unit_not_enabled"
REASON_OUTPUTD_INACTIVE = "outputd_inactive"
REASON_OUTPUTD_STATUS_UNREACHABLE = "outputd_status_unreachable"
REASON_OUTPUTD_STATUS_MALFORMED = "outputd_status_malformed"
REASON_OUTPUTD_BACKEND_NOT_ALSA = "outputd_backend_not_alsa"
REASON_OUTPUTD_PROGRESS_STALE = "outputd_progress_stale"
REASON_OUTPUTD_TTS_OVER_BUDGET = "outputd_tts_over_budget"
REASON_OUTPUTD_TTS_CONNECTIONS_REJECTED = "outputd_tts_connections_rejected"
REASON_OUTPUTD_TTS_FRAME_TIMEOUTS = "outputd_tts_frame_timeouts"
REASON_OUTPUTD_XRUN_RATE_SUSTAINED = "outputd_xrun_rate_sustained"
REASON_OUTPUTD_CONTENT_SOURCE_MISMATCH = "outputd_content_source_mismatch"
REASON_OUTPUTD_TRANSPORT_ROUTE_UNPAIRED = "outputd_transport_route_unpaired"
REASON_OUTPUTD_TRANSPORT_EVIDENCE_UNKNOWN = "outputd_transport_evidence_unknown"
REASON_OUTPUTD_DAC_PCM_MISMATCH = "outputd_dac_pcm_mismatch"
REASON_OUTPUTD_RING_FORMAT_SHEAR = "outputd_ring_format_shear"
REASON_OUTPUTD_RING_CHANNELS_SHEAR = "outputd_ring_channels_shear"
REASON_OUTPUTD_DUAL_APPLE_NOT_LINKED = "outputd_dual_apple_not_linked"
REASON_OUTPUTD_ASSISTANT_GAIN_NOT_NUMERIC = "outputd_assistant_gain_not_numeric"
REASON_OUTPUTD_ASSISTANT_GAIN_OFF_CONTRACT = "outputd_assistant_gain_off_contract"
REASON_OUTPUTD_DAC_RENDERED_NULL = "outputd_dac_rendered_null"
REASON_OUTPUTD_DAC_RENDER_NOT_OPENED = "outputd_dac_render_not_opened"
REASON_OUTPUTD_DAC_RENDER_UNRESOLVED = "outputd_dac_render_unresolved"

REASON_AEC_CLOCK_CHIP_REF_NOT_CONFIGURED = "aec_clock_chip_ref_not_configured"
REASON_AEC_CLOCK_CHIP_REF_UNAVAILABLE = "aec_clock_chip_ref_unavailable"
REASON_AEC_CLOCK_UNTRUSTED = "aec_clock_untrusted"

_OUTPUTD_EXPECTED_DAC_PCM = "outputd_dac"

#: The `type` of a rendered top-level ALSA block: our own blocks state it first,
#: ahead of any nested slave.
_ASOUND_BLOCK_TYPE_RE = re.compile(r"^[ \t]*type[ \t]+(\S+)", re.MULTILINE)

def outputd_reconciled_env() -> dict[str, str]:
    """outputd's env as its own unit layers it, read once per doctor run.

    :func:`jasper.platform.env_load.outputd_reconciled_env` plus the
    ``JASPER_OUTPUTD_ENV_FILE`` operator seam; nothing else.
    """

    def read() -> dict[str, str]:
        from jasper.platform import env_load

        return env_load.outputd_reconciled_env(
            os.environ.get("JASPER_OUTPUTD_ENV_FILE") or None
        )

    return evidence.get("outputd_reconciled_env", read)


def _outputd_active_channels_from_env(env: dict[str, str]) -> int | None:
    raw = str(env.get("JASPER_OUTPUTD_ACTIVE_CHANNELS") or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if 2 <= value <= 8 else None


# outputd STATUS publishes xrun_rate_per_hour (count / uptime-hours) and
# last_xrun_age_ms (ms since the most recent xrun, null when none). The WARN
# keys on BOTH: a high rate alone can be a long-ago burst diluting as uptime
# grows, and a recent single xrun alone is a normal transient (just after a
# restart, one xrun alone reads as a high rate, so the count must be >= 2).
_OUTPUTD_XRUN_RATE_WARN_PER_HOUR = 6.0
_OUTPUTD_XRUN_RECENT_AGE_MS = 300_000  # 5 minutes


def _outputd_xrun_rate_warning(dac: dict[str, object]) -> str | None:
    if not isinstance(dac, dict):
        return None
    rate = finite_float(dac.get("xrun_rate_per_hour"))
    age = finite_float(dac.get("last_xrun_age_ms"))
    count = finite_float(dac.get("xrun_count"))
    if rate is None or age is None or count is None or count < 2:
        return None
    if rate >= _OUTPUTD_XRUN_RATE_WARN_PER_HOUR and age <= _OUTPUTD_XRUN_RECENT_AGE_MS:
        return f"dac xrun_rate_per_hour={rate:.1f} (last_xrun_age_ms={int(age)})"
    return None


def _outputd_dual_apple_health(
    data: dict[str, object],
    *,
    sink_mode: object,
    active_single_alsa: bool,
    active_channels: int | None,
) -> tuple[str, str, str | None]:
    dual_detail = ""
    dual_warning: str | None = None
    active_detail = (
        f", active_channels={active_channels}"
        if active_single_alsa else ""
    )
    if sink_mode == "dual_apple":
        # outputd refuses a composite with a missing or repeated child PCM at
        # start and exits on delay divergence, so STATUS never shows either.
        dual_raw = data.get("dual_apple")
        dual = dual_raw if isinstance(dual_raw, dict) else {}
        dual_a_pcm = dual.get("dac_a_pcm")
        dual_b_pcm = dual.get("dac_b_pcm")
        dual_linked = bool(dual.get("linked", False))
        delay_delta = dual.get("delay_delta_frames")
        delay_error = dual.get("delay_delta_error_frames")
        max_delay = dual.get("max_delay_delta_frames")
        if not dual_linked:
            dual_warning = "dual Apple PCMs are not ALSA-linked"
        # Cumulative group counters. A nonzero value is history outputd
        # recovered from (a bail on the pair restarts the daemon and them).
        counters = ", ".join(
            f"dual_{name}={dual.get(name, 0)}"
            for name in (
                "dac_a_xruns",
                "dac_b_xruns",
                "group_recoveries",
                "delay_baseline_relatches",
                "reprime_alignment_failures",
            )
        )
        dual_detail = (
            f", dual_a_pcm={dual_a_pcm}, dual_b_pcm={dual_b_pcm}, "
            f"dual_linked={dual_linked}, "
            f"dual_delay_delta_frames={delay_delta}, "
            f"dual_delay_delta_error_frames={delay_error}, "
            f"dual_max_delay_delta_frames={max_delay}, {counters}"
        )
    return active_detail, dual_detail, dual_warning


def _outputd_status_payload() -> dict[str, object] | CheckResult:
    """The STATUS reply, or the row for a daemon that was not observed."""
    status = evidence.outputd_status()
    if status.unreachable:
        return CheckResult(
            "jasper-outputd",
            "fail",
            f"active but STATUS probe at {OUTPUTD_STATUS_SOCKET} failed: "
            f"{status.error}. Without STATUS doctor cannot verify DAC "
            "ownership, buffers, xruns, or work-loop progress.",
            reason=REASON_OUTPUTD_STATUS_UNREACHABLE,
        )
    if status.payload is None:
        return CheckResult(
            "jasper-outputd",
            "fail",
            f"active but STATUS is unusable: {status.error}",
            reason=REASON_OUTPUTD_STATUS_MALFORMED,
        )
    return status.payload


def _outputd_content_bridge_detail(data: dict[str, object]) -> str:
    """Report outputd's resolved content source (``direct`` or ``shm_ring``)."""
    bridge = data.get("content_bridge")
    if not isinstance(bridge, dict):
        return "content_bridge=missing"
    mode = bridge.get("mode")
    if not isinstance(mode, str) or not mode:
        return "content_bridge=missing"
    return f"content_bridge={mode}"


def _outputd_loudness_health(data: dict[str, object]) -> str | CheckResult:
    """Validate optional assistant-loudness telemetry and render its detail."""
    loudness = data.get("assistant_loudness")
    if not isinstance(loudness, dict):
        return "assistant_loudness=fan-in-owned"
    decision_seen = bool(loudness.get("decision_seen", False))
    calibrated = bool(loudness.get("calibrated", False))
    final_gain = loudness.get("final_gain_db")
    content_anchor = loudness.get("content_anchor_lufs")
    if decision_seen and not isinstance(final_gain, (int, float)):
        return CheckResult(
            "jasper-outputd",
            "warn",
            "active but assistant_loudness.decision_seen=true without "
            "numeric final_gain_db.",
            reason=REASON_OUTPUTD_ASSISTANT_GAIN_NOT_NUMERIC,
        )
    gain_fault = assistant_gain_fault(loudness)
    if gain_fault is not None:
        return CheckResult(
            "jasper-outputd",
            "warn",
            f"active but assistant_loudness.{gain_fault}.",
            reason=REASON_OUTPUTD_ASSISTANT_GAIN_OFF_CONTRACT,
        )
    return (
        f"assistant_loudness_decision={decision_seen}, "
        f"assistant_loudness_calibrated={calibrated}, "
        f"assistant_final_gain_db={final_gain}, "
        f"content_anchor_lufs={content_anchor}"
    )


def _outputd_buffer_health(
    data: dict[str, object],
    content: dict[str, object],
    *,
    content_hop: str,
) -> str | CheckResult:
    """Compare the attached ring wire with this box's declaration; return ring
    detail.

    ``content_hop`` is the resolved transport shape's name
    (:data:`jasper.dsp_control.fanin_coupling.TRANSPORT_SHAPES`), which decides
    whether there is a central ring at all AND which ring's width the observed
    channels are held to — the ACTIVE shape reads the post-crossover per-driver
    ring. The ring and buffer geometry is not judged here: outputd refuses at
    attach and at open any geometry other than the one it publishes.
    """
    from jasper.dsp_control.fanin_coupling import (
        RING_TRANSPORT_SHAPES,
        TRANSPORT_SHM_RING_ACTIVE,
    )

    ring_detail = ""
    if content_hop in RING_TRANSPORT_SHAPES:
        ring_raw = content.get("ring")
        ring = ring_raw if isinstance(ring_raw, dict) else {}
        ring_slots = ring.get("slots")
        ring_slot_frames = ring.get("slot_frames")
        ring_capacity = ring.get("capacity_frames")
        # A transient empty ring is normal (idle), so occupancy/attach are
        # surfaced in the detail without gating on them.
        shm_ring_block = data.get("shm_ring")
        ring_occupancy = (
            shm_ring_block.get("occupancy")
            if isinstance(shm_ring_block, dict) else None
        )
        ring_attached = (
            bool(shm_ring_block.get("attached", False))
            if isinstance(shm_ring_block, dict) else None
        )
        # THE WIRE, compared and not merely printed: outputd publishes the
        # format/channels it read back off the header it ATTACHED to, and the
        # resolver answers what this box's wire should be, so a disagreement is a
        # real shear. Only checked once ATTACHED — before that outputd reports
        # its own declaration, which proves nothing about a ring that does not
        # exist yet.
        if ring_attached and isinstance(shm_ring_block, dict):
            from jasper.dsp_control.fanin_coupling import resolve_ring_wire

            # TOPOLOGY-THREADED, like every reconciler gate that compares this
            # wire (``ring_edge_width_ready`` / ``ring_wire_caps_ready``): the
            # channel counts are PER-TOPOLOGY axes, so resolving with ``None``
            # would answer the shipped stereo declaration and FAIL a box whose
            # post-DSP ring legitimately carries a different width.
            wire = resolve_ring_wire(evidence.saved_topology_for_wire())
            # WHICH ring outputd attached decides which width it is held to: an
            # armed ACTIVE endpoint reads the post-crossover per-driver ring,
            # whose width is ``ring_active_channels``. An armed endpoint whose
            # active width does not resolve (``None``) has no honest expectation,
            # so the channels axis is skipped rather than compared to a fallback.
            active_endpoint = content_hop == TRANSPORT_SHM_RING_ACTIVE
            expected_channels = (
                wire.ring_active_channels if active_endpoint else wire.ring_b_channels
            )
            ring_label = "the active ring" if active_endpoint else "Ring B"
            observed_format = shm_ring_block.get("format")
            observed_channels = shm_ring_block.get("channels")
            if observed_format is not None and observed_format != wire.sample_format:
                return CheckResult(
                    "jasper-outputd",
                    "fail",
                    f"shm_ring.format={observed_format!r} but this box's ring wire "
                    f"resolves to {wire.sample_format} — outputd attached to "
                    f"{ring_label} geometry nobody declared. Run: sudo /opt/jasper/"
                    ".venv/bin/jasper-fanin-coupling-reconcile shm_ring (it clears "
                    "a wire-mismatched ring file before re-arming).",
                    reason=REASON_OUTPUTD_RING_FORMAT_SHEAR,
                )
            if (
                observed_channels is not None
                and expected_channels is not None
                and observed_channels != expected_channels
            ):
                return CheckResult(
                    "jasper-outputd",
                    "fail",
                    f"shm_ring.channels={observed_channels!r} but this box's "
                    f"{ring_label} resolves to {expected_channels} — outputd "
                    f"attached to {ring_label} geometry nobody declared. Run: sudo "
                    "/opt/jasper/.venv/bin/jasper-fanin-coupling-reconcile shm_ring "
                    "(it clears a wire-mismatched ring file before re-arming).",
                    reason=REASON_OUTPUTD_RING_CHANNELS_SHEAR,
                )
        ring_detail = (
            f", shm_ring_slots={ring_slots}, shm_ring_slot_frames={ring_slot_frames}"
            f", shm_ring_capacity_frames={ring_capacity}"
            f", shm_ring_occupancy={ring_occupancy}"
            f", shm_ring_attached={ring_attached}"
            f", shm_ring_wire="
            f"{shm_ring_block.get('format') if isinstance(shm_ring_block, dict) else None}"
            f"/{shm_ring_block.get('channels') if isinstance(shm_ring_block, dict) else None}ch"
        )
    return ring_detail



def _transport_route_remedy() -> str:
    """Return the remedy that actually clears a post-DSP route disconnect.

    Three branches, because naming the reconciler is only right for one of them:
    a roleful layout on a DAC with no active outputd lane can never be
    reconciled, and a DAC with no registered profile is neither proven futile nor
    proven reconcilable.
    """
    from jasper.active_speaker.playback_route import (
        ActiveLaneCapabilityGap,
        UnrecognizedDacProfile,
        active_lane_capability_gap,
    )
    gap = active_lane_capability_gap(evidence.output_topology())
    if isinstance(gap, ActiveLaneCapabilityGap):
        return (
            f". {gap.device_label} does not support the active speaker lane, so "
            "this cannot be reconciled: choose \"Normal speaker\" on this "
            "speaker's /sound/speaker/ page (a normal speaker gets full-range audio to "
            "every output — only safe when the speaker has its own "
            "crossover), or attach an active-capable DAC."
        )
    if isinstance(gap, UnrecognizedDacProfile):
        return (
            f". DAC profile {gap.device_id!r} is not recognized, so whether it "
            "supports the active speaker lane is unknown: "
            "jasper-audio-hardware-reconcile may not help here until a profile "
            "for this DAC exists."
        )
    return (
        ". Run jasper-audio-hardware-reconcile to restore the paired "
        "CamillaDSP playback/outputd capture lane, then re-run "
        "jasper-fanin-coupling-reconcile --auto only if the coupling check also "
        "reports Ring A/Ring B drift."
    )


def _outputd_transport_health(
    data: dict[str, object],
    content: dict[str, object],
    dac: dict[str, object],
    *,
    outputd_env: dict[str, str],
    sink_mode: object,
    active_channels: int | None,
    expected_dac_pcm: str,
) -> tuple[str, str, str, str] | CheckResult:
    """Validate outputd's live topology, endpoint coherence and DAC PCM.

    ``outputd_env`` follows the unit's ``EnvironmentFile=`` layering
    (:func:`outputd_reconciled_env`), so
    the question here is "is the running daemon on the env it was last given?".
    Whether that env is the RIGHT one for this box is
    :func:`check_content_transport_coherence`'s.
    """
    from jasper.dsp_control.fanin_coupling import OUTPUTD_CONTENT_BRIDGE_ENV_VAR
    from jasper.audio_control.audio_runtime_plan import output_endpoint_evidence_from_statefiles
    from jasper.platform.paths import crossover_statefile

    from .audio_runtime_camilla import evidence_statefile
    from jasper.audio_control.transport_coherence import (
        transport_coherence_report,
        transport_topology_for_coupling,
    )

    bridge = (
        str(outputd_env.get(OUTPUTD_CONTENT_BRIDGE_ENV_VAR) or "").strip()
        or "(unset, = the ring)"
    )
    # NO COUPLING HANDED IN: the planner reads outputd's own env, which is the
    # half this check is about. Its resolved SHAPE is the content hop's class —
    # the ALSA lane, the central ring, or a bonded member's return ring — and
    # everything below branches on that rather than on a second marker read.
    topology = transport_topology_for_coupling(
        outputd_env=outputd_env, read_saved_topology=evidence.saved_topology_for_wire
    )
    expected_content_source = topology.outputd_content_source
    actual_content_source = content.get("source")
    if actual_content_source != expected_content_source:
        return CheckResult(
            "jasper-outputd",
            "fail",
            f"content.source={actual_content_source!r}; expected "
            f"{expected_content_source!r} for {OUTPUTD_CONTENT_BRIDGE_ENV_VAR}="
            f"{bridge!r} in outputd's own env — the running daemon is on an older "
            "env than the file. Run jasper-fanin-coupling-reconcile --auto to "
            "restart outputd onto it.",
            reason=REASON_OUTPUTD_CONTENT_SOURCE_MISMATCH,
        )
    live_outputd_env = dict(outputd_env)
    endpoint_evidence = output_endpoint_evidence_from_statefiles(
        evidence_statefile(), crossover_statefile()
    )
    transport_evidence_warning = ""
    if endpoint_evidence.parked:
        # Nothing to compare: the parked graph feeds no post-DSP endpoint by
        # decision, and the active-speaker runtime graph check warns about it.
        pass
    elif (
        endpoint_evidence.devices is None
        or not endpoint_evidence.endpoint_recognized
    ):
        evidence_detail = "; ".join(endpoint_evidence.errors) or (
            "loaded graph does not target a registered output endpoint"
        )
        transport_evidence_warning = (
            "post-DSP transport coherence unknown: " + evidence_detail
        )
    else:
        transport_report = transport_coherence_report(
            outputd_env=live_outputd_env,
            camilla_devices=endpoint_evidence.devices,
            read_saved_topology=evidence.saved_topology_for_wire,
            allow_grouping_capture=True,
        )
        if transport_report.errors:
            return CheckResult(
                "jasper-outputd",
                "fail",
                "; ".join(transport_report.errors) + _transport_route_remedy(),
                reason=REASON_OUTPUTD_TRANSPORT_ROUTE_UNPAIRED,
            )
        # Notes are deliberately not elevated: the graph rung is owned by
        # :func:`check_content_transport_coherence`, which FAILs on the same
        # state with a runnable remedy and reads PERSISTED evidence rather than
        # outputd's live STATUS.
    local_pipe_detail = f"content_source={actual_content_source}" + (
        ", loaded graph=parked" if endpoint_evidence.parked else ""
    )
    if dac.get("pcm") != expected_dac_pcm:
        return CheckResult(
            "jasper-outputd",
            "fail",
            f"dac.pcm={dac.get('pcm')!r}; expected {expected_dac_pcm!r} "
            f"for sink_mode={sink_mode!r}, active_channels={active_channels!r}",
            reason=REASON_OUTPUTD_DAC_PCM_MISMATCH,
        )
    reference_outputs_raw = data.get("reference_outputs")
    reference_outputs = reference_outputs_raw if isinstance(reference_outputs_raw, dict) else {}
    reference_detail = (
        "speaker_reference_source="
        f"{reference_outputs.get('speaker_reference_source')}, "
        "speaker_reference_active="
        f"{bool(reference_outputs.get('speaker_reference_active', False))}, "
        "speaker_reference_channels="
        f"{reference_outputs.get('speaker_reference_channels')}, "
        f"speaker_reference_udp={reference_outputs.get('udp_target')!r}, "
        f"chip_ref_pcm={reference_outputs.get('chip_ref_pcm')!r}"
    )
    return (
        transport_evidence_warning,
        local_pipe_detail,
        reference_detail,
        topology.name,
    )



@doctor_check(core=True)
def check_outputd_service() -> CheckResult:
    """Validate the outputd final-output-owner daemon.

    outputd owns the physical DAC, so disabled/inactive is a real audio-path
    failure.
    """
    service_failure = service_state_failure(
        "jasper-outputd",
        OUTPUTD_SERVICE,
        missing=REASON_OUTPUTD_UNIT_MISSING,
        not_enabled=REASON_OUTPUTD_UNIT_NOT_ENABLED,
        inactive=REASON_OUTPUTD_INACTIVE,
    )
    if service_failure is not None:
        return service_failure
    data = _outputd_status_payload()
    if isinstance(data, CheckResult):
        return data
    content = data.get("content")
    dac = data.get("dac")
    if not isinstance(content, dict) or not isinstance(dac, dict):
        # Not a finding: a daemon built from this tree always publishes both.
        return CheckResult(
            "jasper-outputd",
            "fail",
            "active but STATUS is unusable: no content{} or dac{} in the reply",
            reason=REASON_OUTPUTD_STATUS_MALFORMED,
        )
    if outputd_backend(data).state != "alsa":
        return CheckResult(
            "jasper-outputd",
            "fail",
            f"active but backend={data.get('backend')!r}; expected 'alsa'",
            reason=REASON_OUTPUTD_BACKEND_NOT_ALSA,
        )
    sink_mode = data.get("sink_mode") or "single_alsa"
    outputd_env = outputd_reconciled_env()
    active_channels = _outputd_active_channels_from_env(outputd_env)
    active_single_alsa = sink_mode == "single_alsa" and active_channels is not None
    expected_dac_pcm = (
        DUAL_APPLE_USB_C_DAC_4CH_ID
        if sink_mode == "dual_apple"
        else _OUTPUTD_EXPECTED_DAC_PCM
    )
    transport_health = _outputd_transport_health(
        data,
        content,
        dac,
        outputd_env=outputd_env,
        sink_mode=sink_mode,
        active_channels=active_channels,
        expected_dac_pcm=expected_dac_pcm,
    )
    if isinstance(transport_health, CheckResult):
        return transport_health
    (
        transport_evidence_warning,
        local_pipe_detail,
        reference_detail,
        content_hop,
    ) = transport_health
    active_detail, dual_detail, dual_warning = _outputd_dual_apple_health(
        data,
        sink_mode=sink_mode,
        active_single_alsa=active_single_alsa,
        active_channels=active_channels,
    )
    buffer_health = _outputd_buffer_health(data, content, content_hop=content_hop)
    if isinstance(buffer_health, CheckResult):
        return buffer_health
    ring_detail = buffer_health
    progress = work_loop_progress(data, "outputd")
    dac_xruns = int(dac.get("xrun_count", 0) or 0)
    xrun_warning = _outputd_xrun_rate_warning(dac)
    content_empty = int(content.get("empty_periods", 0) or 0)
    content_partial = int(content.get("partial_periods", 0) or 0)
    content_eagain = int(content.get("eagain_count", 0) or 0)
    frames = int(dac.get("frames_written", 0) or 0)
    bridge_detail = _outputd_content_bridge_detail(data)
    tts_raw = data.get("tts")
    tts = tts_raw if isinstance(tts_raw, dict) else {}
    tts_pending = int(tts.get("pending_frames", 0) or 0)
    tts_over_budget = bool(tts.get("over_budget", False))
    tts_over_budget_ms = int(tts.get("over_budget_ms", 0) or 0)
    tts_over_budget_streak_ms = int(
        tts.get("over_budget_streak_ms", 0) or 0
    )
    tts_max_pending = int(tts.get("max_pending_frames", 0) or 0)
    tts_dropped_commands = int(tts.get("dropped_commands", 0) or 0)
    tts_dropped_audio_frames = int(
        tts.get("dropped_audio_frames", 0) or 0
    )
    tts_connections_rejected = int(tts.get("connections_rejected", 0) or 0)
    tts_frame_timeouts = int(tts.get("frame_timeouts", 0) or 0)
    loudness_health = _outputd_loudness_health(data)
    if isinstance(loudness_health, CheckResult):
        return loudness_health
    loudness_detail = loudness_health
    if progress.state == "stale":
        return CheckResult(
            "jasper-outputd",
            "warn",
            f"active but last_progress_age_ms={progress.age_ms} "
            "(work loop may be wedged; watchdog should fire soon)",
            reason=REASON_OUTPUTD_PROGRESS_STALE,
        )
    if dual_warning is not None:
        return CheckResult(
            "jasper-outputd",
            "warn",
            f"active but {dual_warning}. {dual_detail.lstrip(', ')}",
            reason=REASON_OUTPUTD_DUAL_APPLE_NOT_LINKED,
        )
    if tts_over_budget or tts_pending > 48000 * 2:
        return CheckResult(
            "jasper-outputd",
            "warn",
            f"active but tts.pending_frames={tts_pending} (>2s). "
            f"over_budget_streak_ms={tts_over_budget_streak_ms}. "
            "TTS producer may be outrunning outputd playback.",
            reason=REASON_OUTPUTD_TTS_OVER_BUDGET,
        )
    if xrun_warning is not None:
        return CheckResult(
            "jasper-outputd",
            "warn",
            f"active but {xrun_warning}. xruns={dac_xruns}. "
            "A sustained, recent xrun rate means audible dropouts — check "
            "CPU contention (jasper-camilla RT scheduling), DAC buffer sizing "
            "(JASPER_OUTPUTD_DAC_BUFFER_FRAMES), and "
            "`journalctl -u jasper-outputd | grep xrun`.",
            reason=REASON_OUTPUTD_XRUN_RATE_SUSTAINED,
        )
    status = "warn" if transport_evidence_warning else "ok"
    # Cumulative-since-start ceiling counters, same idiom as dropped_commands
    # below: never their own escalation (one boot-time refusal would latch
    # warn until restart), but worth a pinnable reason when nothing else did.
    if transport_evidence_warning:
        evidence_reason = REASON_OUTPUTD_TRANSPORT_EVIDENCE_UNKNOWN
    elif tts_connections_rejected:
        evidence_reason = REASON_OUTPUTD_TTS_CONNECTIONS_REJECTED
    elif tts_frame_timeouts:
        evidence_reason = REASON_OUTPUTD_TTS_FRAME_TIMEOUTS
    else:
        evidence_reason = ""
    transport_detail = (
        f", {transport_evidence_warning}" if transport_evidence_warning else ""
    )
    return CheckResult(
        "jasper-outputd",
        status,
        f"active, backend=alsa, frames_written={frames}, "
        f"content_buffer_frames={content.get('buffer_frames')}, "
        f"dac_buffer_frames={dac.get('buffer_frames')}, "
        f"xruns={dac_xruns}, "
        f"content_empty_periods={content_empty}, "
        f"content_partial_periods={content_partial}, "
        f"content_eagain_count={content_eagain}, "
        f"{local_pipe_detail}, "
        f"tts_pending_frames={tts_pending}, "
        f"tts_max_pending_frames={tts_max_pending}, "
        f"tts_over_budget_ms={tts_over_budget_ms}, "
        f"tts_dropped_commands={tts_dropped_commands}, "
        f"tts_dropped_audio_frames={tts_dropped_audio_frames}, "
        f"tts_connections_rejected={tts_connections_rejected}, "
        f"tts_frame_timeouts={tts_frame_timeouts}, "
        f"{bridge_detail}, "
        f"{reference_detail}, "
        f"{loudness_detail}, "
        f"progress_age_ms={progress.age_ms}"
        f"{active_detail}"
        f"{dual_detail}"
        f"{ring_detail}"
        f"{transport_detail}",
        reason=evidence_reason,
    )


@doctor_check(core=True)
def check_outputd_dac_render() -> CheckResult:
    """Fail a `type null` pcm.outputd_dac while outputd opens it over ALSA.

    A null-rendered DAC PCM opens and negotiates like the real card, so
    outputd's own STATUS (pcm name, 48 kHz, period, buffer) cannot tell the
    two apart and outputd spins on it until systemd reboots the box; only the
    rendered ALSA config can. See issue #4605.
    """
    label = "outputd DAC render"
    env = outputd_reconciled_env()
    # Both keys default as the unit's own Environment= lines do
    # (deploy/systemd/jasper-outputd.service): a box with no outputd.env runs
    # alsa on outputd_dac. The reconciler writes the DAC PCM on every branch
    # (the composite sink opens the dual-Apple PCM, never outputd_dac).
    backend = str(env.get("JASPER_OUTPUTD_BACKEND") or "alsa").strip()
    dac_pcm = (
        str(env.get("JASPER_OUTPUTD_DAC_PCM") or "").strip()
        or _OUTPUTD_EXPECTED_DAC_PCM
    )
    if backend != "alsa" or dac_pcm != _OUTPUTD_EXPECTED_DAC_PCM:
        return CheckResult(
            label,
            "skipped",
            f"outputd does not open pcm.{_OUTPUTD_EXPECTED_DAC_PCM}: "
            f"backend={backend!r}, dac_pcm={dac_pcm!r}",
            reason=REASON_OUTPUTD_DAC_RENDER_NOT_OPENED,
        )
    active = evidence.asound_conf_text(ASOUND_CONF_PATH)
    if active is None:
        return CheckResult(
            label,
            "skipped",
            f"can't read {ASOUND_CONF_PATH}",
            reason=REASON_OUTPUTD_DAC_RENDER_UNRESOLVED,
        )
    block = asound_pcm_block(active, dac_pcm)
    rendered = _ASOUND_BLOCK_TYPE_RE.search(block) if block is not None else None
    if rendered is None:
        return CheckResult(
            label,
            "skipped",
            f"{ASOUND_CONF_PATH} declares no pcm.{dac_pcm} type",
            reason=REASON_OUTPUTD_DAC_RENDER_UNRESOLVED,
        )
    if rendered.group(1) == "null":
        return CheckResult(
            label,
            "fail",
            f"{ASOUND_CONF_PATH} renders pcm.{dac_pcm} as `type null` while "
            f"outputd opens it as the DAC (JASPER_OUTPUTD_BACKEND={backend}): "
            "playback is discarded. Re-run jasper-audio-hardware-reconcile "
            "with the DAC attached.",
            reason=REASON_OUTPUTD_DAC_RENDERED_NULL,
            # Not gated on jasper-control: outputd keeps writing periods
            # into `type null`, so no signal-path code names this silence.
            speaker_silent=True,
        )
    return CheckResult(label, "ok", f"pcm.{dac_pcm} type {rendered.group(1)}")


@doctor_check(needs=("check_outputd_service",))
def check_aec_clock_drift() -> CheckResult:
    """Surface the passive chip-AEC clock-drift estimate (Layer 0).

    Reads ``reference_outputs.aec_clock`` from outputd STATUS — the observe-only
    SRO (sample-rate-offset) estimator's verdict, ppm, and latency budget. Purely
    diagnostic; no audio path depends on it.

      - skipped when the chip reference is not configured.
      - warn only when sro_estimator_status == "untrusted".
      - ok otherwise: coherent, compensable (a real steady offset, the expected
        state on independent-clock DACs like the HiFiBerry), and observing
        (still measuring) are all healthy.
    """
    label = "AEC clock drift"
    if evidence.unit_state(OUTPUTD_SERVICE) is None:
        return systemctl_unavailable_result(label)
    # A unit or STATUS fault fails check_outputd_service, which this row needs.
    data = evidence.outputd_status().payload or {}
    reference_outputs_raw = data.get("reference_outputs")
    reference_outputs = reference_outputs_raw if isinstance(reference_outputs_raw, dict) else {}
    if reference_outputs.get("chip_ref_pcm") is None:
        return CheckResult(
            label,
            "skipped",
            "chip reference not configured",
            reason=REASON_AEC_CLOCK_CHIP_REF_NOT_CONFIGURED,
        )
    chip_ref_writer = reference_outputs.get("chip_ref_writer")
    if isinstance(chip_ref_writer, dict) and not bool(
        chip_ref_writer.get("active", chip_ref_writer.get("enabled", False))
    ):
        writer_status = str(chip_ref_writer.get("status") or "unknown")
        recovery = (
            "outputd is retrying the optional AEC reference device"
            if writer_status in {"connecting", "degraded"}
            else "the reference worker stopped; correct the device/config and "
            "restart jasper-outputd"
        )
        return CheckResult(
            label,
            "warn",
            "chip reference is desired but unavailable; speaker playback remains "
            f"active and {recovery} "
            f"(status={writer_status}, "
            f"open_errors={chip_ref_writer.get('open_error_count')}, "
            f"retries={chip_ref_writer.get('retry_count')})",
            reason=REASON_AEC_CLOCK_CHIP_REF_UNAVAILABLE,
        )
    aec_clock = reference_outputs.get("aec_clock") or {}
    verdict = aec_clock.get("verdict")
    status = aec_clock.get("sro_estimator_status")
    sro_ppm = aec_clock.get("chip_ref_sro_ppm")
    reason = aec_clock.get("verdict_reason")
    latency = aec_clock.get("latency") or {}
    dac_ms = latency.get("dac_presentation_ms")
    playback_ms = latency.get("playback_queue_ms")
    chip_ref_ms = latency.get("chip_ref_queue_ms")
    detail = (
        f"verdict={verdict}, sro_estimator_status={status}, "
        f"chip_ref_sro_ppm={sro_ppm}, "
        f"dac_presentation_ms={dac_ms}, playback_queue_ms={playback_ms}, "
        f"chip_ref_queue_ms={chip_ref_ms}"
    )
    # "observing" (still measuring at startup) and "compensable" (expected on
    # independent-clock DACs) are both healthy.
    if status == "untrusted":
        return CheckResult(
            label,
            "warn",
            f"chip-AEC clock drift cannot be trusted: {reason}. {detail}",
            reason=REASON_AEC_CLOCK_UNTRUSTED,
        )
    return CheckResult(label, "ok", detail)
