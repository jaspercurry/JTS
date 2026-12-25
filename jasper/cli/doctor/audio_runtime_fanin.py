# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks for the jasper-fanin mixer and its ALSA wiring.

Second link of the one-way import chain ``audio_runtime_camilla`` -> ``_fanin`` ->
``_outputd`` -> ``_ring``: this module may import only from the first.
`CheckResult.reason` vocabulary and the skipped-vs-ok rule: ADR-0233 rule 3.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import os
import re
from pathlib import Path

from ...audio_measurement.correction_lane import CORRECTION_SUBSTREAM
from jasper.fanin.coupling import RING_WIRE_FORMAT_WIDE
from jasper.measurement_window.window import MEASUREMENT_FANIN_LABEL
from jasper.local_sources.music_sources import SOURCE_SPECS, Source
from ...platform.status_socket import FANIN_STATUS_SOCKET, work_loop_progress
from ._evidence import evidence
from ._registry import doctor_check
from ._shared import (
    CheckResult,
    service_state_failure,
    silence_unobserved,
)
from jasper.platform.service_units import FANIN_SERVICE

if TYPE_CHECKING:
    from jasper.platform.status_types import FaninStatus



REASON_ASOUND_CONF_MISSING = "asound_conf_missing"
REASON_ASOUND_CONF_UNREADABLE = "asound_conf_unreadable"
REASON_ASOUND_LANE_MISSING = "asound_lane_missing"
REASON_ASOUND_LANE_WRONG_SLAVE = "asound_lane_wrong_slave"
REASON_ASOUND_LANE_WIDTH_SHEAR = "asound_lane_width_shear"

REASON_FANIN_UNIT_MISSING = "fanin_unit_missing"
REASON_FANIN_UNIT_NOT_ENABLED = "fanin_unit_not_enabled"
REASON_FANIN_INACTIVE = "fanin_inactive"
REASON_FANIN_STATUS_UNREACHABLE = "fanin_status_unreachable"
REASON_FANIN_STATUS_MALFORMED = "fanin_status_malformed"
REASON_FANIN_PROGRESS_STALE = "fanin_progress_stale"
REASON_FANIN_INPUT_BUFFER_UNDERSIZED = "fanin_input_buffer_undersized"

REASON_FANIN_TTS_PROTOCOL_ERRORS = "fanin_tts_protocol_errors"
REASON_FANIN_TTS_AUDIO_DROPPED = "fanin_tts_audio_dropped"
REASON_FANIN_TTS_CONNECTIONS_REJECTED = "fanin_tts_connections_rejected"
REASON_FANIN_TTS_FRAME_TIMEOUTS = "fanin_tts_frame_timeouts"
REASON_FANIN_TTS_DROPPED_RECENTLY = "fanin_tts_dropped_recently"

REASON_FANIN_SCHED_POLICY_UNREPORTED = "fanin_sched_policy_unreported"
REASON_FANIN_SCHED_POLICY_NOT_FIFO = "fanin_sched_policy_not_fifo"

# How recent a TTS drop has to be to be worth a row: long enough for one listening
# session's doctor runs, short enough that a boot-time drop does not latch the row.
FANIN_TTS_DROP_RECENT_MS = 900_000

REASON_HOST_CLOCK_DISABLED = "host_clock_disabled"
REASON_HOST_CLOCK_ACTUATOR_UNAVAILABLE = "host_clock_actuator_unavailable"
REASON_HOST_CLOCK_L2_FALLBACK = "host_clock_l2_fallback"
REASON_HOST_CLOCK_PROBING = "host_clock_probing"

REASON_ALOOP_NOT_LOADED = "aloop_not_loaded"
REASON_ALOOP_PROC_UNREADABLE = "aloop_proc_unreadable"
REASON_ALOOP_UNREGISTERED_SUBSTREAM_OPEN = "aloop_unregistered_substream_open"


ASOUND_CONF_PATH = Path("/etc/asound.conf")

# The snd-aloop card id, pinned by deploy/modprobe.d/snd-aloop.conf.
_ALOOP_CARD_ID = "Loopback"


