# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks — audio domain."""
from __future__ import annotations

import os
import re
import shutil
import socket
from ...output.dac import APPLE_USB_C_DONGLE_ID, MixerControl, by_id as _dac_profile_for
from ...voice.config import Config
from ...mics import xvf3800
from jasper.output.classify import (
    OutputHardwareState,
    mixer_index_for_db as _mixer_index_for_db,
    mixer_pins_for_state as _mixer_pins_for_state,
)
from jasper.voice.mic_presence import MicPresence
from jasper.aec.wake_ports import parse_udp_device
from ._evidence import evidence
from ._registry import doctor_check
from ._shared import (
    REASON_MIC_ABSENT_DEFERRED,
    REASON_TOPOLOGY_UNREADABLE,
    CheckResult,
    parked_follower_result,
    run,
)
from jasper.platform.service_units import JASPER_VOICE_SERVICE

REASON_ALSA_TOOL_MISSING = "alsa_tool_missing"
REASON_ALSA_CARD_ABSENT = "alsa_card_absent"

REASON_MIC_ABSENT = "mic_absent"
REASON_MIC_UDP_TRANSPORT = "mic_udp_transport"
REASON_MIC_DEVICE_UNNAMED = "mic_device_unnamed"
REASON_MIC_DEVICE_MALFORMED = "mic_device_malformed"
REASON_MIC_CARD_ABSENT = "mic_card_absent"
REASON_MIC_CAPTURE_SILENT = "mic_capture_silent"
REASON_MIC_CAPTURE_LOW_SIGNAL = "mic_capture_low_signal"
REASON_MIC_CAPTURE_OPEN_FAILED = "mic_capture_open_failed"
REASON_MIC_HELD_BY_VOICE = "mic_held_by_voice"

REASON_LOOPBACK_MISSING = "loopback_missing"

REASON_TTS_OUTPUTD_UNREACHABLE = "tts_outputd_unreachable"

REASON_OUTPUT_HARDWARE_STATE_UNAVAILABLE = "output_hardware_state_unavailable"
REASON_OUTPUT_HARDWARE_BLOCKED = "output_hardware_blocked"
REASON_OUTPUT_HARDWARE_MISMATCH = "output_hardware_mismatch"
REASON_OUTPUT_HARDWARE_DEGRADED = "output_hardware_degraded"
REASON_OUTPUT_HARDWARE_STRAY_APPLE_DONGLE = "output_hardware_stray_apple_dongle"

REASON_TOPOLOGY_NOT_CONFIGURED = "output_topology_not_configured"

REASON_DAC_SYNC_NOT_APPLICABLE = "dac_sync_not_applicable"
REASON_DAC_SYNC_NO_PLAYBACK_CARDS = "dac_sync_no_playback_cards"
REASON_DAC_SYNC_I2S = "dac_sync_i2s"
REASON_DAC_SYNC_TAG_ABSENT = "dac_sync_tag_absent"
REASON_DAC_SYNC_ASYNC = "dac_sync_async"

REASON_APPLE_DONGLE_NOT_APPLICABLE = "apple_dongle_not_applicable"
REASON_APPLE_DONGLE_ABSENT = "apple_dongle_absent"
REASON_APPLE_DONGLE_NO_AUDIO_CARD = "apple_dongle_no_audio_card"
REASON_APPLE_DONGLE_USB_MISSING = "apple_dongle_usb_missing"
REASON_APPLE_DONGLE_CARDS_MISSING = "apple_dongle_cards_missing"

REASON_DAC_MIXER_PINS_NOT_APPLICABLE = "dac_mixer_pins_not_applicable"
REASON_DAC_MIXER_PINS_NOT_HELD = "dac_mixer_pins_not_held"


