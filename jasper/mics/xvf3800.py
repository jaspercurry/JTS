# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Seeed ReSpeaker XVF3800 (USB UA variant) mic profile. Chip control:
jasper/xvf/xvf_host.py."""
from __future__ import annotations

from dataclasses import dataclass
from math import pi
from pathlib import Path
from typing import Any, Mapping

from jasper.platform.env_load import parse_bool_value
from jasper.platform.json_fields import json_fingerprint


USB_VID_PID = "2886:001a"
FLEX_USB_VID_PID = "2886:0022"
USB_VID_PIDS = (USB_VID_PID, FLEX_USB_VID_PID)
DISPLAY_NAME = "Seeed ReSpeaker XVF3800 (USB UA/Flex)"

# The kernel's literal `id` field from snd-usb-audio. The legacy square USB
# firmware enumerates as `Array`; ReSpeaker Flex firmware by family, e.g.
# `L16K6Ch` for the 16 kHz linear 6-channel build.
ALSA_CARD_NAME = "Array"
FLEX_LINEAR_2CH_ALSA_CARD_NAME = "L16K2Ch"
FLEX_LINEAR_ALSA_CARD_NAME = "L16K6Ch"
FLEX_CIRCULAR_2CH_ALSA_CARD_NAME = "C16K2Ch"
FLEX_CIRCULAR_ALSA_CARD_NAME = "C16K6Ch"
ALSA_CARD_NAMES = (
    ALSA_CARD_NAME,
    FLEX_LINEAR_2CH_ALSA_CARD_NAME,
    FLEX_LINEAR_ALSA_CARD_NAME,
    FLEX_CIRCULAR_2CH_ALSA_CARD_NAME,
    FLEX_CIRCULAR_ALSA_CARD_NAME,
)

# Reconciler-owned env keys.
AEC_MIC_DEVICE_ENV = "JASPER_AEC_MIC_DEVICE"
CHIP_AEC_ENABLED_ENV = "JASPER_AEC_CHIP_AEC_ENABLED"


@dataclass(frozen=True)
class ChipBeamLeg:
    """One chip-emitted hardware-AEC beam stream. ``token`` is the frozen JTS
    wake-leg identifier: never a UI label, never re-used for a different physical
    beam plan."""

    token: str
    channel_index: int
    azimuth_deg: float
    label: str
    elevation_deg: float = 0.0

    @property
    def azimuth_rad(self) -> float:
        return self.azimuth_deg * pi / 180.0

    @property
    def elevation_rad(self) -> float:
        return self.elevation_deg * pi / 180.0


@dataclass(frozen=True)
class ChipBeamPlan:
    """Geometry-specific XVF chip beam configuration: the line between "the chip
    can produce processed channels" and "JTS may use those channels as a
    production wake profile". Flex has no production plan.
    """

    plan_id: str
    display_name: str
    geometry: str
    description: str
    legs: tuple[ChipBeamLeg, ...]
    production_validated: bool = True

    @property
    def leg_tokens(self) -> tuple[str, ...]:
        return tuple(leg.token for leg in self.legs)


@dataclass(frozen=True)
class FirmwareVariant:
    variant_id: str            # Stable JTS id for runtime state/artifacts
    display_name: str
    bld_msg: str               # BLD_MSG string the chip reports (xvf_host BLD_MSG)
    capture_channels: int      # USB capture endpoint channel count
    raw_mic_indices: tuple[int, ...]  # capture channels carrying raw PDM mic data
    geometry: str              # square/linear/circular; beams/DoA are geometry-specific
    usb_vid_pid: str = USB_VID_PID
    alsa_card_name: str = ALSA_CARD_NAME
    chip_beam_plan_id: str | None = None


@dataclass(frozen=True)
class RuntimeProfile:
    """Detected XVF runtime facts for reconcilers and status surfaces."""

    present: bool
    variant: FirmwareVariant | None
    alsa_card_name: str
    capture_channels: int | None
    chip_beam_plan: ChipBeamPlan | None
    reason: str

    @property
    def variant_id(self) -> str:
        return self.variant.variant_id if self.variant else ""

    @property
    def display_name(self) -> str:
        return self.variant.display_name if self.variant else DISPLAY_NAME

    @property
    def geometry(self) -> str:
        return self.variant.geometry if self.variant else ""

    @property
    def chip_beam_plan_id(self) -> str:
        return self.chip_beam_plan.plan_id if self.chip_beam_plan else ""

    @property
    def chip_aec_supported(self) -> bool:
        return bool(self.chip_beam_plan and self.chip_beam_plan.production_validated)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "present": self.present,
            "variant_id": self.variant_id,
            "display_name": self.display_name,
            "geometry": self.geometry,
            "usb_vid_pid": self.variant.usb_vid_pid if self.variant else "",
            "alsa_card_name": self.alsa_card_name,
            "capture_channels": self.capture_channels,
            "recommended_capture_channels": RECOMMENDED_CAPTURE_CHANNELS,
            "raw_mic_indices": (
                list(self.variant.raw_mic_indices) if self.variant else []
            ),
            "chip_beam_plan": (
                {
                    "id": self.chip_beam_plan.plan_id,
                    "display_name": self.chip_beam_plan.display_name,
                    "geometry": self.chip_beam_plan.geometry,
                    "production_validated": self.chip_beam_plan.production_validated,
                    "legs": [
                        {
                            "token": leg.token,
                            "channel_index": leg.channel_index,
                            "azimuth_deg": leg.azimuth_deg,
                            "elevation_deg": leg.elevation_deg,
                            "label": leg.label,
                        }
                        for leg in self.chip_beam_plan.legs
                    ],
                }
                if self.chip_beam_plan else None
            ),
            "chip_aec_supported": self.chip_aec_supported,
            "reason": self.reason,
        }


RECOMMENDED_CAPTURE_CHANNELS = 6


@dataclass(frozen=True)
class FirmwareUpdateTarget:
    """A firmware update that needs no guess about geometry."""

    target_id: str
    from_variant_ids: tuple[str, ...]
    to_variant_id: str
    label: str
    geometry: str
    filename: str
    url: str
    sha256: str
    expected_size_bytes: int
    upstream_dir_url: str
    expected_capture_channels: int = RECOMMENDED_CAPTURE_CHANNELS
    #: Published by the LEGACY square build only: a Flex blob carries its version
    #: in its filename and no build-repo hash. Empty means "this family does not
    #: report it"; never borrow another family's answer.
    known_good_as_of: str = ""
    build_repo_hash: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.target_id,
            "from_variant_ids": list(self.from_variant_ids),
            "to_variant_id": self.to_variant_id,
            "label": self.label,
            "geometry": self.geometry,
            "filename": self.filename,
            "url": self.url,
            "sha256": self.sha256,
            "expected_size_bytes": self.expected_size_bytes,
            "upstream_dir_url": self.upstream_dir_url,
            "expected_capture_channels": self.expected_capture_channels,
            "dfu_alt_setting": DFU_ALT_SETTING,
        }


SQUARE_FIXED_150_210_PLAN = ChipBeamPlan(
    plan_id="xvf_square_fixed_150_210",
    display_name="Square/circular fixed 150/210 ASR beams",
    geometry="square",
    description=(
        "Legacy square/circular XVF3800 USB 6-channel chip-AEC plan. "
        "Channels 0/1 carry the fixed 150° and 210° ASR beams."
    ),
    legs=(
        ChipBeamLeg("chip_aec_150", channel_index=0, azimuth_deg=150.0,
                    label="Chip AEC ASR 150"),
        ChipBeamLeg("chip_aec_210", channel_index=1, azimuth_deg=210.0,
                    label="Chip AEC ASR 210"),
    ),
)


# Canonical production chip-AEC profile and native reference transport

CHIP_AEC_SYS_DELAY_DEFAULT = -37
CHIP_AEC_SYS_DELAY_MIN = -64
CHIP_AEC_SYS_DELAY_MAX = 256
CHIP_AEC_FIRST_PEAK_HARD_MIN = 1
CHIP_AEC_FIRST_PEAK_HARD_MAX = 40

CHIP_AEC_REFERENCE_PCM_ACCESS = "hw"
CHIP_AEC_REFERENCE_DEVICE_INDEX = 0
CHIP_AEC_REFERENCE_SAMPLE_RATE_HZ = 16_000
CHIP_AEC_REFERENCE_CHANNELS = 2
CHIP_AEC_REFERENCE_SAMPLE_FORMAT = "S16_LE"
CHIP_AEC_REFERENCE_PERIOD_FRAMES = 128
CHIP_AEC_REFERENCE_BUFFER_FRAMES = 256
CHIP_AEC_REFERENCE_TRANSFORM = "stereo_mean_boxcar_decimate_dual_mono_v1"

def chip_aec_profile_commands(
    plan: ChipBeamPlan,
    *,
    sys_delay: int = CHIP_AEC_SYS_DELAY_DEFAULT,
) -> tuple[tuple[str, list[int | float]], ...]:
    """The one production XVF profile, bracketed by bypass. Commissioning varies
    only ``AUDIO_MGR_SYS_DELAY``."""

    if len(plan.legs) != 2:
        raise ValueError("production chip-AEC requires exactly two beam legs")
    if not CHIP_AEC_SYS_DELAY_MIN <= sys_delay <= CHIP_AEC_SYS_DELAY_MAX:
        bounds = f"{CHIP_AEC_SYS_DELAY_MIN}..{CHIP_AEC_SYS_DELAY_MAX}"
        raise ValueError(f"SYS_DELAY must be {bounds}")
    return (
        ("SHF_BYPASS", [1]),
        ("AUDIO_MGR_SYS_DELAY", [sys_delay]),
        ("AUDIO_MGR_MIC_GAIN", [90.0]),
        ("AUDIO_MGR_REF_GAIN", [8.0]),
        ("AEC_HPFONOFF", [2]),
        ("AEC_ASROUTONOFF", [1]),
        ("AEC_ASROUTGAIN", [1.0]),
        ("AEC_FIXEDBEAMSONOFF", [1]),
        ("AEC_FIXEDBEAMSGATING", [1]),
        ("AEC_FIXEDBEAMSAZIMUTH_VALUES", [leg.azimuth_rad for leg in plan.legs]),
        (
            "AEC_FIXEDBEAMSELEVATION_VALUES",
            [leg.elevation_rad for leg in plan.legs],
        ),
        ("AEC_AECEMPHASISONOFF", [2]),
        ("AEC_FAR_EXTGAIN", [0.0]),
        ("AUDIO_MGR_OP_L", [7, 0]),
        ("AUDIO_MGR_OP_R", [7, 1]),
        ("SHF_BYPASS", [0]),
    )


CHIP_AEC_COMMISSIONED_PARAM = "AUDIO_MGR_SYS_DELAY"


def chip_aec_fixed_profile_fingerprint(plan: ChipBeamPlan) -> str:
    """Fingerprint of the profile + reference facts, excluding SYS_DELAY."""

    commands: list[list[object]] = []
    for name, values in chip_aec_profile_commands(plan, sys_delay=0):
        commands.append([name, ["runtime"]] if name == CHIP_AEC_COMMISSIONED_PARAM else [name, values])
    payload = {
        "commands": commands,
        "reference": {
            "access": CHIP_AEC_REFERENCE_PCM_ACCESS,
            "device": CHIP_AEC_REFERENCE_DEVICE_INDEX,
            "rate": CHIP_AEC_REFERENCE_SAMPLE_RATE_HZ,
            "channels": CHIP_AEC_REFERENCE_CHANNELS,
            "format": CHIP_AEC_REFERENCE_SAMPLE_FORMAT,
            "period": CHIP_AEC_REFERENCE_PERIOD_FRAMES,
            "buffer": CHIP_AEC_REFERENCE_BUFFER_FRAMES,
            "transform": CHIP_AEC_REFERENCE_TRANSFORM,
        },
    }
    return json_fingerprint(payload)


CHIP_BEAM_PLANS: dict[str, ChipBeamPlan] = {
    SQUARE_FIXED_150_210_PLAN.plan_id: SQUARE_FIXED_150_210_PLAN,
}


# Only the 6-ch variants carry the chip AEC beams and raw-mic channels the AEC
# bridge captures.
VARIANT_2CH = FirmwareVariant(
    variant_id="xvf3800_legacy_square_2ch",
    display_name="Legacy square/circular XVF3800 USB 2-channel",
    bld_msg="ua-io16-sqr",
    capture_channels=2,
    raw_mic_indices=(),
    geometry="square",
)
VARIANT_6CH = FirmwareVariant(
    variant_id="xvf3800_legacy_square_6ch",
    display_name="Legacy square/circular XVF3800 USB 6-channel",
    bld_msg="ua-io16-6ch-sqr",
    capture_channels=RECOMMENDED_CAPTURE_CHANNELS,
    raw_mic_indices=(2, 3, 4, 5),
    geometry="square",
    chip_beam_plan_id=SQUARE_FIXED_150_210_PLAN.plan_id,
)
VARIANT_FLEX_LINEAR_2CH = FirmwareVariant(
    variant_id="xvf3800_flex_linear_2ch",
    display_name="ReSpeaker Flex XVF3800 LINEAR-4 16 kHz 2-channel",
    bld_msg="ua-io16-2ch-lin",
    capture_channels=2,
    raw_mic_indices=(),
    geometry="linear",
    usb_vid_pid=FLEX_USB_VID_PID,
    alsa_card_name=FLEX_LINEAR_2CH_ALSA_CARD_NAME,
)
VARIANT_FLEX_LINEAR_6CH = FirmwareVariant(
    variant_id="xvf3800_flex_linear_6ch",
    display_name="ReSpeaker Flex XVF3800 LINEAR-4 16 kHz 6-channel",
    bld_msg="ua-io16-6ch-lin",
    capture_channels=6,
    raw_mic_indices=(2, 3, 4, 5),
    geometry="linear",
    usb_vid_pid=FLEX_USB_VID_PID,
    alsa_card_name=FLEX_LINEAR_ALSA_CARD_NAME,
)
VARIANT_FLEX_CIRCULAR_2CH = FirmwareVariant(
    variant_id="xvf3800_flex_circular_2ch",
    display_name="ReSpeaker Flex XVF3800 Circular-4 16 kHz 2-channel",
    bld_msg="ua-io16-2ch-cir",
    capture_channels=2,
    raw_mic_indices=(),
    geometry="circular",
    usb_vid_pid=FLEX_USB_VID_PID,
    alsa_card_name=FLEX_CIRCULAR_2CH_ALSA_CARD_NAME,
)
VARIANT_FLEX_CIRCULAR_6CH = FirmwareVariant(
    variant_id="xvf3800_flex_circular_6ch",
    display_name="ReSpeaker Flex XVF3800 Circular-4 16 kHz 6-channel",
    bld_msg="ua-io16-6ch-cir",
    capture_channels=6,
    raw_mic_indices=(2, 3, 4, 5),
    geometry="circular",
    usb_vid_pid=FLEX_USB_VID_PID,
    alsa_card_name=FLEX_CIRCULAR_ALSA_CARD_NAME,
)

FIRMWARE_VARIANTS = (
    VARIANT_2CH,
    VARIANT_6CH,
    VARIANT_FLEX_LINEAR_2CH,
    VARIANT_FLEX_LINEAR_6CH,
    VARIANT_FLEX_CIRCULAR_2CH,
    VARIANT_FLEX_CIRCULAR_6CH,
)
VARIANTS_BY_BLD_MSG = {variant.bld_msg: variant for variant in FIRMWARE_VARIANTS}


# In normal runtime mode the XVF3800 exposes a USB DFU interface (Application
# Specific class 254) at interface 4 alt 1, so `dfu-util` can write while the chip
# runs (confirmed with `lsusb -v` on two chips). The button combo on the Seeed
# wiki is Safe Mode recovery only, for a corrupted DataPartition.
#
# Alt 0 is the read-only Factory partition; alt 1 is the Upgrade partition. Writes
# to alt 0 silently no-op.
DFU_ALT_SETTING = 1

# Firmware that JTS has tested: a snapshot, not a pin. A newer blob fits when
# channel 0 stays Conference, channel 1 ASR and channels 2-5 raw mic data.
FIRMWARE_KNOWN_GOOD_AS_OF = "2026-05-15"
FIRMWARE_BLOB_6CH = "respeaker_xvf3800_usb_dfu_firmware_6chl_v2.0.8.bin"
FIRMWARE_KNOWN_GOOD_SIZE_BYTES = 933888
FIRMWARE_BLOB_FLEX_LINEAR_6CH = "respeaker_flex_usb_l16k6ch_v1.0.1.bin"
FIRMWARE_BLOB_FLEX_CIRCULAR_6CH = "respeaker_flex_usb_c16k6ch_v1.0.1.bin"
FIRMWARE_KNOWN_GOOD_SHA256 = (
    "8dd27762ebd87a28f0b4546f1634ece5e7eae308375d66952f7a9e3fb948266a"
)
# Built from sw_xvf3800; the chip reports it as `xvf_host BLD_REPO_HASH`, which
# proves what a flash actually wrote.
FIRMWARE_KNOWN_GOOD_BLD_REPO_HASH = "a1f70651e992d6f0bcff655b26925d33999b9c2d"
FIRMWARE_FLEX_KNOWN_GOOD_SIZE_BYTES = 929792
FIRMWARE_FLEX_LINEAR_KNOWN_GOOD_SHA256 = (
    "85743239b4c4b069fb153b4a23f29dde9c29f34768b47601fa92daaaf09f2a99"
)
FIRMWARE_FLEX_CIRCULAR_KNOWN_GOOD_SHA256 = (
    "731e3ff77f092dbf301db41f652f02fee762ed634e80bd443811771c76f75af7"
)

FIRMWARE_UPSTREAM_DIR_URL = (
    "https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY"
    "/tree/master/xmos_firmwares/usb"
)
# Pin a commit: upstream moves files on its default branch.
FIRMWARE_XVF3800_COMMIT = "4b1ed0aefea83e51c328c735d7d9c3b953afae24"
FIRMWARE_FLEX_COMMIT = "703d45b34227abd83304237f7b3c8c3dfdd62f9a"
FIRMWARE_RAW_URL_6CH = (
    "https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY"
    f"/raw/{FIRMWARE_XVF3800_COMMIT}/xmos_firmwares/usb/{FIRMWARE_BLOB_6CH}"
)
FIRMWARE_UPSTREAM_FLEX_DIR_URL = (
    "https://github.com/respeaker/reSpeaker_Flex/tree/main/xmos_firmwares/usb"
)
FIRMWARE_RAW_URL_FLEX_LINEAR_6CH = (
    "https://github.com/respeaker/reSpeaker_Flex"
    f"/raw/{FIRMWARE_FLEX_COMMIT}/xmos_firmwares/usb/{FIRMWARE_BLOB_FLEX_LINEAR_6CH}"
)
FIRMWARE_RAW_URL_FLEX_CIRCULAR_6CH = (
    "https://github.com/respeaker/reSpeaker_Flex"
    f"/raw/{FIRMWARE_FLEX_COMMIT}/xmos_firmwares/usb/{FIRMWARE_BLOB_FLEX_CIRCULAR_6CH}"
)


FIRMWARE_UPDATE_TARGETS = (
    FirmwareUpdateTarget(
        target_id="legacy_square_6ch",
        from_variant_ids=(VARIANT_2CH.variant_id,),
        to_variant_id=VARIANT_6CH.variant_id,
        label="Legacy square/circular XVF3800 USB 6-channel",
        geometry="square",
        filename=FIRMWARE_BLOB_6CH,
        url=FIRMWARE_RAW_URL_6CH,
        sha256=FIRMWARE_KNOWN_GOOD_SHA256,
        expected_size_bytes=FIRMWARE_KNOWN_GOOD_SIZE_BYTES,
        upstream_dir_url=FIRMWARE_UPSTREAM_DIR_URL,
        known_good_as_of=FIRMWARE_KNOWN_GOOD_AS_OF,
        build_repo_hash=FIRMWARE_KNOWN_GOOD_BLD_REPO_HASH,
    ),
    FirmwareUpdateTarget(
        target_id="flex_linear_6ch",
        from_variant_ids=(VARIANT_FLEX_LINEAR_2CH.variant_id,),
        to_variant_id=VARIANT_FLEX_LINEAR_6CH.variant_id,
        label="ReSpeaker Flex LINEAR-4 16 kHz 6-channel",
        geometry="linear",
        filename=FIRMWARE_BLOB_FLEX_LINEAR_6CH,
        url=FIRMWARE_RAW_URL_FLEX_LINEAR_6CH,
        sha256=FIRMWARE_FLEX_LINEAR_KNOWN_GOOD_SHA256,
        expected_size_bytes=FIRMWARE_FLEX_KNOWN_GOOD_SIZE_BYTES,
        upstream_dir_url=FIRMWARE_UPSTREAM_FLEX_DIR_URL,
    ),
    FirmwareUpdateTarget(
        target_id="flex_circular_6ch",
        from_variant_ids=(VARIANT_FLEX_CIRCULAR_2CH.variant_id,),
        to_variant_id=VARIANT_FLEX_CIRCULAR_6CH.variant_id,
        label="ReSpeaker Flex Circular-4 16 kHz 6-channel",
        geometry="circular",
        filename=FIRMWARE_BLOB_FLEX_CIRCULAR_6CH,
        url=FIRMWARE_RAW_URL_FLEX_CIRCULAR_6CH,
        sha256=FIRMWARE_FLEX_CIRCULAR_KNOWN_GOOD_SHA256,
        expected_size_bytes=FIRMWARE_FLEX_KNOWN_GOOD_SIZE_BYTES,
        upstream_dir_url=FIRMWARE_UPSTREAM_FLEX_DIR_URL,
    ),
)
FIRMWARE_UPDATE_TARGETS_BY_ID = {
    target.target_id: target for target in FIRMWARE_UPDATE_TARGETS
}


# After a 2-ch to 6-ch flash, ALSA gives the new per-channel mixer slots for
# ch2-5 defaults of off / 0, and `alsactl restore` persists that across reboot,
# which silently kills the raw mics. The reconciler's `repair_mixer` resets both
# controls before it arms the six-channel AEC path.
#
# Use `amixer -c <card> cset name='...'`: these controls are in no "simple
# control" group, so the plain `amixer set` form misses them.
MIXER_CAPTURE_SWITCH = "Headset Capture Switch"
MIXER_CAPTURE_VOLUME = "Headset Capture Volume"
MIXER_VOLUME_MAX = 60  # ALSA units; 0=-60 dB, 60=0 dB on this device


# The channel that paces the bridge's loop. The 6-ch capture endpoint:
#   0 = Conference (chip BF + NS + AGC + HPF, comms-tuned)
#   1 = ASR        (chip BF + NS + AGC + HPF, speech-recognition-tuned)
#   2 = Raw mic 0  (pre-everything: no BF, no NS, no AGC, no HPF)
#   3-5 = Raw mics 1-3
#
# Chip AEC needs an armed outputd USB-IN reference path. SHF_BYPASS=1 disables
# SHF processing on channels 0/1; the chip-AEC profile forwards its registered
# fixed beams there instead.
MIC_CHANNEL_INDEX = 1


def capture_channels_for_card(
    card: str,
    *,
    asound_root: Path = Path("/proc/asound"),
) -> int | None:
    p = asound_root / card / "stream0"
    if not p.exists():
        return None
    in_capture = False
    for line in p.read_text().split("\n"):
        if line.startswith("Capture:"):
            in_capture = True
            continue
        if in_capture and "Channels:" in line:
            try:
                return int(line.split("Channels:", 1)[1].strip().split()[0])
            except (ValueError, IndexError):
                return None
    return None


def variant_for_bld_msg(bld_msg: str | None) -> FirmwareVariant | None:
    value = (bld_msg or "").strip().strip("'\"")
    return VARIANTS_BY_BLD_MSG.get(value)


def variant_for_card(
    card: str,
    capture_channel_count: int | None,
) -> FirmwareVariant | None:
    if card == FLEX_LINEAR_2CH_ALSA_CARD_NAME and capture_channel_count == 2:
        return VARIANT_FLEX_LINEAR_2CH
    if card == FLEX_LINEAR_ALSA_CARD_NAME and capture_channel_count == 6:
        return VARIANT_FLEX_LINEAR_6CH
    if card == FLEX_CIRCULAR_2CH_ALSA_CARD_NAME and capture_channel_count == 2:
        return VARIANT_FLEX_CIRCULAR_2CH
    if card == FLEX_CIRCULAR_ALSA_CARD_NAME and capture_channel_count == 6:
        return VARIANT_FLEX_CIRCULAR_6CH
    if card == ALSA_CARD_NAME and capture_channel_count == 6:
        return VARIANT_6CH
    if card == ALSA_CARD_NAME and capture_channel_count == 2:
        return VARIANT_2CH
    return None


def firmware_update_target_for_profile(
    profile: RuntimeProfile,
) -> FirmwareUpdateTarget | None:
    variant_id = profile.variant_id
    if not variant_id:
        return None
    for target in FIRMWARE_UPDATE_TARGETS:
        if variant_id in target.from_variant_ids:
            return target
    return None


def firmware_update_status(
    profile: RuntimeProfile | None = None,
    *,
    service_active: bool = False,
    last_update: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The read-only firmware update card for /assistant/wake/. It decides whether
    JTS knows a hash-pinned update for the detected geometry; it does not download
    or flash.
    """

    profile = profile or detect_runtime_profile()
    target = firmware_update_target_for_profile(profile)
    current = profile.as_dict()
    last = dict(last_update or {})
    last_state = str(last.get("state") or "")
    if service_active:
        state = "updating"
        title = "Updating microphone firmware"
        detail = str(last.get("detail") or "Firmware update is running.")
        required = True
    elif last_state == "failed" and target is not None:
        state = "failed"
        title = "Microphone firmware update failed"
        detail = str(
            last.get("error") or last.get("detail") or
            "The previous firmware update failed. You can retry the update."
        )
        required = True
    elif not profile.present:
        state = "no_mic"
        title = "No microphone firmware update"
        detail = "Connect a supported XVF3800 microphone before updating firmware."
        required = False
    elif profile.capture_channels == RECOMMENDED_CAPTURE_CHANNELS:
        state = "current"
        title = "Microphone firmware is current"
        detail = f"{profile.display_name} exposes the required 6-channel capture path."
        required = False
    elif target is not None:
        state = "update_required"
        title = "Microphone firmware update required"
        detail = (
            f"{profile.display_name} exposes {profile.capture_channels} capture "
            "channels. Hardware echo cancellation requires the 6-channel "
            f"{target.geometry} firmware."
        )
        required = True
    elif profile.variant is not None:
        state = "unsupported"
        title = "No safe firmware update is available"
        detail = (
            f"{profile.display_name} was detected, but JTS has no hash-pinned "
            "firmware update manifest for this exact geometry."
        )
        required = False
    else:
        state = "unknown"
        title = "Microphone firmware is unknown"
        detail = (
            "A supported XVF-like microphone is present, but JTS cannot identify "
            "its geometry and firmware. Firmware updates are disabled."
        )
        required = False
    return {
        "schema_version": 1,
        "state": state,
        "required": required,
        "updating": service_active,
        "title": title,
        "detail": detail,
        "current": current,
        "target": target.as_dict() if target else None,
        "last_update": last,
        "action": {
            "enabled": bool(target and not service_active),
            "label": "Download and update firmware",
            "danger": True,
        },
    }