def asound_pcm_block(text: str, name: str) -> str | None:
    """A top-level pcm.NAME block body from our own generated asoundrc, where each
    block ends at the next `pcm.`/`ctl.` definition; not a general ALSA parser.
    """
    pattern = re.compile(rf"^pcm\.{re.escape(name)}\s*\{{", re.MULTILINE)
    match = pattern.search(text)
    if not match:
        return None
    tail = text[match.start():]
    next_def = re.search(r"^(?:pcm|ctl)\.", tail[match.end() - match.start():], re.MULTILINE)
    if next_def:
        return tail[:match.end() - match.start() + next_def.start()]
    return tail

# `(fan-in STATUS label, asound alias, substream pair)` for each aloop lane.
# USB is absent because it reads the gadget directly or nothing at all.
_ALOOP_LANES: tuple[tuple[str, str, int], ...] = (
    (SOURCE_SPECS[Source.SPOTIFY].fanin_label, "librespot_substream", 0),
    (SOURCE_SPECS[Source.AIRPLAY].fanin_label, "shairport_substream", 1),
    (SOURCE_SPECS[Source.BLUETOOTH].fanin_label, "bluealsa_substream", 2),
    (MEASUREMENT_FANIN_LABEL, CORRECTION_SUBSTREAM, 4),
)

# Device 0 is the playback half renderers write; fan-in reads device 1.
_ASOUND_EXPECTED_ALIASES = {
    alias: f"hw:{_ALOOP_CARD_ID},0,{pair}"
    for _label, alias, pair in _ALOOP_LANES
}


@doctor_check()
def check_fanin_asound_wiring() -> CheckResult:
    """The deployed RENDERER side of the snd-aloop graph matches
    `deploy/alsa/asoundrc.jasper`. The ring is covered by
    `check_ring_platform_assets` and `check_ring_geometry_coherence`.
    """
    label = "fan-in ALSA wiring"
    path = ASOUND_CONF_PATH
    if not path.exists():
        return CheckResult(
            label,
            "fail",
            f"{path} missing — re-run install.sh",
            reason=REASON_ASOUND_CONF_MISSING,
        )
    active = evidence.asound_conf_text(path)
    if active is None:
        return CheckResult(
            label,
            "fail",
            f"can't read {path}",
            reason=REASON_ASOUND_CONF_UNREADABLE,
        )

    # snd-aloop pins both halves of a cable to one format, and the reader half is
    # jasper-fanin, whose capture opens are the constant
    # `mixer::pcm_open::LANE_CAPTURE_FORMAT`.
    wire = RING_WIRE_FORMAT_WIDE
    missing: list[str] = []
    wrong: list[str] = []
    sheared: list[str] = []
    for alias, slave in _ASOUND_EXPECTED_ALIASES.items():
        block = asound_pcm_block(active, alias)
        if block is None:
            missing.append(alias)
        elif (
            f'pcm "{slave}"' not in block
            or "rate 48000" not in block
            or "channels 2" not in block
        ):
            wrong.append(f"{alias}≠{slave}")
        elif f"format {wire}" not in block:
            # Apart from a wrong slave: only the lane's WIDTH disagrees, which has
            # its own remedy.
            sheared.append(alias)
    if missing or wrong or sheared:
        parts = []
        if missing:
            parts.append("missing " + ", ".join(missing))
        if wrong:
            parts.append("wrong slave " + ", ".join(wrong))
        if sheared:
            parts.append(
                f"lane width ≠ {wire} (the program wire): "
                + ", ".join(sheared)
            )
        # One row can carry several classes; the reason names the worst.
        drift_reason = (
            REASON_ASOUND_LANE_MISSING if missing
            else REASON_ASOUND_LANE_WRONG_SLAVE if wrong
            else REASON_ASOUND_LANE_WIDTH_SHEAR
        )
        return CheckResult(
            label,
            "fail",
            "; ".join(parts) + f". Every slave must be 48000/2/{wire} over its "
            "own substream. Re-run deploy/install.sh to restore the fan-in "
            "asoundrc.",
            reason=drift_reason,
        )

    return CheckResult(label, "ok", "renderer/test lanes 0..4")