def check_alsa_card(name: str, kind: str, label: str) -> CheckResult:
    """kind is 'aplay' (playback) or 'arecord' (capture)."""
    bin_path = shutil.which(kind)
    if bin_path is None:
        return CheckResult(
            label, "fail", f"{kind} not in PATH", reason=REASON_ALSA_TOOL_MISSING,
        )
    proc = run([bin_path, "-L"])
    if name in proc.stdout:
        return CheckResult(label, "ok", f"CARD={name}")
    return CheckResult(
        label, "fail",
        f"no ALSA device with CARD={name} found in `{kind} -L`. "
        f"Plug in the device or fix the configured name.",
        reason=REASON_ALSA_CARD_ABSENT,
    )

_HW_SHORTHAND_RE = re.compile(r"^(?:plug)?hw:(\d+),(\d+)$")

def _extract_card_name(device_str: str) -> str | None:
    """Best-effort card name from JASPER_MIC_DEVICE for the arecord -L lookup: an
    ALSA pcm string (`plughw:CARD=Array`) or a PortAudio substring (`Array`,
    `UMIK-2`). None for an empty input, an integer index, or the ``hw:N,M``
    shorthand (`_check_arecord_l_card_device`)."""
    if not device_str or device_str.isdigit():
        return None
    if _HW_SHORTHAND_RE.match(device_str):
        return None
    m = re.search(r"CARD=([^,\s]+)", device_str)
    if m:
        return m.group(1)
    return device_str

_ARECORD_L_LINE_RE = re.compile(r"^card (\d+):.*\bdevice (\d+):")

def _check_arecord_l_card_device(card: int, device: int) -> bool:
    """True if ``arecord -l`` lists card N device M. Only `-l` prints the positional
    indices: ``card 6: Loopback [Loopback], device 1: Loopback PCM ...``."""
    bin_path = shutil.which("arecord")
    if bin_path is None:
        return False
    proc = run([bin_path, "-l"])
    for line in proc.stdout.splitlines():
        m = _ARECORD_L_LINE_RE.match(line)
        if m and int(m.group(1)) == card and int(m.group(2)) == device:
            return True
    return False

def _soften_for_push_to_talk(
    result: CheckResult, presence: MicPresence,
) -> CheckResult:
    """Downgrade a *local* mic failure to a warn when an accessory is paired.

    A paired mic-bearing remote opens the voice-input gate without a local
    microphone (issue #2205). For device-absent / cannot-open failures only: a mic
    that opens but records silence is present-and-broken, and stays red."""
    if result.status != "fail" or not presence.accessory_present:
        return result
    return CheckResult(
        result.name,
        "warn",
        f"no local microphone; {presence.accessory_summary} — the voice-input "
        "gate is open for it (accessory-only voice input: issue #2205). "
        f"Local probe: {result.detail}",
        reason=result.reason,
    )


@doctor_check(label="microphone")
def check_microphone() -> CheckResult:
    """Single headline for microphone presence, from the reconciler's record
    (``jasper.voice.mic_presence``). Absent is ``warn``, never ``fail``: voice is
    parked and auto-starts when a mic returns.

    ``ok`` claims only that the voice-input start gate is open, through a local mic
    or an accessory; ``mic ALSA card`` and ``mic capture`` tell those apart (issue
    #2205)."""
    mp = evidence.mic_presence()
    if mp.absent_confirmed:
        return CheckResult("microphone", "warn", mp.summary, reason=REASON_MIC_ABSENT)
    return CheckResult("microphone", "ok", mp.summary)


