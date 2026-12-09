# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Single-source verification vocabulary for active-speaker CamillaDSP graphs.

The active-speaker safety verifiers re-parse a CamillaDSP config and re-prove
the protective invariants *independently of the emitter*. That independence is
deliberate and stays. This module owns the shared accessors and the staged
startup graph proofs used by staging, keeping that analysis separate from
config construction.

* **Raw-dict accessors** (``filter_spec`` / ``filter_params`` / ``filter_type``)
  that pull one field straight out of an already-parsed CamillaDSP config
  mapping — for ``runtime_contract``'s baseline path, which works on the raw
  ``payload`` rather than a normalized view.
* **Staged-anchor evidence** for emitted candidates: the crash-recovery
  all-muted anchor predicate and the software-guard evidence.
* **Layer-A identity** (``active_layer_a_projection`` / ``_fingerprint``): the
  driver-domain suffix of a graph, which room and preference EQ may not change.

The complementary half — the normalized ``GraphView``, the parse adapters, the
fail-closed wiring predicates (``output_hard_muted_and_wired``,
``tweeter_guard_present``, …), and the shared scalar matchers (``float_matches``
/ ``truthy_bool``) — lives in the sibling ``graph_safety``
leaf; import those from there. The two modules are independent:
``graph_safety`` has no emitter dependency and stays promotable to a top-level
shared module.

The raw config mapping these accessors read::

    {"filters": {name: {"type": ..., "parameters": {...}}},
     "pipeline": [{"type": "Filter", "channels": [...]|"channel": N,
                   "names": [...]}]}
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import yaml

from jasper.audio_routes.output_topology import canonical_fingerprint

from . import graph_safety as gs

from .camilla_names import (
    STARTUP_MUTE_GAIN_DB,
    driver_limiter_name,
    output_commission_mute_name,
    protective_tweeter_hp_name,
)
from .camilla_yaml import (
    STARTUP_HEADROOM_DB,
    STARTUP_LIMITER_CLIP_LIMIT_DB,
    audible_outputs_for_role,
)
from .profile import ActiveSpeakerConfigError, ActiveSpeakerPreset
from .test_signal_plan import protective_tweeter_highpass_frequency_hz

__all__ = [
    "active_layer_a_fingerprint",
    "active_layer_a_projection",
    "filter_spec",
    "filter_params",
    "filter_type",
    "all_commission_mutes_engaged",
    "protective_highpass_hz",
    "software_guard_evidence",
]


def filter_spec(payload: dict[str, Any], name: str) -> dict[str, Any]:
    """The ``filters[name]`` mapping, or ``{}`` if absent/malformed."""
    filters = payload.get("filters")
    raw = filters.get(name) if isinstance(filters, dict) else None
    return raw if isinstance(raw, dict) else {}


def filter_params(payload: dict[str, Any], name: str) -> dict[str, Any]:
    """The ``filters[name].parameters`` mapping, or ``{}``."""
    params = filter_spec(payload, name).get("parameters")
    return params if isinstance(params, dict) else {}


def filter_type(payload: dict[str, Any], name: str) -> str | None:
    """The ``filters[name].type`` as a string, or ``None``."""
    raw = filter_spec(payload, name).get("type")
    return str(raw) if raw is not None else None


def protective_highpass_hz(preset: ActiveSpeakerPreset) -> float | None:
    return protective_tweeter_highpass_frequency_hz(preset, "tweeter")