@doctor_check(core=True)
def check_fanin_service() -> CheckResult:
    """jasper-fanin, which all renderer audio needs, is enabled, running and answers
    STATUS; else ``fail``.

    ``warn`` for a stale work loop, an input buffer under its validated size, or an
    off-contract assistant gain. The row names every such fault; its reason is the
    FIRST one found.
    """
    service_failure = service_state_failure(
        "jasper-fanin service",
        FANIN_SERVICE,
        missing=REASON_FANIN_UNIT_MISSING,
        not_enabled=REASON_FANIN_UNIT_NOT_ENABLED,
        inactive=REASON_FANIN_INACTIVE,
    )
    if service_failure is not None:
        return service_failure

    status = evidence.fanin_status()
    if status.unreachable:
        return CheckResult(
            "jasper-fanin service",
            "fail",
            f"active but UDS probe at {FANIN_STATUS_SOCKET} failed: {status.error}. "
            f"Fan-in is mandatory; without STATUS doctor cannot verify "
            f"the live graph, buffers, or watchdog progress. "
            f"check: journalctl -u jasper-fanin | tail",
            reason=REASON_FANIN_STATUS_UNREACHABLE,
            speaker_silent=silence_unobserved(),
        )
    data = status.payload
    if data is None:
        return CheckResult(
            "jasper-fanin service",
            "fail",
            f"active but UDS STATUS is unusable: {status.error}",
            reason=REASON_FANIN_STATUS_MALFORMED,
        )

    output = data.get("output")
    if not isinstance(output, dict):
        return CheckResult(
            "jasper-fanin service",
            "fail",
            "active but UDS STATUS is unusable: no output{} in the reply",
            reason=REASON_FANIN_STATUS_MALFORMED,
        )
    progress = work_loop_progress(data, "fanin")
    frames = output.get("frames_written", 0)
    input_buffer_frames = data.get("input_buffer_frames")
    inputs = data.get("inputs")
    input_xruns = []
    for inp in inputs if isinstance(inputs, list) else []:
        try:
            count = int(inp.get("xrun_count", 0))
        except (TypeError, ValueError, AttributeError):
            continue
        if count:
            input_xruns.append(f"{inp.get('label', '?')}={count}")
    tts_raw = data.get("tts")
    tts = tts_raw if isinstance(tts_raw, dict) else {}

    # None of these returns early: an undersized buffer must not mask a wedged work
    # loop.
    faults: list[tuple[str, str]] = []
    if progress.state == "stale":
        faults.append((REASON_FANIN_PROGRESS_STALE, "the work loop may be wedged"))
    if isinstance(input_buffer_frames, int) and input_buffer_frames < 4096:
        faults.append((
            REASON_FANIN_INPUT_BUFFER_UNDERSIZED,
            "input_buffer_frames is below the 4096 AirPlay WiFi burst "
            "absorption was validated at — check JASPER_FANIN_INPUT_BUFFER_FRAMES",
        ))

    loudness_raw = tts.get("assistant_loudness")
    loudness = loudness_raw if isinstance(loudness_raw, dict) else {}
    decision_seen = bool(loudness.get("decision_seen", False))
    calibrated = bool(loudness.get("calibrated", False))
    final_gain = loudness.get("final_gain_db")
    tts_detail = (
        f"tts_pending_frames={tts.get('pending_frames', 0)}, "
        f"assistant_loudness_decision={decision_seen}, "
        f"assistant_loudness_calibrated={calibrated}, "
        f"assistant_final_gain_db={final_gain}"
    )
    detail = (
        f"active, frames_written={frames}, "
        f"transport={output.get('transport')}, "
        f"input_buffer_frames={input_buffer_frames}, "
        f"input xruns={','.join(input_xruns) or '0'}, "
        f"progress_age_ms={progress.age_ms}, "
        f"{tts_detail}"
    )
    if faults:
        fault_reason = faults[0][0]
        return CheckResult(
            "jasper-fanin service",
            "warn",
            f"{detail}; " + "; ".join(message for _, message in faults),
            reason=fault_reason,
        )
    return CheckResult("jasper-fanin service", "ok", detail)