@doctor_check(label="mic ALSA card", needs_cfg=True, probe=True)
def check_mic_card_matches_config(cfg: Config) -> CheckResult:
    """The card configured in JASPER_MIC_DEVICE is present. With the AEC bridge
    enabled the device is a UDP form (`udp:9876`), which has no card."""
    parked = parked_follower_result("mic ALSA card")
    if parked is not None:
        return parked
    # The `microphone` row owns this expected, auto-recovering state.
    presence = evidence.mic_presence()
    if presence.absent_confirmed:
        return CheckResult(
            "mic ALSA card", "skipped",
            "no usable microphone input — see the `microphone` check, which "
            "owns the verdict; voice stays parked until it is resolved",
            reason=REASON_MIC_ABSENT_DEFERRED,
        )
    # `check_aec_bridge_running` covers transport liveness.
    try:
        if parse_udp_device(cfg.mic_device or ""):
            return CheckResult(
                f"mic ALSA card ({cfg.mic_device})", "skipped",
                "UDP transport, no ALSA card to validate",
                reason=REASON_MIC_UDP_TRANSPORT,
            )
    except ValueError:
        pass  # `check_mic_capture` will report the malformed form.
    shorthand = _HW_SHORTHAND_RE.match(cfg.mic_device or "")
    if shorthand:
        card_index = int(shorthand.group(1))
        device = int(shorthand.group(2))
        label = f"mic ALSA card ({cfg.mic_device})"
        if _check_arecord_l_card_device(card_index, device):
            return CheckResult(label, "ok", f"card {card_index} device {device} present")
        return _soften_for_push_to_talk(CheckResult(
            label, "fail",
            f"no card {card_index} / device {device} in `arecord -l` output; "
            f"set JASPER_MIC_DEVICE to `udp:9876` (AEC bridge) or `Array` "
            f"(chip-direct).",
            reason=REASON_MIC_CARD_ABSENT,
        ), presence)
    card = _extract_card_name(cfg.mic_device)
    if card is None:
        return CheckResult(
            "mic ALSA card",
            "warn",
            f"JASPER_MIC_DEVICE='{cfg.mic_device}' is empty or numeric; "
            "skipping name check (open test will still run)",
            reason=REASON_MIC_DEVICE_UNNAMED,
        )
    return _soften_for_push_to_talk(
        check_alsa_card(card, "arecord", f"mic ALSA card ({card})"), presence,
    )

@doctor_check(probe=True)
def check_loopback() -> CheckResult:
    """snd-aloop must be loaded: it carries the librespot, shairport-sync, BlueALSA and
    correction lanes into jasper-fanin. The pair allocation is in
    `deploy/modprobe.d/snd-aloop.conf`.
    """
    proc = run(["aplay", "-L"])
    if "CARD=Loopback" in proc.stdout:
        return CheckResult("snd-aloop", "ok", "CARD=Loopback present")
    return CheckResult(
        "snd-aloop", "fail",
        "Loopback device missing. `sudo modprobe snd-aloop` or check "
        "/etc/modules-load.d/snd-aloop.conf",
        reason=REASON_LOOPBACK_MISSING,
    )


def _jasper_voice_active() -> bool:
    return evidence.unit_active(JASPER_VOICE_SERVICE) is True