def all_commission_mutes_engaged(
    yaml: str,
    *,
    preset: ActiveSpeakerPreset,
) -> bool:
    """Every per-output commission mute is muted AND wired — the crash-recovery boot state.

    The single-audio-path commissioning config isolates drivers with a
    per-physical-output mute mask. The *staged* candidate is the muted boot
    config (``audible_outputs=frozenset()``): a crash or power loss partway
    through commissioning must reboot into everything-muted, never a driver left
    unmuted at level with no protection. Per-driver unmute is a transient runtime
    load, never the frozen boot config.

    This is the *only* mute assertion that runs on every staged config (the
    software guard runs solely in software-protection mode), so it verifies each
    physical output from the preset rather than trusting the emitter to keep its
    filter-definition and pipeline loops in lockstep: for every output index the
    ``as_out{idx}_commission_mute`` filter must be a -120 dB hard mute **and** be
    applied to channel ``{idx}`` in the pipeline. A muted-but-unwired (or
    wired-but-unmuted) output fails closed. Mirrors the per-index rigor of
    :func:`software_guard_evidence`.
    """
    view = gs.view_from_emitted_text(yaml)
    output_count = max((o.index for o in preset.channel_map.outputs), default=-1) + 1
    if output_count <= 0:
        return False
    return all(
        gs.output_hard_muted_and_wired(
            view,
            index,
            mute_name=output_commission_mute_name(index),
            mute_gain_db=STARTUP_MUTE_GAIN_DB,
        )
        for index in range(output_count)
    )


def software_guard_evidence(
    yaml: str,
    *,
    preset: ActiveSpeakerPreset,
) -> dict[str, Any]:
    protective_hp_hz = protective_highpass_hz(preset)
    view = gs.view_from_emitted_text(yaml)
    tweeter_channels = audible_outputs_for_role(preset, "tweeter")
    # Commissioning isolates per *physical output*, so the tweeter is muted iff
    # every physical output carrying it has its as_out{idx}_commission_mute layer
    # engaged. There is no per-role startup mute to check anymore.
    tweeter_outputs_muted = bool(tweeter_channels) and all(
        gs.filter_param_matches(
            view,
            output_commission_mute_name(index),
            filter_type="Gain",
            params={"gain": STARTUP_MUTE_GAIN_DB, "mute": True},
        )
        for index in tweeter_channels
    )
    # The protective high-pass + startup limiter still wrap the tweeter channel
    # in the running pipeline, and every tweeter output keeps its commission-mute
    # layer — so an unmuted tweeter cannot reach the amp without its protection.
    tweeter_pipeline_guarded = (
        bool(tweeter_channels)
        and gs.pipeline_contains_chain(
            view,
            channels=set(tweeter_channels),
            required_names=(
                protective_tweeter_hp_name("tweeter"),
                driver_limiter_name("tweeter"),
            ),
        )
        and all(
            gs.pipeline_contains_chain(
                view,
                channels={index},
                required_names=(output_commission_mute_name(index),),
            )
            for index in tweeter_channels
        )
    )
    checks = {
        "startup_muted": tweeter_outputs_muted,
        "protective_highpass": (
            protective_hp_hz is not None
            and gs.filter_param_matches(
                view,
                protective_tweeter_hp_name("tweeter"),
                filter_type="BiquadCombo",
                params={
                    "type": "LinkwitzRileyHighpass",
                    "freq": protective_hp_hz,
                    "order": 4,
                },
            )
        ),
        "startup_headroom": gs.filter_param_matches(
            view,
            "active_startup_headroom",
            filter_type="Gain",
            params={"gain": -STARTUP_HEADROOM_DB},
        ),
        "startup_limiter": gs.filter_param_matches(
            view,
            driver_limiter_name("tweeter"),
            filter_type="Limiter",
            params={"clip_limit": STARTUP_LIMITER_CLIP_LIMIT_DB},
        ),
        "tweeter_pipeline_guarded": tweeter_pipeline_guarded,
    }
    return {
        "mode": "software",
        "no_load": True,
        "no_playback": True,
        "protective_highpass_hz": protective_hp_hz,
        "startup_headroom_db": STARTUP_HEADROOM_DB,
        "limiter_clip_limit_db": STARTUP_LIMITER_CLIP_LIMIT_DB,
        "tweeter_channels": sorted(tweeter_channels),
        "checks": checks,
        "passed": all(checks.values()),
    }


