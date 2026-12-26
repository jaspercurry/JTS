# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Runtime setting vocabulary, precedence, and buffer rules, plus the
route-policy vocabulary."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Mapping, Sequence, TypedDict

from jasper.route.runtime_overrides import (
    DEFAULT_AUDIO_RUNTIME_OVERRIDES_PATH,
    RuntimeOverrideEntry,
)
from jasper.output.usbgadget import UAC2_CARD_NAME
from jasper.fanin.coupling import RING_SLOT_FRAMES


OUTPUTD_DAC_BUFFER_KEY = "JASPER_OUTPUTD_DAC_BUFFER_FRAMES"
OUTPUTD_MIN_BUFFER_PERIOD_MULTIPLIER = 2
DEFAULT_OUTPUTD_DAC_BUFFER_FRAMES = 3072
# How the default above is NAMED to an operator: it is outputd's own compile-time
# default (rust/jasper-outputd/src/config.rs), so there is no file to edit.
PACKAGED_OUTPUTD_DEFAULT_SOURCE = "packaged outputd default"
FANIN_INPUT_BUFFER_KEY = "JASPER_FANIN_INPUT_BUFFER_FRAMES"
DEFAULT_FANIN_INPUT_BUFFER_FRAMES = 4096
FANIN_INPUT_RESAMPLER_TARGET_KEY = "JASPER_FANIN_INPUT_RESAMPLER_TARGET_FRAMES"
FANIN_INPUT_RESAMPLER_MAX_ADJUST_KEY = "JASPER_FANIN_INPUT_RESAMPLER_MAX_ADJUST_PPM"
FANIN_INPUT_RESAMPLER_CUSHION_KEY = "JASPER_FANIN_INPUT_RESAMPLER_WARMUP_CUSHION_FRAMES"
FANIN_INPUT_RESAMPLER_RING_KEY = "JASPER_FANIN_INPUT_RESAMPLER_RING_FRAMES"
FANIN_USB_DIRECT_PERIOD_KEY = "JASPER_FANIN_USB_DIRECT_PERIOD_FRAMES"
FANIN_USB_DIRECT_DEVICE = f"hw:{UAC2_CARD_NAME}"
DEFAULT_FANIN_USB_DIRECT_PERIOD_FRAMES = 256
MIN_FANIN_USB_DIRECT_PERIOD_FRAMES = 32
MAX_FANIN_USB_DIRECT_PERIOD_FRAMES = 1024
FANIN_USB_DIRECT_MIN_BUFFER_FRAMES = 768
FANIN_USB_DIRECT_MIN_BUFFER_PERIODS = 3
DEFAULT_USB_LOW_LATENCY_RESAMPLER_TARGET_FRAMES = 512
DEFAULT_USB_LOW_LATENCY_RESAMPLER_MAX_ADJUST_PPM = 500
DEFAULT_USB_LOW_LATENCY_RESAMPLER_CUSHION_FRAMES = 1536
DEFAULT_USB_LOW_LATENCY_RESAMPLER_RING_FRAMES = 4096


OUTPUTD_LATENCY_KEYS = (
    "JASPER_CAMILLA_CHUNKSIZE",
    "JASPER_CAMILLA_TARGET_LEVEL",
    OUTPUTD_DAC_BUFFER_KEY,
)
# The override store reaches a daemon only through outputd.env, so it takes no
# fan-in key.
AUDIO_RUNTIME_OVERRIDE_KEYS = frozenset(OUTPUTD_LATENCY_KEYS)


SourceKind = Literal[
    "operator_env",
    "generated_env",
    "device_profile",
    "packaged_default",
    "lab_override",
]


AUDIO_ROUTE_PROFILE_KEY = "JASPER_AUDIO_ROUTE_PROFILE"
ROUTE_CORRECTED_48K = "corrected_48k"
ROUTE_USB_LOW_LATENCY_48K = "usb_low_latency_48k"
USB_LOW_LATENCY_SOURCE_ID = "usbsink"
ROUTE_CONFIG_HASH_SCHEMA_VERSION = 6
UAC2_LOW_LATENCY_EXPECTED_ATTRS = {
    "c_sync": "async",
    "req_number": "2",
    "c_hs_bint": "1",
}

BASE_ENV_PROCESS_FALLBACK_KEYS = frozenset(
    AUDIO_RUNTIME_OVERRIDE_KEYS
    | {
        AUDIO_ROUTE_PROFILE_KEY,
        FANIN_INPUT_BUFFER_KEY,
        FANIN_USB_DIRECT_PERIOD_KEY,
    }
)

RouteMode = Literal[
    "solo",
    "active_leader",
    "active_follower",
    "invalid_grouping",
    "unknown",
]

VALID_ROUTE_MODES = {
    "solo",
    "active_leader",
    "active_follower",
    "invalid_grouping",
    "unknown",
}

VALID_AUDIO_ROUTE_PROFILES = {
    ROUTE_CORRECTED_48K,
    ROUTE_USB_LOW_LATENCY_48K,
}