@doctor_check(label="mic capture", needs_cfg=True, exclusive_group="audio-probe", probe=True)
def check_mic_capture(cfg: Config) -> CheckResult:
    """Probe-open the mic device to confirm it produces non-silent audio.

    A running jasper-voice holds the mic and a second opener may be refused; the
    daemon's continued operation IS the evidence, so that case is skipped. UDP
    devices (the AEC bridge transport) are not PortAudio devices.
    """
    parked = parked_follower_result("mic capture")
    if parked is not None:
        return parked
    # The `microphone` row owns this. A device that won't open with no absent verdict
    # still falls through to the probe and its fail below.
    presence = evidence.mic_presence()
    if presence.absent_confirmed:
        return CheckResult(
            "mic capture", "skipped",
            "no usable microphone input — see the `microphone` check, which "
            "owns the verdict; voice stays parked until it is resolved",
            reason=REASON_MIC_ABSENT_DEFERRED,
        )
    # `check_aec_bridge_running` covers transport liveness.
    try:
        if parse_udp_device(cfg.mic_device or ""):
            return CheckResult(
                "mic capture", "skipped",
                f"UDP transport ({cfg.mic_device}); "
                "see `jasper-aec-bridge` for liveness",
                reason=REASON_MIC_UDP_TRANSPORT,
            )
    except ValueError as e:
        return CheckResult(
            "mic capture", "fail",
            f"malformed UDP device {cfg.mic_device!r}: {e}",
            reason=REASON_MIC_DEVICE_MALFORMED,
        )
    try:
        import numpy as np
        import sounddevice as sd
        # The device's native rate/channels: PortAudio rejects rates the device
        # doesn't support.
        rec = sd.rec(
            int(0.5 * cfg.mic_capture_rate),
            samplerate=cfg.mic_capture_rate,
            channels=cfg.mic_capture_channels,
            dtype="int16", device=cfg.mic_device, blocking=True,
        )
        peak = int(np.abs(rec).max())
        if peak == 0:
            # NOT softened: the device opened, so it is muted or misrouted, which a
            # paired accessory does not make expected.
            return CheckResult(
                "mic capture", "fail",
                f"recorded silence from {cfg.mic_device} — wrong device or muted",
                reason=REASON_MIC_CAPTURE_SILENT,
            )
        if peak < 100:
            return CheckResult(
                "mic capture", "warn",
                f"recording from {cfg.mic_device} but signal is very low (peak={peak})",
                reason=REASON_MIC_CAPTURE_LOW_SIGNAL,
            )
        return CheckResult("mic capture", "ok", f"peak={peak} from {cfg.mic_device}")
    except (ImportError, OSError, RuntimeError, ValueError) as e:
        if _jasper_voice_active():
            return CheckResult(
                "mic capture", "skipped",
                f"jasper-voice holds {cfg.mic_device} (probe error: {e})",
                reason=REASON_MIC_HELD_BY_VOICE,
            )
        return _soften_for_push_to_talk(
            CheckResult(
                "mic capture", "fail", f"{cfg.mic_device}: {e}",
                reason=REASON_MIC_CAPTURE_OPEN_FAILED,
            ),
            presence,
        )

@doctor_check(label="tts output", needs_cfg=True)
def check_tts_open(cfg: Config) -> CheckResult:
    """The TTS IPC socket is reachable (fan-in solo, outputd when bonded). Sends
    nothing: a probe write would race the running jasper-voice writer."""
    socket_path = cfg.tts_outputd_socket
    sock: socket.socket | None = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(2.0)
        sock.connect(socket_path)
        return CheckResult(
            "tts output",
            "ok",
            f"outputd transport reachable at {socket_path}",
        )
    except OSError as e:
        return CheckResult(
            "tts output",
            "fail",
            f"{socket_path} is not reachable: {e}. "
            "Start jasper-fanin (or jasper-outputd, if bonded) and check "
            "that its TTS socket exists.",
            reason=REASON_TTS_OUTPUTD_UNREACHABLE,
        )
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

@doctor_check()
def check_output_hardware_state() -> CheckResult:
    """The reconciler-owned output hardware state."""

    state = evidence.output_hardware_state()
    if state is None:
        return CheckResult(
            "Output hardware state",
            "warn",
            "state file unavailable — run `sudo systemctl start jasper-audio-hardware-reconcile`",
            reason=REASON_OUTPUT_HARDWARE_STATE_UNAVAILABLE,
        )
    blocker_codes = [
        str(item.get("code") or "unknown")
        for item in state.issues
        if item.get("severity") == "blocker"
    ]
    # The format the reconciler emitted, never re-derived from the registry: it is
    # what outputd and the chip-AEC alignment identity see. Unset/blank is the S16_LE
    # edge (an unrecognized DAC).
    final_edge = os.environ.get("JASPER_OUTPUTD_DAC_FORMAT", "").strip() or "S16_LE"
    detail = (
        f"profile={state.profile_id} status={state.status} "
        f"outputs={state.physical_output_count} apple_dacs={state.apple_dac_count} "
        f"final_edge={final_edge} (declared)"
    )
    if blocker_codes or state.status not in {"ready"}:
        return CheckResult(
            "Output hardware state",
            "fail",
            f"{detail} blocked={','.join(blocker_codes) or 'none'}",
            reason=REASON_OUTPUT_HARDWARE_BLOCKED,
        )
    return CheckResult(
        "Output hardware state",
        "ok",
        detail,
    )


