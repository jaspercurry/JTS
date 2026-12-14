# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""The rear calibration document and the CamillaDSP stage it compiles to. See ADR-0480."""
from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from copy import deepcopy
import math
from typing import Any, Callable

import yaml

from jasper.audio_routes.camilla_emit import emit_delay_filter, emit_gain_filter, emit_mixer
from jasper.platform.json_fields import CodedFieldError, JsonFields, finite_float
from jasper.platform.speaker_layout import CardioidCabinet

KIND = "jts_rear_calibration"
SCHEMA = 2
DOCUMENT_KEYS = frozenset({"kind", "schema", "sample_rate_hz", "direct_allpass", "rear", "rear_muted", "basis"})
BRANCHES = ("bass", "cancellation")
CHAIN_KEYS = frozenset({"gain_db", "inverted", "delay_ms", "muted", "filters"})
ALLPASS_KEYS = frozenset({"freq", "q"})
BIQUADS = {"Highpass", "Lowpass", "Peaking", "Lowshelf", "Highshelf", "Allpass"}
COMBOS = {"ButterworthHighpass", "ButterworthLowpass", "LinkwitzRileyHighpass", "LinkwitzRileyLowpass"}
SHELVING = {"Peaking", "Lowshelf", "Highshelf"}

# The direct path's phase twin of the rear branches: second-order all-pass
# sections, identical on the front woofer and the tweeter. See ADR-0480.
MAX_DIRECT_ALLPASS = 4
# Resonant Q, all-pass Q, filter count and combo order keep the stage evaluable
# on the headroom grid; bounded boost is allowed and charged. See ADR-0326.
MAX_FILTERS_PER_CHAIN = 16
# CamillaDSP's own Gain floor; a chain at it is silent.
MIN_CHAIN_GAIN_DB = -150.0
# The headroom charge prices the realised peak. See ADR-0326 and ADR-0324.
MAX_CHAIN_BOOST_DB = 6.0
MAX_RESONANT_Q = 1.0
# An all-pass passes every magnitude but steers the branch SUM through its phase
# rotation, and the headroom charge reads that sum on a finite grid
# (``branch_chain.camilla_evaluation_grid``). Past this Q the rotation is
# narrower than the grid resolves, so a peak could hide between two samples.
MAX_ALLPASS_Q = 10.0
MAX_COMBO_ORDER = 8


class RearCalibrationError(CodedFieldError):
    pass


_FIELDS = JsonFields(RearCalibrationError)
REAR_CALIBRATION_INVALID = "rear_calibration_invalid"


def _object(raw: Any, keys: Collection[str], field: str) -> Mapping[str, Any]:
    value = _FIELDS.mapping(raw, field)
    if set(value) != set(keys):
        raise RearCalibrationError(f"{field} requires exactly {sorted(keys)}")
    return value


def _number(raw: Any, field: str, minimum: float | None = None) -> float:
    value = finite_float(raw)
    if value is None or (minimum is not None and value < minimum):
        raise RearCalibrationError(f"{field} must be a finite number" + (f" >= {minimum}" if minimum is not None else ""))
    return value


def _freq_q(params: Mapping[str, Any], sample_rate: int, name: str, q_max: float | None) -> None:
    """``freq`` strictly between DC and Nyquist; ``q`` positive and at most ``q_max``."""
    q = _number(params["q"], name + ".q", 0)
    if q == 0:
        raise RearCalibrationError(f"{name}.q must be positive")
    if q_max is not None and q > q_max:
        raise RearCalibrationError(f"{name}.q must not exceed {q_max:g}")
    if not 0 < _number(params["freq"], name + ".freq", 0) < sample_rate / 2:
        raise RearCalibrationError(f"{name}.freq must be between DC and Nyquist")


