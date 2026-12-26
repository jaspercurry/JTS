# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Static DAC profile registry for JTS output hardware.

Deliberately IO-free: it describes known output hardware capabilities and quirks,
and does not probe ALSA, read env files, render system config, or restart
services.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Literal

from .hat_eeprom import HatEeprom


APPLE_USB_C_DONGLE_ID = "apple_usb_c_dongle"
HIFIBERRY_DAC8X_ID = "hifiberry_dac8x"
HIFIBERRY_DAC8X_STUDIO_ID = "hifiberry_dac8x_studio"
INNOMAKER_HIFI_AMP_PRO_ID = "innomaker_hifi_amp_pro"
GENERIC_USB_STEREO_ID = "generic_usb_stereo"

# udev and the installer cannot import a Python constant, so
# deploy/udev/99-jasper-apple-dongle.rules, the remove rule in
# deploy/udev/99-jasper-audio-hardware-reconcile.rules (unpadded "5ac/110a") and
# systemd-units.sh's pin_attached_apple_dongle_power_control carry their own
# copies; tests/output/test_dac_profiles.py pins them to this.
APPLE_DONGLE_USB_ID = "05ac:110a"

DacConnection = Literal["usb", "i2s"]
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")

# The words outputd's config.rs accepts for JASPER_OUTPUTD_DAC_FORMAT.
FINAL_EDGE_FORMATS: tuple[str, ...] = ("S16_LE", "S24_3LE", "S32_LE")


@dataclass(frozen=True)
class MixerControl:
    """A mixer control policy a runtime owner may enforce.

    Exactly one target is declared, and the target KIND also picks the ALSA
    namespace ``name`` is resolved in — the two are not independent knobs.
    ``target_percent`` (with optional ``unmute``) names a SIMPLE mixer element
    (``amixer sset``), whose name is the kcontrol name minus its
    " Playback Volume"/" Playback Switch" suffix. ``target_db`` and
    ``target_enum`` name a raw kcontrol exactly as the driver declares it
    (``amixer cget``/``cset name=``); the dB target is converted to the control's
    own index through the TLV the control publishes.
    """

    name: str
    target_percent: int | None = None
    target_db: float | None = None
    target_enum: str | None = None
    unmute: bool = False

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("mixer control name is required")
        declared = [
            target
            for target in (self.target_percent, self.target_db, self.target_enum)
            if target is not None
        ]
        if len(declared) != 1:
            raise ValueError(
                f"{self.name}: exactly one mixer target must be declared"
            )
        if self.target_percent is not None and not 0 <= self.target_percent <= 100:
            raise ValueError("mixer target_percent must be 0..100")
        if self.unmute and self.target_percent is None:
            raise ValueError(
                f"{self.name}: unmute is a simple-mixer switch and only rides "
                "with target_percent"
            )


@dataclass(frozen=True)
class LatencyFloor:
    """The smallest jasper-outputd DAC buffer a board runs xrun-free, measured.

    outputd's period is not here: it is the ring slot
    (:data:`~jasper.fanin.coupling.RING_SLOT_FRAMES`) on every DAC. Nor is
    CamillaDSP's own buffering, a transport constant
    (:data:`~jasper.fanin.coupling.RING_CAMILLA_GEOMETRY`).
    """

    outputd_dac_buffer_frames: int

    def __post_init__(self) -> None:
        if self.outputd_dac_buffer_frames <= 0:
            raise ValueError(
                "outputd_dac_buffer_frames must be > 0, got "
                f"{self.outputd_dac_buffer_frames}"
            )


