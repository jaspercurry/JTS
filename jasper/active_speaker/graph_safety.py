# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared CamillaDSP graph-safety primitives.

Two adapters normalise a parsed graph into one :class:`GraphView`: a graph as JTS writes it, and CamillaDSP's own
read-back dialect. Every predicate fails closed: an unparseable graph, a missing filter or a mismatched wiring reads
``False``, never "safe". The scalar matchers live here, so no verifier re-implements them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from jasper.platform.json_fields import as_float


def float_matches(value: Any, expected: float) -> bool:
    """Whether ``value`` parses to within 1e-4 of ``expected``."""
    number = as_float(value)
    return number is not None and abs(number - expected) < 0.0001


def truthy_bool(value: Any) -> bool:
    """A CamillaDSP YAML boolean: ``True`` or the string ``"true"``."""
    return value is True or (isinstance(value, str) and value.lower() == "true")


@dataclass(frozen=True)
class GraphFilter:
    type: str | None
    params: dict[str, Any]


@dataclass(frozen=True)
class GraphPipelineStep:
    channels: frozenset[int]
    names: tuple[str, ...]


@dataclass(frozen=True)
class GraphView:
    """A CamillaDSP graph for the invariant checks; ``parsed_ok`` ``False`` comes with an empty view."""

    parsed_ok: bool
    filters: dict[str, GraphFilter] = field(default_factory=dict)
    pipeline_steps: tuple[GraphPipelineStep, ...] = ()


def _filters_from_dict(payload: dict[str, Any]) -> dict[str, GraphFilter]:
    raw = payload.get("filters")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, GraphFilter] = {}
    for name, spec in raw.items():
        if not isinstance(name, str):
            continue
        spec = spec if isinstance(spec, dict) else {}
        ftype = spec.get("type")
        params = spec.get("parameters")
        out[name] = GraphFilter(
            type=str(ftype) if ftype is not None else None,
            params=params if isinstance(params, dict) else {},
        )
    return out


def _names_tuple(raw: Any) -> tuple[str, ...]:
    # A `None` name is dropped, not stringified to "None".
    if not isinstance(raw, list):
        return ()
    return tuple(str(name) for name in raw if name is not None)


def view_from_camilla_dict(config: Any) -> GraphView:
    """CamillaDSP's read-back of the *running* graph. A step's channels may be a ``channels: [..]`` list OR the scalar
    ``channel: N``; bools are not channels.
    """
    if not isinstance(config, dict):
        return GraphView(parsed_ok=False)
    steps: list[GraphPipelineStep] = []
    pipeline = config.get("pipeline")
    if isinstance(pipeline, list):
        for step in pipeline:
            if not isinstance(step, dict) or step.get("type") != "Filter":
                continue
            steps.append(
                GraphPipelineStep(
                    _running_step_channels(step), _names_tuple(step.get("names"))
                )
            )
    return GraphView(True, _filters_from_dict(config), tuple(steps))


def _running_step_channels(step: dict[str, Any]) -> frozenset[int]:
    chans = step.get("channels")
    if isinstance(chans, list):
        return frozenset(
            int(c) for c in chans if isinstance(c, int) and not isinstance(c, bool)
        )
    ch = step.get("channel")
    if isinstance(ch, int) and not isinstance(ch, bool):
        return frozenset({int(ch)})
    return frozenset()


def view_from_yaml_dict(config: Any) -> GraphView:
    """A graph text JTS wrote or was handed, already parsed.

    ONLY the ``channels: [..]`` list form counts: the scalar ``channel: N`` is a read-back artifact that no candidate
    graph carries. ``bool`` channels and ``None`` names are dropped, which only makes a wiring check stricter.
    """
    if not isinstance(config, dict):
        return GraphView(parsed_ok=False)
    steps: list[GraphPipelineStep] = []
    pipeline = config.get("pipeline")
    if isinstance(pipeline, list):
        for step in pipeline:
            if not isinstance(step, dict) or step.get("type") != "Filter":
                continue
            chans = step.get("channels")
            if not isinstance(chans, list):
                continue
            channels = frozenset(
                int(c) for c in chans if isinstance(c, int) and not isinstance(c, bool)
            )
            steps.append(GraphPipelineStep(channels, _names_tuple(step.get("names"))))
    return GraphView(True, _filters_from_dict(config), tuple(steps))


