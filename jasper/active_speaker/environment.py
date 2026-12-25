# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Which graph the CamillaDSP statefile names, and what kind of graph a config text is.

Read-only: no CamillaDSP websocket client, no playback, no state mutation.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from jasper.camilla.config_contract import (
    DEFAULT_PLAYBACK_DEVICE,
    VolumeLimitViolation,
    check_volume_limit,
    parse_camilla_devices_config,
)
from jasper.platform.json_fields import issue as _issue
from jasper.platform.paths import camilla_statefile

from .camilla_yaml import (
    ACTIVE_PARKED_SOURCE,
    ACTIVE_PROGRAM_BAKE_SOURCE,
    forbidden_playback_token,
)

# The active-leader's camilla#1 program bake (distributed-active Stage B): a flat
# (no-Layer-A) program graph whose playback is a File/pipe sink, not a DAC. Its
# own classification keeps it OFF the DAC-output restore paths — a leader-only
# pipe bake must never be selected as a solo speaker's restore target — while
# still routing to the flat program lane in classify_camilla_graph, where the
# File-sink exemption allows it regardless of topology (safe by construction: no
# DAC, no driver to over-drive).
CAMILLA_CLASS_PROGRAM_BAKE = "jts_active_leader_program_bake"

# The PARKED graph (issue #2135): a roleful/protected topology with no approved
# active-speaker graph yet, held silent behind a File sink with every
# physical output hard-muted. It targets NO outputd lane at all — that is why it
# is absent from outputd_active_lane.OUTPUTD_ENDPOINT_GRAPH_CLASSIFICATIONS.
# Its class stays off sound/correction re-emit carriers and gets an all-muted
# verifier in classify_camilla_graph.
CAMILLA_CLASS_ACTIVE_PARKED = "jts_active_speaker_parked"

_STATEFILE_CONFIG_RE = re.compile(
    r"^\s*config_path:\s*(?P<path>.+?)\s*$",
    re.MULTILINE,
)
# 1-way is the DEGENERATE passive main (a single full-range driver per side),
# only ever emitted alongside a local subwoofer for bass management.
_ACTIVE_SPLIT_RE = re.compile(r"\bsplit_active_(?P<way_count>[123])way\b")
_ACTIVE_OUT_RE = re.compile(
    r"channels:\s*\{\s*in:\s*2\s*,\s*out:\s*(?P<out>\d+)\s*\}"
)
_SOURCE_RE = re.compile(r"^#\s*Source:\s*(?P<source>\S+)\s*$", re.MULTILINE)


def parse_camilla_statefile_config_path(text: str) -> str | None:
    """Extract ``config_path`` from a CamillaDSP statefile."""

    match = _STATEFILE_CONFIG_RE.search(text)
    if not match:
        return None
    return match.group("path").strip().strip("'\"") or None


def read_camilla_statefile_config_path(
    statefile_path: str | Path | None = None,
) -> str | None:
    """Return the config path selected by the durable CamillaDSP statefile."""

    try:
        text = camilla_statefile(statefile_path).read_text(encoding="utf-8")
    except OSError:
        return None
    return parse_camilla_statefile_config_path(text)


def _source_marker(text: str) -> str | None:
    match = _SOURCE_RE.search(text)
    return match.group("source") if match else None


def _active_split_summary(text: str) -> dict[str, Any]:
    split = _ACTIVE_SPLIT_RE.search(text)
    mixer_output_channels: int | None = None
    if split:
        # Generated active templates put the mixer channel declaration
        # immediately under the split mixer. Keep this precise enough that
        # some other mixer cannot satisfy the active-output count by accident.
        remaining = text[split.end() :]
        out = _ACTIVE_OUT_RE.search("\n".join(remaining.splitlines()[:20]))
        if out:
            mixer_output_channels = int(out.group("out"))
        else:
            try:
                payload = yaml.safe_load(text)
            except yaml.YAMLError:
                payload = None
            mixers = payload.get("mixers") if isinstance(payload, dict) else None
            mixer = (
                mixers.get(split.group(0)) if isinstance(mixers, dict) else None
            )
            channels = mixer.get("channels") if isinstance(mixer, dict) else None
            input_channels = (
                channels.get("in") if isinstance(channels, dict) else None
            )
            candidate = channels.get("out") if isinstance(channels, dict) else None
            if (
                type(input_channels) is int
                and input_channels == 2
                and type(candidate) is int
                and candidate >= 0
            ):
                mixer_output_channels = candidate
    return {
        "present": bool(split),
        "way_count": int(split.group("way_count")) if split else None,
        "mixer_output_channels": mixer_output_channels,
    }