def _host_clock_health_from_status(data: FaninStatus) -> CheckResult:
    label = "USB host clock"
    host_clock_raw = data.get("host_clock")
    host_clock = host_clock_raw if isinstance(host_clock_raw, dict) else {}
    if host_clock.get("enabled") is not True:
        return CheckResult(
            label,
            "ok",
            "disabled (no host-clock health claim)",
            reason=REASON_HOST_CLOCK_DISABLED,
        )

    ladder = str(host_clock.get("ladder") or "unknown")
    reason_value = host_clock.get("fallback_reason")
    reason = str(reason_value) if reason_value is not None else "none"
    actuator_raw = host_clock.get("actuator")
    actuator = actuator_raw if isinstance(actuator_raw, dict) else {}
    probe_raw = host_clock.get("probe")
    probe = probe_raw if isinstance(probe_raw, dict) else {}

    ready = actuator.get("ready") is True
    capture_generation = actuator.get("capture_generation")
    control_generation = actuator.get("control_generation")
    generations_match = (
        isinstance(capture_generation, int)
        and capture_generation > 0
        and control_generation == capture_generation
    )
    counters = (
        f"refreshes={actuator.get('refreshes', '?')}, "
        f"open_failures={actuator.get('open_failures', '?')}, "
        f"write_failures={actuator.get('write_failures', '?')}"
    )
    phase = probe.get("phase")
    attempt = probe.get("attempt")
    max_attempts = probe.get("max_attempts")

    if ladder == "probing":
        # Bounded acquisition states, not permanent failures. A fresh session whose
        # ctl device is still opening has `ready` False, so this comes BEFORE the
        # actuator-unavailable fail below.
        return CheckResult(
            label,
            "ok",
            f"recovering: phase={phase}, attempt={attempt}/{max_attempts}, "
            f"generations={capture_generation}/{control_generation}; {counters}",
            reason=REASON_HOST_CLOCK_PROBING,
        )

    if not ready or not generations_match:
        return CheckResult(
            label,
            "fail",
            f"actuator unavailable/mismatched: ladder={ladder}, "
            f"fallback_reason={reason}, capture_generation={capture_generation}, "
            f"control_generation={control_generation}, ready={ready}; {counters}. "
            "Audio remains on the direct resampler fallback; check "
            "`journalctl -u jasper-fanin | grep host_clock_control` and the UAC2 gadget.",
            reason=REASON_HOST_CLOCK_ACTUATOR_UNAVAILABLE,
        )

    if ladder == "l2_fallback":
        return CheckResult(
            label,
            "warn",
            f"persistent L2 fallback: fallback_reason={reason}, "
            f"capture_generation={capture_generation}, control_generation={control_generation}; "
            f"{counters}. Stop/start creates a new session; a gadget generation "
            "change self-heals automatically.",
            reason=REASON_HOST_CLOCK_L2_FALLBACK,
        )

    return CheckResult(
        label,
        "ok",
        f"ladder={ladder}, generations={capture_generation}/{control_generation}, "
        f"probe_final={probe.get('final_result')}, retries={probe.get('retries')}; {counters}",
    )


def _fanin_payload(label: str) -> FaninStatus | CheckResult:
    """The fan-in STATUS reply, or a ``skipped`` row for a read that failed:
    ``needs=`` blocks a row only when the service row FAILED, not when it was
    skipped for systemctl.
    """
    status = evidence.fanin_status()
    if status.payload is not None:
        return status.payload
    return CheckResult(
        label,
        "skipped",
        f"STATUS not read: {status.error}",
        reason=(
            REASON_FANIN_STATUS_UNREACHABLE if status.unreachable
            else REASON_FANIN_STATUS_MALFORMED
        ),
    )


@doctor_check(needs=("check_fanin_service",))
def check_fanin_host_clock() -> CheckResult:
    """Persistent USB host-clock recovery/fallback, with its cause."""
    data = _fanin_payload("USB host clock")
    if isinstance(data, CheckResult):
        return data
    return _host_clock_health_from_status(data)