def chip_beam_plan(plan_id: str | None) -> ChipBeamPlan | None:
    return CHIP_BEAM_PLANS.get((plan_id or "").strip())


def chip_beam_plan_for_variant(
    variant: FirmwareVariant | None,
) -> ChipBeamPlan | None:
    if variant is None or not variant.chip_beam_plan_id:
        return None
    return chip_beam_plan(variant.chip_beam_plan_id)


def chip_beam_plan_from_env(env: Mapping[str, str]) -> ChipBeamPlan | None:
    """The applied beams. With chip AEC on, no plan id and no geometry that lacks a
    plan, the env means the square plan."""
    explicit = chip_beam_plan(env.get("JASPER_XVF_CHIP_BEAM_PLAN", ""))
    if explicit:
        return explicit
    geometry = (env.get("JASPER_XVF_GEOMETRY", "") or "").strip().lower()
    variant = next((
        item for item in FIRMWARE_VARIANTS
        if item.variant_id == env.get("JASPER_XVF_VARIANT", "")
    ), None)
    if geometry == "linear" or (
        variant is not None and chip_beam_plan_for_variant(variant) is None
    ):
        return None
    if parse_bool_value(env.get(CHIP_AEC_ENABLED_ENV)):
        return SQUARE_FIXED_150_210_PLAN
    return None