@dataclass(frozen=True)
class DacProfile:
    """One supported final-output DAC shape.

    ``supported_card_matches`` are case-insensitive regex fragments over ALSA card
    listings: data hints, not active probes.
    """

    id: str
    label: str
    physical_output_count: int
    coherent_clock_domain: bool
    clock_domain_label: str
    supported_card_matches: tuple[str, ...]
    # Card labels a driver emits for MORE THAN ONE board, routable only when
    # the fitted HAT's EEPROM product is one of `hat_products`. Kept apart
    # from `supported_card_matches` so the label-only path can never route on
    # an ambiguous name (#2258).
    eeprom_gated_card_matches: tuple[str, ...] = ()
    # HAT ID EEPROM `product` strings this profile accepts, compared whole and
    # case-insensitively — a substring test would let "StudioDAC8xPro" satisfy
    # "StudioDAC8x".
    hat_products: tuple[str, ...] = ()
    # USB-role resolution reads this declaration; it must not infer I2S from the
    # temporary absence of a USB device.
    connection: DacConnection = "usb"
    usb_ids: tuple[str, ...] = ()
    supports_active_outputd_lane: bool = False
    active_outputd_lane_channels: int | None = None
    mixer_controls: tuple[MixerControl, ...] = ()
    dtoverlay: str | None = None
    # The sample format outputd ASKS ALSA for at the final edge
    # (JASPER_OUTPUTD_DAC_FORMAT). A declaration the hardware cannot install
    # parks the speaker (outputd exit 78) instead of being silently converted.
    # The chip-AEC alignment identity records the format for forensics only —
    # ADR-0190 excludes it from comparison.
    #
    # S24_3LE is 24 bits in three PACKED bytes — not ALSA's 4-byte-word S24_LE,
    # which is NOT accepted.
    final_edge_format: str = "S16_LE"
    # None uses the global default: an undeclared DAC keeps the conservative one.
    latency_floor: LatencyFloor | None = None
    # The row this one is the same silicon as, on another driver stack (ADR-0448).
    family_id: str = ""

    def __post_init__(self) -> None:
        if not _ID_RE.match(self.id):
            raise ValueError(f"unsupported DAC profile id: {self.id!r}")
        if not self.label.strip():
            raise ValueError(f"{self.id}: label is required")
        if self.connection not in ("usb", "i2s"):
            raise ValueError(
                f"{self.id}: unsupported DAC connection {self.connection!r}"
            )
        if self.connection == "usb" and self.dtoverlay:
            raise ValueError(
                f"{self.id}: USB DAC profiles cannot declare dtoverlay"
            )
        if self.connection == "i2s" and not self.dtoverlay:
            raise ValueError(
                f"{self.id}: I2S DAC profiles must declare dtoverlay"
            )
        if self.connection == "i2s" and self.usb_ids:
            raise ValueError(
                f"{self.id}: I2S DAC profiles cannot declare usb_ids"
            )
        if self.physical_output_count < 0:
            raise ValueError(f"{self.id}: physical_output_count must be >= 0")
        if not self.clock_domain_label.strip():
            raise ValueError(f"{self.id}: clock_domain_label is required")
        if self.final_edge_format not in FINAL_EDGE_FORMATS:
            raise ValueError(
                f"{self.id}: unsupported final_edge_format {self.final_edge_format!r}"
            )
        if not self.supported_card_matches and self.id != GENERIC_USB_STEREO_ID:
            raise ValueError(f"{self.id}: supported_card_matches required")
        for pattern in self.supported_card_matches:
            re.compile(pattern, re.IGNORECASE)
        for pattern in self.eeprom_gated_card_matches:
            re.compile(pattern, re.IGNORECASE)
        if self.eeprom_gated_card_matches and not self.hat_products:
            raise ValueError(
                f"{self.id}: eeprom_gated_card_matches requires hat_products"
            )
        if self.supports_active_outputd_lane:
            if self.active_outputd_lane_channels is None:
                raise ValueError(
                    f"{self.id}: active_outputd_lane_channels is required when "
                    "supports_active_outputd_lane is true"
                )
            if self.active_outputd_lane_channels <= 0:
                raise ValueError(
                    f"{self.id}: active_outputd_lane_channels must be > 0"
                )
            if self.active_outputd_lane_channels > self.physical_output_count:
                raise ValueError(
                    f"{self.id}: active_outputd_lane_channels cannot exceed "
                    "physical_output_count"
                )
        elif self.active_outputd_lane_channels is not None:
            raise ValueError(
                f"{self.id}: active_outputd_lane_channels requires "
                "supports_active_outputd_lane"
            )


APPLE_HEADPHONE_CONTROL = MixerControl(
    name="Headphone",
    target_percent=100,
    unmute=True,
)

# The Studio driver (sound/soc/bcm/hifiberry_studio_dac8x.c) exposes a hardware
# gain stage and writes NO defaults into it: the level after a boot is whatever
# the board's MCU happens to hold, and "Master Playback Volume" reaches +24 dB.
# JTS owns gain in CamillaDSP, so this profile pins its stages at unity and
# unmuted. The driver registers one Output Ch control per output channel the
# board's EEPROM reports, so these eight are this profile's board, not a driver
# constant.
HIFIBERRY_STUDIO_MIXER_CONTROLS = (
    MixerControl(name="Master Playback Volume", target_db=0.0),
    *(
        MixerControl(name=f"Output Ch{channel} Playback Volume", target_db=0.0)
        for channel in range(8)
    ),
    MixerControl(name="DAC Mute", target_enum="unmuted"),
)