def _filters(raw: Any, sample_rate: int, field: str) -> None:
    items = _FIELDS.sequence(raw, field)
    if len(items) > MAX_FILTERS_PER_CHAIN:
        raise RearCalibrationError(f"{field} carries more than {MAX_FILTERS_PER_CHAIN} filters")
    for i, item in enumerate(items):
        name = f"{field}[{i}]"
        entry = _object(item, {"type", "parameters"}, name)
        params = _FIELDS.mapping(entry["parameters"], name + ".parameters")
        kind = params.get("type")
        if not isinstance(kind, str):
            raise RearCalibrationError(f"{name}.type must be text")
        if entry["type"] == "Biquad" and kind in BIQUADS:
            _object(params, {"type", "freq", "q", *(("gain",) if kind in SHELVING else ())}, name + ".parameters")
            if kind in SHELVING and _number(params["gain"], name + ".gain") > MAX_CHAIN_BOOST_DB:
                raise RearCalibrationError(f"{name}.gain must not exceed {MAX_CHAIN_BOOST_DB:+g} dB")
            q_max = MAX_ALLPASS_Q if kind == "Allpass" else None if kind == "Peaking" else MAX_RESONANT_Q
            _freq_q(params, sample_rate, name, q_max)
        elif entry["type"] == "BiquadCombo" and kind in COMBOS:
            _object(params, {"type", "freq", "order"}, name + ".parameters")
            order = params["order"]
            if type(order) is not int or not 1 <= order <= MAX_COMBO_ORDER or (
                kind.startswith("LinkwitzRiley") and order % 2
            ):
                raise RearCalibrationError(f"{name}.order is invalid")
            if not 0 < _number(params["freq"], name + ".freq", 0) < sample_rate / 2:
                raise RearCalibrationError(f"{name}.freq must be between DC and Nyquist")
        else:
            raise RearCalibrationError(f"{name} is not a supported biquad or crossover")


def _chain(raw: Any, sample_rate: int, name: str) -> None:
    chain = _object(raw, CHAIN_KEYS, name)
    if not MIN_CHAIN_GAIN_DB <= _number(chain["gain_db"], name + ".gain_db") <= 0:
        raise RearCalibrationError(
            f"{name}.gain_db must be an attenuation between {MIN_CHAIN_GAIN_DB:g} and 0 dB")
    # A branch is delayed against the direct path; nothing delays the direct path.
    _number(chain["delay_ms"], name + ".delay_ms", 0)
    for key in ("inverted", "muted"):
        if type(chain[key]) is not bool:
            raise RearCalibrationError(f"{name}.{key} must be boolean")
    _filters(chain["filters"], sample_rate, name + ".filters")


def read_rear_calibration(raw: Any, *, sample_rate: int | None = None) -> dict[str, Any]:
    """A schema-2 document, refused by shape otherwise. ``basis`` is never read past its type."""
    document = _object(raw, DOCUMENT_KEYS, "calibration")
    if document["kind"] != KIND or type(document["schema"]) is not int or document["schema"] != SCHEMA:
        raise RearCalibrationError("unsupported calibration kind or schema")
    rate = document["sample_rate_hz"]
    if type(rate) is not int or rate <= 0 or (sample_rate is not None and rate != sample_rate):
        raise RearCalibrationError("calibration sample rate must match the selected DSP rate")
    sections = _FIELDS.sequence(document["direct_allpass"], "direct_allpass")
    if len(sections) > MAX_DIRECT_ALLPASS:
        raise RearCalibrationError(f"direct_allpass carries more than {MAX_DIRECT_ALLPASS} sections")
    for i, section in enumerate(sections):
        _freq_q(_object(section, ALLPASS_KEYS, f"direct_allpass[{i}]"), rate, f"direct_allpass[{i}]", MAX_ALLPASS_Q)
    rear = _object(document["rear"], BRANCHES, "rear")
    for branch in BRANCHES:
        _chain(rear[branch], rate, f"rear.{branch}")
    if type(document["rear_muted"]) is not bool:
        raise RearCalibrationError("rear_muted must be boolean")
    _FIELDS.mapping(document["basis"], "basis")
    return deepcopy(dict(document))


def rear_off(document: Mapping[str, Any]) -> dict[str, Any]:
    """``document`` with the rear off: the stage and the direct all-pass stay, the rear outputs mute."""
    return {**deepcopy(dict(document)), "rear_muted": True}


def rear_is_silent(document: Mapping[str, Any]) -> bool:
    """Whether a read document's rear outputs play nothing: the rear is off or both branches mute."""
    return bool(document["rear_muted"]) or all(document["rear"][branch]["muted"] for branch in BRANCHES)


