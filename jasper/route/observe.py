# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""What the box declares now: the loaded CamillaDSP endpoint and the outputd.env candidate."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from jasper.audio_hardware.dac import active_outputd_lane_channels_for
from jasper.audio_routes.audio_runtime_overrides import (
    load_runtime_overrides,
    runtime_overrides_path,
)
from jasper.service_state.audio_runtime_settings import (
    AUDIO_RUNTIME_OVERRIDE_KEYS,
    outputd_env_buffer_pair_error,
)
from jasper.dsp_control.camilla_config_contract import (
    ACTIVE_OUTPUTD_PLAYBACK_DEVICE,
    DEFAULT_PLAYBACK_DEVICE,
    read_camilla_devices_config,
)
from jasper.platform.env_load import read_env_file_state
from jasper.dsp_control.fanin_coupling import RING_ACTIVE_PLAYBACK_DEVICE, RING_PLAYBACK_DEVICE
from jasper.audio_control.transport_coherence import transport_coherence_report

# lazy: import cost — callers can supply a parsed topology (ADR-0226).
if TYPE_CHECKING:
    from jasper.audio_routes.output_topology import OutputTopology

# Both transports use the same active-lane hardware/topology proof.
_ACTIVE_ENDPOINT_DEVICES = frozenset(
    (ACTIVE_OUTPUTD_PLAYBACK_DEVICE, RING_ACTIVE_PLAYBACK_DEVICE)
)


@dataclass(frozen=True)
class OutputEndpointEvidence:
    """Loaded CamillaDSP endpoint evidence plus any unreadable inputs.

    ``parked``: the primary statefile names the all-muted parked graph, which
    feeds no post-DSP endpoint, so ``devices`` is ``None``."""

    devices: Mapping[str, Any] | None
    errors: tuple[str, ...] = ()
    endpoint_recognized: bool = True
    parked: bool = False


def validate_outputd_env(
    *,
    base_env: str,
    outputd_env: str,
    camilla_statefile: str,
    camilla2_statefile: str,
    output_topology: str | None = None,
    topology: OutputTopology | None = None,
    outputd_label: str = "",
    overrides: str | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Judge a candidate outputd.env: ``(ok, report lines)``.

    The lines are what the CLI prints and what the audio-hardware reconciler
    logs; an accepted candidate may still report ``ok note=...`` for a
    coherent-but-transient state. A supplied topology avoids a second read.
    """
    base = read_env_file_state(base_env)
    outputd = read_env_file_state(outputd_env)
    overrides_path = runtime_overrides_path() if overrides is None else overrides
    store = load_runtime_overrides(
        overrides_path,
        allowed_keys=AUDIO_RUNTIME_OVERRIDE_KEYS,
    )
    lines = list(store.warnings)
    detail = outputd_env_buffer_pair_error(
        base_env=base.values,
        outputd_env=outputd.values,
        base_label=base.path,
        outputd_label=outputd_label or outputd.path,
        override_entries={entry.key: entry for entry in store.entries},
        override_label=overrides_path,
    )
    if detail is not None:
        return False, (*lines, detail)
    devices = output_endpoint_devices_from_statefiles(
        camilla_statefile,
        camilla2_statefile,
    )
    # Invalid active graphs are demoted to the passive route by reconciliation.
    if devices and devices.get("playback_device") in _ACTIVE_ENDPOINT_DEVICES:
        active_cap = active_outputd_lane_channels_for(
            str(base.values.get("JASPER_AUDIO_DAC_ID") or "")
        )
        from jasper.dsp_control.outputd_active_lane import (  # lazy: active-endpoint import cost (ADR-0226)
            outputd_active_lane_decision,
        )

        decision = (
            outputd_active_lane_decision(
                active_cap,
                statefile_path=camilla_statefile,
                crossover_statefile_path=camilla2_statefile,
                topology=topology,
                topology_path=output_topology,
            )
            if active_cap is not None
            else None
        )
        if decision is None or not decision.ok:
            devices = None
    merged_outputd = {**base.values, **outputd.values}
    report = transport_coherence_report(
        outputd_env=merged_outputd,
        camilla_devices=devices,
        allow_grouping_capture=True,
    )
    if report.errors:
        return False, (*lines, "; ".join(report.errors))
    if report.notes:
        return True, (*lines, "ok note=" + "; ".join(report.notes))
    return True, (*lines, "ok")


def output_endpoint_devices_from_statefiles(
    *paths: str | Path,
) -> dict[str, Any] | None:
    """Compatibility wrapper returning only loaded endpoint devices."""

    evidence = output_endpoint_evidence_from_statefiles(*paths)
    return dict(evidence.devices) if evidence.devices is not None else None


def output_endpoint_evidence_from_statefiles(
    *paths: str | Path,
) -> OutputEndpointEvidence:
    """Return the loaded Camilla graph that actually feeds outputd.

    Active leaders keep a program-bake graph in the primary statefile and the
    driver/outputd endpoint in the crossover statefile. Inspect both in order
    and select the first recognized output endpoint, using the same vocabulary
    as :class:`TransportTopology`.
    """

    from jasper.active_speaker.environment import (  # lazy: import cost, keeps the plan off the active-speaker tree (ADR-0226)
        active_graph_is_parked,
        parse_camilla_statefile_config_path,
    )

    fallback: dict[str, Any] | None = None
    errors: list[str] = []
    # EVERY device that can be a post-DSP output endpoint. An endpoint absent
    # from this set is not merely unrecognized: the evidence degrades to
    # ``endpoint_recognized=False`` and every consumer downgrades to "coherence
    # unknown", so a healthy box on a new endpoint would look unverifiable
    # forever rather than fail loudly once.
    output_endpoints = {
        DEFAULT_PLAYBACK_DEVICE,
        ACTIVE_OUTPUTD_PLAYBACK_DEVICE,
        RING_PLAYBACK_DEVICE,
        RING_ACTIVE_PLAYBACK_DEVICE,
    }
    for index, statefile_path in enumerate(paths):
        try:
            statefile_text = Path(statefile_path).read_text(encoding="utf-8")
        except OSError as e:
            errors.append(
                f"statefile {statefile_path}: {e.strerror or type(e).__name__}"
            )
            continue
        config_path = parse_camilla_statefile_config_path(statefile_text)
        if not config_path:
            errors.append(f"statefile {statefile_path}: config_path missing")
            continue
        devices = read_camilla_devices_config(config_path)
        if devices is None:
            errors.append(f"CamillaDSP config {config_path}: devices unavailable")
            continue
        if fallback is None:
            fallback = devices
        if devices.get("playback_device") in output_endpoints:
            return OutputEndpointEvidence(
                devices=devices,
                errors=tuple(errors),
                endpoint_recognized=True,
            )
        if index == 0 and active_graph_is_parked(config_path):
            # A parked primary is the box's own decision, so no later statefile
            # names its endpoint. Only the primary counts: install seeds
            # camilla#2's statefile (parked on a roleful box) and it stays inert
            # until a bond arms it.
            return OutputEndpointEvidence(
                devices=None,
                errors=tuple(errors),
                endpoint_recognized=False,
                parked=True,
            )
    return OutputEndpointEvidence(
        devices=fallback,
        errors=tuple(errors),
        endpoint_recognized=False,
    )