def classify_camilla_config_text(text: str) -> dict[str, Any]:
    """Classify a CamillaDSP config for active-speaker safety reporting."""

    devices = parse_camilla_devices_config(text)
    playback_device = devices.get("playback_device")
    playback_channels = devices.get("playback_channels")
    volume_limit_db = devices.get("volume_limit")
    source = _source_marker(text)
    split = _active_split_summary(text)

    if split["present"]:
        classification = "active_startup_candidate"
    elif source == ACTIVE_PARKED_SOURCE:
        classification = CAMILLA_CLASS_ACTIVE_PARKED
    elif source == ACTIVE_PROGRAM_BAKE_SOURCE:
        # Active-leader camilla#1 program bake: flat program domain to a pipe,
        # never a DAC. Distinct from jts_generated_stereo so it stays off the
        # solo restore/rollback target paths (a pipe-sink config restored to a
        # solo DAC speaker would be silent), while classify_camilla_graph routes
        # it to the flat program lane + File-sink exemption.
        classification = CAMILLA_CLASS_PROGRAM_BAKE
    elif source in {
        "jasper.sound.camilla_yaml.emit_sound_config",
        # Historical correction configs used this source marker before the
        # live apply path moved to jasper.sound.camilla_yaml.
        "jasper.correction.camilla_yaml.emit_correction_config",
    }:
        classification = "jts_generated_stereo"
    elif playback_device == DEFAULT_PLAYBACK_DEVICE:
        classification = "jts_outputd_stereo"
    elif playback_device and "jasper_out" in playback_device:
        classification = "jts_legacy_stereo"
    else:
        classification = "unknown_custom"

    issues: list[dict[str, str]] = []
    volume_limit_ok = True
    try:
        check_volume_limit(text)
    except VolumeLimitViolation as exc:
        volume_limit_ok = False
        issues.append(_issue("blocker", exc.code, str(exc)))

    forbidden = forbidden_playback_token(playback_device)
    if classification == "active_startup_candidate" and forbidden:
        issues.append(
            _issue(
                "blocker",
                "active_config_uses_jts_stereo_playback_lane",
                (
                    "active-speaker config targets the existing JTS stereo playback "
                    f"lane ({forbidden}), not explicit active hardware"
                ),
            )
        )

    if classification == "active_startup_candidate":
        mixer_output_channels = split["mixer_output_channels"]
        if playback_channels is None:
            issues.append(
                _issue(
                    "blocker",
                    "active_playback_channels_missing",
                    "active-speaker config must declare devices.playback.channels",
                )
            )
        if mixer_output_channels is None:
            issues.append(
                _issue(
                    "blocker",
                    "active_split_output_channels_missing",
                    "active-speaker split mixer must declare channels: { in: 2, out: N }",
                )
            )
        elif playback_channels is not None and playback_channels != mixer_output_channels:
            issues.append(
                _issue(
                    "blocker",
                    "active_playback_channels_mismatch",
                    (
                        "active-speaker playback channel count "
                        f"({playback_channels}) does not match split mixer outputs "
                        f"({mixer_output_channels})"
                    ),
                )
            )

    if classification == "unknown_custom":
        issues.append(
            _issue(
                "blocker",
                "unknown_custom_camilla_config",
                (
                    "advanced/custom CamillaDSP config is active; JTS will not "
                    "overwrite it through the guided active-speaker flow"
                ),
            )
        )

    minimum_channels = 1 if split["way_count"] == 1 else 2
    if playback_channels is not None and playback_channels < minimum_channels:
        issues.append(
            _issue(
                "blocker",
                "playback_channels_too_low",
                f"CamillaDSP playback has {playback_channels} channel(s); expected at least {minimum_channels}",
            )
        )

    return {
        "classification": classification,
        "source": source,
        "active_split": split,
        "playback_device": playback_device,
        "playback_channels": playback_channels,
        "volume_limit_db": volume_limit_db,
        "volume_limit_ok": volume_limit_ok,
        "issues": issues,
    }


def camilla_config_is_parked(text: str | None) -> bool:
    """True when ``text`` is the parked graph.

    Content-keyed on the emitted ``# Source:`` provenance marker, not on the
    filename — a renamed or hand-copied file must not be able to claim (or
    disclaim) parked status. Fail-soft: False on no text or a parse problem, so a
    reporting surface degrades to "not parked" rather than raising. Callers that
    need SAFETY, not reporting, use ``classify_camilla_graph`` — this predicate
    proves nothing about the graph's contents.
    """

    if not text:
        return False
    try:
        summary = classify_camilla_config_text(text)
    except (ValueError, TypeError, RecursionError, yaml.YAMLError):
        return False
    return summary.get("classification") == CAMILLA_CLASS_ACTIVE_PARKED


def active_graph_is_parked(config_path: str | Path | None) -> bool:
    """:func:`camilla_config_is_parked` for the file at ``config_path``; False
    when there is no path or it cannot be read."""

    if not config_path:
        return False
    try:
        text = Path(config_path).read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError, TypeError):
        return False
    return camilla_config_is_parked(text)
