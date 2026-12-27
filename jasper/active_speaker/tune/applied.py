# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Read the applied active-speaker baseline profile and its candidate identity."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from jasper.active_speaker.graph.proof.loaded_graph import read_camilla_statefile_config_path
from jasper.active_speaker.plan.programs import PROGRAM_DOCUMENT_ORDER, PURPOSE_SPEAKER
from jasper.active_speaker.state_paths import baseline_profile_state_path
from jasper.bass_extension.dynamic import validate_dynamic_bass_descriptor
from jasper.camilla.apply import same_config_file
from jasper.grouping.config import is_active_member, load_config
from jasper.output.topology import canonical_fingerprint as _fingerprint

SCHEMA_VERSION = 1
BASELINE_PROFILE_KIND = "jts_active_speaker_baseline_profile_candidate"

PROVENANCE_MEASURED = "measured"
PROVENANCE_AUTHORED_BY_MODEL = "authored_by_model"
PROVENANCE_SET_BY_USER = "set_by_user"


def applied_bass_extension(profile: Mapping[str, Any] | None = None) -> dict[str, Any]:
    source = load_applied_baseline_profile_state() if profile is None else profile
    snapshot = (source or {}).get("recomposition_snapshot") or {}
    raw = snapshot.get("bass_extension") or {}
    return validate_dynamic_bass_descriptor(raw) if raw else {}


def baseline_candidate_fingerprint(candidate: Mapping[str, Any]) -> str:
    """Identify the exact immutable Layer-A candidate, not its cache source."""
    source = candidate.get("source")
    snapshot = candidate.get("recomposition_snapshot")
    return _fingerprint({
        "artifact_schema_version": candidate.get("artifact_schema_version"),
        "kind": candidate.get("kind"),
        "source_fingerprint": (
            source.get("fingerprint") if isinstance(source, Mapping) else None
        ),
        "recomposition_snapshot": dict(snapshot) if isinstance(snapshot, Mapping) else None,
    })


def _load_saved_state(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(raw, dict)
        or raw.get("artifact_schema_version") != SCHEMA_VERSION
        or raw.get("kind") != BASELINE_PROFILE_KIND
    ):
        return None
    return raw