def detect_runtime_profile(
    *,
    asound_root: Path = Path("/proc/asound"),
    bld_msg: str | None = None,
) -> RuntimeProfile:
    """Detect the active XVF variant from cheap local facts.

    ALSA card identity needs no USB control permission. BLD_MSG, when supplied,
    wins because it is the firmware's own word.
    """

    bld_variant = variant_for_bld_msg(bld_msg)
    for card in ALSA_CARD_NAMES:
        channels = capture_channels_for_card(card, asound_root=asound_root)
        if channels is None:
            continue
        variant = bld_variant or variant_for_card(card, channels)
        plan = chip_beam_plan_for_variant(variant)
        if variant is None:
            return RuntimeProfile(
                present=True,
                variant=None,
                alsa_card_name=card,
                capture_channels=channels,
                chip_beam_plan=None,
                reason="XVF-like ALSA card present but firmware variant is unknown",
            )
        if plan:
            reason = f"{variant.display_name}; chip beam plan {plan.plan_id}"
        elif variant.capture_channels == RECOMMENDED_CAPTURE_CHANNELS:
            reason = (
                f"{variant.display_name}; no validated production chip "
                "beam plan for this geometry"
            )
        else:
            reason = f"{variant.display_name}; not 6-channel firmware"
        return RuntimeProfile(
            present=True,
            variant=variant,
            alsa_card_name=card,
            capture_channels=channels,
            chip_beam_plan=plan,
            reason=reason,
        )
    return RuntimeProfile(
        present=False,
        variant=None,
        alsa_card_name=ALSA_CARD_NAME,
        capture_channels=None,
        chip_beam_plan=None,
        reason="No supported XVF3800 ALSA card detected",
    )


def alsa_card_name() -> str:
    """The enumerated XVF ALSA card name, or the legacy name when none is
    present, so defaults and remediation text stay stable."""
    for card in ALSA_CARD_NAMES:
        if Path(f"/proc/asound/{card}/stream0").exists():
            return card
    return ALSA_CARD_NAME


def is_present() -> bool:
    return any(
        Path(f"/proc/asound/{card}/stream0").exists()
        for card in ALSA_CARD_NAMES
    )


def capture_channels() -> int | None:
    """The chip's USB capture channel count, or None if the card is absent.

    Only the ``Capture:`` section counts: /proc/asound/<card>/stream0 lists
    Playback first (Channels: 2), and reading that value silently disables chip
    AEC."""
    return capture_channels_for_card(alsa_card_name())


def dfu_flash_command(firmware_path: str = "") -> str:
    """The DFU flash command for remediation text. ``-R`` resets the chip to
    runtime after flashing; ``-e`` detaches from DFU before download (harmless,
    and required on some host stacks)."""
    blob = firmware_path or FIRMWARE_BLOB_6CH
    return f"sudo dfu-util -R -e -a {DFU_ALT_SETTING} -D {blob}"