@doctor_check(needs=("check_fanin_service",))
def check_fanin_tts_drops() -> CheckResult:
    """Fan-in TTS protocol errors and pending-budget drops.

    fan-in drops whole TTS audio commands that arrive while its bounded pending
    queue is full (blocking the socket reader would stall barge-in FLUSH behind
    queued audio). The Python writer paces itself to stay under that budget
    (`_OUTPUTD_PACE_AHEAD_SEC` in jasper/voice/tts_playout.py), so a drop means
    assistant or cue audio audibly skipped.

    The counters are CUMULATIVE SINCE FAN-IN START, so only
    `tts.last_drop_age_ms` inside FANIN_TTS_DROP_RECENT_MS warns; the counters alone
    are an ``ok`` that carries its reason.
    """
    name = "fan-in TTS delivery"
    data = _fanin_payload(name)
    if isinstance(data, CheckResult):
        return data
    tts_raw = data.get("tts")
    tts = tts_raw if isinstance(tts_raw, dict) else {}

    drop_age_ms = tts.get("last_drop_age_ms")
    if (
        isinstance(drop_age_ms, (int, float))
        and not isinstance(drop_age_ms, bool)
        and 0 <= drop_age_ms <= FANIN_TTS_DROP_RECENT_MS
    ):
        return CheckResult(
            name,
            "warn",
            f"TTS audio dropped {int(drop_age_ms) // 1000}s ago — an assistant "
            "reply or cue was audibly garbled. Check `journalctl -u jasper-fanin "
            "| grep tts_command_dropped` and the voice daemon's `paced` turn "
            "accounting; an unpaced writer or a pacing regression is the usual "
            "cause.",
            reason=REASON_FANIN_TTS_DROPPED_RECENTLY,
        )

    dropped_frames = int(tts.get("dropped_audio_frames") or 0)
    dropped_commands = int(tts.get("dropped_commands") or 0)
    protocol_errors = int(tts.get("protocol_errors") or 0)
    connections_rejected = int(tts.get("connections_rejected") or 0)
    frame_timeouts = int(tts.get("frame_timeouts") or 0)
    budget = (
        f"pending_frames={tts.get('pending_frames')}, "
        f"budget_frames={tts.get('budget_frames')}"
    )
    if protocol_errors:
        return CheckResult(
            name,
            "ok",
            f"{protocol_errors} TTS socket protocol error(s) since fan-in "
            f"start ({budget}) — assistant and cue audio may have been mute "
            "for those. Check `journalctl -u jasper-fanin | grep "
            "tts_socket.protocol_error` for a voice/fan-in wire mismatch or "
            "malformed client.",
            reason=REASON_FANIN_TTS_PROTOCOL_ERRORS,
        )
    if dropped_frames or dropped_commands:
        output = data.get("output")
        sample_rate = int((output if isinstance(output, dict) else {}).get("sample_rate") or 48_000)
        dropped_sec = dropped_frames / float(sample_rate)
        return CheckResult(
            name,
            "ok",
            f"{dropped_commands} audio command(s) / ~{dropped_sec:.1f}s of "
            f"TTS audio dropped at the pending budget since fan-in start "
            f"({budget}) — those assistant replies were audibly "
            "garbled/fast-forwarded. Check `journalctl -u jasper-fanin | grep "
            "tts_command_dropped` and the voice daemon's `paced` turn "
            "accounting; an unpaced writer or a pacing regression is the "
            "usual cause.",
            reason=REASON_FANIN_TTS_AUDIO_DROPPED,
        )
    if connections_rejected:
        return CheckResult(
            name,
            "ok",
            f"{connections_rejected} TTS connection(s) refused at the client "
            f"slot ceiling since fan-in start ({budget}) — a producer could "
            "not attach for those. Check `journalctl -u jasper-fanin | grep "
            "tts_socket.connection_rejected` for a leaked slot or a burst of "
            "concurrent producers.",
            reason=REASON_FANIN_TTS_CONNECTIONS_REJECTED,
        )
    if frame_timeouts:
        return CheckResult(
            name,
            "ok",
            f"{frame_timeouts} TTS frame read timeout(s) since fan-in start "
            f"({budget}) — a connected producer stalled mid-command. Check "
            "`journalctl -u jasper-fanin | grep tts_socket.frame_timeout` "
            "for a wedged or slow TTS writer.",
            reason=REASON_FANIN_TTS_FRAME_TIMEOUTS,
        )
    return CheckResult(name, "ok", f"none since fan-in start ({budget})")