APPLE_USB_C_DONGLE = DacProfile(
    id=APPLE_USB_C_DONGLE_ID,
    label="Apple USB-C audio adapter",
    physical_output_count=2,
    coherent_clock_domain=True,
    clock_domain_label="Single Apple USB audio device clock",
    supported_card_matches=("usb-c to 3.5mm",),
    usb_ids=(APPLE_DONGLE_USB_ID,),
    mixer_controls=(APPLE_HEADPHONE_CONTROL,),
    # Enough for a mono active 2-way.
    supports_active_outputd_lane=True,
    active_outputd_lane_channels=2,
    # Measured on Apple-dongle lab boxes at outputd period 128. Period 64 with
    # a DAC buffer of 128 frames gave USB playback xruns.
    latency_floor=LatencyFloor(
        outputd_dac_buffer_frames=256,
    ),
    # Measured on a lab speaker's Apple dongle: `aplay -D hw:A --dump-hw-params`
    # reports FORMAT `S16_LE S24_3LE` at CHANNELS 2 / RATE 48000, and a live
    # S24_3LE 2ch 48000 open succeeded. The dongle exposes no 32-bit width, so
    # S24_3LE is the widest edge this silicon has.
    final_edge_format="S24_3LE",
)

HIFIBERRY_DAC8X = DacProfile(
    id=HIFIBERRY_DAC8X_ID,
    label="HiFiBerry DAC8x",
    physical_output_count=8,
    coherent_clock_domain=True,
    clock_domain_label="Single HiFiBerry DAC8x device clock",
    connection="i2s",
    # The one string the kernel emits for this board (`rpi-simple-soundcard.c`,
    # `drvdata_hifiberry_dac8x` `.card_name`); the ADC8x-detected path renames only
    # the DAI, never the card. A fuzzier `dac8x` pattern would swallow the Studio
    # labels, and this row pins none of the Studio driver's gain stages (#2250).
    supported_card_matches=(r"\bsnd_rpi_hifiberry_dac8x\b",),
    supports_active_outputd_lane=True,
    active_outputd_lane_channels=8,
    dtoverlay="hifiberry-dac8x",
    # Measured on Studio silicon running this base driver, at outputd period 128:
    # a 30-minute soak on the live active 2-way with real program material gave
    # zero DAC xruns and zero DAC-clock unlock, at 5.167 ms DAC presentation
    # latency. It is also the Studio row's evidence: one silicon, one set of values
    # (ADR-0448).
    latency_floor=LatencyFloor(
        outputd_dac_buffer_frames=256,
    ),
    # Measured on a lab speaker, Studio silicon under this base overlay/driver:
    # `aplay --dump-hw-params` reports FORMAT S16_LE/S24_LE/S32_LE at rates up to
    # 192 kHz, and a raw `hw:` S32_LE 2ch open succeeded with a clean recovery. The
    # DAC8x uses four 192kHz/24-bit Burr-Brown DAC chips (HiFiBerry's published
    # datasheet); the S32_LE word's bottom byte beyond that 24-bit resolution spans
    # <= -138.5 dBFS — sub-analog at any plausible silicon depth.
    #
    # The probe covered 2 channels only, not this profile's 8. A width not jointly
    # satisfiable with S32_LE parks outputd at exit 78 instead of converting
    # silently.
    final_edge_format="S32_LE",
)