@doctor_check()
def check_output_hardware_reconcile_degraded() -> CheckResult:
    """A reconcile pass skipped a probe it depends on. The marker is an empty
    sentinel, cleared at the start of the next pass (see
    ``deploy/bin/jasper-audio-hardware-reconcile``)."""

    if not evidence.output_hardware_degraded():
        return CheckResult("Output hardware reconcile", "ok", "last pass completed cleanly")
    return CheckResult(
        "Output hardware reconcile",
        "warn",
        "last reconcile pass skipped a probe it depends on and left state "
        "stale — run `sudo systemctl start jasper-audio-hardware-reconcile`",
        reason=REASON_OUTPUT_HARDWARE_DEGRADED,
    )


@doctor_check()
def check_output_hardware_stray_apple_dongle() -> CheckResult:
    """A registered single DAC plus an unrelated Apple dongle classifies ``ready``
    with no issue (ADR-0235 D8), so the dongle shows only as ``apple_dac_count``."""

    state = evidence.output_hardware_state()
    if state is None:
        return CheckResult(
            "Output hardware Apple dongle", "ok",
            "output hardware state unavailable — the output hardware row reports it",
        )
    if state.apple_dac_count == 0:
        return CheckResult("Output hardware Apple dongle", "ok", "no Apple dongle present")
    if _apple_output_profile_active(state.profile_id):
        return CheckResult(
            "Output hardware Apple dongle", "ok",
            f"active profile {state.profile_id} is the Apple device",
        )
    if state.status != "ready":
        return CheckResult(
            "Output hardware Apple dongle", "ok",
            "not ready — the output hardware row owns that state",
        )
    return CheckResult(
        "Output hardware Apple dongle", "warn",
        f"{state.apple_dac_count} Apple dongle(s) present beside the registered "
        f"{state.profile_id} DAC — unplug the dongle, or select it under /sound/speaker/",
        reason=REASON_OUTPUT_HARDWARE_STRAY_APPLE_DONGLE,
    )


@doctor_check()
def check_active_speaker_output_hardware_match() -> CheckResult:
    """The attached output hardware matches the saved speaker topology. A mismatch is a
    ``fail`` on an active speaker, whose actions it blocks, and a ``warn`` elsewhere."""

    from jasper.active_speaker.output_contract import classify_output_contract
    from jasper.output.topology import OutputTopologyError  # lazy: doctor per-check import budget (ADR-0233)
    from jasper.output.topology_observation import declared_hardware_mismatch  # lazy: doctor per-check import budget (ADR-0233)

    try:
        topology = evidence.output_topology_strict()
    except OutputTopologyError as exc:
        return CheckResult(
            "active speaker output hardware",
            "fail",
            f"saved output topology is unavailable or invalid: {exc}",
            reason=REASON_TOPOLOGY_UNREADABLE,
        )

    contract = classify_output_contract(topology)
    if not contract.topology_configured:
        return CheckResult(
            "active speaker output hardware",
            "skipped",
            "no saved speaker topology configured",
            reason=REASON_TOPOLOGY_NOT_CONFIGURED,
        )

    observed = evidence.output_hardware_state()
    if observed is None:
        return CheckResult(
            "active speaker output hardware",
            "warn",
            "current output hardware state unavailable; run `sudo systemctl start jasper-audio-hardware-reconcile`",
            reason=REASON_OUTPUT_HARDWARE_STATE_UNAVAILABLE,
        )

    saved = topology.hardware
    detail = (
        f"saved={saved.device_id} outputs={saved.physical_output_count}; "
        f"current={observed.profile_id} status={observed.status} "
        f"outputs={observed.physical_output_count}"
    )
    mismatch = declared_hardware_mismatch(topology, observed)
    if mismatch is None:
        return CheckResult("active speaker output hardware", "ok", detail)

    suffix = (
        "active speaker actions are blocked; reconnect the saved hardware "
        "or reset the speaker setup"
        if contract.requires_roleful_graph
        else "saved topology differs from currently attached hardware"
    )
    return CheckResult(
        "active speaker output hardware",
        "fail" if contract.requires_roleful_graph else "warn",
        f"{detail}; {suffix}. Basic output hardware is reported separately.",
        reason=REASON_OUTPUT_HARDWARE_MISMATCH,
    )