def _canonicalize_camilla_defaults(value: Any) -> Any:
    """Remove representation-only null defaults from Camilla readback.

    CamillaDSP's ``active_raw`` re-serialization writes omitted optional
    mapping fields back as explicit YAML nulls.  Omitted and null mean the same
    default to Camilla, so they must not make a safely loaded Layer-A graph
    appear different from the immutable YAML that produced it.  Non-null
    values and list positions remain exact and therefore hardware-bound.
    """

    if isinstance(value, Mapping):
        return {
            key: _canonicalize_camilla_defaults(item)
            for key, item in value.items()
            if item is not None
        }
    if isinstance(value, list):
        return [_canonicalize_camilla_defaults(item) for item in value]
    return value


def active_layer_a_projection(config_text: str) -> dict[str, Any]:
    """Project the exact driver-domain suffix of one active graph.

    Room and preference EQ are allowed to change the program-domain filter
    prefix before the active split.  Everything from the split onward, plus
    the output-side device contract, is Layer A: routing, crossover filters,
    polarity, delay, gain, and protection.  This projection lets Active bind
    its immutable applied snapshot to the graph Room is about to preserve
    without making Room reconstruct crossover evidence.

    :func:`active_layer_a_fingerprint` is this projection hashed.  The
    unhashed form exists so a caller that has already learned the two
    fingerprints differ can name WHICH member moved, rather than handing an
    operator two opaque digests.
    """

    try:
        raw = yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        raise ActiveSpeakerConfigError(
            "active Layer-A graph must be parseable YAML"
        ) from exc
    if not isinstance(raw, Mapping):
        raise ActiveSpeakerConfigError("active Layer-A graph must be an object")

    pipeline = raw.get("pipeline")
    if not isinstance(pipeline, list):
        raise ActiveSpeakerConfigError("active Layer-A graph pipeline is missing")
    split_index = next(
        (
            index
            for index, step in enumerate(pipeline)
            if isinstance(step, Mapping) and step.get("type") == "Mixer"
        ),
        None,
    )
    if split_index is None:
        raise ActiveSpeakerConfigError("active Layer-A driver split is missing")
    suffix = pipeline[split_index:]

    filters = raw.get("filters")
    filter_map = filters if isinstance(filters, Mapping) else {}
    referenced_filters: dict[str, Any] = {}
    for step in suffix:
        if not isinstance(step, Mapping) or step.get("type") != "Filter":
            continue
        names = step.get("names")
        if not isinstance(names, list) or any(
            not isinstance(name, str) or not name for name in names
        ):
            raise ActiveSpeakerConfigError(
                "active Layer-A filter step has invalid names"
            )
        for name in names:
            definition = filter_map.get(name)
            if not isinstance(definition, Mapping):
                raise ActiveSpeakerConfigError(
                    f"active Layer-A filter {name!r} is missing"
                )
            referenced_filters[name] = definition

    devices = raw.get("devices")
    if not isinstance(devices, Mapping):
        raise ActiveSpeakerConfigError("active Layer-A devices are missing")
    output_devices = {
        str(key): value
        for key, value in devices.items()
        if key != "capture"
    }
    mixers = raw.get("mixers")
    if not isinstance(mixers, Mapping):
        raise ActiveSpeakerConfigError("active Layer-A mixers are missing")
    referenced_mixers: dict[str, Any] = {}
    for step in suffix:
        if not isinstance(step, Mapping) or step.get("type") != "Mixer":
            continue
        name = step.get("name")
        definition = mixers.get(name) if isinstance(name, str) else None
        if not name or not isinstance(definition, Mapping):
            raise ActiveSpeakerConfigError("active Layer-A mixer is missing")
        referenced_mixers[name] = definition

    return _canonicalize_camilla_defaults({
        "schema_version": 1,
        "domain": "jts_active_layer_a_v1",
        "output_devices": output_devices,
        "mixers": referenced_mixers,
        "pipeline_suffix": suffix,
        "filters": referenced_filters,
    })


def active_layer_a_fingerprint(config_text: str) -> str:
    """Hash :func:`active_layer_a_projection` — the Layer-A graph identity."""
    return canonical_fingerprint(active_layer_a_projection(config_text))