# The same silicon as HIFIBERRY_DAC8X on HiFiBerry's own Studio driver stack,
# so it takes that row's measured values and output identity (ADR-0448). Its
# own are how the board is recognized, its overlay, and its mixer pins. One
# unknown: the S32_LE probe ran under the base driver only, and the Studio
# driver lets the board's MCU report the formats. If it refuses S32_LE,
# outputd parks at exit 78 rather than converting, and the base overlay
# brings back the measured stack.
HIFIBERRY_DAC8X_STUDIO = replace(
    HIFIBERRY_DAC8X,
    id=HIFIBERRY_DAC8X_STUDIO_ID,
    label="HiFiBerry DAC8x Studio",
    family_id=HIFIBERRY_DAC8X_ID,
    # Both token orders: the driver emits "HiFiBerry Studio DAC8x" while
    # HiFiBerry's own product naming is "DAC8x Studio". Deliberately NOT
    # `\b`-bounded, so the run-together slug forms match too ("StudioDAC8x",
    # "DAC8XStudio").
    #
    # `(?!.*pro)` excludes the Studio DAC8x PRO on purpose, and is NOT `\b`-bounded
    # either: a `\bpro\b` cannot see "pro" in "StudioDAC8xPro". The Pro is a
    # different board with its own overlay (`hifiberry-studio-dac8x-pro`) and the
    # OPPOSITE clock role — its overlay targets `i2s_clk_consumer` and sets
    # `clk-provider`, so the CARD drives the I2S clocks rather than the Pi. It
    # routes to "unknown" and parks loudly instead of being quietly approximated.
    supported_card_matches=(
        r"^(?!.*pro).*studio.*dac8x",
        r"^(?!.*pro).*dac8x.*studio",
    ),
    # rpi-6.18.y's `hifiberry_studio.c` names EVERY Studio-family card
    # "Hifiberry Studio Soundcard", so a 2-channel Studio Digi presents the same
    # string as this 8-channel board. That name is claimable only alongside the
    # HAT EEPROM product below; with no EEPROM it stays unroutable and the speaker
    # parks (#2258).
    eeprom_gated_card_matches=(r"^(?!.*pro).*hifiberry.*studio.*soundcard",),
    hat_products=("StudioDAC8x",),
    # HiFiBerry's StudioDAC8x datasheet still prints the base row's
    # `dtoverlay=hifiberry-dac8x`, and either overlay runs this board. The
    # reconciler writes this one only when no hand-written DAC8x overlay is
    # configured (ADR-0234).
    dtoverlay="hifiberry-studio-dac8x",
    mixer_controls=HIFIBERRY_STUDIO_MIXER_CONTROLS,
)

INNOMAKER_HIFI_AMP_PRO = DacProfile(
    id=INNOMAKER_HIFI_AMP_PRO_ID,
    label="InnoMaker HiFi AMP Pro",
    physical_output_count=2,
    coherent_clock_domain=True,
    clock_domain_label="Single InnoMaker HiFi AMP Pro device clock",
    connection="i2s",
    supported_card_matches=(
        r"\bsnd_rpi_merus_amp\b",
        r"\bmerus audio amp ma120x0p-amp-0\b",
    ),
    # The kernel DAI (ma120x0p.c) advertises only S24_LE|S32_LE at continuous
    # 44.1-192 kHz rates — a driver-advertisement limit, not a documented silicon
    # one (the driver's own hw_params has an unadvertised S16 branch).
    # deploy/lib/jasper-asound-render.sh renders `outputd_dac` as a plain
    # `type hw` alias, so no conversion layer sits at the final edge.
    #
    # Declaring the lane is not arming it: it makes the layout SELECTABLE at
    # /sound/speaker/, and the reconciler enters active mode only when a LEGAL
    # active graph is already the live CamillaDSP config.
    supports_active_outputd_lane=True,
    active_outputd_lane_channels=2,
    final_edge_format="S32_LE",
    # Measured on a Pi Zero 2 W + InnoMaker HiFi AMP Pro. A 440 Hz -20 dBFS tone
    # through the correction lane at period 128 / dac_buffer 256 took 1 DAC xrun in
    # 5 minutes. At period 128 / dac_buffer 512: zero DAC xruns in 5 minutes, and
    # zero again in a 3-minute run through the armed ring. DAC presentation latency
    # 10.58 ms. The Zero 2 W is a 4x-slower quad-A53 than the Pi 5 the other
    # profiles were measured on, and the writer needs more than two periods of
    # slack to stay ahead of it.
    latency_floor=LatencyFloor(
        outputd_dac_buffer_frames=512,
    ),
    dtoverlay="merus-amp",
)

# Any one USB playback card no other row claims. It matches no label: the
# classifier picks it only when nothing registered is attached. No mixer pins
# (the DAC's own hardware level stays where its owner left it), no active lane
# (no active graph, so no driver-cap path, can arm on unknown hardware), and the
# S16_LE / 48 kHz / packaged-latency edge every USB Audio Class DAC opens. One
# that refuses it parks outputd at exit 78, naming the DAC.
GENERIC_USB_STEREO = DacProfile(
    id=GENERIC_USB_STEREO_ID,
    label="Generic USB stereo DAC",
    physical_output_count=2,
    coherent_clock_domain=True,
    clock_domain_label="Single USB audio device clock",
    supported_card_matches=(),
)


REGISTRY: tuple[DacProfile, ...] = (
    APPLE_USB_C_DONGLE,
    HIFIBERRY_DAC8X,
    HIFIBERRY_DAC8X_STUDIO,
    INNOMAKER_HIFI_AMP_PRO,
    GENERIC_USB_STEREO,
)