def _output_hardware_state_or_none() -> OutputHardwareState | None:
    try:
        return evidence.output_hardware_state()
    except (OSError, ValueError, TypeError):
        return None


def _observed_output_dac_id(state: OutputHardwareState | None) -> str:
    """The DAC the reconciler last SAW, or ``unknown``. A record that the reconciler
    parked still names the hardware it observed."""
    return (state.observed_profile_id if state is not None else None) or "unknown"


def _apple_output_profile_active(profile_id: str) -> bool:
    return profile_id == APPLE_USB_C_DONGLE_ID


def _apple_dongle_cards_from_state(
    state: OutputHardwareState | None,
) -> list[str]:
    if state is None:
        return []
    return [
        child.card_id for child in state.child_devices
        if child.device_id == APPLE_USB_C_DONGLE_ID and child.card_id
    ]


@doctor_check(needs=("check_output_hardware_state",))
def check_dac_usb_sync_mode() -> CheckResult:
    """The speaker DAC's USB sync mode, which helps explain a chip-AEC verdict and
    never gates it (ADR-0450).

    Chip-AEC assumes the output and the mic reference share a clock domain: a
    synchronous or adaptive (host-paced) USB playback endpoint keeps the DAC on the
    host clock; an asynchronous one runs its own crystal and can drift. The
    output-hardware reconciler reads the tag from /proc/asound/card<N>/stream0 into
    ``child_devices[*].endpoint_sync``. I2S/HAT DACs have no USB endpoint and are
    clock slaves on the I2S bus.
    """
    if not xvf3800.is_present():
        return CheckResult(
            "DAC USB sync mode", "skipped",
            "no XVF3800 mic present, chip-AEC not applicable",
            reason=REASON_DAC_SYNC_NOT_APPLICABLE,
        )

    state = _output_hardware_state_or_none()
    dac_id = _observed_output_dac_id(state)
    if state is None:
        return CheckResult(
            "DAC USB sync mode", "warn",
            "output hardware state unavailable — run "
            "`sudo systemctl start jasper-audio-hardware-reconcile`",
            reason=REASON_OUTPUT_HARDWARE_STATE_UNAVAILABLE,
        )

    syncs = [
        (child.card_id, (child.endpoint_sync or "").upper())
        for child in state.child_devices
        if child.has_playback
    ]
    if not syncs:
        return CheckResult(
            "DAC USB sync mode", "warn",
            f"no playback child cards in output state (profile={dac_id})",
            reason=REASON_DAC_SYNC_NO_PLAYBACK_CARDS,
        )

    # A known DAC with no USB sync tag is I2S / HAT: the I2S frame clock governs it.
    if all(tag == "" for _card, tag in syncs):
        if dac_id not in {"", "unknown"}:
            return CheckResult(
                "DAC USB sync mode", "skipped",
                f"{dac_id} is not a USB DAC (I2S clock slave); "
                "USB sync mode does not gate chip-AEC",
                reason=REASON_DAC_SYNC_I2S,
            )
        return CheckResult(
            "DAC USB sync mode", "warn",
            "no USB endpoint sync tag and DAC profile is unknown",
            reason=REASON_DAC_SYNC_TAG_ABSENT,
        )

    async_cards = [card for card, tag in syncs if tag == "ASYNC"]
    coherent = [
        f"{card}:{tag}" for card, tag in syncs if tag in {"SYNC", "ADAPTIVE"}
    ]
    if async_cards:
        return CheckResult(
            "DAC USB sync mode", "warn",
            "async USB playback endpoint — weak clock coherence for chip-AEC "
            f"(async on {','.join(async_cards)}; profile={dac_id})",
            reason=REASON_DAC_SYNC_ASYNC,
        )
    return CheckResult(
        "DAC USB sync mode", "ok",
        f"synchronous USB playback endpoint ({', '.join(coherent)}); "
        f"clock-coherence observation only (profile={dac_id})",
    )