def applied_profile_anchor(
    saved: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """Current or retained applied profile behind a mutable candidate state."""
    if not isinstance(saved, Mapping):
        return None
    if saved.get("status") == "applied":
        return saved
    prior = saved.get("applied_recomposition_profile")
    if isinstance(prior, Mapping) and prior.get("status") == "applied":
        return prior
    return None


def _frozen_applied_profile(
    saved: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Return the applied record fields consumed by runtime readers."""
    applied = applied_profile_anchor(saved)
    if applied is None:
        return None
    snapshot = applied.get("recomposition_snapshot")
    # Always recomputed: a saved record may omit it, or carry a value that no longer identifies its snapshot.
    candidate_fingerprint = (
        baseline_candidate_fingerprint(applied)
        if isinstance(snapshot, Mapping)
        else None
    )
    return {
        "artifact_schema_version": applied.get("artifact_schema_version"),
        "kind": applied.get("kind"),
        "status": "applied",
        "applied_at": applied.get("applied_at"),
        "candidate_fingerprint": candidate_fingerprint,
        "candidate_artifact_path": applied.get("candidate_artifact_path"),
        "source": dict(applied.get("source") or {}),
        "config": dict(applied.get("config") or {}),
        "corrections": dict(applied.get("corrections") or {}),
        **({"timing": applied["timing"]} if "timing" in applied else {}),
        "level_match": dict(applied.get("level_match") or {}),
        "linearization": dict(applied.get("linearization") or {}),
        "blend_correction": list(applied.get("blend_correction") or []),
        "tuning_owner": str(applied.get("tuning_owner") or ""),
        # Kept, or a sensitivity-only profile reads as a measured one.
        "provisional": bool(applied.get("provisional")),
        "recomposition_snapshot": dict(snapshot) if isinstance(snapshot, Mapping) else None,
    }


def profile_blend_correction(
    profile: Mapping[str, Any] | None,
) -> tuple[Any, ...] | None:
    """The snapshot's blend correction. None means unknown; () means no correction. Never turn unknown into zero: that
    can double-count correction already present in the measured graph.
    """

    if not isinstance(profile, Mapping):
        return None
    snapshot = profile.get("recomposition_snapshot")
    raw = (
        snapshot.get("blend_correction") if isinstance(snapshot, Mapping) else None
    )
    if raw is None:
        return ()
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, Mapping)):
        return None
    return tuple(raw)


def profile_linearization(profile: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """One profile's AUTHORITATIVE reduced linearization, or ``{}``."""
    if not isinstance(profile, Mapping):
        return {}
    snapshot = profile.get("recomposition_snapshot")
    linearization = (
        snapshot.get("linearization") if isinstance(snapshot, Mapping) else None
    )
    return linearization if isinstance(linearization, Mapping) else {}


def applied_layers(profile: Mapping[str, Any] | None) -> dict[str, bool]:
    profile = profile or {}
    snapshot = profile.get("recomposition_snapshot") or {}
    return {row.purpose: bool(profile_linearization(profile) if row.purpose == PURPOSE_SPEAKER else
                              snapshot.get(row.candidate_fields[0].name))
            for row in PROGRAM_DOCUMENT_ORDER}


def applied_layer_names(profile: Mapping[str, Any] | None) -> dict[str, bool]:
    """``applied_layers``, keyed by its packet-facing layer name instead of purpose."""
    layers = applied_layers(profile)
    return {row.applied_name: layers[row.purpose] for row in PROGRAM_DOCUMENT_ORDER}


def profile_driver_corrections(profile: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """One profile's AUTHORITATIVE ``{role: {gain_db, delay_ms, inverted}}``, or ``{}``."""
    if not isinstance(profile, Mapping):
        return {}
    snapshot = profile.get("recomposition_snapshot")
    corrections = (
        snapshot.get("corrections") if isinstance(snapshot, Mapping) else None
    )
    if not isinstance(corrections, Mapping):
        return {}
    if any(
        isinstance(values, Mapping)
        and isinstance(values.get("delay_ms"), bool)
        for values in corrections.values()
    ):
        return {}
    return corrections


def load_baseline_profile_state(
    path: str | Path | None = None,
) -> dict[str, Any] | None:
    return _load_saved_state(baseline_profile_state_path(path))


def load_applied_baseline_profile_state(
    path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Read the applied Layer-A SSOT, even while a new candidate is staged."""
    return _frozen_applied_profile(load_baseline_profile_state(path))


def applied_record_unreadable() -> bool:
    """The record's file is there and holds no record. The loaders answer ``None`` for it, as for no record, so that a
    new apply can replace it; ask here before the declared tune takes the place of the applied one."""
    return baseline_profile_state_path().exists() and load_baseline_profile_state() is None


#: An undo found no ``previous`` in the applied record: nothing was applied before this tune.
REASON_NO_PREVIOUS_TUNE = "no_previous_tune"


def applied_previous(saved: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """The tune applied before the applied one, as the record's ``previous`` holds it: ``tune``, ``at``,
    ``graph`` (its config's sha256) and, when it played with timing, ``timing``; else None."""
    previous = (applied_profile_anchor(saved) or {}).get("previous")
    return previous if isinstance(previous, Mapping) and previous.get("tune") else None


#: :func:`applied_profile_displacement`'s answers; ``""`` means the record is authoritative.
APPLIED_PROFILE_DISPLACED = "applied_profile_displaced"
APPLIED_PROFILE_PATH_UNKNOWN = "applied_profile_path_unknown"
APPLIED_PROFILE_RUNNING_UNKNOWN = "running_config_path_unknown"
#: The record names a config file that is no longer on disk. The record's own ``config.exists`` is frozen at apply
#: time, so only a fresh stat can say it.
APPLIED_PROFILE_CONFIG_MISSING = "applied_profile_config_missing"


def applied_profile_displacement(
    applied: Mapping[str, Any] | None,
    *,
    statefile_path: str | Path | None = None,
) -> str:
    """Is this applied-profile record still what the speaker is PLAYING? (#2537)

    ``""`` when the record's ``config.path`` is the path CamillaDSP's durable statefile selects, else one of the three
    codes above. An out-of-band reconcile (``reconcile-current-dsp``) can move the running graph without touching
    the record, and the statefile is the one place that says so.

    Reporting, never gating on its own: each caller decides what an unknown means. An unreadable statefile is
    :data:`APPLIED_PROFILE_RUNNING_UNKNOWN` ("could not check"), not "checked and it moved".
    """

    config = (applied or {}).get("config")
    recorded = str(config.get("path") or "") if isinstance(config, Mapping) else ""
    if not recorded:
        return APPLIED_PROFILE_PATH_UNKNOWN
    running = read_camilla_statefile_config_path(statefile_path)
    if not running:
        return APPLIED_PROFILE_RUNNING_UNKNOWN
    return "" if same_config_file(running, recorded) else APPLIED_PROFILE_DISPLACED


def playing_profile(applied: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """``applied`` while the speaker plays it, else None: after a layout change the record stays, and the speaker plays
    another file. A member of a pair plays its group's file, which keeps the tune's layers. An unknown file counts as
    playing."""
    displaced = applied_profile_displacement(applied) == APPLIED_PROFILE_DISPLACED and not is_active_member(load_config())
    return None if displaced else applied