class EmitSoundConfigKwargs(TypedDict, total=False):
    room_peqs_right: Any
    channel_delays_ms: Any
    playback_pipe_path: str | None
    capture_device: str
    capture_format: str
    playback_device: str
    playback_format: str
    chunksize: int
    target_level: int
    queuelimit: int


@dataclass(frozen=True)
class RuntimeSetting:
    key: str
    value: int | str
    source_kind: SourceKind
    source: str
    unit: str = ""
    override_value: str | None = None
    generated_value: str | None = None
    operator_value: str | None = None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "key": self.key,
            "value": self.value,
            "source_kind": self.source_kind,
            "source": self.source,
        }
        if self.unit:
            out["unit"] = self.unit
        if self.override_value is not None:
            out["override_value"] = self.override_value
        if self.operator_value is not None:
            out["operator_value"] = self.operator_value
        if self.generated_value is not None:
            out["generated_value"] = self.generated_value
        if self.warnings:
            out["warnings"] = list(self.warnings)
        return out


@dataclass(frozen=True)
class RuntimeEnvAction:
    action: Literal["set", "unset"]
    key: str
    value: str = ""

    def to_dict(self) -> dict[str, str]:
        out = {"action": self.action, "key": self.key}
        if self.action == "set":
            out["value"] = self.value
        return out


def outputd_dac_buffer_pair_error(*, dac_buffer_frames: int) -> str | None:
    """outputd's DAC-buffer rule (exit 78 on violation), in Rust's words.

    outputd's period is the ring slot, so the buffer must hold two slots.
    """

    if dac_buffer_frames >= OUTPUTD_MIN_BUFFER_PERIOD_MULTIPLIER * RING_SLOT_FRAMES:
        return None
    return (
        f"{OUTPUTD_DAC_BUFFER_KEY}={dac_buffer_frames} must be >= "
        f"{OUTPUTD_MIN_BUFFER_PERIOD_MULTIPLIER} x RING_SLOT_FRAMES={RING_SLOT_FRAMES} "
        "(minimum ALSA jitter margin)"
    )


OUTPUTD_ENV_LAYER = 1


def _buffer_provenance(
    *,
    buffer_frames: int,
    buffer_layer: int | None,
    labels: tuple[str, str],
    override_entries: Mapping[str, RuntimeOverrideEntry],
    override_label: str,
) -> str:
    """Name the layer a failing DAC buffer came from, so the refusal is an action.

    Two cases read as a contradiction without it:

    - the reconciler UNSETS the key from ``outputd.env`` whenever ``jasper.env``
      owns it, so an operator told only "this key is wrong" looks in the
      reconciler-owned file and finds the key absent;
    - a value the LAB OVERRIDE STORE owns is WRITTEN INTO ``outputd.env`` by the
      latency-floor pass, so deleting that line is futile — the next reconcile
      writes it straight back (#2489).
    """

    entry: RuntimeOverrideEntry | None = None
    if buffer_layer == OUTPUTD_ENV_LAYER:
        # A store entry that disagrees with what is on disk describes a DIFFERENT
        # value.
        candidate = override_entries.get(OUTPUTD_DAC_BUFFER_KEY)
        if candidate is not None and candidate.value.strip() == str(buffer_frames):
            entry = candidate
    if buffer_layer is None:
        where = PACKAGED_OUTPUTD_DEFAULT_SOURCE
    elif entry is None:
        where = labels[buffer_layer]
    else:
        fields = ", ".join(
            f"{name}={value}"
            for name, value in (
                ("created_at", entry.created_at),
                ("reason", entry.reason),
            )
            if value
        )
        # The store path the caller ACTUALLY read, never the production constant.
        origin = (
            f"{labels[buffer_layer]}, written there from the override store "
            f"{override_label}"
        )
        where = f"{origin} ({fields})" if fields else origin
    detail = f"{OUTPUTD_DAC_BUFFER_KEY}={buffer_frames} comes from {where}"
    if entry is not None:
        return (
            f"{detail}; clearing the {labels[OUTPUTD_ENV_LAYER]} line alone is undone by "
            "the next reconcile — clear the override with "
            f"`jasper-audio-config overrides-clear {OUTPUTD_DAC_BUFFER_KEY}`"
        )
    return (
        f"{detail}; correct or remove that line in the file named above — "
        "the reconciler will refuse to write this candidate until it is coherent"
    )