def filter_param_matches(
    view: GraphView,
    name: str,
    *,
    filter_type: str,
    params: dict[str, Any],
) -> bool:
    """Whether filter ``name`` is of ``filter_type`` and every param matches; floats within :func:`float_matches`."""
    fdef = view.filters.get(name)
    if fdef is None or fdef.type != filter_type:
        return False
    for key, expected in params.items():
        value = fdef.params.get(key)
        if isinstance(expected, float):
            if not float_matches(value, expected):
                return False
        elif value != expected:
            return False
    return True


def pipeline_contains_chain(
    view: GraphView,
    *,
    channels: set[int] | frozenset[int],
    required_names: tuple[str, ...],
) -> bool:
    """Whether some Filter step targets exactly ``channels`` and lists every name in ``required_names``."""
    target = frozenset(channels)
    for step in view.pipeline_steps:
        if step.channels == target and all(n in step.names for n in required_names):
            return True
    return False


def protection_requirement_present(
    view: GraphView,
    *,
    output_index: int,
    allowed_channels: set[int] | frozenset[int],
    requirement: Any,
) -> bool:
    """Whether one output proves a confirmed driver band limit: a high-pass at or above its corner, a low-pass at or
    below it, and at least the confirmed slope. A covering step may group outputs only inside ``allowed_channels``,
    one role's set.
    """

    if not isinstance(requirement, dict):
        return False
    kind = str(requirement.get("kind") or "")
    expected_type = {
        "highpass": "LinkwitzRileyHighpass",
        "lowpass": "LinkwitzRileyLowpass",
    }.get(kind)
    cutoff = requirement.get("cutoff_hz")
    slope = requirement.get("minimum_slope_db_per_octave")
    if (
        expected_type is None
        or isinstance(cutoff, bool)
        or not isinstance(cutoff, (int, float))
        or isinstance(slope, bool)
        or not isinstance(slope, (int, float))
        or requirement.get("family_or_equivalent") != "equivalent_or_steeper"
    ):
        return False
    allowed = frozenset(int(channel) for channel in allowed_channels)
    if output_index not in allowed:
        return False
    for step in view.pipeline_steps:
        if output_index not in step.channels or not step.channels <= allowed:
            continue
        for name in step.names:
            definition = view.filters.get(name)
            if definition is None or definition.type != "BiquadCombo":
                continue
            if definition.params.get("type") != expected_type:
                continue
            actual_cutoff = as_float(definition.params.get("freq"))
            actual_order = as_float(definition.params.get("order"))
            if actual_cutoff is None or actual_order is None:
                continue
            cutoff_ok = (
                actual_cutoff >= float(cutoff)
                if kind == "highpass"
                else actual_cutoff <= float(cutoff)
            )
            if cutoff_ok and actual_order * 6.0 >= float(slope):
                return True
    return False


# Lowest corner (Hz) a tweeter-role protective high-pass may have: it keeps the excursion hazard band (roughly 100
# Hz-1 kHz) off a driver ~25 dB more sensitive than the woofer. 400 Hz is far below any realistic tweeter crossover,
# so it blocks no genuine preset and still catches a "high-pass" left at 30 / 80 / 100 Hz.
#
# This is only the backstop. Whether a designed Fc suits its driver is for the declared-floor gates
# (``camilla_yaml.gates`` and ``crossover_declaration``).
TWEETER_PROTECTIVE_HP_MIN_CORNER_HZ = 400.0


def output_highpass_protected(
    view: GraphView,
    *,
    channel: int,
    allowed_channels: set[int] | frozenset[int],
    min_corner_hz: float = TWEETER_PROTECTIVE_HP_MIN_CORNER_HZ,
) -> bool:
    """Whether ``channel`` is high-pass protected in the pipeline, so full-range program can never reach a ~25
    dB-hotter driver.

    ``GraphView`` drops ``Mixer`` steps, so a pre-split high-pass on the stereo program bus ``[0, 1]`` could "cover" a
    post-split tweeter output by number alone: the covering step must stay inside ``allowed_channels``, the
    tweeter-role outputs. Any LR high-pass at or above ``min_corner_hz`` counts, including the crossover's own.
    """
    allowed = frozenset(int(c) for c in allowed_channels)
    for step in view.pipeline_steps:
        if channel not in step.channels or not step.channels <= allowed:
            continue
        for name in step.names:
            fdef = view.filters.get(name)
            if fdef is None or fdef.type != "BiquadCombo":
                continue
            if str(fdef.params.get("type") or "") != "LinkwitzRileyHighpass":
                continue
            freq = as_float(fdef.params.get("freq"))
            if freq is not None and freq >= min_corner_hz:
                return True
    return False