@doctor_check(probe=True)
def check_apple_dongle_audio() -> CheckResult:
    """Apple's USB-C → 3.5mm adapter exposes its USB Audio class interface only when
    something is plugged into the analog jack, so with no analog load lsusb sees the
    chip while no audio card enumerates and the reconciler's record names no DAC.
    """
    state = _output_hardware_state_or_none()
    dac_id = _observed_output_dac_id(state)
    if dac_id != "unknown" and not _apple_output_profile_active(dac_id):
        return CheckResult(
            "Apple dongle", "skipped",
            f"active output DAC is {dac_id}",
            reason=REASON_APPLE_DONGLE_NOT_APPLICABLE,
        )

    profile = _dac_profile_for(APPLE_USB_C_DONGLE_ID)
    usb_ids = profile.usb_ids if profile is not None else ()
    p = run(["lsusb"])
    usb_count = sum(
        len(re.findall(re.escape(usb_id), p.stdout, re.IGNORECASE))
        for usb_id in usb_ids
    )
    if dac_id == "unknown":
        recorded = _apple_dongle_cards_from_state(state)
        if recorded and state is not None:
            # The cards enumerated, so the jack is loaded; the record names no DAC
            # because it is blocked.
            blockers = [
                str(item.get("code") or "unknown")
                for item in state.issues
                if item.get("severity") == "blocker"
            ]
            return CheckResult(
                "Apple dongle", "skipped",
                f"Apple audio cards {','.join(recorded)} are in the record, "
                f"which is blocked ({','.join(blockers) or state.status}); "
                "see Output hardware state",
                reason=REASON_OUTPUT_HARDWARE_BLOCKED,
            )
        if usb_count == 0:
            return CheckResult(
                "Apple dongle", "skipped",
                "no active output DAC and no Apple dongle on USB",
                reason=REASON_APPLE_DONGLE_ABSENT,
            )
        return CheckResult(
            "Apple dongle", "warn",
            f"{usb_count} Apple USB-C adapter(s) on USB but the output-hardware "
            "record names no audio card for them. Plug speakers/headphones into "
            "the dongle's 3.5mm jack — the chip stays in low-power mode without "
            "an analog load — then run "
            "`sudo systemctl start jasper-audio-hardware-reconcile`.",
            reason=REASON_APPLE_DONGLE_NO_AUDIO_CARD,
        )
    if usb_count == 0:
        return CheckResult(
            "Apple dongle", "fail",
            "expected 1 Apple USB-C adapter, but lsusb shows 0",
            reason=REASON_APPLE_DONGLE_USB_MISSING,
        )
    cards = _apple_dongle_cards_from_state(state)
    if cards:
        return CheckResult(
            "Apple dongle",
            "ok",
            f"USB + audio interfaces present ({','.join(cards)})",
        )
    return CheckResult(
        "Apple dongle",
        "warn",
        "USB present but no Apple audio card enumerated; "
        "check the analog load on the 3.5mm jack.",
        reason=REASON_APPLE_DONGLE_CARDS_MISSING,
    )