@doctor_check(needs=("check_fanin_service",))
def check_fanin_sched_policy() -> CheckResult:
    """jasper-fanin's mixer loop must run SCHED_FIFO. Demoted to SCHED_OTHER it
    misses deadlines under load while its counters stay clean, which the household
    hears as intermittent skipping with no xrun to point at.
    """
    name = "fan-in scheduling policy"
    data = _fanin_payload(name)
    if isinstance(data, CheckResult):
        return data
    raw = data.get("sched_policy")
    policy = raw.strip() if isinstance(raw, str) else ""
    # "unknown" is the daemon's sched_getscheduler() error return: nothing was
    # observed.
    if not policy or policy.lower() == "unknown":
        return CheckResult(
            name,
            "skipped",
            "jasper-fanin STATUS reports no sched_policy on this build",
            reason=REASON_FANIN_SCHED_POLICY_UNREPORTED,
        )
    if policy.upper() != "SCHED_FIFO":
        return CheckResult(
            name,
            "warn",
            f"jasper-fanin is running {policy}, not SCHED_FIFO — the mixer "
            "loop can miss its period under load without recording an xrun. "
            "Check the unit's CPUSchedulingPolicy= and whether "
            "sched_setscheduler failed at start "
            "(`journalctl -u jasper-fanin | grep sched`).",
            reason=REASON_FANIN_SCHED_POLICY_NOT_FIFO,
        )
    return CheckResult(name, "ok", policy)


# The aloop-remnant guard (ADR-0100): every OPEN aloop substream has a registered
# purpose, derived from `_ALOOP_LANES`. Nothing writes or reads pairs 3, 5, 6 and 7,
# so an open one there has resurrected a deleted lane: a WARN naming a pid, not a
# broken speaker. They stay reserved because pcm_substreams stays 8, so no surviving
# pair renumbers (deploy/modprobe.d/snd-aloop.conf).
#
# Bounded at 4 PCM directories x `_ALOOP_SUBSTREAMS` status reads. Shares the
# "audio-probe" lane with `check_renderer_device_resolvable`, whose `aplay` probe
# would otherwise read as an offender.

#: procfs ALSA root; `JASPER_ASOUND_ROOT` overrides it for tests.
_ALOOP_PROC_ROOT_ENV = "JASPER_ASOUND_ROOT"
_ALOOP_PROC_ROOT_DEFAULT = "/proc/asound"

_ALOOP_PCM_DIRS = ("pcm0p", "pcm0c", "pcm1p", "pcm1c")

#: `pcm_substreams=8` in deploy/modprobe.d/snd-aloop.conf: pairs 0..7. Pinned against
#: that file by tests/test_doctor_audio_runtime_fanin.py.
_ALOOP_SUBSTREAMS = 8

#: Cap on how many offenders the warn detail spells out.
_ALOOP_OFFENDER_DETAIL_CAP = 4


def _aloop_proc_root() -> Path:
    return Path(
        os.environ.get(_ALOOP_PROC_ROOT_ENV, _ALOOP_PROC_ROOT_DEFAULT)
    )


def _derive_registered_pairs() -> dict[int, str]:
    """``{pair: provenance}`` from the owning lane table."""
    return {
        pair: f"fan-in input lane {label!r}"
        for label, _alias, pair in _ALOOP_LANES
    }