def unprotected_tweeter_outputs(
    view: GraphView,
    *,
    tweeter_channels: set[int] | frozenset[int],
    min_corner_hz: float = TWEETER_PROTECTIVE_HP_MIN_CORNER_HZ,
) -> tuple[int, ...]:
    """The tweeter outputs that are NOT high-pass protected; a non-empty result blocks the graph. No tweeter role
    means nothing to protect, so a passive full-range graph returns ``()``.
    """
    channels = {int(c) for c in tweeter_channels}
    return tuple(
        sorted(
            channel
            for channel in channels
            if not output_highpass_protected(
                view,
                channel=channel,
                allowed_channels=channels,
                min_corner_hz=min_corner_hz,
            )
        )
    )


def output_hard_muted_and_wired(
    view: GraphView,
    index: int,
    *,
    mute_name: str,
    mute_gain_db: float,
) -> bool:
    """Whether output ``index`` has a hard mute (Gain, ``mute_gain_db``, ``mute: True``) **and** that filter is wired
    to it.
    """
    muted = filter_param_matches(
        view,
        mute_name,
        filter_type="Gain",
        params={"gain": mute_gain_db, "mute": True},
    )
    wired = pipeline_contains_chain(view, channels={index}, required_names=(mute_name,))
    return muted and wired


def output_terminally_muted(
    payload: Mapping[str, Any],
    view: GraphView,
    index: int,
    *,
    mute_name: str,
    mute_gain_db: float,
) -> bool:
    """Whether channel ``index`` ends the pipeline in a hard mute that nothing undoes.

    Read off the parsed graph, never off a filename or a source marker:

    1. The channel carries the hard mute (:func:`output_hard_muted_and_wired`).
    2. That mute is TERMINAL: last name in its own ``Filter`` step, no later ``Filter`` step on the channel, no later
       step of another type. CamillaDSP applies filters in order, so a ``Gain`` after the mute re-amplifies and a
       later ``Mixer`` can re-inject another channel's signal. A ``Filter`` step with no ``channels`` key applies to
       every channel.
    3. **No pipeline step is ``bypassed``**: CamillaDSP skips such a step, so the channel is live while fact 1 still
       holds. No JTS emitter writes ``bypassed``, so one anywhere means a hand-edited graph.
    """
    if not output_hard_muted_and_wired(
        view, index, mute_name=mute_name, mute_gain_db=mute_gain_db
    ):
        return False
    pipeline = payload.get("pipeline")
    if not isinstance(pipeline, list):
        return False
    muted = False
    for raw_step in pipeline:
        step = raw_step if isinstance(raw_step, dict) else {}
        if truthy_bool(step.get("bypassed")):
            return False
        if step.get("type") != "Filter":
            # Mixer / Processor / Dither can re-inject or generate signal.
            if muted:
                return False
            continue
        channels = step.get("channels")
        if isinstance(channels, list) and index not in channels:
            continue
        names = step.get("names")
        if not isinstance(names, list):
            return False
        if muted:
            return False
        if mute_name in names:
            if names[-1] != mute_name:
                return False
            muted = True
    return muted


def mixer_output_proved(
    payload: dict[str, Any], mixer_name: str | None, output: int,
    sources: Sequence[tuple[int, float, bool]],
) -> bool:
    steps = [step for step in payload.get("pipeline", [])
             if isinstance(step, dict) and step.get("type") == "Mixer"
             and step.get("name") == mixer_name]
    if len(steps) != 1 or truthy_bool(steps[0].get("bypassed")):
        return False
    mixers = payload.get("mixers")
    mixer = mixers.get(mixer_name) if isinstance(mixers, dict) else None
    if not isinstance(mixer, dict):
        return False
    mapping = mixer.get("mapping")
    if not isinstance(mapping, list):
        return False
    entries = [
        entry
        for entry in mapping
        if isinstance(entry, dict)
        and type(entry.get("dest")) is int
        and entry["dest"] == output
    ]
    if len(entries) != 1 or truthy_bool(entries[0].get("mute")):
        return False
    expected = {
        channel: (gain_db, inverted) for channel, gain_db, inverted in sources
    }
    feeds = entries[0].get("sources")
    if not isinstance(feeds, list) or len(feeds) != len(expected):
        return False
    for source in feeds:
        if not isinstance(source, dict) or truthy_bool(source.get("mute")):
            return False
        channel = source.get("channel")
        # `pop` makes a duplicated feed fail too.
        if type(channel) is not int or channel not in expected:
            return False
        gain_db, inverted = expected.pop(channel)
        if not float_matches(source.get("gain"), gain_db):
            return False
        if truthy_bool(source.get("inverted")) is not inverted:
            return False
    return not expected