_AMIXER_PERCENT_RE = re.compile(r"\[(\d+)%\]")
_CGET_VALUE_RE = re.compile(r"^\s*:\s*values=([^,\s]+)", re.M)
_CGET_ITEM_RE = re.compile(r"^\s*;\s*Item #(\d+) '(.*)'\s*$", re.M)


def _mixer_pin_problem(card_id: str, control: MixerControl) -> str | None:
    """None when this pin is held, else a short ``card:control=observed``. A pin that
    cannot be read or parsed counts as not held."""

    if control.target_percent is not None:
        probe = run(["amixer", "-c", card_id, "sget", control.name])
        if probe.returncode != 0:
            return f"{card_id}:{control.name}=unreadable"
        percents = _AMIXER_PERCENT_RE.findall(probe.stdout)
        if not percents:
            return f"{card_id}:{control.name}=unparsed"
        # Every channel amixer prints: one leg of a stereo pair left low is lost
        # loudness too.
        off = [pct for pct in percents if int(pct) != control.target_percent]
        if off:
            return f"{card_id}:{control.name}={','.join(off)}%"
        if control.unmute and "[off]" in probe.stdout:
            return f"{card_id}:{control.name}=muted"
        return None
    probe = run(["amixer", "-c", card_id, "cget", f"name={control.name}"])
    if probe.returncode != 0:
        return f"{card_id}:{control.name}=unreadable"
    match = _CGET_VALUE_RE.search(probe.stdout)
    if match is None or not match.group(1).lstrip("-").isdigit():
        return f"{card_id}:{control.name}=unparsed"
    observed = int(match.group(1))
    if control.target_db is not None:
        expected = _mixer_index_for_db(probe.stdout, control.target_db)
        if expected is None:
            return f"{card_id}:{control.name}=no_db_scale"
        if observed != expected:
            return f"{card_id}:{control.name}={observed}!={expected}"
        return None
    items = {name: int(index) for index, name in _CGET_ITEM_RE.findall(probe.stdout)}
    expected_item = items.get(control.target_enum or "")
    if expected_item is None:
        return f"{card_id}:{control.name}=no_such_item"
    if observed != expected_item:
        return f"{card_id}:{control.name}={observed}!={expected_item}"
    return None


@doctor_check(
    exclusive_group="audio-probe", needs=("check_output_hardware_state",),
    probe=True,
)
def check_dac_mixer_pins() -> CheckResult:
    """Every mixer control the observed output DAC's profile declares must sit at its
    declared pin. JTS owns gain in CamillaDSP (main_volume), so a hardware stage
    anywhere else is either lost loudness (an Apple dongle's Headphone left at 40%
    costs 36 dB with nothing else red) or, on a Studio board whose driver writes no
    defaults of its own, unrequested gain of up to +24 dB.

    `jasper-dac-init.service` applies these at boot and when the reconciler's hardware
    record changes."""
    state = _output_hardware_state_or_none()
    dac_id = _observed_output_dac_id(state)
    pins = _mixer_pins_for_state(state)
    if not pins:
        return CheckResult(
            "DAC mixer pins", "skipped",
            f"output DAC {dac_id} declares no pinned mixer controls",
            reason=REASON_DAC_MIXER_PINS_NOT_APPLICABLE,
        )
    problems = [
        problem
        for card_id, control in pins
        if (problem := _mixer_pin_problem(card_id, control)) is not None
    ]
    if problems:
        extra = len(problems) - 4
        suffix = f", +{extra} more" if extra > 0 else ""
        return CheckResult(
            "DAC mixer pins", "fail",
            f"{len(problems)} of {len(pins)} declared mixer pins are not held "
            f"on {dac_id} ({', '.join(problems[:4])}{suffix}). "
            "Run `sudo systemctl restart jasper-dac-init`.",
            reason=REASON_DAC_MIXER_PINS_NOT_HELD,
        )
    return CheckResult(
        "DAC mixer pins", "ok",
        f"{len(pins)} declared mixer pins held on {dac_id}",
    )