def _aloop_substream_owner(status_text: str) -> str:
    """Best-effort ``pid=N comm=… cgroup=…`` for an open substream, or ``""``: the
    owner can exit between the status read and the comm read.
    """
    m = re.search(r"owner_pid\s*:\s*(\d+)", status_text)
    if not m:
        return ""
    pid = m.group(1)
    parts = [f"pid={pid}"]
    for name, path in (
        ("comm", Path(f"/proc/{pid}/comm")),
        ("cgroup", Path(f"/proc/{pid}/cgroup")),
    ):
        try:
            value = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not value:
            continue
        if name == "cgroup":
            # The leaf unit only; the full cgroup path is long.
            value = value.splitlines()[-1].rsplit("/", 1)[-1]
        parts.append(f"{name}={value}")
    return " ".join(parts)


@doctor_check(exclusive_group="audio-probe")
def check_aloop_registered_substreams() -> CheckResult:
    """No snd-aloop substream is open without a registered purpose; see the comment
    above. An absent card or an unreadable /proc is ``skipped``.
    """
    label = "aloop remnant"

    card_dir = _aloop_proc_root() / _ALOOP_CARD_ID
    if not card_dir.is_dir():
        return CheckResult(
            label,
            "skipped",
            f"snd-aloop not loaded ({card_dir} absent) — no aloop remnant "
            "on this box",
            reason=REASON_ALOOP_NOT_LOADED,
        )

    registered_pairs = _derive_registered_pairs()

    offenders: list[str] = []
    registered_open: set[int] = set()
    unreadable = 0
    scanned = 0

    for pcm_dir in _ALOOP_PCM_DIRS:
        for pair in range(_ALOOP_SUBSTREAMS):
            status_path = card_dir / pcm_dir / f"sub{pair}" / "status"
            try:
                text = status_path.read_text(
                    encoding="utf-8", errors="replace"
                )
            except FileNotFoundError:
                # A substream this kernel does not expose is not a fault.
                continue
            except OSError:
                unreadable += 1
                continue
            scanned += 1
            stripped = text.strip()
            first = stripped.splitlines()[0].strip() if stripped else ""
            if not first or first == "closed":
                continue
            if pair in registered_pairs:
                registered_open.add(pair)
                continue
            owner = _aloop_substream_owner(text)
            offenders.append(
                f"{pcm_dir}/sub{pair} ({first})"
                + (f" {owner}" if owner else " owner unreadable")
            )

    if scanned == 0:
        return CheckResult(
            label,
            "skipped",
            f"snd-aloop card present at {card_dir} but no substream status "
            f"was readable ({unreadable} read error(s)) — the remnant's scope "
            "could not be verified",
            reason=REASON_ALOOP_PROC_UNREADABLE,
        )

    if offenders:
        shown = offenders[:_ALOOP_OFFENDER_DETAIL_CAP]
        more = len(offenders) - len(shown)
        suffix = f" (+{more} more)" if more > 0 else ""
        return CheckResult(
            label,
            "warn",
            "snd-aloop substream(s) open with no registered purpose in this "
            f"phase: {'; '.join(shown)}{suffix}. Only fan-in's four aloop "
            "capture lanes (pairs 0-2 and 4) are registered; pairs 3, 5, 6 and "
            "7 have no lane left to open (the USB lane reads the gadget capture "
            "directly, and ADR-0100 moved the content lane and the summed music "
            "output to SHM rings). "
            "A holder there means a rolled-back binary or a stale "
            "/etc/asound.conf resurrected a deleted lane. Identify the process "
            "above, stop it, and re-run `bash scripts/deploy-to-pi.sh` to "
            "restore the shipped ALSA config.",
            reason=REASON_ALOOP_UNREGISTERED_SUBSTREAM_OPEN,
        )

    open_pairs = sorted(registered_open)
    detail = (
        f"scoped: {len(registered_pairs)} of {_ALOOP_SUBSTREAMS} pairs "
        f"still registered (fan-in's capture lanes); no aloop remnant on the "
        "program path"
    )
    if open_pairs:
        detail += (
            "; open pairs held by registered owners: "
            f"{open_pairs}"
        )
    else:
        detail += "; no pair currently open"
    if unreadable:
        detail += f"; {unreadable} substream status file(s) unreadable"
    return CheckResult(label, "ok", detail)