def direct_allpass_filters(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The direct path's all-pass sections as the CamillaDSP filters the stage emits."""
    return [{"type": "Biquad", "parameters": {"type": "Allpass", "freq": section["freq"], "q": section["q"]}}
            for section in document["direct_allpass"]]


#: The coarse family a changed field path falls in, keyed on the leaf field
#: this document spells; a path on the direct all-pass reads ``direct``, an
#: unmapped leaf ``other``, and several families at once ``multiple``. A
#: DISCLOSURE for a reader comparing two settings — never a refusal.
FAMILY_BY_LEAF = {
    "gain_db": "gain", "gain": "gain",
    "delay_ms": "delay",
    "freq": "band_edge", "order": "band_edge", "q": "band_edge",
    "muted": "mute", "rear_muted": "mute",
}


def changed_section_paths(now: Any, was: Any, prefix: str = "") -> list[str]:
    """Every leaf path, dotted with list indices, at which two settings differ."""
    if isinstance(now, Mapping) and isinstance(was, Mapping):
        return [path for key in sorted(set(now) | set(was))
                for path in changed_section_paths(
                    now.get(key), was.get(key), f"{prefix}.{key}" if prefix else str(key))]
    if isinstance(now, list) and isinstance(was, list) and len(now) == len(was):
        return [path for index, (left, right) in enumerate(zip(now, was))
                for path in changed_section_paths(left, right, f"{prefix}.{index}")]
    return [] if now == was else [prefix]


def section_change_family(paths: Sequence[str]) -> str:
    """One coarse family for a set of changed paths (:data:`FAMILY_BY_LEAF`)."""
    families = {
        "direct" if path.startswith("direct_allpass")
        else FAMILY_BY_LEAF.get(path.rsplit(".", 1)[-1], "other")
        for path in paths
    }
    if len(families) == 1:
        return families.pop()
    return "multiple" if families else ""


def _corner_hz(filters: Sequence[Mapping[str, Any]], suffix: str,
               pick: Callable[..., float]) -> float | None:
    """The corner one chain's band-limiting filters settle on, or ``None``.

    A pass direction is read off the filter type's own name, which
    :data:`BIQUADS` and :data:`COMBOS` already fix. Several filters in one
    direction pass what the steepest of them passes: ``pick`` is ``max`` for a
    high-pass and ``min`` for a low-pass.
    """
    corners = [float(item["parameters"]["freq"]) for item in filters
               if str(item["parameters"].get("type") or "").endswith(suffix)]
    return pick(corners) if corners else None


def rear_operating_facts(document: Mapping[str, Any] | None) -> dict[str, Any]:
    """What a validated document OPERATES at, for a measured report.

    ``band_hz`` is the cancellation branch's own pass band, ``bass_lowpass_hz``
    the bass branch's corner, and ``handover_hz`` the geometric mean of that
    corner and the cancellation high-pass. A filter the document does not carry
    yields ``None``: nothing here is estimated.
    """
    if not document:
        return {"band_hz": None, "bass_lowpass_hz": None, "handover_hz": None}
    rear = document["rear"]
    highpass = _corner_hz(rear["cancellation"]["filters"], "Highpass", max)
    lowpass = _corner_hz(rear["cancellation"]["filters"], "Lowpass", min)
    bass_lowpass = _corner_hz(rear["bass"]["filters"], "Lowpass", min)
    return {
        "band_hz": None if highpass is None or lowpass is None else [highpass, lowpass],
        "bass_lowpass_hz": bass_lowpass,
        "handover_hz": None if highpass is None or bass_lowpass is None
                       else math.sqrt(highpass * bass_lowpass),
    }


def chain(gain_db: float, delay_ms: float, filters: list[dict[str, Any]], inverted: bool = False) -> dict[str, Any]:
    """One rear branch, in the shape the document and the response evaluator share."""
    return {
        "gain_db": float(gain_db), "inverted": inverted, "delay_ms": float(delay_ms),
        "muted": False, "filters": filters,
    }


def combo(kind: str, freq: float, order: int) -> dict[str, Any]:
    return {"type": "BiquadCombo", "parameters": {"type": kind, "freq": float(freq), "order": order}}


def rear_stage_gain_name(rear_channel: int, chain: str) -> str:
    return f"rear_out{rear_channel}_{chain}_gain"


def rear_output_gains(filters: Any, channel_count: int) -> dict[str, Any]:
    """Each rear stage's output gain filter that a graph's ``filters`` holds, by name, in output order."""
    return {name: filters[name] for i in range(channel_count) if (name := rear_stage_gain_name(i, "output")) in filters}


def rear_stage_mixer_names(rear_channel: int) -> tuple[str, str]:
    """The stage's split and sum mixer names, in the order it wires them."""
    return f"rear_out{rear_channel}_split", f"rear_out{rear_channel}_sum"


def compile_rear_stage(document: Mapping[str, Any], *, front_channel: int, rear_channel: int,
                       channel_count: int, tweeter_channel: int,
                       other_direct_channels: Sequence[int] = ()) -> dict[str, Any]:
    """Stage after common EQ / physical split, before per-output protection.

    ``document`` must already be through :func:`read_rear_calibration`: the
    caller's read is where the document is bound to ITS sample rate. The direct
    all-pass sections run, by the same filter names, on the front woofer and the
    tweeter; the rear woofer plays the sum of the two branches. The graph walker
    models whole-sample delays exactly and refuses subsample delays.
    """
    if type(channel_count) is not int or channel_count < 3 or len({front_channel, rear_channel, tweeter_channel}) != 3 or any(
        type(channel) is not int or not 0 <= channel < channel_count for channel in (front_channel, rear_channel, tweeter_channel)
    ):
        raise RearCalibrationError("declare distinct front/rear/tweeter channels within the physical output count")
    prefix = f"rear_out{rear_channel}"
    filters: dict[str, Any] = {}
    mixers: dict[str, Any] = {}
    pipeline: list[dict[str, Any]] = []
    direct = {f"{prefix}_direct_allpass_{i}": item for i, item in enumerate(direct_allpass_filters(document))}
    if direct:
        filters.update(direct)
        pipeline.append({"type": "Filter", "channels": [front_channel, tweeter_channel, *other_direct_channels],
                         "names": list(direct)})

    def emit_chain(name: str, channel: int, value: Mapping[str, Any]) -> None:
        gain = rear_stage_gain_name(rear_channel, name)
        filters.update(yaml.safe_load("\n".join(emit_gain_filter(gain, value["gain_db"], inverted=value["inverted"], mute=value["muted"]))))
        names = [gain]
        if value["delay_ms"]:
            delay_name = f"{prefix}_{name}_delay"
            filters.update(yaml.safe_load("\n".join(emit_delay_filter(delay_name, delay_ms=value["delay_ms"]))))
            names.append(delay_name)
        for i, item in enumerate(value["filters"]):
            filter_name = f"{prefix}_{name}_{i}"
            filters[filter_name] = deepcopy(item)
            names.append(filter_name)
        pipeline.append({"type": "Filter", "channels": [channel], "names": names})

    split, summed = rear_stage_mixer_names(rear_channel)
    for mixer_name, width_in, width_out, mapping in (
        (split, channel_count, channel_count + 1,
         [(i, [(i, 0.0, False)]) for i in range(channel_count)] + [(channel_count, [(rear_channel, 0.0, False)])]),
        (summed, channel_count + 1, channel_count,
         [(i, [(i, 0.0, False)] + ([(channel_count, 0.0, False)] if i == rear_channel else []))
          for i in range(channel_count)]),
    ):
        mixers.update(yaml.safe_load(emit_mixer(mixer_name, channels_in=width_in,
                                                channels_out=width_out, mapping=mapping)))
    pipeline.append({"type": "Mixer", "name": split})
    for name, channel in (("bass", rear_channel), ("cancellation", channel_count)):
        emit_chain(name, channel, document["rear"][name])
    pipeline.append({"type": "Mixer", "name": summed})
    emit_chain("output", rear_channel,
               {"gain_db": 0, "inverted": False, "delay_ms": 0, "muted": document["rear_muted"], "filters": []})
    return {"filters": filters, "mixers": mixers, "pipeline": pipeline}


def compile_rear_stages(document: Mapping[str, Any], cabinets: Collection[CardioidCabinet], *,
                        channel_count: int) -> dict[str, Any]:
    """Every cabinet's stage from the one document, in channel order (ADR-0481).

    Each stage's names carry its rear channel and it narrows the pipeline back
    to ``channel_count``, so the stages run one after the other. An output in no
    cabinet, a local subwoofer, is on the direct path: it rides the first
    cabinet's direct all-pass step, once.
    """
    merged: dict[str, Any] = {"filters": {}, "mixers": {}, "pipeline": []}
    others = sorted(set(range(channel_count)) - {channel for cabinet in cabinets for channel in cabinet})
    for index, (front, rear, tweeter) in enumerate(sorted(cabinets)):
        stage = compile_rear_stage(document, front_channel=front, rear_channel=rear, tweeter_channel=tweeter,
                                   channel_count=channel_count, other_direct_channels=() if index else others)
        merged["filters"].update(stage["filters"])
        merged["mixers"].update(stage["mixers"])
        merged["pipeline"].extend(stage["pipeline"])
    return merged