def tweeter_guard_present(
    view: GraphView,
    *,
    channels: set[int] | frozenset[int],
    hp_name: str,
    limiter_name: str,
    limiter_clip_ceiling_db: float,
) -> bool:
    """Whether a protective high-pass and a limiter wrap ``channels`` in one step.

    LOOSE, for the program graph's emit gate: protected enough to be audible, not identical to the emitter's own. Any
    positive LR high-pass ``freq`` with ``order`` absent or ``>= 2``, and a ``clip_limit`` at or under the ceiling.
    """
    hp = view.filters.get(hp_name)
    limiter = view.filters.get(limiter_name)
    hp_params = hp.params if hp else {}
    limiter_params = limiter.params if limiter else {}
    hp_freq = as_float(hp_params.get("freq"))
    hp_order = as_float(hp_params.get("order"))
    limiter_clip = as_float(limiter_params.get("clip_limit"))
    hp_ok = (
        (hp.type if hp else None) == "BiquadCombo"
        and str(hp_params.get("type") or "") == "LinkwitzRileyHighpass"
        and hp_freq is not None
        and hp_freq > 0.0
        and (hp_order is None or hp_order >= 2.0)
    )
    limiter_ok = (
        (limiter.type if limiter else None) == "Limiter"
        and limiter_clip is not None
        and limiter_clip <= limiter_clip_ceiling_db
    )
    wired = pipeline_contains_chain(
        view, channels=channels, required_names=(hp_name, limiter_name)
    )
    return hp_ok and limiter_ok and wired


def bass_management_corner_matched(
    view: GraphView,
    *,
    lowpass_name: str,
    highpass_name: str,
) -> bool:
    """Whether the sub low-pass and the mains high-pass share ONE corner.

    The emitter drives both from one ``sub.crossover_fc_hz``, so this catches a graph the emitter did NOT write: an 80
    Hz HP under a 1000 Hz LP leaves the sub reproducing midrange.
    """
    lp = view.filters.get(lowpass_name)
    hp = view.filters.get(highpass_name)
    lp_freq = as_float(lp.params.get("freq")) if lp else None
    hp_freq = as_float(hp.params.get("freq")) if hp else None
    if lp_freq is None or hp_freq is None or lp_freq <= 0.0 or hp_freq <= 0.0:
        return False
    return float_matches(lp_freq, hp_freq)


def pipeline_reference_closure_errors(payload: Any) -> tuple[str, ...]:
    """Every pipeline ``Mixer``/``Filter`` name the config does not define; empty when there is none. CamillaDSP
    rejects such a graph at LOAD time, and :class:`GraphView` cannot show it, because it drops ``Mixer`` steps. A
    payload that cannot be read is an error, not a pass.
    """
    if not isinstance(payload, dict):
        return ("config is not a YAML mapping",)
    mixers = payload.get("mixers")
    mixer_names = set(mixers) if isinstance(mixers, dict) else set()
    filters = payload.get("filters")
    filter_names = set(filters) if isinstance(filters, dict) else set()
    pipeline = payload.get("pipeline")
    if not isinstance(pipeline, list):
        return ("config has no pipeline list",)

    errors: list[str] = []
    for index, step in enumerate(pipeline):
        if not isinstance(step, dict):
            continue
        step_type = step.get("type")
        if step_type == "Mixer":
            name = step.get("name")
            if name not in mixer_names:
                errors.append(
                    f"pipeline step {index} (Mixer) references undefined "
                    f"mixer {name!r}"
                )
        elif step_type == "Filter":
            names = step.get("names")
            if not isinstance(names, list):
                continue
            for filter_name in names:
                if filter_name not in filter_names:
                    errors.append(
                        f"pipeline step {index} (Filter) references undefined "
                        f"filter {filter_name!r}"
                    )
    return tuple(errors)
