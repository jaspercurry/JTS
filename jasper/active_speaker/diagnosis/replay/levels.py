# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Replay an exact graph through native DSP without opening audio devices."""

from __future__ import annotations

import math
import wave
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path

import numpy as np

from jasper.active_speaker.diagnosis.replay.derivation import ArtifactHeader, derive_offline_render_config
from jasper.active_speaker.diagnosis.replay.render import (
    DEPLOYED_PROCESSING_PRECISION, RenderBounds, render_config, resolve_render_binary,
)
from jasper.active_speaker.diagnosis.view_catalog import ARTIFACT_BY_VIEW
from jasper.active_speaker.graph.predicates import view_from_yaml_dict
from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable
from jasper.audio_measurement.response.band_ladders import BASS_BANDS_HZ, band_ladder_name
from jasper.audio_measurement.response.deconv import DEFAULT_MAX_CAPTURE_SECONDS
from jasper.audio_measurement.response.snr_policy import band_levels_dbfs
from jasper.camilla.graph_yaml import load_graph_yaml
from jasper.platform.json_fields import sha256_file

DSP_REPLAY_SCHEMA = ARTIFACT_BY_VIEW["dsp-replay"].schema
DSP_LEVELS_SCHEMA = ARTIFACT_BY_VIEW["dsp-levels"].schema


def replay_graph(graph: Path, stimulus: Path, out: Path, *, main_db: float) -> dict:
    """A graph with an Aux1 fader (the pre-ADR-0359 shape) refuses
    ``dsp_replay_fader_invalid``."""
    if not math.isfinite(main_db) or not -120 <= main_db <= 0:
        raise ValueError("dsp_replay_fader_invalid")
    with wave.open(str(stimulus), "rb") as wav:
        header = ArtifactHeader(wav.getframerate(), wav.getnchannels(), 8 * wav.getsampwidth())
        duration_s = wav.getnframes() / wav.getframerate()
    raw, config = out.resolve() / "output.f64le", out.resolve() / "render.yml"
    derived = derive_offline_render_config(graph.read_text(),
        capture_filename=str(stimulus.resolve()), capture_header=header,
        playback_filename=str(raw), processing_precision=DEPLOYED_PROCESSING_PRECISION)
    if any(filter_.params.get("fader") == "Aux1" for filter_ in
           view_from_yaml_dict(load_graph_yaml(derived.yaml_text)).filters.values()):
        raise ValueError("dsp_replay_fader_invalid")
    out.mkdir(parents=True, exist_ok=True)
    config.write_text(derived.yaml_text)
    binary = resolve_render_binary()
    invocation = render_config(binary.path, config, output_path=raw,
        bounds=RenderBounds(timeout_s=max(30, duration_s * 2), rlimit_as_bytes=384 * 1024**2,
                            rlimit_cpu_s=max(30, math.ceil(duration_s * 2)), nice=10),
        fader_db=main_db)
    return {"schema": DSP_REPLAY_SCHEMA, "graph": str(graph), "graph_sha256": sha256_file(graph),
            "stimulus": str(stimulus), "stimulus_sha256": sha256_file(stimulus),
            "main_db": main_db,
            "sample_rate_hz": derived.sample_rate_hz, "channels": derived.playback_channels,
            "output": str(raw), "binary": binary.identity_artifact(), "render": asdict(invocation),
            "derivation": derived.receipt,
            "scope": "Digital graph output only. Compare identical stimulus windows and channels; acoustic and driver effects are not included."}


def replay_levels(manifest: Mapping, raw: Path, window_s: tuple[float, float],
                  bands: Sequence[tuple[float, float]] = BASS_BANDS_HZ) -> dict:
    if manifest.get("schema") != DSP_REPLAY_SCHEMA or sha256_file(raw) != manifest["render"]["output_sha256"]:
        raise ValueError("dsp_replay_output_identity_mismatch")
    start, stop = window_s
    if not 0 <= start < stop or stop - start > DEFAULT_MAX_CAPTURE_SECONDS:
        raise ValueError("dsp_replay_window_invalid")
    rate, channels = manifest["sample_rate_hz"], manifest["channels"]
    data = np.memmap(raw, dtype="<f8", mode="r").reshape(-1, channels)
    first, last = round(start * rate), round(stop * rate)
    if first < 0 or last > len(data) or last - first < 8:
        raise EvidenceUnavailable("dsp_replay_window_unavailable", {
            "window_s": list(window_s), "render_s": len(data) / rate, "output": str(raw)})
    named_bands = [(f"{lo:g}-{hi:g}", lo, hi) for lo, hi in bands]
    return {"schema": DSP_LEVELS_SCHEMA, "output_sha256": manifest["render"]["output_sha256"],
            "graph_sha256": manifest["graph_sha256"], "stimulus_sha256": manifest["stimulus_sha256"],
            "main_db": manifest["main_db"],
            "window_s": [first / rate, last / rate], "window": "rectangular",
            "channels": [{"channel": channel, "ladder": band_ladder_name(bands), "bands": band_levels_dbfs(data[first:last, channel], rate, named_bands, window="rectangular")}
                         for channel in range(channels)]}