def outputd_env_buffer_pair_error(
    *,
    base_env: Mapping[str, str] | None = None,
    outputd_env: Mapping[str, str] | None = None,
    base_label: str | None = None,
    outputd_label: str | None = None,
    override_entries: Mapping[str, RuntimeOverrideEntry] | None = None,
    override_label: str = DEFAULT_AUDIO_RUNTIME_OVERRIDES_PATH,
) -> str | None:
    """Validate the effective outputd DAC buffer for env-file writers.

    Precedence mirrors the service contract: packaged default, then
    ``/etc/jasper/jasper.env``, then the reconciler-owned ``outputd.env``.

    Pass BOTH ``base_label`` and ``outputd_label`` — the paths the two mappings
    were read from — to append :func:`_buffer_provenance`. outputd never reads the
    lab override store (``override_entries``); it is only the ORIGIN of some
    values that reach ``outputd.env``.
    """

    values = [dict(base_env or {}), dict(outputd_env or {})]
    dac_buffer_frames, dac_error, dac_layer = _effective_outputd_positive_int(
        OUTPUTD_DAC_BUFFER_KEY,
        default=DEFAULT_OUTPUTD_DAC_BUFFER_FRAMES,
        layers=values,
    )
    if dac_error is not None:
        return dac_error
    detail = outputd_dac_buffer_pair_error(dac_buffer_frames=dac_buffer_frames)
    if detail is None or base_label is None or outputd_label is None:
        return detail
    return f"{detail}; " + _buffer_provenance(
        buffer_frames=dac_buffer_frames,
        buffer_layer=dac_layer,
        labels=(base_label, outputd_label),
        override_entries=dict(override_entries or {}),
        override_label=override_label,
    )


def positive_int(raw: str | None) -> tuple[int | None, str | None]:
    if raw is None:
        return None, None
    text = str(raw).strip().strip("'\"")
    if not text:
        return None, "empty"
    try:
        value = int(text)
    except ValueError:
        return None, "not an integer"
    if value <= 0:
        return None, "must be > 0"
    return value, None


def raw(env: Mapping[str, str], key: str) -> str | None:
    value = env.get(key)
    if value is None:
        return None
    return str(value).strip().strip("'\"")


def _effective_outputd_positive_int(
    key: str,
    *,
    default: int,
    layers: Sequence[Mapping[str, str]],
) -> tuple[int, str | None, int | None]:
    """Resolve one integer knob across the env layers, highest-precedence first.

    Third element is the INDEX into ``layers`` that supplied the value, or
    ``None`` when the packaged default applies: it tells an operator which file to
    edit.
    """
    for index in reversed(range(len(layers))):
        raw_value = raw(layers[index], key)
        if raw_value is None:
            continue
        value, error = positive_int(raw_value)
        if error is not None or value is None:
            return default, f"{key}={raw_value!r} is invalid ({error})", index
        return value, None, index
    return default, None, None


def resolve_layered_int(
    *,
    key: str,
    default: int,
    default_source: str,
    base_env: Mapping[str, str],
    generated_env: Mapping[str, str],
    base_label: str,
    generated_label: str,
    override_env: Mapping[str, str] | None = None,
    override_label: str = "",
    floor: int | None = None,
    profile_id: str = "",
    generated_wins: bool = False,
    bounds: tuple[int, int] | None = None,
) -> RuntimeSetting:
    """One integer knob from its first valid layer: lab override, operator env,
    DAC-profile ``floor``, default.

    ``generated_wins`` puts the generated env before the operator env, as a daemon
    that loads the generated file last sees it. Without it the generated value is
    only compared with the answer, never used.
    """
    layers: dict[SourceKind, tuple[str | None, str]] = {
        "lab_override": (raw(override_env or {}, key), override_label),
        "operator_env": (raw(base_env, key), base_label),
        "generated_env": (raw(generated_env, key), generated_label),
    }
    valid: dict[SourceKind, int] = {}
    warnings: list[str] = []
    for kind, (text, label) in layers.items():
        number, error = positive_int(text)
        if number is not None and bounds is not None:
            if not bounds[0] <= number <= bounds[1]:
                error = f"must be {bounds[0]}..{bounds[1]}"
        if error is not None:
            warnings.append(f"{key} in {label} is invalid ({text!r}: {error}); ignored")
        elif number is not None:
            valid[kind] = number

    override_raw, operator_raw, generated_raw = (text for text, _ in layers.values())
    if operator_raw is not None and generated_raw is not None:
        warnings.append(
            f"{key} is set in both {base_label} and {generated_label}; "
            "one knob has two homes"
        )
    if override_raw is not None and (
        operator_raw is not None or generated_raw is not None
    ):
        warnings.append(
            f"{key} lab override in {override_label} is active; it wins over the "
            "env and profile values"
        )

    order: tuple[SourceKind, ...] = (
        ("lab_override", "generated_env", "operator_env")
        if generated_wins
        else ("lab_override", "operator_env")
    )
    source_kind = next((kind for kind in order if kind in valid), None)
    if source_kind is not None:
        value, source = valid[source_kind], layers[source_kind][1]
    else:
        generated = valid.get("generated_env")
        if floor is not None:
            source_kind = "device_profile"
            value, source = floor, f"DacProfile:{profile_id}"
            stale = generated != floor
        else:
            source_kind, value, source = "packaged_default", default, default_source
            stale = generated not in (None, default)
        if stale:
            warnings.append(
                f"{key} is {generated or 'absent'} in {generated_label}, not the "
                f"{source} value {value}; rerun audio hardware reconcile"
            )
    return RuntimeSetting(
        key=key,
        value=value,
        source_kind=source_kind,
        source=source,
        unit="frames",
        override_value=override_raw if source_kind == "lab_override" else None,
        operator_value=operator_raw,
        generated_value=generated_raw,
        warnings=tuple(warnings),
    )