def _build_index(profiles: tuple[DacProfile, ...]) -> dict[str, DacProfile]:
    out: dict[str, DacProfile] = {}
    for profile in profiles:
        if profile.id in out:
            raise ValueError(f"duplicate DAC profile id: {profile.id}")
        out[profile.id] = profile
    return out


_BY_ID = _build_index(REGISTRY)


def all_profiles() -> tuple[DacProfile, ...]:
    return REGISTRY


def is_boot_managed_i2s_profile(profile: DacProfile) -> bool:
    """Whether a profile is an I2S HAT eligible for the boot overlay line."""

    return profile.connection == "i2s" and bool(profile.dtoverlay)


def by_id(profile_id: str) -> DacProfile | None:
    return _BY_ID.get(profile_id)


def is_known_profile_id(profile_id: str) -> bool:
    return profile_id in _BY_ID


def output_identity_id(profile_id: str) -> str:
    """The id state stored against this DAC names: its family row's, else its own.

    Moving a board between two driver stacks of one silicon keeps that state valid
    (ADR-0448). The classified row stays the raw id: it picks the mixer pins and
    the boot overlay.
    """

    profile = by_id(profile_id)
    return profile.family_id if profile is not None and profile.family_id else profile_id


def family_profiles(profile_id: str) -> tuple[DacProfile, ...]:
    """Every registered row sharing ``profile_id``'s output identity."""

    identity = output_identity_id(profile_id)
    return tuple(
        profile for profile in REGISTRY if output_identity_id(profile.id) == identity
    )


def physical_output_count_for(profile_id: str) -> int | None:
    profile = by_id(profile_id)
    if profile is None:
        return None
    return profile.physical_output_count


def label_for(profile_id: str) -> str | None:
    profile = by_id(profile_id)
    if profile is None:
        return None
    return profile.label


def clock_domain_label_for(profile_id: str) -> str | None:
    profile = by_id(profile_id)
    if profile is None:
        return None
    return profile.clock_domain_label


def _matches_any(patterns: tuple[str, ...], text: str) -> bool:
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def _declares_hat_product(profile: DacProfile, hat: HatEeprom) -> bool:
    product = hat.product.strip().casefold()
    return bool(product) and any(
        product == declared.casefold() for declared in profile.hat_products
    )


def profile_for_card_label(
    label: str,
    *,
    hat: HatEeprom | None = None,
) -> DacProfile | None:
    """Return the first single-device profile matching an ALSA/sysfs label.

    ``hat`` unlocks nothing but ``eeprom_gated_card_matches``, and only after every
    unambiguous label pattern in the registry has already failed, so an EEPROM can
    never redirect a card away from the profile its own driver stack names.
    """

    text = label.strip()
    if not text:
        return None
    for profile in REGISTRY:
        if _matches_any(profile.supported_card_matches, text):
            return profile
    if hat is None:
        return None
    for profile in REGISTRY:
        if not _declares_hat_product(profile, hat):
            continue
        if _matches_any(profile.eeprom_gated_card_matches, text):
            return profile
    return None


def profile_for_hat(hat: HatEeprom | None) -> DacProfile | None:
    """Return the profile whose ``hat_products`` claims a fitted HAT.

    This identifies the HAT before any driver has bound a card, which is what lets
    the boot overlay be resolved from it (ADR-0234).
    """

    if hat is None:
        return None
    return next(
        (
            profile
            for profile in REGISTRY
            if _declares_hat_product(profile, hat)
        ),
        None,
    )


def active_outputd_lane_channels_for(profile_id: str) -> int | None:
    """Return the profile-declared active outputd transport width.

    Deliberately separate from physical DAC outputs: a DAC can expose more analog
    lanes than outputd can safely consume through the active-speaker handoff.
    """

    profile = by_id(profile_id)
    if profile is None or not profile.supports_active_outputd_lane:
        return None
    return profile.active_outputd_lane_channels


def final_edge_format_for(profile_id: str) -> str | None:
    """The profile's final-edge ALSA sample format; None is an unknown profile id."""

    profile = by_id(profile_id)
    if profile is None:
        return None
    return profile.final_edge_format


def latency_floor_for(profile_id: str) -> LatencyFloor | None:
    """The profile's measured buffer floor; None means "use the global default"."""

    profile = by_id(profile_id)
    if profile is None:
        return None
    return profile.latency_floor


def mixer_controls_for(profile_id: str) -> tuple[MixerControl, ...]:
    """The mixer policy a known profile declares (empty if unknown)."""

    profile = by_id(profile_id)
    return profile.mixer_controls if profile is not None else ()
